"""Minimal real Edge/HTTP path with real PostgreSQL/BGE TEI and chat-only fixture."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from uuid import uuid4

import httpx
from playwright.sync_api import expect, sync_playwright

from browser_models import free_port, wait_port
from chat_protocol import ChatProtocolServer
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate
from knowledge_platform.knowledge.worker import ImportWorker


def main():
    root = Path(__file__).resolve().parents[1]
    from psycopg.conninfo import conninfo_to_dict
    assert conninfo_to_dict(os.environ['TEST_DATABASE_URL'])['dbname'] in {'knowledge_t05_test', 'knowledge_integration_test', 'knowledge_review_test'}
    (root / '.implementation').mkdir(exist_ok=True)
    with ChatProtocolServer() as fixture:
        config = Settings(database_url=os.environ['TEST_DATABASE_URL'], jwt_secret=secrets.token_urlsafe(48), _env_file=None,
                          embedding_base_url='http://127.0.0.1:18081/v1', embedding_model='bge-m3', embedding_dimension=1024,
                          chat_base_url=fixture.base_url, chat_model='chat-protocol-fixture',
                          model_endpoint_allowlist=f'http://127.0.0.1:18081/v1/embeddings,{fixture.endpoint}',
                          knowledge_tokenizer_path=os.environ['KNOWLEDGE_TOKENIZER_PATH'])
        migrate(config)
        with connect(config) as db:
            db.execute('TRUNCATE chat_turns,chat_conversations,knowledge_bases CASCADE')
            db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
            db.execute('TRUNCATE model_settings_history,model_settings,model_effective_versions')
        username, password = f'browser-chat-{uuid4()}', secrets.token_urlsafe(24)
        bootstrap_admin(config, username, password, '问答验收管理员')
        api_port, web_port = free_port(), free_port()
        print(f'chat browser temporary ports: API={api_port}, web={web_port}, fixture={fixture.port}', flush=True)
        env = {**os.environ, 'DATABASE_URL': config.database_url, 'JWT_SECRET': config.jwt_secret.get_secret_value(),
               'EMBEDDING_BASE_URL': 'http://127.0.0.1:18081/v1', 'EMBEDDING_MODEL': 'bge-m3', 'EMBEDDING_DIMENSION': '1024',
               'CHAT_BASE_URL': fixture.base_url, 'CHAT_MODEL': 'chat-protocol-fixture',
               'MODEL_ENDPOINT_ALLOWLIST': config.model_endpoint_allowlist,
               'API_PROXY_TARGET': f'http://127.0.0.1:{api_port}', 'PYTHONPATH': str(root / 'src')}
        backend = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'knowledge_platform.app:create_app', '--factory',
                                    '--host', '127.0.0.1', '--port', str(api_port)], cwd=root, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        frontend = subprocess.Popen(['node', 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port',
                                     str(web_port), '--strictPort'], cwd=root / 'web', env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait_port(api_port, backend); wait_port(web_port, frontend)
            with httpx.Client(base_url=f'http://127.0.0.1:{api_port}/api', timeout=30) as api:
                token = api.post('/auth/login', json={'username': username, 'password': password}).json()['access_token']
                api.headers['Authorization'] = f'Bearer {token}'
                text = ('AX-100 维护规范：AX-100 每运行500小时清洁滤网，操作前停机并切断电源。'
                        'E17 故障说明：冷却水流量不得低于12升/分钟，恢复水流后按复位键。'
                        '本资料不包含保修费用或其他型号维护周期。').encode('utf-8')
                imported = api.post('/documents/import', headers={'Idempotency-Key': str(uuid4())},
                                    files={'files': ('chat-browser.txt', text, 'text/plain')}, data={'acl': '{"global":true}'})
                assert imported.status_code == 202, imported.text
                task = imported.json()['items'][0]
                assert ImportWorker(config).run_once(task_id=task['id'])
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel='msedge', headless=True)
                    context = browser.new_context(viewport={'width': 1440, 'height': 1100}, permissions=['clipboard-read', 'clipboard-write'])
                    page = context.new_page()
                    failures = []
                    page.on('pageerror', lambda exc: failures.append(str(exc)))
                    page.goto(f'http://127.0.0.1:{web_port}')
                    page.get_by_placeholder('请输入账号').fill(username)
                    page.get_by_placeholder('请输入密码').fill(password)
                    page.get_by_role('button', name='登录', exact=True).click()
                    page.get_by_role('menuitem', name='知识问答', exact=True).click()
                    question = page.get_by_placeholder('例如：AX-100 何时清洁？')
                    question.fill('AX-100 何时清洁')
                    page.get_by_role('button', name='发送问题', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='回答完成')).to_be_visible(timeout=30000)
                    expect(page.locator('.markdown-answer')).to_contain_text('500')
                    expect(page.locator('.markdown-answer code .hljs-number')).to_have_text('500')
                    page.get_by_role('button', name='复制代码', exact=True).click()
                    assert 'interval = 500' in page.evaluate('navigator.clipboard.readText()')
                    page.get_by_role('button', name='复制回答', exact=True).click()
                    assert '[证据1]' in page.evaluate('navigator.clipboard.readText()')
                    page.get_by_role('button', name='定位片段', exact=False).first.click()
                    dialog = page.get_by_role('dialog', name='引用原文')
                    expect(dialog.locator('.source-chunk')).to_contain_text('500', timeout=10000)
                    with page.expect_download() as download:
                        dialog.get_by_role('button', name='下载原文', exact=True).click()
                    assert download.value.suggested_filename
                    page.screenshot(path=str(root / '.implementation/browser-chat.png'), full_page=True)
                    dialog.get_by_role('button', name='Close this dialog').click()
                    # Continue, reload, then delete only this user's persisted session.
                    question.fill('AX-100 清洁前注意什么')
                    page.get_by_role('button', name='发送问题', exact=True).click()
                    expect(page.get_by_role('status').filter(has_text='回答完成')).to_be_visible(timeout=30000)
                    assert len(api.get('/chat/conversations').json()['items']) == 1
                    session = api.get('/chat/conversations').json()['items'][0]
                    assert session['turn_count'] == 2
                    page.reload()
                    page.get_by_role('menuitem', name='知识问答', exact=True).click()
                    page.locator('.session-toolbar .el-select').click()
                    page.get_by_role('option').filter(has_text='2 轮').click()
                    expect(page.locator('.history-message')).to_have_count(2)
                    page.get_by_role('button', name='删除会话', exact=True).click()
                    page.get_by_role('button', name='Yes', exact=True).click()
                    expect(page.locator('.history-message')).to_have_count(0)
                    assert api.get('/chat/conversations').json()['items'] == []
                    # File and directory selectors preserve nested browser-relative names.
                    page.get_by_role('menuitem', name='知识维护', exact=True).click()
                    page.get_by_label('选择文件', exact=True).set_input_files([
                        {'name': 'one.txt', 'mimeType': 'text/plain', 'buffer': b'one'},
                        {'name': 'two.md', 'mimeType': 'text/markdown', 'buffer': b'two'},
                    ])
                    with tempfile.TemporaryDirectory() as folder:
                        nested = Path(folder) / 'nested'
                        nested.mkdir()
                        (nested / 'inside.txt').write_text('nested', encoding='utf-8')
                        page.get_by_label('选择文件夹', exact=True).set_input_files(folder)
                    expect(page.locator('.import-path')).to_have_count(3)
                    expect(page.locator('.import-path').filter(has_text='nested/inside.txt')).to_have_count(1)
                    dropped = page.evaluate_handle("""() => {
                        const transfer = new DataTransfer();
                        transfer.items.add(new File(['dropped'], 'dropped.txt', {type: 'text/plain'}));
                        return transfer;
                    }""")
                    page.locator('.import-dropzone').dispatch_event('drop', {'dataTransfer': dropped})
                    expect(page.locator('.import-path').filter(has_text='dropped.txt')).to_have_count(1)
                    expect(page.locator('.import-path')).to_have_count(4)
                    page.get_by_text('治理台账', exact=True).click()
                    page.get_by_role('button', name='索引代次', exact=True).first.click()
                    generation = page.get_by_role('dialog', name='准备索引新代次')
                    expect(generation.get_by_label('Embedding 服务地址', exact=True)).to_have_value('http://127.0.0.1:18081/v1')
                    expect(generation.get_by_label('模型', exact=True)).to_have_value('bge-m3')
                    expect(generation.get_by_role('spinbutton')).to_have_value('1024')
                    generation.get_by_role('button', name='Close this dialog').click()
                    page.get_by_role('button', name='切片维护', exact=True).first.click()
                    editor = page.get_by_role('dialog', name='知识切片维护')
                    editor.get_by_role('button', name='修订', exact=True).first.click()
                    editor.locator('textarea').fill('AX-100 每运行500小时清洁滤网。人工切片修订。')
                    with page.expect_response(lambda response: '/chunks/' in response.url and response.request.method == 'PUT') as revised:
                        editor.get_by_role('button', name='提交切片修订', exact=True).click()
                    assert revised.value.status == 202
                    page.get_by_role('menuitem', name='问答审计', exact=True).click()
                    page.locator('.audit-scope .el-select').click()
                    page.get_by_role('option').filter(has_text='问答验收管理员').last.click()
                    expect(page.get_by_role('button', name='保存范围', exact=True)).to_be_enabled()
                    page.get_by_role('menuitem', name='知识问答', exact=True).click()
                    # Revoke all reads and prove a new ask gives generic insufficiency.
                    document = api.get(f"/documents/{task['document_id']}").json()
                    assert api.put(f"/documents/{task['document_id']}/acl", json={'revision': document['revision'], 'global': False}).status_code == 200
                    question.fill('AX-100 何时清洁')
                    page.get_by_role('button', name='发送问题', exact=True).click()
                    expect(page.locator('.answer-card .markdown-answer')).to_contain_text('不足以回答', timeout=30000)
                    expect(page.get_by_role('button', name='定位片段', exact=False)).to_have_count(0)
                    # A 21-item batch must retain the oldest task beyond /tasks page 1.
                    page.get_by_role('menuitem', name='知识维护', exact=True).click()
                    page.get_by_label('选择文件', exact=True).set_input_files([
                        {'name': f'batch-{index:02d}.txt', 'mimeType': 'text/plain', 'buffer': f'batch {index}'.encode()}
                        for index in range(21)
                    ])
                    page.get_by_role('button', name='提交待处理文件', exact=True).click()
                    expect(page.locator('.import-card .el-table__row').filter(has_text='batch-20.txt')).to_contain_text('任务 ', timeout=60000)
                    expect(page.locator('.import-summary')).to_contain_text('处理中 21')
                    batch_tasks = api.get('/tasks?page=2').json()['items']
                    first_row = page.locator('.import-card .el-table__row').filter(has_text='batch-00.txt')
                    oldest = next(item for item in batch_tasks if item['id'] in first_row.inner_text())
                    assert ImportWorker(config).run_once(task_id=oldest['id'])
                    page.get_by_role('button', name='刷新', exact=True).click()
                    expect(first_row).to_contain_text('完成', timeout=30000)
                    expect(first_row.get_by_role('progressbar')).to_have_attribute('aria-valuenow', '100')
                    expect(page.locator('.import-summary')).to_contain_text('已完成 1')
                    assert not failures, failures
                    browser.close()
            print('chat browser passed: navigation/fetch-SSE/Markdown/highlight/copy/citation/chunk/download/ACL-change', flush=True)
        finally:
            for process in (frontend, backend):
                process.terminate()
                process.wait(timeout=10)


if __name__ == '__main__':
    main()
