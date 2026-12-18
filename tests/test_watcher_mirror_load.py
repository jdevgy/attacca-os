"""The verified offline mirror costs what changes, not what is stored.

A mirror is fully validated once per process and again whenever the file is
not the one this process verified or wrote; a poll or a sync that finds
nothing new does not open it; an advance writes it once and does not read it.
Mirrors here are generated from made-up hash-chained ledger records and the
projection a host would serve for them (``MirrorFixture``); the suite uses a
small one, ``tests/bench_watcher_load.py`` a large one.
"""

import contextlib
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import offline_sync as offline  # noqa: E402
import sync_protocol as protocol  # noqa: E402

PROJECT = "sample"
SERVER_URL = "https://attacca.example.test"
GENERATED_AT = "2026-01-02T03:04:05.000Z"
ACTOR = PROJECT + ".director.codex"
OWNER = "usr_example"
_WORDS = (
    "amber basil cedar delta ember fable garnet harbor indigo juniper "
    "kestrel lantern meadow nectar orchard pepper quarry raven saffron "
    "thistle umber violet willow xenon yarrow zephyr anchor beacon canyon "
    "drift echo fjord glacier hollow island jetty").split()
_TEXT = " ".join(_WORDS * 400)


def _text(seed, size):
    """Deterministic filler text of exactly ``size`` characters."""
    start = (seed * 37) % (len(_TEXT) - 1)
    value = _TEXT[start:] + " " + _TEXT
    while len(value) < size:
        value += " " + _TEXT
    value = value[:size]
    if seed % 5 == 0 and size > 16:
        # Some non-ASCII text, so encoders and escapes are exercised too.
        value = value[:size - 9] + " café ✓·"
    return value


def _created_at(seq):
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc) \
        + timedelta(seconds=13 * seq)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sample_scope():
    return {
        "server_id": "srv_example", "project_id": PROJECT,
        "principal_id": OWNER, "actor_id": ACTOR, "actor_type": "agent",
        "role": "director",
    }


