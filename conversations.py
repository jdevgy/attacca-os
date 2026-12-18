"""Workspace conversations and their server-owned access policy.

Callers supply an authenticated canonical actor and its *current registered*
role. Neither an actor's spelling, runtime, Lead status, nor guidance text is
an authority source. Conversation guidance is routing context, subordinate to
Project Rules and the access policy below.

The main room is virtual until its metadata is edited; no existing ledger,
cursor, identity, or setting is rewritten. Private message payloads live apart
from legacy room events so older servers cannot mistake them for public room
messages. ``get_raw`` and ``get_message_payload`` are internal storage reads:
callers must authorize a response before exposing either result.

This module never commits, starts a transaction, or appends ledger events.
The host must transact metadata/message writes together with its audit event.
"""

import datetime
import hashlib
import json
import re
import sqlite3
import uuid


MAIN_CONVERSATION_ID = "main"
ALL_ROLES = ("director", "advisor", "worker", "human")
MAX_NAME_LENGTH = 120
MAX_PURPOSE_LENGTH = 4000
MAX_USAGE_GUIDANCE_LENGTH = 12000
MAX_MESSAGE_BYTES = 1024 * 1024
_UNSET = object()

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS conversations (
      project_id TEXT NOT NULL,
      conversation_id TEXT NOT NULL,
      kind TEXT NOT NULL CHECK (kind IN ('main', 'group', 'direct')),
      name TEXT NOT NULL,
      purpose TEXT NOT NULL DEFAULT '',
      usage_guidance TEXT NOT NULL DEFAULT '',
      allowed_roles TEXT NOT NULL,
      participants TEXT NOT NULL,
      dm_key TEXT,
      created_by TEXT,
      created_at TEXT,
      updated_by TEXT,
      updated_at TEXT,
      version INTEGER NOT NULL CHECK (version > 0),
      PRIMARY KEY (project_id, conversation_id),
      UNIQUE (project_id, dm_key),
      CHECK ((kind = 'main' AND conversation_id = 'main') OR
             (kind <> 'main' AND conversation_id <> 'main')),
      CHECK ((kind = 'direct' AND dm_key IS NOT NULL) OR
             (kind <> 'direct' AND dm_key IS NULL))
    )""",
    """CREATE TABLE IF NOT EXISTS conversation_messages (
      project_id TEXT NOT NULL,
      event_id TEXT NOT NULL,
      conversation_id TEXT NOT NULL CHECK (conversation_id <> 'main'),
      payload_json TEXT NOT NULL,
      PRIMARY KEY (project_id, event_id),
      FOREIGN KEY (project_id, conversation_id)
        REFERENCES conversations(project_id, conversation_id)
    )""",
    """CREATE INDEX IF NOT EXISTS conversation_messages_by_conversation
       ON conversation_messages(project_id, conversation_id, event_id)""",
)
SCHEMA = ";\n".join(_SCHEMA_STATEMENTS) + ";\n"
_FIELDS = ("project_id", "conversation_id", "kind", "name", "purpose",
           "usage_guidance", "allowed_roles", "participants", "created_by",
           "created_at", "updated_by", "updated_at", "version")
_COLUMNS = ", ".join(_FIELDS)


class ConversationError(ValueError):
    """A bounded domain error for the host's MCP/HTTP error mapping."""

    def __init__(self, code, message, status=400):
        self.code = code
        self.status = status
        super().__init__("%s: %s" % (code, message))


def ensure_schema(conn):
    """Add only the conversation tables; repeated calls do not reset data.

    Separate ``execute`` calls are intentional: ``executescript`` would commit
    a caller's pending transaction before running the migration.
    """
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)


def _identifier(value, label):
    if not isinstance(value, str):
        raise ConversationError("conversation_invalid", "%s must be text" % label)
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", value):
        raise ConversationError("conversation_invalid", "invalid %s" % label)
    return value


def normalize_conversation_id(value=None):
    """Omitting the selector preserves the main room; unknown IDs stay unknown."""
    if value is None or value == "":
        return MAIN_CONVERSATION_ID
    return _identifier(value, "conversation_id")


def _text(value, label, limit, required=False):
    if not isinstance(value, str):
        raise ConversationError("conversation_invalid", "%s must be text" % label)
    value = value.strip()
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ConversationError("conversation_invalid", "%s must be valid UTF-8 text" % label) from None
    if len(value) > limit or (required and not value) or "\x00" in value:
        raise ConversationError("conversation_invalid", "invalid %s length or content" % label)
    if label == "name" and any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConversationError("conversation_invalid", "name must be a single line")
    return value


