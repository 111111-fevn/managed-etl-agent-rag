"""Edge acceptance: diagnose/retry a local failure, cancel, and retain UNKNOWN."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4

import httpx
from playwright.sync_api import expect, sync_playwright

from browser_models import free_port, wait_port
from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate
from knowledge_platform.knowledge.index import SourceIndex
from knowledge_platform.knowledge.worker import ImportWorker


def main():
    root = Path(__file__).resolve().parents[1]
    temporary = Path(os.environ['TEMP'])
    temporary.mkdir(parents=True, exist_ok=True)
    os.environ['TMP'] = str(temporary)
    config = Settings(database_url=os.environ['TEST_DATABASE_URL'], jwt_secret=secrets.token_urlsafe(48), _env_file=None,
                      embedding_base_url='http://127.0.0.1:18081/v1', embedding_model='bge-m3', embedding_dimension=1024,
                      model_endpoint_allowlist='http://127.0.0.1:18081/v1/embeddings',
                      knowledge_tokenizer_path=os.environ['KNOWLEDGE_TOKENIZER_PATH'])
    migrate(config)
    with connect(config) as db:
        db.execute('TRUNCATE knowledge_bases CASCADE')
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
        db.execute('TRUNCATE model_settings_history,model_settings,model_effective_versions')
    username, password = f'browser-recovery-{uuid4()}', secrets.token_urlsafe(24)
    bootstrap_admin(config, username, password, '恢复验收管理员')
    api_port, web_port = free_port(), free_port()
    env = {**os.environ, 'DATABASE_URL': config.database_url, 'JWT_SECRET': config.jwt_secret.get_secret_value(),
           'EMBEDDING_BASE_URL': 'http://127.0.0.1:18081/v1', 'EMBEDDING_MODEL': 'bge-m3', 'EMBEDDING_DIMENSION': '1024',
           'MODEL_ENDPOINT_ALLOWLIST': 'http://127.0.0.1:18081/v1/embeddings',
           'API_PROXY_TARGET': f'http://127.0.0.1:{api_port}', 'PYTHONPATH': str(root / 'src')}
    backend = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'knowledge_platform.app:create_app', '--factory',
                               '--host', '127.0.0.1', '--port', str(api_port)], cwd=root, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    frontend = subprocess.Popen(['node', 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', str(web_port),
                                 '--strictPort'], cwd=root / 'web', env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(api_port, backend); wait_port(web_port, frontend)
        api = httpx.Client(base_url=f'http://127.0.0.1:{api_port}/api')
        token = api.post('/auth/login', json={'username': username, 'password': password}).json()['access_token']
        api.headers['Authorization'] = f'Bearer {token}'

        class LosingReceipt(SourceIndex):
            """A durable protocol boundary that fails after the real inference was billed."""

            def index_document(self, records, adapter, **kwargs):
                def sink(request_id, receipt):
                    raise RuntimeError('injected_browser_receipt_loss')
                adapter.receipt_sink = sink
                return super().index_document(records, adapter, **kwargs)

        def upload(buffer, name):
            result = api.post('/documents/import', headers={'Idempotency-Key': str(uuid4())},
                              files={'files': (name, buffer, 'text/plain')}, data={'category': '恢复验收'})
            assert result.status_code == 202, result.text
            return result.json()['items'][0]

        def readable(task):
            row = next(r for r in api.get('/documents?view=manage').json()['items'] if r['id'] == task['document_id'])
            assert api.put(f"/documents/{task['document_id']}/acl",
                           json={'revision': row['revision'], 'global': True}).status_code == 200

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge', headless=True)
            page = browser.new_page(viewport={'width': 1440, 'height': 1100})

            def login(name):
                page.goto(f'http://127.0.0.1:{web_port}')
                page.get_by_placeholder('请输入账号').fill(name)
                page.get_by_placeholder('请输入密码').fill(password)
                page.get_by_role('button', name='登录', exact=True).click()
                page.get_by_role('menuitem', name='知识维护', exact=True).click()

            def refresh():
                page.get_by_role('button', name='刷新', exact=True).click()

            def task_row(task):
                return page.get_by_role('row').filter(has_text=task['id'])

            login(username)
            # A local pre-send failure is diagnosed and explicitly retried in the browser.
            failed_task = upload('本地故障修复后安全重试，只发送一次真实向量请求。'.encode(), 'browser-retry.txt')
            readable(failed_task)

            class LocalFailure(SourceIndex):
                def index_document(self, *args, **kwargs):
                    raise RuntimeError('injected_local_failure_before_send')

            failing = ImportWorker(config)
            failing.index = LocalFailure(config)
            assert failing.run_once(task_id=failed_task['id'])
            refresh()
            expect(task_row(failed_task)).to_contain_text('导入未完成，请检查服务配置或联系管理员')
            task_row(failed_task).get_by_role('button', name='重试', exact=True).click()
            expect(task_row(failed_task)).to_contain_text('排队')
            with connect(config) as db:
                db.execute("UPDATE knowledge_import_tasks SET next_run_at=now() WHERE id=%s", (failed_task['id'],))
            assert ImportWorker(config).run_once(task_id=failed_task['id'])
            completed = api.get(f"/tasks/{failed_task['id']}")
            assert completed.json()['status'] == 'ready', completed.text
            refresh()
            expect(task_row(failed_task)).to_contain_text('完成')
            assert api.get(f"/documents/{failed_task['document_id']}").status_code == 200
            # A claimed task offers Cancel and refuses nothing until the operator decides.
            cancelled_task = upload('取消场景：这篇在发布意图前被操作者终止。'.encode(), 'browser-cancel.txt')
            readable(cancelled_task)
            assert ImportWorker(config).claim(cancelled_task['id'])
            refresh()
            expect(task_row(cancelled_task)).to_contain_text('解析')
            task_row(cancelled_task).get_by_role('button', name='取消').click()
            expect(task_row(cancelled_task)).to_contain_text('已取消')
            expect(task_row(cancelled_task).get_by_role('button', name='取消')).to_have_count(0)
            expect(task_row(cancelled_task).get_by_role('button', name='重试')).to_have_count(0)
            assert api.get(f"/documents/{cancelled_task['document_id']}").status_code == 404
            # An UNKNOWN receipt keeps its safe note and offers neither Cancel nor Retry.
            uncertain_task = upload('不确定场景：真实推理已发生但回执未落库。'.encode(), 'browser-unknown.txt')
            readable(uncertain_task)
            worker = ImportWorker(config)
            worker.index = LosingReceipt(config)
            assert worker.run_once(task_id=uncertain_task['id'])
            refresh()
            expect(task_row(uncertain_task)).to_contain_text('请求结果待确认，暂不能重试')
            expect(task_row(uncertain_task).get_by_role('button', name='取消')).to_have_count(0)
            expect(task_row(uncertain_task).get_by_role('button', name='重试')).to_have_count(0)
            assert task_row(uncertain_task).locator('td').nth(3).inner_text().strip() == '1'
            assert api.get(f"/documents/{uncertain_task['document_id']}").status_code == 404
            page.screenshot(path=str(root / '.implementation/browser-knowledge-recovery.png'), full_page=True)
            browser.close()
        api.close()
        print('browser knowledge recovery: passed failure-diagnosis / safe-retry / cancel-before-publish / UNKNOWN-not-retryable')
    finally:
        for process in (frontend, backend):
            process.terminate()
            process.wait(timeout=10)


if __name__ == '__main__':
    main()
