"""Public history network gate checks. Offline fixtures are not real L2 evidence."""
import copy
import hashlib
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

def fixture():
    binding = {
        "resource_fingerprint": "a" * 64, "writer_resource_fingerprint": "b" * 64,
        "physical_cluster_id": "cluster-one", "database": "owned_test",
        "backend_route": {"host": "10.27.0.4", "port": 8040, "backend_id": "1794557068946"},
        "sql_route": {"host": "10.27.0.3", "port": 9030},
        "worker_role": "history", "queue": "managed_history",
    }
    worker = {
        "id": "1" * 64, "name": "history-worker", "tools_image_id": "sha256:" + "3" * 64,
        "image": "sha256:" + "2" * 64, "started_at": "2026-11-15T01:00:00Z",
        "restart_count": 0, "running": True, "privileged": False, "cap_add": [], "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"], "readonly_rootfs": True,
        "pid_mode": "", "ipc_mode": "private", "network_mode": "history-private", "devices": [],
        "mounts": [{"destination": "/run/history", "source": "/srv/history", "rw": False, "type": "bind"}],
        "tmpfs": {"/tmp": "rw,noexec,nosuid,size=16m"},
        "has_signing_key": False, "command": ["celery", "-A", "app.celery_app:celery", "worker", "-Q", "managed_history",
                     "--concurrency=1", "--pool=solo", "--loglevel=INFO"],
        "networks": {"history-private": {"NetworkID": "n" * 64, "EndpointID": "e" * 64,
                     "IPAddress": "10.27.0.2", "IPPrefixLen": 24, "Gateway": "10.27.0.1",
                     "GlobalIPv6Address": "", "GlobalIPv6PrefixLen": 0, "IPv6Gateway": ""}},
    }
    receipt = {
        "schema": "history-network-receipt/v1", "resource_state": "kept",
        "verification_phase": "history_network_observed", "resource_binding": binding,
        "worker": worker, "network": {"name": "history-private", "id": "n" * 64, "internal": True,
              "ipam": [{"Subnet": "10.27.0.0/24", "Gateway": "10.27.0.1"}]},
        "allowlist": {"postgres": {"host": "10.27.0.5", "port": 5432},
                      "redis": {"host": "10.27.0.6", "port": 6379},
                      "doris_sql": binding["sql_route"],
                      "doris_backend": {"host": "10.27.0.4", "port": 8040}},
        "firewall": {"netns": "net:[4026533000]", "policy": "history-egress/v1"},
    }
    live = {"worker": copy.deepcopy(worker), "network": copy.deepcopy(receipt["network"]),
            "firewall": copy.deepcopy(receipt["firewall"])}
    return binding, receipt, live


def main():
    from app.history_network import verify_history_network
    try:
        verify_history_network({}, b"{}", witness_path="missing")
    except ValueError as error:
        assert str(error) == "history_network_receipt_digest_mismatch"
    else:
        raise AssertionError("missing binding must deny")
    from app.history_network import canonical, history_firewall_rules, witness_record
    entry, receipt, live = fixture()
    rules = history_firewall_rules(receipt["allowlist"])
    receipt["firewall"]["rules_sha256"] = hashlib.sha256(rules.encode()).hexdigest()
    live["firewall"]["rules_sha256"] = receipt["firewall"]["rules_sha256"]
    raw = canonical(receipt)
    entry["network_receipt_sha256"] = hashlib.sha256(raw).hexdigest()
    now = datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc)
    with tempfile.TemporaryDirectory() as directory:
        witness = Path(directory) / "witness.json"
        witness.write_bytes(canonical(witness_record(entry, raw, live, now=now)))
        assert verify_history_network(entry, raw, witness_path=str(witness), now=now) is True
        def denied(candidate_entry=entry, candidate_raw=raw, at=now):
            try:
                verify_history_network(candidate_entry, candidate_raw, witness_path=str(witness), now=at)
            except ValueError:
                return
            raise AssertionError("drifted, stale or broadened network was admitted")
        denied(at=now + timedelta(seconds=2, microseconds=1))
        denied(at=now - timedelta(microseconds=1))
        for field, value in (("restart_count", 1), ("id", "recreated"), ("image", "replaced"),
                             ("privileged", True), ("cap_add", ["NET_ADMIN"]),
                             ("has_signing_key", True), ("readonly_rootfs", False),
                             ("network_mode", "host"), ("command", ["celery", "-Q", "managed_commands"])):
            altered = json.loads(witness.read_bytes())
            altered["live"]["worker"][field] = value
            witness.write_text(json.dumps(altered))
            denied()
            witness.write_bytes(canonical(witness_record(entry, raw, live, now=now)))
        altered = json.loads(witness.read_bytes())
        altered["live"]["firewall"]["rules_sha256"] = "0" * 64
        witness.write_text(json.dumps(altered))
        denied()
        witness.write_bytes(canonical(witness_record(entry, raw, live, now=now)))
        for mutate in (
            lambda r: r["allowlist"]["postgres"].update(host="169.254.169.254"),
            lambda r: r["allowlist"].update(internet={"host": "8.8.8.8", "port": 443}),
            lambda r: r["worker"]["mounts"].append({"destination": "/run/docker.sock", "rw": False, "type": "bind"}),
            lambda r: r["network"].update(internal=False),
            lambda r: r["resource_binding"]["sql_route"].update(host="10.27.0.99"),
        ):
            invalid = copy.deepcopy(receipt)
            mutate(invalid)
            altered_raw = canonical(invalid)
            altered_entry = copy.deepcopy(entry)
            altered_entry["network_receipt_sha256"] = hashlib.sha256(altered_raw).hexdigest()
            denied(altered_entry, altered_raw)
        witness.unlink()
        denied()
    print("PASS history network fresh qualified worker; real_l2_claim=false")

if __name__ == "__main__":
    main()