def normalize_roles(roles=None):
    """Return deterministic role policy; runtime and Lead aliases are invalid."""
    if roles is None:
        return list(ALL_ROLES)
    if not isinstance(roles, (list, tuple)) or not roles or len(roles) > 32:
        raise ConversationError("conversation_invalid", "allowed_roles must be a nonempty role list")
    normalized = set()
    for role in roles:
        if not isinstance(role, str) or role.strip().lower() not in ALL_ROLES:
            raise ConversationError("conversation_invalid", "unknown allowed role")
        normalized.add(role.strip().lower())
    return [role for role in ALL_ROLES if role in normalized]


def _current_role(actor_id, actor_type, role):
    try:
        _identifier(actor_id, "actor_id")
    except ConversationError:
        return None
    if actor_type == "human":
        return "human"
    if actor_type == "agent" and isinstance(role, str):
        role = role.strip().lower()
        if role in ALL_ROLES[:3]:
            return role
    return None


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _main(project_id):
    return {
        "project_id": project_id, "conversation_id": MAIN_CONVERSATION_ID,
        "kind": "main", "name": "Main", "purpose": "Shared project coordination.",
        "usage_guidance": "Use for project-wide coordination and announcements. "
                          "Conversation guidance does not override Project Rules or access controls.",
        "allowed_roles": list(ALL_ROLES), "participants": [],
        "created_by": None, "created_at": None, "updated_by": None,
        "updated_at": None, "version": 0,
    }


def _record(row):
    record = dict(zip(_FIELDS, row))
    try:
        record["allowed_roles"] = json.loads(record["allowed_roles"])
        record["participants"] = json.loads(record["participants"])
    except (ValueError, TypeError):
        raise ConversationError("conversation_invalid_state", "invalid stored access policy", 500) from None
    return record


def get_raw(conn, project_id, conversation_id=None):
    """Read metadata for internal policy evaluation, without granting access."""
    project_id = _identifier(project_id, "project_id")
    conversation_id = normalize_conversation_id(conversation_id)
    row = conn.execute(
        "SELECT %s FROM conversations WHERE project_id=? AND conversation_id=?" % _COLUMNS,
        (project_id, conversation_id)).fetchone()
    if row is not None:
        return _record(row)
    return _main(project_id) if conversation_id == MAIN_CONVERSATION_ID else None


def can_access_record(record, actor_id, actor_type, role):
    """Evaluate current trusted authority; there is no human/Director DM bypass."""
    if not isinstance(record, dict):
        return False
    kind = record.get("kind")
    if kind == "main" and record.get("conversation_id") == MAIN_CONVERSATION_ID:
        # Preserve the old room, including compatibility-era unassigned agents.
        return True
    current_role = _current_role(actor_id, actor_type, role)
    if current_role is None or record.get("conversation_id") in (None, "", MAIN_CONVERSATION_ID):
        return False
    if kind == "direct":
        participants = record.get("participants")
        return (isinstance(participants, list) and len(participants) == 2
                and all(isinstance(item, str) for item in participants)
                and len(set(participants)) == 2 and actor_id in participants)
    if kind == "group":
        roles = record.get("allowed_roles")
        return (isinstance(roles, list) and bool(roles)
                and all(isinstance(item, str) and item in ALL_ROLES for item in roles)
                and current_role in roles)
    return False


def can_access(conn, project_id, conversation_id, actor_id, actor_type, role):
    try:
        record = get_raw(conn, project_id, conversation_id)
    except ConversationError:
        return False
    return can_access_record(record, actor_id, actor_type, role)


def _not_found():
    # Identical errors avoid confirming a private conversation's existence.
    return ConversationError("conversation_not_found", "conversation does not exist or is not accessible", 404)


def get_conversation(conn, project_id, conversation_id, actor_id, actor_type, role):
    record = get_raw(conn, project_id, conversation_id)
    if not can_access_record(record, actor_id, actor_type, role):
        raise _not_found()
    return record


def list_conversations(conn, project_id, actor_id, actor_type, role):
    project_id = _identifier(project_id, "project_id")
    result = [get_raw(conn, project_id)]
    rows = conn.execute(
        "SELECT %s FROM conversations WHERE project_id=? AND conversation_id<>? "
        "ORDER BY created_at, conversation_id" % _COLUMNS,
        (project_id, MAIN_CONVERSATION_ID))
    for row in rows:
        record = _record(row)
        if can_access_record(record, actor_id, actor_type, role):
            result.append(record)
    return result


def _participants(value, creator, validate_participant):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ConversationError("conversation_invalid", "direct conversations require exactly two participants")
    participants = sorted(_identifier(item, "participant") for item in value)
    if len(set(participants)) != 2 or creator not in participants:
        raise ConversationError("conversation_invalid", "participants must be distinct and include the creator")
    if not callable(validate_participant):
        raise ConversationError("conversation_invalid", "registered participants must be validated")
    for participant in participants:
        if not validate_participant(participant):
            raise ConversationError("conversation_invalid", "participant is not registered in this workspace")
    return participants


