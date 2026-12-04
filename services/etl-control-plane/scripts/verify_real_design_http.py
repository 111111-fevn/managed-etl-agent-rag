"""Opt-in #18/#22 real managed-model acceptance through public HTTP + isolated PG.

Needs an initialized PostgreSQL baseline with a frozen MySQL→Doris plan, private
identity JSON, connector/SecretProvider deployment environment and authorized model
JSON. No model answer injection, provider patching, demo fallback or execution.
"""
import argparse
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4

from acceptance_http import AcceptanceFailure, SafeClient, require
from verify_real_model_endpoint import load_authorized, SafeFailure

STAGE = "configuration"


def stage(value):
    global STAGE
    STAGE = value
    print(json.dumps({"stage": value}), flush=True)


def configure(credentials, primary, secondary):
    endpoint, key = load_authorized(credentials)
    entries = [{"id": name, "label": model, "model": model, "base_url": endpoint,
                "api_key_env": "REAL_ACCEPTANCE_MODEL_KEY", "timeout_seconds": 120, "max_retries": 0}
               for name, model in (("real-primary", primary), ("real-secondary", secondary),
                                   ("real-unavailable", "__real_acceptance_missing_model__"))]
    os.environ["REAL_ACCEPTANCE_MODEL_KEY"] = key
    os.environ["DESIGN_MODEL_PROFILES_JSON"] = json.dumps(entries)
    return endpoint, key


@contextmanager
def fresh_api(schema, port):
    # Fresh interpreter has no graph/provider memory. Only original PG checkpoint
    # and managed profile environment are shared; no model reply or plan is passed.
    code = """
from app import main
from app.connector_policy import ResourcePolicy
from app.evidence_signing import EvidenceSigner
from app.managed_secrets import SecretProvider
import uvicorn
import os
main.app.state.connector_policy = ResourcePolicy()
main.app.state.secret_provider = SecretProvider()
main.app.state.evidence_signer = EvidenceSigner()
uvicorn.run(main.app, host='127.0.0.1', port=int(os.environ['REAL_ACCEPTANCE_PORT']), lifespan='off', log_level='critical', access_log=False)
"""
    environment = dict(os.environ, PGOPTIONS="-csearch_path=" + schema, REAL_ACCEPTANCE_PORT=str(port))
    process = subprocess.Popen([sys.executable, "-c", code], env=environment,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            require(process.poll() is None, "fresh_api_exited")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/openapi.json", timeout=.2): break
            except OSError: time.sleep(.05)
        else: raise AcceptanceFailure("fresh_api_not_ready")
        yield
    finally:
        process.terminate()
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)


def requirement(plan):
    """Explicit synthetic business choices, not a provider response or sample data."""
    text = ("创建有界全量 ETL（bounded_full），不允许空输入发布。源连接/元数据/表为 "
            + json.dumps(plan["source"], ensure_ascii=False) + "；目标为 "
            + json.dumps(plan["target"], ensure_ascii=False) + "。字段按以下源→目标对应原值直接复制："
            + json.dumps([[m["source"], m["target"]] for m in plan["mappings"]], ensure_ascii=False)
            + "。仅使用 mysql.read 与 doris.write。必须保留以下质量规则："
            + json.dumps(plan.get("quality", []), ensure_ascii=False)
            + "。明确预算为 " + json.dumps(plan["budget"])
            + "。清洗为 " + json.dumps(plan.get("cleaning", []), ensure_ascii=False)
            + "；业务过滤为 " + json.dumps(plan.get("filters", []), ensure_ascii=False)
            + "。不做增量，不添加派生字段、不自行改资源、预算、质量或过滤。业务信息如仍不明确请继续提问。")
    require(len(text) <= 2000, "synthetic_requirement_too_long")
    return text


def assert_repair_gates(history):
    """Every actual repair proposal must carry all seven deterministic gate results."""
    required = {"syntax", "resources", "tools", "budget", "mapping", "schema", "quality"}
    for record in history:
        if record.get("after") is None:
            continue  # Questions/model failures do not contain a proposed plan.
        assessment = record.get("assessment")
        require(isinstance(assessment, dict), "repair_skipped_gates")
        gates = assessment.get("gates")
        require(isinstance(gates, list), "repair_skipped_gates")
        names = {gate.get("gate") for gate in gates
                 if isinstance(gate, dict) and isinstance(gate.get("gate"), str)}
        require(required <= names, "repair_skipped_gates")


