"""Attachment acceptance, adversarial, transaction and upgrade regressions."""

import base64
import hashlib
import importlib.util
import json
import sqlite3
import struct
import tempfile
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("attachment_fixture", ROOT / "attachments.py")
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


def png_chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff))


PNG_HEADER = b"\x89PNG\r\n\x1a\n"
PNG_IHDR = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
PNG_DATA = png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
PNG_END = png_chunk(b"IEND", b"")
PNG = PNG_HEADER + PNG_IHDR + PNG_DATA + PNG_END
# A minimal JPEG marker/scan fixture, used for structure rather than decoding.
JPEG_FRAME = b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
JPEG_SCAN = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
JPEG = b"\xff\xd8" + JPEG_FRAME + JPEG_SCAN + b"\x00\xff\xd9"
WEBP = base64.b64decode("UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA")
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def webp_chunk(kind, payload):
    return kind + len(payload).to_bytes(4, "little") + payload + b"\x00" * (len(payload) % 2)


def webp_file(chunks):
    return b"RIFF" + (len(chunks) + 4).to_bytes(4, "little") + b"WEBP" + chunks


class AttachmentTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "store.db"
        self.conn = sqlite3.connect(str(self.db), isolation_level=None)
        self.addCleanup(self.conn.close)
        a.init_schema(self.conn)
        self.conn.execute("CREATE TABLE events (project_id TEXT, event_id TEXT PRIMARY KEY, "
                          "actor_id TEXT, event_type TEXT, payload TEXT)")
        self.allowed = True
        self.calls = []

    def authorize(self, project, conversation, actor, operation):
        self.calls.append((project, conversation, actor, operation))
        return self.allowed

    def upload(self, content=b"# useful notes\n", filename="notes.md", actor="p.worker.codex", **kwargs):
        return a.upload(self.conn, "p", actor, "agent", filename, content,
                        authorize=self.authorize, **kwargs)

    def metadata(self, attachment_id, actor="p.worker.codex", **kwargs):
        return a.get_metadata(self.conn, "p", actor, attachment_id,
                              authorize=self.authorize, **kwargs)

    def download(self, attachment_id, actor="p.worker.codex", **kwargs):
        return a.download(self.conn, "p", actor, attachment_id,
                          authorize=self.authorize, **kwargs)

    def event(self, event_id="ev_message", actor="p.worker.codex", project="p", payload=None, event_type="room.message"):
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?)",
                          (project, event_id, actor, event_type, json.dumps(payload or {})))
        return event_id

    def link(self, attachment_ids, event_id="ev_message", actor="p.worker.codex", **kwargs):
        return a.link_attachments(self.conn, "p", actor, attachment_ids,
                                  event_id=event_id, authorize=self.authorize, **kwargs)

    def attach(self, attachment_ids, **kwargs):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.event(payload={"conversation_id": kwargs.get("conversation_id", "main")})
            result = self.link(attachment_ids, **kwargs)
            self.conn.commit()
            return result
        except BaseException:
            self.conn.rollback()
            raise

    def test_defaults_are_read_only_and_schema_is_idempotent(self):
        self.conn.execute("INSERT INTO server_settings VALUES('old.setting','123','old-time')")
        before = self.conn.execute("SELECT * FROM server_settings").fetchall()
        for _ in range(3):
            a.init_schema(self.conn)
            policy = a.settings_get(self.conn)
            self.assertEqual(policy["max_bytes"], 10 * 1024 * 1024)
            self.assertEqual(policy["hard_max_bytes"], 64 * 1024 * 1024)
            self.assertEqual(set(policy["allowed_extensions"]), {"md", "txt", "pdf", "png", "jpg", "jpeg", "webp"})
        self.assertEqual(self.conn.execute("SELECT * FROM server_settings").fetchall(), before)

    def test_schema_does_not_commit_an_outer_transaction(self):
        self.conn.execute("BEGIN")
        self.event()
        a.init_schema(self.conn)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_policy_roundtrip_preserves_unrelated_settings_and_downloads(self):
        item = self.upload()
        self.conn.execute("INSERT INTO server_settings VALUES('old.setting','123','old-time')")
        policy = a.settings_set(self.conn, {"max_bytes": 7, "allowed_extensions": [".TXT", "md", "md"]})
        self.assertEqual(policy["allowed_extensions"], ["txt", "md"])
        self.assertEqual(a.settings_get(self.conn)["max_bytes"], 7)
        self.assertEqual(self.conn.execute("SELECT value FROM server_settings WHERE setting_key='old.setting'").fetchone()[0], "123")
        a.settings_set(self.conn, {"allowed_extensions": []})
        with self.assertRaises(a.AttachmentError):
            self.upload(b"x", "x.md")
        self.assertEqual(self.download(item["attachment_id"])[1], b"# useful notes\n")

    def test_policy_rejects_unknown_active_formats_and_invalid_sizes(self):
        for maximum in (True, False, 0, -1, a.MAX_BYTES_HARD + 1, 1.5, "10", None):
            with self.subTest(maximum=maximum), self.assertRaises(a.AttachmentError):
                a.settings_set(self.conn, {"max_bytes": maximum})
        for extensions in (["html"], ["svg"], ["js"], ["exe"], ["zip"], ["pdf", "sh"], "txt", [1], ["..txt"], [" txt"], ["txt"] * 8, None):
            with self.subTest(extensions=extensions), self.assertRaises(a.AttachmentError):
                a.settings_set(self.conn, {"allowed_extensions": extensions})
        with self.assertRaises(a.AttachmentError):
            a.settings_set(self.conn, {"max_bytes": 10, "unrecognized": True})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM server_settings").fetchone()[0], 0)
        self.assertEqual(a.settings_set(self.conn, {"max_bytes": a.MAX_BYTES_HARD})["max_bytes"], a.MAX_BYTES_HARD)

    def test_policy_corruption_fails_closed(self):
        for value in ('"unbounded"', "not-json", "true", str(a.MAX_BYTES_HARD + 1)):
            self.conn.execute("INSERT OR REPLACE INTO server_settings VALUES('attachments.max_bytes',?,'old')", (value,))
            with self.subTest(value=value), self.assertRaises(a.AttachmentError):
                self.upload()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 0)

    def test_settings_change_rolls_back_with_outer_transaction(self):
        self.conn.execute("BEGIN")
        a.settings_set(self.conn, {"max_bytes": 1})
        self.conn.rollback()
        self.assertEqual(a.settings_get(self.conn)["max_bytes"], a.DEFAULT_MAX_BYTES)

    def test_all_default_formats_and_metadata_attribution(self):
        fixtures = {"md": b"# notes\n", "txt": "Hello, caf\u00e9".encode(), "pdf": PDF,
                    "png": PNG, "jpg": JPEG, "jpeg": JPEG, "webp": WEBP}
        for extension, data in fixtures.items():
            with self.subTest(extension=extension):
                item = self.upload(data, "File." + extension.upper(), owner="alice",
                                   git_branch="main", git_revision="abc123", device_id="device1")
                self.assertRegex(item["attachment_id"], r"^att_[A-Za-z0-9_-]{32}$")
                self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(item["size_bytes"], len(data))
                self.assertEqual(item["content_type"], a.CONTENT_TYPES[extension])
                self.assertEqual(item["uploaded_by"], "p.worker.codex")
                self.assertEqual(item["uploaded_actor_type"], "agent")
                self.assertEqual(item["owner"], "alice")
                self.assertEqual(item["git_branch"], "main")
                self.assertEqual(item["git_revision"], "abc123")
                self.assertEqual(item["device_id"], "device1")
                self.assertFalse(item["attached"])
                self.assertEqual(self.metadata(item["attachment_id"]), item)
                self.assertEqual(self.download(item["attachment_id"]), (item, data))
                self.assertNotIn("content", item)
                self.assertNotIn("content_base64", item)
                self.assertNotIn("path", item)
                json.dumps(item)

    def test_same_content_is_not_a_guessable_or_shared_identifier(self):
        first = self.upload()
        second = self.upload()
        self.assertNotEqual(first["attachment_id"], second["attachment_id"])
        self.assertEqual(first["sha256"], second["sha256"])

    def test_unicode_filename_normalizes_without_exposing_a_host_path(self):
        item = self.upload(filename="Re\u0301sume\u0301 report.MD")
        self.assertEqual(item["filename"], "R\u00e9sum\u00e9 report.MD")

    def test_dangerous_filenames_are_rejected_not_silently_rewritten(self):
        bad = ["", ".md", "..", "../note.md", "dir/note.md", "dir\\note.md", "C:note.md",
               "C:\\secret\\note.md", "/etc/note.md", "\\\\server\\note.md", "file.md\x00", "fi\rle.md",
               "file\n.md", "file\t.md", "file\x7f.md", "file\u202e.md", "file\ud800.md", 'file\".md',
               "file?.md", "file*.md", "file|.md", "file<.md", " file.md", "file.md ", "file.md.",
               "CON.txt", "aux.md", "COM1.md", "lpt9.txt", "dir\uff0fnote.md", "file\uff1a.md",
               "a" * 256 + ".md", "\u00e9" * 128 + ".md", "file.exe", "file.svg", "file.html"]
        for filename in bad:
            with self.subTest(filename=repr(filename)), self.assertRaises(a.AttachmentError):
                self.upload(filename=filename)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 0)

    def test_default_size_boundary(self):
        data = b"a" * a.DEFAULT_MAX_BYTES
        item = self.upload(data, "max.txt")
        self.assertEqual(item["size_bytes"], a.DEFAULT_MAX_BYTES)
        with self.assertRaisesRegex(a.AttachmentError, "max_bytes"):
            self.upload(data + b"a", "too-large.txt")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 1)

    def test_size_checked_for_buffers_and_invalid_content_types(self):
        a.settings_set(self.conn, {"max_bytes": 4})
        for data in (bytearray(b"four"), memoryview(b"four")):
            self.assertEqual(self.upload(data, "x.txt")["size_bytes"], 4)
        for data in (bytearray(b"five!"), memoryview(b"abcdefgh").cast("I"), "text", None, [1, 2]):
            with self.subTest(data=type(data).__name__), self.assertRaises(a.AttachmentError):
                self.upload(data, "x.txt")

    def test_mime_cannot_override_extension_or_content_checks(self):
        self.assertEqual(self.upload(content_type="text/plain; charset=utf-8")["content_type"], "text/markdown")
        self.assertEqual(self.upload(b"x", "x.txt", content_type='TEXT/PLAIN; charset="utf-8"')["content_type"], "text/plain")
        for supplied in ("text/html", "text/plain\r\nX: injected", "text/plain; charset=utf-16", 5, "text/plain; x=y"):
            with self.subTest(supplied=supplied), self.assertRaises(a.AttachmentError):
                self.upload(content_type=supplied)
        with self.assertRaises(a.AttachmentError):
            self.upload(PNG, "photo.jpg", content_type="image/jpeg")
        with self.assertRaises(a.AttachmentError):
            self.upload(PNG, "photo.png", content_type="image/jpeg")

    def test_generic_binary_mime_uses_validated_content_type(self):
        for extension, content in (("md", b"# title"), ("txt", b"notes"), ("pdf", PDF),
                                   ("png", PNG), ("jpg", JPEG), ("webp", WEBP)):
            with self.subTest(extension=extension):
                item = self.upload(content, "file." + extension, content_type="application/octet-stream")
                self.assertEqual(item["content_type"], a.CONTENT_TYPES[extension])
        for extension in ("pdf", "png", "jpg", "webp", "svg", "html", "exe"):
            with self.subTest(extension=extension), self.assertRaises(a.AttachmentError):
                self.upload(b"<html>active content</html>", "file." + extension,
                            content_type="application/octet-stream")
        with self.assertRaises(a.AttachmentError):
            self.upload(b"bad\x00text", "file.md", content_type="application/octet-stream")

    def test_text_is_strict_utf8_without_nul(self):
        for bad in (b"\xff", b"a\x00b", b"\xff\xfeh\x00i\x00", b"\xed\xa0\x80"):
            for extension in ("md", "txt"):
                with self.subTest(extension=extension, bad=bad), self.assertRaises(a.AttachmentError):
                    self.upload(bad, "file." + extension)
        self.assertEqual(self.upload(b"", "empty.txt")["size_bytes"], 0)
        self.upload("\ufeffHello \u2764".encode(), "utf8.txt")

    def test_pdf_signature_and_trailer_are_required(self):
        self.upload(PDF, "file.pdf", content_type="application/pdf")
        for bad in (b"<html>bad</html>", b"MZ executable", b"junk" + PDF, PDF.replace(b"1.7", b"2.9"), PDF[:-8], PDF + b"trailer", b"%PDF-1.7evil\n%%EOF"):
            with self.subTest(bad=bad[:12]), self.assertRaises(a.AttachmentError):
                self.upload(bad, "file.pdf")

    def test_png_rejects_truncation_crc_and_structure_errors(self):
        bad_header = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 0, 1, 8, 2, 0, 0, 0))
        invalid = [PNG[:cut] for cut in (0, 7, 8, 12, 24, len(PNG) - 1)]
        invalid += [PNG + b"extra", PNG[:29] + b"xxxx" + PNG[33:],
                    PNG_HEADER + bad_header + PNG_DATA + PNG_END,
                    PNG_HEADER + PNG_IHDR + PNG_END,
                    PNG_HEADER + PNG_IHDR + PNG_IHDR + PNG_DATA + PNG_END,
                    PNG_HEADER + b"\xff\xff\xff\xffIDAT"]
        for bad in invalid:
            with self.subTest(size=len(bad)), self.assertRaises(a.AttachmentError):
                self.upload(bad, "image.png")

    def test_jpeg_checks_segments_frames_scans_and_terminator(self):
        for bad in (b"\xff\xd8\xff\xd9", JPEG[:-1], JPEG + b"extra", b"\xff\xd8" + JPEG_SCAN + b"\xff\xd9",
                    b"\xff\xd8" + JPEG_FRAME + b"\xff\xd9", JPEG.replace(b"\x00\x0b", b"\xff\xff", 1),
                    JPEG[:5], b"\xff\xd8\xff\xd0" + JPEG[2:]):
            with self.subTest(size=len(bad)), self.assertRaises(a.AttachmentError):
                self.upload(bad, "image.jpeg")
        self.upload(JPEG[:-2] + b"\xff\x00\x07\xff\xd0\x08\xff\xd9", "image.jpg")

    def test_webp_rejects_truncation_bounds_and_nested_animation(self):
        for bad in (WEBP[:19], WEBP[:-1], WEBP + b"extra", WEBP[:8] + b"WAVE" + WEBP[12:],
                    webp_file(webp_chunk(b"VP8 ", b"junk")), webp_file(webp_chunk(b"VP8L", b"bad!!"))):
            with self.subTest(size=len(bad)), self.assertRaises(a.AttachmentError):
                self.upload(bad, "image.webp")
        extended = webp_chunk(b"VP8X", b"\x02" + b"\x00" * 9)
        frame = webp_chunk(b"ANMF", b"\x00" * 16 + WEBP[12:])
        self.upload(webp_file(extended + frame), "animated.webp")
        nested = webp_file(extended + webp_chunk(b"ANMF", b"\x00" * 16 + extended + frame))
        with self.assertRaises(a.AttachmentError):
            self.upload(nested, "nested.webp")

    def test_base64_roundtrip_and_exact_size_bounds(self):
        for data in (b"", b"a", b"ab", b"abc", b"abcd", bytes(range(256))):
            self.assertEqual(a.decode_base64(base64.b64encode(data).decode(), max_bytes=max(1, len(data))), data)
        for value, limit in (("YWJjZA==", 3), ("YWI=", 1)):
            with mock.patch.object(a.base64, "b64decode") as decoder:
                with self.assertRaisesRegex(a.AttachmentError, "max_bytes"):
                    a.decode_base64(value, max_bytes=limit)
                decoder.assert_not_called()

    def test_base64_rejects_malformed_noncanonical_and_unbounded_inputs(self):
        for value in ("Zg", "Zg=", "Zg===", "Zg==\n", "Z g=", "Zg--", "Zg__", "Zh==", "Zm9=",
                      "====", "a===", "AA=A", "AA==AA==", "\u00e9AAA", "data:text/plain;base64,Zg==", b"Zg==", None):
            with self.subTest(value=value), self.assertRaises(a.AttachmentError):
                a.decode_base64(value)
        for limit in (0, True, None, a.MAX_BYTES_HARD + 1):
            with self.subTest(limit=limit), self.assertRaises(a.AttachmentError):
                a.decode_base64("", max_bytes=limit)

    def test_authorization_is_mandatory_and_precedes_database_reads(self):
        self.conn.close()
        operations = (
            lambda auth: a.upload(self.conn, "p", "a", "agent", "x.md", b"x", authorize=auth),
            lambda auth: a.get_metadata(self.conn, "p", "a", "att_" + "a" * 32, authorize=auth),
            lambda auth: a.download(self.conn, "p", "a", "att_" + "a" * 32, authorize=auth),
            lambda auth: a.validate_links(self.conn, "p", "a", [], authorize=auth),
        )
        for operation in operations:
            for authorize in (None, lambda *_: False, lambda *_: None, lambda *_: 1):
                with self.subTest(operation=operation, authorize=authorize), self.assertRaises(a.AttachmentPermissionError):
                    operation(authorize)

    def test_authorization_callback_gets_exact_scope_and_operation(self):
        item = self.upload(conversation_id="private")
        self.assertEqual(self.calls[-1], ("p", "private", "p.worker.codex", "write"))
        self.download(item["attachment_id"], conversation_id="private")
        self.assertEqual(self.calls[-1], ("p", "private", "p.worker.codex", "read"))

    def test_pending_files_are_private_even_to_other_conversation_readers(self):
        item = self.upload()
        for reader in (self.metadata, self.download):
            with self.assertRaisesRegex(a.AttachmentNotFoundError, "^attachment not found$"):
                reader(item["attachment_id"], actor="p.worker.other")
        with self.assertRaises(a.AttachmentNotFoundError):
            a.validate_links(self.conn, "p", "p.worker.other", [item["attachment_id"]], authorize=self.authorize)

    def test_linked_files_are_shared_but_current_acl_still_applies(self):
        item = self.upload()
        self.assertTrue(self.attach([item["attachment_id"]])[0]["attached"])
        self.assertEqual(self.download(item["attachment_id"], actor="p.worker.other")[1], b"# useful notes\n")
        self.allowed = False
        for actor in ("p.worker.codex", "p.worker.other"):
            with self.assertRaises(a.AttachmentPermissionError):
                self.download(item["attachment_id"], actor=actor)

    def test_cross_project_conversation_and_unknown_ids_are_indistinguishable(self):
        item = self.upload(conversation_id="private")
        for project, conversation, attachment_id in (("q", "private", item["attachment_id"]),
                ("p", "main", item["attachment_id"]), ("p", "private", "att_" + "z" * 32),
                ("p", "private", "../../path")):
            with self.subTest(project=project, conversation=conversation), self.assertRaisesRegex(a.AttachmentNotFoundError, "^attachment not found$"):
                a.download(self.conn, project, "p.worker.codex", attachment_id,
                           conversation_id=conversation, authorize=self.authorize)

    def test_linking_requires_a_transaction_and_matching_message(self):
        item = self.upload()
        with self.assertRaisesRegex(a.AttachmentError, "transaction"):
            self.link([item["attachment_id"]])
        self.conn.execute("BEGIN")
        for index, options in enumerate(({}, {"project": "q"}, {"actor": "someone-else"},
                {"event_type": "note.test"}, {"payload": {"conversation_id": "private"}},
                {"payload": {"mirrored_to": ["q"]}}, {"payload": {"origin_project": "q"}})):
            event_id = "event_%d" % index
            if options:
                self.event(event_id=event_id, **options)
            with self.subTest(options=options), self.assertRaises(a.AttachmentError):
                self.link([item["attachment_id"]], event_id=event_id)
        self.conn.rollback()
        self.assertFalse(self.metadata(item["attachment_id"])["attached"])

    def test_private_conversation_event_links_without_ledger_file_details(self):
        item = self.upload(conversation_id="private")
        self.conn.execute("BEGIN")
        self.event(event_type="conversation.message", payload={"conversation_id": "private", "message_ref": "msg_opaque"})
        self.link([item["attachment_id"]], conversation_id="private")
        self.conn.commit()
        self.assertTrue(self.metadata(item["attachment_id"], actor="p.worker.other", conversation_id="private")["attached"])
        payload = self.conn.execute("SELECT payload FROM events").fetchone()[0]
        self.assertNotIn(item["filename"], payload)
        self.assertNotIn(item["attachment_id"], payload)

    def test_message_rollback_rolls_back_link_visibility(self):
        item = self.upload()
        self.conn.execute("BEGIN")
        self.event()
        self.link([item["attachment_id"]])
        self.assertTrue(self.metadata(item["attachment_id"], actor="p.worker.other")["attached"])
        self.conn.rollback()
        self.assertFalse(self.metadata(item["attachment_id"])["attached"])
        with self.assertRaises(a.AttachmentNotFoundError):
            self.metadata(item["attachment_id"], actor="p.worker.other")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_failed_batch_does_not_partially_link_valid_files(self):
        item = self.upload()
        self.conn.execute("BEGIN")
        self.event()
        with self.assertRaises(a.AttachmentNotFoundError):
            self.link([item["attachment_id"], "att_" + "z" * 32])
        self.conn.commit()
        self.assertFalse(self.metadata(item["attachment_id"])["attached"])

    def test_link_revalidation_rejects_stealing_linked_files(self):
        item = self.upload()
        self.attach([item["attachment_id"]])
        self.conn.execute("BEGIN")
        self.event(event_id="other", actor="p.worker.other")
        with self.assertRaises(a.AttachmentNotFoundError):
            self.link([item["attachment_id"]], event_id="other", actor="p.worker.other")
        self.conn.rollback()

    def test_link_list_is_bounded_unique_and_idempotent(self):
        item = self.upload()
        for value in (None, item["attachment_id"], [item["attachment_id"]] * 2, [item["attachment_id"]] * 11, [1], [{}]):
            with self.subTest(value=value), self.assertRaises(a.AttachmentError):
                a.validate_links(self.conn, "p", "p.worker.codex", value, authorize=self.authorize)
        self.conn.execute("BEGIN")
        self.event()
        self.link([item["attachment_id"]])
        self.link([item["attachment_id"]])
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachment_links").fetchone()[0], 1)

    def test_upload_does_not_commit_unrelated_caller_work(self):
        self.conn.execute("BEGIN")
        self.event()
        self.upload()
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 0)

    def test_reopen_and_database_backup_preserve_bytes_and_access(self):
        item = self.upload(PNG, "image.png")
        self.attach([item["attachment_id"]])
        backup = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(backup.close)
        self.conn.backup(backup)
        self.conn.close()
        reopened = sqlite3.connect(str(self.db), isolation_level=None)
        try:
            a.init_schema(reopened)
            metadata, data = a.download(reopened, "p", "another-reader", item["attachment_id"], authorize=self.authorize)
            self.assertEqual(data, PNG)
            self.assertTrue(metadata["attached"])
        finally:
            reopened.close()
        self.assertEqual(a.download(backup, "p", "another-reader", item["attachment_id"], authorize=self.authorize)[1], PNG)

    def test_row_factory_independence_and_no_metadata_blob_select(self):
        item = self.upload()
        self.conn.row_factory = sqlite3.Row
        queries = []
        self.conn.set_trace_callback(queries.append)
        self.assertEqual(self.metadata(item["attachment_id"]), item)
        self.assertTrue(all("a.content," not in query and ",a.content " not in query for query in queries))
        self.assertEqual(a.settings_get(self.conn)["max_bytes"], a.DEFAULT_MAX_BYTES)

    def test_download_detects_stored_content_corruption(self):
        item = self.upload(b"abc", "file.txt")
        self.conn.execute("UPDATE chat_attachments SET content=? WHERE attachment_id=?", (b"xyz", item["attachment_id"]))
        with self.assertRaisesRegex(a.AttachmentError, "integrity"):
            self.download(item["attachment_id"])

    def test_concurrent_connections_preserve_independent_uploads(self):
        def store(index):
            conn = sqlite3.connect(str(self.db), isolation_level=None, timeout=5)
            try:
                a.init_schema(conn)
                return a.upload(conn, "p", "actor", "agent", "notes.txt", str(index).encode(), authorize=lambda *_: True)
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(store, range(16)))
        self.assertEqual(len({item["attachment_id"] for item in results}), 16)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 16)


