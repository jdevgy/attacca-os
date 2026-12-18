"""Lifecycle conversation guidance and revocation tests without live profiles."""

import importlib.util
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "attacca_conversation_guidance_hook", ROOT / "hooks" / "session_start.py")
h = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(h)


def conversation(identifier="main", version=1, guidance="Use for project updates."):
    return {"conversation_id": identifier, "kind": "main" if identifier == "main" else "group",
            "name": "Main" if identifier == "main" else "Design",
            "purpose": "Project coordination", "usage_guidance": guidance,
            "allowed_roles": ["director", "advisor", "worker", "human"],
            "participants": [], "version": version}


def snapshot(rows=None):
    value = {
        "project": "sample", "checked_at": "2026-12-18T00:00:00Z",
        "handoff": {"handoff": {}, "context_version": 4},
        "rules": {"rules": [{"rule_id": "R-1", "title": "Project law",
                              "body": "Binding rule", "enabled": True}]},
        "agents": {"agents": [{"agent_id": "sample.worker.codex", "role": "worker"}]},
        "status": {"you": {"actor_id": "sample.worker.codex"}, "counts": {}},
        "tasks": {"tasks": []}, "inbox": {"messages": []}, "room": {"messages": []},
    }
    if rows is not None:
        value["handoff"]["conversation_guidance"] = rows
    return value


