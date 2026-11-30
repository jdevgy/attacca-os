"""Client-key sessions outside a linked checkout, through the real proxy.

A coding client started in a directory that is not a linked checkout (for
example ``~/.attacca``) has no workspace of its own.  Its tool calls may still
name a workspace in ``project``; the connect proxy must then select the one
actor this installation saved for that workspace, or refuse clearly without
guessing.  The hosted server must explain a missing actor precisely instead
of reporting an account-administration refusal.

The hosted server, SQLite database, HOME, device, client key, and machine
bindings are all throwaway fixtures on an ephemeral loopback port.  Nothing
discovers or contacts a configured Attacca service, and the watcher is off.
"""

import importlib.util
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = str(ROOT / "attacca.py")
SPEC = importlib.util.spec_from_file_location(
    "attacca_unlinked_session_routing_runtime", ROOT / "attacca.py")
core = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(core)

RECS = "recs-engine"
ADMIN = "admin-panel"
OTHER = "other-app"
DIRAC = "recs-engine.director.claude.dirac"
CURIE = "recs-engine.worker.claude.curie"
LEGACY_ADMIN = "admin-panel.director.claude"
OTHER_ACTOR = "other-app.director.claude.noether"
FOREIGN = "recs-engine.advisor.claude.hopper"


class UnlinkedSessionRoutingTest(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        # The reported trigger: a session started in ~/.attacca, which is a
        # machine state directory and never a linked checkout.
        self.unlinked = self.home / ".attacca"
        self.unlinked.mkdir(mode=0o700)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.db = self.root / "attacca.db"
        self.client_instance = "claude-install-unlinked"
        self.device_id = "device-unlinked"
        self.processes = []

        conn = core.connect(self.db)
        try:
            core.auth_create_user(
                conn, "owner", "temporary-password", is_admin=True,
                bootstrap=True)
            core.auth_create_user(conn, "jack", "temporary-password")
            core.auth_create_user(conn, "mallory", "temporary-password")
            core.set_current_owner("jack")
            for project_id in (RECS, ADMIN, OTHER):
                core.project_init(
                    conn, "web.owner", "human",
                    path=self.root / project_id, project_id=project_id,
                    name=project_id)
            jack = conn.execute(
                "SELECT * FROM auth_users WHERE username='jack'").fetchone()
            mallory = conn.execute(
                "SELECT * FROM auth_users WHERE username='mallory'"
            ).fetchone()
            for user, projects in ((jack, (RECS, ADMIN, OTHER)),
                                   (mallory, (RECS,))):
                for project_id in projects:
                    conn.execute(
                        "INSERT OR IGNORE INTO auth_project_memberships"
                        " (user_id,project_id,granted_at,granted_by)"
                        " VALUES (?,?,?,?)",
                        (user["user_id"], project_id, core.now_iso(),
                         "owner"))
            for project_id, actor_id, role in (
                    (RECS, DIRAC, "director"),
                    (RECS, CURIE, "worker"),
                    (ADMIN, LEGACY_ADMIN, "director"),
                    (OTHER, OTHER_ACTOR, "director")):
                core.agent_register(
                    conn, project_id, "web.jack", "human",
                    agent_id=actor_id, role=role, runtime="claude",
                    registration_username="jack")
            core.set_current_owner("mallory")
            core.agent_register(
                conn, RECS, "web.mallory", "human", agent_id=FOREIGN,
                role="advisor", runtime="claude",
                registration_username="mallory")
            core.set_current_owner("jack")
            core.bridge_add(conn, RECS, "web.owner", "human", ADMIN)
            principal = core._auth_principal(
                conn, jack, "session", session_hash="unlinked-session")
            created = core.auth_client_key_create(
                conn, principal, "Container Claude", self.client_instance,
                memberships=[RECS, ADMIN, OTHER], device_id=self.device_id)
            self.token = created["token"]
            owner = conn.execute(
                "SELECT * FROM auth_users WHERE username='owner'").fetchone()
            core.auth_activate(
                conn, core._auth_principal(
                    conn, owner, "session", session_hash="owner-session"),
                True, enabled=True)
        finally:
            conn.close()
            core.set_current_owner(None)
        core.write_project_link(self.checkout, RECS)

        self.server = core.AttaccaServer(("127.0.0.1", 0), self.db)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.assertNotEqual(self.server.server_address[1], 4173)
        self.bind(RECS, DIRAC)

    def tearDown(self):
        for process in list(self.processes):
            self._stop_proxy(process)
        self.server.shutdown()
        self.thread.join(timeout=10)
        self.server.server_close()
        core.set_current_owner(None)
        self.temporary.cleanup()

    # -- fixtures ---------------------------------------------------------

    def bind(self, project_id, actor_id, runtime="claude",
             client_instance=None, server_url=None):
        core.machine_actor_binding_set(
            server_url or self.base, project_id, runtime, actor_id,
            client_instance=client_instance or self.client_instance,
            home=self.home)

    def add_raw_binding(self, project_id, actor_id):
        """Write a second entry for the same scope under a foreign key.

        Releases only write one entry per scope, but a hand-edited or older
        config can hold two; the proxy must refuse rather than pick one.
        """
        machine, path = core._read_machine_config(self.home)
        machine.setdefault("actor_bindings", {})["hand-edited"] = {
            "server_url": core._normalize_hosted_server_url(self.base),
            "project_id": project_id, "runtime": "claude",
            "client_instance": self.client_instance, "actor_id": actor_id,
        }
        path.write_text(json.dumps(machine))
        os.chmod(str(path), 0o600)

    def _environment(self, token=True):
        environment = dict(os.environ)
        for name in (
                "CLAUDE_PROJECT_DIR", "CODEX_HOME", "ATTACCA_PROJECT",
                "ATTACCA_CONFIG", "ATTACCA_MACHINE_CONFIG",
                "ATTACCA_CLIENT_INSTANCE_FILE", "ATTACCA_AUTH_REQUIRED",
                "ATTACCA_ACTOR_TYPE"):
            environment.pop(name, None)
        environment.update({
            "HOME": str(self.home),
            "ATTACCA_DB": str(self.db),
            "ATTACCA_URL": self.base,
            "ATTACCA_API_TOKEN": self.token if token else "",
            "ATTACCA_ACTOR": "claude",
            "ATTACCA_OWNER": "jack",
            "ATTACCA_DEVICE_ID": self.device_id,
            "ATTACCA_CLIENT_INSTANCE": self.client_instance,
            "ATTACCA_AUTOSTART": "0",
            "ATTACCA_DISABLE_WATCHER": "1",
            "ATTACCA_CONNECT_TIMEOUT_SECONDS": "5",
            "ATTACCA_WATCHER_DIR": str(self.root / "watcher-disabled"),
        })
        return environment

    def _start_proxy(self, cwd=None, token=True):
        process = subprocess.Popen(
            [sys.executable, SCRIPT, "connect", "--url", self.base],
            cwd=str(cwd or self.unlinked),
            env=self._environment(token=token),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        self.processes.append(process)
        initialized = self._rpc(process, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "unlinked-routing-test", "version": "1"},
        }, request_id=1)
        self.assertIn("result", initialized, initialized)
        process.stdin.write(json.dumps({
            "jsonrpc": "2.0", "method": "notifications/initialized",
        }) + "\n")
        process.stdin.flush()
        return process

    def _stop_proxy(self, process):
        if process not in self.processes:
            return
        try:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        finally:
            for stream in (process.stdout, process.stderr):
                if stream and not stream.closed:
                    stream.close()
            self.processes.remove(process)

    def _rpc(self, process, method, params=None, request_id=10, timeout=20):
        request = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        process.stdin.write(json.dumps(request) + "\n")
        process.stdin.flush()
        readable, _, _ = select.select([process.stdout], [], [], timeout)
        if not readable:
            self.fail("connect proxy produced no reply")
        line = process.stdout.readline()
        self.assertTrue(line, "connect proxy closed stdout before replying")
        response = json.loads(line)
        self.assertEqual(response.get("id"), request_id, response)
        return response

    def _call(self, process, name, arguments=None, request_id=10):
        response = self._rpc(process, "tools/call", {
            "name": name, "arguments": arguments or {},
        }, request_id=request_id)
        self.assertIn("result", response, response)
        return response["result"]

    def _tool(self, process, name, arguments=None, request_id=10):
        result = self._call(process, name, arguments, request_id)
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def _tool_error(self, process, name, arguments=None, request_id=10):
        result = self._call(process, name, arguments, request_id)
        self.assertTrue(result.get("isError"), result)
        return result["content"][0]["text"], result.get("_meta") or {}

    def _raw(self, method, path, headers=None, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers=dict({"Content-Type": "application/json",
                          "Authorization": "Bearer " + self.token,
                          core.CLIENT_INSTANCE_HEADER: self.client_instance,
                          core.SYNC_DEVICE_HEADER: self.device_id},
                         **(headers or {})))
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    # -- proxy routing ----------------------------------------------------

    def test_named_workspace_uses_its_saved_actor_outside_a_checkout(self):
        proxy = self._start_proxy()
        status = self._tool(
            proxy, "attacca_status", {"project": RECS}, request_id=2)
        self.assertEqual(status["you"]["actor_id"], DIRAC)
        self.assertEqual(status["project"], RECS)
        self._tool(proxy, "room_read", {"project": RECS}, request_id=3)
        handoff = self._tool(
            proxy, "get_identity_handoff", {"project": RECS}, request_id=4)
        self.assertEqual(handoff["handoff_actor"], DIRAC)
        sent = self._tool(proxy, "room_send", {
            "project": RECS, "target_project": ADMIN,
            "body": "Bridged hello from an unlinked session",
        }, request_id=5)
        self.assertEqual(sent["mirrored_to"], [ADMIN])
        conn = core.connect(self.db)
        try:
            rows = conn.execute(
                "SELECT project_id,actor_id,actor_type FROM events"
                " WHERE event_type='room.message' ORDER BY project_id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            [tuple(row) for row in rows],
            [(ADMIN, DIRAC, "agent"), (RECS, DIRAC, "agent")])

    def test_missing_binding_is_refused_locally_with_options_and_setup(self):
        proxy = self._start_proxy()
        text, meta = self._tool_error(
            proxy, "attacca_status", {"project": ADMIN}, request_id=2)
        self.assertEqual(meta.get("category"), "actor_selection_required")
        self.assertIn("not in a linked checkout", text)
        self.assertIn("'%s'" % ADMIN, text)
        self.assertIn("%s (%s)" % (RECS, DIRAC), text)
        self.assertIn("/attacca:setup", text)
        self.assertNotIn("client_key_route_denied", text)
        # Refused locally: no hosted reply, so no HTTP status, and nothing
        # was sent under a guessed or anonymous actor.
        self.assertNotIn("http_status", meta)
        # A later call that names a bound workspace still works.
        status = self._tool(
            proxy, "attacca_status", {"project": RECS}, request_id=3)
        self.assertEqual(status["you"]["actor_id"], DIRAC)

    def test_call_without_a_workspace_lists_the_saved_choices(self):
        proxy = self._start_proxy()
        text, meta = self._tool_error(
            proxy, "room_read", {}, request_id=2)
        self.assertEqual(meta.get("category"), "actor_selection_required")
        self.assertIn("must name its workspace in `project`", text)
        self.assertIn("%s (%s)" % (RECS, DIRAC), text)
        self.assertIn("run Attacca setup there", text)

    def test_two_saved_actors_for_one_workspace_are_never_guessed(self):
        self.add_raw_binding(RECS, CURIE)
        proxy = self._start_proxy()
        text, meta = self._tool_error(
            proxy, "attacca_status", {"project": RECS}, request_id=2)
        self.assertEqual(meta.get("category"), "actor_selection_required")
        self.assertIn("never guesses", text)
        self.assertIn(DIRAC, text)
        self.assertIn(CURIE, text)

    def test_bindings_of_another_runtime_install_or_server_are_ignored(self):
        self.bind(OTHER, OTHER_ACTOR.replace(".claude.", ".codex."),
                  runtime="codex")
        self.bind(OTHER, OTHER_ACTOR, client_instance="another-install")
        self.bind(OTHER, OTHER_ACTOR, server_url="http://127.0.0.1:19199")
        self.assertEqual(
            core.machine_actor_bindings_for_client(
                self.base, "claude", client_instance=self.client_instance,
                home=self.home),
            {RECS: [DIRAC]})
        proxy = self._start_proxy()
        text, _meta = self._tool_error(
            proxy, "attacca_status", {"project": OTHER}, request_id=2)
        self.assertIn("no saved claude AI actor for workspace '%s'" % OTHER,
                      text)

    def test_switching_named_workspaces_keeps_each_exact_actor(self):
        self.bind(OTHER, OTHER_ACTOR)
        proxy = self._start_proxy()
        for request_id, project_id, expected in (
                (2, RECS, DIRAC), (3, OTHER, OTHER_ACTOR),
                (4, RECS, DIRAC), (5, OTHER, OTHER_ACTOR)):
            status = self._tool(
                proxy, "attacca_status", {"project": project_id},
                request_id=request_id)
            self.assertEqual(status["you"]["actor_id"], expected)
            self.assertEqual(status["project"], project_id)
        # Each workspace kept its one hosted session (and Drift Guard state)
        # across the switches instead of re-initializing every time.
        with self.server._sessions_lock:
            hosted = [entry[0] for entry in self.server._sessions.values()]
        self.assertEqual(
            sorted((item.authorized_project, item.actor) for item in hosted),
            sorted([(RECS, DIRAC), (OTHER, OTHER_ACTOR)]))
        # A routed call never becomes the implicit workspace of a later call
        # that names none.
        text, _meta = self._tool_error(
            proxy, "attacca_status", {}, request_id=6)
        self.assertIn("must name its workspace", text)

    def test_saved_binding_never_exceeds_what_the_key_may_select(self):
        # A binding naming another account's actor is sent as a selection
        # only; the server's owner check still refuses it.
        machine, path = core._read_machine_config(self.home)
        for record in machine["actor_bindings"].values():
            record["actor_id"] = FOREIGN
        path.write_text(json.dumps(machine))
        os.chmod(str(path), 0o600)
        proxy = self._start_proxy()
        text, meta = self._tool_error(
            proxy, "attacca_status", {"project": RECS}, request_id=2)
        self.assertEqual(meta.get("category"), "authorization_denied")
        self.assertIn("client_actor_denied", text)

    def test_linked_checkout_session_is_unchanged(self):
        proxy = self._start_proxy(cwd=self.checkout)
        status = self._tool(proxy, "attacca_status", {}, request_id=2)
        self.assertEqual(status["you"]["actor_id"], DIRAC)
        self.assertEqual(status["project"], RECS)
        status = self._tool(
            proxy, "attacca_status", {"project": RECS}, request_id=3)
        self.assertEqual(status["you"]["actor_id"], DIRAC)
        # A linked checkout keeps its one workspace: naming another one is
        # still refused by the hosted session rather than re-routed.
        self.bind(OTHER, OTHER_ACTOR)
        result = self._call(
            proxy, "attacca_status", {"project": OTHER}, request_id=4)
        self.assertTrue(result.get("isError"), result)
        self.assertNotIn("actor selection required",
                         result["content"][0]["text"])

    def test_without_a_credential_the_compatibility_path_is_unchanged(self):
        # Turn login enforcement off: an unlinked session with no credential
        # and no saved actor keeps the earlier header-selected behavior.
        conn = core.connect(self.db)
        try:
            owner = conn.execute(
                "SELECT * FROM auth_users WHERE username='owner'").fetchone()
            core.auth_activate(
                conn, core._auth_principal(
                    conn, owner, "session", session_hash="owner-session"),
                True, enabled=False)
        finally:
            conn.close()
        proxy = self._start_proxy(token=False)
        status = self._tool(
            proxy, "attacca_status", {"project": OTHER}, request_id=2)
        self.assertEqual(status["project"], OTHER)
        # A saved actor is still honored when one exists.
        status = self._tool(
            proxy, "attacca_status", {"project": RECS}, request_id=3)
        self.assertEqual(status["you"]["actor_id"], DIRAC)

    # -- server refusal text ----------------------------------------------

    def test_server_names_a_missing_actor_instead_of_account_routes(self):
        initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {}}
        status, body = self._raw("POST", "/mcp", body=initialize)
        self.assertEqual(status, 403, body)
        self.assertTrue(body["error"].startswith(
            "client_key_actor_required: no AI actor was sent"), body)
        self.assertIn("open a linked checkout or run setup there",
                      body["error"])
        status, body = self._raw(
            "POST", "/mcp", body=initialize,
            headers={"X-Attacca-Actor": DIRAC,
                     "X-Attacca-Actor-Type": "agent"})
        self.assertEqual(status, 403, body)
        self.assertTrue(body["error"].startswith(
            "client_key_actor_required: an AI actor was sent without its"
            " workspace"), body)
        status, body = self._raw(
            "POST", "/mcp", body=initialize,
            headers={"X-Attacca-Actor": DIRAC,
                     "X-Attacca-Actor-Type": "agent",
                     "X-Attacca-Project": RECS})
        self.assertEqual(status, 200, body)
        status, body = self._raw("GET", "/v1/managed-law?project=%s" % RECS)
        self.assertEqual(status, 403, body)
        self.assertIn("client_key_actor_required", body["error"])
        # Account administration keeps its own refusal.
        status, body = self._raw("GET", "/v1/auth/client-keys")
        self.assertEqual(status, 403, body)
        self.assertIn("client_key_route_denied", body["error"])


if __name__ == "__main__":
    unittest.main()
