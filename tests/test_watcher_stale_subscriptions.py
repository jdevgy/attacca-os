"""Stale-root and duplicate watcher subscriptions (parent-folder registrations).

Reported from a live install: child workspaces were subscribed with the PARENT
folder ``/workspace`` as root beside the correct ``/workspace/<child>`` entries,
and ``setup`` added yet another entry for the same project and root. All paths
live in a temporary sandbox; no network or shared server is touched.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "attacca_watcher_stale_subscriptions_test", ROOT / "hooks/session_start.py")
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)


class StaleSubscriptionTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.sandbox = Path(self.temporary.name).resolve()
        environment = mock.patch.dict(os.environ, {
            "HOME": str(self.sandbox / "home"),
            "ATTACCA_WATCHER_DIR": str(self.sandbox / "watcher"),
            "ATTACCA_RUNTIME": "codex",
            "ATTACCA_DEVICE_ID": "stale-device",
            "ATTACCA_CLIENT_INSTANCE": "stale-client",
            "ATTACCA_DISABLE_WATCHER": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.config = {"url": "http://127.0.0.1:19081", "actor": "codex"}
        self.parent = self.sandbox / "workspace"
        self.parent.mkdir()
        self.child = self.make_link(self.parent / "event-collector",
                                    "event-collector")

    def make_link(self, root, project):
        link = root / ".attacca" / "project.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_text(json.dumps({"schema_version": 1,
                                    "project_id": project}) + "\n")
        return root

    def register(self, root, project, link_root=None, actor="codex", now=0,
                 **fields):
        link_root = link_root or root
        status = {"status": "linked", "project_id": project,
                  "root": str(root),
                  "link_path": str(link_root / ".attacca/project.json")}
        config = dict(self.config, actor=actor)
        key = watch._register_watcher_subscription(
            status, ROOT, config, runtime="codex", now=now)
        if fields:
            self.update(key, **fields)
        return key

    def state(self):
        return watch._read_state(watch._watcher_state_path())

    def update(self, key, **fields):
        def mutate(state):
            state["subscriptions"][key].update(fields)
        watch._mutate_state(watch._watcher_state_path(), mutate)

    def test_parent_folder_root_is_pruned_and_logged_correct_root_kept(self):
        good = self.register(self.child, "event-collector",
                             canonical_actor_id="event-collector.director.codex")
        stale = self.register(
            self.parent, "event-collector", link_root=self.child,
            canonical_actor_id="event-collector.director.codex",
            attention=[{"message_key": "event:ev-1", "seq": 4,
                        "body": "STAGED-MAIL-MUST-SURVIVE"}])
        self.assertEqual(watch._watcher_root_link_state(
            self.state()["subscriptions"][stale])[0], "mismatch")

        result = watch._prune_stale_and_duplicate_subscriptions()

        subscriptions = self.state()["subscriptions"]
        self.assertIn(good, subscriptions)
        self.assertNotIn(stale, subscriptions)
        self.assertEqual([row["key"] for row in result["pruned"]], [stale])
        self.assertIn("parent folder", result["pruned"][0]["reason"])
        self.assertEqual(result["pruned"][0]["merged_into"], good)
        self.assertEqual(
            [row["body"] for row in subscriptions[good]["attention"]],
            ["STAGED-MAIL-MUST-SURVIVE"])
        log = self.state()["subscription_prune_log"]
        self.assertEqual(log[-1]["key"], stale)
        self.assertEqual(log[-1]["action"], "removed")
        self.assertEqual(log[-1]["root"], str(self.parent))
        status = watch._watcher_status_payload()
        self.assertEqual(status["subscription_prune_log"][-1]["key"], stale)
        watcher_log = watch._watcher_state_path().with_name("watcher.log")
        self.assertIn(stale, watcher_log.read_text())

    def test_root_linked_to_another_workspace_is_stale(self):
        self.make_link(self.parent, "parent-workspace")
        stale = self.register(self.parent, "event-collector",
                              link_root=self.child)
        legit = self.register(self.parent, "parent-workspace")
        nested = self.child / "src"
        nested.mkdir()
        # A subdirectory of a linked checkout is a valid registration.
        inner = self.register(nested, "event-collector", link_root=self.child)
        result = watch._prune_stale_and_duplicate_subscriptions()
        subscriptions = self.state()["subscriptions"]
        self.assertNotIn(stale, subscriptions)
        self.assertIn(legit, subscriptions)
        self.assertIn(inner, subscriptions)
        self.assertIn("names workspace parent-workspace",
                      result["pruned"][0]["reason"])

    def test_unprovable_roots_are_left_to_the_grace_period(self):
        gone = self.make_link(self.sandbox / "gone", "gone")
        missing = self.register(gone, "gone")
        # A deleted link is sustained-absence evidence for the grace period,
        # never an immediate prune.
        (gone / ".attacca/project.json").unlink()
        broken = self.make_link(self.sandbox / "broken", "broken")
        (broken / ".attacca/project.json").write_text("{not json")
        unreadable = self.register(broken, "broken")
        result = watch._prune_stale_and_duplicate_subscriptions()
        self.assertEqual(result["pruned"], [])
        self.assertIn(missing, self.state()["subscriptions"])
        self.assertIn(unreadable, self.state()["subscriptions"])

    def test_root_outside_its_recorded_checkout_is_stale(self):
        other = self.sandbox / "elsewhere"
        other.mkdir()
        key = self.register(other, "event-collector", link_root=self.child)
        result = watch._prune_stale_and_duplicate_subscriptions()
        self.assertNotIn(key, self.state()["subscriptions"])
        self.assertIn("outside the linked checkout",
                      result["pruned"][0]["reason"])

    def test_stale_root_with_pending_outbox_writes_is_kept_and_reported(self):
        stale = self.register(self.parent, "event-collector",
                              link_root=self.child)
        for count in (2, None):
            with self.subTest(count=count), mock.patch.object(
                    watch, "_watcher_outbox_unsent_count",
                    return_value=count):
                result = watch._prune_stale_and_duplicate_subscriptions()
                entry = self.state()["subscriptions"][stale]
                self.assertEqual(result["pruned"], [])
                self.assertEqual(result["retained"][0]["key"], stale)
                self.assertEqual(
                    result["retained"][0]["unsent_outbox_writes"], count)
                self.assertIn("stale root", entry["stale_root_retained_reason"])
        with mock.patch.object(watch, "_watcher_outbox_unsent_count",
                               return_value=0):
            drained = watch._prune_stale_and_duplicate_subscriptions()
        self.assertEqual([row["key"] for row in drained["pruned"]], [stale])

    def test_duplicates_by_server_project_root_and_actor_keep_the_newest(self):
        actor = "event-collector.director.codex"
        hook_key = self.register(self.child, "event-collector", actor="codex",
                                 canonical_actor_id=actor,
                                 pending=[{"fingerprint": "f-1",
                                           "summary": "HOOK-NOTICE"}])
        setup_key = self.register(self.child, "event-collector", actor=actor)
        self.assertNotEqual(hook_key, setup_key)
        other_actor = self.register(
            self.child, "event-collector", actor="codex-two",
            canonical_actor_id="event-collector.worker.codex")
        self.update(hook_key, last_registered_at="2026-01-01T00:00:00+00:00")
        self.update(setup_key, last_registered_at="2026-01-02T00:00:00+00:00")

        result = watch._prune_stale_and_duplicate_subscriptions()

        subscriptions = self.state()["subscriptions"]
        self.assertEqual(sorted(subscriptions),
                         sorted([setup_key, other_actor]))
        self.assertEqual(result["deduplicated"][0]["key"], hook_key)
        self.assertEqual(
            [row["summary"] for row in subscriptions[setup_key]["pending"]],
            ["HOOK-NOTICE"])

    def test_duplicate_with_pending_outbox_is_never_removed(self):
        actor = "event-collector.director.codex"
        older = self.register(self.child, "event-collector", actor="codex",
                              canonical_actor_id=actor,
                              last_registered_at="2026-01-01T00:00:00+00:00")
        newer = self.register(self.child, "event-collector", actor=actor)
        with mock.patch.object(watch, "_watcher_outbox_unsent_count",
                               side_effect=lambda entry: 1
                               if entry.get("key") == older else 0):
            result = watch._prune_stale_and_duplicate_subscriptions()
            # The every-tick dedupe honours the same guard.
            hygiene = watch._prune_missing_watcher_subscriptions(now=10)
        subscriptions = self.state()["subscriptions"]
        self.assertIn(older, subscriptions)
        self.assertIn(newer, subscriptions)
        self.assertEqual(result["retained"][0]["key"], older)
        self.assertEqual(hygiene["deduplicated"], [])
        self.assertEqual(hygiene["retained"][0]["key"], older)

    def test_watch_start_reuses_the_existing_registration_for_setup(self):
        actor = "event-collector.director.codex"
        status = {"status": "linked", "project_id": "event-collector",
                  "root": str(self.child),
                  "link_path": str(self.child / ".attacca/project.json")}
        hook_key = self.register(self.child, "event-collector", actor="codex",
                                 canonical_actor_id=actor)
        with mock.patch.object(watch, "_ensure_registered_watcher",
                               side_effect=lambda key, *_: {
                                   "ok": True, "subscription_key": key}):
            # setup passes the canonical actor (a different key hash).
            result = watch._explicit_watcher_start(
                status, ROOT, dict(self.config, actor=actor), runtime="codex")
        self.assertTrue(result["subscription_reused"])
        self.assertEqual(result["subscription_key"], hook_key)
        self.assertEqual(list(self.state()["subscriptions"]), [hook_key])

    def test_daemon_start_prunes_before_the_first_tick(self):
        stale = self.register(self.parent, "event-collector",
                              link_root=self.child)
        ticks = []
        with mock.patch.object(watch, "_watcher_tick",
                               side_effect=lambda key, **_: ticks.append(key)):
            watch._watcher_daemon_loop(
                ROOT, "stale-test-nonce", wait=lambda _: None,
                max_ticks=1, launch_identity={
                    "launch_version": "test", "launch_hook_sha256": "0" * 64,
                    "launch_fingerprint": "0" * 64})
        self.assertNotIn(stale, ticks)
        self.assertNotIn(stale, self.state()["subscriptions"])
        self.assertEqual(self.state()["subscription_prune_log"][-1]["source"],
                         "daemon_start")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_linked_child_of_a_git_parent_uses_its_own_folder_as_root(self):
        subprocess.run(["git", "init", "-q", str(self.parent)], check=True,
                       capture_output=True)
        status = watch.prompt_status(str(self.child))
        self.assertEqual(status["status"], "linked")
        self.assertEqual(status["project_id"], "event-collector")
        self.assertEqual(Path(status["root"]), self.child)
        nested = self.child / "pkg"
        nested.mkdir()
        self.assertEqual(Path(watch.prompt_status(str(nested))["root"]),
                         self.child)
        # A link above the Git root keeps the Git root (a valid sub-checkout).
        sub = self.parent / "event-collector" / "vendored"
        sub.mkdir()
        subprocess.run(["git", "init", "-q", str(sub)], check=True,
                       capture_output=True)
        self.assertEqual(Path(watch.prompt_status(str(sub))["root"]), sub)


if __name__ == "__main__":
    unittest.main()
