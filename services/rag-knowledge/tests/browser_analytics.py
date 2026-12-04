"""Small Edge acceptance: real PG+BGE, Chat protocol fixture explicitly labelled."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4

import httpx
from playwright.sync_api import expect, sync_playwright
from psycopg.conninfo import conninfo_to_dict

from browser_models import free_port, wait_port
from chat_protocol import ChatProtocolServer
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate
from knowledge_platform.knowledge.worker import ImportWorker
from knowledge_platform.analytics.worker import AnalyticsWorker
from test_chat_http import create
from test_faq_http import publish


def main():
    root = Path(__file__).resolve().parents[1]
    assert conninfo_to_dict(os.environ['TEST_DATABASE_URL'])['dbname'] == 'knowledge_integration_test'
    artifact = root / '.implementation'
    artifact.mkdir(exist_ok=True)
    with ChatProtocolServer() as fixture:
        config = Settings(database_url=os.environ['TEST_DATABASE_URL'], jwt_secret=secrets.token_urlsafe(48), _env_file=None,
                          embedding_base_url='http://127.0.0.1:18081/v1', embedding_model='bge-m3', embedding_dimension=1024,
                          chat_base_url=fixture.base_url, chat_model='chat-protocol-fixture',
                          model_endpoint_allowlist=f'http://127.0.0.1:18081/v1/embeddings,{fixture.endpoint}',
                          knowledge_tokenizer_path=os.environ['KNOWLEDGE_TOKENIZER_PATH'])
        migrate(config)
        with connect(config) as db:
            db.execute('TRUNCATE chat_turns,chat_conversations,knowledge_bases,analytics_visits CASCADE')
            db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
            db.execute('TRUNCATE model_settings_history,model_settings,model_effective_versions')
        username, password = f'analytics-browser-{uuid4()}', secrets.token_urlsafe(24)
        bootstrap_admin(config, username, password, '看板验收管理员')
        api_port, web_port = free_port(), free_port()
        env = {**os.environ, 'DATABASE_URL': config.database_url, 'JWT_SECRET': config.jwt_secret.get_secret_value(),
               'EMBEDDING_BASE_URL': 'http://127.0.0.1:18081/v1', 'EMBEDDING_MODEL': 'bge-m3', 'EMBEDDING_DIMENSION': '1024',
               'CHAT_BASE_URL': fixture.base_url, 'CHAT_MODEL': 'chat-protocol-fixture',
               'MODEL_ENDPOINT_ALLOWLIST': config.model_endpoint_allowlist,
               'API_PROXY_TARGET': f'http://127.0.0.1:{api_port}'}
        backend = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'knowledge_platform.app:create_app', '--factory',
                                    '--host', '127.0.0.1', '--port', str(api_port)], cwd=root, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        frontend = subprocess.Popen(['node', 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port',
                                     str(web_port), '--strictPort'], cwd=root / 'web', env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait_port(api_port, backend); wait_port(web_port, frontend)
            with httpx.Client(base_url=f'http://127.0.0.1:{api_port}', timeout=60) as api:
                token = api.post('/api/auth/login', json={'username': username, 'password': password}).json()['access_token']
                api.headers['Authorization'] = f'Bearer {token}'
                owner = api.get('/api/auth/me').json()['id']
                role = create(api, 'roles', name=f'analytics-reader-{uuid4()}', permissions=['chat:use','knowledge:read','faq:read'])
                reader = create(api, 'users', username=f'analytics-reader-{uuid4()}', display_name='真实浏览器夹具用户',
                                password=password, role_ids=[role['id']])
                assert api.put(f'/api/users/{owner}/operation-scope', json={'revision':0,'user_ids':[owner,reader['id']], 'department_ids':[]}).status_code == 200
                content = ('AX-100 维护规范：每运行500小时清洁滤网，操作前停机并切断电源。'
                           'E17 故障：冷却水流量不得低于12升/分钟。').encode()
                response = api.post('/api/documents/import', headers={'Idempotency-Key':str(uuid4())},
                                    files={'files':('analytics-browser-labelled.txt',content,'text/plain')},data={'acl':'{"global":true}'})
                assert response.status_code == 202, response.text
                task = response.json()['items'][0]
                assert ImportWorker(config).run_once(task_id=task['id'])
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel='msedge', headless=True)
                    context = browser.new_context(viewport={'width':1536,'height':1100})
                    page = context.new_page(); failures = []
                    page.on('pageerror', lambda exc:failures.append(str(exc)))
                    page.goto(f'http://127.0.0.1:{web_port}')
                    page.get_by_placeholder('请输入账号').fill(reader['username'])
                    page.get_by_placeholder('请输入密码').fill(password)
                    page.get_by_role('button',name='登录',exact=True).click()
                    page.get_by_role('menuitem',name='知识问答',exact=True).click()
                    question = page.get_by_placeholder('例如：AX-100 何时清洁？')
                    question.fill('AX-100 何时清洁')
                    page.get_by_role('button',name='发送问题',exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='回答完成')).to_be_visible(timeout=60000)
                    publish(api,question='报销截止日期是什么',answer='十二月一日之前完成。',variants=[])
                    question.fill('报销截止日期是什么')
                    page.get_by_role('button',name='发送问题',exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='回答完成')).to_be_visible(timeout=60000)
                    with connect(config) as db:
                        # Explicit label, never represent browser fixture calls as real Chat.
                        db.execute("UPDATE chat_turns SET identity_snapshot=identity_snapshot || '{\"fixture\":\"analytics-browser-chat-protocol\"}'::jsonb")
                    worker = AnalyticsWorker(config); worker.run_once()
                    overview = api.get('/api/analytics/dashboard').json()
                    assert overview['metrics']['completed'] == 2, overview['metrics']
                    assert overview['metrics']['faq_direct'] == 1
                    page.close(); context.close()
                    context = browser.new_context(viewport={'width':1536,'height':1100})
                    page = context.new_page(); page.on('pageerror',lambda exc:failures.append(str(exc)))
                    page.goto(f'http://127.0.0.1:{web_port}')
                    page.get_by_placeholder('请输入账号').fill(username)
                    page.get_by_placeholder('请输入密码').fill(password)
                    page.get_by_role('button',name='登录',exact=True).click()
                    page.get_by_role('menuitem',name='运营看板',exact=True).click()
                    expect(page.locator('.metric-cards')).to_contain_text('50.0%')
                    expect(page.locator('.question-ranking')).to_contain_text('AX-100')
                    expect(page.locator('.resource-ranking')).to_contain_text('文档')
                    expect(page.locator('.chart canvas')).to_have_count(4)
                    scope = page.get_by_role('combobox',name='运营范围')
                    expect(scope).to_be_enabled(); page.locator('.analytics-filters .el-select').nth(1).click(); page.get_by_role('option').filter(has_text='看板验收管理员').click()
                    expect(page.locator('.metric-cards')).to_contain_text('无完成样本')
                    expect(page.locator('.question-ranking li')).to_have_count(0)
                    page.locator('.analytics-filters .el-select').nth(1).click(); page.get_by_role('option').filter(has_text='真实浏览器夹具用户').click()
                    expect(page.locator('.metric-cards')).to_contain_text('50.0%')
                    page.locator('.analytics-filters .el-select').nth(0).click()
                    page.get_by_role('option',name='今天',exact=True).click()
                    expect(page.locator('.question-ranking')).to_contain_text('AX-100')
                    page.locator('.analytics-filters .el-select').nth(2).click()
                    page.get_by_role('option',name='技术故障',exact=True).click()
                    expect(page.locator('.chart canvas')).to_have_count(4)
                    page.locator('.analytics-filters .el-select').nth(2).click()
                    page.get_by_role('option',name='成功完成',exact=True).click()
                    page.screenshot(path=str(artifact/'browser-analytics.png'),full_page=True)
                    before = api.get('/api/analytics/dashboard').json()['metrics']['pv']
                    page.reload(); page.get_by_role('menuitem',name='运营看板',exact=True).click()
                    expect(page.locator('.metric-cards')).to_contain_text('50.0%')
                    assert api.get('/api/analytics/dashboard').json()['metrics']['pv'] == before+1
                    document = api.get('/api/documents/'+task['document_id']).json()
                    assert api.put('/api/documents/'+task['document_id']+'/acl', json={
                        'revision':document['revision'],'global':False,'user_ids':[reader['id']]}).status_code == 200
                    page.get_by_role('button',name='刷新',exact=True).click()
                    expect(page.locator('.question-ranking')).not_to_contain_text('AX-100')
                    expect(page.locator('.question-ranking')).to_contain_text('报销截止')
                    expect(page.locator('.resource-ranking')).not_to_contain_text('文档')
                    assert not failures, failures
                    browser.close()
                print('PASS Edge: visits/reload, ECharts trend/ranks/distribution, scope/period switch, ACL refresh; real PG+BGE, labelled Chat fixture',flush=True)
        finally:
            for process in (frontend,backend):
                process.terminate()
            for process in (frontend,backend):
                process.wait(timeout=15)


if __name__ == '__main__':
    main()