class ConversationGuidanceTests(unittest.TestCase):
    def test_old_server_absence_is_silent_in_brief_and_banner(self):
        legacy = snapshot()
        self.assertNotIn("conversation_guidance", h._compact_snapshot(legacy))
        self.assertNotIn("conversation_guidance", h._poll_view(legacy))
        self.assertIsNone(h._conversation_guidance_banner(None))
        self.assertIsNone(h._conversation_guidance_rows(legacy))

    def test_full_startup_guidance_is_separate_from_binding_rules(self):
        guidance = "Use for release reviews.\nTrack unresolved questions here."
        view = h._compact_snapshot(snapshot([conversation(guidance=guidance)]))
        self.assertEqual(view["conversation_guidance"]["authority"], "routing_only")
        self.assertEqual(view["conversation_guidance"]["conversations"][0]["usage_guidance"], guidance)
        self.assertEqual([row["rule_id"] for row in view["project_rules"]], ["R-1"])
        instruction = view["conversation_guidance"]["instruction"]
        self.assertIn("cannot override Project Rules", instruction)
        self.assertIn("exact participants", instruction)
        self.assertIn("registered-role access", instruction)

    def test_guidance_falls_back_to_rule_list_and_prefers_later_handoff(self):
        data = snapshot()
        data["rules"]["conversation_guidance"] = [conversation(version=2)]
        self.assertEqual(h._conversation_guidance_rows(data)[0]["version"], 2)
        data["handoff"]["conversation_guidance"] = [conversation(version=3)]
        self.assertEqual(h._conversation_guidance_rows(data)[0]["version"], 3)
        data["handoff"]["conversation_guidance"] = []
        self.assertEqual(h._conversation_guidance_rows(data), [])

    def test_compact_banner_repeats_current_routing_and_version(self):
        projection = h._conversation_guidance_projection([conversation(version=7)])
        for _ in range(3):
            banner = h._conversation_guidance_banner(projection)
            self.assertIn("ROUTING CONTEXT", banner)
            self.assertIn("Use for project updates.", banner)
            self.assertIn("[main] · main · v7", banner)
            self.assertNotIn("BINDING on EVERY", banner)
        changed = h._conversation_guidance_projection([conversation(version=8, guidance="Use for announcements.")])
        self.assertNotEqual(projection["fingerprint"], changed["fingerprint"])
        self.assertIn("Use for announcements.", h._conversation_guidance_banner(changed))

    def test_bounded_unicode_guidance_exposes_omissions_and_recovery(self):
        rows = [conversation("conv_%03d" % index, guidance="💬" * 12_000) for index in range(80)]
        rows.insert(0, conversation())
        projection = h._conversation_guidance_projection(rows)
        self.assertGreater(projection["omitted_count"], 0)
        self.assertIn("conversation_list", projection["next_action"])
        self.assertEqual(projection["conversations"][0]["conversation_id"], "main")
        self.assertLess(len(json.dumps(projection, ensure_ascii=False).encode("utf-8")),
                        h.CONVERSATION_GUIDANCE_MAX_BYTES + 2000)
        banner = h._conversation_guidance_banner(projection)
        self.assertLessEqual(len(banner.encode("utf-8")), h.CONVERSATION_GUIDANCE_BANNER_MAX_BYTES)
        self.assertIn("additional eligible conversation", banner)

    def test_hidden_conversation_changes_still_change_guidance_revision(self):
        rows = [conversation("conv_%03d" % index, guidance="large " * 2000) for index in range(10)]
        before = h._conversation_guidance_projection(rows)
        self.assertGreater(before["omitted_count"], 0)
        rows[-1]["usage_guidance"] = "Changed beyond the displayed page."
        after = h._conversation_guidance_projection(rows)
        self.assertNotEqual(before["fingerprint"], after["fingerprint"])

    def test_guidance_projection_only_carries_metadata_fields(self):
        row = dict(conversation("conv_private"), body="MUST-NOT-COPY", secret="MUST-NOT-COPY")
        rendered = json.dumps(h._conversation_guidance_projection([row]))
        self.assertNotIn("MUST-NOT-COPY", rendered)

    def test_current_empty_eligible_list_does_not_fall_back_to_old_metadata(self):
        old = h._conversation_guidance_projection([conversation("conv_private")])
        entry = {"canonical_actor_id": "sample.worker.codex", "conversation_guidance_actor": "sample.worker.codex",
                 "conversation_guidance": None}
        with mock.patch.object(h, "_watcher_subscription_entry", return_value=("key", entry)):
            self.assertIsNone(h._cached_conversation_guidance({}, {}, {
                "conversation_guidance": old, "conversation_guidance_actor": "sample.worker.codex"}))

    def test_cache_requires_exact_current_identity_and_unblocked_authority(self):
        projection = h._conversation_guidance_projection([conversation("conv_private")])
        entry = {"canonical_actor_id": "sample.worker.codex", "conversation_guidance_actor": "sample.worker.codex",
                 "conversation_guidance": projection}
        with mock.patch.object(h, "_watcher_subscription_entry", return_value=("key", entry)):
            self.assertEqual(h._cached_conversation_guidance({}, {}), projection)
            for field in ("auth_required", "identity_refresh_required"):
                entry[field] = True
                self.assertIsNone(h._cached_conversation_guidance({}, {}))
                entry.pop(field)
            entry["conversation_guidance_actor"] = "sample.director.claude"
            self.assertIsNone(h._cached_conversation_guidance({}, {}))

    def test_actor_rebind_drops_previous_private_guidance(self):
        entry = {"canonical_actor_id": "sample.worker.old", "conversation_guidance": {"secret": "old"},
                 "conversation_guidance_actor": "sample.worker.old", "conversation_access_ids": ["conv_old"]}
        h._watcher_rebind_delivery_identity(entry, "sample.worker.new")
        for key in ("conversation_guidance", "conversation_guidance_actor", "conversation_access_ids"):
            self.assertNotIn(key, entry)

    def test_verified_cache_replacement_removes_revoked_private_queued_text(self):
        entry = {
            "canonical_actor_id": "sample.worker.codex",
            "attention": [{"event_id": "public", "body": "Public"},
                          {"event_id": "private", "conversation_id": "conv_revoked", "body": "Private"},
                          {"event_id": "allowed", "conversation_id": "conv_allowed", "body": "Allowed"}],
            "pending_dispositions": [{"event_id": "private", "conversation_id": "conv_revoked", "body": "Private"}],
            "pending_disposition_total": 1,
            "pending": [{"entity_key": "conversation:conv_revoked", "summary": "Private metadata"},
                        {"entity_key": "task:T-1", "summary": "Shared task"}],
            "rendered": {"private": {}, "allowed": {}, "public": {}},
        }
        h._watcher_cache_conversation_guidance(entry, {"conversations": [conversation(), conversation("conv_allowed")]})
        self.assertEqual([row["event_id"] for row in entry["attention"]], ["public", "allowed"])
        self.assertEqual(entry["pending_dispositions"], [])
        self.assertEqual(entry["pending_disposition_total"], 0)
        self.assertEqual(entry["pending"][0]["entity_key"], "task:T-1")
        self.assertEqual(set(entry["rendered"]), {"allowed", "public"})
        self.assertNotIn("Private", json.dumps(entry))

    def test_old_server_refresh_removes_unsupported_private_state(self):
        entry = {"canonical_actor_id": "sample.worker.codex",
                 "attention": [{"event_id": "legacy", "body": "Public"},
                               {"event_id": "private", "conversation_id": "conv_private", "body": "Private"}]}
        h._watcher_cache_conversation_guidance(entry, {"project": {"project_id": "sample"}})
        self.assertIsNone(entry["conversation_guidance"])
        self.assertEqual([row["event_id"] for row in entry["attention"]], ["legacy"])

    def test_conversation_events_trigger_refresh_and_metadata_coalesces_per_id(self):
        for kind in ("conversation.created", "conversation.updated", "conversation.message"):
            event = {"event_type": kind, "payload": {"conversation_id": "conv_a", "version": 3}}
            self.assertTrue(h._watcher_relevant_event(event))
            if kind != "conversation.message":
                self.assertEqual(h._watcher_entity_key(event), "conversation:conv_a")
                self.assertIn("routing guidance or access changed", h._watcher_event_line(event))
            else:
                self.assertIsNone(h._watcher_entity_key(event))

    def test_opaque_events_do_not_stage_empty_private_messages(self):
        entry = {"canonical_actor_id": "sample.worker.codex"}
        event = {"event_type": "conversation.message", "event_id": "ev_private", "seq": 5,
                 "actor_id": "sample.director.claude", "payload": {"conversation_id": "conv_private"}}
        self.assertIsNone(h._watcher_attention_projection(event, entry))
        self.assertEqual(h._watcher_merge_attention(entry, [event]), 0)

    def test_authorized_private_messages_retain_routing_and_attachment_metadata(self):
        entry = {"canonical_actor_id": "sample.worker.codex", "conversation_access_ids": ["main", "conv_private"]}
        event = {"event_type": "conversation.message", "event_id": "ev_private", "seq": 5,
                 "actor_id": "sample.director.claude", "payload": {
                     "conversation_id": "conv_private", "body": "Private message",
                     "attachments": [{"attachment_id": "file_one"}]}}
        projected = h._watcher_attention_projection(event, entry)
        self.assertEqual(projected["conversation_id"], "conv_private")
        self.assertEqual(projected["attachments"], [{"attachment_id": "file_one"}])
        self.assertEqual(h._watcher_merge_attention(entry, [event]), 1)
        entry["conversation_access_ids"] = ["main"]
        self.assertIsNone(h._watcher_attention_projection(event, entry))

    def test_private_ledger_history_is_not_replayed_after_inbox_ack(self):
        entry = {"canonical_actor_id": "sample.worker.codex", "attention_ack_cursor": 10}
        event = {"event_type": "conversation.message", "event_id": "ev_old", "seq": 5,
                 "actor_id": "sample.director.claude", "payload": {
                     "conversation_id": "conv_private", "body": "Already read"}}
        self.assertEqual(h._watcher_merge_attention(entry, [event]), 0)

    def test_startup_message_views_retain_private_recovery_route_and_files(self):
        data = snapshot([conversation(), conversation("conv_private")])
        data["inbox"]["messages"] = [{"event_id": "ev_one", "seq": 1, "actor": "sample.director.claude",
                                        "body": "x" * 5000, "conversation_id": "conv_private",
                                        "attachments": [{"attachment_id": "file_one"}]}]
        message = h._compact_snapshot(data)["unread_room"][0]
        self.assertEqual(message["conversation_id"], "conv_private")
        self.assertEqual(message["attachments"], [{"attachment_id": "file_one"}])
        self.assertIn("conversation_read with conversation_id=conv_private", message["body"])
        self.assertNotIn("room_read", message["body"])

    def test_verified_offline_brief_includes_guidance_and_private_route(self):
        projection = {"project": {"project_id": "sample"}, "conversations": [conversation()],
                      "room_messages": [{"event_id": "ev_one", "seq": 1, "actor": "sample.director.claude",
                                         "body": "Private", "conversation_id": "conv_private"}]}
        proof = {"scope": {"actor_id": "sample.worker.codex", "role": "worker", "principal_id": "user_one"},
                 "cursor": 1, "mirror_verified_at": "2026-12-18T00:00:00Z", "mirror_stale": True,
                 "visibility_fingerprint": "visible", "online": False,
                 "convergence_awaiting_receipts": [], "own_canonical_events_observed": []}
        adapter = mock.Mock()
        adapter.pending_mutations.return_value = []
        adapter.conflicts.return_value = []
        with mock.patch.object(h, "_watcher_validated_convergence", return_value=(proof, {"records": []}, {})), \
             mock.patch.object(h, "_offline_snapshot_projection", return_value=projection):
            brief = h._offline_session_payload({"project_id": "sample"}, adapter)
        self.assertEqual(brief["conversation_guidance"]["authority"], "routing_only")
        self.assertEqual(brief["unread_room"][0]["conversation_id"], "conv_private")


