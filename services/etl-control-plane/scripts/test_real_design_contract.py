"""Acceptance compares business meaning without weakening explicit human choices."""
from copy import deepcopy
import unittest

from acceptance_http import AcceptanceFailure
from verify_real_design_http import compare_plan, observe, assert_repair_gates, repair_gate_observations


class BusinessChoiceContract(unittest.TestCase):
    def test_workflow_failures_expose_only_known_safe_codes(self):
        workflow = {"profile_id": "real-secondary", "model_source": {"source": "managed_secret", "fallback": False},
                    "status": "failed"}
        for failure, expected in (("model_output_invalid", "real_workflow_failed:model_output_invalid"),
                                  ("private-sentinel-raw-diagnostic", "real_workflow_failed")):
            with self.subTest(failure=failure):
                with self.assertRaises(AcceptanceFailure) as caught:
                    observe(dict(workflow, failure={"code": failure}), "real-secondary")
                self.assertEqual(caught.exception.code, expected)

    def test_server_default_empty_policy_has_same_meaning(self):
        expected = {"source": {}, "target": {}, "budget": {}, "mode": "bounded_full"}
        actual = dict(expected, allow_empty=False, incremental=None, filters=[], cleaning=[])
        compare_plan(expected, actual)

    def test_real_business_changes_still_fail(self):
        expected = {"source": {}, "target": {}, "budget": {"max_rows": 100000}, "mode": "bounded_full"}
        for field, value in (("allow_empty", True), ("budget", {"max_rows": 100001}), ("source", {"table": "other"})):
            changed = deepcopy(expected); changed[field] = value
            with self.assertRaises(AcceptanceFailure): compare_plan(expected, changed)


class RepairGateContract(unittest.TestCase):
    def test_proposal_requires_complete_assessment(self):
        gates = [{"gate": name, "passed": name != "budget"} for name in
                 ("syntax", "resources", "tools", "budget", "mapping", "schema", "quality")]
        for assessment in (None, {}, {"gates": []}, {"gates": gates[:-1]},
                           {"gates": [gates[0]] * 7}):
            with self.subTest(assessment=assessment):
                with self.assertRaises(AcceptanceFailure) as caught:
                    assert_repair_gates([{"after": {}, "assessment": assessment}])
                self.assertEqual(caught.exception.code, "repair_skipped_gates")

    def test_complete_assessment_can_contain_legitimate_failures(self):
        gates = [{"gate": name, "passed": name != "budget"} for name in
                 ("syntax", "resources", "tools", "budget", "mapping", "schema", "quality")]
        assert_repair_gates([{"after": {"budget": {}}, "assessment": {"gates": gates}}])

    def test_targeted_real_gate_proof_requires_an_actual_proposal(self):
        with self.assertRaises(AcceptanceFailure) as caught:
            repair_gate_observations([{"after": None, "outcome": "human_required"}])
        self.assertEqual(caught.exception.code, "real_repair_proposal_not_observed")
        gates = [{"gate": name, "passed": name != "budget"} for name in
                 ("syntax", "resources", "tools", "budget", "mapping", "schema", "quality")]
        result = repair_gate_observations([{"after": {}, "attempt": 1, "outcome": "blocked", "assessment": {"gates": gates}}])
        self.assertEqual(result[0]["gates"], gates)
        self.assertEqual(result[0]["attempt"], 1)

    def test_questions_without_proposal_need_no_assessment(self):
        assert_repair_gates([{"after": None, "assessment": None, "outcome": "human_required"}])


if __name__ == "__main__": unittest.main()
