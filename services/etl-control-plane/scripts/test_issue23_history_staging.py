import json
import tempfile
import unittest
from pathlib import Path

from verify_issue23_managed_l2 import stage_history_handoff


class HistoryHandoffStagingTests(unittest.TestCase):
    def test_rejects_parent_manifest_mismatch_without_copying(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "parent"
            handoff = root / "handoff"
            parent.mkdir()
            handoff.mkdir()
            (parent / "manifest.json").write_text("{}", encoding="utf-8")
            (handoff / "history-deployment.json").write_text(json.dumps({
                "format": "history-worker-deployment/v1",
                "parent_manifest_sha256": "0" * 64,
                "resources": {"target": {}}
            }), encoding="utf-8")
            for name in ("history-network-receipt.json", "history-witness.json"):
                (handoff / name).write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "history_handoff_parent_manifest_mismatch"):
                stage_history_handoff(parent, handoff, "target")
            self.assertFalse((parent / "history-deployment.json").exists())

    def test_rejects_secret_bearing_handoff_without_copying(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "parent"
            handoff = root / "handoff"
            parent.mkdir()
            handoff.mkdir()
            (parent / "manifest.json").write_text("{}", encoding="utf-8")
            (handoff / "history-deployment.json").write_text(json.dumps({
                "format": "history-worker-deployment/v1",
                "parent_manifest_sha256": "x",
                "resources": {"target": {}},
                "api_key": "never copy this"
            }), encoding="utf-8")
            for name in ("history-network-receipt.json", "history-witness.json"):
                (handoff / name).write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "history_handoff_secret_field_forbidden"):
                stage_history_handoff(parent, handoff, "target")
            self.assertFalse((parent / "history-deployment.json").exists())

    def test_stages_only_valid_bound_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "parent"
            handoff = root / "handoff"
            destination = root / "private-worker"
            parent.mkdir()
            handoff.mkdir()
            parent_manifest = b'{"runtime":"owned"}'
            # Product binds parsed canonical JSON, independent of formatting on disk.
            (parent / "manifest.json").write_text('  { "runtime": "owned" }\n', encoding="utf-8")
            entry = {
                "resource_fingerprint": "resource-fp",
                "writer_resource_fingerprint": "writer-fp",
                "physical_cluster_id": "cluster-1",
                "database": "etl_agent_l2",
                "backend_route": {"host": "10.0.0.4", "port": 8040, "backend_id": "be-1"},
                "sql_route": {"host": "10.0.0.3", "port": 9030},
                "worker_role": "history",
                "queue": "managed_history",
            }
            receipt_without_digest = {
                "schema": "history-network-receipt/v1",
                "resource_state": "kept",
                "resource_binding": entry,
            }
            receipt_bytes = json.dumps(receipt_without_digest, sort_keys=True, separators=(",", ":")).encode()
            receipt_digest = __import__("hashlib").sha256(receipt_bytes).hexdigest()
            deployment = {
                "format": "history-worker-deployment/v1",
                "parent_manifest_sha256": __import__("hashlib").sha256(parent_manifest).hexdigest(),
                "resources": {"target": {**entry, "network_receipt_sha256": receipt_digest}},
                "relays": {
                    role: {"name": role + "-relay", "upstream_container": "upstream-" + role,
                           "upstream_endpoint": {"host": "10.0.0.10", "port": port},
                           "image_id": "sha256:" + "a" * 64}
                    for role, port in (("postgres", 5432), ("redis", 6379),
                                       ("doris_sql", 9030), ("doris_backend", 8040))
                },
            }
            (handoff / "history-deployment.json").write_text(json.dumps(deployment), encoding="utf-8")
            (handoff / "history-network-receipt.json").write_bytes(receipt_bytes)
            (handoff / "history-witness.json").write_text(json.dumps({
                "schema": "history-network-witness/v1", "receipt_sha256": receipt_digest,
                "observed_at": "2026-11-15T04:00:00+00:00", "live": {}
            }), encoding="utf-8")
            result = stage_history_handoff(parent, handoff, "target", destination)
            self.assertTrue(result["staged"])
            self.assertEqual(result["credentials_loaded"], False)
            self.assertEqual(sorted(p.name for p in destination.iterdir()), [
                "history-deployment.json", "history-network-receipt.json", "history-witness.json"
            ])
            self.assertFalse((destination / "api_key").exists())


if __name__ == "__main__":
    unittest.main()
