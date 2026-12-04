# 部署与运维手册

适用范围：本仓库当前 CLI、迁移与 PostgreSQL 部署，事实核对日期为 2026-11-15（Asia/Shanghai）。操作前确认数据库归属、安装版本和配置来源。迁移、worker、回放和恢复均有写入；只读巡检与这些操作分开执行。不要对不属于本部署的数据库、容器或数据卷操作。

## 1. 安装与配置

需要 Python 3.12+、Node.js 20.19+（或 22.12+）、npm、PostgreSQL，以及服务器上已安装的 vector 和 pg_search 扩展。本地已验证组合为 PostgreSQL 17.11、vector 0.8.6、pg_search 0.26.4；构建与容器说明见 [PostgreSQL 部署](postgres.md)。导入与语义检索还需要真实 Embedding 服务及完整 tokenizer，本地 BGE 的模型文件与服务见 [本地 Embedding](local-embedding.md)。运行不依赖只读复用源目录。

开发安装命令在仓库根目录执行；已有配置不要覆盖：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[test]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

部署交付应从确认版本构建 wheel，在独立虚拟环境安装该 wheel 及依赖，而后在仓库之外核实导入路径、SQL 迁移资源与实际功能；不要把 editable 安装当作独立安装验收。可在构建机使用以下命令，wheel 文件名以实际构建产物为准：

```powershell
python -m pip wheel --no-deps --wheel-dir dist .
# 在部署机的独立目录执行；不使用源码目录作为 PYTHONPATH。
python -m venv .venv
.venv\Scripts\python.exe -m pip install .\knowledge_platform-0.1.0-py3-none-any.whl
.venv\Scripts\python.exe -c "import knowledge_platform; print(knowledge_platform.__file__)"
```

版本号 0.1.0 不能唯一识别本项目每次构建。交付同时记录源码 commit、wheel SHA-256、依赖版本和迁移清单。上述 pip 命令需要可用依赖源；离线交付须事先准备完整依赖 wheel 集。本项目依赖范围本身不承诺跨日期安装逐字节一致。

配置读取规则和必需项：

- API 与三个 worker 使用同一工作目录、安装版本和配置。默认读取工作目录的 `.env`；部署进程环境变量覆盖它。修改配置后重启相关进程。
- `DATABASE_URL` 与至少 32 字符的 `JWT_SECRET` 必填。不要在命令历史、日志、工单或截图中输出连接串、令牌或密钥。
- 模型字段逐字段采用环境变量 > 数据库 > 默认值。设置 `KNOWLEDGE_TOKENIZER_PATH` 为本机完整 tokenizer 路径，配置 Embedding 地址、模型和维度。
- `MODEL_ENDPOINT_ALLOWLIST` 精确列出最终请求 URL，例如 `http://127.0.0.1:18081/v1/embeddings`。Chat 另需供应商配置及其 `/chat/completions` 最终 URL。未配置真实 Chat 时，不宣称生成质量或 usage 已验收。
- 独立配置并保管 `MODEL_SETTINGS_ENCRYPTION_KEY`。数据库内模型 API key 为 Fernet 密文，恢复时需要同一加密材料。未设独立密钥时从 `JWT_SECRET` 派生；轮换 JWT 会影响旧模型密钥解密并使旧 JWT 无效，模型密钥需重新保存。

完整字段和出站边界见 [模型设置](model-settings.md) 与 [配置示例](../.env.example)。

## 2. 迁移、启动与停止

先由数据库管理员安装兼容扩展并提供数据库；业务账户需要迁移建表及业务读写权限。本地容器初始化账户是超级用户，不代表生产最小权限方案。

```powershell
.venv\Scripts\knowledge-platform.exe migrate
.venv\Scripts\knowledge-platform.exe check-db
.venv\Scripts\knowledge-platform.exe bootstrap-admin --username admin --display-name 平台管理员
```

`migrate` 使用事务锁和已应用迁移记录，重复执行不重复应用。不要修改已应用 SQL。管理员初始化交互输入至少 12 字符密码；同名账号已存在时不重置密码或扩大能力。API 启动不自动迁移；三个 worker 的 CLI 启动分支都会先调用迁移，因此启动 worker 也属于写操作。

分别在四个终端启动 API 与三个 worker，或交由部署方进程管理器监督。以下为同一部署的前台命令：