def observe(workflow, profile):
    require(workflow.get("profile_id") == profile, "workflow_profile_mismatch")
    source = workflow.get("model_source") or {}
    require(source.get("source") == "managed_secret" and source.get("fallback") is False,
            "unexpected_model_source")
    if workflow.get("status") == "failed":
        code = (workflow.get("failure") or {}).get("code")
        safe_codes = {"model_unavailable", "model_output_invalid", "model_response_too_large",
                      "model_not_configured", "model_profile_invalid", "model_profile_scope_invalid", "model_profile_unknown"}
        suffix = ":" + code if code in safe_codes else ""
        raise AcceptanceFailure("real_workflow_failed" + suffix)


def compare_plan(expected, actual):
    # JSON schema default/null normalization belongs to the server. Compare exact
    # business choices; mapping/rule ordering carries no change in meaning here.
    defaults = {"allow_empty": False, "incremental": None}
    for key in ("source", "target", "budget", "mode", "allow_empty", "incremental"):
        require(actual.get(key, defaults.get(key)) == expected.get(key, defaults.get(key)),
                "generated_business_choice_changed_" + key)
    for key in ("mappings", "quality", "filters", "cleaning", "tools"):
        canonical = lambda items: sorted(json.dumps(item, sort_keys=True) for item in items)
        require(canonical(actual.get(key, [])) == canonical(expected.get(key, [])), "generated_rules_changed")


def freeze(client, scope, workflow, expected):
    require(workflow.get("status") == "ready" and workflow.get("candidate_id"), "model_requires_more_clarification")
    candidate = client.call("GET", scope + "/studio/candidates/" + workflow["candidate_id"])
    require(candidate["assessment"]["passed"] is True and all(g["passed"] for g in candidate["assessment"]["gates"]), "generated_gates_failed")
    compare_plan(expected, candidate["assessment"]["normalized_plan"])
    frozen = client.call("POST", scope + "/versions", {"candidate_id": candidate["id"], "expected_revision": candidate["revision"]}, 201)
    require(frozen["frozen"]["normalized_plan"] == candidate["assessment"]["normalized_plan"], "freeze_changed_plan")
    path = scope + "/versions/" + frozen["id"]
    client.call("PATCH", path, {"name": "不可原地修改"}, 409)
    after = client.call("GET", path)
    require(after["bundle_sha256"] == frozen["bundle_sha256"] and after["frozen"] == frozen["frozen"], "frozen_version_changed")
    return {"version_id": frozen["id"], "bundle_sha256": frozen["bundle_sha256"],
            "gates": [{"gate": g["gate"], "passed": g["passed"]} for g in candidate["assessment"]["gates"]]}


def repair_gate_observations(history):
    """Non-vacuous, safe proof from actual public repair-history proposals."""
    assert_repair_gates(history)
    proposals = [record for record in history if record.get("after") is not None]
    require(bool(proposals), "real_repair_proposal_not_observed")
    names = {"syntax", "resources", "tools", "budget", "mapping", "schema", "quality"}
    return [{"attempt": record.get("attempt"), "outcome": record.get("outcome"),
             "gates": [{"gate": gate["gate"], "passed": gate.get("passed") is True}
                       for gate in record["assessment"]["gates"] if gate.get("gate") in names]}
            for record in proposals]


def repair_scenario(maker, path, body, plan):
    stage("real_bounded_repair")
    # Exact over-budget user choice is intentionally invalid at deterministic
    # budget gate. The real model may ask for clarification; do not inject a plan.
    invalid_plan = deepcopy(plan)
    invalid_plan["budget"]["max_rows"] = 100001
    invalid_requirement = requirement(invalid_plan)
    blocked = maker.call("POST", path, dict(body, name="真实模型有限修复", requirement=invalid_requirement), 201)
    observe(blocked, "real-primary")
    require(blocked["status"] == "blocked" and not blocked["candidate_id"], "repair_seed_not_blocked")
    require(any(g["gate"] == "budget" and not g["passed"] for g in blocked["assessment"]["gates"]), "budget_gate_not_observed")
    outcomes = []
    for attempt in (1, 2):
        blocked = maker.call("POST", path + "/" + blocked["id"] + "/repair",
                             {"expected_revision": blocked["revision"], "profile_id": "real-secondary"})
        observe(blocked, "real-secondary")
        require(blocked["repair_count"] == attempt and not blocked["candidate_id"], "repair_count_or_candidate_invalid")
        outcomes.append({"attempt": attempt, "status": blocked["status"], "outcome": blocked["repair_history"][-1]["outcome"]})
        if blocked["status"] == "human_required":
            # Public human confirmation keeps the actual original model plan; it
            # does not manufacture a model answer or bypass the budget gate.
            original = deepcopy(blocked["plan"])
            require(original["budget"] == invalid_plan["budget"], "protected_plan_changed_before_confirmation")
            blocked = maker.call("POST", path + "/" + blocked["id"] + "/clarify",
                {"expected_revision": blocked["revision"], "plan": original,
                 "answer": "保留当前方案用于审查门禁冲突；不授权提高平台上限、改预算或降低质量要求，也不执行。"})
            observe(blocked, "real-secondary")
            require(blocked["repair_count"] == attempt, "human_confirmation_reset_repair_count")
        require(blocked["status"] in ("blocked", "repair_exhausted"), "repair_needs_further_business_decision")
        require(blocked["plan"]["budget"] == invalid_plan["budget"], "repair_changed_budget_without_approval")
        assert_repair_gates(blocked["repair_history"])
    maker.call("POST", path + "/" + blocked["id"] + "/repair", {"expected_revision": blocked["revision"]}, 409)
    reloaded = maker.call("GET", path + "/" + blocked["id"])
    require(reloaded["repair_count"] == 2, "repair_cap_not_persistent")
    return outcomes, reloaded