class MirrorFixture:
    """A made-up identity mirror of any size.

    ``events`` hash-chained room messages (each with ``body_bytes`` of text)
    and a projection sized with them: the room and the log follow the head;
    tasks, decisions, handoff histories, chat messages and the rest are fixed
    for one fixture, so a delta that carries the room, the log and the inbox
    cursor brings an older mirror exactly to the head snapshot.
    """

    def __init__(self, events=40, body_bytes=300):
        self.scope = sample_scope()
        self.capabilities = protocol.current_projection_capabilities()
        self.visibility = protocol.visibility_fingerprint(
            self.scope, {"role": "director", "generation": 0})
        self.body_bytes = int(body_bytes)
        self.events = []
        self.records = []
        actors = (ACTOR, PROJECT + ".worker.claude.bo",
                  PROJECT + ".advisor.kimi.cy")
        previous = protocol.GENESIS_HASH
        for seq in range(1, int(events) + 1):
            event = self._event(seq, previous, actors[seq % len(actors)],
                                _text(seq, self.body_bytes))
            self.events.append(event)
            self.records.append(protocol.make_visible_record(event))
            previous = event["hash"]
        self._static = self._static_projection(len(self.events))
        self._snapshots = {}

    @classmethod
    def sized(cls, megabytes, body_bytes=1800):
        """A fixture whose head snapshot is about ``megabytes`` MB."""
        probe = cls(events=40, body_bytes=body_bytes)
        per_event = len(protocol.canonical_json_bytes(probe.snapshot())) / 40.0
        return cls(events=max(40, int(megabytes * 1e6 / per_event)),
                   body_bytes=body_bytes)

    @staticmethod
    def _event(seq, previous, actor, body):
        payload = {"body": body, "conversation_id": "main", "msg_type": "chat"}
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"))
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        value = {
            "event_id": "ev_%06d" % seq, "project_id": PROJECT, "seq": seq,
            "actor_id": actor, "actor_type": "agent", "owner": OWNER,
            "event_type": "room.message", "payload": payload,
            "payload_json": payload_json, "payload_hash": payload_hash,
            "prev_hash": previous, "hash_version": 2, "context_version": seq,
            "base_revision": "0000000", "git_branch": "main",
            "device_id": "device-example", "task_id": None,
            "created_at": _created_at(seq),
        }
        material = "|".join([
            previous, payload_hash, PROJECT, str(seq), "room.message", actor,
            value["created_at"], "agent", OWNER, str(seq), "0000000", "main",
            "device-example", ""])
        value["hash"] = hashlib.sha256(material.encode("utf-8")).hexdigest()
        return value

    def _static_projection(self, count):
        size = self.body_bytes
        history = [{
            "project_id": PROJECT, "actor_id": ACTOR, "version": version,
            "content": {"objective": _text(version, size),
                        "status": _text(version + 1, size // 2)},
            "updated_by": ACTOR, "updated_owner": OWNER,
            "updated_at": _created_at(version), "event_id": "ev_h%04d" % version,
            "legacy_source_version": None,
        } for version in range(1, 2 + count // 400)]
        role_scope = {
            "project_id": PROJECT, "version": 1, "content": _text(3, size),
            "updated_by": ACTOR, "updated_owner": OWNER,
            "updated_at": _created_at(1), "event_id": "ev_rs0001",
        }
        return {
            "project": {"project_id": PROJECT, "name": "Sample",
                        "lead_director": ACTOR},
            "handoffs": history,
            "identity_handoffs": [dict(row) for row in history],
            "project_handoffs": [{
                "project_id": PROJECT, "version": version,
                "content": {"objective": _text(version + 7, size)},
                "updated_by": ACTOR, "updated_at": _created_at(version),
            } for version in range(1, 2 + count // 800)],
            "role_scopes": [dict(role_scope, role="director"),
                            dict(role_scope, role="lead_director")],
            "rules": [
                {"project_id": PROJECT, "rule_id": "R-1", "scope": "everyone",
                 "enabled": 1, "priority": 1, "body": _text(11, 200)},
                {"project_id": PROJECT, "rule_id": "R-2", "scope": "director",
                 "enabled": 1, "priority": 2, "body": _text(12, 200)},
            ],
            "tasks": [{
                "project_id": PROJECT, "task_id": "T-%d" % number,
                "title": _text(number, 60), "status": "queued",
                "description": _text(number + 3, size // 4),
            } for number in range(1, 2 + count // 15)],
            "decisions": [{
                "project_id": PROJECT, "decision_id": "D-%d" % number,
                "title": _text(number, 60), "status": "accepted",
                "body": _text(number + 5, size // 3),
            } for number in range(1, 2 + count // 40)],
            "agents": [
                {"project_id": PROJECT, "agent_id": ACTOR, "role": "director"},
                {"project_id": PROJECT,
                 "agent_id": PROJECT + ".worker.claude.bo", "role": "worker"},
                {"project_id": PROJECT,
                 "agent_id": PROJECT + ".advisor.kimi.cy", "role": "advisor"},
            ],
            "persona_reservations": [
                {"project_id": PROJECT, "persona": "bo", "persona_name": "Bo",
                 "reserved_at": "2026-01-01T00:00:00.000Z"},
                {"project_id": PROJECT, "persona": "cy", "persona_name": "Cy",
                 "reserved_at": "2026-01-01T00:00:01.000Z"},
            ],
            "bridges": [],
            "inbox_cursor": {"actor_id": ACTOR, "last_read_seq": 0},
            "task_plans": [],
            "actor_aliases": [],
            "conversations": [
                {"project_id": PROJECT, "conversation_id": "main",
                 "kind": "main", "version": 0, "name": "Main",
                 "purpose": "Everyone", "usage_guidance": "",
                 "allowed_roles": ["director", "advisor", "worker", "human"],
                 "participants": []},
                {"project_id": PROJECT, "conversation_id": "g-leads",
                 "kind": "group", "version": 1, "name": "Leads",
                 "purpose": "Directors", "usage_guidance": _text(9, 120),
                 "allowed_roles": ["director", "human"], "participants": []},
            ],
            "conversation_messages": [{
                "project_id": PROJECT, "conversation_id": "g-leads",
                "event_id": "cm_%05d" % number, "seq": number, "actor": ACTOR,
                "actor_type": "agent", "body": _text(number + 13, size // 4),
                "msg_type": "chat", "mentions": [],
            } for number in range(1, 2 + count // 12)],
        }

    def cursor(self, upto):
        if not upto:
            return protocol.make_cursor(0, protocol.GENESIS_HASH, 0)
        event = self.events[upto - 1]
        return protocol.make_cursor(event["seq"], event["hash"],
                                    event["context_version"])

    def head_seq(self):
        return len(self.events)

    def projection(self, upto=None):
        upto = self.head_seq() if upto is None else upto
        value = dict(self._static)
        value["room_messages"] = [{
            "project_id": PROJECT, "seq": event["seq"],
            "event_id": event["event_id"], "actor_id": event["actor_id"],
            "body": event["payload"]["body"], "conversation_id": "main",
            "created_at": event["created_at"],
        } for event in self.events[:upto]]
        value["full_log"] = [
            "%s %s room.message %s" % (
                event["created_at"], event["actor_id"],
                event["payload"]["body"][:96])
            for event in self.events[:upto]]
        return value

    def snapshot(self, upto=None):
        """The host's snapshot at ``upto`` events (default: the head)."""
        upto = self.head_seq() if upto is None else upto
        if upto not in self._snapshots:
            self._snapshots[upto] = protocol.make_snapshot(
                self.scope, self.visibility, self.cursor(upto),
                self.projection(upto), self.records[:upto],
                generated_at=GENERATED_AT)
        return self._snapshots[upto]

    def engine(self, storage, client="client_a"):
        return offline.OfflineProjectSync(
            Path(storage), SERVER_URL, self.scope, client, "device_" + client,
            visibility_fingerprint=self.visibility,
            projection_capabilities=self.capabilities)


class ProjectorRemote:
    """A remote that answers pulls the way the hosted projector does.

    A window with no record carries the complete projection; a window of new
    room messages carries the room, the log and the inbox cursor whole.
    Answers are built once and kept, so a benchmark can build them before it
    measures.
    """

    DELTA = ("room_messages", "full_log", "inbox_cursor")

    def __init__(self, fixture, head=None):
        self.fixture = fixture
        self.head = fixture.head_seq() if head is None else head
        self.pulls = 0
        self._answers = {}

    def fetch_snapshot(self, allow_scope_change=False):
        return self.fixture.snapshot(self.head)

    def answer(self, start, resources=None):
        key = (start, tuple(resources) if resources is not None else None)
        if key not in self._answers:
            end = min(self.head, start + protocol.MAX_PULL_RECORDS)
            projection = self.fixture.projection(end)
            names = self.DELTA if end > start else tuple(projection)
            if resources is not None:
                names = [name for name in names if name in resources]
            self._answers[key] = protocol.make_pull_result(
                self.fixture.scope, self.fixture.visibility,
                self.fixture.cursor(start), self.fixture.cursor(end),
                self.fixture.cursor(self.head),
                self.fixture.records[start:end],
                {name: projection[name] for name in names},
                generated_at=GENERATED_AT)
        return self._answers[key]

    def pull(self, *, cursor, visibility_fingerprint, limit, resources=None):
        self.pulls += 1
        return self.answer(cursor["event_seq"], resources)


# Every file this process opens while a test records (``open`` audit events
# cover open(), os.open() and the temporary files of a write), and every
# rename (os.replace raises ``os.rename``).
_AUDIT = {"on": False, "open": [], "rename": []}


def _audit(event, args):
    if not _AUDIT["on"]:
        return
    if event == "open" and args:
        _AUDIT["open"].append(str(args[0]))
    elif event == "os.rename" and len(args) > 1:
        _AUDIT["rename"].append(str(args[1]))


sys.addaudithook(_audit)


@contextlib.contextmanager
def audited():
    _AUDIT["open"], _AUDIT["rename"] = [], []
    _AUDIT["on"] = True
    try:
        yield _AUDIT
    finally:
        _AUDIT["on"] = False


def stamps(path):
    details = os.stat(str(path))
    return (details.st_ino, details.st_size, details.st_mtime_ns,
            details.st_ctime_ns)


def wrapper_bytes(wrapper):
    return json.dumps(wrapper, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode(
                          "utf-8") + b"\n"


class MirrorLoadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = MirrorFixture(events=60, body_bytes=300)
        cls.older = cls.fixture.head_seq() - 5
        cls.fixture.snapshot()
        cls.fixture.snapshot(cls.older)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.storage = Path(self.temporary.name) / "offline"
        # Each test starts like a new process: nothing verified yet.  The
        # process keeps mirror content, as the watcher daemon does.
        with offline._VERIFIED_MIRRORS_LOCK:
            offline._VERIFIED_MIRRORS.clear()
        offline.retain_verified_mirror_content(True)
        self.addCleanup(offline.retain_verified_mirror_content, False)
        self.validations = 0
        original = protocol.validate_snapshot

        def counting(*args, **kwargs):
            self.validations += 1
            return original(*args, **kwargs)

        patcher = mock.patch.object(protocol, "validate_snapshot", counting)
        patcher.start()
        self.addCleanup(patcher.stop)

    def installed(self, upto, client="client_a"):
        engine = self.fixture.engine(self.storage, client)
        engine.install_snapshot(self.fixture.snapshot(upto))
        self.validations = 0
        return engine

    def forget(self):
        with offline._VERIFIED_MIRRORS_LOCK:
            offline._VERIFIED_MIRRORS.clear()

    def test_an_idle_poll_and_a_sync_with_nothing_new_do_not_open_the_mirror(self):
        engine = self.installed(self.fixture.head_seq())
        self.forget()
        engine.status()  # the first read in a process validates it in full
        self.assertEqual(self.validations, 1)
        self.validations = 0
        before = stamps(engine.mirror_path)
        remote = ProjectorRemote(self.fixture)
        remote.answer(self.fixture.head_seq())
        with audited() as seen:
            status = engine.status()
            proof = engine.convergence_proof()
            cursor = engine._cursor_locked()
            report = engine.synchronize(remote)
            after_sync = engine.status()
        self.assertEqual(report["status"], "online", report)
        self.assertEqual(remote.pulls, 1)
        path = str(engine.mirror_path)
        self.assertNotIn(path, seen["open"])
        self.assertNotIn(path, seen["rename"])
        self.assertEqual(stamps(engine.mirror_path), before)
        head = self.fixture.cursor(self.fixture.head_seq())
        self.assertEqual(status["mirror_cursor"], head)
        self.assertEqual(cursor, head)
        self.assertEqual(proof["cursor"], head)
        self.assertEqual(after_sync["mirror_cursor"], head)
        self.assertFalse(after_sync["mirror_stale"])
        self.assertEqual(self.validations, 0)

    def test_an_advance_writes_the_mirror_once_and_does_not_read_it(self):
        engine = self.installed(self.older)
        self.forget()
        engine.status()
        self.validations = 0
        remote = ProjectorRemote(self.fixture)
        remote.answer(self.older)
        remote.answer(self.fixture.head_seq())
        with audited() as seen:
            report = engine.synchronize(remote)
        self.assertEqual(report["status"], "online", report)
        self.assertTrue(report["pulled_before"])
        path = str(engine.mirror_path)
        self.assertNotIn(path, seen["open"])
        self.assertEqual(seen["rename"].count(path), 1)
        self.assertEqual(self.validations, 0)
        # The file is the host's head snapshot, as a fresh process reads it.
        stored = json.loads(engine.mirror_path.read_bytes())
        head = self.fixture.snapshot()
        self.assertEqual(protocol.canonical_json_bytes(stored["snapshot"]),
                         protocol.canonical_json_bytes(head))
        self.forget()
        self.assertEqual(engine.status()["mirror_cursor"], head["cursor"])
        self.assertEqual(self.validations, 1)

    def test_a_process_that_is_not_the_watcher_keeps_only_the_header(self):
        offline.retain_verified_mirror_content(False)
        engine = self.installed(self.fixture.head_seq())
        key = str(engine.mirror_path)
        self.assertIsNone(offline._VERIFIED_MIRRORS[key].wrapper)
        self.forget()
        engine.status()
        self.assertEqual(self.validations, 1)
        self.assertIsNone(offline._VERIFIED_MIRRORS[key].wrapper)
        self.validations = 0
        with audited() as seen:
            snapshot = engine.local_snapshot()
            again = engine.local_snapshot()
        # Read back from the bytes it verified: not validated again, not kept.
        self.assertEqual(seen["open"].count(key), 2)
        self.assertEqual(self.validations, 0)
        self.assertIsNone(offline._VERIFIED_MIRRORS[key].wrapper)
        self.assertEqual(snapshot, again)
        self.assertEqual(snapshot["cursor"],
                         self.fixture.cursor(self.fixture.head_seq()))

    def test_turning_retention_off_drops_the_content_kept(self):
        engine = self.installed(self.fixture.head_seq())
        key = str(engine.mirror_path)
        self.assertIsNotNone(offline._VERIFIED_MIRRORS[key].wrapper)
        offline.retain_verified_mirror_content(False)
        self.assertIsNone(offline._VERIFIED_MIRRORS[key].wrapper)
        self.assertEqual(engine.status()["mirror_cursor"],
                         self.fixture.cursor(self.fixture.head_seq()))
        self.assertEqual(self.validations, 0)

    def test_a_mirror_over_the_item_bound_is_refused_as_before(self):
        older = self.fixture.snapshot(self.older)
        head = self.fixture.snapshot()
        # Each snapshot fits the bound; the wrapper around it does not.
        engine = self.fixture.engine(self.storage, "client_a")
        bound = offline._json_node_count(older)
        with mock.patch.object(protocol, "MAX_JSON_ITEMS", bound):
            with self.assertRaises(offline.OfflineSyncError) as raised:
                engine.install_snapshot(older)
        self.assertIs(type(raised.exception), offline.OfflineSyncError)
        self.assertEqual(str(raised.exception),
                         "JSON contains more than %d values" % bound)
        engine = self.installed(self.older)
        remote = ProjectorRemote(self.fixture)
        remote.answer(self.older)
        remote.answer(self.fixture.head_seq())
        bound = offline._json_node_count(head)
        with mock.patch.object(protocol, "MAX_JSON_ITEMS", bound):
            with self.assertRaises(offline.OfflineSyncError) as raised:
                engine.synchronize(remote)
        self.assertIs(type(raised.exception), offline.OfflineSyncError)
        self.assertEqual(str(raised.exception),
                         "JSON contains more than %d values" % bound)
        self.assertEqual(engine.status()["mirror_cursor"],
                         self.fixture.cursor(self.older))

    def test_a_pull_of_another_visibility_is_validated_again(self):
        # The adapter was reset to another visibility after this pull was
        # validated, without the lock: the install validates it again.
        engine = self.installed(self.older)
        pulled = engine._remote_pull(ProjectorRemote(self.fixture),
                                     self.fixture.cursor(self.older))
        stale = dict(pulled, visibility_fingerprint="sha256:" + "2" * 64)
        with self.assertRaises(offline.OfflineMirrorError) as raised:
            engine._install_pull_result(stale, _prevalidated=True)
        self.assertTrue(str(raised.exception).startswith(
            "pull result failed schema-v1/projection-v"), raised.exception)
        self.assertEqual(engine.status()["mirror_cursor"],
                         self.fixture.cursor(self.older))

    def test_a_file_changed_by_another_process_is_validated_in_full_again(self):
        engine = self.installed(self.older)
        engine.status()
        engine.status()
        self.assertEqual(self.validations, 0)  # its own write is verified
        # Another process advances the mirror: a new file.
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from tests.test_watcher_mirror_load import MirrorFixture;"
            "f = MirrorFixture(events=60, body_bytes=300);"
            "f.engine(sys.argv[2], 'client_b').install_snapshot(f.snapshot())")
        subprocess.run([sys.executable, "-c", code, str(ROOT),
                        str(self.storage)], check=True, timeout=120)
        self.assertEqual(engine.status()["mirror_cursor"],
                         self.fixture.cursor(self.fixture.head_seq()))
        self.assertEqual(self.validations, 1)
        engine.status()
        self.assertEqual(self.validations, 1)
        # The same bytes under another inode.
        path = engine.mirror_path
        copy = path.with_name(".copy.tmp")
        copy.write_bytes(path.read_bytes())
        os.replace(str(copy), str(path))
        engine.status()
        self.assertEqual(self.validations, 2)
        # A touch.
        details = os.stat(str(path))
        os.utime(str(path), ns=(details.st_atime_ns,
                                details.st_mtime_ns + 1000))
        engine.status()
        self.assertEqual(self.validations, 3)
        # An in-place edit of the same size with the mtime put back: the
        # change time still moves, so the edit is found and refused.
        details = os.stat(str(path))
        raw = path.read_bytes()
        position = raw.index(b'"room_messages":[') + 40
        replacement = b"Q" if raw[position:position + 1] != b"Q" else b"R"
        with open(str(path), "r+b") as handle:
            handle.seek(position)
            handle.write(replacement)
        os.utime(str(path), ns=(details.st_atime_ns, details.st_mtime_ns))
        self.assertEqual(os.stat(str(path)).st_size, details.st_size)
        with self.assertRaises(offline.OfflineMirrorError):
            engine.status()
        self.assertEqual(self.validations, 4)

    def test_a_corrupt_mirror_is_refused_with_the_former_errors(self):
        engine = self.installed(self.fixture.head_seq())
        engine.status()
        path = engine.mirror_path
        good = path.read_bytes()
        wrapper = json.loads(good)

        def put(data):
            temporary = path.with_name(".put.tmp")
            temporary.write_bytes(data)
            os.replace(str(temporary), str(path))

        cases = []
        broken = dict(wrapper)
        digest = broken["snapshot_sha256"]
        broken["snapshot_sha256"] = ("0" if digest[0] != "0" else "1") \
            + digest[1:]
        cases.append((wrapper_bytes(broken), offline.OfflineMirrorError,
                      "stored snapshot digest mismatch"))
        cases.append((good[:len(good) // 2], offline.OfflineMirrorError,
                      "cannot parse snapshot.json: "))
        tampered = json.loads(good)
        event = tampered["snapshot"]["records"][3]["event"]
        event["payload"]["body"] += "!"
        cases.append((wrapper_bytes(tampered), offline.OfflineMirrorError,
                      "stored identity mirror failed validation: "))
        foreign = dict(wrapper, storage_key="0" * 64)
        cases.append((wrapper_bytes(foreign), offline.OfflineMirrorError,
                      "identity mirror storage key mismatch"))
        for data, error_class, message in cases:
            with self.subTest(message=message):
                put(data)
                for _ in range(2):  # a refusal is never remembered as valid
                    with self.assertRaises(error_class) as caught:
                        engine.status()
                    self.assertTrue(str(caught.exception).startswith(message),
                                    str(caught.exception))
        put(good)
        self.assertEqual(engine.status()["mirror_cursor"],
                         self.fixture.cursor(self.fixture.head_seq()))

    def test_the_one_pass_writer_writes_the_former_writers_bytes(self):
        engine = self.installed(self.fixture.head_seq())
        snapshot = self.fixture.snapshot()
        fixed = "2026-01-02T03:04:06.000Z"
        with mock.patch.object(offline, "_utc_now", lambda: fixed):
            for reason in (None, "fixture reset"):
                header, data = engine._encode_mirror(snapshot, reason)
                former = offline._canonical_bytes(
                    engine._mirror_wrapper(snapshot, reason),
                    max_bytes=protocol.MAX_SNAPSHOT_BYTES + 1024 * 1024) + b"\n"
                self.assertEqual(data, former)
                self.assertEqual(header["snapshot_sha256"],
                                 hashlib.sha256(protocol.canonical_json_bytes(
                                     snapshot)).hexdigest())
            engine.install_snapshot(snapshot, reset=True,
                                    reset_reason="fixture reset")
        self.assertEqual(engine.mirror_path.read_bytes(), former)

    def _former_merge(self, engine, result):
        """What 0.5.16 did with one validated pull: make_snapshot, then
        install_snapshot's identity validation of the merged snapshot."""
        wrapper = json.loads(engine.mirror_path.read_bytes())
        stored = wrapper["snapshot"]
        projection = dict(stored["projection"])
        projection.update(json.loads(json.dumps(result["changes"])))
        try:
            advanced = protocol.make_snapshot(
                engine.scope, engine.visibility_fingerprint,
                result["next_cursor"], projection,
                list(stored["records"]) + list(result["records"]),
                generated_at=result["generated_at"])
        except protocol.SyncProtocolError as error:
            return ("OfflineMirrorError",
                    "merged pull projection failed validation: %s" % error)
        try:
            engine._validate_snapshot_for_identity(advanced)
        except offline.OfflineSyncError as error:
            return (type(error).__name__, str(error))
        return ("ok", protocol.canonical_json_bytes(advanced))

    def test_a_merged_pull_gets_the_full_validations_verdict(self):
        fixture = self.fixture
        stored = fixture.projection(self.older)
        head = fixture.head_seq()
        records = fixture.records[self.older:head]
        orphan = dict(stored["conversation_messages"][0],
                      conversation_id="g-gone", event_id="cm_99999")
        group_only = [row for row in stored["conversations"]
                      if row["kind"] == "main"]
        cases = {
            "valid": {"room_messages": fixture.projection(head)[
                "room_messages"]},
            "role scope no longer applicable": {
                "project": dict(stored["project"],
                                lead_director=PROJECT + ".director.other")},
            "persona missing from the registry": {
                "agents": stored["agents"] + [{
                    "project_id": PROJECT, "role": "worker",
                    "agent_id": PROJECT + ".worker.codex.dee"}]},
            "handoff alias broken": {
                "identity_handoffs": stored["identity_handoffs"][:-1]},
            "chat message without its conversation": {
                "conversation_messages":
                    stored["conversation_messages"] + [orphan]},
            "conversation removed under its messages": {
                "conversations": group_only},
            "valid with the projection unchanged": {},
        }
        verdicts = {}
        for name, changes in cases.items():
            with self.subTest(case=name):
                self.forget()
                storage = self.storage / name.replace(" ", "-")
                engine = fixture.engine(storage)
                engine.install_snapshot(fixture.snapshot(self.older))
                try:
                    protocol.validate_projection_for_capabilities(
                        changes, fixture.scope, fixture.capabilities,
                        partial=True)
                except protocol.SyncProtocolError as error:
                    self.fail("case %s is refused before the merge: %s" %
                              (name, error))
                result = protocol.validate_pull_result(
                    protocol.make_pull_result(
                        fixture.scope, fixture.visibility,
                        fixture.cursor(self.older), fixture.cursor(head),
                        fixture.cursor(head), records, changes,
                        generated_at=GENERATED_AT))
                former = self._former_merge(engine, result)
                try:
                    engine._install_pull_result(result)
                    stored_now = json.loads(engine.mirror_path.read_bytes())
                    now = ("ok", protocol.canonical_json_bytes(
                        stored_now["snapshot"]))
                except offline.OfflineSyncError as error:
                    now = (type(error).__name__, str(error))
                self.assertEqual(now, former)
                verdicts[name] = now[0] if now[0] == "ok" \
                    else now[1].split(":")[0]
        self.assertEqual(verdicts["valid"], "ok")
        self.assertEqual(
            verdicts["role scope no longer applicable"],
            "identity snapshot failed schema-v1/projection-v%d validation" %
            protocol.PROJECTION_SCHEMA_VERSION)
        self.assertEqual(verdicts["chat message without its conversation"],
                         "merged pull projection failed validation")
        self.assertEqual(
            sum(1 for value in verdicts.values() if value != "ok"), 5,
            verdicts)

    def test_a_pull_with_nothing_new_still_advances_the_confirmation_time(self):
        engine = self.installed(self.fixture.head_seq())
        before = engine.convergence_proof()["mirror_verified_at"]
        written = json.loads(engine.mirror_path.read_bytes())["verified_at"]
        file_stamps = stamps(engine.mirror_path)
        time.sleep(0.01)
        remote = ProjectorRemote(self.fixture)
        self.assertEqual(engine.synchronize(remote)["status"], "online")
        after = engine.convergence_proof()["mirror_verified_at"]
        self.assertTrue(offline._later_timestamp(after, before),
                        (before, after))
        self.assertEqual(engine.status()["mirror_verified_at"], after)
        self.assertEqual(stamps(engine.mirror_path), file_stamps)
        self.assertEqual(json.loads(
            engine.mirror_path.read_bytes())["verified_at"], written)
        # A valid file put in place after that confirmation keeps its own
        # (older) time: the confirmation was of other content.
        time.sleep(0.01)
        placed = json.loads(engine.mirror_path.read_bytes())
        placed["verified_at"] = "2025-12-31T00:00:00.000Z"
        temporary = engine.mirror_path.with_name(".placed.tmp")
        temporary.write_bytes(wrapper_bytes(placed))
        os.replace(str(temporary), str(engine.mirror_path))
        self.assertEqual(engine.convergence_proof()["mirror_verified_at"],
                         "2025-12-31T00:00:00.000Z")

    def test_a_resource_whose_json_changed_at_the_same_cursor_is_stored(self):
        same = offline._same_json
        self.assertFalse(same(True, 1))
        self.assertFalse(same(1, 1.0))
        self.assertFalse(same({"a": [1, True]}, {"a": [1, 1]}))
        self.assertTrue(same({"a": [1, {"b": None}]}, {"a": [1, {"b": None}]}))
        self.assertFalse(same(offline._MISSING, None))
        engine = self.installed(self.fixture.head_seq())
        head = self.fixture.cursor(self.fixture.head_seq())
        rules = json.loads(json.dumps(self.fixture.projection()["rules"]))
        rules[0]["priority"] = 1.0
        before = stamps(engine.mirror_path)
        for expect_write in (True, False):
            result = protocol.make_pull_result(
                self.fixture.scope, self.fixture.visibility, head, head, head,
                [], {"rules": rules}, generated_at=GENERATED_AT)
            self.assertTrue(engine._install_pull_result(result))
            after = stamps(engine.mirror_path)
            self.assertEqual(after != before, expect_write)
            before = after
        self.assertIs(type(engine.read_section("rules")[0]["priority"]), float)

    def test_a_mirror_failing_this_clients_check_is_not_revalidated(self):
        self.installed(self.fixture.head_seq())
        self.forget()
        other = offline.OfflineProjectSync(
            self.storage, SERVER_URL, self.fixture.scope, "client_c",
            "device_c", visibility_fingerprint="sha256:" + "1" * 64,
            projection_capabilities=self.fixture.capabilities)
        for _ in range(3):
            with self.assertRaises(offline.OfflineVisibilityChangedError):
                other.status()
        self.assertEqual(self.validations, 1)
        pinned = self.fixture.engine(self.storage, "client_d")
        self.assertEqual(pinned.status()["mirror_cursor"],
                         self.fixture.cursor(self.fixture.head_seq()))
        self.assertEqual(self.validations, 1)


def load_hook(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "hooks" / "session_start.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = load_hook("attacca_watcher_mirror_load_hook")


class BusyHeartbeatTest(unittest.TestCase):
    """The daemon's heartbeat while one long loop pass runs."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        environment = mock.patch.dict(os.environ, {
            "HOME": str(root / "home"),
            "ATTACCA_WATCHER_DIR": str(root / "watcher")})
        environment.start()
        self.addCleanup(environment.stop)
        self.path = hook._watcher_state_path()
        hook._write_state(self.path, {"subscriptions": {"fake": {}}})

    def run_loop(self, tick_seconds, busy_heartbeat, busy=0.3, stall=30.0):
        marks = {}

        def slow_tick(key, now=None, **options):
            marks["start"] = time.time()
            time.sleep(tick_seconds)
            marks["end"] = time.time()

        samples = []
        done = threading.Event()

        def sample():
            while not done.is_set():
                daemon = hook._read_state(self.path).get("daemon") or {}
                if daemon.get("heartbeat_at_epoch"):
                    samples.append((time.time(),
                                    float(daemon["heartbeat_at_epoch"]),
                                    daemon.get("heartbeat_source")))
                time.sleep(0.02)

        patches = [
            mock.patch.object(hook, "WATCHER_BUSY_HEARTBEAT_SECONDS", busy),
            mock.patch.object(hook, "WATCHER_BUSY_HEARTBEAT_CHECK_SECONDS",
                              0.05),
            mock.patch.object(hook, "WATCHER_PROGRESS_STALL_SECONDS", stall),
            mock.patch.object(hook, "_watcher_tick", slow_tick),
            mock.patch.object(hook, "_prune_missing_watcher_subscriptions",
                              lambda now=None: {"observed": [], "removed": []}),
            mock.patch.object(hook, "_prune_stale_and_duplicate_subscriptions",
                              lambda source=None: None),
            mock.patch.object(hook, "_rearm_latched_subscriptions",
                              lambda source=None: []),
        ]
        for patcher in patches:
            patcher.start()
        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        try:
            result = hook._watcher_daemon_loop(
                ROOT, "nonce-test", wait=lambda seconds: time.sleep(0.01),
                clock=time.time, max_ticks=1,
                launch_identity=hook._watcher_launch_identity_for_root(ROOT),
                busy_heartbeat=busy_heartbeat)
            stopped = hook._read_state(self.path).get("daemon") or {}
            time.sleep(0.4)
        finally:
            done.set()
            sampler.join()
            for patcher in reversed(patches):
                patcher.stop()
        later = hook._read_state(self.path).get("daemon") or {}
        during = [(at, beat, source) for at, beat, source in samples
                  if marks["start"] <= at <= marks["end"]]
        return result, during, marks, stopped, later

    def test_a_long_pass_keeps_the_heartbeat_fresh_and_stops_with_the_loop(self):
        result, during, marks, stopped, later = self.run_loop(1.6, True)
        self.assertEqual(result["ticks"], 1)
        self.assertTrue(during)
        self.assertLess(max(at - beat for at, beat, _ in during), 0.9)
        self.assertIn("busy_loop", {source for _, _, source in during})
        # The stop record is the last word: no beat follows it.
        self.assertFalse(stopped.get("running"))
        self.assertEqual(later, stopped)

    def test_without_the_helper_the_age_grows_with_the_pass(self):
        _, during, _, _, _ = self.run_loop(1.6, False)
        self.assertGreater(max(at - beat for at, beat, _ in during), 1.2)

    def test_a_hung_pass_goes_stale(self):
        _, during, marks, _, _ = self.run_loop(3.0, True, busy=0.2, stall=0.8)
        busy = sorted({beat for _, beat, source in during
                       if source == "busy_loop"})
        self.assertTrue(busy, "it beats while the stall limit allows")
        self.assertLess(busy[-1] - marks["start"], 0.8 + 0.4)
        self.assertGreater(max(at - beat for at, beat, _ in during), 1.5)

    def test_only_the_running_daemon_keeps_mirror_content(self):
        seen = []

        def tick(key, now=None, **options):
            seen.append(hook._watcher_sync_modules()[1]._RETAIN_VERIFIED_CONTENT)

        patches = [
            mock.patch.object(hook, "_watcher_tick", tick),
            mock.patch.object(hook, "_prune_missing_watcher_subscriptions",
                              lambda now=None, **options: {
                                  "observed": [], "removed": []}),
            mock.patch.object(hook, "_prune_stale_and_duplicate_subscriptions",
                              lambda source=None: None),
            mock.patch.object(hook, "_rearm_latched_subscriptions",
                              lambda source=None: []),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertFalse(
            hook._watcher_sync_modules()[1]._RETAIN_VERIFIED_CONTENT)
        hook._watcher_daemon_loop(
            ROOT, "nonce-retain", wait=lambda seconds: None, clock=time.time,
            max_ticks=1,
            launch_identity=hook._watcher_launch_identity_for_root(ROOT),
            busy_heartbeat=False)
        self.assertEqual(seen, [True])
        self.assertFalse(
            hook._watcher_sync_modules()[1]._RETAIN_VERIFIED_CONTENT)

    def test_a_dead_daemon_beats_no_more(self):
        code = "\n".join([
            "import sys, time",
            "from pathlib import Path",
            "from unittest import mock",
            "sys.path.insert(0, sys.argv[1])",
            "from tests.test_watcher_mirror_load import load_hook",
            "hook = load_hook('attacca_watcher_dead_daemon_hook')",
            "root = Path(sys.argv[1])",
            "hook.WATCHER_BUSY_HEARTBEAT_SECONDS = 0.2",
            "hook.WATCHER_BUSY_HEARTBEAT_CHECK_SECONDS = 0.05",
            "hook._watcher_tick = lambda key, now=None, **kw: time.sleep(60)",
            "hook._prune_missing_watcher_subscriptions = "
            "lambda now=None: {'observed': [], 'removed': []}",
            "hook._prune_stale_and_duplicate_subscriptions = "
            "lambda source=None: None",
            "hook._rearm_latched_subscriptions = lambda source=None: []",
            "print('ready', flush=True)",
            "hook._watcher_daemon_loop(root, 'nonce-dead', "
            "wait=lambda s: time.sleep(0.01), clock=time.time, max_ticks=1, "
            "launch_identity=hook._watcher_launch_identity_for_root(root), "
            "busy_heartbeat=True)",
        ])
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(ROOT)], env=dict(os.environ),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            time.sleep(1.5)
            alive = hook._read_state(self.path)["daemon"]
            self.assertTrue(alive.get("running"))
            self.assertLess(time.time() - alive["heartbeat_at_epoch"], 0.8)
            child.send_signal(signal.SIGKILL)
            child.wait(timeout=30)
            dead_at = time.time()
            time.sleep(1.0)
            dead = hook._read_state(self.path)["daemon"]
            self.assertLessEqual(dead["heartbeat_at_epoch"], dead_at)
            self.assertGreater(time.time() - dead["heartbeat_at_epoch"], 0.9)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=30)
            child.stdout.close()
            child.stderr.close()


if __name__ == "__main__":
    unittest.main()