```powershell
# 终端 1：API；生产不使用 --reload。
.venv\Scripts\python.exe -m uvicorn knowledge_platform.app:create_app --factory --host 127.0.0.1 --port 8000
# 终端 2：持久导入与发布恢复。
.venv\Scripts\knowledge-platform.exe worker
# 终端 3：FAQ 到期调度及挖掘。
.venv\Scripts\knowledge-platform.exe mining-worker
# 终端 4：运营数据异步投影。
.venv\Scripts\knowledge-platform.exe analytics-worker
```

只运行一次的命令：

```powershell
.venv\Scripts\knowledge-platform.exe worker --once
.venv\Scripts\knowledge-platform.exe mining-worker --once
.venv\Scripts\knowledge-platform.exe analytics-worker --once
```

导入 `--once` 最多处理一件当前到期任务，不等待退避结束。挖掘 `--once` 先调度到期配置再最多处理一件任务。分析 `--once` 最多处理一个批次，默认 100 条，不等于清空队列。导入与挖掘空闲轮询约 2 秒；分析默认 `ANALYTICS_POLL_SECONDS=2`，批次由 `ANALYTICS_BATCH_SIZE` 控制（1–1000）。

前台停止使用各终端的 Ctrl+C；服务化部署向各自受管进程发送停止信号并等待退出。当前没有专用 `stop` CLI，也没有跨三个 worker 的统一排空命令。计划停机先暂停新请求和调度入口，等待在途任务及模型调用结束，再停止 worker/API。同步模型调用取消属于尽力而为，信号或 lease 到期不证明供应商已停止；强制中断后按下面的 UNKNOWN 流程核对，不直接重复发送。

Web 构建：在前端目录执行 `npm ci`、`npm run build`，将 [前端产物目录](../web/) 下的 `dist` 交给同源 Web 服务，并把 `/api` 代理到 API。生产反代关闭 SSE 响应缓冲，读超时大于 `CHAT_TURN_SECONDS`（默认 180 秒）。Vite 开发代理不包含在静态构建中。端口占用时应调整本部署配置并保留其他服务，详见 [启动说明](../README.md)。

## 3. 健康、积压与待确认请求

- `GET /api/health` 是公开存活检查，不访问数据库。
- `GET /api/health/ready` 需要当前登录身份及 `settings:read`，检查数据库版本、迁移和扩展；它不能替代真实 Embedding/Chat 请求验证。
- `knowledge-platform check-db` 输出非密钥数据库状态，缺少检索扩展时退出码为 1。它不能证明三个 worker 正在运行。
- 运营看板 `GET /api/analytics/dashboard` 需要 `analytics:read` 及明确运营范围。检查 `freshness.updated_at/pending/lag_seconds/stale/error`；当前新鲜度目标为 60 秒；有错误，或有待处理项且从未成功投影、成功时间或最老待处理项滞后超过 60 秒时标 stale。空队列不会仅因闲置超过 60 秒而过期。存活正常不代表看板已追平。

以下为只读诊断 SQL；先核实迁移已部署，建议用只读账户或事务，短超时，不查询正文、原字节、问题、模型载荷、密钥及自由错误文本。后面的导入预算默认为 `KNOWLEDGE_MAX_ATTEMPTS=3`，与部署值不同时替换常量。

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SELECT name FROM schema_migrations ORDER BY name;
SELECT status,recovery_state,count(*) AS tasks,min(created_at) AS oldest_created_at,
       count(*) FILTER (WHERE next_run_at>now()) AS delayed,
       count(*) FILTER (WHERE status IN ('parsing','embedding','indexing')
                         AND lease_expires_at>now()) AS live_leases,
       count(*) FILTER (WHERE status IN ('parsing','embedding','indexing')
                         AND (lease_expires_at IS NULL OR lease_expires_at<=now())) AS stale_leases,
       count(*) FILTER (WHERE deadline_at<=now()) AS deadline_expired,
       count(*) FILTER (WHERE attempt>=3) AS attempt_exhausted
FROM knowledge_import_tasks GROUP BY status,recovery_state ORDER BY status,recovery_state;
SELECT id,document_id,status,stage,attempt,recovery_state,error_code,
       heartbeat_at,lease_expires_at,next_run_at,deadline_at
FROM knowledge_import_tasks
WHERE recovery_state='awaiting_adjudication' OR error_code='embedding_unknown'
   OR (status IN ('parsing','embedding','indexing')
       AND (lease_expires_at IS NULL OR lease_expires_at<=now()))