def create_conversation(conn, project_id, actor_id, actor_type, role, *,
                        kind="group", name=None, purpose="", usage_guidance="",
                        allowed_roles=None, participants=None, validate_participant=None):
    """Create a group, or obtain the unique direct conversation for an exact pair.

    ``validate_participant(canonical_actor_id)`` must check current registration
    or human membership in this exact workspace. The host resolves aliases
    before calling; participant spelling never grants membership.
    """
    project_id = _identifier(project_id, "project_id")
    if _current_role(actor_id, actor_type, role) is None:
        raise ConversationError("conversation_forbidden", "a registered AI or human is required", 403)
    actor_id = _identifier(actor_id, "actor_id")
    if not isinstance(kind, str) or kind.strip().lower() not in ("group", "direct"):
        raise ConversationError("conversation_invalid", "kind must be group or direct")
    kind = kind.strip().lower()
    name = _text("Direct message" if kind == "direct" and name is None else name,
                 "name", MAX_NAME_LENGTH, required=True)
    purpose = _text(purpose, "purpose", MAX_PURPOSE_LENGTH)
    usage_guidance = _text(usage_guidance, "usage_guidance", MAX_USAGE_GUIDANCE_LENGTH)
    dm_key = None
    if kind == "direct":
        if allowed_roles not in (None, [], ()):
            raise ConversationError("conversation_invalid", "direct access is determined only by participants")
        participants = _participants(participants, actor_id, validate_participant)
        roles = []
        dm_key = hashlib.sha256(_json(participants).encode("utf-8")).hexdigest()
        existing = conn.execute(
            "SELECT %s FROM conversations WHERE project_id=? AND dm_key=?" % _COLUMNS,
            (project_id, dm_key)).fetchone()
        if existing is not None:
            return {"conversation": _record(existing), "created": False}
    else:
        if participants not in (None, [], ()):
            raise ConversationError("conversation_invalid", "group access is determined by allowed_roles")
        roles = normalize_roles(allowed_roles)
        participants = []
    now = _utcnow()
    conversation_id = "conv_" + uuid.uuid4().hex
    record = dict(zip(_FIELDS, (project_id, conversation_id, kind, name, purpose,
                               usage_guidance, roles, participants, actor_id, now,
                               actor_id, now, 1)))
    try:
        conn.execute(
            "INSERT INTO conversations (%s, dm_key) VALUES (%s)" % (
                _COLUMNS, ",".join("?" for _ in range(len(_FIELDS) + 1))),
            tuple(_json(record[field]) if field in ("allowed_roles", "participants")
                  else record[field] for field in _FIELDS) + (dm_key,))
    except sqlite3.IntegrityError:
        # A simultaneous creator of the same pair wins once. No metadata from
        # the retry overwrites the existing conversation.
        existing = conn.execute(
            "SELECT %s FROM conversations WHERE project_id=? AND dm_key=?" % _COLUMNS,
            (project_id, dm_key)).fetchone() if dm_key else None
        if existing is None:
            raise
        return {"conversation": _record(existing), "created": False}
    return {"conversation": record, "created": True}


