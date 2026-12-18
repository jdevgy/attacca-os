"""Bounded, conversation-scoped chat files stored with the SQLite database.

This module has no filesystem or network side effects and does not import the
application. Callers supply a trusted authorization callback accepting
``(project_id, conversation_id, actor_id, operation)`` and returning exactly
``True`` when current access is allowed. Uploads and message links use ``write``;
metadata and downloads use ``read``. The caller binds the actor and operator to
its authenticated request; neither identity is inferred from file input.

Settings are server policy: callers must enforce their existing administrator
guard before ``settings_set``. No setting is written merely by opening an old
database. Bytes never appear in metadata, events, or automatic JSON projections.
Format checks recognize supported file structures; they are not malware scans.
"""

import base64
import binascii
import hashlib
import json
import re
import secrets
import sqlite3
import struct
import unicodedata
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone


DEFAULT_MAX_BYTES = 10 * 1024 * 1024
MAX_BYTES_HARD = 64 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 10
DEFAULT_ALLOWED_EXTENSIONS = ("md", "txt", "pdf", "png", "jpg", "jpeg", "webp")
CONTENT_TYPES = {
    "md": "text/markdown", "txt": "text/plain", "pdf": "application/pdf",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "webp": "image/webp",
}
SUPPORTED_EXTENSIONS = tuple(sorted(CONTENT_TYPES))
_SETTING_KEYS = {"max_bytes", "allowed_extensions"}
_ID_RE = re.compile(r"att_[A-Za-z0-9_-]{32}\Z", re.ASCII)
_BASE64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_META_COLUMNS = (
    "attachment_id", "project_id", "conversation_id", "filename", "content_type",
    "size_bytes", "sha256", "uploaded_at", "uploaded_by", "uploaded_actor_type",
    "owner", "git_branch", "git_revision", "device_id",
)
_ATTACHED_SQL = (
    "EXISTS (SELECT 1 FROM chat_attachment_links l WHERE "
    "l.project_id=a.project_id AND l.attachment_id=a.attachment_id)"
)


class AttachmentError(ValueError):
    """Invalid attachment input, policy, or stored content."""


class AttachmentPermissionError(AttachmentError):
    """Current conversation access was not granted."""


class AttachmentNotFoundError(AttachmentError):
    """No attachment is visible in this exact scope."""


@contextmanager
def _atomic(conn):
    # SAVEPOINT never commits the caller's message transaction. When no outer
    # transaction exists, releasing it commits only this operation.
    name = "attachment_" + secrets.token_hex(8)
    conn.execute("SAVEPOINT " + name)
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO " + name)
        conn.execute("RELEASE " + name)
        raise
    else:
        conn.execute("RELEASE " + name)


