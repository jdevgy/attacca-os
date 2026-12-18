"""Bounded large-history sync and mixed-version recovery on isolated HTTP."""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import offline_sync as offline
import sync_client
import sync_protocol as protocol

try:
    from tests.test_sync_http import (
        SyncHttpFixture, attacca, protocol as server_protocol)
except ModuleNotFoundError:
    from test_sync_http import SyncHttpFixture, attacca, protocol as server_protocol


def json_value_count(value):
    """Count JSON values, including containers, without protocol helpers."""
    if isinstance(value, dict):
        return 1 + sum(json_value_count(child) for child in value.values())
    if isinstance(value, list):
        return 1 + sum(json_value_count(child) for child in value)
    return 1


def sample_scope():
    return {
        "server_id": "srv_scale", "project_id": "proj",
        "principal_id": "owner1", "actor_id": "proj.director.codex",
        "actor_type": "agent", "role": "director",
    }


class JsonScaleLimitsTest(unittest.TestCase):
    def test_large_projection_still_rejects_secrets_and_cross_project_rows(self):
        projection = {"room_messages": [
            {"seq": index + 1, "body": "scale", "project_id": "proj"}
            for index in range(62_501)]}
        self.assertGreater(json_value_count(projection), 250_000)
        checked = protocol.validate_identity_projection(
            projection, sample_scope(), partial=True)
        self.assertEqual(checked, projection)
        projection["room_messages"][-1]["credentials"] = "forbidden"
        with self.assertRaises(protocol.SyncProtocolError) as raised:
            protocol.validate_identity_projection(
                projection, sample_scope(), partial=True)
        self.assertEqual(raised.exception.code, "secret_in_projection")
        del projection["room_messages"][-1]["credentials"]
        projection["room_messages"][-1]["project_id"] = "other"
        with self.assertRaises(protocol.SyncProtocolError) as raised:
            protocol.validate_identity_projection(
                projection, sample_scope(), partial=True)
        self.assertEqual(raised.exception.code, "cross_project_projection")

    def test_read_budget_is_finite_and_explicit_overrides_cannot_disable_it(self):
        self.assertEqual(protocol.MAX_JSON_ITEMS, 4_000_000)
        self.assertEqual(protocol.MAX_WRITE_JSON_ITEMS, 250_000)
        # Containers count too: this has exactly one value over the ceiling.
        many = [None] * protocol.MAX_JSON_ITEMS
        with self.assertRaises(protocol.SyncProtocolError) as raised:
            protocol.canonical_json_bytes(
                many, max_items=protocol.MAX_JSON_ITEMS * 2)
        self.assertEqual(raised.exception.code, "json_too_many_items")
        for invalid in (0, -1, True, float("inf")):
            with self.subTest(limit=invalid), self.assertRaises(ValueError):
                protocol.canonical_json_bytes({}, max_items=invalid)

    def test_read_capacity_preserves_depth_cycles_numbers_and_byte_limits(self):
        bulk = [0] * protocol.MAX_WRITE_JSON_ITEMS
        self.assertLess(len(protocol.canonical_json_bytes(bulk)),
                        protocol.MAX_SNAPSHOT_BYTES)
        cyclic = []
        cyclic.append(cyclic)
        deep = None
        for _ in range(protocol.MAX_JSON_DEPTH + 1):
            deep = [deep]
        for bad, code in ((cyclic, "cyclic_json"),
                          (deep, "json_too_deep"),
                          (float("nan"), "invalid_number"),
                          (float("inf"), "invalid_number"),
                          ({0: "bad"}, "non_string_key")):
            with self.subTest(code=code):
                with self.assertRaises(protocol.SyncProtocolError) as raised:
                    protocol.canonical_json_bytes({"bulk": bulk, "tail": bad})
                self.assertEqual(raised.exception.code, code)
        with self.assertRaises(protocol.EnvelopeTooLarge) as raised:
            protocol.canonical_json_bytes(bulk, max_bytes=256)
        self.assertEqual(raised.exception.code, "envelope_too_large")
        with self.assertRaises(protocol.EnvelopeTooLarge) as raised:
            protocol.canonical_json_bytes("x" * (protocol.MAX_STRING_BYTES + 1))
        self.assertEqual(raised.exception.code, "string_too_large")

    def test_push_and_receipt_complexity_keep_the_original_limit(self):
        scope = sample_scope()
        cursor = protocol.make_cursor(0, protocol.GENESIS_HASH, 0)
        visibility = protocol.visibility_fingerprint(scope, {})
        mutations = [protocol.make_client_mutation(
            scope, "cm_scale_%08d" % index, "client_scale", "device_scale",
            index + 1, "note.append", {"values": [0] * 100_000}, cursor)
            for index in range(3)]
        # Each mutation remains within 256 KiB and the batch within 4 MiB,
        # but the aggregate write guard must still reject >250,000 values.
        self.assertLess(len(protocol.canonical_json_bytes(mutations)),
                        protocol.MAX_PUSH_BYTES)
        with self.assertRaises(protocol.SyncProtocolError) as raised:
            protocol.make_push_request(
                scope, visibility, "client_scale", "device_scale", mutations)
        self.assertEqual(raised.exception.code, "json_too_many_items")
        with self.assertRaises(protocol.SyncProtocolError) as raised:
            protocol.make_live_receipt(
                scope, "cm_scale_receipt", "room.send", "sha256:" + "a" * 64,
                result={"values": [0] * protocol.MAX_WRITE_JSON_ITEMS})
        self.assertEqual(raised.exception.code, "json_too_many_items")
        with self.assertRaises(protocol.EnvelopeTooLarge) as raised:
            protocol.make_client_mutation(
                scope, "cm_scale_bytes", "client_scale", "device_scale", 1,
                "note.append", {"body": "x" * protocol.MAX_MUTATION_BYTES},
                cursor)
        self.assertEqual(raised.exception.code, "envelope_too_large")

    def test_oversized_read_validation_retains_the_client_protocol_code(self):
        class Transport:
            def request(self, *args, **kwargs):
                return sync_client.JsonHttpResponse(
                    200, {"content-type": "application/json"},
                    json.dumps([0] * 32).encode("utf-8"))

        client = sync_client.AuthenticatedSyncHttpClient(
            "https://example.test", "proj", sample_scope(), None,
            "client_scale", "device_scale", lambda: "test-token",
            transport=Transport())
        with mock.patch.object(protocol, "MAX_JSON_ITEMS", 32):
            with self.assertRaises(sync_client.SyncResponseError) as raised:
                client.fetch_snapshot()
        self.assertEqual(raised.exception.protocol_code, "json_too_many_items")
        self.assertNotIsInstance(raised.exception,
                                 sync_client.SyncAuthenticationError)


