"""A (re)started watcher retries latched subscriptions immediately.

After an update or server restart the daemon restarts on new code; a
subscription latched as auth_required by the previous code must not wait out
the back-off that code scheduled before the new recovery path runs.
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "attacca_watcher_rearm_on_start_test", ROOT / "hooks/session_start.py")
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)


class RearmOnStartTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        sandbox = Path(self.temporary.name).resolve()
        environment = mock.patch.dict(os.environ, {
            "HOME": str(sandbox / "home"),
            "ATTACCA_WATCHER_DIR": str(sandbox / "watcher"),
            "ATTACCA_DISABLE_WATCHER": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_only_latched_subscriptions_become_due_and_must_reprove(self):
        far = 4102444800  # 2100-01-01: the old code's back-off deadline

        def seed(state):
            state["subscriptions"] = {
                "latched": {"auth_required": True, "next_poll_at_epoch": far,
                            "offline_mode": "auth_required"},
                "bootstrap": {"sync_bootstrap_error": "sync snapshot changed server,"
                              " project, or human principal",
                              "next_poll_at_epoch": far},
                "healthy": {"next_poll_at_epoch": far, "canonical_actor_id": "p.director.claude.x"},
            }

        watch._mutate_state(watch._watcher_state_path(), seed)
        rearmed = watch._rearm_latched_subscriptions(source="test")
        self.assertEqual(sorted(rearmed), ["bootstrap", "latched"])
        state = watch._read_state(watch._watcher_state_path())["subscriptions"]
        for key in ("latched", "bootstrap"):
            self.assertEqual(state[key]["next_poll_at_epoch"], 0)
            self.assertTrue(state[key]["identity_refresh_required"])
        # Latches are not cleared by scheduling alone.
        self.assertTrue(state["latched"]["auth_required"])
        self.assertEqual(state["healthy"]["next_poll_at_epoch"], far)
        self.assertNotIn("identity_refresh_required", state["healthy"])

    def test_daemon_start_calls_the_rearm_before_the_first_tick(self):
        source = (ROOT / "hooks/session_start.py").read_text(encoding="utf-8")
        loop = source[source.index("def _watcher_daemon_loop("):]
        self.assertLess(loop.index('_rearm_latched_subscriptions(source="daemon_start")'),
                        loop.index("while True:"))


if __name__ == "__main__":
    unittest.main()
