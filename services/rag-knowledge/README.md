# 知识库管理平台

平台提供身份与组织、模型设置、多格式持久导入、真实向量和 BM25 索引、四维读取授权与知识治理台账。知识维护支持 PDF（含本地 OCR）、Markdown、DOCX、TXT 的批量及目录导入，后台 worker 完成索引后才 ready；正文和切片修订准备新版本，发布前读者继续读取旧版。停用、逻辑删除、范围受控问答审计和个人多轮会话均独立核验当前权限。默认拒绝文档可从治理台账配置 ACL，管理身份不自动获得正文读取权。恢复、取消/重试与 UNKNOWN 人工裁决沿用持久任务预算。真实 Chat 仍待用户配置：问答成功/断流/错误路径以无 API key 的 chat-only 隔离协议 fixture 验证，真实 PostgreSQL/vector/BM25/embedding 链路不替换；不代表真实 Chat 质量或 usage 已验收。规格见 [GitHub #1](https://github.com/yb2915722928-cpu/-/issues/1)，内容治理执行证据见 [#8–#11 集成验收](docs/verification/integration-issues-8-11.md)，FAQ 挖掘、独立发布与知识缺口闭环见 [#12–#14 集成验收](docs/verification/integration-issues-12-14.md)。

部署说明：[模型配置与调用](docs/model-settings.md)、[本地 BGE 服务](docs/local-embedding.md)、[PostgreSQL 与扩展](docs/postgres.md)、[TXT 导入、授权问答与恢复](docs/knowledge.md)。验收记录：[T04 导入验收](docs/verification/knowledge-t04.md)、[T05 问答验收](docs/verification/knowledge-t05.md)、[T06 恢复验收](docs/verification/knowledge-t06.md)、[双轴审查修复验证](docs/verification/review-fixes.md)。

## 本机启动

需要 Python 3.12+、Node.js 20.19+（或 22.12+）、npm，以及独立 PostgreSQL 数据库。认证链路只需 PostgreSQL；检索需要同一实例可用的 `vector`（pgvector）和 `pg_search` 扩展。导入与问答需配置 Embedding，生成回答另需 Chat；两类模型的最终请求 URL 都必须在 `MODEL_ENDPOINT_ALLOWLIST` 中明确允许。数据库及扩展环境由部署者构建，不访问只读复用源目录。

以下命令在仓库根目录 PowerShell 执行：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[test]"
Copy-Item .env.example .env
.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
```

编辑 `.env`，填写已创建数据库的 `DATABASE_URL`，将生成值填入 `JWT_SECRET`（至少32字符）。示例账号和密钥均为占位符，部署时必须替换；不提交 `.env`。数据库连接用户需具备业务表建表及读写权限；检索扩展由数据库管理员提前安装。

```powershell
.venv\Scripts\knowledge-platform.exe migrate
.venv\Scripts\knowledge-platform.exe bootstrap-admin --username admin --display-name 平台管理员
.venv\Scripts\knowledge-platform.exe check-db
.venv\Scripts\python.exe -m uvicorn knowledge_platform.app:create_app --factory --reload --host 127.0.0.1 --port 8000
```

`bootstrap-admin` 交互输入并确认至少12字符密码，不将密码写入命令历史，数据库仅保存 Argon2 哈希。重复执行同名账号不会重设密码、启用账号或扩大能力。`migrate` 使用事务锁和迁移记录，重复执行无变化；应用启动不会偷偷建表。`check-db` 输出 PG 版本、已应用迁移、两个扩展的可安装版本与已安装版本，缺扩展退出码为1；此时认证仍可用，但不能宣称检索验收已就绪。

导入与恢复任务由常驻 worker 执行，与 API 读取同一 `.env`，需独立保持运行：

```powershell
.venv\Scripts\knowledge-platform.exe worker
```

运维或验收单次领取：`.venv\Scripts\knowledge-platform.exe worker --once`，只处理当前到期的一件任务，不等待退避结束。失败任务需由管理人在界面申请安全重试，或对 UNKNOWN 请求完成可重试裁决，再按 `KNOWLEDGE_RETRY_BACKOFF_SECONDS`（环境值为 JSON 数组，默认 `[5,15]` 秒）有界退避；末值对后续尝试重复，deadline 与尝试次数不刷新。UNKNOWN 计费状态不自动重发。详见 [TXT 导入、授权问答与恢复](docs/knowledge.md)。

FAQ 候选挖掘使用独立的持久化调度 worker。先在「FAQ 候选」中给运营人员分配明确用户或直属部门范围，再设置统计窗口、最低频次和语义余弦阈值；手动任务和到期配置由此进程执行：

```powershell
.venv\Scripts\knowledge-platform.exe mining-worker
# 单次调度到期配置，并最多领取一件挖掘任务
.venv\Scripts\knowledge-platform.exe mining-worker --once
```

候选需人工编辑或驳回，不会自动上线。参考资料依当前文档读取权限展示；运营范围或支撑资料变化后须重新审核。FAQ 发布时另外明确设置 FAQ 自身 ACL，读取权独立于来源文档。知识缺口仅从检索技术完整且依据不足的问答收集；补文任务关联具体已发布文档版本，并以原充分性策略重新检索，验证通过后才解决。

已发布、启用且允许直答的 FAQ 优先按当前读取权限进行精确/语义匹配；命中输出完整标准答案及 FAQ 引用，不调用 Chat。缓存仅保存定位信息，每轮重新核对 ACL 和发布版本。运营看板还需要常驻分析 worker，将问答事件幂等投影；未启动时页面会显示积压和延迟：

```powershell
.venv\Scripts\knowledge-platform.exe analytics-worker
# 全量历史重新入队并处理一批，随后保持常驻 worker 消化积压
.venv\Scripts\knowledge-platform.exe analytics-worker --replay --once
```

详细启停、诊断、备份恢复与数据保留边界见 [运维手册](docs/operations.md)；FAQ 缓存与运营看板的验证见 [FAQ 直答](docs/verification/faq-cache-t13.md)、[运营看板](docs/verification/analytics-t15.md)。

另开终端：

```powershell
Set-Location web
npm ci
npm run dev
```

浏览器打开 `http://127.0.0.1:5173`，用初始账号登录。Vite 将 `/api` 代理到 `http://127.0.0.1:8000`。当前身份会从服务端刷新能力；退出撤销当前会话，旧令牌立即失效；刷新页面/重启后端后会恢复尚未过期的服务端会话。令牌保存在当前标签页的 sessionStorage，关闭该标签页需重新登录。

若本机 8000 或 5173 已被其他服务占用，保留既有服务，改用后端 18000、前端 15173。在根目录启动后端：

```powershell
.venv\Scripts\python.exe -m uvicorn knowledge_platform.app:create_app --factory --reload --host 127.0.0.1 --port 18000
```

另一个终端设置开发代理后启动前端：

```powershell
Set-Location web
$env:API_PROXY_TARGET = 'http://127.0.0.1:18000'
npm run dev -- --port 15173 --strictPort
```

此时浏览器打开 `http://127.0.0.1:15173`，API 文档为 `http://127.0.0.1:18000/docs`。`API_PROXY_TARGET` 由 Vite 服务端读取环境变量，也可写在 `web/.env.local`；默认仍是 `http://127.0.0.1:8000`，不会暴露为客户端配置。

默认 API 文档：`http://127.0.0.1:8000/docs`。生产构建用 `npm run build`，将 `web/dist` 交给同源 Web 服务并反向代理 `/api` 到后端；Vite 开发代理不包含在静态产物中。问答 SSE 要求反代关闭响应缓冲（如 nginx `proxy_buffering off;`，或响应头 `X-Accel-Buffering: no`），且读超时大于单轮问答总预算 `CHAT_TURN_SECONDS`（默认 180 秒；检索另有 `CHAT_RETRIEVAL_TIMEOUT` 默认 30 秒，模型请求受各类独立 timeout 限制），否则流式增量被缓冲成整段或中途断开。

## 配置与状态

部署环境变量覆盖根目录 `.env`。`DATABASE_URL` 与 `JWT_SECRET` 必填，其他值（含导入与问答预算 `KNOWLEDGE_*`、`CHAT_*`）见 `.env.example` 与 [TXT 导入、授权问答与恢复](docs/knowledge.md)；不默认连接任何外部地址或源项目。更换 JWT 密钥会使旧 JWT 无效。配置由应用实例启动时读取。

- `GET /api/health`：公开最小存活状态和应用版本，不连接数据库。
- `GET /api/health/ready`：要求当前身份及 `settings:read`，查询数据库版本、迁移和扩展状态。
- `knowledge-platform check-db`：部署端完整依赖诊断，扩展未全部安装时明确失败。

## 当前认证接口与后续扩展

- `POST /api/auth/login`：JSON `{username, password}`，返回 `{access_token,token_type,expires_at,user}`；用户名不存在、密码错误和账号停用使用同一401错误。
- `GET /api/auth/me`：Bearer JWT，返回 `{id,username,display_name,department_id,role_ids,permissions,enabled,authz_revision}`；不返回哈希或服务端会话标识。
- `POST /api/auth/logout`：撤销当前登录会话，204。
- 错误为 `{code,detail,request_id}`，响应包含 `X-Request-ID`；校验错误不回显提交的密码。

后续后端模块放在 `src/knowledge_platform`，在 `create_app` 中注册路由，复用 `db.Db` 每请求同步 psycopg 连接、`auth.CurrentUser` 当前权威身份和 `auth.require_permission("资源:操作")`。数据库行采用字典访问；业务 ID 为 UUID 字符串；新 SQL 迁移依序追加到 `migrations`，已应用迁移不能修改。角色/部门/权限变化要在事务内提升受影响用户 `authz_revision`，所有内容接口仍独立检查读取 ACL、管理范围和运营范围。管理员仅具有显式资源操作能力，没有全库正文读取特权。

前端通过 `web/src/api.ts` 的 `api<T>("/path", options)` 访问 API，新视图在 `web/src/views/index.ts` 注册 `{id,label,permission,component}`，视图接收 `user` 属性。菜单能力只控制展示，后端必须继续校验每个端点。

## 验证

```powershell
# 预先创建独立测试库并安装 vector/pg_search；测试会清空业务数据，禁止指向正式库。
# HTTP/浏览器问答测试仅允许 knowledge_t05_test、knowledge_integration_test、knowledge_review_test。
$env:TEST_DATABASE_URL = 'postgresql://user:password@127.0.0.1:5432/knowledge_review_test'
# 先按“本地 BGE 服务”说明启动真实 BGE-M3 TEI（集成测试固定使用本机 18081）。
$env:KNOWLEDGE_TOKENIZER_PATH = 'C:\models\bge-m3\tokenizer.json'
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m compileall -q src tests
Set-Location web
npm run build
```

HTTP 公开行为测试使用真实 PostgreSQL；导入、恢复与问答还需要真实 BGE-M3 TEI、可读取的完整 tokenizer 以及 vector/pg_search 索引，不能只启动空 PostgreSQL。Chat-only 协议 fixture 由测试启动，无需 API key。没有设置 `TEST_DATABASE_URL` 时明确跳过数据库验收，不使用 SQLite 或数据库替身。测试会清空业务数据并留下随机用户名账号，只能在上述专用、可丢弃测试库运行。

T05 问答与 T06 恢复的验收分别见 [T05 问答验收](docs/verification/knowledge-t05.md)、[T06 恢复验收](docs/verification/knowledge-t06.md)；最终93项回归、双轴复核和正式环境证据见 [#2–#7 集成收口](docs/verification/integration-issues-2-7.md)。ANN、并发压力与真实 Chat 质量/usage 未验证。

## 规格与业务约束

阅读 [需求规格](docs/requirements.md)、[领域术语](GLOSSARY.md)、[架构设计](docs/architecture.md)、[接口契约](docs/api-contract.md)、[复用核实](docs/reuse-assessment.md) 和 [验收方案](docs/acceptance.md)。关键规则：默认拒绝，四维 OR 读取授权；直属部门精确匹配；管理/运营范围和正文 ACL 分别检查；检索源限定授权范围；FAQ 独立授权。

架构决定：[授权前置](docs/adr/0001-authorized-retrieval-and-hidden-existence.md)、[FAQ独立授权](docs/adr/0002-independent-faq-authorization.md)、[内容快照与当前授权](docs/adr/0003-content-snapshots-and-current-authorization.md)、[对账后的平台快照发布](docs/adr/0004-reconciled-platform-snapshot-publication.md)、[持久导入恢复](docs/adr/0005-durable-import-recovery.md)、[授权问答轮次](docs/adr/0006-authorized-chat-turns.md)。工单遵循 [项目工单约定](docs/agents/issue-tracker.md)。平台所有数据与索引均在当前仓库环境中独立部署与运行。
