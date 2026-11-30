"""Watcher recovery when login protection changes the human principal.

Reproduces the latch reported from a live install: a compatibility server
recorded the sync principal as the legacy owner ``user``; after login
protection was enabled the same client key proves account ``jack`` for the
same server, workspace and AI actor. Every database, listener, HOME and
watcher directory is a disposable fixture.
"""

import hashlib
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = load("watcher_principal_change_hook", ROOT / "hooks/session_start.py")
core = load("watcher_principal_change_core", ROOT / "attacca.py")

LATCH_MESSAGE = "sync snapshot changed server, project, or human principal"


class WatcherPrincipalChangeTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.checkout = self.root / "checkout"
        (self.checkout / ".attacca").mkdir(parents=True)
        (self.checkout / ".attacca/project.json").write_text(
            json.dumps({"schema_version": 1, "project_id": "shared"}))
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "ATTACCA_RUNTIME": "codex",
            "ATTACCA_DEVICE_ID": "principal-test-device",
            "ATTACCA_WATCHER_DIR": str(self.root / "watcher"),
            "ATTACCA_DISABLE_WATCHER": "1",
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.actor = "shared.director.codex"
        self.db = self.root / "principal.db"
        connection = core.connect(self.db)
        try:
            core.project_init(connection, "setup", "human", path=self.checkout,
                              project_id="shared", name="Shared")
            # Compatibility era: the actor's owner label is the placeholder
            # ``user`` and no account exists yet.
            core.set_current_owner("user")
            try:
                core.agent_register(
                    connection, "shared", self.actor, "agent",
                    agent_id=self.actor, role="director", runtime="codex")
            finally:
                core.set_current_owner(None)
        finally:
            connection.close()
        self.server = core.AttaccaServer(("127.0.0.1", 0), self.db)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:%s" % self.server.server_address[1]
        self.config = {"url": self.url, "actor": "codex", "owner": "user"}
        self.status = {"project_id": "shared", "status": "linked",
                       "root": str(self.checkout),
                       "link_path": str(self.checkout / ".attacca/project.json")}
        self.terminal = hook._terminal_flow_module()
        self.instance = self.terminal.load_client_instance_id(runtime="codex")
        self.key = hook._register_watcher_subscription(
            self.status, ROOT, self.config, runtime="codex", now=0)
        compat = self.tick(now=100)
        self.assertTrue(compat["ok"], compat)
        self.assertEqual(self.entry()["sync_scope"]["principal_id"], "user")
        self.old_scope = dict(self.entry()["sync_scope"])

    # -- helpers ---------------------------------------------------------

    def entry(self):
        return hook._read_state(hook._watcher_state_path())["subscriptions"][self.key]

    def update(self, **fields):
        def mutate(state):
            state["subscriptions"][self.key].update(fields)
        hook._mutate_state(hook._watcher_state_path(), mutate)

    def tick(self, now, **options):
        with mock.patch.object(hook, "_terminal_flow_notice", return_value={
                "message": "Authorization pending (isolated test)",
                "result": {"status": "pending", "interval": 60}}):
            return hook._watcher_tick(
                self.key, now=now, notifier=lambda *_: None, **options)

    def enable_login_for_jack(self):
        """Owner turns login protection ON; this client's key is jack's."""
        connection = core.connect(self.db)
        try:
            core.auth_create_user(connection, "jack", "isolated-test-password",
                                  is_admin=True, bootstrap=True)
            user = connection.execute(
                "SELECT * FROM auth_users WHERE username='jack'").fetchone()
            principal = core._auth_principal(
                connection, user, "session", actor_type="human")
            # Activation claims the single-user legacy owner label.
            self.assertEqual(
                core.auth_claim_single_user_legacy_owner_aliases(
                    connection, principal), ["user"])
            connection.execute(
                "INSERT OR IGNORE INTO auth_project_memberships"
                " (user_id,project_id,granted_at,granted_by) VALUES (?,?,?,?)",
                (user["user_id"], "shared", core.now_iso(), "jack"))
            credential = core.auth_client_key_create(
                connection, principal, "Isolated client", self.instance,
                memberships=["shared"], device_id="principal-test-device")
            core.server_settings_store(connection, {
                "auth.activation_requested": True, "auth.activated": True})
        finally:
            connection.close()
        self.terminal.save_terminal_credential(
            self.url, credential, device_id="principal-test-device",
            client_instance_id=self.instance, runtime="codex")
        return credential

    def latch_like_live_install(self):
        """The exact persisted state reported by `watch status`."""
        self.update(
            auth_required=True, identity_refresh_required=True,
            offline_mode="auth_required", offline_mirror_stale=True,
            sync_bootstrap_error=LATCH_MESSAGE, last_error=LATCH_MESSAGE,
            next_poll_at_epoch=150)

    def room_bodies(self):
        connection = core.connect(self.db)
        try:
            rows = connection.execute(
                "SELECT payload FROM events WHERE project_id='shared'"
                " AND event_type='room.message'").fetchall()
        finally:
            connection.close()
        return [json.loads(row["payload"]).get("body") for row in rows]

    # -- tests -----------------------------------------------------------

    def test_reproduces_the_latch_then_rebuilds_for_the_new_principal(self):
        self.enable_login_for_jack()
        self.latch_like_live_install()
        old_mirror = hook._watcher_build_offline_adapter(self.entry())
        old_mirror_bytes = old_mirror.mirror_path.read_bytes()
        # The pre-fix behaviour: the only snapshot path refused the
        # credential-proven principal and re-latched auth_required forever.
        with self.assertRaisesRegex(hook.HostedAuthenticationRequired,
                                    LATCH_MESSAGE):
            hook._watcher_fetch_sync_snapshot(self.entry())

        result = self.tick(now=200)

        self.assertTrue(result["ok"], result)
        entry = self.entry()
        self.assertEqual(entry["sync_scope"]["principal_id"], "jack")
        self.assertEqual(entry["sync_scope"]["actor_id"], self.actor)
        self.assertEqual(entry["sync_scope"]["server_id"],
                         self.old_scope["server_id"])
        for field in ("auth_required", "identity_refresh_required",
                      "sync_bootstrap_error"):
            self.assertNotIn(field, entry)
        self.assertIsNone(entry.get("last_error"))
        self.assertEqual(entry["offline_mode"], "online")
        self.assertFalse(entry["offline_mirror_stale"])
        self.assertTrue(entry["last_poll_at"])
        change = entry["principal_change"]
        self.assertEqual((change["from_principal"], change["to_principal"]),
                         ("user", "jack"))
        self.assertFalse(change["quarantined"])
        # The old projection is kept: in place and as a private backup copy.
        self.assertEqual(old_mirror.mirror_path.read_bytes(), old_mirror_bytes)
        backup = Path(change["backup_path"])
        self.assertEqual(backup.read_bytes(), old_mirror_bytes)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        notices = [row for row in entry["pending"]
                   if row.get("kind") == "principal_change"]
        self.assertEqual(len(notices), 1)
        self.assertIn("instead of 'user'", notices[0]["summary"])
        # New writes queue under the new principal's own outbox.
        current = hook._watcher_build_offline_adapter(entry)
        self.assertEqual(current.scope["principal_id"], "jack")
        self.assertNotEqual(current.directory, old_mirror.directory)
        quiet = self.tick(now=261)
        self.assertTrue(quiet["ok"], quiet)
        self.assertNotIn("auth_required", self.entry())

    def test_old_principal_outbox_is_quarantined_never_replayed_silently(self):
        old_adapter = hook._watcher_build_offline_adapter(self.entry())
        old_adapter.queue_mutation(
            "room.send", {"body": "QUEUED-AS-USER-MUST-NOT-BECOME-JACK"},
            client_mutation_id="cm_queued_as_user_0001")
        journal = {path.name: path.read_bytes()
                   for path in old_adapter.journal_directory.iterdir()}
        self.enable_login_for_jack()
        self.latch_like_live_install()

        result = self.tick(now=200)

        self.assertTrue(result["ok"], result)
        entry = self.entry()
        self.assertEqual(entry["sync_scope"]["principal_id"], "jack")
        self.assertNotIn("auth_required", entry)
        # Preserved byte-for-byte and never sent to the host.
        self.assertEqual(journal, {
            path.name: path.read_bytes()
            for path in old_adapter.journal_directory.iterdir()})
        self.assertEqual(len(old_adapter.pending_mutations()), 1)
        self.assertNotIn("QUEUED-AS-USER-MUST-NOT-BECOME-JACK",
                         self.room_bodies())
        current = hook._watcher_build_offline_adapter(entry)
        self.assertEqual(current.pending_mutations(), [])
        quarantine = entry["quarantined_outboxes"][0]
        self.assertEqual(quarantine["pending_count"], 1)
        self.assertEqual(quarantine["mutations"][0]["client_mutation_id"],
                         "cm_queued_as_user_0001")
        self.assertEqual(quarantine["outbox_directory"],
                         str(old_adapter.outbox_directory))
        # watch status and the hook brief both surface count + review path.
        status = hook._watcher_status_payload()
        row = next(item for item in status["subscriptions"]
                   if item["key"] == self.key)
        self.assertEqual(row["quarantined_write_count"], 1)
        self.assertEqual(status["quarantined_write_count"], 1)
        self.assertEqual(row["principal_id"], "jack")
        self.assertEqual(row["transport_health"]["state"] in {
            "ready", "mirror_stale", "not_verified", "daemon_stopped"}, True)
        notice = next(item for item in entry["pending"]
                      if item.get("kind") == "principal_change")
        self.assertIn("1 offline write(s) queued as 'user' were QUARANTINED",
                      notice["summary"])
        self.assertIn("attacca watch status", notice["summary"])
        self.assertIn(str(old_adapter.outbox_directory), notice["summary"])
        # Once the one-time FIFO row is consumed, SessionStart keeps a
        # short reminder until a human resolves the quarantine.
        self.update(pending=[])
        reminder = hook._watcher_quarantine_notice(self.entry())
        self.assertIn("QUARANTINED OFFLINE WRITES", reminder["context"])
        self.assertIn("NOT replayed as 'jack'", reminder["context"])
        # Further ticks keep syncing reads and never replay the old outbox.
        self.assertTrue(self.tick(now=400, force=True)["ok"])
        self.assertNotIn("QUEUED-AS-USER-MUST-NOT-BECOME-JACK",
                         self.room_bodies())

    def test_explicit_reviewed_replay_records_the_write_as_the_new_principal(self):
        old_adapter = hook._watcher_build_offline_adapter(self.entry())
        old_adapter.queue_mutation(
            "room.send", {"body": "REVIEWED-THEN-REPLAYED"},
            client_mutation_id="cm_reviewed_replay_0001")
        self.enable_login_for_jack()
        self.assertTrue(self.tick(now=200)["ok"])
        listing = hook._watcher_quarantine_command()
        self.assertEqual(listing["quarantined_write_count"], 1)
        refused = hook._watcher_quarantine_command(
            replay=True, as_principal="user")
        self.assertFalse(refused["ok"], refused)
        self.assertNotIn("REVIEWED-THEN-REPLAYED", self.room_bodies())

        replay = hook._watcher_quarantine_command(
            replay=True, as_principal="jack")
        self.assertTrue(replay["ok"], replay)
        self.assertTrue(self.tick(now=300, force=True)["ok"])
        self.assertEqual(self.room_bodies().count("REVIEWED-THEN-REPLAYED"), 1)
        connection = core.connect(self.db)
        try:
            row = connection.execute(
                "SELECT owner FROM events WHERE event_type='room.message'"
                " ORDER BY seq DESC LIMIT 1").fetchone()
        finally:
            connection.close()
        self.assertEqual(row["owner"], "jack")
        self.assertEqual(self.entry()["quarantined_outboxes"][0]["status"],
                         "replayed")
        self.assertEqual(
            hook._watcher_quarantine_overview(self.entry())[
                "quarantined_write_count"], 0)
        again = hook._watcher_quarantine_command(
            replay=True, as_principal="jack")
        self.assertFalse(again["ok"])
        self.assertTrue(self.tick(now=400, force=True)["ok"])
        self.assertEqual(self.room_bodies().count("REVIEWED-THEN-REPLAYED"), 1)
        # The original outbox is still intact for audit.
        self.assertEqual(len(old_adapter.pending_mutations()), 1)

    def test_lifecycle_activation_performs_the_same_principal_rebuild(self):
        self.enable_login_for_jack()
        self.latch_like_live_install()
        result = hook._watcher_activate_identity_sync(
            self.status, self.config, runtime="codex")
        self.assertTrue(result["ok"], result)
        entry = self.entry()
        self.assertEqual(entry["sync_scope"]["principal_id"], "jack")
        self.assertNotIn("sync_bootstrap_error", entry)
        self.assertNotIn("auth_required", entry)

    def test_watch_start_and_setup_wake_latched_subscriptions_now(self):
        self.enable_login_for_jack()
        self.latch_like_live_install()
        self.update(next_poll_at_epoch=10 ** 12)
        with mock.patch.object(hook, "_ensure_registered_watcher",
                               return_value={"ok": True, "started": False}):
            started = hook._explicit_watcher_start(
                self.status, ROOT, self.config, runtime="codex")
        self.assertIn(self.key, started["identity_refresh"]["keys"])
        self.assertEqual(self.entry()["next_poll_at_epoch"], 0)
        self.assertEqual(self.entry()["wake_reason"],
                         "identity_refresh_requested")
        recovered = self.tick(now=200)
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(self.entry()["sync_scope"]["principal_id"], "jack")
        # A healthy subscription is not woken by a later explicit start.
        self.update(next_poll_at_epoch=10 ** 12)
        with mock.patch.object(hook, "_ensure_registered_watcher",
                               return_value={"ok": True}):
            again = hook._explicit_watcher_start(
                self.status, ROOT, self.config, runtime="codex")
        self.assertEqual(again["identity_refresh"]["keys"], [])
        self.assertEqual(self.entry()["next_poll_at_epoch"], 10 ** 12)

    def test_credential_hot_load_alone_triggers_the_refresh(self):
        credential = self.enable_login_for_jack()
        # No latch yet: the hot-loaded key itself must start the rebuild.
        result = self.tick(now=101)
        self.assertTrue(result["ok"], result)
        entry = self.entry()
        self.assertEqual(entry["sync_scope"]["principal_id"], "jack")
        self.assertEqual(entry["verified_credential_fingerprint"],
                         hashlib.sha256(credential["token"].encode()).hexdigest())

    def test_anonymous_principal_drift_still_fails_closed(self):
        # Without a credential nothing proves a new human: the compatibility
        # owner changing must keep the cached authority latched.
        connection = core.connect(self.db)
        try:
            connection.execute(
                "UPDATE agents SET owner='mallory' WHERE agent_id=?",
                (self.actor,))
            connection.commit()
        finally:
            connection.close()
        self.update(identity_refresh_required=True, next_poll_at_epoch=0)
        result = self.tick(now=200)
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["authentication_required"], result)
        self.assertEqual(self.entry()["sync_scope"]["principal_id"], "user")
        self.assertIn(LATCH_MESSAGE, self.entry()["last_error"])

    def test_principal_change_rule_is_exact(self):
        previous = dict(self.old_scope)
        changed = dict(previous, principal_id="jack")
        allowed = hook._watcher_principal_change_allowed
        self.assertTrue(allowed(previous, changed, credential_sent=True))
        self.assertFalse(allowed(previous, changed, credential_sent=False))
        self.assertFalse(allowed(previous, previous, credential_sent=True))
        for field, value in (("server_id", "srv_other"),
                             ("project_id", "other"),
                             ("actor_id", "shared.director.codex.gibbs"),
                             ("role", "worker"), ("actor_type", "human")):
            with self.subTest(field=field):
                self.assertFalse(allowed(
                    previous, dict(changed, **{field: value}),
                    credential_sent=True))


if __name__ == "__main__":
    unittest.main()
