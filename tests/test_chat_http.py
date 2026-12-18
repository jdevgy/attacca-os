"""New chat features over authenticated HTTP, using isolated stores/port 0."""
import base64
import json
import unittest
import urllib.error
import urllib.parse
import urllib.request

from tests.test_sync_http import SyncHttpFixture, attacca, protocol


class ChatHttpTests(unittest.TestCase):
    def setUp(self):
        self.f = SyncHttpFixture()
        self.addCleanup(self.f.close)
        self.path = "/v1/projects/proj"

    def req(self, method, suffix, body=None, token=None):
        return self.f.request(method, self.path + suffix, body=body,
                              token=token or self.f.director_token)

    def create(self, **values):
        status, result, _ = self.req("POST", "/conversations", dict(name="Bugs", **values))
        self.assertEqual(status, 200, result)
        return result["conversation"]

    def mcp(self, name, arguments, token=None):
        status, value, _ = self.f.request("POST", "/mcp", token=token or self.f.director_token,
            body={"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                  "params": {"name": name, "arguments": dict(project="proj", **arguments)}})
        self.assertEqual(status, 200, value)
        self.assertNotIn("error", value, value)
        result = value["result"]
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def test_existing_main_and_new_groups_filter_full_history(self):
        before = self.req("GET", "/room/history")[1]["messages"]
        group = self.create(usage_guidance="Discuss bug diagnosis here")
        ident = group["conversation_id"]
        for i in range(65):
            status, value, _ = self.req("POST", "/room", {
                "conversation_id": ident, "body": "needle" if i == 0 else "message %d" % i})
            self.assertEqual(status, 200, value)
        after = self.req("GET", "/room/history")[1]["messages"]
        self.assertEqual(before, after)
        history = self.req("GET", "/room/history?conversation_id=" + ident)[1]
        self.assertEqual(history["total"], 65)
        self.assertEqual(len(history["messages"]), 60)
        found = self.req("GET", "/room/history?conversation_id=" + ident + "&q=needle")[1]
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["messages"][0]["body"], "needle")
        guidance = self.req("GET", "/rules")[1]["conversation_guidance"]
        self.assertIn("Discuss bug diagnosis here", json.dumps(guidance))

    def test_dm_private_to_two_participants_and_not_human_owner(self):
        chat = self.create(kind="direct", participants=["proj.director.codex", "proj.worker.cline"])
        ident = chat["conversation_id"]
        result = self.req("POST", "/room", {"conversation_id": ident, "body": "secret private note"})
        self.assertEqual(result[0], 200, result)
        status, history, _ = self.req("GET", "/room/history?conversation_id=" + ident,
                                      token=self.f.worker_token)
        self.assertEqual(status, 200, history)
        self.assertEqual(history["messages"][0]["body"], "secret private note")
        status, _, _ = self.req("GET", "/room/history?conversation_id=" + ident,
                                token=self.f.owner_human_token)
        self.assertEqual(status, 403)
        listed = self.req("GET", "/conversations", token=self.f.owner_human_token)[1]
        self.assertNotIn(ident, json.dumps(listed))
        inbox = self.req("GET", "/inbox?mark_read=false", token=self.f.worker_token)[1]
        self.assertIn("secret private note", json.dumps(inbox))

    def test_raw_upload_download_mcp_and_role_revocation(self):
        chat = self.create()
        ident = chat["conversation_id"]
        data = b"# Notes\nFile sent from console\n"
        request = urllib.request.Request(self.f.base + self.path +
            "/attachments?conversation_id=" + ident + "&filename=notes.md", data=data,
            headers={"Authorization": "Bearer " + self.f.director_token,
                     "Content-Type": "text/markdown", "X-Attacca-Upload": "1"}, method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            upload = json.loads(response.read())["attachment"]
        aid = upload["attachment_id"]
        # A pending file has no other readers, even in an open group.
        status, _, _ = self.req("GET", "/attachments/" + aid + "?conversation_id=" + ident,
                                token=self.f.worker_token)
        self.assertEqual(status, 403)
        sent = self.req("POST", "/room", {"body": "", "conversation_id": ident, "attachments": [aid]})
        self.assertEqual(sent[0], 200, sent)
        downloaded = self.mcp("attachment_download", {
            "conversation_id": ident, "attachment_id": aid}, token=self.f.worker_token)
        self.assertEqual(base64.b64decode(downloaded["content_base64"]), data)
        request = urllib.request.Request(self.f.base + self.path +
            "/attachments/" + aid + "?conversation_id=" + ident,
            headers={"Authorization": "Bearer " + self.f.worker_token})
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.read(), data)
            self.assertIn("attachment;", response.headers["Content-Disposition"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        updated = self.req("PUT", "/conversations/" + ident, {
            "expected_version": 1, "allowed_roles": ["director"]})
        self.assertEqual(updated[0], 200, updated)
        self.assertEqual(self.req("GET", "/attachments/" + aid + "?conversation_id=" + ident,
                                  token=self.f.worker_token)[0], 403)

    def test_mcp_creates_and_reads_chat_and_uploads(self):
        chat = self.mcp("conversation_create", {"name": "Build reports", "kind": "group"})["conversation"]
        ident = chat["conversation_id"]
        upload = self.mcp("attachment_upload", {"filename": "report.txt", "conversation_id": ident,
            "content_base64": base64.b64encode(b"Build passed").decode()})["attachment"]
        self.mcp("room_send", {"body": "Build summary", "conversation_id": ident,
                               "attachments": [upload["attachment_id"]]})
        history = self.mcp("conversation_read", {"conversation_id": ident})
        self.assertEqual(history["messages"][0]["body"], "Build summary")
        self.assertEqual(history["messages"][0]["attachments"][0]["filename"], "report.txt")

    def test_snapshot_negotiation_and_acl_refresh(self):
        group = self.create()
        ident = group["conversation_id"]
        self.req("POST", "/room", {"conversation_id": ident, "body": "project chat payload"})
        legacy = self.f.snapshot(self.f.worker_token)[1]
        self.assertNotIn("conversation_messages", legacy["projection"])
        caps = protocol.current_projection_capabilities()
        query = urllib.parse.urlencode({"projection_schema_version": caps["schema_version"],
                                        "projection_resources": ",".join(caps["resources"])})
        status, current, _ = self.req("GET", "/sync/snapshot?" + query, token=self.f.worker_token)
        self.assertEqual(status, 200, current)
        self.assertIn("project chat payload", json.dumps(current["projection"]["conversation_messages"]))
        self.req("PUT", "/conversations/" + ident, {"expected_version": 1, "allowed_roles": ["director"]})
        status, removed, _ = self.req("GET", "/sync/snapshot?" + query, token=self.f.worker_token)
        self.assertEqual(status, 200, removed)
        self.assertNotIn("project chat payload", json.dumps(removed))
        self.assertNotEqual(current["visibility_fingerprint"], removed["visibility_fingerprint"])

    def test_size_setting_and_oversize_raw_body_fail_before_persistence(self):
        settings = self.f.request("GET", "/v1/settings")[1]
        self.assertEqual(settings["attachments"]["max_bytes"], 10 * 1024 * 1024)
        self.assertIn("md", settings["attachments"]["allowed_extensions"])
        result = self.f.request("PUT", "/v1/settings", body={"attachments": {"max_bytes": 4}})
        self.assertEqual(result[0], 200, result)
        request = urllib.request.Request(self.f.base + self.path + "/attachments?filename=too.txt",
            data=b"12345", headers={"Authorization": "Bearer " + self.f.director_token,
                                      "Content-Type": "text/plain", "X-Attacca-Upload": "1"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 400)
        conn = attacca.connect(self.f.db)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM chat_attachments").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