class LargeWorkspaceHttpSyncTest(unittest.TestCase):
    def test_large_workspace_upgrades_without_resetting_mirror_or_cursor(self):
        started = time.monotonic()
        fx = SyncHttpFixture()
        self.addCleanup(fx.close)
        status, legacy_snapshot, _ = fx.snapshot()
        self.assertEqual(status, 200)
        with mock.patch.object(protocol, "MAX_JSON_ITEMS", 250_000):
            self.assertEqual(protocol.validate_snapshot(legacy_snapshot),
                             legacy_snapshot)
        self.assertEqual(legacy_snapshot["schema_version"], 1)
        client = sync_client.AuthenticatedSyncHttpClient(
            fx.base, "proj", legacy_snapshot["scope"], None,
            "client_scale", "device_scale", lambda: fx.director_token,
            read_timeout_seconds=60)
        # An old-limit host and a current client share the unchanged wire
        # contract while the workspace is small. Preserve its real mirror.
        with mock.patch.object(server_protocol, "MAX_JSON_ITEMS", 250_000):
            before = client.fetch_snapshot()
            engine = offline.OfflineProjectSync(
                Path(fx.temp.name) / "scale-cache", fx.base, before["scope"],
                "client_scale", "device_scale", visibility_fingerprint=None)
            engine.install_snapshot(before)
        fingerprint = engine.visibility_fingerprint
        storage_path = engine.directory

        conn = attacca.connect(fx.db)
        try:
            attacca.set_current_owner("owner1")
            # Real hashed event rows with normal room attribution. Only the
            # disposable fixture database is written; no live host/config.
            with attacca.write_tx(conn):
                rooms = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE project_id='proj'"
                    " AND event_type='room.message'").fetchone()[0]
                for index in range(5290 - rooms):
                    attacca.append_event(
                        conn, "proj", "proj.director.codex", "agent",
                        "room.message", {"body": "scale message %d" % index,
                                         "msg_type": "chat", "mirrored_to": [],
                                         "mentions": ["proj.director.codex",
                                                      "proj.worker.cline"]},
                        in_tx=True)
                count = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE project_id='proj'"
                ).fetchone()[0]
                for index in range(7470 - count):
                    attacca.append_event(
                        conn, "proj", "proj.director.codex", "agent",
                        "note.scale", {"body": "scale note %d" % index},
                        in_tx=True)
        finally:
            conn.close()

        # Reproduce the actual old server 400, rather than mocking a client
        # error. This is a reachable-host limit, never an auth/outage reset.
        with mock.patch.object(server_protocol, "MAX_JSON_ITEMS", 250_000):
            for read in (client.fetch_snapshot, lambda: client.pull(
                    cursor=before["cursor"],
                    visibility_fingerprint=fingerprint,
                    limit=protocol.MAX_PULL_RECORDS)):
                with self.assertRaises(sync_client.SyncResponseError) as raised:
                    read()
                self.assertEqual(raised.exception.http_status, 400)
                self.assertEqual(raised.exception.protocol_code,
                                 "json_too_many_items")
                self.assertIn("server and installed plugin", str(raised.exception))
            self.assertEqual(engine.local_snapshot(), before)

        snapshot = client.fetch_snapshot()
        self.assertEqual(len(snapshot["records"]), 7470)
        self.assertEqual(len(snapshot["projection"]["room_messages"]), 5290)
        values = json_value_count(snapshot)
        size = len(protocol.canonical_json_bytes(snapshot))
        self.assertGreater(values, 250_000)
        self.assertLess(size, protocol.MAX_SNAPSHOT_BYTES)
        projection_values = json_value_count(snapshot["projection"])
        pull = client.pull(
            cursor=before["cursor"], visibility_fingerprint=fingerprint,
            limit=protocol.MAX_PULL_RECORDS)
        pull_values = json_value_count(pull)
        self.assertGreater(pull_values, 250_000)
        self.assertLess(len(protocol.canonical_json_bytes(pull)),
                        protocol.MAX_PULL_BYTES)

        # An old client still cannot ingest a large read until it upgrades;
        # the bytes, digests and scope stay identical across that upgrade.
        with self.assertRaises(protocol.SyncProtocolError) as raised:
            protocol.canonical_json_bytes(snapshot, max_items=250_000)
        self.assertEqual(raised.exception.code, "json_too_many_items")
        self.assertEqual(snapshot["schema_version"], before["schema_version"])
        self.assertEqual(snapshot["scope"], before["scope"])
        self.assertEqual(snapshot["visibility_fingerprint"], fingerprint)

        # Recover by normal incremental pulls from the existing cursor,
        # including canonical copies, merge validation and durable mirror IO.
        with mock.patch.object(client, "fetch_snapshot", wraps=client.fetch_snapshot) \
                as fetch_snapshot:
            report = engine.synchronize(client)
        self.assertEqual(report["status"], "online", report)
        self.assertIsNone(report["error"])
        fetch_snapshot.assert_not_called()
        self.assertEqual(engine.directory, storage_path)
        self.assertEqual(engine.visibility_fingerprint, fingerprint)
        self.assertEqual(engine.status()["mirror_cursor"], snapshot["cursor"])
        self.assertEqual(engine.local_projection(), snapshot["projection"])
        self.assertEqual(engine.local_projection()["inbox_cursor"],
                         before["projection"]["inbox_cursor"])
        self.assertFalse(engine.status()["mirror_stale"])
        print("MEASURED sync scale: %d snapshot values (%d projection), "
              "%d pull values, %d snapshot bytes, %.2fs"
              % (values, projection_values, pull_values, size,
                 time.monotonic() - started))


if __name__ == "__main__":
    unittest.main()
