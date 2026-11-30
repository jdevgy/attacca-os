"""First sync of a large (~10 MB) workspace and honest error classification.

Reported from a live install: a fresh subscription stayed
``offline_uninitialized`` with "Attacca sync endpoint is unavailable" while the
same key fetched the 10 MB snapshot in 1.8 s. The watcher read that snapshot
with the one-second auxiliary per-read timeout, so the reply never started in
time and the timeout was reported as an outage. Every server, HOME and watcher
directory here is a disposable fixture on an ephemeral loopback port.
"""

import importlib.util
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = load("watcher_large_snapshot_hook", ROOT / "hooks/session_start.py")
core = load("watcher_large_snapshot_core", ROOT / "attacca.py")
protocol, offline, client = hook._watcher_sync_modules()

SNAPSHOT_DELAY_SECONDS = 1.6
MESSAGE_BYTES = 120 * 1000
MESSAGE_COUNT = 28


class LargeSnapshotBootstrapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.class_temporary = tempfile.TemporaryDirectory()
        cls.template_db = Path(cls.class_temporary.name) / "template.db"
        checkout = Path(cls.class_temporary.name) / "template-checkout"
        checkout.mkdir()
        connection = core.connect(cls.template_db)
        try:
            core.project_init(connection, "setup", "human", path=checkout,
                              project_id="big", name="Big")
            core.set_current_owner("user")
            try:
                core.agent_register(
                    connection, "big", "big.director.codex", "agent",
                    agent_id="big.director.codex", role="director",
                    runtime="codex")
                for index in range(MESSAGE_COUNT):
                    core.room_send(
                        connection, "big", "big.director.codex", "agent",
                        ("%02d:" % index) + "x" * MESSAGE_BYTES)
            finally:
                core.set_current_owner(None)
        finally:
            connection.close()

    @classmethod
    def tearDownClass(cls):
        cls.class_temporary.cleanup()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "home").mkdir()
        self.checkout = self.root / "checkout"
        (self.checkout / ".attacca").mkdir(parents=True)
        (self.checkout / ".attacca/project.json").write_text(
            json.dumps({"schema_version": 1, "project_id": "big"}))
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.root / "home"), "ATTACCA_RUNTIME": "codex",
            "ATTACCA_DEVICE_ID": "large-snapshot-device",
            "ATTACCA_WATCHER_DIR": str(self.root / "watcher"),
            "ATTACCA_DISABLE_WATCHER": "1",
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.db = self.root / "big.db"
        self.db.write_bytes(self.template_db.read_bytes())
        original = core._sync_visibility_projector

        def slow_projector(conn, scope, mode, *args, **kwargs):
            if mode == "snapshot":
                # Model the measured server-side generation time.
                time.sleep(SNAPSHOT_DELAY_SECONDS)
            return original(conn, scope, mode, *args, **kwargs)

        slow_projector.supports_projection_resources = True
        projector = mock.patch.object(
            core, "_sync_visibility_projector", slow_projector)
        projector.start()
        self.addCleanup(projector.stop)
        self.server = core.AttaccaServer(("127.0.0.1", 0), self.db)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:%s" % self.server.server_address[1]
        self.config = {"url": self.url, "actor": "codex", "owner": "user"}
        self.status = {"project_id": "big", "status": "linked",
                       "root": str(self.checkout),
                       "link_path": str(self.checkout / ".attacca/project.json")}
        self.key = hook._register_watcher_subscription(
            self.status, ROOT, self.config, runtime="codex", now=0)
        self.sizes = []
        original_request = client.UrllibJsonTransport.request

        def measuring(transport, method, url, **kwargs):
            response = original_request(transport, method, url, **kwargs)
            if "/sync/snapshot" in url:
                self.sizes.append(len(response.body))
            return response

        spy = mock.patch.object(client.UrllibJsonTransport, "request",
                                measuring)
        spy.start()
        self.addCleanup(spy.stop)

    def entry(self):
        return hook._read_state(hook._watcher_state_path())["subscriptions"][self.key]

    def tick(self, now, **options):
        return hook._watcher_tick(self.key, now=now,
                                  notifier=lambda *_: None, **options)

    def test_fresh_subscription_completes_first_sync_of_a_10mb_workspace(self):
        started = time.monotonic()
        result = self.tick(now=100)
        self.assertTrue(result["ok"], result)
        self.assertGreater(time.monotonic() - started, SNAPSHOT_DELAY_SECONDS)
        self.assertTrue(self.sizes and max(self.sizes) > 9 * 1024 * 1024,
                        self.sizes)
        entry = self.entry()
        self.assertEqual(entry["offline_mode"], "online")
        self.assertIsNotNone(entry["offline_mirror_cursor"])
        self.assertTrue(entry["last_poll_at"])
        self.assertEqual(entry["offline_failure_count"], 0)
        self.assertIsNone(entry.get("last_error"))
        adapter = hook._watcher_build_offline_adapter(entry)
        bodies = [row.get("body") for row in
                  adapter.local_projection()["room_messages"]]
        self.assertEqual(len([body for body in bodies
                              if len(body or "") > MESSAGE_BYTES]),
                         MESSAGE_COUNT)

    def test_a_slow_reply_is_reported_as_a_timeout_not_an_outage(self):
        # The pre-fix one-second read budget, now reported honestly.
        with mock.patch.object(hook, "WATCHER_SNAPSHOT_TIMEOUT_SECONDS", 1):
            result = self.tick(now=100)
        self.assertFalse(result["ok"], result)
        entry = self.entry()
        self.assertIn("response timed out after 1s", entry["last_error"])
        self.assertIn("host accepted the connection", entry["last_error"])
        self.assertNotIn("unavailable", entry["last_error"])
        self.assertEqual(entry["offline_mode"], "offline_uninitialized")
        recovered = self.tick(now=100 + entry["offline_retry_seconds"])
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(self.entry()["offline_mode"], "online")

    def test_lifecycle_activation_defers_a_slow_bootstrap_to_the_daemon(self):
        def record(state):
            state["subscriptions"][self.key].update({
                "canonical_actor_id": "big.director.codex",
                "actor_role": "director"})
        hook._mutate_state(hook._watcher_state_path(), record)
        with mock.patch.object(hook, "LIFECYCLE_SNAPSHOT_TIMEOUT_SECONDS", 0.5):
            result = hook._watcher_activate_identity_sync(
                self.status, self.config, runtime="codex")
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"].startswith(
            "initial sync snapshot deferred to the background watcher"),
            result)
        # Handed to the daemon (which reads with the long timeout, see the
        # first test) rather than recorded as an outage.
        self.assertEqual(self.entry()["next_poll_at_epoch"], 0)
        self.assertEqual(self.entry()["wake_reason"], "sync_bootstrap_deferred")
        self.assertNotIn("unavailable", self.entry()["sync_bootstrap_error"])


