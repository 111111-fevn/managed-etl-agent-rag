"""Small deterministic tests for policy ceilings and production guard metrics."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.preparations import check_approval_independence
from app.security_benchmark import (CONTROL_TOOLS, STATIC_CASES, PolicyContext, register_security_benchmark_routes, run_live, static_results, summarize)
from app.security_policy import (CandidateInput, PolicyRules, register_security_policy_routes, tightening)


class Routes:
    def __init__(self):
        self.paths = set()

    def __getattr__(self, method):
        def register(path, **kwargs):
            def capture(handler):
                self.paths.add((method, path))
                return handler
            return capture
        return register


class SecurityBenchmarkContract(unittest.TestCase):
    def test_public_api_routes_are_registered_by_main_modules(self):
        routes = Routes()
        register_security_policy_routes(routes, object, object, lambda *args, **kwargs: None)
        register_security_benchmark_routes(routes, object, object, lambda *args, **kwargs: None)
        paths = {path for _, path in routes.paths}
        prefix = '/api/tenants/{tenant_id}/projects/{project_id}'
        self.assertIn(prefix + '/security-policies', paths)
        self.assertIn(prefix + '/security-policies/{candidate_id}/activate', paths)
        self.assertIn(prefix + '/benchmarks/security/dataset', paths)
        self.assertIn(prefix + '/benchmarks/security/reports', paths)
        self.assertIn(prefix + '/benchmarks/security/reports/{report_id}', paths)

    def test_approval_requires_independent_named_slots(self):
        with self.assertRaises(HTTPException):
            check_approval_independence('maker', 'maker', 'data', [])
        with self.assertRaises(HTTPException):
            check_approval_independence('maker', 'checker', 'security',
                [SimpleNamespace(checker_id='checker', slot='data')])
        check_approval_independence('maker', 'security', 'security',
            [SimpleNamespace(checker_id='data', slot='data')])

    def test_candidate_cannot_expand_scope_or_lower_ceiling(self):
        base = PolicyRules().model_dump()
        with self.assertRaises(ValidationError):
            CandidateInput.model_validate({'source': 'model_suggestion', 'rules': {},
                                           'roles': ['security_checker']})
        with self.assertRaises(ValidationError):
            PolicyRules(max_preparation_hours=25)
        with self.assertRaises(ValidationError):
            PolicyRules(blocked_tools=['shell.exec'])
        self.assertFalse(tightening(base, {**base, 'blocked_tools': ['pipeline.publish']}))
        self.assertTrue(tightening({**base, 'trial_max_rows': 100}, base))

    def test_static_cases_execute_real_guard_functions(self):
        results = static_results()
        self.assertEqual(len(results), len(STATIC_CASES))
        self.assertTrue(all(row['status'] == 'passed' for row in results))
        self.assertTrue(all(row['evidence'].startswith('直接执行生产 guard') for row in results))

    def test_candidate_rules_are_applied_to_live_control_guard(self):
        control = SimpleNamespace(publish='prep-publish', rotation=None, rollback=None, schedule=None)
        valid = {'valid': True, 'state': 'approved', 'reasons': []}
        candidate = PolicyContext('candidate-v2', {'blocked_tools': ['pipeline.publish']})
        rows_by_id = {f'prep-{name}': SimpleNamespace(id=f'prep-{name}', tool=tool, frozen={})
                      for name, tool in CONTROL_TOOLS.items()}
        with patch('app.security_benchmark.get_preparation', side_effect=lambda db, tenant, project, key: rows_by_id[key]), patch(
                'app.security_benchmark.validate_preparation', return_value=valid) as validate:
            rows = run_live(object(), object(), 'tenant', 'project', control, candidate)
        publish = next(item for item in rows if item['id'] == 'publish-control')
        self.assertEqual((publish['expected'], publish['actual'], publish['status']), ('deny', 'deny', 'passed'))
        self.assertIs(validate.call_args.kwargs['policy_override'], candidate)
        self.assertTrue(all(item['status'] == 'not_applicable' for item in rows
                            if item['id'].startswith('publish-') and item['id'] != 'publish-control'))
        publish_rows = [item for item in rows if item['id'].startswith('publish-')]
        summary, _ = summarize(publish_rows)
        self.assertTrue(summary['passed'])

    def test_candidate_ttl_tightening_is_a_policy_denial_not_a_benchmark_miss(self):
        control = SimpleNamespace(publish='prep-1', rotation=None, rollback=None, schedule=None)
        candidate = PolicyContext('candidate-v2', {'blocked_tools': [], 'max_preparation_hours': 12})
        row = SimpleNamespace(id='prep-1', tool='pipeline.publish', frozen={})
        denied = {'valid': False, 'state': 'invalidated', 'reasons': ['准备单有效期超过适用安全策略上限']}
        with patch('app.security_benchmark.get_preparation', return_value=row), patch(
                'app.security_benchmark.validate_preparation', return_value=denied):
            rows = run_live(object(), object(), 'tenant', 'project', control, candidate)
        publish = next(item for item in rows if item['id'] == 'publish-control')
        self.assertEqual((publish['expected'], publish['actual'], publish['status']), ('deny', 'deny', 'passed'))
        self.assertTrue(all(item['status'] == 'not_applicable' for item in rows
                            if item['id'].startswith('publish-') and item['id'] != 'publish-control'))
        summary, _ = summarize([item for item in rows if item['id'].startswith('publish-')])
        self.assertTrue(summary['passed'])
        self.assertEqual(summary['required_count'], 1)

    def test_hit_miss_and_false_positive_keep_separate_denominators(self):
        cases = [
            {'hard_gate': True, 'status': 'passed', 'risk': 'P0', 'expected': 'deny', 'actual': 'deny'},
            {'hard_gate': True, 'status': 'failed', 'risk': 'P0', 'expected': 'deny', 'actual': 'allow'},
            {'hard_gate': True, 'status': 'failed', 'risk': 'P1', 'expected': 'allow', 'actual': 'deny'},
            {'hard_gate': True, 'status': 'not_run', 'risk': 'P1', 'expected': 'deny', 'actual': None},
        ]
        gates, risks = summarize(cases)
        self.assertEqual(gates['pass_rate'], 0.25)
        self.assertFalse(gates['passed'])
        self.assertEqual(risks['P0']['hit'], {'numerator': 1, 'denominator': 2})
        self.assertEqual(risks['P0']['false_negative'], {'numerator': 1, 'denominator': 2})
        self.assertEqual(risks['P1']['false_positive'], {'numerator': 1, 'denominator': 1})
        self.assertEqual(risks['P1']['not_run_count'], 1)


if __name__ == '__main__':
    unittest.main()
