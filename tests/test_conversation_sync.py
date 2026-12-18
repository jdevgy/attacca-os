"""Conversation projection negotiation, privacy, and verified offline reads.

All HTTP fixtures bind ephemeral loopback ports and use disposable databases;
no configured workspace, credential, watcher, or live server is consulted.
"""

import copy
import json
import unittest
import urllib.parse
from pathlib import Path

import offline_sync
import sync_client
import sync_protocol as p
from tests.test_sync_http import SyncHttpFixture, attacca as c


def scope(role="worker", actor_type="agent"):
    return {"server_id": "srv_conversations", "project_id": "sample", "principal_id": "usr_owner",
            "actor_id": "sample.%s.codex" % role if actor_type == "agent" else "web.owner",
            "actor_type": actor_type, "role": role}


def metadata(identity, kind="group", ident="conv_group"):
    return {"project_id": identity["project_id"], "conversation_id": "main" if kind == "main" else ident,
            "kind": kind, "name": "Conversation", "purpose": "Coordination", "usage_guidance": "Use for work.",
            "allowed_roles": [] if kind == "direct" else ["director", "advisor", "worker", "human"],
            "participants": sorted([identity["actor_id"], "web.partner"]) if kind == "direct" else [],
            "version": 0 if kind == "main" else 1}


def message(identity, ident="conv_group", event_id="ev_private", seq=2):
    return {"project_id": identity["project_id"], "conversation_id": ident,
            "event_id": event_id, "seq": seq, "actor": identity["actor_id"], "actor_type": identity["actor_type"],
            "msg_type": "chat", "body": "PRIVATE-PAYLOAD", "mentions": [],
            "origin_project": None, "mirrored_to": []}


def projection(identity=None):
    identity = identity or scope()
    return {"project": {"project_id": identity["project_id"]},
            "handoffs": [], "rules": [], "tasks": [], "decisions": [],
            "room_messages": [{"project_id": identity["project_id"], "event_id": "ev_main", "seq": 1,
                               "actor": identity["actor_id"], "body": "MAIN-PAYLOAD"}],
            "agents": [], "bridges": [], "inbox_cursor": {"actor_id": identity["actor_id"], "last_read_seq": 0},
            "task_plans": [], "full_log": [], "actor_aliases": [], "cloud_context": None,
            "message_dispositions": [], "identity_handoffs": [], "role_scopes": [],
            "persona_reservations": [], "project_handoffs": [],
            "conversations": [metadata(identity, kind="main"), metadata(identity)],
            "conversation_messages": [message(identity)]}