class AttachmentRealStoreUpgradeTest(unittest.TestCase):
    """Exercise the actual existing ledger and transactional store, not mocks."""

    def test_existing_store_keeps_history_settings_and_project_on_upgrade(self):
        spec = importlib.util.spec_from_file_location("attachment_core_fixture", ROOT / "attacca.py")
        core = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(core)
        with tempfile.TemporaryDirectory() as temp:
            conn = core.connect(Path(temp) / "existing.db")
            try:
                core.project_init(conn, "human", "human", path=temp, project_id="legacy", name="Existing workspace")
                core.room_send(conn, "legacy", "human", "human", "Existing message")
                core.server_settings_store(conn, {"default_project": "legacy", "verbose": True})
                events = [tuple(row) for row in conn.execute("SELECT * FROM events ORDER BY seq")]
                project = dict(conn.execute("SELECT * FROM projects WHERE project_id='legacy'").fetchone())
                settings = [tuple(row) for row in conn.execute("SELECT * FROM server_settings ORDER BY setting_key")]
                a.init_schema(conn)
                a.init_schema(conn)
                item = a.upload(conn, "legacy", "human", "human", "notes.md", b"# persistent", owner="operator", authorize=lambda *_: True)
                self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM events ORDER BY seq")], events)
                self.assertEqual(dict(conn.execute("SELECT * FROM projects WHERE project_id='legacy'").fetchone()), project)
                self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM server_settings ORDER BY setting_key")], settings)
                with core.write_tx(conn):
                    event = core.append_event(conn, "legacy", "human", "human", "room.message",
                                              {"body": "Attached notes", "attachment_ids": [item["attachment_id"]]}, in_tx=True)
                    a.link_attachments(conn, "legacy", "human", [item["attachment_id"]], event_id=event["event_id"], authorize=lambda *_: True)
                self.assertTrue(core.verify_ledger(conn, "legacy")["ok"])
                self.assertEqual(a.download(conn, "legacy", "reader", item["attachment_id"], authorize=lambda *_: True)[1], b"# persistent")
                self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM events ORDER BY seq LIMIT ?", (len(events),))], events)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