ORDER BY created_at,id LIMIT 100;
SELECT id,task_id,state,base_snapshot_id,target_snapshot_id,created_at,finalized_at
FROM knowledge_publish_operations WHERE state<>'finalized' ORDER BY created_at,id LIMIT 100;
SELECT status,count(*) AS requests,min(created_at) AS oldest_created_at
FROM embedding_request_attempts GROUP BY status ORDER BY status;
SELECT status,count(*) AS jobs,min(created_at) AS oldest_created_at
FROM faq_mining_jobs GROUP BY status ORDER BY status;
SELECT count(*) AS pending,min(changed_at) AS oldest_changed_at FROM analytics_pending;
SELECT last_success_at,last_error FROM analytics_worker_state WHERE id;
COMMIT;
```

恢复与人工裁决顺序：

1. 先核对导入任务、发布操作和原始模型请求标识。`publishing` 交给 worker 的发布对账路径收口，不按普通失败重跑。默认导入总预算 600 秒、lease 180 秒、heartbeat 30 秒、最多 3 次；deadline 和次数不因人工操作刷新。
2. UNKNOWN 是模型请求结果或计费未知。任务通常表现为 `failed`、`recovery_state=awaiting_adjudication` 或 `error_code=embedding_unknown`，不能仅查一个任务 status。底层请求可能为 `pending/unknown`；其 document identity 带命名空间，不能直接用平台 document_id 错误联表。
3. 保留 task/request/attempt 标识、冻结 profile 和 manifest，核实原执行者已停止，并取得供应商可验证的未执行证据。lease 过期本身不充分。没有证据时保持待确认；不把无 receipt 当成未计费，也不直接改 SQL 状态。
4. 有 `knowledge:import` 且在文档管理范围内的操作者，通过管理界面或 `POST /api/tasks/{task_id}/adjudicate` 记录理由并裁决 `failed`（安全放弃）或 `retryable`（证据支持重试）。不允许人工标记 succeeded、注入向量或复位预算。服务端 task guard 阻止和原执行者并行裁决；同一裁决意图须用原决定对账。
5. `retryable` 裁决在预算允许时设置后续到期执行；普通安全失败通过界面或 `POST /api/tasks/{task_id}/retry` 申请。退避默认 `[5,15]` 秒、末值重复，worker 按持久 next_run_at 领取。FAQ 挖掘的过期 running 会标为 `failed/worker_interrupted`，其显式重试不是导入 UNKNOWN 裁决策略。

接口请求体以当前 API 文档为准，状态冲突 409 时先刷新，不用直接改库绕过。完整规则见 [导入与恢复](knowledge.md)。

## 4. Analytics 补偿与回放

分析投影使用独立持久队列，依据完整轮次事实覆盖写入，不以累计加一重放。成功投影与删除该待处理项在同一事务；失败队列保留，worker 状态写安全错误码 `projection_failed`。数据补偿不需要重发模型请求或重建聊天终态。

```powershell
# 将所有历史 chat_turns 入队，并持续处理，直到检查确认队列追平。
.venv\Scripts\knowledge-platform.exe analytics-worker --replay
# 受控单批：入队全部历史，但仅处理最多一个批次后退出。
.venv\Scripts\knowledge-platform.exe analytics-worker --replay --once
# 后续批次不必再带 --replay。
.venv\Scripts\knowledge-platform.exe analytics-worker --once
```

当前投影版本为 `analytics-turn-v1`。回放是数据库写入，不能用作只读巡检；数据量大时安排维护窗口并监控队列、新鲜度及数据库负载。旧轮次缺少可靠计时/usage 时保持未知，不以回放补造模型用量。运营查询仍按当前身份与运营范围授权。

## 5. 保留、软删除与清理边界

文档删除只更新 `deleted_at`、`enabled=false` 和修订，写审计；统一读取谓词要求启用、未删除、有发布版本且满足当前 ACL。旧下载、引用、历史问答和检索仍须重新核对当前权限。FAQ 撤回改变状态和 ACL 修订；会话删除只设置会话删除时间。这些操作撤下当前读取资格，不承诺物理擦除。

原件在 `knowledge_uploads.content bytea` 内，附大小和 SHA-256。历史文档版本保存正文、解析结果和切片 manifest；发布切换当前指针，旧 `retrieval.snapshots`、成员和物理检索资源不会由文档删除清除。聊天问题、回答、引用、模型回执、终态、审计以及分析事实可能继续保留。完整数据库备份包含这些内容，不需要另外寻找当前实现中并不存在的原件文件仓库。

当前平台没有覆盖原件、版本、检索快照、会话及审计的自动保留期执行器、purge CLI 或端到端物理擦除功能。底层向量模块虽有方案物理资源删除入口，也保留注册/请求/审计，且不是文档删除的清理路径。不得用手工 DELETE/DROP 充当现有清理能力。备份过期政策与宿主机外部任务由部署方另行核实；本手册不证明这些外部系统不存在。

可只读盘点逻辑保留量；数值是字段字节数，不等于可回收磁盘：

```sql
SELECT (d.deleted_at IS NOT NULL) AS soft_deleted,count(*) AS uploads,
       coalesce(sum(octet_length(u.content)),0) AS stored_bytes