class ConversationProjectionTests(unittest.TestCase):
    def setUp(self):
        self.identity = scope()
        self.value = projection(self.identity)

    def reject(self, value, partial=False):
        with self.assertRaises(p.SyncProtocolError):
            p.validate_identity_projection(value, self.identity, partial=partial)

    def test_schema4_adds_only_negotiated_resources_and_retains_outer_schema1(self):
        self.assertEqual(p.SCHEMA_VERSION, 1)
        self.assertEqual(p.PROJECTION_SCHEMA_VERSION, 4)
        current = p.make_projection_capabilities(4)
        self.assertIn("conversations", current["resources"])
        self.assertIn("conversation_messages", current["resources"])
        for version in (1, 2, 3):
            with self.subTest(version=version):
                caps = p.make_projection_capabilities(version)
                self.assertNotIn("conversations", caps["resources"])
                self.assertNotIn("conversation_messages", caps["resources"])
                filtered = p.filter_projection_for_capabilities(self.value, self.identity, caps)
                self.assertNotIn("conversations", filtered)
                self.assertNotIn("conversation_messages", filtered)
                self.assertEqual(filtered["room_messages"], self.value["room_messages"])
                p.validate_projection_for_capabilities(filtered, self.identity, caps)
        self.assertEqual(p.filter_projection_for_capabilities(self.value, self.identity, current), self.value)

    def test_legacy_default_negotiation_has_no_private_resources(self):
        filtered = p.filter_projection_for_capabilities(self.value, self.identity, None)
        self.assertNotIn("conversations", filtered)
        self.assertNotIn("conversation_messages", filtered)
        self.assertNotIn("PRIVATE-PAYLOAD", json.dumps(filtered))

    def test_older_negotiated_clients_reject_unsolicited_schema4_resources(self):
        for version in (1, 2, 3):
            with self.subTest(version=version), self.assertRaises(p.SyncProtocolError) as raised:
                p.validate_projection_for_capabilities(self.value, self.identity,
                                                       p.make_projection_capabilities(version))
            self.assertEqual(raised.exception.code, "unnegotiated_projection_resource")

    def test_unauthorized_direct_metadata_is_rejected_even_when_old_client_would_drop_it(self):
        self.value["conversations"].append(dict(metadata(self.identity, kind="direct", ident="conv_foreign"),
                                                participants=["sample.director.claude", "web.partner"]))
        for version in (1, 2, 3, 4):
            with self.subTest(version=version), self.assertRaises(p.SyncProtocolError) as raised:
                p.filter_projection_for_capabilities(self.value, self.identity, p.make_projection_capabilities(version))
            self.assertEqual(raised.exception.code, "cross_actor_conversation")

    def test_exact_direct_participant_and_human_scopes_are_supported(self):
        for identity in (scope(), scope("director"), scope("human", "human")):
            with self.subTest(identity=identity):
                value = projection(identity)
                value["conversations"][1] = metadata(identity, kind="direct")
                self.assertEqual(p.validate_identity_projection(value, identity), value)

    def test_current_registered_role_is_required_without_director_or_runtime_bypass(self):
        for identity in (scope("director"), scope("advisor"), scope("human", "human")):
            value = projection(identity)
            value["conversations"][1]["allowed_roles"] = ["worker"]
            with self.subTest(identity=identity), self.assertRaises(p.SyncProtocolError) as raised:
                p.validate_identity_projection(value, identity)
            self.assertEqual(raised.exception.code, "cross_role_conversation")
        for identity in (scope("unassigned"), scope("director", "tool")):
            value = projection(identity)
            value["conversations"][1] = metadata(identity, kind="direct")
            with self.subTest(identity=identity), self.assertRaises(p.SyncProtocolError):
                p.validate_identity_projection(value, identity)

    def test_malformed_direct_participants_fail_with_domain_errors(self):
        for participants in (None, [], [self.identity["actor_id"]],
                             [self.identity["actor_id"], self.identity["actor_id"]],
                             [self.identity["actor_id"], {}], [self.identity["actor_id"], []],
                             [self.identity["actor_id"], "bad actor"],
                             [self.identity["actor_id"], "web.partner", "web.third"]):
            value = copy.deepcopy(self.value)
            value["conversations"][1] = dict(metadata(self.identity, kind="direct"), participants=participants)
            with self.subTest(participants=participants):
                self.reject(value)

    def test_roles_and_participants_cannot_change_conversation_kind_semantics(self):
        cases = [
            {"kind": "group", "allowed_roles": ["worker", "lead_director"]},
            {"kind": "group", "allowed_roles": ["worker", "worker"]},
            {"kind": "group", "participants": [self.identity["actor_id"]]},
            {"kind": "direct", "allowed_roles": ["human"]},
            {"kind": "group", "conversation_id": "main"},
            {"kind": "direct", "conversation_id": "main"},
            {"kind": "unknown"},
        ]
        for changes in cases:
            value = copy.deepcopy(self.value)
            value["conversations"][1] = dict(metadata(self.identity, kind=changes["kind"]), **changes)
            with self.subTest(changes=changes):
                self.reject(value)
        for changes in ({"allowed_roles": ["worker"]}, {"participants": ["web.partner"]},
                        {"conversation_id": "not-main"}):
            value = copy.deepcopy(self.value)
            value["conversations"][0].update(changes)
            self.reject(value)

    def test_metadata_versions_text_and_rows_are_well_formed(self):
        for field, bad in (("version", True), ("version", -1), ("version", 0),
                           ("version", "1"), ("name", []), ("name", ""),
                           ("purpose", None), ("usage_guidance", {}),
                           ("name", "x" * 121), ("purpose", "bad\x00text")):
            value = copy.deepcopy(self.value)
            value["conversations"][1][field] = bad
            with self.subTest(field=field, bad=str(bad)[:30]):
                self.reject(value)
        for bad in (None, [], "group"):
            value = copy.deepcopy(self.value)
            value["conversations"].append(bad)
            self.reject(value)

    def test_duplicate_and_cross_project_conversation_metadata_is_rejected(self):
        value = copy.deepcopy(self.value)
        value["conversations"].append(copy.deepcopy(value["conversations"][1]))
        self.reject(value)
        for resource in ("conversations", "conversation_messages"):
            value = copy.deepcopy(self.value)
            value[resource][0]["project_id"] = "elsewhere"
            self.reject(value)

    def test_full_private_payloads_require_known_authorized_conversation(self):
        for ident in ("main", "conv_unknown"):
            value = copy.deepcopy(self.value)
            value["conversation_messages"][0]["conversation_id"] = ident
            self.reject(value)
        value = copy.deepcopy(self.value)
        value.pop("conversations")
        self.reject(value)

    def test_private_payloads_cannot_be_hidden_in_legacy_room_resource(self):
        for with_directory in (True, False):
            value = copy.deepcopy(self.value)
            value["room_messages"].append(message(self.identity, event_id="ev_smuggled"))
            if not with_directory:
                value.pop("conversations")
                value.pop("conversation_messages")
            with self.subTest(with_directory=with_directory):
                self.reject(value)

    def test_private_message_structures_duplicate_ids_and_bridge_fields_are_rejected(self):
        for field, bad in (("event_id", ""), ("seq", True), ("seq", 0), ("body", {}),
                           ("mentions", "@all"), ("origin_project", "elsewhere"),
                           ("mirrored_to", ["elsewhere"]), ("actor", None)):
            value = copy.deepcopy(self.value)
            value["conversation_messages"][0][field] = bad
            with self.subTest(field=field, bad=bad):
                self.reject(value)
        value = copy.deepcopy(self.value)
        value["conversation_messages"].append(copy.deepcopy(value["conversation_messages"][0]))
        self.reject(value)

    def test_dm_payload_sender_must_be_one_of_the_immutable_participants(self):
        value = copy.deepcopy(self.value)
        value["conversations"][1] = metadata(self.identity, kind="direct")
        value["conversation_messages"][0]["actor"] = "sample.director.claude"
        self.reject(value)

    def test_partial_message_resource_is_validated_against_directory_when_assembled(self):
        partial = {"conversation_messages": self.value["conversation_messages"]}
        self.assertEqual(p.validate_identity_projection(partial, self.identity, partial=True), partial)
        revoked = copy.deepcopy(self.value)
        revoked["conversations"] = [metadata(self.identity, kind="main")]
        self.reject(revoked)
        # A partial containing both resources already has enough authority
        # context to reject an unauthorized private message immediately.
        self.reject({"conversations": revoked["conversations"], **partial}, partial=True)


