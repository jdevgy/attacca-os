"""Independent chat privacy and upgrade checks against the source backend.

Every database and identity is disposable. These tests neither discover nor
contact an installed plugin or a running shared service.
"""

import base64
import copy
import hashlib
import http.client
import importlib.util
import json
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("chat_security_fixture", ROOT / "attacca.py")
c = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(c)


class ChatIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "existing.db"
        self.conn = c.connect(self.db)
        self.addCleanup(self.conn.close)
        c.set_current_owner("fixture-owner")
        c.set_current_git_context("main", "fixture-revision", "fixture-device")
        c.project_init(self.conn, "setup", "human", path=self.temp.name,
                       project_id="p", name="Existing project")
        self.director = "p.director.codex"
        self.worker = "p.worker.claude"
        self.peer = "p.worker.kimi"
        self.advisor = "p.advisor.cline"
        for actor, role, runtime in ((self.director, "director", "codex"),
                (self.worker, "worker", "claude"), (self.peer, "worker", "kimi"),
                (self.advisor, "advisor", "cline")):
            c.agent_register(self.conn, "p", "setup", "human", agent_id=actor,
                             role=role, runtime=runtime)

    def dm(self):
        return c.conversation_create(
            self.conn, "p", self.worker, "agent", kind="direct",
            participants=[self.worker, self.peer], name="Private chat",
            purpose="Private purpose canary", usage_guidance="Private guidance canary")["conversation"]

    def group(self):
        return c.conversation_create(
            self.conn, "p", self.worker, "agent", kind="group", name="Worker group",
            allowed_roles=["worker"], purpose="Worker purpose canary",
            usage_guidance="Worker guidance canary")["conversation"]

    def send(self, body, conversation_id="main", actor=None, **kwargs):
        return c.room_send(self.conn, "p", actor or self.worker, "agent", body,
                           conversation_id=conversation_id, **kwargs)

    def scope(self, actor):
        return {"server_id": "srv_chat_fixture", "project_id": "p",
                "principal_id": "usr_fixture", "actor_id": actor,
                "actor_type": "agent", "role": c._registered_actor_role(self.conn, "p", actor)}

    def upload(self, conversation_id="main", actor=None, content=b"Private file content canary"):
        return c.attachment_upload(self.conn, "p", actor or self.worker, "agent", "Private-filename-canary.md",
            content_base64=base64.b64encode(content).decode(), conversation_id=conversation_id)["attachment"]

    def assert_absent(self, value, *canaries):
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        for canary in canaries:
            self.assertNotIn(canary, rendered)

    def session(self, actor):
        session = c.McpSession(self.db, default_project="p", actor=actor, actor_type="agent",
                               detect_cwd=False, owner="fixture-owner", preserve_actor_identity=True)
        session.conn = self.conn
        return session

    def test_direct_chat_visible_only_to_exact_participants_not_directors_or_humans(self):
        conversation = self.dm()
        conv_id = conversation["conversation_id"]
        message = self.send("Direct-message-body-canary", conv_id)
        for actor, actor_type in ((self.director, "agent"), (self.advisor, "agent"), ("web.some-admin", "human")):
            with self.subTest(actor=actor):
                self.assert_absent(c.conversation_list(self.conn, "p", actor, actor_type), conv_id, "Private purpose canary", "Private guidance canary")
                with self.assertRaises(c.AuthorizationError):
                    c.conversation_history(self.conn, "p", conv_id, actor, actor_type)
                with self.assertRaises(c.AuthorizationError):
                    c.room_send(self.conn, "p", actor, actor_type, "intrusion", conversation_id=conv_id)
        result = c.conversation_history(self.conn, "p", conv_id, self.peer, "agent")
        self.assertEqual(result["messages"][0]["body"], "Direct-message-body-canary")
        self.assertEqual(result["messages"][0]["event_id"], message["event"]["event_id"])

    def test_local_human_history_supports_ai_direct_message_and_explicit_mentions(self):
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0], 0)
        for mode in ("legacy", "local"):
            with self.subTest(mode=mode):
                c.server_settings_store(self.conn, {"server.setup_mode": mode})
                human = "web.local-" + mode
                public = c.room_send(self.conn, "p", human, "human", "Known local participant")["event"]
                compact = c.room_history(self.conn, "p", actor_id=self.worker, detail="compact")
                human_row = next(row for row in compact["messages"] if row["event_id"] == public["event_id"])
                self.assertEqual(human_row["ledger_actor"], human)
                conv = c.conversation_create(self.conn, "p", self.worker, "agent",
                    kind="direct", participants=[self.worker, human],
                    name="Local human chat")["conversation"]
                event = self.send("Message to the local human", conv["conversation_id"],
                                  mentions=[human])["event"]
                history = c.conversation_history(self.conn, "p", conv["conversation_id"], human, "human")
                self.assertEqual(history["messages"][0]["event_id"], event["event_id"])
                self.assertEqual(history["messages"][0]["mentions"], [human])
                with self.assertRaises(c.AttaccaError):
                    c.conversation_create(self.conn, "p", self.peer, "agent", kind="direct",
                        participants=[self.peer, "web.unknown"], name="Unknown human")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0], 0)

    def test_protected_human_participant_requires_current_membership_despite_history(self):
        user = c.auth_create_user(self.conn, "fixturehuman", "fixture-only-password")["user"]
        human = "web.fixturehuman"
        c.room_send(self.conn, "p", human, "human", "Historical participation")
        c.auth_grant_project_membership(self.conn, user, "p")
        c.server_settings_store(self.conn, {"auth.activated": True, "server.setup_mode": "protected"})
        created = c.conversation_create(self.conn, "p", self.worker, "agent", kind="direct",
            participants=[self.worker, human], name="Current human member")
        self.assertTrue(created["created"])
        self.conn.execute("UPDATE auth_project_memberships SET revoked_at=? WHERE user_id=? AND project_id='p'",
                          (c.now_iso(), user["user_id"]))
        self.assertFalse(c._conversation_participant_exists(self.conn, "p", human, self.worker))
        for sender in (self.worker, self.peer):
            with self.subTest(sender=sender), self.assertRaises(c.AttaccaError):
                c.conversation_create(self.conn, "p", sender, "agent", kind="direct",
                    participants=[sender, human], name="Revoked human membership")
        c.auth_grant_project_membership(self.conn, user, "p")
        self.conn.execute("UPDATE auth_users SET disabled_at=? WHERE user_id=?", (c.now_iso(), user["user_id"]))
        self.assertFalse(c._conversation_participant_exists(self.conn, "p", human, self.worker))
        with self.assertRaises(c.AttaccaError):
            c.conversation_create(self.conn, "p", self.peer, "agent", kind="direct",
                participants=[self.peer, human], name="Disabled human account")

    def test_private_body_and_metadata_never_enter_public_ledger_payloads(self):
        conv = self.dm()
        attachment = self.upload(conv["conversation_id"])
        event = self.send("Private-body-canary", conv["conversation_id"], attachments=[attachment["attachment_id"]])["event"]
        rows = [dict(row) for row in self.conn.execute("SELECT * FROM events")]
        self.assert_absent(rows, "Private-body-canary", "Private-filename-canary.md", "Private purpose canary", "Private guidance canary", "Private file content canary")
        payload = json.loads(self.conn.execute("SELECT payload FROM events WHERE event_id=?", (event["event_id"],)).fetchone()["payload"])
        self.assertEqual(payload["conversation_id"], conv["conversation_id"])
        self.assertTrue(c.verify_ledger(self.conn, "p")["ok"])

    def test_legacy_main_room_reads_do_not_return_private_messages(self):
        conv = self.dm()
        self.send("Private-body-canary", conv["conversation_id"])
        public = self.send("Public body")
        for reader in (self.peer, self.director):
            for result in (c.room_read(self.conn, "p", since_seq=0, actor_id=reader),
                           c.room_history(self.conn, "p", actor_id=reader)):
                self.assert_absent(result, "Private-body-canary", conv["conversation_id"])
                self.assertIn(public["event"]["event_id"], json.dumps(result))

    def test_private_inbox_and_pending_work_are_filtered_before_counting(self):
        conv = self.dm()
        message = self.send("Private-inbox-canary", conv["conversation_id"])
        event_id = message["event"]["event_id"]
        inbox = c.inbox_read(self.conn, "p", self.peer, mark_read=False)
        self.assertEqual(inbox["unread_total"], 1)
        self.assertEqual(inbox["messages"][0]["event_id"], event_id)
        self.assertTrue(inbox["messages"][0]["addressed_to_you"])
        pending = c.pending_message_dispositions(self.conn, "p", self.peer)
        self.assertEqual(pending["pending_total"], 1)
        for actor in (self.director, self.advisor):
            result = c.inbox_read(self.conn, "p", actor, mark_read=False)
            self.assertEqual(result["unread_total"], 0)
            self.assertEqual(c.pending_message_dispositions(self.conn, "p", actor)["pending_total"], 0)
            self.assert_absent(result, event_id, "Private-inbox-canary")

    def test_search_handoff_activity_event_stream_and_log_hide_private_conversation(self):
        conv = self.dm()
        event_id = self.send("Private-search-canary", conv["conversation_id"])["event"]["event_id"]
        surfaces = {
            "search": c.search_project(self.conn, "p", "Private-search-canary", actor_id=self.director),
            "handoff": c.get_handoff(self.conn, "p", actor_id=self.director),
            "activity": c.activity_history(self.conn, "p", actor_id=self.director),
            "events": c._api_events_sync(self.conn, "p", after=0, limit=1000, actor_id=self.director),
            "log": c.project_log(self.conn, "p", actor_id=self.director),
        }
        for name, result in surfaces.items():
            with self.subTest(surface=name):
                if name == "search":
                    self.assertEqual(result["total"], 0)
                    result = result["results"]  # The response also echoes the supplied query.
                self.assert_absent(result, "Private-search-canary", event_id, conv["conversation_id"], "Private purpose canary")
        matches = c.search_project(self.conn, "p", "Private-search-canary", actor_id=self.peer)
        self.assertIn(event_id, json.dumps(matches))

    def test_reply_and_mentions_cannot_cross_private_boundaries(self):
        conv = self.dm()
        group = self.group()
        private = self.send("Reply anchor", conv["conversation_id"])["event"]["event_id"]
        public = self.send("Public anchor")["event"]["event_id"]
        for destination, reply in (("main", private), (group["conversation_id"], private), (conv["conversation_id"], public)):
            with self.subTest(destination=destination), self.assertRaises(c.AttaccaError):
                self.send("cross-conversation reply", destination, reply_to=reply)
        with self.assertRaises(c.AttaccaError):
            self.send("Cannot mention outsider", conv["conversation_id"], mentions=[self.director])
        self.send("Valid private reply", conv["conversation_id"], actor=self.peer, reply_to=private)

    def test_private_files_pending_privacy_download_and_conversation_binding(self):
        conv = self.dm()
        other = self.group()
        attachment = self.upload(conv["conversation_id"])
        attachment_id = attachment["attachment_id"]
        with self.assertRaises(c.AuthorizationError):
            c.attachment_download(self.conn, "p", self.peer, "agent", attachment_id, conversation_id=conv["conversation_id"])
        with self.assertRaises(c.AttaccaError):
            self.send("wrong destination", other["conversation_id"], attachments=[attachment_id])
        self.send("", conv["conversation_id"], attachments=[attachment_id])
        result = c.attachment_download(self.conn, "p", self.peer, "agent", attachment_id, conversation_id=conv["conversation_id"])
        self.assertEqual(base64.b64decode(result["content_base64"]), b"Private file content canary")
        for actor, destination in ((self.director, conv["conversation_id"]), (self.peer, "main"), (self.peer, other["conversation_id"])):
            with self.subTest(actor=actor, destination=destination), self.assertRaises(c.AuthorizationError):
                c.attachment_download(self.conn, "p", actor, "agent", attachment_id, conversation_id=destination)

    def test_attachment_link_and_message_are_one_atomic_operation(self):
        conv = self.dm()
        attachment = self.upload(conv["conversation_id"])
        before_events = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        before_messages = self.conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0]
        with self.assertRaises(c.AttaccaError):
            self.send("Should roll back", conv["conversation_id"], attachments=[attachment["attachment_id"], "att_" + "z" * 32])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before_events)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0], before_messages)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachment_links").fetchone()[0], 0)

    def test_browser_unknown_mime_markdown_upload_retains_validated_type(self):
        result = c.attachment_upload(self.conn, "p", self.worker, "agent", "notes.md",
                                     content=b"# Browser Markdown", content_type="application/octet-stream")
        self.assertEqual(result["attachment"]["content_type"], "text/markdown")
        self.assertEqual(result["attachment"]["uploaded_by"], self.worker)
        self.assertEqual(result["attachment"]["owner"], "fixture-owner")
        self.assertEqual(result["attachment"]["git_branch"], "main")
        self.assertEqual(result["attachment"]["git_revision"], "fixture-revision")
        self.assertEqual(result["attachment"]["device_id"], "fixture-device")

    def test_private_message_and_file_cannot_cross_an_existing_bridge(self):
        peer_dir = Path(self.temp.name) / "peer"
        peer_dir.mkdir()
        c.project_init(self.conn, "setup", "human", path=str(peer_dir), project_id="q", name="Other project")
        c.bridge_add(self.conn, "p", "setup", "human", "q", participation="all", peer_participation="all")
        conv = self.dm()
        attachment = self.upload()
        before = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        for options in ({"conversation_id": conv["conversation_id"], "target_project": "q"},
                        {"conversation_id": conv["conversation_id"], "origin_project": "q"},
                        {"attachments": [attachment["attachment_id"]], "target_project": "q"}):
            with self.subTest(options=options), self.assertRaises(c.AttaccaError):
                c.room_send(self.conn, "p", self.worker, "agent", "Do not bridge", **options)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before)

    def test_single_and_bulk_disposition_notes_stay_out_of_public_ledger(self):
        conv = self.dm()
        first = self.send("First private work", conv["conversation_id"])["event"]["event_id"]
        second = self.send("Second private work", conv["conversation_id"])["event"]["event_id"]
        c.message_dispose(self.conn, "p", self.peer, "agent", first, "acknowledged", note="Private single disposition note canary")
        c.message_dispose_bulk(self.conn, "p", self.peer, "agent", "acknowledged",
                               note="Private bulk disposition note canary", event_ids=[second])
        ledger = [dict(row) for row in self.conn.execute("SELECT * FROM events")]
        self.assert_absent(ledger, "Private single disposition note canary", "Private bulk disposition note canary")
        result = c.activity_history(self.conn, "p", actor_id=self.director)
        self.assert_absent(result, "Private single disposition note canary", "Private bulk disposition note canary", first, second)
        notes = [row[0] for row in self.conn.execute("SELECT note FROM message_dispositions")]
        self.assertIn("Private single disposition note canary", notes)
        self.assertIn("Private bulk disposition note canary", notes)

    def test_private_payload_hash_covers_text_routing_and_attachment_metadata(self):
        conv = self.dm()
        file = self.upload(conv["conversation_id"])
        event = self.send("Hash-bound private body", conv["conversation_id"], attachments=[file["attachment_id"]])["event"]
        ledger = json.loads(self.conn.execute("SELECT payload FROM events WHERE event_id=?", (event["event_id"],)).fetchone()[0])
        payload = json.loads(self.conn.execute("SELECT payload_json FROM conversation_messages WHERE event_id=?", (event["event_id"],)).fetchone()[0])
        self.assertEqual(ledger["payload_sha256"], hashlib.sha256(c.canonical_json(payload).encode()).hexdigest())
        self.assert_absent(ledger, "Hash-bound private body", file["filename"], file["attachment_id"])
        for key in ("body", "mentions", "attachments"):
            altered = copy.deepcopy(payload)
            if key == "body":
                altered[key] = "Altered body"
            elif key == "mentions":
                altered[key] = []
            else:
                altered[key][0]["filename"] = "altered.md"
            self.conn.execute("UPDATE conversation_messages SET payload_json=? WHERE event_id=?",
                              (json.dumps(altered), event["event_id"]))
            with self.subTest(field=key), self.assertRaisesRegex(c.AttaccaError, "integrity"):
                c.conversation_history(self.conn, "p", conv["conversation_id"], self.peer, "agent")

    def test_private_payload_tampering_fails_authorized_reads_without_disclosing_to_others(self):
        conv = self.dm()
        event_id = self.send("Original-private-canary", conv["conversation_id"])["event"]["event_id"]
        payload = json.loads(self.conn.execute("SELECT payload_json FROM conversation_messages WHERE event_id=?", (event_id,)).fetchone()[0])
        payload["body"] = "Tampered-private-canary"
        self.conn.execute("UPDATE conversation_messages SET payload_json=? WHERE event_id=?", (json.dumps(payload), event_id))
        self.assertTrue(c.verify_ledger(self.conn, "p")["ok"], "The unchanged public ledger cannot alone verify the private table")
        reads = {
            "history": lambda: c.conversation_history(self.conn, "p", conv["conversation_id"], self.peer, "agent"),
            "inbox": lambda: c.inbox_read(self.conn, "p", self.peer, mark_read=False),
            "pending": lambda: c.pending_message_dispositions(self.conn, "p", self.peer),
            "search": lambda: c.search_project(self.conn, "p", "Tampered-private-canary", actor_id=self.peer),
            "sync": lambda: c._sync_projection(self.conn, self.scope(self.peer), resources={"conversation_messages"}),
            "MCP": lambda: self.session(self.peer).dispatch_tool("conversation_read", {"conversation_id": conv["conversation_id"]}),
        }
        for surface, read in reads.items():
            with self.subTest(surface=surface), self.assertRaisesRegex(c.AttaccaError, "integrity"):
                read()
        self.assert_absent(c.get_handoff(self.conn, "p", actor_id=self.director), "Tampered-private-canary", event_id)
        self.assert_absent(c._sync_projection(self.conn, self.scope(self.director)), "Tampered-private-canary", event_id)

    def test_private_payload_hash_survives_semantically_equivalent_json_serialization(self):
        conv = self.dm()
        event_id = self.send("Unicode caf\u00e9", conv["conversation_id"])["event"]["event_id"]
        row = self.conn.execute("SELECT payload_json FROM conversation_messages WHERE event_id=?", (event_id,)).fetchone()[0]
        payload = json.loads(row)
        self.conn.execute("UPDATE conversation_messages SET payload_json=? WHERE event_id=?",
                          (json.dumps(payload, indent=4, ensure_ascii=True, sort_keys=False), event_id))
        history = c.conversation_history(self.conn, "p", conv["conversation_id"], self.peer, "agent")
        self.assertEqual(history["messages"][0]["body"], "Unicode caf\u00e9")

    def reseal_export(self, archive):
        exporter = c._project_export_module()
        body = {key: value for key, value in archive.items() if key != "manifest"}
        archive["manifest"]["content_sha256"] = hashlib.sha256(exporter._json_bytes(body, pretty=False)).hexdigest()
        for section in ("conversations", "conversation_messages", "chat_attachments", "chat_attachment_links"):
            if section in archive:
                archive["manifest"]["counts"][section] = len(archive[section])
        return archive

    def test_export_private_payloads_are_bound_to_the_unchanged_ledger_after_resealing(self):
        conv = self.dm()
        self.send("Export-original-body", conv["conversation_id"])
        exporter = c._project_export_module()
        original = exporter.build_project_export(self.conn, "p")
        changed = copy.deepcopy(original)
        payload = json.loads(changed["conversation_messages"][0]["payload_json"])
        payload["body"] = "Export-tampered-body"
        changed["conversation_messages"][0]["payload_json"] = json.dumps(payload)
        self.reseal_export(changed)
        with self.assertRaisesRegex(exporter.ProjectExportError, "integrity|hash|payload"):
            exporter.validate_project_export(changed)

    def test_export_rejects_missing_swapped_or_cross_conversation_private_rows(self):
        conv = self.dm()
        self.send("First exported message", conv["conversation_id"])
        self.send("Second exported message", conv["conversation_id"])
        exporter = c._project_export_module()
        original = exporter.build_project_export(self.conn, "p")
        for mutation in ("missing", "missing_section", "swapped", "wrong_conversation", "duplicate"):
            altered = copy.deepcopy(original)
            rows = altered["conversation_messages"]
            if mutation == "missing":
                rows.pop()
            elif mutation == "missing_section":
                altered.pop("conversation_messages")
                altered["manifest"]["counts"].pop("conversation_messages")
            elif mutation == "swapped":
                rows[0]["payload_json"], rows[1]["payload_json"] = rows[1]["payload_json"], rows[0]["payload_json"]
            elif mutation == "wrong_conversation":
                rows[0]["conversation_id"] = "conv_another"
            else:
                rows.append(copy.deepcopy(rows[0]))
            self.reseal_export(altered)
            with self.subTest(mutation=mutation), self.assertRaises(exporter.ProjectExportError):
                exporter.validate_project_export(altered)

    def test_export_builder_refuses_corrupt_private_rows_and_attachment_bytes(self):
        conv = self.dm()
        file = self.upload(conv["conversation_id"])
        event_id = self.send("Export original", conv["conversation_id"], attachments=[file["attachment_id"]])["event"]["event_id"]
        exporter = c._project_export_module()
        original_row = self.conn.execute("SELECT payload_json FROM conversation_messages WHERE event_id=?", (event_id,)).fetchone()[0]
        payload = json.loads(original_row)
        payload["body"] = "Altered private body"
        self.conn.execute("UPDATE conversation_messages SET payload_json=? WHERE event_id=?", (json.dumps(payload), event_id))
        with self.assertRaises(exporter.ProjectExportError):
            exporter.build_project_export(self.conn, "p")
        self.conn.execute("UPDATE conversation_messages SET payload_json=? WHERE event_id=?", (original_row, event_id))
        archive = exporter.build_project_export(self.conn, "p")
        archive["chat_attachments"][0]["content_base64"] = base64.b64encode(b"x" * file["size_bytes"]).decode()
        self.reseal_export(archive)
        with self.assertRaisesRegex(exporter.ProjectExportError, "attachment.*integrity"):
            exporter.validate_project_export(archive)
        altered_bytes = b"x" * file["size_bytes"]
        self.conn.execute("UPDATE chat_attachments SET content=?,sha256=? WHERE attachment_id=?",
                          (altered_bytes, hashlib.sha256(altered_bytes).hexdigest(), file["attachment_id"]))
        with self.assertRaisesRegex(exporter.ProjectExportError, "ledger-bound"):
            exporter.build_project_export(self.conn, "p")

    def test_export_attachment_content_matches_ledger_bound_metadata(self):
        conv = self.dm()
        file = self.upload(conv["conversation_id"])
        self.send("Attachment backup anchor", conv["conversation_id"], attachments=[file["attachment_id"]])
        exporter = c._project_export_module()
        original = exporter.build_project_export(self.conn, "p")
        for mutation in ("changed_content_and_digest", "missing_attachment", "wrong_conversation"):
            altered = copy.deepcopy(original)
            item = altered["chat_attachments"][0]
            if mutation == "changed_content_and_digest":
                content = b"x" * item["size_bytes"]
                item["content_base64"] = base64.b64encode(content).decode()
                item["sha256"] = hashlib.sha256(content).hexdigest()
            elif mutation == "missing_attachment":
                altered["chat_attachments"].clear()
            else:
                item["conversation_id"] = "main"
            self.reseal_export(altered)
            with self.subTest(mutation=mutation), self.assertRaises(exporter.ProjectExportError):
                exporter.validate_project_export(altered)

    def test_export_attachment_links_exactly_match_public_and_private_messages(self):
        conv = self.dm()
        for destination in ("main", conv["conversation_id"]):
            file = self.upload(destination)
            self.send("Export link anchor", destination, attachments=[file["attachment_id"]])
        exporter = c._project_export_module()
        original = exporter.build_project_export(self.conn, "p")
        exporter.validate_project_export(original)
        self.assertEqual(len(original["chat_attachment_links"]), 2)
        for mutation in ("missing", "missing_section", "duplicate", "swapped", "extra"):
            altered = copy.deepcopy(original)
            links = altered["chat_attachment_links"]
            if mutation == "missing":
                links.pop()
            elif mutation == "missing_section":
                altered.pop("chat_attachment_links")
                altered["manifest"]["counts"].pop("chat_attachment_links")
            elif mutation == "duplicate":
                links.append(copy.deepcopy(links[0]))
            elif mutation == "swapped":
                links[0]["event_id"], links[1]["event_id"] = links[1]["event_id"], links[0]["event_id"]
            else:
                extra = copy.deepcopy(links[0])
                extra["event_id"] = "ev_missing"
                links.append(extra)
            self.reseal_export(altered)
            with self.subTest(mutation=mutation), self.assertRaises(exporter.ProjectExportError):
                exporter.validate_project_export(altered)
        self.conn.execute("DELETE FROM chat_attachment_links WHERE attachment_id=?", (file["attachment_id"],))
        with self.assertRaisesRegex(exporter.ProjectExportError, "links"):
            exporter.build_project_export(self.conn, "p")

    def test_raw_mcp_append_cannot_forge_chat_events(self):
        session = self.session(self.director)
        for event_type in ("room.message", "conversation.message", "conversation.created", "conversation.updated", "conversation.disposition"):
            with self.subTest(event_type=event_type), self.assertRaises(c.AttaccaError):
                session.dispatch_tool("append_event", {"event_type": event_type,
                    "payload": {"conversation_id": "main", "body": "Forged private payload"}})

    def test_group_current_role_revokes_all_online_and_sync_access(self):
        conv = self.group()
        conv_id = conv["conversation_id"]
        attachment = self.upload(conv_id)
        event_id = self.send("Revoked-group-body-canary", conv_id, mentions=[self.peer],
                             attachments=[attachment["attachment_id"]])["event"]["event_id"]
        c.message_dispose(self.conn, "p", self.peer, "agent", event_id, "acknowledged", note="Revoked private disposition note canary")
        self.conn.execute("UPDATE agents SET role='advisor' WHERE project_id='p' AND agent_id=?", (self.peer,))
        self.assert_absent(c.conversation_list(self.conn, "p", self.peer, "agent"), conv_id)
        self.assert_absent(c.inbox_read(self.conn, "p", self.peer, mark_read=False), event_id, "Revoked-group-body-canary")
        with self.assertRaises(c.AuthorizationError):
            c.attachment_download(self.conn, "p", self.peer, "agent", attachment["attachment_id"], conversation_id=conv_id)
        projection = c._sync_projection(self.conn, self.scope(self.peer))
        self.assert_absent(projection, "Revoked-group-body-canary", "Revoked private disposition note canary", attachment["attachment_id"], event_id)

    def test_sync_projection_filters_private_metadata_messages_and_file_bytes(self):
        conv = self.dm()
        attachment = self.upload(conv["conversation_id"])
        event_id = self.send("Private-sync-body-canary", conv["conversation_id"], attachments=[attachment["attachment_id"]])["event"]["event_id"]
        projection = c._sync_projection(self.conn, self.scope(self.director))
        self.assert_absent(projection, conv["conversation_id"], event_id, "Private-sync-body-canary", attachment["filename"], attachment["attachment_id"])
        participant = c._sync_projection(self.conn, self.scope(self.peer), resources={"conversations", "conversation_messages"})
        self.assertIn(conv["conversation_id"], json.dumps(participant))
        self.assertIn("Private-sync-body-canary", json.dumps(participant))
        self.assert_absent(participant, "Private file content canary", base64.b64encode(b"Private file content canary").decode())

    def test_sync_policy_changes_when_group_access_changes(self):
        conv = self.group()
        before = c._sync_visibility_policy(self.conn, self.scope(self.peer))
        c.conversation_update(self.conn, "p", conv["conversation_id"], self.worker, "agent",
                              expected_version=conv["version"], allowed_roles=["director"])
        after = c._sync_visibility_policy(self.conn, self.scope(self.peer))
        self.assertNotEqual(before, after, "A revoked conversation must invalidate the old identity mirror")

    def test_mcp_roundtrip_retains_files_in_compact_messages_and_chunks_download(self):
        sender, recipient = self.session(self.worker), self.session(self.peer)
        created = sender.dispatch_tool("conversation_create", {"kind": "direct",
            "participants": [self.worker, self.peer], "name": "MCP conversation"})
        conv_id = created["conversation"]["conversation_id"]
        original = b"0123456789" * 10000
        uploaded = sender.dispatch_tool("attachment_upload", {
            "conversation_id": conv_id, "filename": "data.txt",
            "content_base64": base64.b64encode(original).decode()})["attachment"]
        sender.dispatch_tool("room_send", {"conversation_id": conv_id,
            "body": "MCP file", "attachments": [uploaded["attachment_id"]]})
        messages = recipient.dispatch_tool("conversation_read", {"conversation_id": conv_id})
        self.assertEqual(messages["messages"][0]["attachments"][0]["attachment_id"], uploaded["attachment_id"])
        first = recipient.dispatch_tool("attachment_download", {
            "conversation_id": conv_id, "attachment_id": uploaded["attachment_id"], "limit": 65536})
        self.assertTrue(first["has_more"])
        second = recipient.dispatch_tool("attachment_download", {
            "conversation_id": conv_id, "attachment_id": uploaded["attachment_id"], "offset": first["next_offset"]})
        self.assertFalse(second["has_more"])
        self.assertEqual(base64.b64decode(first["content_base64"]) + base64.b64decode(second["content_base64"]), original)
        with self.assertRaises(c.AuthorizationError):
            self.session(self.director).dispatch_tool("attachment_download", {
                "conversation_id": conv_id, "attachment_id": uploaded["attachment_id"]})

    def test_administrative_export_retains_private_content_but_sync_omits_file_bytes(self):
        conv = self.dm()
        attachment = self.upload(conv["conversation_id"])
        self.send("Backup-private-message-canary", conv["conversation_id"], attachments=[attachment["attachment_id"]])
        exporter = c._project_export_module()
        archive = exporter.build_project_export(self.conn, "p", log_renderer=c.render_log_line)
        exporter.validate_project_export(archive)
        rendered = json.dumps(archive)
        self.assertIn("Backup-private-message-canary", rendered)
        self.assertIn("Private purpose canary", rendered)
        self.assertEqual(len(archive["chat_attachments"]), 1)
        stored = archive["chat_attachments"][0]
        self.assertEqual(base64.b64decode(stored["content_base64"]), b"Private file content canary")
        self.assertEqual(stored["sha256"], attachment["sha256"])
        for actor in (self.director, self.peer):
            self.assert_absent(c._sync_projection(self.conn, self.scope(actor)),
                               stored["content_base64"], "Private file content canary")

    def test_old_schema_gains_chat_tables_without_setup_or_existing_data_changes(self):
        old_db = Path(self.temp.name) / "old-schema.db"
        old = sqlite3.connect(str(old_db), isolation_level=None)
        old.row_factory = sqlite3.Row
        try:
            # SCHEMA is the pre-chat store. New module schemas are attached
            # additively by connect(), as they are on an actual old database.
            old.executescript(c.SCHEMA)
            c.project_init(old, "setup", "human", path=self.temp.name,
                           project_id="legacy", name="Legacy workspace")
            c.agent_register(old, "legacy", "setup", "human", agent_id="legacy.worker.claude", role="worker", runtime="claude")
            c.append_event(old, "legacy", "legacy.worker.claude", "agent", "room.message",
                           {"body": "Legacy body", "msg_type": "chat"})
            c.server_settings_store(old, {"default_project": "legacy", "verbose": True})
            old.execute("INSERT INTO inbox_cursors VALUES(?,?,?,?)", ("legacy", "legacy.worker.claude", 2, "2020-01-01T00:00:00Z"))
            tables = ("projects", "agents", "events", "inbox_cursors")
            before = {table: [tuple(row) for row in old.execute("SELECT * FROM " + table)] for table in tables}
            settings = {row[0]: tuple(row) for row in old.execute("SELECT * FROM server_settings")}
            self.assertNotIn("conversations", {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")})
        finally:
            old.close()
        for _ in range(2):
            upgraded = c.connect(old_db)
            try:
                for table in tables:
                    self.assertEqual([tuple(row) for row in upgraded.execute("SELECT * FROM " + table)], before[table], table)
                after_settings = {row[0]: tuple(row) for row in upgraded.execute("SELECT * FROM server_settings")}
                for key, old_row in settings.items():
                    self.assertEqual(after_settings[key], old_row)
                for table in ("conversations", "conversation_messages", "chat_attachments", "chat_attachment_links"):
                    self.assertEqual(upgraded.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
                self.assertTrue(c.verify_ledger(upgraded, "legacy")["ok"])
                self.assertEqual(c.room_read(upgraded, "legacy", actor_id="legacy.worker.claude")["messages"][0]["body"], "Legacy body")
                self.assertEqual(c.conversation_list(upgraded, "legacy", "legacy.worker.claude", "agent")["conversations"][0]["conversation_id"], "main")
            finally:
                upgraded.close()

    def test_reopen_preserves_existing_history_identities_settings_cursors_and_chat(self):
        conv = self.dm()
        attachment = self.upload(conv["conversation_id"])
        self.send("Durable-private-canary", conv["conversation_id"], attachments=[attachment["attachment_id"]])
        self.send("Durable public message")
        c.inbox_read(self.conn, "p", self.peer, mark_read=True)
        c.server_settings_store(self.conn, {"default_project": "p", "verbose": True})
        # Existing persona-history migrations seed a per-project marker on
        # first reopen. Capture a fully initialized existing installation.
        initialized = c.connect(self.db)
        initialized.close()
        tables = ("projects", "agents", "events", "server_settings", "inbox_cursors", "conversations", "conversation_messages", "chat_attachments", "chat_attachment_links")
        before = {table: [tuple(row) for row in self.conn.execute("SELECT * FROM " + table)] for table in tables}
        self.conn.close()
        for _ in range(2):
            self.conn = c.connect(self.db)
            try:
                for table in tables:
                    self.assertEqual([tuple(row) for row in self.conn.execute("SELECT * FROM " + table)], before[table], table)
                self.assertTrue(c.verify_ledger(self.conn, "p")["ok"])
                messages = c.conversation_history(self.conn, "p", conv["conversation_id"], self.peer, "agent")
                self.assertEqual(messages["messages"][0]["body"], "Durable-private-canary")
                result = c.attachment_download(self.conn, "p", self.peer, "agent", attachment["attachment_id"], conversation_id=conv["conversation_id"])
                self.assertEqual(base64.b64decode(result["content_base64"]), b"Private file content canary")
            finally:
                self.conn.close()


class RawAttachmentBoundaryTest(unittest.TestCase):
    """Exercise actual HTTP framing; no URL helper can normalize bad headers."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "raw-http.db"
        self.conn = c.connect(self.db)
        self.addCleanup(self.conn.close)
        c.set_current_owner("fixture-owner")
        c.project_init(self.conn, "setup", "human", path=self.temp.name, project_id="p", name="Raw HTTP fixture")
        self.actor = "p.worker.claude"
        c.agent_register(self.conn, "p", "setup", "human", agent_id=self.actor, role="worker", runtime="claude")
        c._chat_module("attachments").settings_set(self.conn, {"max_bytes": 4})
        self.server = c.AttaccaServer(("127.0.0.1", 0), self.db)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, extra_headers=(), body=b"abc", upload_header=True, shutdown_write=True):
        host, port = self.server.server_address
        headers = [("Host", "%s:%s" % (host, port)), ("Content-Type", "text/plain"),
                   ("X-Attacca-Actor", self.actor), ("X-Attacca-Actor-Type", "agent"),
                   ("Connection", "close")]
        if upload_header:
            headers.append(("X-Attacca-Upload", "1"))
        if not any(key.lower() == "content-length" for key, _ in extra_headers):
            headers.append(("Content-Length", str(len(body))))
        headers.extend(extra_headers)
        request = ("POST /v1/projects/p/attachments?filename=raw.txt HTTP/1.1\r\n"
                   + "\r\n".join("%s: %s" % item for item in headers) + "\r\n\r\n").encode("ascii") + body
        with socket.create_connection((host, port), timeout=3) as sock:
            sock.sendall(request)
            if shutdown_write:
                sock.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(sock)
            try:
                response.begin()
                return response.status, json.loads(response.read())
            finally:
                response.close()

    def assert_rejected(self, *args, **kwargs):
        status, value = self.request(*args, **kwargs)
        self.assertTrue(400 <= status < 500, (status, value))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 0)

    def test_valid_raw_request_at_limit_is_stored(self):
        status, value = self.request(body=b"four")
        self.assertEqual(status, 200, value)
        self.assertEqual(value["attachment"]["size_bytes"], 4)

    def test_missing_upload_header_is_rejected_before_waiting_for_body(self):
        self.assert_rejected([("Content-Length", "10000000")], body=b"", upload_header=False, shutdown_write=False)

    def test_hostile_origin_is_rejected_before_waiting_for_body(self):
        self.assert_rejected([("Origin", "https://hostile.example"), ("Content-Length", "10000000")],
                             body=b"", shutdown_write=False)

    def test_too_large_length_is_rejected_before_waiting_for_body(self):
        self.assert_rejected([("Content-Length", "5")], body=b"", shutdown_write=False)

    def test_malformed_lengths_get_bounded_error_responses(self):
        for value in ("nonsense", "-1", "+1", "1, 1", "1e0", "1.0", "0x1"):
            with self.subTest(value=value):
                self.assert_rejected([("Content-Length", value)], body=b"", shutdown_write=False)

    def test_duplicate_length_or_upload_headers_are_rejected(self):
        for headers in ([('Content-Length', '3'), ('Content-Length', '3')],
                        [('Content-Length', '3'), ('Content-Length', '99999')],
                        [('X-Attacca-Upload', '1')]):
            with self.subTest(headers=headers):
                self.assert_rejected(headers)

    def test_truncated_raw_body_is_not_persisted(self):
        self.assert_rejected([("Content-Length", "4")], body=b"ab")

    def test_authenticated_uploads_also_reject_ambiguous_lengths(self):
        c.auth_create_user(self.conn, "fixture-owner", "fixture-password-123", is_admin=True, bootstrap=True)
        token = c.auth_token_create(self.conn, "fixture-owner", "raw-boundary",
            actor_id=self.actor, actor_type="agent", project_id="p", runtime="claude")["token"]
        c.server_settings_store(self.conn, {"auth.activated": True, "server.setup_mode": "protected"})
        for lengths in (("3", "3"), ("3", "99999"), ("nonsense",), ("+1",)):
            headers = [("Authorization", "Bearer " + token)] + [("Content-Length", value) for value in lengths]
            with self.subTest(lengths=lengths):
                self.assert_rejected(headers)


if __name__ == "__main__":
    unittest.main()
