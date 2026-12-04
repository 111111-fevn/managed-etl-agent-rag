"""RAG evaluation runner: deterministic offline retrieval metrics + live RAGAS judge scoring.

Always computes zero-key deterministic retrieval metrics (Hit@K, MRR, KeywordRecall,
CitationCoverage, SourceKindDiversity, AvgRetrievalMs) over `ragas_dataset.jsonl`.

When `ragas` + `langchain_openai` are installed AND `RAGAS_LLM_BASE_URL`, `RAGAS_LLM_API_KEY`,
`RAGAS_LLM_MODEL`, `RAGAS_EMBEDDING_BASE_URL`, `RAGAS_EMBEDDING_MODEL` are configured in env
(or root `.env`), automatically runs real RAGAS metrics (`context_precision`, `context_recall`,
`faithfulness`).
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


def compute_offline_retrieval_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"total_cases": 0}
    hit_at_k = 0
    mrr_total = 0.0
    target_hit_at_k = 0
    target_mrr_total = 0.0
    target_cases = 0
    keyword_recalls: list[float] = []
    target_recalls: list[float] = []
    context_counts: list[int] = []
    latencies: list[float] = []
    source_kinds: dict[str, int] = {}
    response_sources: dict[str, int] = {}

    for row in rows:
        contexts = list(row.get("retrieved_contexts") or [])
        keywords = [str(k).lower() for k in (row.get("expected_keywords") or []) if str(k).strip()]
        target_kws = [str(k).lower() for k in (row.get("target_keywords") or []) if str(k).strip()]
        context_counts.append(len(contexts))
        latencies.append(float(row.get("retrieval_ms") or 0.0))
        for sk in row.get("retrieved_source_kinds") or []:
            source_kinds[sk] = source_kinds.get(sk, 0) + 1
        src_tag = str(row.get("response_source") or "unknown")
        response_sources[src_tag] = response_sources.get(src_tag, 0) + 1

        first_hit_rank = None
        matched_keywords: set[str] = set()
        first_target_rank = None
        matched_targets: set[str] = set()
        for rank, ctx in enumerate(contexts, start=1):
            low = ctx.lower()
            rank_hits = [kw for kw in keywords if kw in low]
            if rank_hits:
                matched_keywords.update(rank_hits)
                if first_hit_rank is None:
                    first_hit_rank = rank
            if target_kws:
                t_hits = [kw for kw in target_kws if kw in low]
                if t_hits:
                    matched_targets.update(t_hits)
                    if first_target_rank is None:
                        first_target_rank = rank
        if first_hit_rank is not None:
            hit_at_k += 1
            mrr_total += 1.0 / first_hit_rank
        keyword_recalls.append(len(matched_keywords) / max(len(keywords), 1))

        if target_kws:
            target_cases += 1
            if first_target_rank is not None:
                target_hit_at_k += 1
                target_mrr_total += 1.0 / first_target_rank
            target_recalls.append(len(matched_targets) / len(target_kws))

    n = len(rows)
    return {
        "total_cases": n,
        "cases_with_context_rate": round(sum(1 for c in context_counts if c > 0) / n, 4),
        "avg_contexts_per_case": round(sum(context_counts) / n, 2),
        "hit_at_k": round(hit_at_k / n, 4),
        "mrr": round(mrr_total / n, 4),
        "avg_keyword_recall": round(sum(keyword_recalls) / n, 4),
        "target_hit_at_k": round(target_hit_at_k / target_cases, 4) if target_cases else None,
        "target_mrr": round(target_mrr_total / target_cases, 4) if target_cases else None,
        "avg_target_recall": round(sum(target_recalls) / target_cases, 4) if target_cases else None,
        "avg_retrieval_ms": round(sum(latencies) / n, 2),
        "source_kind_distribution": source_kinds,
        "response_source_distribution": response_sources,
    }


def _select_live_ragas_metrics(rows: list[dict[str, Any]]) -> tuple[bool, str | None]:
    """Return (enable_faithfulness, skip_reason) so expected_proxy rows never produce invalid Faithfulness scores."""
    sources = {str(row.get("response_source") or "unknown") for row in rows}
    if sources and sources == {"actual_generated_plan"}:
        return True, None
    return (
        False,
        f"样本 response_source={sorted(sources)} 非真实生成输出，已跳过 Faithfulness 以避免用参考答案伪造忠实度分数",
    )


def run_live_ragas(rows: list[dict[str, Any]]) -> dict[str, Any]:
    llm_base = os.environ.get("RAGAS_LLM_BASE_URL", "").strip()
    llm_key = os.environ.get("RAGAS_LLM_API_KEY", "").strip()
    llm_model = os.environ.get("RAGAS_LLM_MODEL", "").strip()
    emb_base = os.environ.get("RAGAS_EMBEDDING_BASE_URL", "").strip() or llm_base
    emb_key = os.environ.get("RAGAS_EMBEDDING_API_KEY", "").strip() or llm_key
    emb_model = os.environ.get("RAGAS_EMBEDDING_MODEL", "").strip()
    eval_faithfulness, faithfulness_skip_reason = _select_live_ragas_metrics(rows)

    if not (llm_base and llm_key and llm_model and emb_model):
        res: dict[str, Any] = {
            "ragas_judge_configured": False,
            "ragas_executed": False,
            "reason": "未配置 RAGAS_LLM_BASE_URL / RAGAS_LLM_API_KEY / RAGAS_LLM_MODEL / RAGAS_EMBEDDING_MODEL，已输出确定性离线检索指标并就绪 RAGAS 数据集",
            "faithfulness_eligible": eval_faithfulness,
            "scores": {},
        }
        if faithfulness_skip_reason:
            res["faithfulness_skipped_reason"] = faithfulness_skip_reason
        return res

    try:
        from langchain_openai import ChatOpenAI, OpenAIEmbeddings  # type: ignore
        from ragas import EvaluationDataset, SingleTurnSample, evaluate  # type: ignore
        from ragas.embeddings import LangchainEmbeddingsWrapper  # type: ignore
        from ragas.llms import LangchainLLMWrapper  # type: ignore
        from ragas.metrics import Faithfulness, LLMContextPrecisionWithReference, LLMContextRecall  # type: ignore
    except ImportError as exc:
        return {
            "ragas_judge_configured": True,
            "ragas_executed": False,
            "faithfulness_eligible": eval_faithfulness,
            "reason": f"未安装 ragas 可选依赖（pip install -e './evals[ragas]'）：{exc}",
            "scores": {},
        }

    try:
        samples = [
            SingleTurnSample(
                user_input=row["user_input"],
                retrieved_contexts=list(row.get("retrieved_contexts") or []),
                response=str(row.get("response") or ""),
                reference=str(row.get("reference") or ""),
            )
            for row in rows
        ]
        dataset = EvaluationDataset(samples=samples)
        llm = LangchainLLMWrapper(ChatOpenAI(base_url=llm_base, api_key=llm_key, model=llm_model, temperature=0))
        embeddings = LangchainEmbeddingsWrapper(
            OpenAIEmbeddings(base_url=emb_base, api_key=emb_key, model=emb_model)
        )
        metrics = [LLMContextPrecisionWithReference(), LLMContextRecall()]
        metric_cols = ["llm_context_precision_with_reference", "context_recall"]
        if eval_faithfulness:
            metrics.append(Faithfulness())
            metric_cols.append("faithfulness")
        result = evaluate(dataset=dataset, metrics=metrics, llm=llm, embeddings=embeddings)

        scores: dict[str, float | None] = {}
        if hasattr(result, "to_pandas"):
            df = result.to_pandas()
            for col in metric_cols:
                if col in df.columns:
                    valid = df[col].dropna()
                    if len(valid) > 0:
                        mean_val = float(valid.mean())
                        scores[col] = round(mean_val, 4) if math.isfinite(mean_val) else None
                    else:
                        scores[col] = None
        if not eval_faithfulness:
            scores["faithfulness"] = None
        live_res: dict[str, Any] = {
            "ragas_judge_configured": True,
            "ragas_executed": True,
            "faithfulness_eligible": eval_faithfulness,
            "judge_model": llm_model,
            "embedding_model": emb_model,
            "scores": scores,
        }
        if faithfulness_skip_reason:
            live_res["faithfulness_skipped_reason"] = faithfulness_skip_reason
        return live_res
    except Exception as exc:
        return {
            "ragas_judge_configured": True,
            "ragas_executed": False,
            "faithfulness_eligible": eval_faithfulness,
            "reason": f"RAGAS 在线评测执行异常（已保留离线指标）：{exc.__class__.__name__}: {exc}",
            "scores": {},
        }


def _render_markdown(report: dict[str, Any]) -> str:
    off = report["offline_retrieval_metrics"]
    live = report["ragas_live"]
    target_hit_str = "N/A" if off.get("target_hit_at_k") is None else f"{off['target_hit_at_k']*100:.1f}%"
    target_mrr_str = "N/A" if off.get("target_mrr") is None else f"{off['target_mrr']:.4f}"
    target_rec_str = "N/A" if off.get("avg_target_recall") is None else f"{off['avg_target_recall']*100:.1f}%"
    lines = [
        "# RAG 检索质量与 RAGAS 评测报告",
        "",
        f"- **生成时间 (UTC)**: `{report['generated_at_utc']}`",
        f"- **评测样本数**: `{off.get('total_cases', 0)}`",
        f"- **在线 RAGAS 裁判已执行**: `{str(live['ragas_executed']).lower()}`",
        "",
        "## 一、离线检索指标（无需外部 API Key）",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 上下文召回覆盖率 (`cases_with_context_rate`) | {off.get('cases_with_context_rate', 0)*100:.1f}% |",
        f"| 平均注入片段数 (`avg_contexts_per_case`) | {off.get('avg_contexts_per_case', 0):.2f} |",
        f"| 领域关键词命中率 Hit@K (`hit_at_k`) | {off.get('hit_at_k', 0)*100:.1f}% |",
        f"| 领域关键词平均倒数排名 MRR (`mrr`) | {off.get('mrr', 0):.4f} |",
        f"| 领域词项平均召回率 (`avg_keyword_recall`) | {off.get('avg_keyword_recall', 0)*100:.1f}% |",
        f"| 源/目标表结构命中率 (`target_hit_at_k`) | {target_hit_str} |",
        f"| 源/目标表结构 MRR (`target_mrr`) | {target_mrr_str} |",
        f"| 源/目标表结构平均召回率 (`avg_target_recall`) | {target_rec_str} |",
        f"| 平均检索耗时 (`avg_retrieval_ms`) | {off.get('avg_retrieval_ms', 0):.2f} ms |",
        "",
        "## 二、在线 RAGAS 指标（Context Precision / Context Recall / Faithfulness）",
        "",
    ]
    if live["ragas_executed"]:
        lines.append("| RAGAS 指标 | 均值 |")
        lines.append("|---|---:|")
        for k, v in live["scores"].items():
            lines.append(f"| `{k}` | {'N/A' if v is None else f'{v:.4f}'} |")
    else:
        lines.append(f"> ℹ️ {live.get('reason')}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    _load_root_dotenv()
    parser = argparse.ArgumentParser(description="Evaluate RAG quality via offline metrics + optional live RAGAS.")
    parser.add_argument("--run-dir", required=True, help="Directory containing ragas_dataset.jsonl")
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    repo_root = Path(__file__).resolve().parents[1]
    try:
        display_run_dir = run_dir.resolve().relative_to(repo_root).as_posix()
    except ValueError:
        display_run_dir = run_dir.name
    dataset_path = run_dir / "ragas_dataset.jsonl"
    rows = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "run_dir": display_run_dir,
        "offline_retrieval_metrics": compute_offline_retrieval_metrics(rows),
        "ragas_live": run_live_ragas(rows),
    }
    (run_dir / "ragas_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    (run_dir / "ragas_report.md").write_text(_render_markdown(report), encoding="utf-8")
    print(
        f"[OK] Wrote RAGAS report to {run_dir / 'ragas_report.json'} "
        f"(Hit@K={report['offline_retrieval_metrics']['hit_at_k']:.2%}, "
        f"MRR={report['offline_retrieval_metrics']['mrr']:.3f}, "
        f"ragas_executed={report['ragas_live']['ragas_executed']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
