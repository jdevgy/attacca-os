"""LAN hosting, setup-token and local-mode account creation.

Only temporary databases, temporary homes and ephemeral ports are used; no
installed server, database or machine configuration is touched.
"""

import email.message
import http.client
import http.cookies
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "attacca.py"
SPEC = importlib.util.spec_from_file_location("attacca_lan_accounts", SCRIPT)
c = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(c)

PASSWORD = "long-enough-password"
TOKEN = "setup-token-for-tests-0123456789abcdef"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LocalAccountsHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "accounts.db"
        self.start_server()

    def start_server(self):
        self.server = c.AttaccaServer(("127.0.0.1", 0), self.db,
                                      setup_token=TOKEN)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        request_headers = dict(headers or {})
        payload = json.dumps(body).encode() if body is not None else None
        if payload is not None:
            request_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=request_headers)
        response = conn.getresponse()
        raw = response.read()
        data = json.loads(raw) if "json" in (
            response.getheader("Content-Type") or "") else raw
        result = response.status, data, response.headers
        conn.close()
        return result

    def choose_local(self):
        code, data, _ = self.request("POST", "/v1/setup",
                                     {"mode": "local", "confirmed": True})
        self.assertEqual(code, 200, data)

    def seed_project(self, project_id="example"):
        code, data, _ = self.request(
            "POST", "/v1/projects", {"project_id": project_id, "name": "Example"},
            {"X-Attacca-Actor": "web.local", "X-Attacca-Actor-Type": "human"})
        self.assertEqual(code, 200, data)

    def create(self, username, enable_login=False, headers=None):
        return self.request("POST", "/v1/auth/local-accounts", {
            "username": username, "password": PASSWORD,
            "enable_login": enable_login}, headers)

    def session_headers(self, response_headers, csrf):
        cookie = http.cookies.SimpleCookie()
        for line in response_headers.get_all("Set-Cookie") or []:
            cookie.load(line)
        return {"Cookie": "; ".join("%s=%s" % (k, v.value)
                                    for k, v in cookie.items()),
                "X-Attacca-CSRF": csrf}

    def login(self, username):
        code, data, headers = self.request("POST", "/v1/auth/login", {
            "username": username, "password": PASSWORD})
        self.assertEqual(code, 200, data)
        return self.session_headers(headers, data["csrf_token"])

    def memberships(self, username):
        conn = c.connect(self.db)
        try:
            return [row["project_id"] for row in conn.execute(
                "SELECT m.project_id FROM auth_project_memberships m JOIN"
                " auth_users u ON u.user_id=m.user_id WHERE u.username=?"
                " AND m.revoked_at IS NULL", (username,)).fetchall()]
        finally:
            conn.close()

    def test_status_reports_local_account_creation(self):
        status = self.request("GET", "/v1/auth/status")[1]
        self.assertEqual(status["local_account_creation"], {
            "allowed": False, "accounts_exist": False, "owner_username": None})
        self.choose_local()
        status = self.request("GET", "/v1/auth/status")[1]
        self.assertEqual(status["local_account_creation"], {
            "allowed": True, "accounts_exist": False, "owner_username": None})
        self.assertEqual(self.create("owner")[0], 201)
        status = self.request("GET", "/v1/auth/status")[1]
        self.assertEqual(status["local_account_creation"], {
            "allowed": True, "accounts_exist": True, "owner_username": "owner"})

    def test_healthz_reports_version(self):
        code, data, _ = self.request("GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(data["version"], c.VERSION)

    def test_zero_accounts_creates_owner_without_turning_on_login(self):
        self.choose_local()
        self.seed_project()
        code, data, headers = self.create("owner")
        self.assertEqual(code, 201, data)
        self.assertTrue(data["ok"])
        self.assertTrue(data["owner"])
        self.assertFalse(data["login_enabled"])
        self.assertTrue(data["user"]["is_admin"])
        self.assertTrue(data["user"]["is_owner"])
        self.assertNotIn("password_hash", json.dumps(data))
        self.assertEqual(data["auth"]["access_mode"], "local")
        self.assertFalse(data["auth"]["authentication_required"])
        self.assertIsNone(headers.get("Set-Cookie"))
        # Still login-free: anonymous reads keep working, no API key needed.
        self.assertEqual(self.request("GET", "/v1/projects")[0], 200)
        self.assertEqual(self.memberships("owner"), ["example"])
        # The account can sign in and is the owner who may turn login on.
        session = self.login("owner")
        code, state, _ = self.request("GET", "/v1/auth/status", headers=session)
        self.assertTrue(state["user"]["is_owner"])

    def test_zero_accounts_with_enable_login_signs_browser_in(self):
        self.choose_local()
        self.seed_project()
        code, data, headers = self.create("owner", enable_login=True)
        self.assertEqual(code, 201, data)
        self.assertTrue(data["owner"])
        self.assertTrue(data["login_enabled"])
        self.assertTrue(data["auth"]["authenticated"])
        self.assertTrue(data["auth"]["authentication_required"])
        self.assertEqual(data["auth"]["access_mode"], "protected")
        self.assertTrue(data["auth"]["csrf_token"])
        session = self.session_headers(headers, data["auth"]["csrf_token"])
        self.assertEqual(self.request("GET", "/v1/projects")[0], 401)
        code, projects, _ = self.request("GET", "/v1/projects", headers=session)
        self.assertEqual(code, 200, projects)
        self.assertIn("example", json.dumps(projects))
        self.assertEqual(self.memberships("owner"), ["example"])
        # Protected now: the local route refuses and points at Settings.
        code, refused, _ = self.create("second")
        self.assertEqual(code, 403, refused)
        self.assertIn("local_accounts_unavailable", refused["error"])

    def test_existing_accounts_add_admin_with_workspace_access(self):
        self.choose_local()
        self.seed_project()
        self.assertEqual(self.create("owner")[0], 201)
        code, data, _ = self.create("helper")
        self.assertEqual(code, 201, data)
        self.assertFalse(data["owner"])
        self.assertFalse(data["login_enabled"])
        self.assertTrue(data["user"]["is_admin"])
        self.assertFalse(data["user"]["is_owner"])
        self.assertEqual(self.memberships("helper"), ["example"])
        session = self.login("helper")
        code, projects, _ = self.request("GET", "/v1/projects", headers=session)
        self.assertEqual(code, 200, projects)
        self.assertIn("example", json.dumps(projects))
        code, handoff, _ = self.request("GET", "/v1/projects/example/handoff",
                                        headers=session)
        self.assertEqual(code, 200, handoff)
        # A client key for the workspace is accepted (membership exists).
        code, key, _ = self.request("POST", "/v1/auth/client-keys", {
            "label": "laptop", "client_instance": "install-one",
            "project_memberships": ["example"]}, session)
        self.assertEqual(code, 201, key)
        code, listed, _ = self.request("GET", "/v1/projects", headers={
            "Authorization": "Bearer " + key["token"],
            "X-Attacca-Client-Instance": "install-one"})
        self.assertEqual(code, 200, listed)
        self.assertIn("example", json.dumps(listed))

    def test_enable_login_with_existing_owner_requires_owner_sign_in(self):
        self.choose_local()
        self.assertEqual(self.create("owner")[0], 201)
        code, data, _ = self.create("helper", enable_login=True)
        self.assertEqual(code, 409, data)
        self.assertIn("owner_sign_in_required", data["error"])
        self.assertIn("'owner'", data["error"])
        self.assertIn("auth reset-password owner", data["error"])
        status = self.request("GET", "/v1/auth/status")[1]
        self.assertEqual(status["access_mode"], "local")
        conn = c.connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM auth_users").fetchone()[0], 1)
        finally:
            conn.close()

    def test_pending_and_protected_modes_refuse(self):
        code, data, _ = self.create("owner")
        self.assertEqual(code, 403, data)
        self.assertIn("first_run_setup_required", data["error"])
        code, state, _ = self.request("POST", "/v1/setup", {
            "mode": "protected", "confirmed": True, "username": "owner",
            "password": PASSWORD})
        self.assertEqual(code, 201, state)
        code, data, _ = self.create("other")
        self.assertEqual(code, 403, data)
        self.assertIn("local_accounts_unavailable", data["error"])

    def test_invalid_input_creates_nothing(self):
        self.choose_local()
        for body in ({"username": "owner", "password": "short"},
                     {"username": "", "password": PASSWORD},
                     {"username": "owner", "password": PASSWORD,
                      "enable_login": "yes"}):
            with self.subTest(body={k: v for k, v in body.items()
                                    if k != "password"}):
                code, data, _ = self.request(
                    "POST", "/v1/auth/local-accounts", body)
                self.assertEqual(code, 400, data)
        status = self.request("GET", "/v1/auth/status")[1]
        self.assertFalse(status["local_account_creation"]["accounts_exist"])

    def remote_peer(self):
        guard = c._local_access_runtime()
        return mock.patch.object(guard, "is_loopback_address",
                                 return_value=False)

    def test_remote_peer_needs_the_setup_token(self):
        self.choose_local()
        with self.remote_peer():
            status = self.request("GET", "/v1/auth/status")[1]
            self.assertFalse(status["setup_allowed"])
            self.assertFalse(status["local_account_creation"]["allowed"])
            code, data, _ = self.create("owner")
            self.assertEqual(code, 403, data)
            self.assertIn("local_setup_only", data["error"])
            code, data, _ = self.create(
                "owner", headers={"X-Attacca-Setup-Token": "wrong-" + TOKEN})
            self.assertEqual(code, 403, data)
            token = {"X-Attacca-Setup-Token": TOKEN}
            status = self.request("GET", "/v1/auth/status", headers=token)[1]
            self.assertTrue(status["setup_allowed"])
            self.assertTrue(status["local_account_creation"]["allowed"])
            code, data, _ = self.create("owner", headers=token)
            self.assertEqual(code, 201, data)

    def test_remote_first_run_setup_with_token(self):
        with self.remote_peer():
            code, data, _ = self.request(
                "POST", "/v1/setup", {"mode": "protected", "confirmed": True,
                                      "username": "owner", "password": PASSWORD})
            self.assertEqual(code, 403, data)
            code, data, _ = self.request(
                "POST", "/v1/setup", {"mode": "protected", "confirmed": True,
                                      "username": "owner", "password": PASSWORD},
                {"X-Attacca-Setup-Token": TOKEN})
            self.assertEqual(code, 201, data)

    def test_ip_literal_host_from_published_port_is_accepted(self):
        # Docker/devcontainer: the browser's Host is the host machine's LAN
        # IP and published port, not the container socket address.
        self.choose_local()
        self.seed_project()
        code, data, _ = self.request("GET", "/v1/projects",
                                     headers={"Host": "192.168.50.7:4173"})
        self.assertEqual(code, 200, data)
        code, data, _ = self.request("GET", "/v1/projects",
                                     headers={"Host": "attacker.example:4173"})
        self.assertEqual(code, 403, data)
        self.server.allowed_hosts = ("attacca.lan",)
        code, data, _ = self.request("GET", "/v1/projects",
                                     headers={"Host": "attacca.lan:4173"})
        self.assertEqual(code, 200, data)

    def test_verbose_log_redacts_setup_token(self):
        self.server.verbose = True
        captured = []
        with mock.patch.object(sys, "stderr") as stderr:
            stderr.write.side_effect = captured.append
            self.request("GET", "/app?setup_token=" + TOKEN)
        self.assertTrue(captured)
        self.assertNotIn(TOKEN, "".join(captured))


    def grant_events(self, project_id):
        conn = c.connect(self.db)
        try:
            return [(row["actor_id"], json.loads(row["payload"])) for row in conn.execute(
                "SELECT actor_id,payload FROM events WHERE project_id=? AND"
                " event_type='auth.workspace_member_granted' ORDER BY seq",
                (project_id,)).fetchall()]
        finally:
            conn.close()

    def test_local_account_grants_are_ledger_events(self):
        self.choose_local()
        self.seed_project()
        self.assertEqual(self.create("owner")[0], 201)
        self.assertEqual(self.create("helper")[0], 201)
        events = self.grant_events("example")
        self.assertEqual([payload["username"] for _, payload in events],
                         ["owner", "helper"])
        for actor, payload in events:
            self.assertEqual(actor, "web.local")
            self.assertIsNone(payload["granted_by"])
            self.assertEqual(payload["granted_via"], "local_account_creation")
            self.assertEqual(payload["authority"], "loopback")
        conn = c.connect(self.db)
        try:
            granted_by = {row[0] for row in conn.execute(
                "SELECT granted_by FROM auth_project_memberships").fetchall()}
            self.assertEqual(granted_by, {None})
            self.assertTrue(c.verify_ledger(conn, "example")["ok"])
        finally:
            conn.close()
        with self.remote_peer():
            code, data, _ = self.create(
                "remote", headers={"X-Attacca-Setup-Token": TOKEN})
            self.assertEqual(code, 201, data)
        self.assertEqual(self.grant_events("example")[-1][1]["authority"],
                         "setup_token")

    def test_turning_login_on_after_adding_an_admin_keeps_everyone_working(self):
        # Local mode, owner exists, a second admin is added while login is
        # off, workspaces are created before and after; the owner then turns
        # login on. Both accounts' client keys must reach every workspace.
        self.choose_local()
        self.assertEqual(self.create("owner")[0], 201)
        self.seed_project("before")
        self.assertEqual(self.create("helper")[0], 201)
        self.seed_project("after")
        session = self.login("owner")
        code, result, _ = self.request("POST", "/v1/auth/activation", {
            "enabled": True, "confirmed": True}, session)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["activated"])
        self.assertEqual(result["claimed_legacy_project_memberships"],
                         ["after", "before"])
        self.assertEqual(sorted(self.memberships("owner")), ["after", "before"])
        self.assertEqual(sorted(self.memberships("helper")), ["after", "before"])
        self.assertEqual(
            sorted((item["username"], item["project_id"])
                   for item in result["granted_local_mode_memberships"]),
            [("helper", "after"), ("owner", "after"), ("owner", "before")])
        after = [payload for actor, payload in self.grant_events("after")
                 if payload.get("reason") == "login_enabled_from_local_mode"]
        self.assertEqual(sorted(item["username"] for item in after),
                         ["helper", "owner"])
        self.assertTrue(all(item["granted_by"] == "owner" for item in after))
        for username in ("owner", "helper"):
            account = session if username == "owner" else self.login(username)
            code, key, _ = self.request("POST", "/v1/auth/client-keys", {
                "label": "laptop", "client_instance": "inst-" + username},
                account)
            self.assertEqual(code, 201, key)
            for project_id in ("before", "after"):
                code, data, _ = self.request(
                    "GET", "/v1/projects/%s/room" % project_id, headers={
                        "Authorization": "Bearer " + key["token"],
                        "X-Attacca-Client-Instance": "inst-" + username})
                self.assertNotIn("client_key_scope_denied", json.dumps(data),
                                 (username, project_id))

    def test_activation_from_local_mode_respects_revoked_memberships(self):
        self.choose_local()
        self.seed_project()
        self.assertEqual(self.create("owner")[0], 201)
        self.assertEqual(self.create("helper")[0], 201)
        conn = c.connect(self.db)
        try:
            with c.write_tx(conn):
                conn.execute(
                    "UPDATE auth_project_memberships SET revoked_at='2026-01-01Z'"
                    " WHERE user_id=(SELECT user_id FROM auth_users WHERE username='helper')")
        finally:
            conn.close()
        session = self.login("owner")
        code, result, _ = self.request("POST", "/v1/auth/activation", {
            "enabled": True, "confirmed": True}, session)
        self.assertEqual(code, 200, result)
        self.assertEqual(self.memberships("helper"), [])
        self.assertEqual(self.memberships("owner"), ["example"])

    def test_legacy_mode_keeps_the_browser_boundary(self):
        # /v1/auth/bootstrap on a pending server leaves login off ("legacy").
        code, data, _ = self.request("POST", "/v1/auth/bootstrap", {
            "username": "owner", "password": PASSWORD})
        self.assertEqual(code, 201, data)
        self.assertEqual(self.request("GET", "/v1/auth/status")[1]["access_mode"],
                         "legacy")
        for headers in ({"Host": "evil.example:%d" % self.port,
                         "Origin": "http://evil.example:%d" % self.port},
                        {"Sec-Fetch-Site": "cross-site"},
                        {"Content-Type": "text/plain"}):
            with self.subTest(headers=headers):
                code, data, _ = self.request("POST", "/v1/projects", {
                    "project_id": "pwn", "name": "pwn"}, headers)
                self.assertEqual(code, 403, data)
                self.assertIn("local_access_denied", data["error"])
        code, data, _ = self.request("GET", "/v1/projects", headers={
            "Host": "evil.example:%d" % self.port})
        self.assertEqual(code, 403, data)
        self.seed_project("fine")
        # Plugin downloads stay public under any proxied name.
        code, _, _ = self.request("GET", "/install.sh", headers={
            "Host": "downloads.example"})
        self.assertEqual(code, 200)

    def test_lan_browser_through_a_local_forwarder_needs_the_token(self):
        # Loopback TCP peer (a same-machine forwarder or proxy) but the
        # browser addressed the LAN IP, or a proxy added forwarding headers.
        self.choose_local()
        for headers in ({"Host": "192.168.1.50:4173"},
                        {"X-Forwarded-For": "192.168.1.9"},
                        {"Forwarded": "for=192.168.1.9"}):
            with self.subTest(headers=headers):
                status = self.request("GET", "/v1/auth/status", headers=headers)[1]
                self.assertFalse(status["setup_allowed"])
                self.assertFalse(status["local_account_creation"]["allowed"])
                code, data, _ = self.create("visitor", headers=headers)
                self.assertEqual(code, 403, data)
                self.assertIn("local_setup_only", data["error"])
        code, data, _ = self.create("owner", headers={
            "Host": "192.168.1.50:4173", "X-Attacca-Setup-Token": TOKEN})
        self.assertEqual(code, 201, data)

    def test_pending_setup_token_opens_only_setup_routes(self):
        with self.remote_peer():
            token = {"X-Attacca-Setup-Token": TOKEN}
            code, data, _ = self.request("GET", "/v1/projects", headers=token)
            self.assertEqual(code, 403, data)
            self.assertIn("local_setup_only", data["error"])
            code, data, _ = self.request("POST", "/v1/projects", {
                "project_id": "x", "name": "x"}, token)
            self.assertEqual(code, 403, data)
            self.assertTrue(self.request("GET", "/v1/auth/status",
                                         headers=token)[1]["setup_allowed"])
            code, data, _ = self.request("POST", "/v1/setup", {
                "mode": "local", "confirmed": True,
                "acknowledge_network_risk": True}, token)
            self.assertEqual(code, 200, data)
            # Local mode is login-free for everyone the guard admits.
            self.assertEqual(self.request("GET", "/v1/projects")[0], 200)


class MachineBindHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_bind_host_persists_and_preserves_other_keys(self):
        path = self.home / ".attacca" / "config.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"version": 1,
                                    "server_url": "http://127.0.0.1:4173",
                                    "actor_bindings": {"k": {"x": 1}}}))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATTACCA_BIND_HOST", None)
            self.assertEqual(c.machine_bind_host(self.home),
                             ("127.0.0.1", "default"))
            c.machine_config_update({"bind_host": "0.0.0.0"}, home=self.home)
            self.assertEqual(c.machine_bind_host(self.home),
                             ("0.0.0.0", "machine"))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["server_url"], "http://127.0.0.1:4173")
            self.assertEqual(saved["actor_bindings"], {"k": {"x": 1}})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            os.environ["ATTACCA_BIND_HOST"] = "127.0.0.1"
            self.assertEqual(c.machine_bind_host(self.home),
                             ("127.0.0.1", "environment"))
            os.environ["ATTACCA_BIND_HOST"] = "not an address"
            self.assertEqual(c.machine_bind_host(self.home),
                             ("0.0.0.0", "machine"))

    def test_autostart_binds_configured_host_but_keeps_loopback_url(self):
        calls = []

        class FakeProcess:
            pid = 4242

            def poll(self):
                return None

            def wait(self):
                return 0

        def fake_popen(args, **kwargs):
            calls.append(args)
            return FakeProcess()

        db = self.home / "x.db"
        alive = iter([False, True])
        with mock.patch.object(c, "server_alive", side_effect=lambda url: next(alive)), \
                mock.patch.object(c.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(c, "machine_bind_host",
                                  return_value=("0.0.0.0", "machine")):
            result = c.ensure_server_running("http://127.0.0.1:4173", db)
        self.assertTrue(result["started"])
        args = calls[0]
        self.assertEqual(args[args.index("--host") + 1], "0.0.0.0")
        self.assertEqual(args[args.index("--port") + 1], "4173")

    def test_allowed_hosts_merge_cli_env_and_config(self):
        path = self.home / ".attacca" / "config.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"version": 1,
                                    "allowed_hosts": ["Box.Local"]}))
        with mock.patch.dict(os.environ, {"ATTACCA_ALLOWED_HOSTS": "a.lan, b.lan"}):
            hosts = c.resolve_allowed_hosts(["cli.lan", "bad host"], home=self.home)
        self.assertEqual(hosts, ("cli.lan", "a.lan", "b.lan", "box.local"))

    def test_listen_urls_never_show_wildcard(self):
        with mock.patch.object(c, "machine_lan_ipv4_addresses",
                               return_value=["192.168.1.20"]):
            urls = c.server_listen_urls("0.0.0.0", 4173)
        self.assertEqual(urls, ["http://127.0.0.1:4173", "http://192.168.1.20:4173"])
        self.assertNotIn("0.0.0.0", " ".join(urls))


