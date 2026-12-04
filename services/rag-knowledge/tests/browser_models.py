"""Optional real-browser acceptance: TEST_DATABASE_URL must be an isolated test DB.

Run after npm ci in web and installing playwright in the test environment.
Uses installed Microsoft Edge, real PostgreSQL and the local BGE service.
"""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from knowledge_platform.bootstrap import bootstrap_admin
from knowledge_platform.config import Settings
from knowledge_platform.db import connect, migrate


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_port(port, process):
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError("Acceptance server exited before becoming ready")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("Acceptance server did not become ready")


def main():
    root = Path(__file__).resolve().parents[1]
    browser_temp = root / ".implementation" / "browser-temp"
    browser_temp.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = str(browser_temp)
    config = Settings(database_url=os.environ["TEST_DATABASE_URL"], jwt_secret=secrets.token_urlsafe(48), _env_file=None)
    migrate(config)
    with connect(config) as db:
        db.execute("TRUNCATE model_settings_history,model_settings,model_effective_versions")
    username, password = f"browser-models-{uuid4()}", secrets.token_urlsafe(24)
    bootstrap_admin(config, username, password, "模型验收管理员")
    api_port, web_port = free_port(), free_port()
    env = {**os.environ, "DATABASE_URL": config.database_url, "JWT_SECRET": config.jwt_secret.get_secret_value(),
           "MODEL_ENDPOINT_ALLOWLIST": "http://127.0.0.1:18081/v1/embeddings", "CHAT_MODEL": "deployment-chat-model", "CHAT_TIMEOUT": "12",
           "API_PROXY_TARGET": f"http://127.0.0.1:{api_port}", "PYTHONPATH": str(root / "src")}
    backend = subprocess.Popen([sys.executable, "-m", "uvicorn", "knowledge_platform.app:create_app", "--factory",
                                "--host", "127.0.0.1", "--port", str(api_port)], cwd=root, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    frontend = subprocess.Popen(["node", "node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", str(web_port),
                                 "--strictPort"], cwd=root / "web", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(api_port, backend)
        wait_port(web_port, frontend)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            page.goto(f"http://127.0.0.1:{web_port}")
            page.get_by_placeholder("请输入账号").fill(username)
            page.get_by_placeholder("请输入密码").fill(password)
            page.get_by_role("button", name="登录", exact=True).click()
            page.get_by_role("menuitem", name="模型设置").click(timeout=5000)
            expect(page.get_by_label("Chat 模型")).to_be_disabled()
            expect(page.get_by_label("Chat 超时（秒）")).to_be_disabled()
            expect(page.get_by_label("Chat 超时（秒）")).to_have_value("12")
            expect(page.get_by_text("请求超时（秒） · 环境变量锁定", exact=True)).to_be_visible()
            expect(page.get_by_label("Embedding 超时（秒）")).to_have_value("30")
            expect(page.get_by_text("环境变量锁定", exact=False).first).to_be_visible()
            page.get_by_label("Embedding 地址").fill("http://127.0.0.1:18081/v1")
            page.get_by_label("Embedding 模型").fill("bge-m3")
            page.get_by_label("Embedding 维度").fill("1024")
            page.get_by_label("Embedding 超时（秒）").fill("42")
            with page.expect_response(lambda response: response.url.endswith('/api/settings') and response.request.method == 'PUT') as saved_response:
                page.get_by_role("button", name="保存设置", exact=True).click()
            saved = saved_response.value.json()
            assert saved["embedding"]["timeout"] == 42
            assert saved["chat"]["timeout"] == 12
            version = saved["effective_version"]
            expect(page.get_by_text("已保存，修订 1", exact=False)).to_be_visible()
            page.reload()
            page.get_by_role("menuitem", name="模型设置").click()
            expect(page.get_by_label("Embedding 模型")).to_have_value("bge-m3")
            expect(page.get_by_label("Embedding 超时（秒）")).to_have_value("42")
            expect(page.get_by_label("Chat 超时（秒）")).to_be_disabled()
            expect(page.locator(f'code[title="{version}"]').first).to_be_visible()
            expect(page.get_by_role("heading", name="有效配置版本记录", exact=True)).to_be_visible()
            expect(page.get_by_text("未知；部署方需确认服务商的数据保留策略", exact=True).first).to_be_visible()
            with page.expect_response(lambda response: response.url.endswith('/api/settings/test')) as connection:
                page.get_by_role("button", name="验证 Embedding 连接", exact=True).click()
            receipt = connection.value.json()["receipt"]
            assert receipt["input_tokens"] > 0
            assert receipt["output_tokens"] is None
            assert receipt["usage_source"] == "provider"
            assert receipt["effective_version"] == version
            expect(page.get_by_text("连接成功：1 条向量，1024 维", exact=False)).to_be_visible(timeout=30000)
            expect(page.get_by_text("输出 tokens：未知", exact=False)).to_be_visible()
            expect(page.get_by_role("cell", name="1", exact=True).first).to_be_visible()
            print("PASS browser: independent timeouts save/reload/env lock, effective version/history/receipt, disclosure, real BGE connection (1024d)")
            print(json.dumps({"receipt": receipt, "embedding_timeout": saved["embedding"]["timeout"], "chat_timeout": saved["chat"]["timeout"]}))
            browser.close()
    finally:
        for process in (frontend, backend):
            process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    main()
