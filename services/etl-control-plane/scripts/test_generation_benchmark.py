"""Core generation Benchmark contract: fixed denominator, syntax and semantic scoring."""
import unittest

from app.generation_benchmark import run_case, score_plan, summary
from app.generation_cases import CASES, expected_plan
from app.design_provider import ModelFailure, ModelProposal


class GenerationBenchmarkContract(unittest.TestCase):
    def binding(self):
        return {'source': {'connection_id': 'source', 'profile_id': 'source-profile', 'table': 'customers'},
                'target': {'connection_id': 'target', 'profile_id': 'target-profile', 'table': 'benchmark_customers'},
                'mappings': [{'source': name, 'target': name} for name in ('id', 'email', 'full_name')],
                'text_field': 'full_name', 'base_quality': []}

    def assessor(self, raw):
        valid = raw.get('version') == 'etl-plan-v1' and len(raw.get('mappings', [])) == 3
        return {'passed': valid, 'gates': [{'gate': 'syntax', 'passed': valid, 'errors': []}]}

    def test_versioned_dataset_has_fixed_twenty_case_denominator(self):
        self.assertEqual(len(CASES), 20)
        self.assertEqual({kind: sum(case['source_kind'] == kind for case in CASES)
                          for kind in ('mysql', 'postgresql', 'csv')},
                         {'mysql': 7, 'postgresql': 7, 'csv': 6})
        self.assertEqual(len({case['id'] for case in CASES}), 20)

    def test_business_semantics_are_scored_even_when_syntax_passes(self):
        case = CASES[0]
        expected = expected_plan(case, self.binding())
        actual = dict(expected, allow_empty=not expected['allow_empty'])
        scored = score_plan(actual, expected, self.assessor)
        self.assertTrue(scored['syntax_passed'])
        self.assertFalse(scored['semantic_passed'])
        self.assertFalse(scored['correct'])
        self.assertIn('allow_empty', scored['semantic_differences'])

    def test_model_failure_counts_as_failed_case_and_does_not_change_denominator(self):
        class Failing:
            def propose(self, context):
                raise ModelFailure('model_unavailable')
        case = dict(CASES[0], requirement='fixed requirement', expected={}, metadata=[])
        result = run_case(case, Failing(), self.assessor)
        self.assertFalse(result['first_correct'])
        self.assertFalse(result['final_correct'])
        self.assertEqual(result['attempts'][0]['failure'], 'model_unavailable')
        rows = [result] + [{'status': 'completed', 'first_correct': True, 'final_correct': True,
                            'attempts': [], 'id': str(i)} for i in range(19)]
        totals = summary(rows, True)
        self.assertEqual(totals['denominator'], 20)
        self.assertEqual(totals['final_correct'], 19)
        self.assertTrue(totals['target_met'])
        self.assertEqual(totals['final_accuracy'], 19 / 20)

    def test_provider_question_is_a_failed_attempt_not_a_success(self):
        class Asking:
            def propose(self, context):
                return ModelProposal(questions=['请澄清字段映射'])
        result = run_case(dict(CASES[0], requirement='x', expected={}, metadata=[]), Asking(), self.assessor)
        self.assertFalse(result['first_correct'])
        self.assertEqual(result['attempts'][0]['failure'], 'business_clarification')


if __name__ == '__main__':
    unittest.main()