class _ConversationSyncFixture(unittest.TestCase):
    def setUp(self):
        self.fx = SyncHttpFixture()
        self.addCleanup(self.fx.close)
        self.conn = c.connect(self.fx.db)
        self.addCleanup(self.conn.close)
        self.director, self.worker = "proj.director.codex", "proj.worker.cline"

    def snapshot(self, token=None, version=4):
        query = urllib.parse.urlencode(p.projection_capabilities_query(p.make_projection_capabilities(version)))
        status, result, _ = self.fx.request("GET", "/v1/projects/proj/sync/snapshot?" + query,
                                            token=token or self.fx.director_token)
        self.assertEqual(status, 200, result)
        p.validate_snapshot(result)
        p.validate_projection_for_capabilities(result["projection"], result["scope"],
                                               p.make_projection_capabilities(version))
        return result

    def engine(self, token=None, version=4):
        token = token or self.fx.director_token
        data = self.snapshot(token, version)
        caps = p.make_projection_capabilities(version)
        engine = offline_sync.OfflineProjectSync(
            Path(self.fx.temp.name) / ("cache-v%d" % version), self.fx.base, data["scope"],
            "conversation_client", "conversation_device", projection_capabilities=caps)
        remote = sync_client.AuthenticatedSyncHttpClient(
            self.fx.base, "proj", data["scope"], None, "conversation_client", "conversation_device",
            lambda: token, projection_capabilities=caps)
        result = engine.synchronize(remote)
        self.assertEqual(result["status"], "online", result)
        return engine, remote

    def offline_read(self, engine, name, args=None, session=None):
        session = session or c.OfflineProxySession(
            self.fx.base, lambda: "proj", self.fx.temp.name, "codex", "codex", "conversation_device")
        return session._read(name, args or {}, engine, engine.local_snapshot(), engine.convergence_proof())


