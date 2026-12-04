"""Opt-in shape diagnostics. Raw responses stay in memory and never enter reports."""
import json
from contextlib import contextmanager
import threading


@contextmanager
def observe_provider_shapes():
    """Observe the unmodified provider only; no raw response or context is retained."""
    from app.design_provider import OpenAICompatibleProvider, ModelProposal
    code = OpenAICompatibleProvider.propose.__code__
    observations = []
    previous = threading.gettrace()
    def trace(frame, event, arg):
        if frame.f_code is not code: return None
        if event == "return":
            raw = frame.f_locals.get("raw")
            if isinstance(raw, bytes):
                try:
                    observations.append(summarize_response(raw, ModelProposal.model_validate))
                except Exception:
                    observations.append({"diagnostic": "shape_unavailable"})
        return trace
    threading.settrace(trace)
    try:
        yield observations
    finally:
        threading.settrace(previous)


def summarize_response(raw, validate=None):
    result = {"response_bytes": len(raw), "envelope_json_valid": False, "content_json_valid": False}
    try:
        envelope = json.loads(raw)
    except (ValueError, TypeError):
        return result
    result["envelope_json_valid"] = True
    try:
        choice = envelope["choices"][0]
        message = choice["message"]
        finish = choice.get("finish_reason")
        result["finish_reason"] = finish if finish in ("stop", "length", "content_filter", "tool_calls", "function_call") else "other"
        content = message.get("content")
        result["content_type"] = "string" if isinstance(content, str) else "null" if content is None else "other"
        result["content_chars"] = len(content) if isinstance(content, str) else 0
        reasoning = message.get("reasoning_content")
        result["reasoning_chars"] = len(reasoning) if isinstance(reasoning, str) else 0
        usage = envelope.get("usage", {})
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if type(usage.get(name)) is int: result[name] = usage[name]
        proposal = json.loads(content)
        result["content_json_valid"] = True
        if isinstance(proposal, dict):
            result["proposal_has_plan"] = "plan" in proposal
            result["proposal_has_questions"] = "questions" in proposal
            result["proposal_extra_fields"] = len(set(proposal) - {"plan", "questions"})
        if validate:
            try:
                validate(proposal)
                result["proposal_schema_valid"] = True
            except ValueError as error:
                result["proposal_schema_valid"] = False
                fields = {"plan", "questions"}
                kinds = {"extra_forbidden", "value_error", "dict_type", "list_type", "string_type", "too_long", "missing", "model_type"}
                errors = error.errors() if hasattr(error, "errors") else []
                result["schema_errors"] = [{"type": e.get("type") if e.get("type") in kinds else "other",
                    "loc": [part if type(part) is int or part in fields else "$extra" for part in e.get("loc", ())]} for e in errors[:16]]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        pass
    return result
