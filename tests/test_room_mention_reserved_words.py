"""Reserved persona words in room messages are prose, not failed mentions.

``default``, ``none`` and ``unassigned`` can never be a persona, so the
registration validator refuses them.  The room mention resolver used to run
every ``@word`` in a message body through that validator, so a message that
merely quoted ``@default`` (a Blade directive, a decorator, a config key)
failed the whole local or bridged send with "persona must be a distinct
name, not 'default'".  These tests keep registration strict while proving
that mention resolution treats such words as ordinary text.

Every database, HOME and server here is temporary and uses an ephemeral
loopback port; nothing contacts a configured Attacca service.
"""

import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path


os.environ["ATTACCA_OWNER"] = ""
ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "attacca_room_mention_reserved_words", ROOT / "attacca.py")
c = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(c)

SOURCE = "recs-engine"
TARGET = "admin-panel"
OTHER = "other-app"
LEGACY_TARGET = "admin-panel.director.claude"
RESERVED_BODIES = (
    "In the Blade switch, the @default branch renders the fallback.",
    "Wrap it as `@default` like the other directives",
    "@Default is not a teammate",
    "returns @None here",
    "@unassigned rows stay hidden",
)


class ReservedMentionWordsTest(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.conn = c.connect(self.root / "attacca.db")
        c.set_current_owner("jack")
        for project_id in (SOURCE, TARGET, OTHER):
            c.project_init(
                self.conn, "setup", "human",
                path=str(self.root / project_id), project_id=project_id,
                name=project_id)
        self.source = self.named(SOURCE, "director", "claude")
        # Target side: a named actor plus pre-persona legacy identities, the
        # shape of an older bridged workspace.
        self.target = self.named(TARGET, "worker", "codex")
        c.agent_register(
            self.conn, TARGET, "web.jack", "human", agent_id=LEGACY_TARGET,
            role="director", runtime="claude", registration_username="jack")
        c.agent_register(
            self.conn, TARGET, "claude", "agent", role="advisor",
            runtime="claude")
        c.bridge_add(
            self.conn, SOURCE, "web.jack", "human", TARGET,
            peer_participation="selected_agents",
            peer_selected_agents=[LEGACY_TARGET])
        c.bridge_add(self.conn, SOURCE, "web.jack", "human", OTHER)

    def tearDown(self):
        c.set_current_owner(None)
        self.conn.close()
        self.temporary.cleanup()

    def named(self, project_id, role, runtime):
        return c.agent_register(
            self.conn, project_id, runtime, "agent", role=role,
            runtime=runtime, canonical_identity=True,
            allocate_persona=True, distinct_identity=True,
            registration_username="jack", authorized_owner_labels=["jack"])

    def last_payload(self, project_id):
        row = self.conn.execute(
            "SELECT payload FROM events WHERE project_id=?"
            " AND event_type='room.message' ORDER BY seq DESC LIMIT 1",
            (project_id,)).fetchone()
        return json.loads(row["payload"])

    def test_reserved_words_in_a_body_never_fail_local_or_bridged_sends(self):
        for body in RESERVED_BODIES:
            for target in (TARGET, OTHER, None):
                with self.subTest(body=body, target=target):
                    sent = c.room_send(
                        self.conn, SOURCE, self.source["agent_id"], "agent",
                        body, target_project=target)
                    self.assertEqual(
                        sent["mirrored_to"], [target] if target else [])
                    payload = self.last_payload(target or SOURCE)
                    self.assertEqual(payload["body"], body)
                    self.assertNotIn("mentions", payload)

    def test_real_mentions_still_resolve_next_to_reserved_words(self):
        persona = self.target["identity"]["persona_name"]
        c.room_send(
            self.conn, SOURCE, self.source["agent_id"], "agent",
            "@%s please check the @default branch" % persona,
            target_project=TARGET)
        self.assertEqual(self.last_payload(TARGET)["mentions"],
                         [self.target["agent_id"]])
        # The exact legacy actor is still addressable by its id.
        c.room_send(
            self.conn, SOURCE, self.source["agent_id"], "agent",
            "@default needs review", mentions=[LEGACY_TARGET],
            target_project=TARGET)
        self.assertEqual(self.last_payload(TARGET)["mentions"],
                         [LEGACY_TARGET])
        # Unknown title-cased personas still fail rather than broadcasting.
        with self.assertRaisesRegex(c.AttaccaError, "room_mention_unknown"):
            c.room_send(
                self.conn, SOURCE, self.source["agent_id"], "agent",
                "@Missing please act", target_project=TARGET)

    def test_explicit_reserved_selector_is_an_unknown_mention(self):
        for selector in ("default", "@Default", "none", "@unassigned"):
            with self.subTest(selector=selector):
                with self.assertRaises(c.AttaccaError) as caught:
                    c.room_send(
                        self.conn, SOURCE, self.source["agent_id"], "agent",
                        "please act", mentions=[selector],
                        target_project=TARGET)
                self.assertIn("room_mention_unknown", str(caught.exception))
                self.assertNotIn("persona must", str(caught.exception))

    def test_registration_keeps_refusing_reserved_persona_names(self):
        for value in ("default", "Default", "none", "unassigned"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                        c.AttaccaError, "persona must be a distinct name"):
                    c.normalize_agent_persona(value)
                with self.assertRaisesRegex(
                        c.AttaccaError, "persona must be a distinct name"):
                    c.agent_register(
                        self.conn, SOURCE, "claude", "agent",
                        role="worker", runtime="claude", persona=value,
                        canonical_identity=True,
                        registration_username="jack",
                        authorized_owner_labels=["jack"])

    def test_history_with_reserved_words_never_blocks_new_identities(self):
        for body in RESERVED_BODIES + (
                "see %s.director.claude.default for the old id" % TARGET,):
            c.room_send(
                self.conn, SOURCE, self.source["agent_id"], "agent", body,
                target_project=TARGET)
        created = self.named(TARGET, "advisor", "kimi")
        self.assertEqual(
            c.parse_canonical_agent_id(created["agent_id"], TARGET)["role"],
            "advisor")
        self.assertEqual(c._seed_all_persona_reservations(
            self.conn, force=True), 0)


class ReservedMentionWordsHostedTest(unittest.TestCase):
    """The reported path: hosted MCP room_send with a client key."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db = self.root / "attacca.db"
        self.instance = "claude-install-reserved"
        self.device = "device-reserved"
        conn = c.connect(self.db)
        try:
            c.auth_create_user(
                conn, "jack", "temporary-password", is_admin=True,
                bootstrap=True)
            c.set_current_owner("jack")
            for project_id in (SOURCE, TARGET):
                c.project_init(
                    conn, "web.jack", "human",
                    path=str(self.root / project_id),
                    project_id=project_id, name=project_id)
            user = conn.execute(
                "SELECT * FROM auth_users WHERE username='jack'").fetchone()
            for project_id in (SOURCE, TARGET):
                conn.execute(
                    "INSERT OR IGNORE INTO auth_project_memberships"
                    " (user_id,project_id,granted_at,granted_by)"
                    " VALUES (?,?,?,?)",
                    (user["user_id"], project_id, c.now_iso(), "jack"))
            self.actor = "%s.director.claude.dirac" % SOURCE
            c.agent_register(
                conn, SOURCE, "web.jack", "human", agent_id=self.actor,
                role="director", runtime="claude",
                registration_username="jack")
            c.agent_register(
                conn, TARGET, "web.jack", "human", agent_id=LEGACY_TARGET,
                role="director", runtime="claude",
                registration_username="jack")
            c.bridge_add(conn, SOURCE, "web.jack", "human", TARGET)
            principal = c._auth_principal(
                conn, user, "session", session_hash="reserved-session")
            self.token = c.auth_client_key_create(
                conn, principal, "Reserved words", self.instance,
                memberships=[SOURCE, TARGET],
                device_id=self.device)["token"]
            c.auth_activate(conn, principal, True, enabled=True)
        finally:
            conn.close()
            c.set_current_owner(None)
        self.server = c.AttaccaServer(("127.0.0.1", 0), self.db)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.assertNotEqual(self.server.server_address[1], 4173)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=10)
        self.server.server_close()
        c.set_current_owner(None)
        self.temporary.cleanup()

    def mcp(self, message, session=None):
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.token,
            c.CLIENT_INSTANCE_HEADER: self.instance,
            c.SYNC_DEVICE_HEADER: self.device,
            "X-Attacca-Actor": self.actor,
            "X-Attacca-Actor-Type": "agent",
            "X-Attacca-Project": SOURCE,
        }
        if session:
            headers["Mcp-Session-Id"] = session
        request = urllib.request.Request(
            self.base + "/mcp", data=json.dumps(message).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return (response.headers.get("Mcp-Session-Id"),
                        json.loads(response.read()))
        except urllib.error.HTTPError as error:
            self.fail("hosted MCP refused: %s %s" % (
                error.code, error.read()))

    def test_hosted_bridged_send_quoting_default_is_delivered(self):
        session, initialized = self.mcp({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "reserved", "version": "1"}}})
        self.assertIn("result", initialized, initialized)
        _sid, answer = self.mcp({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "room_send", "arguments": {
                "project": SOURCE, "target_project": TARGET,
                "body": "Use @default in resources/views/panel.blade.php",
            }}}, session=session)
        result = answer["result"]
        self.assertFalse(result.get("isError"), result)
        sent = json.loads(result["content"][0]["text"])
        self.assertEqual(sent["mirrored_to"], [TARGET])


if __name__ == "__main__":
    unittest.main()
