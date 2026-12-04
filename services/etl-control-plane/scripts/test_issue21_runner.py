"""CLI/Docker boundary: restrict mounts and reject unproven verifier success."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import run_issue21_isolated_acceptance as runner


def successful_report():
    return {"passed": ["encrypted: real contract", "vault: real contract"],
        "real_vault": True, "standard_profile": "vault", "own_identity": True,
        "public_data_cloned": False, "private_identity_mount": False,
        "vault_acl_denied": True, "pinned_version_not_latest": True, "deleted_version_denied": True,
        "token_file_renewal_observed": True, "real_connection_refusal": True,
        "api_and_evidence_plaintext_scan": True, "log_plaintext_scan": True,
        "persisted_artifact_plaintext_scan": True, "persisted_raw_plaintext_scan": True, "broker_plaintext_scan": True,
        "counts": {"schemas": 2, "schemas_removed": 2, "queues_removed": 1,
                   "own_sessions_removed": 12, "evidence_artifacts": 2, "broker_messages": 1,
                   "failed_response_sessions_tracked": 2, "raw_binary_negative_checks": 2,
                   "persisted_blob_fields": 1, "persisted_blob_bytes": 1, "persisted_raw_bytes": 1}}


class RunnerBoundaryTests(unittest.TestCase):
    def invoke(self, stdout=None, remaining_container=False, missing_configuration=False, input_failure=None):
        commands = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = root / "authorized.env"
            env.write_text("DATABASE_URL=postgresql://synthetic\n" + ("" if missing_configuration else "REDIS_URL=redis://synthetic\n"))
            resources = root / "resources.json"
            resources.write_text(json.dumps({"acceptance-mysql": {"host": "synthetic"}}))
            if input_failure == "missing_env": env = root / "absent.env"
            elif input_failure == "malformed_resources": resources.write_text("{")
            elif input_failure == "missing_resource": resources.write_text("{}")
            connector = root / "connector.json"
            connector.write_text("{}")
            def external(command, **kwargs):
                commands.append(command)
                value = "owned-vault" if remaining_container and command[1] == "ps" else ""
                if command[1] == "run" and "--rm" in command:
                    value = stdout if stdout is not None else json.dumps(successful_report())
                return subprocess.CompletedProcess(command, 0, value, "")
            report_path = root / ".runtime/issue21-isolated/verification.json"
            report_path.parent.mkdir(parents=True)
            report_path.write_text(json.dumps(successful_report()))
            output = io.StringIO()
            argv = ["runner", "--env-file", str(env), "--connector-secrets", str(connector),
                    "--connector-resources", str(resources)]
            with patch.object(runner, "ROOT", root), patch.object(sys, "argv", argv), \
                 patch.object(runner.subprocess, "run", side_effect=external), redirect_stdout(output):
                try:
                    runner.main()
                except (RuntimeError, SystemExit, KeyError, ValueError, FileNotFoundError):
                    self.assertFalse(report_path.exists(), "failed run must not leave a stale success report")
                    raise
            report = json.loads((root / ".runtime/issue21-isolated/verification.json").read_text())
            return commands, root, connector, report

    def test_verifier_mounts_only_backend_scripts_and_explicit_single_files(self):
        commands, root, connector, report = self.invoke()
        invocation = next(c for c in commands if c[1] == "run" and "--rm" in c)
        mounts = [invocation[i + 1] for i, argument in enumerate(invocation) if argument == "-v"]
        readonly = set(m for m in mounts if m.endswith(":ro"))
        self.assertIn(str(root / "backend") + ":/work/backend:ro", readonly)
        self.assertIn(str(root / "scripts") + ":/work/scripts:ro", readonly)
        self.assertIn(str(connector) + ":/connector/secrets.json:ro", readonly)
        self.assertNotIn(str(root) + ":/work:ro", mounts)
        self.assertEqual(len(mounts), 5)
        self.assertTrue(report["own_vault_removed"])

    def test_input_configuration_failure_also_removes_previous_success(self):
        for failure in ("missing_configuration", "missing_env", "malformed_resources", "missing_resource"):
            with self.subTest(failure=failure):
                with self.assertRaises((FileNotFoundError, ValueError, KeyError)):
                    self.invoke(missing_configuration=failure == "missing_configuration", input_failure=failure)

    def test_cleanup_report_requires_observed_vault_absence(self):
        with self.assertRaises(RuntimeError):
            self.invoke(remaining_container=True)

    def test_zero_exit_without_valid_success_report_is_rejected(self):
        invalid = ["not JSON", "null", "[]", "{}", json.dumps({"failed": "hidden failure"}),
                   json.dumps({**successful_report(), "passed": []}),
                   json.dumps({**successful_report(), "real_vault": False})]
        for raw in invalid:
            with self.subTest(shape=raw[:12]):
                with self.assertRaises((RuntimeError, SystemExit)):
                    self.invoke(raw)


if __name__ == "__main__": unittest.main()
