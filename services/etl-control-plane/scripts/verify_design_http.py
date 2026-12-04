"""Public HTTP design contract against disposable PostgreSQL + real Redis.
Provider is controlled L1; this does not claim real-model L2 acceptance.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from copy import deepcopy
from unittest.mock import patch

from app import main
from app.design_provider import ModelProposal
from isolated_api_fixture import isolated_api
from verify_identity import Client


class ControlledProvider:
    def __init__(self, plan):
        self.plan, self.calls = plan, []

    def propose(self, context):
        self.calls.append(deepcopy(context))
        if not context['answers']:
            return ModelProposal(questions=['请确认字段映射与目标表'])
        return ModelProposal(plan=self.plan)


@contextmanager
def restarted_api(schema, plan):
    # Separate interpreter/app/engine proves restoration from durable PostgreSQL state.
    with tempfile.TemporaryDirectory() as directory:
        plan_file = Path(directory) / 'plan.json'
        plan_file.write_text(json.dumps(plan))
        code = """
import json, os
from pathlib import Path
from app import main
from app.connector_policy import ResourcePolicy
from app.evidence_signing import EvidenceSigner
from app.managed_secrets import SecretProvider
from verify_design_http import ControlledProvider
import uvicorn
main.app.state.connector_policy = ResourcePolicy()
main.app.state.secret_provider = SecretProvider()
main.app.state.evidence_signer = EvidenceSigner()
main.app.state.design_provider = ControlledProvider(json.loads(Path(os.environ['DESIGN_TEST_PLAN']).read_text()))
uvicorn.run(main.app, host='127.0.0.1', port=18019, lifespan='off', log_level='critical')
"""
        environment = dict(os.environ, PGOPTIONS='-csearch_path=' + schema, DESIGN_TEST_PLAN=str(plan_file))
        process = subprocess.Popen([sys.executable, '-c', code], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise AssertionError('restarted API exited before becoming ready')
                try:
                    with urllib.request.urlopen('http://127.0.0.1:18019/openapi.json', timeout=.2):
                        break
                except OSError:
                    time.sleep(.05)
            else:
                raise AssertionError('restarted API did not start')
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=5)


def run():
    with isolated_api('design18', 18018) as (_, schema):
        credentials = json.loads(Path('/run/identity/bootstrap-demo.json').read_text())
        maker = Client('http://127.0.0.1:18018', [])
        maker.login(credentials, 'maker')
        scope = f"/api/tenants/{credentials['tenant_id']}/projects/{credentials['project_id']}"
        versions = maker.call('GET', scope + '/versions')
        version = maker.call('GET', scope + '/versions/' + versions[0]['id'])
        plan = deepcopy(version['frozen']['normalized_plan'])
        selections = []
        for side in ('source', 'target'):
            profile = maker.call('POST', scope + '/connections/' + plan[side]['connection_id'] + '/probe', {}, 201)
            plan[side]['profile_id'] = profile['id']
            selections.append({'profile_id': profile['id'], 'table': plan[side]['table']})
        provider = ControlledProvider(plan)
        main.app.state.design_provider = provider
        path = scope + '/studio/workflows'
        body = {'name': '自然语言恢复验证', 'requirement': '同步用户到Doris，请先确认映射', 'metadata': selections}
        workflow = maker.call('POST', path, body, 201)
        assert workflow['status'] == 'interrupted' and workflow['questions']
        assert workflow['candidate_id'] is None
        assert maker.call('GET', path + '/' + workflow['id'])['revision'] == 1
        assert any(row['id'] == workflow['id'] for row in maker.call('GET', path))
        admin = Client('http://127.0.0.1:18018', [])
        admin.login(credentials, 'admin')
        tenant_path = '/api/tenants/' + credentials['tenant_id']
        foreign = admin.call('POST', tenant_path + '/projects', {'slug': 'design18-other', 'name': '隔离恢复项目'}, 201)
        foreign_path = tenant_path + '/projects/' + foreign['id']
        foreign_workflows = foreign_path + '/studio/workflows'
        maker.call('GET', foreign_workflows + '/' + workflow['id'], expected=403)
        admin.call('PUT', foreign_path + '/members/' + credentials['accounts']['maker']['id'], {'roles': ['maker']})
        maker.call('GET', foreign_workflows + '/' + workflow['id'], expected=404)
        maker.call('POST', foreign_workflows + '/' + workflow['id'] + '/resume', {'expected_revision': 1, 'answer': '错误归属'}, 404)
        admin.call('PUT', scope + '/members/' + credentials['accounts']['maker']['id'], {'roles': ['auditor']})
        maker.call('POST', path + '/' + workflow['id'] + '/resume', {'expected_revision': 1, 'answer': '已撤销角色'}, 403)
        admin.call('PUT', scope + '/members/' + credentials['accounts']['maker']['id'], {'roles': ['maker']})
        assert maker.call('GET', path + '/' + workflow['id'])['revision'] == 1
        with restarted_api(schema, plan):
            restarted = Client('http://127.0.0.1:18019', [])
            restarted.login(credentials, 'maker')
            assert restarted.call('GET', path + '/' + workflow['id'])['status'] == 'interrupted'
            resumed = restarted.call('POST', path + '/' + workflow['id'] + '/resume',
                {'expected_revision': 1, 'answer': '确认当前源表与目标表字段直接映射'})
        assert resumed['status'] == 'ready', resumed
        auditor = Client('http://127.0.0.1:18018', [])
        auditor.login(credentials, 'auditor')
        events = auditor.call('GET', scope + '/evidence')['events']
        created = [event for event in events if event['action'] == 'studio.candidate_created'
                   and event['facts'].get('workflow_id') == resumed['id']]
        assert len(created) == 1 and created[0]['facts']['workflow_revision'] == resumed['revision']
        assert created[0]['facts']['candidate_id'] == resumed['candidate_id']
        maker.call('POST', path + '/' + workflow['id'] + '/resume', {'expected_revision': 1, 'answer': '重复'}, 409)
        candidate = maker.call('GET', scope + '/studio/candidates/' + resumed['candidate_id'])
        assert candidate['assessment']['passed']
        frozen = maker.call('POST', scope + '/versions', {'candidate_id': candidate['id'], 'expected_revision': candidate['revision']}, 201)
        assert frozen['frozen']['normalized_plan'] == candidate['assessment']['normalized_plan']
        frozen_path = scope + '/versions/' + frozen['id']
        maker.call('PATCH', frozen_path, {'name': '不得修改'}, 409)
        unchanged = maker.call('GET', frozen_path)
        assert unchanged['bundle_sha256'] == frozen['bundle_sha256'] and unchanged['frozen'] == frozen['frozen']
        class CompleteProvider:
            def propose(self, context):
                provider.calls.append(deepcopy(context))
                return ModelProposal(plan=plan)
        main.app.state.design_provider = CompleteProvider()
        complete = maker.call('POST', path, dict(body, requirement='当前源表所有字段直接映射到当前目标表，使用既有质量规则与预算'), 201)
        assert complete['status'] == 'ready' and complete['questions'] == [] and complete['candidate_id']
        for context in provider.calls:
            assert set(context) == {'requirement', 'answers', 'conversation_history', 'metadata'}
            for profile in context['metadata']:
                assert set(profile) == {'profile_id', 'connection_id', 'kind', 'direction', 'tables'}
                for table in profile['tables']:
                    assert set(table) == {'name', 'columns'}
                    assert all(set(column) <= {'name', 'type', 'nullable', 'key'} for column in table['columns'])
        blocked_plan = deepcopy(plan)
        blocked_plan['budget']['max_rows'] = 100001
        main.app.state.design_provider = ControlledProvider(blocked_plan)
        blocked = maker.call('POST', path, body, 201)
        blocked = maker.call('POST', path + '/' + blocked['id'] + '/resume', {'expected_revision': 1, 'answer': '确认映射'})
        assert blocked['status'] == 'blocked' and blocked['candidate_id'] is None
        assert not blocked['assessment']['passed'] and not blocked['assessment'].get('execution_facts')
        maker.call('POST', path, dict(body, metadata=[{'profile_id': 'missing', 'table': 'missing'}]), 404)
        del main.app.state.design_provider
        with patch.dict(os.environ, {'DESIGN_MODEL_BASE_URL': '', 'DESIGN_MODEL_API_KEY': '', 'DESIGN_MODEL_NAME': ''}):
            missing = maker.call('POST', path, body, 201)
        assert missing['status'] == 'failed' and missing['failure']['code'] == 'model_not_configured', missing
        assert missing['candidate_id'] is None
        print(json.dumps({'level': 'L1-controlled-provider-real-postgresql-redis', 'passed': ['interrupt', 'independent API process restart', 'resume', 'session list', 'wrong project resume rejected', 'live Maker revocation', 'revision conflict', 'complete requirement', 'deterministic gates', 'blocked without candidate', 'freeze immutable', 'metadata whitelist', 'unknown profile rejected', 'fail closed without model']}))


if __name__ == '__main__':
    run()
