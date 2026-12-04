"""Opt-in real OpenAI-compatible HTTP smoke test; never prints raw upstream data.

Credentials are read only from the explicitly supplied private JSON file. No SDK,
DSH configuration, environment credential discovery, redirects, retries or fallback.
This proves endpoint JSON capability, not product workflow L2 acceptance.
"""
import argparse
import json
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class SafeFailure(Exception):
    def __init__(self, code, status=None):
        self.result = {"error": code}
        if status is not None: self.result["http_status"] = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_): return None


def load_authorized(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        endpoint, key = value["base_url"], value["api_key"]
        parsed = urlsplit(endpoint)
        if (not isinstance(key, str) or not key.strip() or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")))):
            raise ValueError()
        return endpoint.rstrip("/"), key
    except Exception:
        raise SafeFailure("authorized_configuration_invalid") from None


def request_json(endpoint, key, path, body=None, timeout=120):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    request = urllib.request.Request(endpoint + path, data, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(262145)
            status = response.status
        if len(raw) > 262144: raise SafeFailure("upstream_response_too_large")
        return status, json.loads(raw)
    except urllib.error.HTTPError as error:
        status = error.code; error.close()
        raise SafeFailure("upstream_http_error", status) from None
    except SafeFailure: raise
    except (TimeoutError, OSError): raise SafeFailure("upstream_unavailable") from None
    except (ValueError, TypeError): raise SafeFailure("upstream_output_invalid") from None


def discover(endpoint, key):
    status, value = request_json(endpoint, key, "/models")
    try:
        models = [item["id"] for item in value["data"]]
        if not models or any(not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", model) or key in model for model in models):
            raise ValueError()
    except (ValueError, TypeError, KeyError): raise SafeFailure("upstream_output_invalid") from None
    return {"http_status": status, "models": models}


def clarify(endpoint, key, model):
    if not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", model) or key in model:
        raise SafeFailure("model_id_invalid")
    context = {"requirement": "Design a bounded ETL plan. Target, mappings and budget have not been selected. Ask for these missing parameters.",
               "metadata": [{"kind": "mysql", "direction": "source", "tables": [{"name": "synthetic_source", "columns": [
                   {"name": "id", "type": "BIGINT", "nullable": False, "key": True}]}]}]}
    body = {"model": model, "temperature": 0, "max_tokens": 4096, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": "You are a restricted ETL design assistant. Return only a JSON object. Do not invent mappings, columns, tables, quality rules or budgets. Missing necessary information must result in {\"questions\":[\"a short clarification question\"]}, never a plan."},
                         {"role": "user", "content": json.dumps(context)}]}
    start = time.monotonic()
    status, value = request_json(endpoint, key, "/chat/completions", body)
    try:
        content = json.loads(value["choices"][0]["message"]["content"])
        questions = content["questions"]
        if (set(content) != {"questions"} or not isinstance(questions, list) or not 1 <= len(questions) <= 8
            or any(not isinstance(q, str) or not q.strip() or len(q) > 500 or key in q for q in questions)
            or value["choices"][0].get("finish_reason") != "stop"):
            raise ValueError()
    except (ValueError, TypeError, KeyError, IndexError): raise SafeFailure("upstream_output_invalid") from None
    return {"model": model, "http_status": status, "structured_valid": True, "result_kind": "questions",
            "question_count": len(questions), "seconds": round(time.monotonic() - start, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--discover", action="store_true")
    mode.add_argument("--model")
    args = parser.parse_args()
    try:
        endpoint, key = load_authorized(args.credentials)
        result = discover(endpoint, key) if args.discover else clarify(endpoint, key, args.model)
    except SafeFailure as error:
        print(json.dumps(error.result)); return 1
    except Exception:
        print(json.dumps({"error": "verification_failed"})); return 1
    print(json.dumps(result)); return 0


if __name__ == "__main__": sys.exit(main())
