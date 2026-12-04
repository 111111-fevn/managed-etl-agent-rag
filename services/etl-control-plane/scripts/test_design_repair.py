"""Public finite-repair policy seam; no model credentials required."""
import unittest
from copy import deepcopy
from types import SimpleNamespace
from app.design_repair import repair_once


def plan():
    return {'version': 'etl-plan-v1', 'mode': 'bounded_full',
            'source': {'connection_id': 's', 'profile_id': 'sp', 'table': 'customers'},
            'target': {'connection_id': 't', 'profile_id': 'tp', 'table': 'customers'},
            'mappings': [{'source': 'id', 'target': 'id', 'operation': 'typo'}],
            'quality': [{'kind': 'not_null', 'field': 'id'}], 'budget': {'max_rows': 10},
            'tools': ['mysql.read', 'doris.write']}


class RepairTests(unittest.TestCase):
    def state(self):
        return {'plan': plan(), 'assessment': {'passed': False, 'gates': [
            {'gate': 'syntax', 'passed': False, 'errors': ['PRIVATE_RAW_ERROR_SENTINEL']}]},
            'status': 'blocked', 'requirement': '客户 id 同名映射', 'answers': [], 'repair_count': 0, 'repair_history': []}

    def test_safe_syntax_repair_reassesses_and_records_before_after(self):
        state = self.state()
        calls = []
        fixed = plan(); fixed['mappings'][0]['operation'] = 'direct'
        def propose(context):
            calls.append(context)
            return SimpleNamespace(plan=fixed, questions=[])
        checks = []
        def assess(raw):
            checks.append(raw)
            return {'passed': True, 'gates': [{'gate': 'syntax', 'passed': True}, {'gate': 'schema', 'passed': True}]}
        result = repair_once(state, SimpleNamespace(propose=propose), assess, [])
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['repair_count'], 1)
        self.assertEqual(len(checks), 1)
        self.assertEqual(result['repair_history'][0]['before'], state['plan'])
        self.assertEqual(result['repair_history'][0]['after'], fixed)
        self.assertNotIn('PRIVATE_RAW_ERROR_SENTINEL', str(calls))
        self.assertEqual(state['repair_count'], 0)

    def test_limit_survives_state_reload_and_repeated_request(self):
        import json
        state = self.state(); state['repair_count'] = 2
        def forbidden(context):
            self.fail('third repair must not invoke model')
        for _ in range(2):
            state = repair_once(json.loads(json.dumps(state)), SimpleNamespace(propose=forbidden), lambda p: self.fail(), [])
            self.assertEqual(state['status'], 'repair_exhausted')
            self.assertEqual(state['repair_count'], 2)

    def test_two_failed_rounds_each_run_all_gates(self):
        state = self.state(); seen = []
        provider = SimpleNamespace(propose=lambda context: SimpleNamespace(plan=deepcopy(state['plan']), questions=[]))
        def assess(raw):
            seen.append(raw)
            return deepcopy(state['assessment'])
        for count in (1, 2):
            state = {**state, **repair_once(state, provider, assess, [])}
            self.assertEqual(state['repair_count'], count)
        self.assertEqual(len(seen), 2)
        self.assertEqual(state['status'], 'repair_exhausted')
        self.assertEqual(len(state['repair_history']), 2)

    def test_protected_changes_require_human_even_if_gates_pass(self):
        for key, value in [('budget', {'max_rows': 11}), ('quality', []),
                           ('source', {**plan()['source'], 'table': 'another'}),
                           ('filters', [{'field': 'id', 'equals': 3}]),
                           ('mappings', [{'source': 'balance', 'target': 'id', 'operation': 'direct'}])]:
            with self.subTest(key=key):
                state = self.state(); changed = {**plan(), key: value}
                result = repair_once(state, SimpleNamespace(propose=lambda c: SimpleNamespace(plan=changed, questions=[])),
                                     lambda p: {'passed': True, 'gates': []}, [])
                self.assertEqual(result['status'], 'human_required')
                self.assertEqual(result['plan'], state['plan'])
                self.assertEqual(result['failure']['code'], 'protected_change')

    def test_protected_comparison_preserves_json_types(self):
        for key, before, after in [('allow_empty', True, 1), ('budget', {'max_rows': 10}, {'max_rows': 10.0}),
                ('filters', [{'field': 'id', 'equals': False}], [{'field': 'id', 'equals': 0}])]:
            with self.subTest(key=key):
                state = self.state(); state['plan'][key] = before
                changed = deepcopy(state['plan']); changed[key] = after
                result = repair_once(state, SimpleNamespace(propose=lambda c: SimpleNamespace(plan=changed, questions=[])),
                    lambda p: {'passed': True, 'gates': []}, [])
                self.assertEqual(result['status'], 'human_required')
                self.assertEqual(type(result['plan'][key]), type(before))

    def test_incremental_changes_require_human_and_keep_authorized_plan(self):
        original = {'updated_at': 'updated_at_us', 'encoding': 'utc_epoch_microseconds',
            'lookback_us': 10, 'upper': {'updated_at_us': 100, 'primary_key': 9}}
        changes = [{'upper': {'updated_at_us': 200, 'primary_key': 9}}, {'lookback_us': 20},
            {'updated_at': 'other_timestamp'}, {'upper': {'updated_at_us': 100, 'primary_key': 9.0}}]
        for change in changes:
            with self.subTest(change=change):
                state = self.state(); state['plan']['incremental'] = deepcopy(original)
                after = deepcopy(state['plan']); after['incremental'].update(change)
                contexts = []
                def propose(context):
                    contexts.append(context)
                    return SimpleNamespace(plan=after, questions=[])
                result = repair_once(state, SimpleNamespace(propose=propose), lambda p: {'passed': True, 'gates': []}, [])
                self.assertEqual(result['status'], 'human_required')
                self.assertEqual(result['failure'], {'code': 'protected_change', 'fields': ['incremental']})
                self.assertEqual(result['plan'], state['plan'])
                self.assertEqual(contexts[0]['plan']['incremental'], original)

    def test_incremental_context_is_allowlisted_and_gate_is_preserved(self):
        state = self.state()
        state['plan']['incremental'] = {'updated_at': 'updated_at_us', 'encoding': 'utc_epoch_microseconds',
            'lookback_us': 10, 'private': 'INCREMENTAL_SENTINEL',
            'upper': {'updated_at_us': 100, 'primary_key': 9, 'private': 'UPPER_SENTINEL'}}
        state['assessment']['gates'] = [{'gate': 'incremental', 'passed': False, 'errors': ['RAW_ERROR']}]
        contexts = []
        def propose(context):
            contexts.append(context)
            return SimpleNamespace(plan=deepcopy(state['plan']), questions=[])
        repair_once(state, SimpleNamespace(propose=propose), lambda p: {'passed': False, 'gates': []}, [])
        self.assertEqual(contexts[0]['failed_gates'], ['incremental'])
        self.assertEqual(contexts[0]['plan']['incremental']['upper'], {'updated_at_us': 100, 'primary_key': 9})
        self.assertNotIn('SENTINEL', str(contexts))
        self.assertNotIn('RAW_ERROR', str(contexts))

    def test_context_strips_unapproved_fields_and_raw_errors(self):
        state = self.state(); state['plan']['private_blob'] = 'EXTRA_SENTINEL'
        state['plan']['source']['private_blob'] = 'ASSET_SENTINEL'
        state['conversation_history'] = [{'questions': ['保持预算吗？'], 'answer': '是',
            'samples': ['HISTORY_SAMPLE_SENTINEL'], 'secret_ref': 'HISTORY_SECRET_SENTINEL'}]
        contexts = []
        def propose(context):
            contexts.append(context)
            return SimpleNamespace(plan=plan(), questions=[])
        repair_once(state, SimpleNamespace(propose=propose), lambda p: {'passed': False, 'gates': []}, [])
        self.assertNotIn('EXTRA_SENTINEL', str(contexts))
        self.assertNotIn('ASSET_SENTINEL', str(contexts))
        self.assertNotIn('HISTORY_SAMPLE_SENTINEL', str(contexts))
        self.assertNotIn('HISTORY_SECRET_SENTINEL', str(contexts))
        self.assertEqual(contexts[0]['conversation_history'], [{'questions': ['保持预算吗？'], 'answer': '是'}])
        self.assertNotIn('PRIVATE_RAW_ERROR_SENTINEL', str(contexts))

    def test_last_failed_round_records_explicit_limit_reason(self):
        state = self.state(); state['repair_count'] = 1
        result = repair_once(state, SimpleNamespace(propose=lambda c: SimpleNamespace(plan=plan(), questions=[])),
                             lambda p: {'passed': False, 'gates': [{'gate': 'syntax', 'passed': False}]}, [])
        self.assertEqual(result['status'], 'repair_exhausted')
        self.assertEqual(result['failure'], {'code': 'repair_limit'})
        self.assertEqual(result['repair_history'][-1]['failure'], {'code': 'repair_limit'})

    def test_reserved_attempt_replaces_reservation_and_sanitizes_exception(self):
        state = self.state(); state.update(status='repairing', repair_count=1,
            repair_history=[{'attempt': 1, 'outcome': 'repairing'}])
        def propose(context): raise RuntimeError('UPSTREAM_CREDENTIAL_SECRET_SENTINEL')
        result = repair_once(state, SimpleNamespace(propose=propose), lambda p: self.fail(), [], reserved=True)
        self.assertEqual(result['repair_count'], 1)
        self.assertEqual(len(result['repair_history']), 1)
        self.assertEqual(result['failure'], {'code': 'model_unavailable'})
        self.assertNotIn('UPSTREAM_CREDENTIAL_SECRET_SENTINEL', str(result))

    def test_model_questions_stop_without_second_call(self):
        result = repair_once(self.state(), SimpleNamespace(propose=lambda c: SimpleNamespace(plan=None, questions=['请选择业务映射'])), lambda p: self.fail(), [])
        self.assertEqual(result['status'], 'human_required')
        self.assertEqual(result['repair_count'], 1)
        self.assertEqual(result['questions'], ['请选择业务映射'])


if __name__ == '__main__':
    unittest.main()