class _Handler(BaseHTTPRequestHandler):
    mode = "ok"
    body = b"{}"

    def log_message(self, *_):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # The client refused an oversized reply mid-transfer.

    def do_GET(self):
        if self.mode == "slow":
            time.sleep(1.0)
        if self.mode == "drop":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(self.body) + 100))
            self.end_headers()
            self.wfile.write(self.body)
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if self.mode != "chunk":
            self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)


class TransportClassificationTest(unittest.TestCase):
    def serve(self, mode, body=b"{}"):
        handler = type("Handler", (_Handler,), {"mode": mode, "body": body})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/x" % server.server_address[1]

    def request(self, url, timeout=5, limit=1024):
        return client.UrllibJsonTransport().request(
            "GET", url, headers={}, body=None, timeout=timeout,
            max_response_bytes=limit)

    def test_slow_reply_is_a_response_timeout_with_ambiguous_delivery(self):
        url = self.serve("slow")
        with self.assertRaises(client.SyncTransportError) as raised:
            self.request(url, timeout=0.3)
        self.assertEqual(raised.exception.phase, "response")
        self.assertEqual(raised.exception.classification, client.AMBIGUOUS)
        self.assertIn("response timed out after 0.3s", str(raised.exception))
        self.assertNotIn("unavailable", str(raised.exception))

    def test_refused_connection_is_the_only_unavailable_endpoint(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        with self.assertRaises(client.SyncTransportError) as raised:
            self.request("http://127.0.0.1:%d/x" % port)
        self.assertEqual(raised.exception.classification, client.UNDELIVERED)
        self.assertEqual(str(raised.exception),
                         "Attacca sync endpoint is unavailable "
                         "(connection refused)")

    def test_oversized_replies_carry_the_envelope_code(self):
        for mode in ("ok", "chunk"):
            with self.subTest(mode=mode):
                url = self.serve(mode, body=b"[" + b"1," * 2000 + b"1]")
                with self.assertRaises(client.SyncResponseError) as raised:
                    self.request(url, limit=1024)
                self.assertEqual(raised.exception.protocol_code,
                                 "envelope_too_large")
                self.assertNotIsInstance(raised.exception, ConnectionError)

    def test_truncated_reply_is_an_interrupted_response(self):
        url = self.serve("drop", body=b'{"partial": true}')
        with self.assertRaises(client.SyncTransportError) as raised:
            self.request(url)
        self.assertEqual(raised.exception.phase, "response")
        self.assertIn("interrupted after the request was sent",
                      str(raised.exception))


class ReachableHostSyncFailureTest(unittest.TestCase):
    """An answered-but-unusable snapshot is never 'endpoint unavailable'."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        (root / "home").mkdir()
        checkout = root / "checkout"
        checkout.mkdir()
        patch = mock.patch.dict(os.environ, {
            "HOME": str(root / "home"), "ATTACCA_RUNTIME": "codex",
            "ATTACCA_DEVICE_ID": "reachable-failure-device",
            "ATTACCA_WATCHER_DIR": str(root / "watcher"),
            "ATTACCA_DISABLE_WATCHER": "1",
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.config = {"url": "http://127.0.0.1:19077", "actor": "codex"}
        self.status = {"project_id": "big", "status": "linked",
                       "root": str(checkout),
                       "link_path": str(checkout / ".attacca/project.json")}
        self.key = hook._register_watcher_subscription(
            self.status, ROOT, self.config, runtime="codex", now=0)
        self.entry_value = hook._read_state(
            hook._watcher_state_path())["subscriptions"][self.key]

    def fetch(self, response=None, error=None):
        transport = mock.Mock()
        if error is not None:
            transport.request.side_effect = error
        else:
            transport.request.return_value = response
        with mock.patch.object(hook, "_watcher_api_token",
                               return_value="isolated-test-credential"):
            return hook._watcher_fetch_sync_snapshot(
                self.entry_value, transport=transport)

    def test_unusable_answers_raise_reachable_sync_failures(self):
        json_headers = {"content-type": "application/json"}
        cases = (
            (dict(error=client.SyncResponseError(
                "sync response exceeded its 10-byte bound",
                protocol_code="envelope_too_large")), "envelope_too_large"),
            (dict(response=client.JsonHttpResponse(500, json_headers, b"{}")),
             "sync_http_500"),
            (dict(response=client.JsonHttpResponse(
                200, {"content-type": "text/html"}, b"<html>")),
             "sync_response_not_json"),
            (dict(response=client.JsonHttpResponse(200, json_headers, b"{bad")),
             "sync_response_malformed_json"),
            (dict(response=client.JsonHttpResponse(200, json_headers, b"{}")),
             None),
        )
        for arguments, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(hook.HostedSyncFailure) as raised:
                    self.fetch(**arguments)
                if code:
                    self.assertEqual(raised.exception.failure_code, code)
                self.assertFalse(
                    hook._authentication_required_error(raised.exception))
                self.assertNotIn("unavailable", str(raised.exception))

    def test_tick_backs_off_without_an_outage_or_auth_latch(self):
        failure = hook.HostedSyncFailure(
            "sync snapshot of 70000000 bytes exceeded its 67108864-byte bound",
            failure_code="envelope_too_large", http_status=200)
        with mock.patch.object(hook, "_watcher_fetch_sync_snapshot",
                               side_effect=failure), \
                mock.patch.object(hook, "_settings_interval", return_value=60), \
                mock.patch.object(hook, "_watcher_collect_pending_approval"):
            first = hook._watcher_tick(self.key, now=100,
                                       notifier=lambda *_: None)
            entry = hook._read_state(
                hook._watcher_state_path())["subscriptions"][self.key]
            self.assertFalse(first["ok"])
            self.assertTrue(first["host_reachable"])
            self.assertEqual(first["error_code"], "envelope_too_large")
            self.assertFalse(first["authentication_required"])
            self.assertEqual(entry["sync_failure_code"], "envelope_too_large")
            self.assertEqual(entry["offline_failure_count"], 0)
            self.assertNotIn("auth_required", entry)
            self.assertEqual(entry["next_poll_at_epoch"], 160)
            self.assertNotIn("unavailable", entry["last_error"])
            notices = [row for row in entry["pending"]
                       if row.get("kind") == "sync_failure"]
            self.assertEqual(len(notices), 1)
            self.assertIn("HOST REACHABLE", notices[0]["summary"])
            waiting = hook._watcher_tick(self.key, now=130,
                                         notifier=lambda *_: None)
            self.assertFalse(waiting["due"])
            second = hook._watcher_tick(self.key, now=160,
                                        notifier=lambda *_: None)
            entry = hook._read_state(
                hook._watcher_state_path())["subscriptions"][self.key]
            self.assertEqual(second["retry_in_seconds"], 120)
            self.assertEqual(entry["next_poll_at_epoch"], 280)
            self.assertEqual(len([row for row in entry["pending"]
                                  if row.get("kind") == "sync_failure"]), 1)
        status = hook._watcher_status_payload()
        row = status["subscriptions"][0]
        self.assertEqual(row["sync_failure_code"], "envelope_too_large")
        self.assertEqual(row["sync_failure_count"], 2)


if __name__ == "__main__":
    unittest.main()