def init_schema(conn):
    """Add tables idempotently without committing or rewriting existing data."""
    with _atomic(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS chat_attachments (
            attachment_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL DEFAULT 'main',
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0 AND size_bytes <= 67108864),
            sha256 TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            uploaded_by TEXT NOT NULL,
            uploaded_actor_type TEXT NOT NULL,
            owner TEXT,
            git_branch TEXT,
            git_revision TEXT,
            device_id TEXT,
            content BLOB NOT NULL CHECK(typeof(content) = 'blob' AND length(content) = size_bytes),
            PRIMARY KEY(project_id, attachment_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS chat_attachment_links (
            project_id TEXT NOT NULL,
            attachment_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            PRIMARY KEY(project_id, attachment_id, event_id),
            FOREIGN KEY(project_id, attachment_id)
                REFERENCES chat_attachments(project_id, attachment_id)
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS chat_attachments_scope "
                     "ON chat_attachments(project_id, conversation_id, uploaded_by)")
        conn.execute("CREATE INDEX IF NOT EXISTS chat_attachment_links_event "
                     "ON chat_attachment_links(project_id, event_id)")
        # Identical to the core table; also allows standalone storage fixtures.
        conn.execute("""CREATE TABLE IF NOT EXISTS server_settings (
            setting_key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")


def _max_bytes(value):
    if type(value) is not int or not 1 <= value <= MAX_BYTES_HARD:
        raise AttachmentError("attachment max_bytes must be an integer from 1 to %d" % MAX_BYTES_HARD)
    return value


def validate_settings(updates):
    """Validate a partial policy; only the implemented formats can be enabled."""
    if not isinstance(updates, dict) or set(updates) - _SETTING_KEYS:
        raise AttachmentError("unknown attachment setting")
    clean = {}
    if "max_bytes" in updates:
        clean["max_bytes"] = _max_bytes(updates["max_bytes"])
    if "allowed_extensions" in updates:
        extensions = updates["allowed_extensions"]
        if not isinstance(extensions, (list, tuple)) or len(extensions) > len(CONTENT_TYPES):
            raise AttachmentError("allowed_extensions must be a list of supported file extensions")
        normalized = []
        for extension in extensions:
            if not isinstance(extension, str) or len(extension) > 8:
                raise AttachmentError("unsupported attachment extension")
            extension = extension.lower()
            if extension.startswith("."):
                extension = extension[1:]
            if extension not in CONTENT_TYPES:
                raise AttachmentError("unsupported attachment extension")
            if extension not in normalized:
                normalized.append(extension)
        clean["allowed_extensions"] = normalized
    return clean


def settings_get(conn):
    """Read effective policy without creating defaults in existing installs."""
    policy = {"max_bytes": DEFAULT_MAX_BYTES,
              "allowed_extensions": list(DEFAULT_ALLOWED_EXTENSIONS)}
    for key, value in conn.execute(
            "SELECT setting_key, value FROM server_settings WHERE "
            "setting_key IN ('attachments.max_bytes','attachments.allowed_extensions')"):
        try:
            policy[key.split(".", 1)[1]] = json.loads(value)
        except (TypeError, ValueError):
            raise AttachmentError("invalid stored attachment policy") from None
    policy = validate_settings(policy)
    policy["hard_max_bytes"] = MAX_BYTES_HARD
    policy["supported_extensions"] = list(SUPPORTED_EXTENSIONS)
    return policy


def settings_set(conn, updates):
    """Persist validated policy changes; the caller must require an admin."""
    clean = validate_settings(updates)
    with _atomic(conn):
        for key, value in clean.items():
            conn.execute(
                "INSERT INTO server_settings(setting_key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(setting_key) DO UPDATE SET "
                "value=excluded.value, updated_at=excluded.updated_at",
                ("attachments." + key, json.dumps(value, separators=(",", ":")), _now()))
        return settings_get(conn)


def decode_base64(value, max_bytes=DEFAULT_MAX_BYTES):
    """Strictly decode a bounded MCP payload, checking size before decoding."""
    limit = _max_bytes(max_bytes)
    if not isinstance(value, str):
        raise AttachmentError("attachment content_base64 must be a string")
    if len(value) > 4 * ((limit + 2) // 3):
        raise AttachmentError("attachment exceeds max_bytes")
    if len(value) % 4:
        raise AttachmentError("invalid attachment base64")
    padding = len(value) - len(value.rstrip("="))
    if padding > 2:
        raise AttachmentError("invalid attachment base64")
    if len(value) // 4 * 3 - padding > limit:
        raise AttachmentError("attachment exceeds max_bytes")
    try:
        # validate=True rejects whitespace, data URLs and nonalphabet bytes.
        content = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise AttachmentError("invalid attachment base64") from None
    if padding:
        # Also reject noncanonical discarded pad bits without re-encoding a
        # potentially 64 MiB file and allocating a second encoded copy.
        last = _BASE64_ALPHABET.find(value[-padding - 1])
        if last < 0 or last & (15 if padding == 2 else 3):
            raise AttachmentError("invalid attachment base64")
    if len(content) > limit:
        raise AttachmentError("attachment exceeds max_bytes")
    return content


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _text(value, label, maximum=512, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise AttachmentError("invalid attachment " + label)
    if any(unicodedata.category(ch).startswith("C") for ch in value):
        raise AttachmentError("invalid attachment " + label)
    return value


def _scope(project_id, conversation_id, actor_id, authorize, operation):
    project_id = _text(project_id, "project")
    conversation_id = _text(conversation_id, "conversation")
    actor_id = _text(actor_id, "actor")
    if not callable(authorize) or authorize(project_id, conversation_id, actor_id, operation) is not True:
        raise AttachmentPermissionError("attachment conversation access denied")
    return project_id, conversation_id, actor_id


def validate_filename(filename):
    """Return a normalized display filename; paths and control bytes are errors."""
    filename = _text(filename, "filename", maximum=255)
    filename = unicodedata.normalize("NFC", filename)
    folded = unicodedata.normalize("NFKC", filename)
    if (len(filename.encode("utf-8")) > 255 or filename != filename.strip()
            or filename.startswith(".") or filename.endswith((".", " "))
            or any(ch in folded for ch in '/\\:<>"|?*')
            or any(unicodedata.category(ch).startswith("C") for ch in folded)):
        raise AttachmentError("attachment filename must be a plain filename without paths or controls")
    if folded.split(".", 1)[0].upper() in {
            "CON", "PRN", "AUX", "NUL", "CLOCK$",
            *["COM%d" % n for n in range(1, 10)],
            *["LPT%d" % n for n in range(1, 10)]}:
        raise AttachmentError("reserved attachment filename")
    if "." not in filename or filename.rsplit(".", 1)[1].lower() not in CONTENT_TYPES:
        raise AttachmentError("unsupported attachment extension")
    return filename


def _png(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset, seen_data = 8, False
    while offset + 12 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        end = offset + 12 + size
        if end > len(data):
            return False
        if zlib.crc32(memoryview(data)[offset + 4:end - 4]) & 0xffffffff != int.from_bytes(data[end - 4:end], "big"):
            return False
        if offset == 8:
            if kind != b"IHDR" or size != 13:
                return False
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", data[offset + 8:end - 4])
            depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if not width or not height or depth not in depths.get(color, ()) or compression or filtering or interlace not in (0, 1):
                return False
        elif kind == b"IHDR":
            return False
        if kind == b"IDAT" and size:
            seen_data = True
        if kind == b"IEND":
            return size == 0 and seen_data and end == len(data)
        offset = end
    return False


def _jpeg(data):
    if not data.startswith(b"\xff\xd8\xff"):
        return False
    offset, frame, scan, entropy = 2, False, False, False
    frame_markers = {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf}
    while offset < len(data):
        if entropy:
            offset = data.find(b"\xff", offset)
            if offset < 0:
                return False
        if data[offset] != 0xff:
            return False
        while offset < len(data) and data[offset] == 0xff:
            offset += 1
        if offset == len(data):
            return False
        marker = data[offset]
        offset += 1
        if entropy and (marker == 0 or 0xd0 <= marker <= 0xd7):
            continue
        entropy = False
        if marker == 0xd9:
            return frame and scan and offset == len(data)
        if marker in (0, 0xd8) or 0xd0 <= marker <= 0xd7:
            return False
        if marker == 1:  # TEM is the other standalone marker.
            continue
        if offset + 2 > len(data):
            return False
        size = int.from_bytes(data[offset:offset + 2], "big")
        end = offset + size
        if size < 2 or end > len(data):
            return False
        if marker in frame_markers:
            if size < 11 or not int.from_bytes(data[offset + 3:offset + 5], "big") or not int.from_bytes(data[offset + 5:offset + 7], "big"):
                return False
            components = data[offset + 7]
            if not 1 <= components <= 4 or size != 8 + 3 * components:
                return False
            frame = True
        if marker == 0xda:
            if not frame or size < 8 or not 1 <= data[offset + 2] <= 4 or size != 6 + 2 * data[offset + 2]:
                return False
            scan, entropy = True, True
        offset = end
    return False


def _webp(data, allow_animation=True):
    if (len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP"
            or int.from_bytes(data[4:8], "little") != len(data) - 8):
        return False
    offset, image = 12, False
    while offset + 8 <= len(data):
        kind = data[offset:offset + 4]
        size = int.from_bytes(data[offset + 4:offset + 8], "little")
        start, end = offset + 8, offset + 8 + size
        first_chunks = (b"VP8 ", b"VP8L", b"VP8X") if allow_animation else (b"VP8 ", b"VP8L", b"ALPH")
        if end + size % 2 > len(data) or (offset == 12 and kind not in first_chunks):
            return False
        if kind == b"VP8 ":
            if size < 10 or data[start] & 1 or data[start + 3:start + 6] != b"\x9d\x01\x2a" or not int.from_bytes(data[start + 6:start + 8], "little") & 0x3fff or not int.from_bytes(data[start + 8:start + 10], "little") & 0x3fff:
                return False
            image = True
        elif kind == b"VP8L":
            if size < 5 or data[start] != 0x2f or data[start + 4] & 0xe0:
                return False
            image = True
        elif kind == b"VP8X":
            if not allow_animation or offset != 12 or size != 10 or data[start] & 0xc1 or data[start + 1:start + 4] != b"\x00\x00\x00":
                return False
        elif kind == b"ANMF":
            if not allow_animation or size < 24:
                return False
            # Animated WebP frames carry their own bounded RIFF subchunks.
            frame = data[start + 16:end]
            if not _webp(b"RIFF" + (len(frame) + 4).to_bytes(4, "little") + b"WEBP" + frame, allow_animation=False):
                return False
            image = True
        offset = end + size % 2
    return image and offset == len(data)


def _validate_content(filename, content, supplied_type):
    extension = filename.rsplit(".", 1)[1].lower()
    expected = CONTENT_TYPES[extension]
    if supplied_type not in (None, ""):
        if not isinstance(supplied_type, str) or len(supplied_type) > 100 or any(ord(ch) < 32 or ord(ch) == 127 for ch in supplied_type):
            raise AttachmentError("invalid attachment content_type")
        parts = supplied_type.lower().split(";", 1)
        # Browsers and binary HTTP clients use octet-stream when they cannot
        # infer a MIME type (notably for Markdown). It makes no type claim;
        # the allowlisted extension and content checks still determine MIME.
        valid_types = {expected, "application/octet-stream"}
        if extension == "md":
            valid_types.add("text/plain")
        if parts[0].strip() not in valid_types or (len(parts) == 2 and (
                extension not in ("md", "txt") or not parts[0].strip().startswith("text/")
                or parts[1].strip() not in (
                    "charset=utf-8", 'charset="utf-8"', "charset=utf8"))):
            raise AttachmentError("attachment content_type does not match the extension")
    if extension in ("md", "txt"):
        try:
            content.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise AttachmentError("text attachments must contain valid UTF-8") from None
        if b"\x00" in content:
            raise AttachmentError("text attachments must not contain NUL bytes")
    elif extension == "pdf":
        if not re.match(br"%PDF-(?:1\.[0-7]|2\.0)[\r\n\t ]", content[:10]) or not content.rstrip(b"\r\n\t\f ").endswith(b"%%EOF"):
            raise AttachmentError("invalid PDF attachment signature")
    elif not {"png": _png, "jpg": _jpeg, "jpeg": _jpeg, "webp": _webp}[extension](content):
        raise AttachmentError("invalid image attachment signature or structure")
    return expected


def upload(conn, project_id, actor_id, actor_type, filename, content, *,
           conversation_id="main", content_type=None, owner=None, authorize,
           git_branch=None, git_revision=None, device_id=None):
    """Store one validated pending file; the uploader alone can read it."""
    project_id, conversation_id, actor_id = _scope(
        project_id, conversation_id, actor_id, authorize, "write")
    if actor_type not in ("agent", "human", "system"):
        raise AttachmentError("invalid attachment actor_type")
    owner = _text(owner, "operator", optional=True)
    git_branch = _text(git_branch, "Git branch", optional=True)
    git_revision = _text(git_revision, "Git revision", optional=True)
    device_id = _text(device_id, "device", optional=True)
    filename = validate_filename(filename)
    policy = settings_get(conn)
    if filename.rsplit(".", 1)[1].lower() not in policy["allowed_extensions"]:
        raise AttachmentError("attachment extension is disabled by server policy")
    if not isinstance(content, (bytes, bytearray, memoryview)):
        raise AttachmentError("attachment content must be bytes")
    size = content.nbytes if isinstance(content, memoryview) else len(content)
    if size > policy["max_bytes"]:
        raise AttachmentError("attachment exceeds max_bytes")
    content = bytes(content)
    content_type = _validate_content(filename, content, content_type)
    metadata = dict(zip(_META_COLUMNS, (
        "att_" + secrets.token_urlsafe(24), project_id, conversation_id, filename,
        content_type, size, hashlib.sha256(content).hexdigest(), _now(), actor_id,
        actor_type, owner, git_branch, git_revision, device_id)))
    with _atomic(conn):
        conn.execute(
            "INSERT INTO chat_attachments (" + ",".join(_META_COLUMNS) + ",content) "
            "VALUES (" + ",".join("?" for _ in range(len(_META_COLUMNS) + 1)) + ")",
            tuple(metadata[key] for key in _META_COLUMNS) + (sqlite3.Binary(content),))
    metadata["attached"] = False
    return metadata


def _attachment_id(value):
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise AttachmentNotFoundError("attachment not found")
    return value


def _visible(conn, project_id, conversation_id, actor_id, attachment_id, include_content=False):
    columns = ",".join("a." + key for key in _META_COLUMNS)
    cursor = conn.execute(
        "SELECT " + columns + "," + _ATTACHED_SQL + " AS attached" +
        (",a.content" if include_content else "") +
        " FROM chat_attachments a WHERE a.project_id=? AND a.conversation_id=? "
        "AND a.attachment_id=? AND (a.uploaded_by=? OR " + _ATTACHED_SQL + ")",
        (project_id, conversation_id, _attachment_id(attachment_id), actor_id))
    row = cursor.fetchone()
    if row is None:
        raise AttachmentNotFoundError("attachment not found")
    result = dict(zip((column[0] for column in cursor.description), row))
    result["attached"] = bool(result["attached"])
    return result


def get_metadata(conn, project_id, actor_id, attachment_id, *, conversation_id="main", authorize):
    """Return only metadata after current project/conversation authorization."""
    project_id, conversation_id, actor_id = _scope(
        project_id, conversation_id, actor_id, authorize, "read")
    return _visible(conn, project_id, conversation_id, actor_id, attachment_id)


def download(conn, project_id, actor_id, attachment_id, *, conversation_id="main", authorize):
    """Return ``(metadata, bytes)``; transport must force download and nosniff."""
    project_id, conversation_id, actor_id = _scope(
        project_id, conversation_id, actor_id, authorize, "read")
    metadata = _visible(conn, project_id, conversation_id, actor_id, attachment_id, True)
    content = bytes(metadata.pop("content"))
    if len(content) != metadata["size_bytes"] or hashlib.sha256(content).hexdigest() != metadata["sha256"]:
        raise AttachmentError("attachment content integrity check failed")
    return metadata, content


def validate_links(conn, project_id, actor_id, attachment_ids, *, conversation_id="main", authorize):
    """Validate an uploader's references in one exact conversation."""
    project_id, conversation_id, actor_id = _scope(
        project_id, conversation_id, actor_id, authorize, "write")
    if not isinstance(attachment_ids, (list, tuple)) or len(attachment_ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise AttachmentError("attachment_ids must be a list of at most %d IDs" % MAX_ATTACHMENTS_PER_MESSAGE)
    ids = [_attachment_id(value) for value in attachment_ids]
    if len(ids) != len(set(ids)):
        raise AttachmentError("attachment_ids must not contain duplicates")
    metadata = []
    for attachment_id in ids:
        item = _visible(conn, project_id, conversation_id, actor_id, attachment_id)
        if item["uploaded_by"] != actor_id:
            raise AttachmentNotFoundError("attachment not found")
        metadata.append(item)
    return metadata


def link_attachments(conn, project_id, actor_id, attachment_ids, *, event_id,
                     conversation_id="main", authorize):
    """Link after appending the room event, inside its caller-owned transaction.

    The existing event must belong to the same sender and conversation. Failure
    leaves every link untouched. The outer transaction also rolls back links if
    a later step fails, keeping message delivery and file visibility atomic.
    """
    if not conn.in_transaction:
        raise AttachmentError("attachment linking requires the message transaction")
    metadata = validate_links(conn, project_id, actor_id, attachment_ids,
                              conversation_id=conversation_id, authorize=authorize)
    event_id = _text(event_id, "message event")
    row = conn.execute(
        "SELECT actor_id, event_type, payload FROM events WHERE project_id=? AND event_id=?",
        (project_id, event_id)).fetchone()
    try:
        payload = json.loads(row[2]) if row else None
    except (TypeError, ValueError):
        payload = None
    if (row is None or row[0] != actor_id or row[1] not in ("room.message", "conversation.message")
            or not isinstance(payload, dict)
            or payload.get("conversation_id", "main") != conversation_id
            or payload.get("origin_project") or payload.get("mirrored_to")):
        raise AttachmentError("attachment message does not match its local conversation and sender")
    with _atomic(conn):
        for item in metadata:
            conn.execute(
                "INSERT OR IGNORE INTO chat_attachment_links(project_id,attachment_id,event_id) VALUES(?,?,?)",
                (project_id, item["attachment_id"], event_id))
            item["attached"] = True
    return metadata
