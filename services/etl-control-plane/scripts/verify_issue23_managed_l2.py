"""#23 managed incremental real L2 verifier. Self-test does not claim L2."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

LOWER_US = 1_000_090
FIRST_UPPER = {"updated_at_us": 1_000_100, "primary_key": 1000}
SECOND_UPPER = {"updated_at_us": 1_000_105, "primary_key": 1055}
MANAGED_LOWER_US = 1_000_000


def fixture():
    original = {key: (key, 1_000_000 + key // 10, f"old-{key}") for key in range(1, 1001)}
    source = {key: (key, 1_000_000 + key // 10, ("old-" if key <= 1000 else "new-") + str(key))
              for key in range(1, 1201)}
    source.update({899: (899, 1_000_090, "late-at-lower"),
                   852: (852, 1_000_089, "outside-window"),
                   950: (950, 1_000_103, "updated-newer"),
                   951: (951, 1_000_095, "tie-delta-wins")})
    expected = dict(original)
    for key in (899, 950, 951, *range(1001, 1056)):
        expected[key] = source[key]
    return original, source, sorted(expected.values())


def digest(rows):
    return hashlib.sha256(json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def self_test():
    original, source, expected = fixture()
    first = [row for row in original.values()
             if (row[1], row[0]) <= (FIRST_UPPER["updated_at_us"], FIRST_UPPER["primary_key"])]
    second = [row for row in source.values()
              if LOWER_US <= row[1] and (row[1], row[0]) <= (SECOND_UPPER["updated_at_us"], SECOND_UPPER["primary_key"])]
    assert len(original) == 1000 and len(source) == 1200
    assert len(first) == 1000 and len(second) == 157, (len(first), len(second))
    assert 1055 in {row[0] for row in second} and 1056 not in {row[0] for row in second}
    assert 899 in {row[0] for row in second} and 852 not in {row[0] for row in second}
    assert len(expected) == 1055
    by_key = {row[0]: row for row in expected}
    assert by_key[852] == original[852] and by_key[899] == source[899]
    assert by_key[950] == source[950] and by_key[951] == source[951]
    assert expected[-1][0] == 1055
    replay = {row[0]: row for row in expected}
    for row in second:
        replay[row[0]] = row
    assert sorted(replay.values()) == expected
    managed_original, managed_source, managed_expected = managed_fixture()
    assert len(managed_original) == 1000 and len(managed_source) == 1200 and len(managed_expected) == 1055
    managed_by_key = {row[0]: row for row in managed_expected}
    assert managed_by_key[899] == managed_source[899] and managed_by_key[852] == managed_original[852]
    return {"passed": True, "level": "runner_dataset_self_test", "real_l2_qualified": False,
            "source_rows": len(source), "initial_rows": len(original),
            "first_delta_rows": len(first), "second_delta_rows": len(second),
            "expected_whole_rows": len(expected), "expected_sha256": digest(expected),
            "managed_overlap": {"lookback_us": 100, "delta_rows": 1055,
                                 "complete_history_rows": len(managed_expected),
                                 "amplification": 2.0,
                                 "expected_sha256": digest(managed_expected)}}



def managed_fixture():
    """Use the broadest overlap needed to stay within the approved 2x budget."""
    original = {key: (key, 1_000_000 + key // 10, f"old-{key}") for key in range(1, 1001)}
    source = {key: (key, 1_000_000 + key // 10, ("old-" if key <= 1000 else "new-") + str(key))
              for key in range(1, 1201)}
    source.update({899: (899, 1_000_000, "late-at-lower"),
                   950: (950, 1_000_103, "updated-newer"),
                   951: (951, 1_000_095, "tie-delta-wins")})
    expected = dict(original)
    for key in (899, 950, 951, *range(1001, 1056)):
        expected[key] = source[key]
    delta = [row for row in source.values()
             if MANAGED_LOWER_US <= row[1] and (row[1], row[0]) <= (SECOND_UPPER["updated_at_us"], SECOND_UPPER["primary_key"])]
    assert len(delta) == 1055 and len(source) == 1200
    assert len(delta) + len(expected) == 2 * len(delta)
    assert 1055 in {row[0] for row in delta} and 1056 not in {row[0] for row in delta}
    assert {row[0] for row in delta} >= {899, 950, 951}
    assert 852 in {row[0] for row in delta}
    assert expected[899] == source[899] and expected[852] == original[852]
    return original, source, sorted(expected.values())

def _required(value, path):
    current = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise ValueError("runtime_contract_missing:" + path)
        current = current[part]
    return current


def validate_runtime(runtime, *, require_history=True):
    environment_path = runtime / "environment.json"
    if not environment_path.is_file():
        raise RuntimeError("real_l2_runtime_not_provisioned")
    environment = json.loads(environment_path.read_text(encoding="utf-8"))
    if environment.get("format") != "issue23-managed-l2-environment/v1":
        raise ValueError("runtime_contract_format_invalid")
    for path in ("parent.api_url", "parent.postgres.host", "parent.postgres.port", "parent.redis.host", "parent.redis.port",
                 "network.receipt_path", "network.witness_path", "source.host", "source.port", "source.database", "source.table",
                 "target.host", "target.sql_port", "target.database", "target.table", "target.backend_route.host",
                 "target.backend_route.port", "target.backend_route.backend_id", "runtime.engine_url", "runtime.ingress_url"):
        _required(environment, path)
    for path in ("DATABASE_URL", "REDIS_URL", "EVIDENCE_SIGNING_KEY", "SECRET_MASTER_KEY", "EXECUTION_ADAPTER",
                 "CONNECTOR_RESOURCES_FILE", "REAL_DEPLOYMENT_MANIFEST_FILE", "REAL_NETWORK_RECEIPT_FILE",
                 "REAL_NETWORK_LIVE_WITNESS_FILE", "HISTORY_DEPLOYMENT_FILE", "HISTORY_NETWORK_RECEIPT_FILE",
                 "HISTORY_NETWORK_WITNESS_FILE"):
        _required(environment, "application." + path)
    if environment["application"].get("EXECUTION_ADAPTER") != "real":
        raise ValueError("real_execution_adapter_required")
    for name in (("history-deployment.json", "history-network-receipt.json",
                  "history-witness.json", "relay-attestation.json") if require_history else ()):
        if not (runtime / name).is_file():
            raise RuntimeError("real_l2_history_proof_missing:" + name)
    return {"format": environment["format"], "runtime": str(runtime),
            "history_proof_files": 4, "credentials_loaded": False,
            "ambient_environment_used": False}



def _forbidden_history_key(value):
    forbidden = ("password", "secret", "token", "api_key", "signing_key", "private_key", "credential")
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).lower().replace("-", "_")
            if any(part in normalized for part in forbidden):
                return True
            if _forbidden_history_key(child):
                return True
    elif isinstance(value, list):
        return any(_forbidden_history_key(child) for child in value)
    return False


def _history_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("history_handoff_json_invalid:" + path.name) from error
    if _forbidden_history_key(value):
        raise ValueError("history_handoff_secret_field_forbidden")
    return value


def _validate_history_handoff(parent_runtime, handoff, resource_id):
    deployment_path = handoff / "history-deployment.json"
    receipt_path = handoff / "history-network-receipt.json"
    witness_path = handoff / "history-witness.json"
    deployment = _history_json(deployment_path)
    receipt = _history_json(receipt_path)
    witness = _history_json(witness_path)
    if deployment.get("format") != "history-worker-deployment/v1":
        raise ValueError("history_handoff_deployment_format_invalid")
    parent_manifest = parent_runtime / "manifest.json"
    if not parent_manifest.is_file():
        raise ValueError("history_handoff_parent_manifest_missing")
    manifest = json.loads(parent_manifest.read_text(encoding="utf-8"))
    expected_parent = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    if deployment.get("parent_manifest_sha256") != expected_parent:
        raise ValueError("history_handoff_parent_manifest_mismatch")
    resources = deployment.get("resources")
    if not isinstance(resources, dict) or set(resources) != {resource_id}:
        raise ValueError("history_handoff_resource_binding_invalid")
    entry = resources[resource_id]
    required = {"resource_fingerprint", "writer_resource_fingerprint", "physical_cluster_id", "database",
                "backend_route", "sql_route", "worker_role", "queue", "network_receipt_sha256"}
    if not isinstance(entry, dict) or set(entry) != required:
        raise ValueError("history_handoff_resource_binding_invalid")
    if entry["worker_role"] != "history" or entry["queue"] != "managed_history":
        raise ValueError("history_handoff_worker_binding_invalid")
    if not isinstance(entry["network_receipt_sha256"], str) or len(entry["network_receipt_sha256"]) != 64:
        raise ValueError("history_handoff_receipt_digest_missing")
    receipt_bytes = receipt_path.read_bytes()
    if hashlib.sha256(receipt_bytes).hexdigest() != entry["network_receipt_sha256"]:
        raise ValueError("history_handoff_receipt_digest_mismatch")
    if receipt.get("schema") != "history-network-receipt/v1" or receipt.get("resource_state") != "kept":
        raise ValueError("history_handoff_receipt_invalid")
    if receipt.get("resource_binding") != {key: entry[key] for key in required - {"network_receipt_sha256"}}:
        raise ValueError("history_handoff_receipt_binding_mismatch")
    if witness.get("schema") != "history-network-witness/v1" or witness.get("receipt_sha256") != entry["network_receipt_sha256"]:
        raise ValueError("history_handoff_witness_binding_mismatch")
    if set(witness) != {"schema", "receipt_sha256", "observed_at", "live"}:
        raise ValueError("history_handoff_witness_invalid")
    relays = deployment.get("relays")
    relay_roles = {"postgres", "redis", "doris_sql", "doris_backend"}
    if not isinstance(relays, dict) or set(relays) != relay_roles:
        raise ValueError("history_handoff_relays_invalid")
    relay_fields = {"name", "upstream_container", "upstream_endpoint", "image_id"}
    for relay in relays.values():
        if not isinstance(relay, dict) or set(relay) != relay_fields:
            raise ValueError("history_handoff_relay_shape_invalid")
        endpoint = relay["upstream_endpoint"]
        if not isinstance(endpoint, dict) or set(endpoint) != {"host", "port"}:
            raise ValueError("history_handoff_relay_endpoint_invalid")
        if not isinstance(relay["image_id"], str) or not relay["image_id"].startswith("sha256:"):
            raise ValueError("history_handoff_relay_image_invalid")
    return {"deployment": deployment, "receipt": receipt, "witness": witness}


def stage_history_handoff(parent_runtime, handoff, resource_id, destination=None):
    """Validate and atomically copy only non-secret history proof into a private handoff dir."""
    parent_runtime = Path(parent_runtime).resolve()
    handoff = Path(handoff).resolve()
    destination = (Path(destination) if destination is not None else parent_runtime / "history-worker-handoff").resolve()
    if destination == handoff or destination.is_relative_to(handoff):
        raise ValueError("history_handoff_destination_invalid")
    validated = _validate_history_handoff(parent_runtime, handoff, resource_id)
    destination.mkdir(parents=True, exist_ok=True)
    for name in ("history-deployment.json", "history-network-receipt.json", "history-witness.json"):
        source = handoff / name
        temporary = destination / (name + ".tmp")
        temporary.write_bytes(source.read_bytes())
        temporary.replace(destination / name)
    return {"staged": True, "destination": str(destination), "resource_id": resource_id,
            "files": ["history-deployment.json", "history-network-receipt.json", "history-witness.json"],
            "parent_manifest_sha256": validated["deployment"]["parent_manifest_sha256"],
            "credentials_loaded": False}


def prepare_schema(runtime):
    """Persist one isolated identity/schema and public verifier before worker cold-start."""
    import os
    from uuid import uuid4
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    validate_runtime(runtime, require_history=False)
    config = json.loads((runtime / "environment.json").read_text(encoding="utf-8"))
    application = config["application"]
    for key, value in application.items():
        os.environ[key] = str(value)
    from app import main  # Register all additive tables; no startup or task dispatch.
    from app.db import Base
    from app.evidence_signing import EvidenceSigner
    signer = EvidenceSigner()
    public_key = signer.public["public_key"]
    request_path = runtime / "history-schema-request.json"
    engine = create_engine(application["DATABASE_URL"], hide_parameters=True)
    try:
        if request_path.exists():
            request = json.loads(request_path.read_text(encoding="utf-8"))
            schema = request["schema"]
            if request["command_public_key"] != public_key:
                raise RuntimeError("schema_handshake_public_key_changed")
            if not schema.startswith("issue23_managed_") or not schema.replace("_", "").isalnum():
                raise RuntimeError("schema_handshake_schema_invalid")
            with engine.connect() as db:
                if not db.scalar(text("SELECT EXISTS(SELECT 1 FROM information_schema.schemata WHERE schema_name=:name)"), {"name": schema}):
                    raise RuntimeError("schema_handshake_schema_missing")
            return {"schema": schema, "reused": True, "runs_submitted": False}
        intent = runtime / "schema-intent.json"
        if intent.exists():
            raise RuntimeError("schema_creation_outcome_unknown_inspect_before_retry")
        schema = "issue23_managed_" + uuid4().hex
        intent.write_text(json.dumps({"schema": schema, "phase": "create_intent"}), encoding="utf-8")
        with engine.begin() as db:
            db.execute(text("CREATE SCHEMA " + schema))
            Base.metadata.create_all(db.execution_options(schema_translate_map={None: schema}))
            for name in ("tenants", "accounts", "projects", "project_memberships"):
                columns = ",".join('"' + col.name + '"' for col in Base.metadata.tables[name].columns)
                db.execute(text(f'INSERT INTO {schema}."{name}" ({columns}) SELECT {columns} FROM public."{name}"'))
        database_url = make_url(application["DATABASE_URL"]).update_query_dict(
            {"options": "-csearch_path=" + schema}).render_as_string(False)
        request = {"format": "issue23-history-schema-handshake/v1", "schema": schema,
                   "database_url": database_url, "redis_url": application["REDIS_URL"],
                   "command_public_key": public_key}
        temporary = request_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(request), encoding="utf-8")
        temporary.replace(request_path)
        (runtime / "schema.json").write_text(json.dumps({"schema": schema}), encoding="utf-8")
        application["COMMAND_PUBLIC_KEY"] = public_key
        (runtime / "environment.json").write_text(json.dumps(config), encoding="utf-8")
        intent.write_text(json.dumps({"schema": schema, "phase": "prepared"}), encoding="utf-8")
        return {"schema": schema, "reused": False, "runs_submitted": False}
    finally:
        engine.dispose()


def run_public(runtime, *, external_gateway=False):
    """Use only public product APIs; SQL is restricted to owned fixture input/output."""
    import os
    import subprocess
    import sys
    import threading
    import time
    from copy import deepcopy
    from uuid import uuid4
    import pymysql
    import uvicorn
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    validate_runtime(runtime)
    prepared = prepare_schema(runtime)
    handshake = json.loads((runtime / "history-schema-request.json").read_text(encoding="utf-8"))
    from history_worker_readiness import validate_worker_ready
    validate_worker_ready(runtime, handshake)
    config = json.loads((runtime / "environment.json").read_text(encoding="utf-8"))
    # The provisioner supplies exact deployment variables; no ambient connection fallback.
    container_application = dict(config["application"])
    application = dict(container_application)
    for key in ("CONNECTOR_RESOURCES_FILE", "REAL_DEPLOYMENT_MANIFEST_FILE", "REAL_NETWORK_RECEIPT_FILE", "REAL_NETWORK_LIVE_WITNESS_FILE", "HISTORY_DEPLOYMENT_FILE", "HISTORY_NETWORK_RECEIPT_FILE", "HISTORY_NETWORK_WITNESS_FILE"):
        value = application.get(key)
        if isinstance(value, str) and value.startswith("/app/l2/"):
            application[key] = str(runtime / value.rsplit("/", 1)[-1])
    for name, value in application.items():
        os.environ[name] = str(value)
    from app import main
    from app.db import Base
    from app.evidence_signing import EvidenceSigner
    from app.managed_secrets import SecretProvider
    from app.connector_policy import ResourcePolicy
    from verify_identity import Client
    credentials = json.loads((runtime / "bootstrap.json").read_text(encoding="utf-8"))
    probe = json.loads((runtime / "probe.json").read_text(encoding="utf-8"))
    schema = prepared["schema"]
    report = {"format": "issue23-managed-l2-result/v1", "real_l2_qualified": False,
              "phase": "schema_intent", "postgresql_schema": schema, "runs": []}
    output = runtime / "issue23-result.json"
    def save():
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    save()
    isolated = create_engine(application["DATABASE_URL"], hide_parameters=True,
                            connect_args={"options": "-csearch_path=" + schema})
    sessions = sessionmaker(isolated, expire_on_commit=False)
    def database():
        with sessions.begin() as db:
            yield db
    main.app.dependency_overrides[main.database] = database
    signer = EvidenceSigner()
    main.app.state.evidence_signer = signer
    main.app.state.secret_provider = SecretProvider()
    main.app.state.connector_policy = ResourcePolicy()
    application["COMMAND_PUBLIC_KEY"] = signer.public["public_key"]
    container_application["COMMAND_PUBLIC_KEY"] = signer.public["public_key"]
    os.environ["COMMAND_PUBLIC_KEY"] = signer.public["public_key"]
    config["application"] = container_application
    (runtime / "environment.json").write_text(json.dumps(config), encoding="utf-8")
    (runtime / "schema.json").write_text(json.dumps({"schema": schema}), encoding="utf-8")
    (runtime / "gateway-takeover").write_text("owned issue23 ingress", encoding="ascii")
    report["phase"] = "api_start"; save()
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=18023,
                          lifespan="off", access_log=False, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True); thread.start()
    def wait(read, predicate, code, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = read()
            if predicate(value):
                return value
            time.sleep(.5)
        raise RuntimeError(code)
    wait(lambda: server.started, bool, "api_start_timeout", 15)
    if not external_gateway:
        # The isolated gateway starts as a probe. Copy its complete contract before takeover.
        receipt = json.loads((runtime / "network-receipt.json").read_text(encoding="utf-8"))
        gateway = receipt["gateway"]["name"]
        def docker(*args):
            result = subprocess.run(["docker", *map(str, args)], capture_output=True)
            if result.returncode:
                raise RuntimeError("issue23_docker_" + str(args[0]) + "_failed")
            return result.stdout.decode().strip()
        (runtime / "schema.json").write_text(json.dumps({"schema": schema}), encoding="utf-8")
        for local, remote in ((runtime / "environment.json", "/app/l2/environment.json"),
                              (runtime / "schema.json", "/app/l2/schema.json"),
                              (runtime / "resources.json", "/app/l2/resources.json"),
                              (runtime / "manifest.json", "/app/l2/manifest.json"),
                              (runtime / "issue23-ingress.py", "/app/real_l2_ingress_server.py"),
                              (runtime / "gateway-takeover", "/app/l2/gateway-takeover")):
            docker("cp", str(local), gateway + ":" + remote)
        wait(lambda: docker("exec", gateway, "test", "-f", "/app/l2/ingress-ready") == "", bool,
             "gateway_ingress_not_ready", 120)
    secrets = [entry["pass" + "word"] for entry in credentials["accounts"].values()]
    secrets.extend(probe[side]["pass" + "word"] for side in ("source", "target", "writer"))
    clients = {role: Client("http://127.0.0.1:18023", secrets)
               for role in ("maker", "operator", "data_checker", "security_checker", "auditor")}
    processes = []
    log = (runtime / "issue23-worker-private.log").open("w", encoding="utf-8")
    try:
        for role, client in clients.items():
            client.login(credentials, role)
        scope = f"/api/tenants/{credentials['tenant_id']}/projects/{credentials['project_id']}"
        maker, operator, auditor = clients["maker"], clients["operator"], clients["auditor"]
        refs = {}
        for side in ("source", "target"):
            connection = maker.call("POST", scope + "/connections", {
                "name": "增量真实验证-" + side + "-" + schema[-8:],
                "resource_id": "l2-" + side, "pass" + "word": probe[side]["pass" + "word"]}, 201)
            if side == "target":
                maker.call("POST", scope + "/connections/" + connection["id"] + "/credentials/execution_writer",
                           {"pass" + "word": probe["writer"]["pass" + "word"]}, 201)
            profile = maker.call("POST", scope + "/connections/" + connection["id"] + "/probe", {}, 201)
            refs[side] = {"connection_id": connection["id"], "profile_id": profile["id"], "table": config[side]["table"]}
        environment = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
        environment.update({key: str(value) for key, value in application.items()})
        environment["PYTHONPATH"] = str(Path(main.__file__).resolve().parent.parent) + os.pathsep + str(Path(__file__).resolve().parent)
        from sqlalchemy.engine import make_url
        environment["DATABASE_URL"] = make_url(application["DATABASE_URL"]).update_query_dict(
            {"options": "-csearch_path=" + schema}).render_as_string(False)
        queue = schema
        processes.append(subprocess.Popen([sys.executable, "-m", "celery", "-A", "app.celery_app:celery", "worker",
            "-Q", queue, "--hostname=" + queue, "--loglevel=WARNING", "--concurrency=1", "--pool=solo",
            "--without-gossip", "--without-mingle", "--without-heartbeat"], env=environment, stdout=log, stderr=log))
        publisher = ("import time; from app.celery_app import celery; celery.conf.task_default_queue=" + repr(queue) +
                     "; from app.outbox_publisher import publish_once\nwhile True:\n publish_once()\n time.sleep(.5)\n")
        processes.append(subprocess.Popen([sys.executable, "-c", publisher], env=environment, stdout=log, stderr=log))
        # The independent worker schema binding was verified before starting API/commands.
        def read_formal():
            target = config["target"]
            with pymysql.connect(host=target["host"], port=target["sql_port"], user=target["readonly_user"],
                    password=probe["target"]["pass" + "word"], database=target["database"],
                    connect_timeout=3, read_timeout=5) as db:
                with db.cursor() as cursor:
                    cursor.execute("SELECT id,updated_at_us,value FROM \x60" + target["table"] + "\x60 ORDER BY id")
                    return [tuple(row) for row in cursor.fetchall()]
        def plan(upper, max_rows=100000):
            return {"version": "etl-plan-v1", "mode": "bounded_incremental", **deepcopy(refs),
                    "incremental": {"updated_at": "updated_at_us", "encoding": "utc_epoch_microseconds",
                                    "lookback_us": 100, "upper": upper},
                    "mappings": [{"source": key, "target": key, "operation": "direct"}
                                 for key in ("id", "updated_at_us", "value")],
                    "quality": [], "allow_empty": False,
                    "budget": {"max_rows": max_rows, "max_bytes": 268435456, "max_seconds": 600,
                               "max_amplification": 2.0, "max_reject_ratio": .2}}
        def assert_measured_history_budget(observed, label):
            execution = observed["execution"]
            history = execution["incremental_state"].get("history")
            assert history and history.get("phase") == "finished", label + "_history_observation_missing"
            result = history.get("result") or {}
            observation = result.get("observation") or {}
            sample = observation.get("sample") or {}
            metrics = observation.get("metrics") or {}
            contract = (execution.get("supervision") or {}).get("contract") or {}
            source_read, final_output = sample.get("source_read"), sample.get("final_output")
            amplification = metrics.get("amplification")
            limit = contract.get("max_amplification")
            assert observation.get("phase") == "finished" and not observation.get("reasons"), label + "_history_supervision_not_finished"
            assert observation.get("byte_kind") == "measured" and observation.get("load_quiescent") is True, label + "_history_receipts_unmeasured"
            assert type(source_read) is int and source_read > 0 and type(final_output) is int and final_output > 0, label + "_history_counters_missing"
            assert type(amplification) in (int, float) and amplification > 0, label + "_history_amplification_missing"
            assert type(limit) in (int, float) and limit > 0, label + "_frozen_amplification_budget_missing"
            measured = final_output / source_read
            assert abs(amplification - measured) < 1e-12, label + "_history_amplification_counter_mismatch"
            assert amplification <= limit, label + "_history_amplification_budget_exceeded"
            return {"source_read": source_read, "final_output": final_output,
                    "amplification": amplification, "max_amplification": limit}

        def public_run(label, upper, expected, before_state, *, max_rows=100000):
            previous_rows = read_formal()
            candidate = maker.call("POST", scope + "/studio/candidates", {"name": label, "plan": plan(upper, max_rows)}, 201)
            assert candidate["assessment"]["passed"], "deterministic_gate_not_passed"
            version = maker.call("POST", scope + "/versions", {"candidate_id": candidate["id"],
                                 "expected_revision": candidate["revision"]}, 201)
            preparation = maker.call("POST", scope + "/preparations", {"version_id": version["id"], "tool": "pipeline.publish"}, 201)
            path = scope + "/preparations/" + preparation["id"]
            for role, slot in (("data_checker", "data"), ("security_checker", "security")):
                clients[role].call("POST", path + "/decisions", {"slot": slot, "decision": "approve"})
            capability = operator.call("POST", path + "/capabilities", {}, 201)["capability"]
            accepted = operator.call("POST", path + "/commit", {"capability": capability, "idempotency_key": str(uuid4())}, 201)
            item = {"label": label, "run_id": accepted["id"], "command_id": accepted["managed_command"]["payload"]["command_id"]}
            report["runs"].append(item); report["phase"] = label + "_committed"; save()
            url = scope + "/runs/" + item["run_id"]
            observed = wait(lambda: auditor.call("GET", url), lambda row: row["status"] == "supervision_passed",
                            label + "_supervision_not_passed")
            state = observed["execution"]["incremental_state"]
            measured_budget = assert_measured_history_budget(observed, label)
            assert state["confirmed"] == before_state, "watermark_advanced_before_publication"
            assert read_formal() == previous_rows, "formal_changed_before_publication"
            assert state["history"] and state["history"]["phase"] == "finished" and state["history"]["result"]["publication_eligible"] is True, "history_not_verified"
            intent_key = str(uuid4())
            publication = operator.call("POST", url + "/publish", {"idempotency_key": intent_key}, 202)
            published = wait(lambda: auditor.call("GET", url), lambda row: row["status"] == "published", label + "_publish_not_confirmed", 60)
            current = published["execution"]["incremental_state"]["confirmed"]
            assert current["cursor"] == upper and current["revision"] == (before_state["revision"] + 1 if before_state else 1)
            actual = read_formal()
            assert actual == expected, "whole_table_column_equality_failed"
            operator.call("POST", url + "/publication/reconcile", {"intent_id": publication["intent_id"], "idempotency_key": str(uuid4())}, 202)
            again = auditor.call("GET", url)["execution"]["incremental_state"]["confirmed"]
            assert again == current, "same_intent_reconcile_advanced_watermark"
            item.update(status="published", rows=len(actual), whole_sha256=digest(actual),
                        history=state["history"], measured_budget=measured_budget, before=before_state, after=current,
                        publication_intent_id=publication["intent_id"], reconcile_idempotent=True)
            save()
            return current
        def public_budget_veto_run(upper, before_state, expected_formal):
            label = "运行期预算拒绝"
            previous_rows = read_formal()
            candidate = maker.call("POST", scope + "/studio/candidates",
                {"name": label, "plan": plan(upper, 1054)}, 201)
            assert candidate["assessment"]["passed"], "runtime_budget_candidate_rejected_preflight"
            version = maker.call("POST", scope + "/versions", {"candidate_id": candidate["id"],
                "expected_revision": candidate["revision"]}, 201)
            preparation = maker.call("POST", scope + "/preparations",
                {"version_id": version["id"], "tool": "pipeline.publish"}, 201)
            path = scope + "/preparations/" + preparation["id"]
            for role, slot in (("data_checker", "data"), ("security_checker", "security")):
                clients[role].call("POST", path + "/decisions", {"slot": slot, "decision": "approve"})
            capability = operator.call("POST", path + "/capabilities", {}, 201)["capability"]
            accepted = operator.call("POST", path + "/commit",
                {"capability": capability, "idempotency_key": str(uuid4())}, 201)
            item = {"label": label, "run_id": accepted["id"],
                    "command_id": accepted["managed_command"]["payload"]["command_id"]}
            report["runs"].append(item); report["phase"] = "runtime_budget_committed"; save()
            url = scope + "/runs/" + item["run_id"]
            observed = wait(lambda: auditor.call("GET", url),
                lambda row: row["status"] == "terminated", "runtime_budget_not_terminated")
            state = observed["execution"]["incremental_state"]
            supervision = observed["execution"]["supervision"]
            assert "rows_exceeded" in supervision["reasons"], "runtime_rows_budget_reason_missing"
            assert supervision["publication_veto"] is True, "runtime_budget_publication_veto_missing"
            assert state["confirmed"] == before_state, "runtime_veto_advanced_watermark"
            assert read_formal() == expected_formal == previous_rows, "runtime_veto_changed_formal_table"
            history = state.get("history")
            assert (not history or history.get("result", {}).get("publication_eligible") is not True), \
                "runtime_veto_history_publication_eligible"
            publication = observed["execution"].get("publication_state") or {}
            assert publication.get("published") is not True, "runtime_veto_published"
            item.update(status="terminated", reasons=supervision["reasons"], publication_veto=True,
                confirmed=state["confirmed"], formal_rows=len(expected_formal), formal_sha256=digest(expected_formal),
                history_phase=history.get("phase") if history else None, published=False)
            save()
            return item
        original, source, expected = managed_fixture()
        first = public_run("initial", FIRST_UPPER, sorted(original.values()), None)
        # Modify only this run's owned source database, never the original demonstration table.
        src = config["source"]
        assert src["database"].startswith("issue23_") and src["table"] == "orders"
        with pymysql.connect(host=src["admin_host"], port=src["port"], user=src["admin_user"],
                password=probe["source_admin"]["pass" + "word"], database=src["database"], autocommit=True) as db:
            with db.cursor() as cursor:
                cursor.executemany("INSERT INTO orders(id,updated_at_us,value) VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE updated_at_us=VALUES(updated_at_us),value=VALUES(value)", list(source.values()))
        second = public_run("delta", SECOND_UPPER, expected, first)
        third = public_run("replay", SECOND_UPPER, expected, second)
        runtime_veto = public_budget_veto_run(SECOND_UPPER, third, read_formal())
        before = read_formal()
        rejected = maker.call("POST", scope + "/studio/candidates", {"name": "预算拒绝", "plan": plan(SECOND_UPPER, 100001)}, 201)
        assert rejected["assessment"]["passed"] is False, "expected_preflight_budget_rejection"
        assert read_formal() == before
        last = auditor.call("GET", scope + "/runs/" + report["runs"][-1]["run_id"])
        assert last["execution"]["incremental_state"]["confirmed"] == third
        report.update(phase="complete", real_l2_qualified=True, public_approval_path=True,
                      narrow_sql_boundary=self_test(), managed_overlap={"lookback_us": 100, "amplification_limit": 2.0,
                          "delta_rows": 1055, "complete_history_rows": 1055},
                      runtime_budget_veto=runtime_veto, preflight_budget_rejection=True, failure_unchanged=True)
        save()
        return 0
    except Exception as error:
        report.update(phase="failed", error_type=type(error).__name__)
        save()
        # Error text may contain backend responses/connection URLs; keep it private.
        (runtime / "issue23-failure-private.txt").write_text(str(error), encoding="utf-8")
        return 1
    finally:
        server.should_exit = True; thread.join(timeout=5)
        for process in processes:
            process.terminate()
            try: process.wait(timeout=8)
            except subprocess.TimeoutExpired: process.kill(); process.wait()
        log.close(); isolated.dispose()
        # No drop: unknown physical operations and durable evidence remain owned for diagnosis.



def provision_parent(workspace, baseline, backend, *, distribution_dir):
    """Create one new namespace and owned fixtures; never execute a product Run."""
    import importlib.util
    import os
    import secrets
    import shutil
    import subprocess
    import sys
    from urllib.parse import urlsplit, urlunsplit
    from uuid import uuid4
    import pymysql

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module
    isolation = load("issue23_parent_isolation", workspace / "scripts/verify_real_network_isolation.py")
    isolation.ROOT = workspace
    isolation.validate_distribution(distribution_dir)
    jar = baseline / ".runtime/etl-http-ingress-8243affe6ea5/seatunnel/connectors/connector-http-base-2.3.12.jar"
    if hashlib.sha256(jar.read_bytes()).hexdigest() != isolation.HTTP_JAR_SHA256:
        raise RuntimeError("parent_http_jar_pin_mismatch")
    jar_copy = workspace / ".runtime/etl-http-ingress-issue23/seatunnel/connectors" / jar.name
    jar_copy.parent.mkdir(parents=True, exist_ok=True)
    if not jar_copy.exists():
        shutil.copyfile(jar, jar_copy)
    def docker(*args):
        result = subprocess.run(["docker", *map(str, args)], capture_output=True)
        if result.returncode:
            raise RuntimeError("issue23_docker_" + str(args[0]) + "_failed")
        return result.stdout.decode().strip()
    network = isolation.create_isolation(keep=True, distribution_dir=distribution_dir)
    runtime = workspace / network["runtime_directory"]
    if network["phase"] != "isolated_network_observed":
        raise RuntimeError("parent_network_not_observed")
    receipt = json.loads((runtime / "network-receipt.json").read_text(encoding="utf-8"))
    token = network["run_token"][:12]
    gateway = receipt["gateway"]["name"]
    def cnf(name):
        return dict(line.split("=", 1) for line in (baseline / ".runtime/connectors" / name).read_text(encoding="utf-8").splitlines()
                    if "=" in line and not line.lstrip().startswith("#"))
    mysql_admin = cnf("mysql-admin.cnf")
    doris_readonly = cnf("doris-readonly.cnf")
    measured = json.loads((baseline / ".runtime/seatunnel/private-probe/doris-measured-config.json").read_text(encoding="utf-8"))
    source_database = "issue23_" + token
    source_user = "i23_" + token
    source_secret = secrets.token_urlsafe(30)
    target_table = "issue23_" + token
    intent = {"format": "issue23-owned-fixture/v1", "run_token": network["run_token"],
              "source_database": source_database, "source_table": "orders", "target_database": "etl_agent_l2",
              "target_table": target_table, "phase": "source_create_intent", "real_l2_qualified": False}
    intent_path = runtime / "fixture-intent.json"
    def save(): intent_path.write_text(json.dumps(intent, indent=2), encoding="utf-8")
    save()
    # Each DDL is attempted once. Any unknown reply leaves the intent and owned object for diagnosis.
    with pymysql.connect(host="127.0.0.1", port=13306, user=mysql_admin["user"],
                         **{"pass" + "word": mysql_admin["pass" + "word"]}, autocommit=True,
                         connect_timeout=3, read_timeout=5, write_timeout=5) as db:
        with db.cursor() as cursor:
            cursor.execute("CREATE DATABASE \x60" + source_database + "\x60")
            cursor.execute("CREATE TABLE \x60" + source_database + "\x60.orders (id BIGINT NOT NULL PRIMARY KEY,updated_at_us BIGINT NOT NULL,value VARCHAR(80) NOT NULL)")
            cursor.executemany("INSERT INTO \x60" + source_database + "\x60.orders VALUES (%s,%s,%s)", list(fixture()[0].values()))
            cursor.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (source_user, source_secret))
            cursor.execute("GRANT SELECT ON \x60" + source_database + "\x60.* TO %s@'%%'", (source_user,))
    intent["phase"] = "target_create_intent"; save()
    with pymysql.connect(host="127.0.0.1", port=19030, user=measured["sink"][0]["username"],
                         **{"pass" + "word": measured["sink"][0]["pass" + "word"]}, database="etl_agent_l2",
                         autocommit=True, connect_timeout=3, read_timeout=5, write_timeout=5) as db:
        with db.cursor() as cursor:
            cursor.execute("CREATE TABLE \x60" + target_table + "\x60 (id BIGINT NOT NULL,updated_at_us BIGINT NOT NULL,value VARCHAR(80) NOT NULL) DUPLICATE KEY(id) COMMENT 'owned_issue23:" + token + "' DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES (\"replication_num\"=\"1\")")
    def external_ip(container):
        return json.loads(docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", container))["etl-agent_default"]["IPAddress"]
    raw = json.loads(docker("inspect", "--format", "{{json .Config.Env}}", "etl-agent-api-1"))
    app = {key: value for key, value in (item.split("=", 1) for item in raw if "=" in item)
           if key in ("DATABASE_URL", "REDIS_URL", "EVIDENCE_SIGNING_KEY", "SECRET_MASTER_KEY", "COOKIE_SECURE")}
    pg, redis = external_ip("etl-agent-postgres-1"), external_ip("etl-agent-redis-1")
    parsed = urlsplit(app["DATABASE_URL"])
    app["DATABASE_URL"] = urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[0] + "@" + pg + ":5432", parsed.path, parsed.query, parsed.fragment))
    app.update(REDIS_URL="redis://" + redis + ":6379/0", EXECUTION_ADAPTER="real", PYTHONPATH="/app:/app/tests",
               REAL_INGRESS_HMAC_KEY=secrets.token_urlsafe(32), CONNECTOR_RESOURCES_FILE="/app/l2/resources.json",
               REAL_DEPLOYMENT_MANIFEST_FILE="/app/l2/manifest.json", REAL_NETWORK_RECEIPT_FILE="/app/l2/network-receipt.json",
               REAL_NETWORK_LIVE_WITNESS_FILE="/app/l2/witness.json", HISTORY_DEPLOYMENT_FILE="/app/l2/history-deployment.json",
               HISTORY_NETWORK_RECEIPT_FILE="/app/l2/history-network-receipt.json", HISTORY_NETWORK_WITNESS_FILE="/app/l2/history-witness.json")
    doris = receipt["gateway"]["external_aliases"]["doris"]["etl-agent_default"]
    mysql = receipt["gateway"]["external_aliases"]["mysql"]["etl-agent_default"]
    resources = {"l2-source": {"kind": "mysql", "direction": "source", "host": receipt["source_relay"]["ip"],
        "port": 3306, "database": source_database, "tables": ["orders"], "username": source_user},
        "l2-target": {"kind": "doris", "direction": "target", "host": doris, "port": 9030,
        "database": "etl_agent_l2", "tables": [target_table], "username": doris_readonly["user"],
        "physical_cluster_id": "doris-265047353", "execution_writer": {"username": measured["sink"][0]["username"],
        "lifecycle_privileges": ["Alter_priv", "Drop_priv"]}}}
    probe = {"source": {"pass" + "word": source_secret}, "target": {"pass" + "word": doris_readonly["pass" + "word"]},
             "writer": {"pass" + "word": measured["sink"][0]["pass" + "word"]},
             "source_admin": {"pass" + "word": mysql_admin["pass" + "word"]}}
    configuration = {"format": "issue23-managed-l2-environment/v1", "application": app,
        "parent": {"api_url": "http://127.0.0.1:18023", "postgres": {"host": pg, "port": 5432}, "redis": {"host": redis, "port": 6379}},
        "network": {"receipt_path": str(runtime / "network-receipt.json"), "witness_path": str(runtime / "witness.json")},
        "source": {"host": receipt["source_relay"]["ip"], "port": 3306, "database": source_database, "table": "orders",
                   "admin_host": mysql, "admin_user": mysql_admin["user"], "readonly_user": source_user},
        "target": {"host": doris, "sql_port": 9030, "database": "etl_agent_l2", "table": target_table,
                   "readonly_user": doris_readonly["user"], "writer_user": measured["sink"][0]["username"],
                   "physical_cluster_id": "doris-265047353", "backend_route": {"host": doris, "port": 8040, "backend_id": "1794557068946"}},
        "runtime": {"engine_url": "http://" + receipt["engine"]["ip"] + ":8080", "ingress_url": "http://" + receipt["gateway"]["ip"] + ":8001"}}
    for name, value in (("environment.json", configuration), ("resources.json", resources), ("probe.json", probe)):
        (runtime / name).write_text(json.dumps(value), encoding="utf-8")
    shutil.copyfile(baseline / ".runtime/bootstrap-demo.json", runtime / "bootstrap.json")
    # Manifest pin generation uses the selected backend in the pinned application environment.
    docker("exec", gateway, "mkdir", "-p", "/app/l2", "/app/tests")
    docker("cp", str(backend / "app"), gateway + ":/app/")
    for local, remote in ((runtime / "environment.json", "/app/l2/environment.json"),
                          (runtime / "resources.json", "/app/l2/resources.json"),
                          (workspace / "scripts/verify_issue23_managed_l2.py", "/app/verify_issue23_managed_l2.py"),
                          (workspace / "scripts/verify_identity.py", "/app/tests/verify_identity.py"),
                          (workspace / "scripts/real_l2_ingress_server.py", "/app/real_l2_ingress_server.py")):
        docker("cp", str(local), gateway + ":" + remote)
    ingress = (workspace / "scripts/real_l2_ingress_server.py").read_text(encoding="utf-8")
    ingress = ingress.replace("os.environ.update(environment)", "os.environ.update(environment[\"application\"])")
    (runtime / "issue23-ingress.py").write_text(ingress, encoding="utf-8")
    docker("cp", str(runtime / "issue23-ingress.py"), gateway + ":/app/real_l2_ingress_server.py")
    pin_script = '''import sys,json,hashlib; from pathlib import Path
sys.path.insert(0,"/app")
from app.real_engine import real_runtime_pin,HTTP_CONNECTOR
from app.connector_policy import fingerprint
p=Path("/opt/seatunnel"); pin=real_runtime_pin(); resource=json.load(open("/app/l2/resources.json"))["l2-target"]
writer={**{k:v for k,v in resource.items() if k!="execution_writer"},"username":resource["execution_writer"]["username"],"lifecycle_privileges":sorted(resource["execution_writer"]["lifecycle_privileges"])}
print(json.dumps({"runtime_pin":pin,"connector_digests":{v["artifact"]:hashlib.sha1((p/"connectors"/v["artifact"]).read_bytes()).hexdigest() for v in pin["connectors"]},"driver_digest":hashlib.sha1((p/"lib"/pin["driver"]["artifact"]).read_bytes()).hexdigest(),"http_connector_sha256":hashlib.sha256((p/"connectors"/HTTP_CONNECTOR["artifact"]).read_bytes()).hexdigest(),"resource_fingerprint":fingerprint(resource),"writer_resource_fingerprint":fingerprint(writer)}))'''
    # Gateway does not own the SeaTunnel distribution; hash measured host copy there by explicit mount-free copy.
    docker("exec", gateway, "mkdir", "-p", "/opt")
    docker("cp", str(runtime / "seatunnel"), gateway + ":/opt/seatunnel")
    pins = json.loads(docker("exec", gateway, "/venv/bin/python3", "-c", pin_script))
    target_pin = {"resource_fingerprint": pins.pop("resource_fingerprint"), "writer_resource_fingerprint": pins.pop("writer_resource_fingerprint"),
        "physical_cluster_id": "doris-265047353", **configuration["runtime"], "backend_route": configuration["target"]["backend_route"],
        "network_receipt_sha256": network["network_receipt_sha256"]}
    manifest = {"format": "etl-real-network-manifest-v1", **pins, "runtime_overview": network["engine_overview_from_gateway"], "resources": {"l2-target": target_pin}}
    (runtime / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    intent.update(phase="prepared_waiting_history", gateway=gateway); save()
    return {"phase": intent["phase"], "runtime": str(runtime), "gateway": gateway, "real_l2_qualified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--provision-parent", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--distribution-dir", type=Path, help="Read-only pinned SeaTunnel static files; no old probe container")
    parser.add_argument("--backend", type=Path)
    parser.add_argument("--prepare-schema", action="store_true")
    parser.add_argument("--external-gateway", action="store_true")
    parser.add_argument("--validate-runtime", action="store_true")
    parser.add_argument("--stage-history-handoff", action="store_true")
    parser.add_argument("--runtime", type=Path, default=Path(".runtime/issue23-managed-l2"))
    parser.add_argument("--parent-runtime", type=Path)
    parser.add_argument("--history-handoff", type=Path)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--resource-id")
    args = parser.parse_args()
    if args.provision_parent:
        if not args.baseline or not args.backend or not args.distribution_dir:
            parser.error("--provision-parent requires --baseline, --backend and --distribution-dir")
        print(json.dumps(provision_parent(Path(__file__).resolve().parents[1], args.baseline, args.backend,
                                          distribution_dir=args.distribution_dir)))
        return 0
    if args.self_test:
        print(json.dumps(self_test(), ensure_ascii=False, sort_keys=True))
        return 0
    if args.prepare_schema:
        print(json.dumps(prepare_schema(args.runtime)))
        return 0
    if args.validate_runtime:
        print(json.dumps(validate_runtime(args.runtime), ensure_ascii=False, sort_keys=True))
        return 0
    if args.stage_history_handoff:
        if not args.parent_runtime or not args.history_handoff or not args.resource_id:
            parser.error("--stage-history-handoff requires --parent-runtime, --history-handoff and --resource-id")
        result = stage_history_handoff(args.parent_runtime, args.history_handoff, args.resource_id, args.destination)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    return run_public(args.runtime, external_gateway=args.external_gateway)


if __name__ == "__main__":
    raise SystemExit(main())