class ConversationSyncHttpTests(_ConversationSyncFixture):
    def setUp(self):
        super().setUp()
        self.shared = c.conversation_create(
            self.conn, "proj", self.director, "agent", name="Shared group",
            usage_guidance="ALL-ROLES-GUIDANCE")["conversation"]
        self.workers = c.conversation_create(
            self.conn, "proj", self.worker, "agent", name="Workers",
            allowed_roles=["worker"], usage_guidance="ONLY-WORKER-GUIDANCE")["conversation"]
        self.director_dm = c.conversation_create(
            self.conn, "proj", self.director, "agent", kind="direct", name="Director private",
            participants=[self.director, "web.owner1"])["conversation"]
        self.worker_dm = c.conversation_create(
            self.conn, "proj", self.worker, "agent", kind="direct", name="Worker private",
            participants=[self.worker, "web.owner1"])["conversation"]
        for record, actor, actor_type, body in (
                (self.shared, "web.owner1", "human", "ALL-ROLES-GROUP"),
                (self.workers, self.worker, "agent", "ONLY-WORKER-GROUP"),
                (self.director_dm, "web.owner1", "human", "ONLY-DIRECTOR-DM"),
                (self.worker_dm, "web.owner1", "human", "ONLY-WORKER-DM")):
            c.room_send(self.conn, "proj", actor, actor_type, body,
                        conversation_id=record["conversation_id"])
        c.room_send(self.conn, "proj", "web.owner1", "human", "MAIN-COMPAT")

    def test_schema4_snapshot_filters_direct_group_metadata_and_payloads_by_exact_scope(self):
        for token, visible, hidden in (
                (self.fx.director_token, ("ONLY-DIRECTOR-DM",), ("ONLY-WORKER-DM", "ONLY-WORKER-GROUP")),
                (self.fx.worker_token, ("ONLY-WORKER-DM", "ONLY-WORKER-GROUP"), ("ONLY-DIRECTOR-DM",))):
            data = self.snapshot(token)
            rendered = json.dumps(data)
            for text in visible + ("ALL-ROLES-GROUP", "MAIN-COMPAT"):
                self.assertIn(text, rendered)
            for text in hidden:
                self.assertNotIn(text, rendered)
            self.assertTrue(all(row.get("conversation_id", "main") == "main"
                                for row in data["projection"]["room_messages"]))
            # The audit stream carries opaque references only, even for the
            # participant whose private projection contains the body.
            ledger = json.dumps(data["records"])
            for text in ("ONLY-DIRECTOR-DM", "ONLY-WORKER-DM", "ALL-ROLES-GROUP"):
                self.assertNotIn(text, ledger)

    def test_old_schema_snapshots_and_clients_keep_main_without_private_bodies(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                data = self.snapshot(version=version)
                self.assertEqual(data["schema_version"], 1)
                self.assertNotIn("conversations", data["projection"])
                self.assertNotIn("conversation_messages", data["projection"])
                encoded = json.dumps(data)
                self.assertIn("MAIN-COMPAT", encoded)
                for text in ("ONLY-DIRECTOR-DM", "ONLY-WORKER-DM", "ALL-ROLES-GROUP", "ALL-ROLES-GUIDANCE"):
                    self.assertNotIn(text, encoded)
                engine, _ = self.engine(version=version)
                self.assertNotIn("conversation_messages", engine.local_projection())
                main = self.offline_read(engine, "room_read")
                self.assertIn("MAIN-COMPAT", json.dumps(main))
                with self.assertRaisesRegex(c.AttaccaError, "does not support conversations"):
                    self.offline_read(engine, "conversation_list")

    def test_offline_list_read_and_inbox_share_the_authorized_projection(self):
        engine, _ = self.engine()
        session = c.OfflineProxySession(self.fx.base, lambda: "proj", self.fx.temp.name,
                                        "codex", "codex", "conversation_device")
        listed = self.offline_read(engine, "conversation_list", session=session)
        ids = {row["conversation_id"] for row in listed["conversations"]}
        self.assertEqual(ids, {"main", self.shared["conversation_id"], self.director_dm["conversation_id"]})
        private = self.offline_read(engine, "conversation_read", {"conversation_id": self.director_dm["conversation_id"]}, session)
        self.assertEqual([row["body"] for row in private["messages"]], ["ONLY-DIRECTOR-DM"])
        inbox = self.offline_read(engine, "check_inbox", {"mark_read": True}, session)
        self.assertIn("ONLY-DIRECTOR-DM", json.dumps(inbox))
        self.assertIn("ALL-ROLES-GROUP", json.dumps(inbox))
        self.assertNotIn("ONLY-WORKER-DM", json.dumps(inbox))
        drained = self.offline_read(engine, "check_inbox", {"mark_read": True}, session)
        self.assertEqual(drained["messages"], [])
        with self.assertRaises(c.AttaccaError):
            self.offline_read(engine, "conversation_read", {"conversation_id": self.worker_dm["conversation_id"]}, session)

    def test_offline_search_matches_authorized_bodies_without_hydrating_audit_records(self):
        engine, _ = self.engine()
        before = engine.local_snapshot()
        found = self.offline_read(engine, "search", {"query": "ONLY DIRECTOR DM"})
        self.assertIn("ONLY-DIRECTOR-DM", json.dumps(found))
        self.assertEqual([row["body"] for row in found["events"]], ["ONLY-DIRECTOR-DM"])
        self.assertNotIn("ONLY-WORKER-DM", json.dumps(found))
        hidden = self.offline_read(engine, "search", {"query": "ONLY WORKER DM"})
        self.assertEqual(hidden["total_hits"], 0)
        self.assertNotIn("ONLY-WORKER-DM", json.dumps(hidden))
        self.assertEqual(engine.local_snapshot(), before)
        self.assertNotIn("ONLY-DIRECTOR-DM", json.dumps(before["records"]))

    def test_revocation_refresh_replaces_current_mirror_and_offline_views(self):
        engine, remote = self.engine()
        before = engine.local_snapshot()
        self.assertIn("ALL-ROLES-GROUP", json.dumps(before))
        c.conversation_update(self.conn, "proj", self.shared["conversation_id"], "web.owner1", "human",
                              expected_version=self.shared["version"], allowed_roles=["worker"],
                              usage_guidance="ONLY-WORKER-NOW")
        result = engine.synchronize(remote)
        self.assertEqual(result["status"], "online", result)
        after = engine.local_snapshot()
        self.assertNotEqual(before["visibility_fingerprint"], after["visibility_fingerprint"])
        self.assertGreater(after["cursor"]["event_seq"], before["cursor"]["event_seq"])
        for text in ("ALL-ROLES-GROUP", "ONLY-WORKER-NOW"):
            self.assertNotIn(text, json.dumps(after))
        self.assertIn("ONLY-DIRECTOR-DM", json.dumps(after))
        self.assertNotIn(self.shared["conversation_id"], {
            row["conversation_id"] for row in self.offline_read(engine, "conversation_list")["conversations"]})
        with self.assertRaises(c.AttaccaError):
            self.offline_read(engine, "conversation_read", {"conversation_id": self.shared["conversation_id"]})
        self.assertNotIn("ALL-ROLES-GROUP", json.dumps(self.offline_read(engine, "check_inbox")))

    def test_private_messages_survive_partial_resource_pulls(self):
        engine, remote = self.engine()
        c.room_send(self.conn, "proj", "web.owner1", "human", "DIRECTOR-DM-NEW-DELTA",
                    conversation_id=self.director_dm["conversation_id"])
        data = engine.local_snapshot()
        # Exercise the server's message-only projection slice. The client
        # subsequently applies the complete authorized delta normally.
        result = remote.pull(cursor=data["cursor"], visibility_fingerprint=data["visibility_fingerprint"],
                             resources=["conversation_messages"])
        self.assertEqual(set(result["changes"]), {"conversation_messages"})
        self.assertIn("DIRECTOR-DM-NEW-DELTA", json.dumps(result))
        self.assertEqual(engine.synchronize(remote)["status"], "online")
        self.assertIn("DIRECTOR-DM-NEW-DELTA", json.dumps(self.offline_read(
            engine, "conversation_read", {"conversation_id": self.director_dm["conversation_id"]})))


class ConversationVisibilityCompatibilityTests(_ConversationSyncFixture):
    def test_untouched_virtual_main_retains_legacy_policy_and_fingerprint(self):
        current = self.snapshot()
        policy = c._sync_visibility_policy(self.conn, current["scope"])
        self.assertEqual(set(policy), {"actor_id", "actor_type", "role", "rules", "bridges"})
        self.assertEqual(current["visibility_fingerprint"], p.visibility_fingerprint(
            current["scope"], p.projection_visibility_policy(policy, p.make_projection_capabilities(4))))
        self.assertEqual([row["conversation_id"] for row in current["projection"]["conversations"]], ["main"])
        self.assertEqual(current["projection"]["conversations"][0]["version"], 0)
        for version in (1, 2, 3):
            with self.subTest(version=version):
                old = self.snapshot(version=version)
                self.assertEqual(old["visibility_fingerprint"], p.visibility_fingerprint(
                    old["scope"], p.projection_visibility_policy(policy, p.make_projection_capabilities(version))))
                self.assertNotIn("conversations", old["projection"])
        c.conversation_update(self.conn, "proj", "main", "web.owner1", "human",
                              expected_version=0, usage_guidance="Use main for shared coordination.")
        updated = self.snapshot()
        self.assertIn("conversations", c._sync_visibility_policy(self.conn, updated["scope"]))
        self.assertNotEqual(current["visibility_fingerprint"], updated["visibility_fingerprint"])

    def test_last_group_revocation_restores_legacy_policy_and_replaces_mirror(self):
        baseline = self.snapshot()
        shared = c.conversation_create(self.conn, "proj", self.director, "agent",
                                        name="Temporary group", usage_guidance="TEMPORARY-GUIDANCE")["conversation"]
        c.room_send(self.conn, "proj", "web.owner1", "human", "TEMPORARY-PRIVATE-BODY",
                    conversation_id=shared["conversation_id"])
        engine, remote = self.engine()
        self.assertIn("TEMPORARY-PRIVATE-BODY", json.dumps(engine.local_snapshot()))
        c.conversation_update(self.conn, "proj", shared["conversation_id"], "web.owner1", "human",
                              expected_version=shared["version"], allowed_roles=["worker"])
        self.assertEqual(engine.synchronize(remote)["status"], "online")
        current = engine.local_snapshot()
        self.assertNotIn("conversations", c._sync_visibility_policy(self.conn, current["scope"]))
        self.assertEqual(baseline["visibility_fingerprint"], current["visibility_fingerprint"])
        for private in ("TEMPORARY-GUIDANCE", "TEMPORARY-PRIVATE-BODY"):
            self.assertNotIn(private, json.dumps(current))
        self.assertEqual([row["conversation_id"] for row in
                          self.offline_read(engine, "conversation_list")["conversations"]], ["main"])
        with self.assertRaises(c.AttaccaError):
            self.offline_read(engine, "conversation_read", {"conversation_id": shared["conversation_id"]})


if __name__ == "__main__":
    unittest.main()
