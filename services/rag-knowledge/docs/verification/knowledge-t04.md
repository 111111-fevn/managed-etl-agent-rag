# T04 TXT 导入、四维授权与治理验收

实施工作树 `.worktrees/t04`，测试只使用独占 PostgreSQL 数据库 `knowledge_t04_test`。以下 31 条真实 HTTP/worker 测试、真实 Edge 浏览器路径与独立 wheel 检查均在 2026-11-14 由父代理复跑确认；实施代理完成实现后中断，剩余验证、提交由父代理完成。正式业务库的迁移与导入证据单列在最后。

## 真实依赖

- PostgreSQL 17.11（`server_version=170011`）、pgvector 0.8.6、pg_search 0.26.4，容器 `knowledge-platform-postgres`，127.0.0.1:55432。
- 本地 BGE-M3 经 CPU TEI 1.8.3 提供 OpenAI 兼容 `/v1/embeddings`，`bge-m3`，1024 维，部署上限 512 tokens、无自动截断；tokenizer 使用 `.local/models/bge-m3/tokenizer.json`。
- 复用源 `<upstream-rag-core>` 保持只读；运行代码只有本仓库 `src/app` 副本。

## HTTP 与 worker（真实 PostgreSQL + 真实推理）

`tests/test_knowledge_http.py`、`tests/test_knowledge_permissions.py`、`tests/test_knowledge_publication.py` 连同既有认证/组织/模型测试共 **31 passed，51.90s**：

1. **持久导入与默认拒绝**：`POST /api/documents/import` 生成持久文档与任务，状态 `queued`；worker `run_once` 走完 parsing/embedding/indexing 后 `ready`；真实向量与 BM25 索引发布前不可读——治理列表标题为 `null`、`can_read=false`，`GET /api/documents/{id}` 与 `/api/documents` 都为 404/空。
2. **幂等与预算**：同 `Idempotency-Key` 同正文返回同一 task；同键不同正文 409；超过 1 MiB 413；非 TXT 422；`POST /api/documents`（文本创建）由独立能力 `knowledge:create` 控制，同样幂等。
3. **四维 ACL**：全局、直属部门、角色、个人四种各自放行、混合 OR、空 ACL 全拒；直属部门不向子部门隐式继承（子部门成员 404）；同部门个人未授权 404；伪造 `X-Permissions`/`X-User-ID` 请求头不改变结果。列表、详情、正文、chunks、download 使用同一服务端谓词，分页先过滤后投影，无权与不存在返回同一 `code`/`detail`。
4. **管理范围与正文分离**：只有 `knowledge:acl` 的管理人能进入治理台账、看到文档编号/状态/ACL 与任务状态，但标题为 `null`、不能读正文、按文件名搜索不到、任务里的 `filename` 为 `null`；原上传者本人保留已知文件名。撤销角色成员身份后旧 JWT 不再恢复权限；改直属部门后立即失效。
5. **治理可配置**：默认拒绝文档仍可改 ACL，不因治理列表只显示可读文档造成死锁；ACL 与管理人变更写 `knowledge_audits`（actor、before/after、request_id），并发修订不符 409，审计正文不泄露文档内容。
6. **发布一致性**：source 完整 manifest 发布，第二篇文档发布后第一篇内容与索引仍在；注入平台 finalize 失败时任务停在 `indexing`、文档仍 404、旧 active 不变；重启后只对账同一 operation，不再重新向量化（`index_document` 被断言不得调用）即 ready。
7. **计费安全**：真实推理成功但回执写入失败时，任务以 `embedding_unknown` 终态，重放同一已保存 manifest 不再发送任何新请求（provider 调用计数保持 1），错误信息为“模型请求结果尚未确定，等待安全处理”，未知用量不记 0。
8. **检索入口已按当前授权工作**：`SourceIndex.pin_active` 同一条语句捕获 active snapshot 与当前可读文档版本；BM25 精确项与向量查询都只返回授权文档，FAQ scope 显式为空。

## 浏览器（真实 Edge）

`tests/browser_knowledge.py` 一条端到端路径通过：登录 → 上传 TXT → worker 真实索引 → 刷新后治理列表显示“无读取权限”且上传者仍见文件名 → 把只有 `knowledge:acl` 的账号设为管理人 → 该账号看不到上传按钮、看不到文件名、看不到正文，但能打开“读取授权”弹窗并打开全局开关 → 原上传者随后能阅读正文。截图 `.implementation/browser-knowledge.png`。

## 打包与前端

- `uv build --wheel` 产出 `knowledge_platform-0.1.0-py3-none-any.whl`，169 个条目、11 个 SQL 迁移；安装到独立目标目录后 `knowledge_platform.knowledge.worker` 与 `app.modules.4_retrievalAndFusion` 均正常导入（`src/app` 闭包与资源已随 wheel 分发）。
- `vue-tsc --noEmit` 通过；`vite build` 通过（仅 chunk 大小提示）。前端新增“知识维护”入口，按任一知识能力显示，用户/角色选择改用 `/api/directory`，不再要求组织读取能力。

## 正式环境证据（父代理执行）

- 集成到 `integrate/issues-2-7` 后，在正式库执行 `python -m knowledge_platform.cli migrate`，实际应用 `0004_knowledge.sql`；API 重启后 `/api/health` 与 `check-db` 报告 PostgreSQL 17.11、vector 0.8.6、pg_search 0.26.4。
- `.implementation/verify_knowledge.py` 用固定 TXT（AX-100 维护说明）经正式 API 上传、worker 真实索引至 `ready`，默认拒绝、治理隐藏标题、授权后正文/chunks/下载与源文件逐字节一致；结果写入 `.local/knowledge-verification.json` 供 #6 复用。

## 未覆盖/待后续

- 深层故障恢复（租约 fencing、心跳、重启接管、UNKNOWN 裁决、取消/重试与发布竞态）由 #7 实施后验收；本票只验证 worker 在 finalize 失败与回执失败两种边界下不重复发布、不重复计费。
- 真实 Chat 仍待用户配置；本票不涉及问答。
- FAQ 授权映射显式为空，FAQ 能力属后续工单。