FROM knowledge_uploads u JOIN knowledge_documents d ON d.id=u.document_id
GROUP BY (d.deleted_at IS NOT NULL);
SELECT (d.deleted_at IS NOT NULL) AS soft_deleted,count(*) AS versions
FROM knowledge_document_versions v JOIN knowledge_documents d ON d.id=v.document_id
GROUP BY (d.deleted_at IS NOT NULL);
SELECT count(*) AS snapshots FROM retrieval.snapshots;
SELECT count(*) AS audit_rows,min(created_at) AS oldest_audit FROM knowledge_audits;
```

## 6. 整库备份与新库恢复

使用兼容 PostgreSQL 17 客户端，对明确归属的数据库执行整库 custom dump。`pg_dump` 为该库提供一致逻辑快照，包含数据库内原件、版本、ACL、检索数据和业务证据；不包含数据库之外的配置、模型文件、密钥、Web 产物、角色定义或扩展二进制。服务端扩展版本、角色与环境须独立准备。使用 `--no-owner --no-privileges` 的恢复需要部署方重新配置目标角色和授权。

备份内容本身敏感，受控保存并限制访问，传输和静态存储按部署策略加密。数据库凭据、`JWT_SECRET`、模型加密材料及环境模型 API key 独立保存，通过安全渠道恢复；不要附在 dump 旁的公开证据里。恢复数据库不能自动还原环境覆盖的模型地址、模型文件或供应商凭据。

下面 PowerShell 适用于 [本地 PG 容器约定](postgres.md)。示例从当前部署读取源库名，只在容器内使用其既有认证环境，不打印环境；执行者先确认 `$sourceDb` 就是本次拥有且获准备份的库。恢复始终创建随机新库，不覆盖正式库或共享测试库。命令每步失败即停，失败后根据记录的新库名核实资源，不能盲目重跑创建。

```powershell
# 在仓库根目录；PGDATABASE 应由部署方安全设置为本次拥有的源数据库名。
$sourceDb = $env:PGDATABASE
if (-not $sourceDb -or $sourceDb -notmatch '^[a-z][a-z0-9_]*$') { throw '先指定并核实源库 PGDATABASE' }
$restoreName = 'knowledge_restore_' + [guid]::NewGuid().ToString('N')
New-Variable -Name restoreDb -Value $restoreName -Option Constant
$container = 'knowledge-platform-postgres'
$backupDir = Join-Path (Get-Location).Path 'backups'
New-Item -ItemType Directory -Force $backupDir | Out-Null
$dump = Join-Path $backupDir ($sourceDb + '-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N') + '.dump')
if (Test-Path -LiteralPath $dump) { throw '备份目标已存在，不覆盖现有备份' }
$containerDump = '/tmp/' + $restoreDb + '.dump'
Write-Output ('恢复目标新库（本次不可变标识）：' + $restoreDb)

$dumpCommand = 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc --no-owner --no-privileges -U "$POSTGRES_USER" -d ' + $sourceDb + ' -f ' + $containerDump
docker exec $container sh -c $dumpCommand
if ($LASTEXITCODE -ne 0) { throw 'pg_dump 失败' }
# 二进制通过 docker cp，不使用 PowerShell > 重定向。
docker cp "${container}:$containerDump" $dump
if ($LASTEXITCODE -ne 0) { throw '复制备份失败' }
Get-FileHash $dump -Algorithm SHA256

