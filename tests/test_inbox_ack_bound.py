"""The watcher's peek-then-acknowledge never marks an unseen message read.

A message posted between the watcher's peek (mark_read=0) and its
acknowledgement (mark_read=1) used to be acknowledged on the host without
being staged locally, so the session's check_inbox skipped it. Disposable
databases, listeners and watcher directories only.
"""

import importlib.util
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


core = load("inbox_ack_bound_core", ROOT / "attacca.py")
hook = load("inbox_ack_bound_hook", ROOT / "hooks/session_start.py")

READER = "shared.director.codex"
WRITER = "shared.director.claude"


class InboxAcknowledgementBoundTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "home").mkdir()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.root / "home"), "ATTACCA_RUNTIME": "codex",
            "ATTACCA_DEVICE_ID": "inbox-bound-device",
            "ATTACCA_WATCHER_DIR": str(self.root / "watcher"),
            "ATTACCA_DISABLE_WATCHER": "1",
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.db = self.root / "inbox.db"
        self.conn = core.connect(self.db)
        self.addCleanup(self.conn.close)
        core.project_init(self.conn, "setup", "human", path=self.checkout,
                          project_id="shared", name="Shared")
        for actor, runtime in ((READER, "codex"), (WRITER, "claude")):
            core.agent_register(self.conn, "shared", actor, "agent",
                                agent_id=actor, role="director",
                                runtime=runtime)

    def send(self, body):
        return core.room_send(self.conn, "shared", WRITER, "agent", body,
                              mentions=[READER])

    def test_server_bound_keeps_a_late_message_unread(self):
        self.send("FIRST")
        peek = core.inbox_read(self.conn, "shared", READER, mark_read=False)
        self.assertEqual([row["body"] for row in peek["messages"]], ["FIRST"])
        self.send("ARRIVED-BETWEEN-PEEK-AND-ACK")
        ack = core.inbox_read(self.conn, "shared", READER, mark_read=True,
                              through_seq=peek["scanned_through_seq"])
        self.assertEqual([row["body"] for row in ack["messages"]], ["FIRST"])
        self.assertEqual(ack["read_cursor"], peek["scanned_through_seq"])
        self.assertTrue(ack["may_have_more"])
        later = core.inbox_read(self.conn, "shared", READER, mark_read=True)
        self.assertEqual([row["body"] for row in later["messages"]],
                         ["ARRIVED-BETWEEN-PEEK-AND-ACK"])

    def test_bound_is_a_no_op_when_nothing_arrived(self):
        self.send("ONLY")
        peek = core.inbox_read(self.conn, "shared", READER, mark_read=False)
        ack = core.inbox_read(self.conn, "shared", READER, mark_read=True,
                              through_seq=peek["scanned_through_seq"])
        unbounded = peek["scanned_through_seq"]
        self.assertEqual(ack["read_cursor"], unbounded)
        self.assertFalse(ack["may_have_more"])

    def test_http_route_and_watcher_refresh_use_the_bound(self):
        server = core.AttaccaServer(("127.0.0.1", 0), self.db)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%s" % server.server_address[1]
        status = {"project_id": "shared", "status": "linked",
                  "root": str(self.checkout),
                  "link_path": str(self.checkout / ".attacca/project.json")}
        config = {"url": url, "actor": READER, "owner": ""}
        key = hook._register_watcher_subscription(
            status, ROOT, config, runtime="codex", now=0)
        entry = hook._read_state(hook._watcher_state_path())[
            "subscriptions"][key]
        self.send("FIRST")
        original = hook._watcher_inbox_page
        calls = []

        def racing(entry_value, mark_read=False, limit=25, opener=None,
                   through_seq=None):
            calls.append((mark_read, through_seq))
            if mark_read and len(calls) == 2:
                # Another participant posts between peek and acknowledgement.
                self.send("RACED")
            page = original(entry_value, mark_read=mark_read, limit=limit,
                            opener=opener, through_seq=through_seq)
            if mark_read and len(calls) == 2:
                # The bounded acknowledgement covers only the peeked message
                # and leaves the raced one unread for the next page.
                self.assertEqual([row["body"] for row in page["messages"]],
                                 ["FIRST"])
                self.assertTrue(page["may_have_more"])
            return page

        with mock.patch.object(hook, "_watcher_inbox_page", racing):
            hook._watcher_refresh_inbox_entry(key, entry)
        first_peek_through = calls[1][1]
        self.assertIsNotNone(first_peek_through)
        staged = [row["body"] for row in hook._read_state(
            hook._watcher_state_path())["subscriptions"][key]["attention"]]
        # Every message the host now treats as read was staged first.
        self.assertEqual(staged, ["FIRST", "RACED"])
        remaining = core.inbox_read(self.conn, "shared", READER,
                                    mark_read=False)
        self.assertEqual(remaining["messages"], [])

    def test_an_older_server_ack_beyond_the_peek_is_still_staged(self):
        status = {"project_id": "shared", "status": "linked",
                  "root": str(self.checkout),
                  "link_path": str(self.checkout / ".attacca/project.json")}
        key = hook._register_watcher_subscription(
            status, ROOT, {"url": "http://127.0.0.1:19082", "actor": READER},
            runtime="codex", now=0)
        entry = hook._read_state(hook._watcher_state_path())[
            "subscriptions"][key]
        first = {"event_id": "ev-1", "seq": 1, "actor": WRITER,
                 "body": "PEEKED", "mentions": [READER]}
        raced = {"event_id": "ev-2", "seq": 2, "actor": WRITER,
                 "body": "ACKED-BY-OLD-SERVER", "mentions": [READER]}
        pages = [
            {"messages": [first], "read_cursor": 0, "scanned_through_seq": 1,
             "may_have_more": False},
            # A server without through_seq support acknowledges both.
            {"messages": [first, raced], "read_cursor": 2,
             "may_have_more": False},
        ]
        with mock.patch.object(hook, "_watcher_inbox_page",
                               side_effect=pages):
            result = hook._watcher_refresh_inbox_entry(key, entry)
        staged = hook._read_state(hook._watcher_state_path())[
            "subscriptions"][key]["attention"]
        self.assertEqual([row["body"] for row in staged],
                         ["PEEKED", "ACKED-BY-OLD-SERVER"])
        self.assertTrue(all(row["acknowledged"] for row in staged))
        self.assertEqual(result["staged"], 2)


if __name__ == "__main__":
    unittest.main()
