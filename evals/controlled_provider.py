"""Controlled deterministic test/demo DesignProvider for contract & pipeline verification.

IMPORTANT: This provider is strictly for offline/no-API-key pipeline verification and
ALWAYS reports real_model=False. It NEVER represents real LLM accuracy.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re
from typing import Any


class ControlledDemoDesignProvider:
    """Deterministic EtlPlan proposer that exercises initial generation + technical repair.

    Behavior is transparent and documented:
    - Parses the explicit JSON fragments embedded in the fixed 20-case benchmark requirement.
    - When `knowledge_references` does NOT include an engine rule / glossary about mapping
      operation contract (`knowledge_mode="none"`), on attempt 0 of `budget`/`quality` variants
      it emits a non-protected technical syntax defect (`mappings[0]["operation"] = "copy"` instead
      of `"direct"`) so the deterministic `syntax` gate catches it and exercises ETL's bounded
      technical repair loop (attempt 1 fixes `operation` back to `"direct"` without mutating any
      `PROTECTED` business fields). When RAG supplies the domain rule/glossary, attempt 0 passes.
    - Strictly demonstrates end-to-end mechanics while honestly marking `real_model=False`.
    """

    def __init__(self, model_proposal_cls):
        self._model_proposal_cls = model_proposal_cls
        self.last_plan: dict[str, Any] | None = None

    def propose(self, context: dict[str, Any]):
        req = str(context.get("requirement") or "")
        purpose = str(context.get("purpose") or "generation_benchmark")
        knowledge_refs = list(context.get("knowledge_references") or [])

        if purpose == "technical_repair" and isinstance(context.get("plan"), dict):
            repaired = deepcopy(context["plan"])
            if isinstance(repaired.get("mappings"), list):
                for mapping in repaired["mappings"]:
                    if isinstance(mapping, dict):
                        mapping["operation"] = "direct"
            self.last_plan = deepcopy(repaired)
            return self._model_proposal_cls(plan=repaired)

        source = _extract_json_after(req, "源资产为 ")
        target = _extract_json_after(req, "目标资产为 ")
        pairs = _extract_json_after(req, "逐一直接复制原值：")
        quality = _extract_json_after(req, "质量规则只采用 ")
        cleaning = _extract_json_after(req, "清洗只采用 ")
        filters = _extract_json_after(req, "条件只采用 ")
        budget = _extract_json_after(req, "预算为 ")
        allow_empty = "明确允许空结果发布" in req

        tools_match = re.search(r"仅使用工具\s+([^。]+)。", req)
        tools = sorted(t.strip() for t in tools_match.group(1).split("、")) if tools_match else []

        mappings = [{"source": pair[0], "target": pair[1], "operation": "direct"} for pair in pairs]

        has_domain_guidance = any(
            (
                "direct" in str(ref.get("content", "")).lower()
                or "doris.write" in str(ref.get("content", "")).lower()
                or "budget" in str(ref.get("content", "")).lower()
                or "not_null" in str(ref.get("content", "")).lower()
            )
            for ref in knowledge_refs
        )
        # Inject a non-protected technical syntax defect on attempt 0 when RAG guidance is absent
        # so ETL's bounded repair loop (attempt 1) is genuinely exercised without hitting PROTECTED fields.
        if not has_domain_guidance and mappings and ("收紧读取和时长预算" in req or "清洗与非空规则组合" in req):
            mappings[0]["operation"] = "copy"

        plan = {
            "version": "etl-plan-v1",
            "mode": "bounded_full",
            "allow_empty": allow_empty,
            "source": source,
            "target": target,
            "mappings": mappings,
            "quality": quality,
            "cleaning": cleaning,
            "filters": filters,
            "budget": budget,
            "tools": tools,
        }
        self.last_plan = deepcopy(plan)
        return self._model_proposal_cls(plan=plan)


def _extract_json_after(text: str, marker: str) -> Any:
    idx = text.find(marker)
    if idx < 0:
        raise ValueError(f"Marker not found in requirement: {marker}")
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text[idx + len(marker) :].lstrip())
    return obj
