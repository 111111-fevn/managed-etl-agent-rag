"""One real Edge path: upload, default-deny governance, ACL-only manager, read."""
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
from knowledge_platform.knowledge.worker import ImportWorker


def main():
    root = Path(__file__).resolve().parents[1]
    temporary = root / '.implementation/browser-temp'
    temporary.mkdir(parents=True, exist_ok=True)
    os.environ['TEMP'] = os.environ['TMP'] = str(temporary)
    config = Settings(database_url=os.environ['TEST_DATABASE_URL'], jwt_secret=secrets.token_urlsafe(48), _env_file=None,
                      embedding_base_url='http://127.0.0.1:18081/v1', embedding_model='bge-m3', embedding_dimension=1024,
                      model_endpoint_allowlist='http://127.0.0.1:18081/v1/embeddings',
                      knowledge_tokenizer_path=os.environ['KNOWLEDGE_TOKENIZER_PATH'])
    migrate(config)
    with connect(config) as db:
        db.execute('TRUNCATE knowledge_bases CASCADE')
        db.execute("INSERT INTO knowledge_bases(id) VALUES ('default')")
        db.execute('TRUNCATE model_settings_history,model_settings,model_effective_versions')
    username, password = f'browser-knowledge-{uuid4()}', secrets.token_urlsafe(24)
    bootstrap_admin(config, username, password, '知识验收管理员')
    api_port, web_port = free_port(), free_port()
    env = {**os.environ, 'DATABASE_URL':config.database_url, 'JWT_SECRET':config.jwt_secret.get_secret_value(),
           'EMBEDDING_BASE_URL':'http://127.0.0.1:18081/v1', 'EMBEDDING_MODEL':'bge-m3', 'EMBEDDING_DIMENSION':'1024',
           'MODEL_ENDPOINT_ALLOWLIST':'http://127.0.0.1:18081/v1/embeddings',
           'API_PROXY_TARGET':f'http://127.0.0.1:{api_port}', 'PYTHONPATH':str(root/'src')}
    backend = subprocess.Popen([sys.executable,'-m','uvicorn','knowledge_platform.app:create_app','--factory','--host','127.0.0.1','--port',str(api_port)],cwd=root,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    frontend = subprocess.Popen(['node','node_modules/vite/bin/vite.js','--host','127.0.0.1','--port',str(web_port),'--strictPort'],cwd=root/'web',env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        wait_port(api_port,backend); wait_port(web_port,frontend)
        api = httpx.Client(base_url=f'http://127.0.0.1:{api_port}/api')
        token = api.post('/auth/login',json={'username':username,'password':password}).json()['access_token']
        api.headers['Authorization'] = f'Bearer {token}'
        role = api.post('/roles',json={'name':f'acl-only-{uuid4()}','permissions':['knowledge:acl']}).json()
        governor_name = f'governor-{uuid4()}'
        governor = api.post('/users',json={'username':governor_name,'display_name':'只配授权的管理人','password':password,'role_ids':[role['id']]}).json()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge',headless=True)
            page = browser.new_page(viewport={'width':1440,'height':1100})
            def login(name):
                page.goto(f'http://127.0.0.1:{web_port}')
                page.get_by_placeholder('请输入账号').fill(name)
                page.get_by_placeholder('请输入密码').fill(password)
                page.get_by_role('button',name='登录',exact=True).click()
                page.get_by_role('menuitem',name='知识维护',exact=True).click()
            login(username)
            page.locator('input[type=file]').set_input_files({'name':'browser-refund.txt','mimeType':'text/plain','buffer':'退款必须七天内提交，保留发票。'.encode()})
            with page.expect_response(lambda r:r.url.endswith('/api/documents/import') and r.request.method=='POST') as accepted:
                page.get_by_role('button',name='上传 TXT',exact=True).click()
            task = accepted.value.json()['items'][0]
            assert ImportWorker(config).run_once(task_id=task['id'])
            page.get_by_role('button',name='刷新',exact=True).click()
            expect(page.get_by_role('row').filter(has_text=task['document_id'])).to_contain_text('无读取权限')
            expect(page.get_by_role('row').filter(has_text=task['id'])).to_contain_text('browser-refund.txt')
            row = next(r for r in api.get('/documents?view=manage').json()['items'] if r['id']==task['document_id'])
            assert api.put(f"/documents/{task['document_id']}/managers",json={'revision':row['revision'],'manager_ids':[governor['id'],api.get('/auth/me').json()['id']]}).status_code==200
            page.evaluate('sessionStorage.clear()'); page.reload()
            login(governor_name)
            expect(page.get_by_role('button',name='上传 TXT',exact=True)).to_have_count(0)
            expect(page.get_by_role('row').filter(has_text=task['document_id'])).to_contain_text('无读取权限')
            expect(page.get_by_role('row').filter(has_text=task['id'])).not_to_contain_text('browser-refund.txt')
            page.get_by_role('button',name='读取授权',exact=True).click()
            page.get_by_role('dialog',name='读取授权',exact=True).locator('.el-switch').click()
            page.get_by_role('button',name='保存读取授权',exact=True).click()
            expect(page.get_by_role('dialog',name='读取授权',exact=True)).to_be_hidden()
            expect(page.get_by_role('button',name='阅读',exact=True)).to_have_count(0)
            page.evaluate('sessionStorage.clear()'); page.reload()
            login(username)
            page.get_by_role('button',name='阅读',exact=True).click()
            expect(page.get_by_role('dialog',name='文档正文')).to_contain_text('退款必须七天内提交')
            page.screenshot(path=str(root/'.implementation/browser-knowledge.png'),full_page=True)
            browser.close()
        api.close()
        print('browser knowledge: passed upload/default-deny/ACL-only governance/current read')
    finally:
        for process in (frontend,backend):
            process.terminate()
            process.wait(timeout=10)


if __name__=='__main__':
    main()
