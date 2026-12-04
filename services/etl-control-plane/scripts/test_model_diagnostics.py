"""Diagnostics disclose shape and fixed validation categories, never model text."""
import json
import unittest
from model_diagnostics import summarize_response

class DiagnosticContract(unittest.TestCase):
    def test_truncation_exposes_shape_without_content(self):
        sentinel = "private-sentinel-key-or-rawtext"
        raw = json.dumps({"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": sentinel}}], "usage": {"completion_tokens": 4096}}).encode()
        result = summarize_response(raw)
        self.assertEqual(result["finish_reason"], "length")
        self.assertEqual(result["content_chars"], 0)
        self.assertFalse(result["content_json_valid"])
        self.assertEqual(result["completion_tokens"], 4096)
        self.assertNotIn(sentinel, json.dumps(result))

    def test_unexpected_envelope_shape_does_not_break_observed_request(self):
        for envelope in (None, [], {"choices": [None]}, {"choices": [{"message": None}]}):
            with self.subTest(envelope=envelope):
                self.assertTrue(summarize_response(json.dumps(envelope).encode())["envelope_json_valid"])

    def test_validation_errors_never_include_model_supplied_names(self):
        sentinel = "private-extra-field-or-raw-diagnostic"
        class Invalid(ValueError):
            def errors(self):
                return [{"type": "extra_forbidden", "loc": (sentinel,), "msg": sentinel, "input": sentinel}]
        def validate(value):
            raise Invalid()
        raw = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({sentinel: sentinel})}}]}).encode()
        result = summarize_response(raw, validate)
        self.assertFalse(result["proposal_schema_valid"])
        self.assertEqual(result["schema_errors"], [{"type": "extra_forbidden", "loc": ["$extra"]}])
        self.assertNotIn(sentinel, json.dumps(result))

if __name__ == "__main__": unittest.main()
