"""Public offline CLI checks. No Docker is available to the child process."""
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("verify_real_network_isolation.py")


class DistributionCLITests(unittest.TestCase):
    def invoke(self, directory):
        env = dict(os.environ, PATH="")
        return subprocess.run([sys.executable, str(SCRIPT), "--distribution-dir", str(directory),
                               "--validate-distribution"], env=env, capture_output=True, text=True)

    def test_missing_directory_fails_before_docker_without_creating_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing"
            result = self.invoke(missing)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("distribution_directory_missing", result.stderr)
            self.assertFalse(missing.exists())

    @unittest.skipUnless(os.environ.get("SEATUNNEL_TEST_DISTRIBUTION"), "explicit preserved distribution fixture required")
    def test_pinned_real_directory_reports_inventory_without_changing_source(self):
        source = Path(os.environ["SEATUNNEL_TEST_DISTRIBUTION"])
        jar = source / "lib/mysql-connector-j-8.0.33.jar"
        before = jar.read_bytes()
        result = self.invoke(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["artifacts"]["mysql-connector-j-8.0.33.jar"]["sha1"],
                         "9e64d997873abc4318620264703d3fdb6b02dd5a")
        self.assertGreater(value["file_count"], 10)
        self.assertEqual(len(value["tree_sha256"]), 64)
        self.assertEqual(jar.read_bytes(), before)

    @unittest.skipUnless(os.environ.get("SEATUNNEL_TEST_DISTRIBUTION"), "explicit preserved distribution fixture required")
    def test_changed_driver_is_rejected_with_no_docker_or_source_change(self):
        source = Path(os.environ["SEATUNNEL_TEST_DISTRIBUTION"])
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "distribution"
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("logs", "temp", "checkpoint", "checkpoints"))
            (target / "lib/mysql-connector-j-8.0.33.jar").write_bytes(b"unapproved-driver")
            result = self.invoke(target)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("distribution_pinned_artifact_mismatch", result.stderr)
            self.assertEqual(hashlib.sha1((source / "lib/mysql-connector-j-8.0.33.jar").read_bytes()).hexdigest(),
                             "9e64d997873abc4318620264703d3fdb6b02dd5a")

    @unittest.skipUnless(os.environ.get("SEATUNNEL_TEST_DISTRIBUTION"), "explicit preserved distribution fixture required")
    def test_missing_required_config_is_rejected_before_docker(self):
        source = Path(os.environ["SEATUNNEL_TEST_DISTRIBUTION"])
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "distribution"
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("logs", "temp", "checkpoint", "checkpoints"))
            (target / "config/seatunnel.yaml").unlink()
            result = self.invoke(target)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("distribution_config_missing", result.stderr)

    @unittest.skipUnless(os.environ.get("SEATUNNEL_TEST_DISTRIBUTION"), "explicit preserved distribution fixture required")
    def test_stage_preserves_empty_required_plugins_directory(self):
        from seatunnel_distribution import stage_distribution

        source = Path(os.environ["SEATUNNEL_TEST_DISTRIBUTION"])
        with tempfile.TemporaryDirectory() as temporary:
            empty_plugins_source = Path(temporary) / "source"
            def ignore(path, names):
                if Path(path).name == "plugins":
                    return names
                return [name for name in names if name in ("logs", "temp", "checkpoint", "checkpoints")]
            shutil.copytree(source, empty_plugins_source, ignore=ignore)
            self.assertEqual(list((empty_plugins_source / "plugins").iterdir()), [])
            valid_source = self.invoke(empty_plugins_source)
            self.assertEqual(valid_source.returncode, 0, valid_source.stderr)
            destination = Path(temporary) / "staged"

            stage_distribution(empty_plugins_source, destination)

            self.assertTrue((destination / "plugins").is_dir())
            self.assertEqual(list((destination / "plugins").iterdir()), [])
            valid_destination = self.invoke(destination)
            self.assertEqual(valid_destination.returncode, 0, valid_destination.stderr)
            self.assertEqual(json.loads(valid_source.stdout), json.loads(valid_destination.stdout))


if __name__ == "__main__":
    unittest.main()