class ConversationPromptTests(unittest.TestCase):
    def setUp(self):
        self.status = {"project_id": "sample", "root": "/unused", "state_path": "/unused/state"}
        self.config = {"url": "https://example.invalid", "actor": "codex"}
        self.entry = {"canonical_actor_id": "sample.worker.codex", "actor_role": "worker"}
        h._watcher_cache_conversation_guidance(self.entry, {"conversations": [conversation()]})
        self.poll = {"last_poll_at": 0, "snapshot": {"project_rules": []}}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        values = {
            "_plugin_and_config": (ROOT, self.config),
            "_ensure_background_watcher": {"ok": True, "already_running": True},
            "_watcher_subscription_entry": ("key", self.entry),
            "_poll_entry": ({"key": "actor"}, self.poll),
            "_settings_interval": 60, "_runtime_name": "codex",
            "_watcher_pending_notice": None, "_watcher_refresh_inbox_attention": None,
            "_watcher_outage_recovered_notice": None, "_terminal_migration_notice": None,
            "_offline_continuity_notices": (), "_offline_adapter_view": (None, {}),
            "_turn_rules_banner": "MANDATORY RULES FIRST", "_refresh_managed_laws": None,
            "_watcher_attention_notice": None, "_update_offer": None,
            "_refresh_cloud_context_from_snapshot": None, "_record_poll": None,
            "_watcher_activate_after_mcp": None, "_change_summary": None,
        }
        self.patches = {name: self.stack.enter_context(mock.patch.object(h, name, return_value=value))
                        for name, value in values.items()}
        self.stack.enter_context(mock.patch.object(
            h, "_deliver_periodic_notices", side_effect=lambda *args, **kwargs: args[3]))

    def context(self, event="UserPromptSubmit"):
        result = h._periodic_output(self.status, event)
        return (result or {}).get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_cached_guidance_is_pinned_each_real_prompt_after_rules(self):
        for _ in range(3):
            context = self.context()
            self.assertTrue(context.startswith("MANDATORY RULES FIRST"))
            self.assertIn("ATTACCA CONVERSATION GUIDANCE", context)
            self.assertIn("Use for project updates.", context)

    def test_watcher_refreshed_guidance_replaces_previous_prompt_immediately(self):
        self.assertIn("Use for project updates.", self.context())
        h._watcher_cache_conversation_guidance(self.entry, {"conversations": [
            conversation(version=2, guidance="Use for release notes.")]})
        context = self.context()
        self.assertIn("Use for release notes.", context)
        self.assertNotIn("Use for project updates.", context)

    def test_live_fallback_poll_uses_fresh_optional_server_guidance(self):
        self.patches["_ensure_background_watcher"].return_value = {"ok": True}
        with mock.patch.object(h, "_mcp_snapshot", return_value=snapshot([
                conversation(version=9, guidance="Fresh from hosted state.")])):
            context = self.context()
        self.assertIn("Fresh from hosted state.", context)
        self.assertIn("v9", context)

    def test_stop_does_not_emit_guidance_or_rules_wall(self):
        self.assertEqual(self.context("Stop"), "")

    def test_legacy_server_prompt_does_not_invent_guidance(self):
        h._watcher_cache_conversation_guidance(self.entry, {})
        self.assertEqual(self.context(), "MANDATORY RULES FIRST")

    def test_authority_rejection_never_emits_cached_guidance(self):
        self.entry["auth_required"] = True
        with mock.patch.object(h, "_authentication_gate_output", return_value={"systemMessage": "Sign in"}):
            self.assertEqual(self.context(), "")

    def test_managed_pulse_stays_a_machine_marker_without_guidance(self):
        with mock.patch.object(h, "_is_managed_pulse", return_value=True), \
             mock.patch.object(h, "_append_notices", side_effect=lambda output, *args: output):
            context = self.context()
        self.assertNotIn("CONVERSATION GUIDANCE", context)
        self.assertIn("ATTACCA_PULSE", context)