def update_conversation(conn, project_id, conversation_id, actor_id, actor_type, role, *,
                        expected_version, name=_UNSET, purpose=_UNSET,
                        usage_guidance=_UNSET, allowed_roles=_UNSET,
                        participants=_UNSET, kind=_UNSET):
    """Edit metadata with optimistic concurrency and immutable DM membership.

    Group creators, humans, and Directors may manage group metadata. Managing
    a group's policy does not itself grant the manager access to its messages.
    Direct conversations must additionally be visible to the current caller.
    Only humans and Directors may edit the main room's metadata.
    """
    record = get_raw(conn, project_id, conversation_id)
    current_role = _current_role(actor_id, actor_type, role)
    if record is None or current_role is None:
        raise _not_found()
    if record["kind"] == "direct" and not can_access_record(record, actor_id, actor_type, role):
        raise _not_found()
    privileged = current_role in ("human", "director")
    if not privileged and (record["kind"] == "main" or record["created_by"] != actor_id):
        raise ConversationError("conversation_forbidden", "conversation metadata management is not permitted", 403)
    if type(expected_version) is not int or expected_version < 0:
        raise ConversationError("conversation_invalid", "expected_version must be a nonnegative integer")
    if expected_version != record["version"]:
        raise ConversationError("conversation_conflict", "metadata version changed; reload before updating", 409)
    if participants is not _UNSET or kind is not _UNSET:
        raise ConversationError("conversation_invalid", "conversation kind and participants are immutable")
    updated = dict(record)
    for field, value, limit in (("name", name, MAX_NAME_LENGTH),
                                ("purpose", purpose, MAX_PURPOSE_LENGTH),
                                ("usage_guidance", usage_guidance, MAX_USAGE_GUIDANCE_LENGTH)):
        if value is not _UNSET:
            updated[field] = _text(value, field, limit, required=field == "name")
    if allowed_roles is not _UNSET:
        if record["kind"] == "direct":
            raise ConversationError("conversation_invalid", "direct access is determined only by participants")
        updated["allowed_roles"] = normalize_roles(allowed_roles)
        if record["kind"] == "main" and updated["allowed_roles"] != list(ALL_ROLES):
            raise ConversationError("conversation_invalid", "the main room must remain accessible to all roles")
    updated["version"] = expected_version + 1
    updated["updated_at"] = _utcnow()
    updated["updated_by"] = _identifier(actor_id, "actor_id")
    if expected_version == 0:
        # Only virtual main has version zero. INSERT OR IGNORE makes a racing
        # first edit a version conflict, never an overwrite of its winner.
        updated["created_at"] = updated["updated_at"]
        updated["created_by"] = updated["updated_by"]
        cursor = conn.execute(
            "INSERT OR IGNORE INTO conversations (%s) VALUES (%s)" % (
                _COLUMNS, ",".join("?" for _ in _FIELDS)),
            tuple(_json(updated[field]) if field in ("allowed_roles", "participants")
                  else updated[field] for field in _FIELDS))
    else:
        cursor = conn.execute(
            "UPDATE conversations SET name=?, purpose=?, usage_guidance=?, allowed_roles=?, "
            "updated_by=?, updated_at=?, version=? WHERE project_id=? AND conversation_id=? AND version=?",
            (updated["name"], updated["purpose"], updated["usage_guidance"],
             _json(updated["allowed_roles"]), updated["updated_by"], updated["updated_at"],
             updated["version"], record["project_id"], record["conversation_id"], expected_version))
    if cursor.rowcount != 1:
        raise ConversationError("conversation_conflict", "metadata version changed; reload before updating", 409)
    return updated


def put_message(conn, project_id, event_id, conversation_id, payload):
    """Store one immutable private payload after the host authorizes the write.

    The host's ledger event must contain only opaque conversation/message
    references. An identical retry is safe; a different payload for the same
    event is a conflict. This function does not append the ledger event.
    """
    project_id = _identifier(project_id, "project_id")
    event_id = _identifier(event_id, "event_id")
    conversation_id = normalize_conversation_id(conversation_id)
    if conversation_id == MAIN_CONVERSATION_ID:
        raise ConversationError("conversation_invalid", "main messages use the existing room ledger")
    if get_raw(conn, project_id, conversation_id) is None:
        raise _not_found()
    if not isinstance(payload, dict):
        raise ConversationError("conversation_invalid", "message payload must be an object")
    payload = dict(payload)
    if "conversation_id" in payload and payload["conversation_id"] != conversation_id:
        raise ConversationError("conversation_invalid", "message conversation does not match")
    payload["conversation_id"] = conversation_id
    try:
        encoded = _json(payload)
        if len(encoded.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ConversationError("conversation_invalid", "message payload is not bounded JSON") from None
    cursor = conn.execute(
        "INSERT OR IGNORE INTO conversation_messages "
        "(project_id,event_id,conversation_id,payload_json) VALUES (?,?,?,?)",
        (project_id, event_id, conversation_id, encoded))
    if cursor.rowcount != 1:
        existing = conn.execute(
            "SELECT conversation_id,payload_json FROM conversation_messages WHERE project_id=? AND event_id=?",
            (project_id, event_id)).fetchone()
        if existing is None or tuple(existing) != (conversation_id, encoded):
            raise ConversationError("conversation_conflict", "message event already has a different payload", 409)
    # Return detached JSON values, never references into the caller's objects.
    return json.loads(encoded)


def get_message_payload(conn, project_id, event_id):
    """Internal hydration only: the host must authorize this event first."""
    project_id = _identifier(project_id, "project_id")
    event_id = _identifier(event_id, "event_id")
    row = conn.execute(
        "SELECT conversation_id,payload_json FROM conversation_messages WHERE project_id=? AND event_id=?",
        (project_id, event_id)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[1])
        if not isinstance(payload, dict) or payload.get("conversation_id") != row[0]:
            raise ValueError
        return payload
    except (ValueError, TypeError):
        raise ConversationError("conversation_invalid_state", "invalid stored message payload", 500) from None
