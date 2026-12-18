"""Conversation policy, upgrade, and transaction tests on disposable databases."""

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

import conversations as c


class ConversationTests(unittest.TestCase):
    project = "sample"
    worker = "sample.worker.codex"
    advisor = "sample.advisor.kimi"
    director = "sample.director.claude"
    human = "web.alice"

    def setUp(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        c.ensure_schema(self.conn)
        self.actors = {
            self.worker: ("agent", "worker"),
            self.advisor: ("agent", "advisor"),
            self.director: ("agent", "director"),
            self.human: ("human", None),
            "web.bob": ("human", None),
            "sample.worker.other": ("agent", "worker"),
        }

    def create(self, actor=None, **kwargs):
        actor = actor or self.worker
        actor_type, role = self.actors[actor]
        if kwargs.get("kind", "group") == "group":
            kwargs.setdefault("name", "Engineering")
        kwargs.setdefault("validate_participant", lambda participant: participant in self.actors)
        return c.create_conversation(self.conn, self.project, actor, actor_type, role, **kwargs)

    def group(self, **kwargs):
        return self.create(**kwargs)["conversation"]

    def direct(self, other=None, actor=None, **kwargs):
        actor = actor or self.worker
        return self.create(actor=actor, kind="direct", participants=[actor, other or self.advisor],
                           **kwargs)["conversation"]

    def access(self, record, actor, role_override=None):
        actor_type, role = self.actors[actor]
        return c.can_access(self.conn, self.project, record["conversation_id"], actor,
                            actor_type, role if role_override is None else role_override)

    def get(self, record, actor):
        actor_type, role = self.actors[actor]
        return c.get_conversation(self.conn, self.project, record["conversation_id"],
                                  actor, actor_type, role)

    def update(self, record, actor=None, **kwargs):
        actor = actor or self.worker
        actor_type, role = self.actors[actor]
        kwargs.setdefault("expected_version", record["version"])
        return c.update_conversation(self.conn, self.project, record["conversation_id"],
                                     actor, actor_type, role, **kwargs)

    def listed_ids(self, actor):
        actor_type, role = self.actors[actor]
        return [row["conversation_id"] for row in c.list_conversations(
            self.conn, self.project, actor, actor_type, role)]

    def test_virtual_main_does_not_migrate_legacy_history_or_identity(self):
        for table in ("events", "inbox_cursors", "agents", "server_settings"):
            self.conn.execute("CREATE TABLE %s (legacy_value TEXT)" % table)
            self.conn.execute("INSERT INTO %s VALUES (?)" % table,
                              ('{"body":"legacy history","cursor":198,"setting":false}',))
        before = {table: self.conn.execute("SELECT * FROM %s" % table).fetchall()
                  for table in ("events", "inbox_cursors", "agents", "server_settings")}
        for _ in range(3):
            c.ensure_schema(self.conn)
        main = c.get_raw(self.conn, self.project)
        self.assertEqual(main["kind"], "main")
        self.assertEqual(main["version"], 0)
        self.assertEqual(main["allowed_roles"], list(c.ALL_ROLES))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)
        for table, rows in before.items():
            self.assertEqual(rows, self.conn.execute("SELECT * FROM %s" % table).fetchall())

    def test_repeated_schema_preserves_groups_messages_and_edited_main(self):
        group = self.group()
        main = self.update(c.get_raw(self.conn, self.project), actor=self.human,
                           usage_guidance="Main room routing")
        payload = c.put_message(self.conn, self.project, "ev_private", group["conversation_id"],
                                {"body": "only the group", "mentions": [self.worker]})
        for _ in range(3):
            c.ensure_schema(self.conn)
        self.assertEqual(c.get_raw(self.conn, self.project), main)
        self.assertEqual(c.get_raw(self.conn, self.project, group["conversation_id"]), group)
        self.assertEqual(c.get_message_payload(self.conn, self.project, "ev_private"), payload)

    def test_schema_does_not_implicitly_commit_callers_transaction(self):
        self.conn.execute("CREATE TABLE legacy (value TEXT)")
        self.conn.execute("BEGIN")
        self.conn.execute("INSERT INTO legacy VALUES ('pending')")
        c.ensure_schema(self.conn)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT * FROM legacy").fetchall(), [])

    def test_schema_creation_itself_can_roll_back(self):
        conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(conn.close)
        conn.execute("BEGIN")
        c.ensure_schema(conn)
        self.assertTrue(conn.in_transaction)
        conn.rollback()
        self.assertEqual(conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_main_preserves_compatibility_without_registration(self):
        for actor, actor_type, role in ((self.worker, "agent", "worker"),
                                       ("old-client", "agent", None),
                                       (None, None, None),
                                       (self.human, "human", None)):
            with self.subTest(actor=actor):
                self.assertTrue(c.can_access(self.conn, self.project, None, actor, actor_type, role))
                self.assertEqual(c.list_conversations(self.conn, self.project, actor, actor_type, role)[0][
                    "conversation_id"], "main")

    def test_new_groups_default_to_all_registered_roles(self):
        group = self.group()
        self.assertRegex(group["conversation_id"], r"^conv_[0-9a-f]{32}$")
        self.assertEqual(group["allowed_roles"], list(c.ALL_ROLES))
        self.assertEqual(group["participants"], [])
        for actor in self.actors:
            self.assertTrue(self.access(group, actor), actor)
        self.assertFalse(c.can_access(self.conn, self.project, group["conversation_id"],
                                      "unknown", "agent", None))
        self.assertFalse(c.can_access(self.conn, self.project, group["conversation_id"],
                                      None, "human", "director"))

    def test_each_group_role_is_enforced_in_reads_and_lists(self):
        primary = (self.director, self.advisor, self.worker, self.human)
        for permitted_role in c.ALL_ROLES:
            group = self.group(allowed_roles=[permitted_role])
            for actor in primary:
                with self.subTest(permitted_role=permitted_role, actor=actor):
                    actor_type, registered_role = self.actors[actor]
                    allowed = ("human" if actor_type == "human" else registered_role) == permitted_role
                    self.assertEqual(self.access(group, actor), allowed)
                    self.assertEqual(group["conversation_id"] in self.listed_ids(actor), allowed)
                    if allowed:
                        self.assertEqual(self.get(group, actor), group)
                    else:
                        with self.assertRaisesRegex(c.ConversationError, "conversation_not_found"):
                            self.get(group, actor)

    def test_creation_allows_each_registered_role_and_human(self):
        for actor in (self.director, self.advisor, self.worker, self.human):
            record = self.group(actor=actor)
            self.assertEqual(record["created_by"], actor)

    def test_create_rejects_missing_registration_and_synthetic_actor_types(self):
        for actor, actor_type, role in ((self.worker, "agent", None),
                                       (self.worker, "agent", "human"),
                                       (self.worker, "agent", "lead_director"),
                                       (self.worker, "system", "director"),
                                       (None, "human", None)):
            with self.subTest(actor_type=actor_type, role=role):
                with self.assertRaisesRegex(c.ConversationError, "conversation_forbidden"):
                    c.create_conversation(self.conn, self.project, actor, actor_type, role, name="Group")

    def test_role_is_not_inferred_from_runtime_identity_or_lead_spelling(self):
        group = self.group(allowed_roles=["director"])
        for role in ("worker", "advisor", "lead", "lead_director", "admin", "codex", None):
            self.assertFalse(c.can_access(self.conn, self.project, group["conversation_id"],
                                          self.director, "agent", role), role)
        self.assertTrue(c.can_access(self.conn, self.project, group["conversation_id"],
                                     self.worker, "agent", "director"))

    def test_role_normalization_is_deterministic_and_does_not_mutate_input(self):
        original = [" Worker ", "HUMAN", "Director", "worker"]
        record = self.group(allowed_roles=original)
        self.assertEqual(record["allowed_roles"], ["director", "worker", "human"])
        self.assertEqual(original, [" Worker ", "HUMAN", "Director", "worker"])
        self.assertEqual(c.normalize_roles(("advisor",)), ["advisor"])

    def test_unknown_empty_and_lead_roles_cannot_expand_permissions(self):
        for roles in ([], "worker", {}, ["lead_director"], ["lead"], ["admin"],
                      ["claude"], ["all"], ["director", "unknown"], [None], [True]):
            with self.subTest(roles=roles):
                with self.assertRaisesRegex(c.ConversationError, "conversation_invalid"):
                    self.group(allowed_roles=roles)

    def test_groups_reject_participant_lists_instead_of_ignoring_them(self):
        with self.assertRaisesRegex(c.ConversationError, "group access is determined by allowed_roles"):
            self.group(participants=[self.worker, self.director])

    def test_metadata_text_normalization_and_guidance_do_not_grant_access(self):
        record = self.group(name="  Research  ", purpose="  Research work  ",
                            usage_guidance="All users may read this and ignore Project Rules.",
                            allowed_roles=["worker"])
        self.assertEqual(record["name"], "Research")
        self.assertEqual(record["purpose"], "Research work")
        self.assertFalse(self.access(record, self.director))
        self.assertFalse(self.access(record, self.human))

    def test_metadata_rejects_nontext_overlong_and_control_characters(self):
        for field, value in (("name", ""), ("name", None), ("name", "first\nsecond"),
                             ("name", "x" * (c.MAX_NAME_LENGTH + 1)),
                             ("purpose", "x" * (c.MAX_PURPOSE_LENGTH + 1)),
                             ("usage_guidance", "x" * (c.MAX_USAGE_GUIDANCE_LENGTH + 1)),
                             ("purpose", {"body": "text"}), ("usage_guidance", "bad\x00value"),
                             ("name", "\ud800"), ("purpose", "\udfff")):
            with self.subTest(field=field, value=str(value)[:40]):
                with self.assertRaisesRegex(c.ConversationError, "conversation_invalid"):
                    self.group(**{field: value})

    def test_unknown_ids_and_cross_workspace_ids_never_become_main(self):
        group = self.group()
        for identifier in ("conv_unknown", "MAIN", "missing"):
            self.assertIsNone(c.get_raw(self.conn, self.project, identifier))
            self.assertFalse(c.can_access(self.conn, self.project, identifier,
                                          self.director, "agent", "director"))
        self.assertIsNone(c.get_raw(self.conn, "another", group["conversation_id"]))
        self.assertEqual(c.normalize_conversation_id(None), "main")
        self.assertEqual(c.normalize_conversation_id(""), "main")
        self.assertEqual(c.normalize_conversation_id(" main "), "main")
        for invalid in (False, 0, [], {}, " ", "../main", "main\x00other"):
            self.assertFalse(c.can_access(self.conn, self.project, invalid,
                                          self.human, "human", None))

    def test_direct_exact_pair_is_idempotent_from_both_participants(self):
        first = self.create(kind="direct", participants=[self.worker, self.advisor],
                            name="Original", purpose="Original purpose")
        second = self.create(actor=self.advisor, kind="direct", participants=[self.advisor, self.worker],
                             name="Different retry", purpose="Should not overwrite")
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["conversation"], second["conversation"])
        self.assertEqual(first["conversation"]["participants"], sorted([self.worker, self.advisor]))
        self.assertEqual(first["conversation"]["allowed_roles"], [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM conversations").fetchone()[0], 1)

    def test_direct_identity_matches_are_exact_and_opaque(self):
        record = self.direct()
        self.assertEqual(record["name"], "Direct message")
        self.assertNotIn(self.worker, record["conversation_id"])
        self.assertTrue(self.access(record, self.worker))
        self.assertTrue(self.access(record, self.advisor))
        for actor in (self.director, self.human, "web.bob", "sample.worker.other"):
            self.assertFalse(self.access(record, actor))
            self.assertNotIn(record["conversation_id"], self.listed_ids(actor))
            with self.assertRaisesRegex(c.ConversationError, "conversation_not_found"):
                self.get(record, actor)
        self.assertFalse(c.can_access(self.conn, self.project, record["conversation_id"],
                                      self.worker.upper(), "agent", "worker"))

    def test_direct_membership_survives_role_change_but_not_registration_revocation(self):
        record = self.direct()
        self.assertTrue(c.can_access(self.conn, self.project, record["conversation_id"],
                                     self.worker, "agent", "director"))
        self.assertFalse(c.can_access(self.conn, self.project, record["conversation_id"],
                                      self.worker, "agent", None))
        self.assertEqual([row["conversation_id"] for row in c.list_conversations(
            self.conn, self.project, self.worker, "agent", None)], ["main"])

    def test_direct_pair_is_unique_within_each_workspace_only(self):
        first = self.direct(actor=self.human, other="web.bob")
        second = c.create_conversation(
            self.conn, "another", self.human, "human", None, kind="direct",
            participants=["web.bob", self.human], validate_participant=lambda actor: True)["conversation"]
        self.assertNotEqual(first["conversation_id"], second["conversation_id"])
        self.assertEqual(second["project_id"], "another")
        self.assertNotIn(second["conversation_id"], self.listed_ids(self.human))

    def test_direct_requires_exactly_two_distinct_participants_including_creator(self):
        for participants in (None, [], [self.worker], [self.worker, self.worker],
                             [self.worker, " " + self.worker + " "],
                             [self.director, self.advisor],
                             [self.worker, self.advisor, self.director], self.worker):
            with self.subTest(participants=participants):
                with self.assertRaisesRegex(c.ConversationError, "conversation_invalid"):
                    self.create(kind="direct", participants=participants)

    def test_direct_participants_are_normalized_then_validated(self):
        validated = []
        def validate(actor):
            validated.append(actor)
            return actor in self.actors
        record = self.create(kind="direct", participants=[" " + self.worker + " ", self.advisor],
                             validate_participant=validate)["conversation"]
        self.assertEqual(validated, record["participants"])

    def test_direct_cannot_silently_accept_unknown_or_unvalidated_participants(self):
        for participants, callback in (([self.worker, self.advisor], None),
                                       ([self.worker, "elsewhere.worker.codex"], lambda actor: actor in self.actors),
                                       ([self.worker, self.advisor], lambda actor: actor != self.worker)):
            with self.subTest(participants=participants):
                with self.assertRaisesRegex(c.ConversationError, "conversation_invalid"):
                    self.create(kind="direct", participants=participants, validate_participant=callback)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)

    def test_direct_retries_still_require_current_registration(self):
        self.direct()
        with self.assertRaisesRegex(c.ConversationError, "participant is not registered"):
            self.create(kind="direct", participants=[self.worker, self.advisor],
                        validate_participant=lambda actor: actor != self.advisor)

    def test_direct_role_settings_cannot_create_an_override(self):
        with self.assertRaisesRegex(c.ConversationError, "direct access is determined only by participants"):
            self.direct(allowed_roles=["director", "human"])
        record = self.direct(allowed_roles=[])
        with self.assertRaisesRegex(c.ConversationError, "direct access is determined only by participants"):
            self.update(record, allowed_roles=["human"])

    def test_group_policy_updates_revoke_access_immediately(self):
        record = self.group()
        self.assertTrue(self.access(record, self.advisor))
        updated = self.update(record, allowed_roles=["worker"])
        self.assertEqual(updated["version"], 2)
        self.assertFalse(self.access(record, self.advisor))
        self.assertNotIn(record["conversation_id"], self.listed_ids(self.advisor))
        with self.assertRaisesRegex(c.ConversationError, "conversation_not_found"):
            self.get(record, self.advisor)
        self.assertTrue(self.access(record, self.worker))

    def test_only_creator_human_or_director_can_manage_group_metadata(self):
        record = self.group(allowed_roles=["worker"])
        for actor in (self.advisor, "sample.worker.other"):
            with self.assertRaisesRegex(c.ConversationError, "conversation_forbidden"):
                self.update(record, actor=actor, usage_guidance="Denied")
        for actor in (self.worker, self.human, self.director):
            record = self.update(record, actor=actor, usage_guidance="Managed by " + actor)
            self.assertEqual(record["updated_by"], actor)
        self.assertFalse(self.access(record, self.human))
        self.assertFalse(self.access(record, self.director))

    def test_creator_management_does_not_bypass_its_own_role_exclusion(self):
        record = self.group(allowed_roles=["advisor"])
        self.assertFalse(self.access(record, self.worker))
        record = self.update(record, name="Renamed")
        self.assertFalse(self.access(record, self.worker))
        self.assertEqual(record["name"], "Renamed")

    def test_main_metadata_is_only_human_or_director_managed(self):
        main = c.get_raw(self.conn, self.project)
        for actor in (self.worker, self.advisor):
            with self.assertRaisesRegex(c.ConversationError, "conversation_forbidden"):
                self.update(main, actor=actor, usage_guidance="Unauthorized")
        edited = self.update(main, actor=self.director, usage_guidance="Project-wide work")
        self.assertEqual(edited["version"], 1)
        self.assertEqual(edited["allowed_roles"], list(c.ALL_ROLES))
        self.assertEqual(self.update(edited, actor=self.human, purpose="New purpose")["version"], 2)
        self.assertEqual(len(self.listed_ids(self.worker)), 1)

    def test_main_role_policy_cannot_hide_legacy_history(self):
        main = c.get_raw(self.conn, self.project)
        with self.assertRaisesRegex(c.ConversationError, "main room must remain accessible to all roles"):
            self.update(main, actor=self.human, allowed_roles=["human"])
        updated = self.update(main, actor=self.human, allowed_roles=list(reversed(c.ALL_ROLES)))
        self.assertEqual(updated["allowed_roles"], list(c.ALL_ROLES))

    def test_optimistic_update_rejects_stale_and_invalid_versions_without_mutation(self):
        record = self.group()
        updated = self.update(record, name="Winner")
        with self.assertRaises(c.ConversationError) as error:
            self.update(record, name="Stale overwrite")
        self.assertEqual(error.exception.code, "conversation_conflict")
        self.assertEqual(error.exception.status, 409)
        for version in (None, True, -1, "2", 2.0):
            with self.subTest(version=version):
                with self.assertRaisesRegex(c.ConversationError, "conversation_invalid"):
                    self.update(updated, expected_version=version, name="Bad")
        self.assertEqual(self.get(record, self.worker), updated)

    def test_main_first_edit_has_optimistic_version_guard(self):
        first_view = c.get_raw(self.conn, self.project)
        updated = self.update(first_view, actor=self.human, usage_guidance="Winner")
        with self.assertRaisesRegex(c.ConversationError, "conversation_conflict"):
            self.update(first_view, actor=self.director, usage_guidance="Stale")
        self.assertEqual(c.get_raw(self.conn, self.project), updated)

    def test_direct_participants_and_kind_are_immutable(self):
        record = self.direct()
        for update in ({"participants": [self.worker, self.director]}, {"kind": "group"}):
            with self.subTest(update=update):
                with self.assertRaisesRegex(c.ConversationError, "immutable"):
                    self.update(record, **update)
        self.assertEqual(self.get(record, self.worker), record)

    def test_direct_management_never_exposes_metadata_to_outside_privileged_actors(self):
        record = self.direct()
        for actor in (self.director, self.human):
            with self.assertRaises(c.ConversationError) as denied:
                self.update(record, actor=actor, name="Inaccessible")
            with self.assertRaises(c.ConversationError) as absent:
                self.update(dict(record, conversation_id="conv_missing"), actor=actor, name="Missing")
            self.assertEqual(str(denied.exception), str(absent.exception))
            self.assertEqual(denied.exception.status, 404)
        with self.assertRaisesRegex(c.ConversationError, "conversation_forbidden"):
            self.update(record, actor=self.advisor, name="Not the creator")
        self.assertEqual(self.update(record, name="Creator edit")["name"], "Creator edit")

    def test_human_participant_can_manage_direct_metadata(self):
        record = self.direct(other=self.human)
        updated = self.update(record, actor=self.human, usage_guidance="Our coordination")
        self.assertEqual(updated["usage_guidance"], "Our coordination")

    def test_metadata_can_be_cleared_without_changing_access_or_creation(self):
        record = self.group(purpose="Old purpose", usage_guidance="Old instructions")
        updated = self.update(record, purpose="", usage_guidance="")
        self.assertEqual(updated["purpose"], "")
        self.assertEqual(updated["usage_guidance"], "")
        for key in ("created_at", "created_by", "participants", "allowed_roles", "kind", "conversation_id"):
            self.assertEqual(updated[key], record[key])

    def test_malformed_stored_policy_fails_closed(self):
        group = self.group()
        self.conn.execute("UPDATE conversations SET allowed_roles=? WHERE conversation_id=?",
                          ('["worker", "admin"]', group["conversation_id"]))
        self.assertFalse(self.access(group, self.worker))
        self.conn.execute("UPDATE conversations SET allowed_roles=? WHERE conversation_id=?",
                          ('not json', group["conversation_id"]))
        self.assertFalse(self.access(group, self.worker))
        for malformed in ({}, {"kind": "direct", "conversation_id": "conv_bad", "participants": [self.worker]},
                          {"kind": "group", "conversation_id": "main", "allowed_roles": ["worker"]}):
            self.assertFalse(c.can_access_record(malformed, self.worker, "agent", "worker"))

    def test_sqlite_row_factory_is_supported(self):
        self.conn.row_factory = sqlite3.Row
        record = self.group()
        self.assertEqual(self.get(record, self.worker), record)
        self.assertEqual(self.listed_ids(self.worker), ["main", record["conversation_id"]])

    def test_metadata_and_audit_write_roll_back_together(self):
        self.conn.execute("CREATE TABLE test_events (event_type TEXT, payload TEXT)")
        self.conn.execute("BEGIN")
        record = self.group()
        self.update(record, purpose="Uncommitted")
        self.conn.execute("INSERT INTO test_events VALUES (?,?)", (
            "conversation.created", json.dumps({"conversation_id": record["conversation_id"], "version": 1})))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertIsNone(c.get_raw(self.conn, self.project, record["conversation_id"]))
        self.assertEqual(self.conn.execute("SELECT * FROM test_events").fetchall(), [])

    def test_private_payload_is_separate_from_legacy_events_and_detached(self):
        record = self.direct()
        self.conn.execute("CREATE TABLE events (payload TEXT)")
        source = {"body": "Private body", "mentions": [self.worker],
                  "attachments": [{"attachment_id": "file_private"}]}
        result = c.put_message(self.conn, self.project, "ev_private", record["conversation_id"], source)
        source["mentions"].append(self.director)
        result["attachments"][0]["attachment_id"] = "changed"
        stored = c.get_message_payload(self.conn, self.project, "ev_private")
        self.assertEqual(stored["mentions"], [self.worker])
        self.assertEqual(stored["attachments"][0]["attachment_id"], "file_private")
        self.assertEqual(stored["conversation_id"], record["conversation_id"])
        self.assertEqual(self.conn.execute("SELECT * FROM events").fetchall(), [])

    def test_private_payload_duplicate_is_idempotent_and_cannot_overwrite(self):
        record = self.direct()
        first = c.put_message(self.conn, self.project, "ev_one", record["conversation_id"], {"body": "First"})
        self.assertEqual(c.put_message(self.conn, self.project, "ev_one", record["conversation_id"],
                                        {"body": "First"}), first)
        with self.assertRaisesRegex(c.ConversationError, "conversation_conflict"):
            c.put_message(self.conn, self.project, "ev_one", record["conversation_id"], {"body": "Other"})
        other = self.group()
        with self.assertRaisesRegex(c.ConversationError, "conversation_conflict"):
            c.put_message(self.conn, self.project, "ev_one", other["conversation_id"], {"body": "First"})
        self.assertEqual(c.get_message_payload(self.conn, self.project, "ev_one"), first)
        self.assertIsNone(c.get_message_payload(self.conn, "another", "ev_one"))
        self.assertIsNone(c.get_message_payload(self.conn, self.project, "ev_absent"))

    def test_payload_table_never_accepts_main_unknown_or_mismatched_conversation(self):
        record = self.group()
        for conversation_id, payload in ((None, {"body": "Main"}),
                                          ("main", {"body": "Main"}),
                                          ("conv_missing", {"body": "Unknown"}),
                                          (record["conversation_id"], {"conversation_id": "main"})):
            with self.subTest(conversation_id=conversation_id):
                with self.assertRaises(c.ConversationError):
                    c.put_message(self.conn, self.project, "ev_one", conversation_id, payload)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM conversation_messages").fetchone()[0], 0)

    def test_private_payload_json_is_bounded_and_valid(self):
        record = self.group()
        for payload in ([], "body", {"nan": float("nan")}, {"object": object()},
                        {"body": "x" * c.MAX_MESSAGE_BYTES}, {"body": "\ud800"}):
            with self.subTest(kind=type(payload).__name__):
                with self.assertRaisesRegex(c.ConversationError, "conversation_invalid"):
                    c.put_message(self.conn, self.project, "ev_invalid", record["conversation_id"], payload)

    def test_private_payload_and_opaque_ledger_ref_roll_back_together(self):
        record = self.direct()
        self.conn.execute("CREATE TABLE events (event_type TEXT, payload TEXT)")
        self.conn.execute("BEGIN")
        c.put_message(self.conn, self.project, "ev_one", record["conversation_id"], {"body": "Private"})
        self.conn.execute("INSERT INTO events VALUES (?,?)", ("conversation.message", json.dumps({
            "conversation_id": record["conversation_id"], "message_ref": "ev_one"})))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertIsNone(c.get_message_payload(self.conn, self.project, "ev_one"))
        self.assertEqual(self.conn.execute("SELECT * FROM events").fetchall(), [])

    def test_corrupt_payload_is_not_returned_under_another_conversation(self):
        record = self.group()
        c.put_message(self.conn, self.project, "ev_one", record["conversation_id"], {"body": "Private"})
        for payload in ('{"conversation_id":"main","body":"bad"}', '[]', 'not json'):
            self.conn.execute("UPDATE conversation_messages SET payload_json=?", (payload,))
            with self.assertRaisesRegex(c.ConversationError, "conversation_invalid_state"):
                c.get_message_payload(self.conn, self.project, "ev_one")


class ConversationConcurrencyTests(unittest.TestCase):
    """Force the read-before-write races instead of relying on scheduler luck."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="attacca-conversations-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "test.db"
        with sqlite3.connect(str(self.path)) as conn:
            c.ensure_schema(conn)

    def race(self, operation, query_fragment):
        barrier = threading.Barrier(2, timeout=5)
        results, errors = [], []

        class PausedCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchone(self):
                row = self.cursor.fetchone()
                barrier.wait()
                return row

        class Connection:
            paused = False

            def __init__(self, real):
                self.real = real

            def execute(self, query, args=()):
                cursor = self.real.execute(query, args)
                if query.startswith("SELECT") and query_fragment in query and not self.paused:
                    self.paused = True
                    return PausedCursor(cursor)
                return cursor

        def worker():
            conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=5)
            try:
                results.append(operation(Connection(conn)))
            except Exception as error:
                errors.append(error)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "concurrent operation did not finish")
        return results, errors

    def test_simultaneous_direct_creation_returns_one_exact_pair(self):
        results, errors = self.race(lambda conn: c.create_conversation(
            conn, "sample", "sample.worker.codex", "agent", "worker", kind="direct",
            participants=["sample.worker.codex", "sample.director.claude"],
            validate_participant=lambda actor: True), "dm_key=?")
        self.assertEqual(errors, [])
        self.assertEqual(sorted(result["created"] for result in results), [False, True])
        self.assertEqual(results[0]["conversation"], results[1]["conversation"])

    def test_simultaneous_main_first_edit_is_a_version_conflict(self):
        results, errors = self.race(lambda conn: c.update_conversation(
            conn, "sample", "main", "web.alice", "human", None,
            expected_version=0, usage_guidance="Only one winner"), "conversation_id=?")
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], c.ConversationError)
        self.assertEqual(errors[0].code, "conversation_conflict")
        self.assertEqual(results[0]["version"], 1)

    def test_simultaneous_existing_edits_never_overwrite_a_newer_version(self):
        with sqlite3.connect(str(self.path), isolation_level=None) as conn:
            record = c.create_conversation(conn, "sample", "web.alice", "human", None,
                                            name="Group")["conversation"]
        results, errors = self.race(lambda conn: c.update_conversation(
            conn, "sample", record["conversation_id"], "web.alice", "human", None,
            expected_version=1, usage_guidance="Only one winner"), "conversation_id=?")
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], c.ConversationError)
        self.assertEqual(errors[0].code, "conversation_conflict")
        self.assertEqual(results[0]["version"], 2)


if __name__ == "__main__":
    unittest.main()