class ServeProcessTests(unittest.TestCase):
    """Real `serve` subprocesses on ephemeral ports with a temporary HOME."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.db = self.home / ".attacca" / "attacca.db"
        self.env = dict(os.environ, HOME=str(self.home), ATTACCA_DB=str(self.db),
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("ATTACCA_URL", "ATTACCA_BIND_HOST", "ATTACCA_ALLOWED_HOSTS",
                    "ATTACCA_WATCHER_DIR"):
            self.env.pop(key, None)
        self.port = free_port()
        self.pids = []

    def tearDown(self):
        pidfile = self.db.parent / "server.pid"
        try:
            self.pids.append(json.loads(pidfile.read_text())["pid"])
        except (OSError, ValueError, KeyError):
            pass
        for pid in set(self.pids):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(0.3)
        self.temp.cleanup()

    def cli(self, *args, timeout=30):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT)] + list(args), env=self.env,
            cwd=str(self.home), capture_output=True, text=True, timeout=timeout)

    def wait_pidfile(self, pidfile, present=True):
        for _ in range(100):
            if pidfile.exists() == present:
                return
            time.sleep(0.1)
        self.fail("pidfile %s" % ("never appeared" if present else "remained"))

    def test_pidfile_and_token_written_and_removed_on_sigterm(self):
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--db", str(self.db), "serve",
             "--port", str(self.port)], env=self.env, cwd=str(self.home),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.pids.append(proc.pid)
        pidfile = self.db.parent / "server.pid"
        self.wait_pidfile(pidfile)
        record = json.loads(pidfile.read_text())
        self.assertEqual(record["pid"], proc.pid)
        self.assertEqual(record["port"], self.port)
        self.assertEqual(record["host"], "127.0.0.1")
        self.assertEqual(record["version"], c.VERSION)
        self.assertEqual(pidfile.stat().st_mode & 0o777, 0o600)
        token = self.db.parent / "setup-token"
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, output)
        self.assertFalse(pidfile.exists())
        self.assertFalse(token.exists())
        self.assertIn("attacca server listening on http://127.0.0.1:%d" % self.port,
                      output)
        self.assertNotIn("setup_token=", output)

    def test_busy_port_prints_actionable_message_without_traceback(self):
        with socket.socket() as blocker:
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind(("127.0.0.1", self.port))
            blocker.listen(1)
            result = self.cli("--db", str(self.db), "serve", "--lan",
                              "--port", str(self.port))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("already in use", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_busy_port_names_running_attacca_and_switch_command(self):
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--db", str(self.db), "serve",
             "--port", str(self.port)], env=self.env, cwd=str(self.home),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pids.append(proc.pid)
        self.wait_pidfile(self.db.parent / "server.pid")
        result = self.cli("--db", str(self.db), "serve", "--lan",
                          "--port", str(self.port))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("An Attacca server (version %s" % c.VERSION, result.stderr)
        self.assertIn("server lan", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        proc.terminate()
        proc.wait(timeout=10)

    def test_server_lan_restart_local_cycle(self):
        url = "http://127.0.0.1:%d" % self.port
        config = self.home / ".attacca" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"version": 1, "server_url": url}))
        pidfile = self.db.parent / "server.pid"

        lan = self.cli("server", "lan")
        self.assertEqual(lan.returncode, 0, lan.stdout + lan.stderr)
        self.assertIn("on your LAN", lan.stdout)
        self.assertIn("setup_token=", lan.stdout)
        self.assertEqual(json.loads(config.read_text())["bind_host"], "0.0.0.0")
        self.assertEqual(json.loads(config.read_text())["server_url"], url)
        first = json.loads(pidfile.read_text())
        self.pids.append(first["pid"])
        self.assertEqual(first["host"], "0.0.0.0")
        self.assertEqual(first["port"], self.port)

        shown = self.cli("--json", "server", "status")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        status = json.loads(shown.stdout)
        self.assertEqual(status["bind_host"], "0.0.0.0")
        self.assertTrue(status["lan_enabled"])
        self.assertEqual(status["running"]["pid"], first["pid"])
        self.assertEqual(status["running_version"], c.VERSION)
        self.assertEqual(status["installed_version"], c.VERSION)
        self.assertIsNone(status["hint"])

        restarted = self.cli("server", "restart")
        self.assertEqual(restarted.returncode, 0,
                         restarted.stdout + restarted.stderr)
        self.assertIn("restarted", restarted.stdout)
        second = json.loads(pidfile.read_text())
        self.pids.append(second["pid"])
        self.assertNotEqual(second["pid"], first["pid"])
        self.assertEqual(second["host"], "0.0.0.0")

        local = self.cli("server", "local")
        self.assertEqual(local.returncode, 0, local.stdout + local.stderr)
        third = json.loads(pidfile.read_text())
        self.pids.append(third["pid"])
        self.assertEqual(third["host"], "127.0.0.1")
        self.assertEqual(json.loads(config.read_text())["bind_host"], "127.0.0.1")

    def write_config(self):
        url = "http://127.0.0.1:%d" % self.port
        config = self.home / ".attacca" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"version": 1, "server_url": url}))
        return url

    def http(self, method, path, body=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if host:
            headers["Host"] = host
        conn.request(method, path, body=json.dumps(body).encode()
                     if body is not None else None, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw

    def test_busy_new_port_leaves_the_running_server_alone(self):
        self.write_config()
        pidfile = self.db.parent / "server.pid"
        started = self.cli("server", "restart")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        first = json.loads(pidfile.read_text())
        self.pids.append(first["pid"])
        busy = free_port()
        with socket.socket() as blocker:
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind(("127.0.0.1", busy))
            blocker.listen(1)
            result = self.cli("server", "lan", "--port", str(busy))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("already in use", result.stderr)
        self.assertIn("left unchanged", result.stderr)
        self.assertIn("running server was not changed", result.stdout)
        self.assertEqual(self.http("GET", "/healthz")[0], 200)
        self.assertEqual(json.loads(pidfile.read_text())["pid"], first["pid"])

    def test_background_log_is_private_and_never_holds_the_token(self):
        self.write_config()
        lan = self.cli("server", "lan")
        self.assertEqual(lan.returncode, 0, lan.stdout + lan.stderr)
        self.pids.append(json.loads((self.db.parent / "server.pid").read_text())["pid"])
        token = (self.db.parent / "setup-token").read_text().strip()
        self.assertIn("setup_token=" + token, lan.stdout)
        log = self.db.parent / "server.log"
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        text = log.read_text()
        self.assertNotIn(token, text)
        self.assertIn("setup_token=<the token in", text)
        shown = self.cli("server", "show")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("setup_token=" + token, shown.stdout)

    def test_protected_server_gets_no_setup_link_or_login_advice(self):
        self.write_config()
        lan = self.cli("server", "lan")
        self.assertEqual(lan.returncode, 0, lan.stdout + lan.stderr)
        self.pids.append(json.loads((self.db.parent / "server.pid").read_text())["pid"])
        self.assertIn("turn on login protection", lan.stdout)
        code, raw = self.http("POST", "/v1/setup", {
            "mode": "protected", "confirmed": True, "username": "owner",
            "password": PASSWORD})
        self.assertEqual(code, 201, raw)
        restarted = self.cli("server", "restart")
        self.assertEqual(restarted.returncode, 0,
                         restarted.stdout + restarted.stderr)
        self.pids.append(json.loads((self.db.parent / "server.pid").read_text())["pid"])
        self.assertIn("on your LAN", restarted.stdout)
        self.assertNotIn("setup_token=", restarted.stdout)
        self.assertNotIn("turn on login protection", restarted.stdout)
        shown = self.cli("server", "show")
        self.assertNotIn("setup_token=", shown.stdout)

    def test_restart_keeps_allow_host_names_from_serve(self):
        self.write_config()
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--db", str(self.db), "serve",
             "--port", str(self.port), "--allow-host", "MyBox.Local"],
            env=self.env, cwd=str(self.home), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.pids.append(proc.pid)
        pidfile = self.db.parent / "server.pid"
        self.wait_pidfile(pidfile)
        self.assertEqual(json.loads(pidfile.read_text())["allow_hosts"],
                         ["mybox.local"])
        host = "mybox.local:%d" % self.port
        self.assertEqual(self.http("GET", "/healthz", host=host)[0], 200)
        self.assertEqual(self.http("GET", "/healthz",
                                   host="other.local:%d" % self.port)[0], 403)
        restarted = self.cli("server", "restart")
        self.assertEqual(restarted.returncode, 0,
                         restarted.stdout + restarted.stderr)
        proc.wait(timeout=10)
        second = json.loads(pidfile.read_text())
        self.pids.append(second["pid"])
        self.assertNotEqual(second["pid"], proc.pid)
        self.assertEqual(second["allow_hosts"], ["mybox.local"])
        self.assertEqual(self.http("GET", "/healthz", host=host)[0], 200)

    def test_busy_port_suggests_commands_for_the_running_server(self):
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--db", str(self.db), "serve",
             "--port", str(self.port)], env=self.env, cwd=str(self.home),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pids.append(proc.pid)
        self.wait_pidfile(self.db.parent / "server.pid")
        other = self.home / "other" / "other.db"
        result = self.cli("--db", str(other), "serve", "--port", str(self.port))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("server lan --port %d" % self.port, result.stderr)
        self.assertNotIn(str(other), result.stderr.split("already running")[1])
        proc.terminate()
        proc.wait(timeout=10)

    def test_restart_without_pidfile_never_kills_unknown_server(self):
        url = "http://127.0.0.1:%d" % self.port
        config = self.home / ".attacca" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"version": 1, "server_url": url}))
        other_db = self.home / "other" / "other.db"
        other_db.parent.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--db", str(other_db), "serve",
             "--port", str(self.port)], env=self.env, cwd=str(self.home),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pids.append(proc.pid)
        self.wait_pidfile(other_db.parent / "server.pid")
        result = self.cli("server", "restart")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("was not stopped automatically", result.stderr)
        self.assertIn(str(proc.pid), result.stderr)
        self.assertIsNone(proc.poll())
        proc.terminate()
        proc.wait(timeout=10)


class SetupTokenHeaderTests(unittest.TestCase):
    def test_header_name_matches_contract(self):
        guard = c._local_access_runtime()
        self.assertEqual(guard.SETUP_TOKEN_HEADER, "X-Attacca-Setup-Token")
        message = email.message.Message()
        message["X-Attacca-Setup-Token"] = TOKEN
        handler = mock.Mock(headers=message, client_address=("192.0.2.9", 1))
        handler.server.setup_token = TOKEN
        self.assertTrue(guard.setup_allowed(handler))


if __name__ == "__main__":
    unittest.main()