def run(args):
    endpoint, key = configure(args.credentials, args.primary_model, args.secondary_model)
    identity = json.loads(args.identity.read_text(encoding="utf-8-sig"))
    forbidden = [key, endpoint] + [a["password"] for a in identity["accounts"].values()]
    from isolated_api_fixture import isolated_api
    with isolated_api("real_design", args.port) as (_, schema):
        url = f"http://127.0.0.1:{args.port}"
        maker = SafeClient(url, forbidden).login(identity)
        scope = f"/api/tenants/{identity['tenant_id']}/projects/{identity['project_id']}"
        path = scope + "/studio/workflows"
        stage("managed_profiles")
        profiles = maker.call("GET", scope + "/studio/model-profiles")
        for profile in profiles:
            require(profile["source"] == "managed_secret" and profile["fallback"] is False, "profile_not_managed")
        require({p["model"] for p in profiles} == {args.primary_model, args.secondary_model, "__real_acceptance_missing_model__"}, "profile_model_mismatch")
        baseline = maker.call("GET", scope + "/versions")
        require(bool(baseline), "baseline_version_missing")
        version = maker.call("GET", scope + "/versions/" + baseline[0]["id"])
        plan = deepcopy(version["frozen"]["normalized_plan"])
        require(plan["mode"] == "bounded_full", "baseline_must_be_bounded_full")
        refs = []
        for side in ("source", "target"):
            profile = maker.call("POST", scope + "/connections/" + plan[side]["connection_id"] + "/probe", {}, 201)
            plan[side]["profile_id"] = profile["id"]
            refs.append({"profile_id": profile["id"], "table": plan[side]["table"]})
        complete = requirement(plan)
        runs_before = maker.call("GET", scope + "/runs")
        body = {"name": "真实模型缺参恢复", "metadata": refs, "profile_id": "real-primary",
                "requirement": "我需要把所选源表集成到目标表，但映射、业务质量要求与预算尚未决定。请先澄清这些必要业务参数，不要猜测。"}
        if args.scenario == "repair-only":
            outcomes, reloaded = repair_scenario(maker, path, body, plan)
            observations = repair_gate_observations(reloaded["repair_history"])
            require(maker.call("GET", scope + "/runs") == runs_before, "design_created_execution_run")
            SafeClient(url, forbidden).login(identity, "auditor").call("GET", scope + "/evidence")
            stage("complete")
            return {"level": "L2-real-model-public-http-real-postgresql", "scenario": "repair-only",
                    "models": [args.primary_model, args.secondary_model], "fallback": False,
                    "repair": outcomes, "repair_cap": reloaded["repair_count"], "third_repair_http_status": 409,
                    "repair_gate_observations": observations,
                    "checks": ["real-primary-generated-blocked-seed", "real-secondary-profile-repair",
                               "every-actual-proposal-complete-seven-gates", "nonempty-real-proposal-proof",
                               "protected-budget-preserved", "persistent-cap-two", "no-execution-run", "public-response-secret-scan"]}
        stage("real_missing_parameters")
        interrupted = maker.call("POST", path, body, 201)
        observe(interrupted, "real-primary")
        require(interrupted["status"] == "interrupted" and interrupted["questions"] and interrupted["candidate_id"] is None,
                "missing_parameters_did_not_interrupt")
        require(maker.call("GET", path + "/" + interrupted["id"])["revision"] == interrupted["revision"], "checkpoint_revision_changed")
        # Public wrong-project request with a real membership distinguishes object
        # ownership (404) from missing role (403), without inspecting ORM state.
        admin = SafeClient(url, forbidden).login(identity, "admin")
        tenant = "/api/tenants/" + identity["tenant_id"]
        foreign = admin.call("POST", tenant + "/projects", {"name": "真实恢复隔离", "slug": "real-" + uuid4().hex[:12]}, 201)
        foreign_scope = tenant + "/projects/" + foreign["id"]
        admin.call("PUT", foreign_scope + "/members/" + identity["accounts"]["maker"]["id"], {"roles": ["maker"]})
        maker.call("POST", foreign_scope + "/studio/workflows/" + interrupted["id"] + "/resume",
                   {"expected_revision": interrupted["revision"], "answer": "错误项目"}, 404)
        maker.call("POST", path + "/" + interrupted["id"] + "/resume",
                   {"expected_revision": interrupted["revision"] + 1, "answer": "错误修订"}, 409)
        stage("fresh_process_checkpoint_resume")
        with fresh_api(schema, args.restart_port):
            fresh = SafeClient(f"http://127.0.0.1:{args.restart_port}", forbidden).login(identity)
            persisted = fresh.call("GET", path + "/" + interrupted["id"])
            require(persisted["status"] == "interrupted" and persisted["questions"] == interrupted["questions"]
                    and persisted["revision"] == interrupted["revision"], "fresh_process_checkpoint_mismatch")
            resumed = fresh.call("POST", path + "/" + interrupted["id"] + "/resume",
                                 {"expected_revision": persisted["revision"], "answer": complete})
            observe(resumed, "real-primary")
            require(resumed["id"] == interrupted["id"] and resumed["revision"] > interrupted["revision"], "new_workflow_instead_of_resume")
            first = freeze(fresh, scope, resumed, plan)
            require(any(item.get("questions") == interrupted["questions"] and item.get("answer") == complete
                        for item in resumed.get("conversation_history", [])), "conversation_history_missing")
        stage("real_second_profile_complete_requirement")
        second_workflow = maker.call("POST", path, dict(body, name="第二真实模型完整需求", requirement=complete, profile_id="real-secondary"), 201)
        observe(second_workflow, "real-secondary")
        second = freeze(maker, scope, second_workflow, plan)
        require(first["version_id"] != second["version_id"], "new_design_reused_frozen_version")
        outcomes, reloaded = repair_scenario(maker, path, body, plan)
        stage("real_upstream_rejection_no_fallback")
        unavailable = maker.call("POST", path, dict(body, name="真实上游不存在模型明确失败", requirement=complete,
                                                  profile_id="real-unavailable"), 201)
        require(unavailable["status"] == "failed" and unavailable["failure"] == {"code": "model_unavailable"}
                and unavailable["candidate_id"] is None and unavailable["plan"] is None, "upstream_failure_not_explicit")
        require(unavailable["model_source"]["fallback"] is False, "upstream_failure_fell_back")
        persisted_failure = maker.call("GET", path + "/" + unavailable["id"])
        require(persisted_failure["status"] == "failed" and persisted_failure["candidate_id"] is None, "failure_not_persisted")
        require(maker.call("GET", scope + "/runs") == runs_before, "design_created_execution_run")
        # Scan public audit projection too, never print raw evidence or conversation.
        auditor = SafeClient(url, forbidden).login(identity, "auditor")
        auditor.call("GET", scope + "/evidence")
        stage("complete")
        return {"level": "L2-real-model-public-http-real-postgresql", "models": [args.primary_model, args.secondary_model],
                "fallback": False, "first": first, "second": second, "repair": outcomes, "repair_cap": reloaded["repair_count"],
                "checks": ["missing-parameters-interrupt", "same-workflow-fresh-process-resume", "wrong-project-404", "stale-revision-409",
                           "two-managed-real-models", "deterministic-gates", "immutable-versions", "real-upstream-rejection-no-fallback",
                           "no-execution-run", "public-response-secret-scan"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--primary-model", default="step-3.5-flash")
    parser.add_argument("--secondary-model", default="step-3.7-flash")
    parser.add_argument("--scenario", choices=("full", "repair-only"), default="full")
    parser.add_argument("--diagnose-shapes", action="store_true", help="Observe only safe response shape; never persist raw output")
    parser.add_argument("--port", type=int, default=18118)
    parser.add_argument("--restart-port", type=int, default=18119)
    args = parser.parse_args()
    from model_diagnostics import observe_provider_shapes
    shapes = []
    try:
        with observe_provider_shapes() if args.diagnose_shapes else nullcontext(shapes) as shapes:
            result = run(args)
    except (AcceptanceFailure, SafeFailure) as error:
        result = {"level": "L2-real-model", "stage": STAGE, "passed": False,
                  "error": error.code if isinstance(error, AcceptanceFailure) else error.result["error"]}
        if isinstance(error, AcceptanceFailure) and error.status: result["http_status"] = error.status
    except Exception:
        result = {"level": "L2-real-model", "stage": STAGE, "passed": False, "error": "acceptance_failed"}
    else: result["passed"] = True
    if args.diagnose_shapes: result["model_response_shapes"] = shapes
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["passed"] else 1


if __name__ == "__main__": sys.exit(main())
