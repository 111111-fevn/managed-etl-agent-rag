"""Validate and stage approved static files without a running probe container.

The tree digest records this directory snapshot; it is not a verification of the
Apache distribution archive. Connector/driver pins come from the runtime contract.
"""
import hashlib
import json
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.real_engine import REAL_CONNECTORS, REAL_DRIVER

DIRECTORIES = ("bin", "lib", "starter", "plugins", "connectors")
CONFIG_FILES = ("seatunnel.yaml", "hazelcast.yaml", "hazelcast-master.yaml",
                "hazelcast-worker.yaml", "hazelcast-client.yaml", "jvm_options",
                "jvm_master_options", "jvm_worker_options", "jvm_client_options",
                "seatunnel-env.sh", "log4j2.properties", "log4j2_client.properties", "plugin_config")


def reject_link(path):
    if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
        raise ValueError("distribution_link_not_allowed")


def validate_distribution(directory):
    source = Path(directory)
    if not source.is_dir():
        raise ValueError("distribution_directory_missing")
    reject_link(source)
    files = []
    for name in DIRECTORIES:
        folder = source / name
        if not folder.is_dir():
            raise ValueError("distribution_directory_incomplete")
        reject_link(folder)
        for path in sorted(folder.rglob("*")):
            reject_link(path)
            if path.is_file():
                files.append(path)
            elif not path.is_dir():
                raise ValueError("distribution_non_regular_file")
    reject_link(source / "config")
    for name in CONFIG_FILES:
        path = source / "config" / name
        if not path.is_file():
            raise ValueError("distribution_config_missing")
        reject_link(path)
        files.append(path)
    inventory = {path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(files)}
    if not all(name in inventory and (source / name).stat().st_size > 0
               for name in ("bin/seatunnel-cluster.sh", "starter/seatunnel-starter.jar")):
        raise ValueError("distribution_launcher_missing")
    artifacts = {}
    for artifact in (*REAL_CONNECTORS, REAL_DRIVER):
        name = artifact["artifact"]
        path = source / ("lib" if artifact is REAL_DRIVER else "connectors") / name
        if not path.is_file():
            raise ValueError("distribution_pinned_artifact_missing")
        digest = hashlib.sha1(path.read_bytes()).hexdigest()
        if digest != artifact["sha1"]:
            raise ValueError("distribution_pinned_artifact_mismatch")
        artifacts[name] = {"sha1": digest, "sha256": inventory[path.relative_to(source).as_posix()]}
    canonical = json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
    return {"format": "seatunnel-static-distribution/v1", "file_count": len(inventory),
            "tree_sha256": hashlib.sha256(canonical).hexdigest(), "files": inventory,
            "artifacts": artifacts, "archive_sha512_verified": False}


def stage_distribution(directory, destination):
    """Copy only validated static paths into a new destination and recheck both trees."""
    source, target = Path(directory), Path(destination)
    before = validate_distribution(source)
    target.mkdir(parents=True, exist_ok=False)
    for name in DIRECTORIES:
        (target / name).mkdir()
    for name in before["files"]:
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, path)
    after = validate_distribution(target)
    if after != before or validate_distribution(source) != before:
        raise ValueError("distribution_changed_during_copy")
    return before