$createCommand = 'PGPASSWORD="$POSTGRES_PASSWORD" createdb -U "$POSTGRES_USER" -T template0 ' + $restoreDb
docker exec $container sh -c $createCommand
if ($LASTEXITCODE -ne 0) { throw '创建恢复库失败' }
$restoreCommand = 'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --exit-on-error --no-owner --no-privileges -U "$POSTGRES_USER" -d ' + $restoreDb + ' ' + $containerDump
docker exec $container sh -c $restoreCommand
if ($LASTEXITCODE -ne 0) { throw '恢复失败；保留目标新库名以便核查' }
```

跨容器恢复时，把受控 dump 用 `docker cp` 复制到目标容器再执行恢复；提前安装相同扩展。校验未完成前不把新库接到正式 API。先用只读连接比较迁移、原件 SHA-256、版本/发布指针、检索快照与资源、模型注册、ACL、任务和聊天终态、FAQ 和分析事实；再用独立安装的应用与安全配置验证下载、检索、FAQ、看板及撤权后的 404/隐藏行为。恢复后启动 worker 可能立即处理历史积压或触发模型调用，必须先盘点在途、UNKNOWN 和调度配置，控制是否启动。

演练结束，确认目标就是本次生成且已停止所有使用进程的新库，才执行清理。不要替换为源库名，不使用 `--volumes` 或全局 prune：

```powershell
if ($restoreDb -notmatch '^knowledge_restore_[a-f0-9]{32}$') { throw '恢复目标名不符合本次约定' }
$dropCommand = 'PGPASSWORD="$POSTGRES_PASSWORD" dropdb -U "$POSTGRES_USER" ' + $restoreDb
docker exec $container sh -c $dropCommand
if ($LASTEXITCODE -ne 0) { throw '清理恢复库失败；检查连接，不强制影响其他库' }
docker exec $container rm -f $containerDump
if ($LASTEXITCODE -ne 0) { throw '清理容器临时 dump 失败' }
# 主机备份按受控保留政策保存，不在此删除。
```

## 7. 已执行恢复演练及限制

2026-11-15，在 lead 专属交付库完成真实 PostgreSQL 容器 `pg_dump -Fc`、唯一新库 `createdb -T template0`、`pg_restore --exit-on-error`。源库保持不变，未操作共享测试库；恢复库与容器临时 dump 在演练后已清理，主机受控 dump 保留。客户端/服务端为 PostgreSQL 17.11，扩展为 vector 0.8.6、pg_search 0.26.4。

备份为 241059 字节，SHA-256：`5b785894d80d2ba29f70de173bc1bbd586b6cc10a72fe29ce493992474d70b17`。独立安装环境的只读采集结果在源库、恢复库之间完全相等（排除数据库名）：

| 采集对象 | 数量/结果 |
| --- | --- |
| 平台迁移 | 17 项，包含 0018 FAQ cache 和 0019 analytics |
| 文档、原件、文档版本、导入任务 | 各 1 |
| FAQ、FAQ 版本 | 各 1，FAQ 保持 published |
| 聊天轮次、终态事件 | 各 1 |
| model_settings 行 | 1，revision=0，embedding/chat 配置对象为空 |
| analytics_visits、analytics_turns | 各 1 |
| analytics_pending | 0 |
| retrieval.snapshots、snapshot_members | 各 2 |
| 原件字节 | 158 字节；SHA-256 `1252837023b1c4753fa44de348d451fb628cbdd5a02e78b314339aee7d9790b6` |

以上是首次演练的采集范围。后续使用同一 dump 完成[完整恢复复核](verification/evidence/issue17/restore-final-summary.md)：写入前逐表逐列比较 74 张表、578 个字段、81 行及关系摘要，全部一致；原有两个用户登录、文档/FAQ/片段/原件下载/引用/历史 HTTP 校验通过，原件字节 SHA-256 相同。

原备份没有文档依赖的聊天样本，因此仅在新恢复库加入明确标记的五行 SQL fixture，补验软删除后的公开 API：文档、下载、片段及旧引用均 404，历史回答替换为“该回答所依据的资料已不可用”；独立 ACL 的 FAQ 仍可读。恢复库最终删除并确认不存在，源库未修改。完整原始记录见[恢复证据](verification/evidence/issue17/restore-final.json)。这证明公开 API 不能绕过撤权，不代表物理擦除；内部持久数据按保留策略继续存在。

model_settings 的空对象不能证明模型密钥解密恢复；真实 Chat 仍无配置，未声称其答案质量、计费或密钥恢复已验收。环境覆盖需独立配置。证据仅包含非密钥指标和摘要，主机 dump 必须继续按敏感备份管理。