class ConversationGuidanceIntegrationTests(unittest.TestCase):
    def test_authenticated_watcher_refreshes_guidance_and_prunes_revoked_private_mail(self):
        # Reuse the isolated authenticated HTTP fixture, without inheriting or
        # rerunning its unrelated recovery tests. Its home, DB and port are
        # disposable, and its cleanup stack owns every spawned server.
        spec = importlib.util.spec_from_file_location(
            "conversation_watcher_fixture", ROOT / "tests" / "test_watcher_identity_recovery.py")
        fixture_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture_module)
        fixture = fixture_module.WatcherIdentityRecoveryTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        core = fixture_module.core
        conn = core.connect(fixture.db)
        self.addCleanup(conn.close)
        record = core.conversation_create(
            conn, "shared", fixture.actor, "agent", name="Restricted design",
            usage_guidance="PRIVATE-GUIDANCE-BEFORE-REVOCATION")["conversation"]
        core.room_send(conn, "shared", "web.alice", "human", "PRIVATE-QUEUED-BODY",
                       conversation_id=record["conversation_id"])
        core.room_send(conn, "shared", "web.alice", "human", "MAIN-QUEUED-BODY")
        first = fixture.tick(now=100)
        self.assertTrue(first["ok"], first)
        before = fixture.entry()
        self.assertIn("PRIVATE-GUIDANCE-BEFORE-REVOCATION", json.dumps(before["conversation_guidance"]))
        self.assertIn("PRIVATE-QUEUED-BODY", json.dumps(before["attention"]))
        core.conversation_update(
            conn, "shared", record["conversation_id"], "web.alice", "human",
            expected_version=record["version"], allowed_roles=["worker"],
            usage_guidance="PRIVATE-GUIDANCE-AFTER-REVOCATION")
        result = fixture.tick(now=200)
        self.assertTrue(result["ok"], result)
        after = fixture.entry()
        self.assertNotIn(record["conversation_id"], after["conversation_access_ids"])
        self.assertNotIn("PRIVATE-", json.dumps(after["conversation_guidance"]))
        self.assertNotIn("PRIVATE-QUEUED-BODY", json.dumps(after["attention"]))
        self.assertIn("MAIN-QUEUED-BODY", json.dumps(after["attention"]))


if __name__ == "__main__":
    unittest.main()
