"""Langfuse v2 Agent Evaluation uploader & local experiment artifact builder.

Reads `comparison_report.json`, `traces.jsonl` (and optional `ragas_report.json`) from a
benchmark run directory, builds sanitized Langfuse Dataset + DatasetItems + Experiment Run
+ Scores payloads, writes `langfuse_export.json` locally, and pushes to Langfuse when
`LANGFUSE_ENABLED=true` and valid `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` are configured.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Any

from _env_utils import load_root_dotenv as _load_root_dotenv


def _finite_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _normalize_dataset_name(dataset_version: str) -> str:
    cleaned = str(dataset_version or "v1").strip()
    if cleaned.startswith("generation-"):
        cleaned = cleaned[len("generation-") :]
    return f"etl-agent-generation-{cleaned}"


def build_langfuse_payload(run_dir: Path) -> dict[str, Any]:
    comparison = json.loads((run_dir / "comparison_report.json").read_text(encoding="utf-8"))
    traces = [
        json.loads(line)
        for line in (run_dir / "traces.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ragas_path = run_dir / "ragas_report.json"
    ragas = json.loads(ragas_path.read_text(encoding="utf-8")) if ragas_path.exists() else None

    dataset_name = _normalize_dataset_name(comparison["dataset_version"])
    run_id = comparison["run_id"]
    experiments: dict[str, list[dict[str, Any]]] = {"none": [], "external_rag": []}
    dataset_items_by_case: dict[str, dict[str, Any]] = {}

    for row in traces:
        case_id = row["case_id"]
        if case_id not in dataset_items_by_case:
            dataset_items_by_case[case_id] = {
                "id": f"{dataset_name}:{case_id}",
                "case_id": case_id,
                "input": {"case_id": case_id, "source_kind": row["source_kind"], "variant": row["variant"]},
                "metadata": {"source_kind": row["source_kind"], "variant": row["variant"]},
            }
        mode = row.get("knowledge_mode", "none")
        experiments.setdefault(mode, []).append(
            {
                "case_id": case_id,
                "dataset_item_id": f"{dataset_name}:{case_id}",
                "run_name": f"{run_id}:{mode}",
                "metadata": {
                    "source_kind": row["source_kind"],
                    "variant": row["variant"],
                    "knowledge_mode": mode,
                    "real_model": comparison["real_model"],
                    "retrieval_mode": row.get("retrieval_mode"),
                    "rerank_mode": row.get("rerank_mode"),
                    "citation_refs": [c.get("ref_id") for c in (row.get("citations") or [])],
                },
                "scores": {
                    "first_correct": 1.0 if row.get("first_correct") else 0.0,
                    "final_correct": 1.0 if row.get("final_correct") else 0.0,
                    "repair_count": _finite_float(row.get("repair_count"), 0.0),
                    "retrieval_ms": _finite_float(row.get("retrieval_ms"), 0.0),
                    "citation_count": _finite_float(row.get("citation_count"), 0.0),
                },
            }
        )

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "dataset_name": dataset_name,
        "dataset_items": list(dataset_items_by_case.values()),
        "run_id": run_id,
        "real_model": comparison["real_model"],
        "summary_scores": {
            "none": {
                "first_accuracy": comparison["none_summary"]["first_accuracy"],
                "final_accuracy": comparison["none_summary"]["final_accuracy"],
            },
            "external_rag": {
                "first_accuracy": comparison["external_rag_summary"]["first_accuracy"],
                "final_accuracy": comparison["external_rag_summary"]["final_accuracy"],
                "avg_retrieval_ms": comparison["avg_retrieval_ms"],
                "cases_with_knowledge": comparison["external_rag_summary"]["knowledge_summary"]["cases_with_knowledge"],
            },
            "ragas": (ragas or {}).get("ragas_live", {}).get("scores") or {},
            "offline_retrieval": (ragas or {}).get("offline_retrieval_metrics") or {},
        },
        "experiments": experiments,
    }


def push_to_langfuse(payload: dict[str, Any]) -> dict[str, Any]:
    enabled = os.environ.get("LANGFUSE_ENABLED", "false").lower() == "true"
    host = (
        os.environ.get("LANGFUSE_HOST_EXTERNAL", "").strip()
        or os.environ.get("LANGFUSE_HOST", "http://127.0.0.1:13000").strip()
    )
    pub = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    sec = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()

    if not (enabled and pub and sec):
        return {
            "pushed": False,
            "reason": "LANGFUSE_ENABLED 未开启或未配置 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY，已生成标准本地导出 langfuse_export.json",
        }

    try:
        from langfuse import Langfuse  # type: ignore
    except ImportError as exc:
        return {
            "pushed": False,
            "reason": f"未安装 langfuse 可选依赖（pip install -e './evals[langfuse]'）：{exc}",
        }

    try:
        client = Langfuse(public_key=pub, secret_key=sec, host=host)
        dataset_name = payload["dataset_name"]
        try:
            client.create_dataset(
                name=dataset_name,
                description="Managed ETL-Agent 20-case Generation Benchmark (none vs external_rag)",
                metadata={"real_model": payload["real_model"]},
            )
        except Exception:
            pass

        # Ensure dataset items exist (idempotent by item id) and index them for experiment run linking.
        sdk_items: dict[str, Any] = {}
        for d_item in payload.get("dataset_items") or []:
            try:
                created = client.create_dataset_item(
                    dataset_name=dataset_name,
                    id=d_item["id"],
                    input=d_item["input"],
                    metadata=d_item["metadata"],
                )
                sdk_items[d_item["id"]] = created
            except Exception:
                pass

        pushed_traces = 0
        linked_runs = 0
        for mode, items in payload["experiments"].items():
            for item in items:
                trace = client.trace(
                    name=f"benchmark.{mode}.{item['case_id']}",
                    session_id=f"{payload['run_id']}:{mode}",
                    metadata=item["metadata"],
                )
                for score_name, score_val in item["scores"].items():
                    trace.score(name=score_name, value=_finite_float(score_val))
                ds_item = sdk_items.get(item.get("dataset_item_id"))
                if ds_item is not None and hasattr(ds_item, "link"):
                    try:
                        ds_item.link(
                            trace,
                            run_name=item["run_name"],
                            run_metadata={"knowledge_mode": mode, "real_model": payload["real_model"]},
                        )
                        linked_runs += 1
                    except Exception:
                        pass
                pushed_traces += 1
        client.flush()
        return {
            "pushed": True,
            "host": host,
            "dataset_name": dataset_name,
            "dataset_items_created": len(sdk_items),
            "pushed_traces": pushed_traces,
            "linked_runs": linked_runs,
        }
    except Exception as exc:
        return {
            "pushed": False,
            "reason": f"Langfuse 推送异常（已保留本地导出 langfuse_export.json）：{exc.__class__.__name__}: {exc}",
        }


def main() -> int:
    _load_root_dotenv()
    parser = argparse.ArgumentParser(description="Export and optionally push Agent evaluation traces/scores to Langfuse.")
    parser.add_argument("--run-dir", required=True, help="Directory containing comparison_report.json and traces.jsonl")
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    payload = build_langfuse_payload(run_dir)
    push_status = push_to_langfuse(payload)
    export_doc = {**payload, "langfuse_push": push_status}
    (run_dir / "langfuse_export.json").write_text(
        json.dumps(export_doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(
        f"[OK] Wrote Langfuse Agent eval export to {run_dir / 'langfuse_export.json'} "
        f"(pushed={push_status['pushed']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
