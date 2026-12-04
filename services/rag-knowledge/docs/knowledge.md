# 多格式导入、知识维护与授权问答

支持 PDF、Markdown、DOCX、TXT 和单篇文本创建，持久化原始 bytes、稳定文档/版本/任务身份、源解析报告、来源 catalog 和完整证据身份。ready 表示真实 PostgreSQL content/vector/BM25 三种资源已发布且平台元数据完成对账。批量导入按文件独立建立任务、反馈失败和重试；控制台支持文件选择、目录选择和目录拖放。DOC 文件需先转换为 DOCX。

正文与切片修订准备不可变新版本，完成真实向量及索引准备后原子发布；准备期间旧发布版本继续可读。停用和逻辑删除即时限制读取，数据与审计留存分开。问答在四维读取授权范围内提供流式回答、引用和个人多轮会话；历史回答缺失完整证据依赖或依赖失效时显示安全占位，不能再进入模型提示。FAQ 授权与沉淀属后续工单；在当前平台无法核验 FAQ 权威状态时，含 FAQ 依赖的历史回答不可重放。

真实 Chat 由用户延后配置：问答的成功/断流/错误路径以无 API key 的 chat-only 隔离协议 fixture 验证，真实 PostgreSQL/vector/BM25/embedding 链路不替换，不代表真实 Chat 质量或 usage 已验收。

## 启动

按 [本地模型说明](local-embedding.md) 准备复制后的 bge-m3 tokenizer，按 [PG 说明](postgres.md) 安装 PG 17.11、vector 0.8.6 和 pg_search 0.26.4。只在目标仓库安装依赖；源目录严格只读。`knowledge-platform migrate` 依序运行全部未应用的平台迁移以及复制源所需 SQL；连接用户必须有迁移权限。

在同一部署配置下，分别运行 API 与 worker：

```powershell
knowledge-platform migrate
python -m uvicorn knowledge_platform.app:create_app --factory --host 127.0.0.1 --port 18000
# 另一个终端，读取相同 .env
knowledge-platform worker
# 运维或验收单次领取：knowledge-platform worker --once
```

常驻 worker 与 API 读取同一 `.env`，需独立保持运行。`worker --once` 只处理当前到期的一件任务，不等待退避结束。失败任务需由管理人申请安全重试，或对 UNKNOWN 完成可重试裁决，再按 `KNOWLEDGE_RETRY_BACKOFF_SECONDS`（环境值为 JSON 数组，默认 `[5,15]` 秒）有界退避；末值对后续尝试重复，退避与重试都不刷新原任务的 deadline 和尝试次数。

模型设置分别配置真实 embedding endpoint/model/dimension，端点必须在 `MODEL_ENDPOINT_ALLOWLIST` 的精确最终 URL 列表中。T04 使用冻结的配置，活动发布或未解决导入需要的 embedding profile 会阻止不兼容修改；密钥轮换不改变方案身份。

| 环境变量 | 默认值/用途 |
| --- | --- |
| `KNOWLEDGE_TOKENIZER_PATH` | `.local/models/bge-m3/tokenizer.json`，worker 实际读取，仓库外运行用绝对路径。 |
| `KNOWLEDGE_DEPLOYMENT_REVISION` | `deployment:bge-m3-local-v1`，部署者声明的模型修订标签；不是上游权重校验和。 |
| `KNOWLEDGE_UPLOAD_BYTES` | 1048576，每文件或单篇创建的原始 bytes 上限。 |
| `KNOWLEDGE_BATCH_UPLOAD_BYTES` | 16777216，批量 multipart 总大小上限；请求另有 64KiB metadata 余量，在 multipart 解析前限制。 |
| `KNOWLEDGE_PDF_OCR` | `local`，PyMuPDF 渲染与 RapidOCR CPU 识字，不发送 PDF 到外部服务；`hosted` 使用 MinerU。 |
| `KNOWLEDGE_PDF_OCR_LANGUAGE` | 仅支持 `ch`，使用 RapidOCR 安装包内置的中英识别模型，不切换其他语言模型。 |
| `KNOWLEDGE_MAX_CHUNKS` | 256，超限在 embedding 前停止。 |
| `KNOWLEDGE_TASK_SECONDS` | 600，总 deadline，模型请求还受独立有界 timeout 限制。 |
| `KNOWLEDGE_LEASE_SECONDS` / `KNOWLEDGE_HEARTBEAT_SECONDS` | 180 / 30，持久领取与阶段心跳。 |
| `KNOWLEDGE_MAX_ATTEMPTS` | 3，领取次数上限；不代表 UNKNOWN 可自动重发。 |
| `KNOWLEDGE_RETRY_BACKOFF_SECONDS` | `[5,15]`，申请安全重试后的退避秒数，环境值须为 JSON 数组；末值对后续尝试重复，不刷新原任务预算。 |

本地 OCR 依赖随项目安装，模型来自 RapidOCR 安装包；数字 PDF 使用文本层，缺少文本但含图片的页进入 OCR。来源记录保留原 PDF 页码及识别方式，识别结果需人工核对。选择 `hosted` 会把需要识字的整页 PDF 发送到 MinerU（mineru.net），整页可能包含正文以外的信息；在启动 worker 的进程环境显式设置 `MINERU_API_TOKEN`。MinerU 供应商保留策略由部署者确认；本批次没有使用真实 MinerU 验收。

实际 tokenizer 含特殊 token 计数。源切片大小 480 tokens，最终完整输入再核验 ≤512，禁止截断。scheme 固定 tokenizer 文件 SHA256、切片策略、明确 document/query roles、部署修订、模型/端点/维度；同版本恢复若方案变化则拒绝覆盖旧身份。

## 问答预算（T05）

问答的检索与生成受以下预算约束，默认值来自合并后的 Settings，环境变量可覆盖：

| 环境变量 | 默认值/用途 |
| --- | --- |
| `CHAT_TURN_SECONDS` | 180，单轮问答总预算（秒）；SSE 反代读超时必须大于该值。 |
| `CHAT_RETRIEVAL_TIMEOUT` | 30，检索阶段超时（秒），计入单轮总预算。 |
| `CHAT_ROUTE_TOP_K` | 50，路由阶段检索候选规模。 |
| `CHAT_FINAL_TOP_K` | 8，重排后进入证据选择的条数。 |
| `CHAT_MAX_EVIDENCE` | 6，单轮发送给聊天模型的证据条数上限。 |
| `CHAT_MAX_PROMPT_TOKENS` | 2048，完整消息文本的平台 token 预算，含 system、问题、证据标签与尾部提示；本地 tokenizer 显式禁截断/补齐，不含供应商聊天模板，不等于真实 usage。 |

## 操作与权限

`POST /api/documents/import` 接一个或多个名为 `files` 的 PDF/MD/DOCX/TXT multipart 字段（可选 category/acl），要求 `knowledge:import`；响应含逐文件状态，合法文件独立入队，格式或大小不合法的文件独立失败。目录由浏览器枚举后逐文件上传，不解压目录 ZIP，文件名按末段保存。`POST /api/documents` 接 `{title,content,category,acl}`，独立要求 `knowledge:create`。二者需要 `Idempotency-Key`，同主体/操作/键/内容返回原任务，不同内容 409。非空初始 ACL 还需 `knowledge:acl`。创建者默认写为管理人，之后可由有 `knowledge:assign` 的管理人显式替换管理人集合。

读取要求 `knowledge:read` 与当前四维 OR（已认证全局、直属部门精确匹配、当前角色、个人）。空 ACL 默认拒绝。`GET /documents?view=manage` 还需要治理能力与管理关系；无读取权时 title=null、正文/摘要/下载隐藏。任务原文件名仅原上传者或当前可读者看见；受限标题也不能通过搜索命中或总数探测。缺失与无读取权均 404，缺少功能能力为 403。ACL 和管理人 PUT 使用 `revision`，冲突 409，变更与独立 knowledge audit 同事务。

`GET /directory` 的 purpose 为 `knowledge_acl`、`knowledge_managers`、`user_roles`、`user_department`；前两者须具体文档管理关系与对应能力，后两者须组织用户分配/维护能力。每类最多 20 个 `{id,name}`，支持 q 搜索，不开放完整组织 CRUD。

## 发布和后续调用边界

每 KB 数据库 session advisory lock 覆盖 reconcile→读基线→完整 manifest 合并→prepare→publish→平台收口。durable operation 记录 base/target/full manifest。source 发布与平台提交独立；两者之间业务继续读取平台旧 `active_snapshot_id`，恢复只补齐收口。详见 [ADR0004](adr/0004-reconciled-platform-snapshot-publication.md)。

问答（T05）先调用 `SourceIndex.pin_active(db,current_identity)` 得到同一 SQL 捕获的 `ActiveReadScope`（active snapshot 与可读 published_versions），再调用 `SourceIndex.query(query,active=active,...)`；query 内部重新 pin，必须显式传平台快照。供源级读取使用 `source_scope(active)` 与 `read(identity,scope=...)`。结果保留源 typed evidence 与 RetrievalResult；文档 scope 不暗含 FAQ scope。每次输出仍实时复核当前授权：授权变化或授权版本无法查询时停止后续增量，不透露受限证据是否存在。SSE 只有单一终态，成功/失败/取消互斥；客户端断开即取消当次问答，已发送增量不解释为可追回。同一主体和 `Idempotency-Key` 的相同请求重放返回同轮结果，不重复检索或调用模型；失败和取消产生的半答案不作为成功结果复用。

`PlatformEmbeddingAdapter(runtime,settings,task_id=None,receipt_sink=None)` 可供 query 使用；sink 为 `(source_request_id, receipt_dict)`，无 task 时也可记录，源 request ID 与 provider/runtime receipt request_id 分开。发送后回执持久化失败保守 UNKNOWN，source pending/UNKNOWN 不会自动新建计费请求。`ImportWorker.claim/check_task/checkpoint/run_stage/load_task/run_once` 构成恢复扩展面；task、version、scheme、namespace 固定，不能通过换 scheme 绕过未知账目。TEI 不提供请求状态查询；平台只允许人工裁决为失败或可重试，不允许将 UNKNOWN 直接改为成功，也不提供注入向量接口。

## 恢复与退避（T06）

T06 在 T04 发布边界之上补齐失败恢复：持久租约领取与阶段心跳续期，租约过期后由其他 worker 接管同一任务，旧持有者被 fencing 不能再发布；进程仍持有 task guard 时，即使租约过期也不能启动并行模型请求。失败任务经授权的安全重试命令或可重试裁决后，按 `KNOWLEDGE_RETRY_BACKOFF_SECONDS` 有界退避；`KNOWLEDGE_TASK_SECONDS` 总 deadline 与 `KNOWLEDGE_MAX_ATTEMPTS` 领取上限保持不变，超限进入明确失败状态。取消成功后任务不再发布；已开始发布或已 ready 的任务返回 409，由原发布意图完成对账。取消不代表供应商已停止计费，未确认的外部请求依赖仍保留。

发送后回执持久化失败等 UNKNOWN 状态不自动重发、不把未知用量记零，需依据保存的请求身份、manifest 和外部证据，显式裁决为失败或可重试。部分裁决中断后按原决定继续对账；已有成功回执或完成的发布直接复用，只有明确可重试的请求才允许在原任务预算内再次发送。详见 [ADR0005](adr/0005-durable-import-recovery.md)。

## 修订、会话与审计接口

- `PUT /api/documents/{id}/content` 提交 `{revision, content}`。`PUT /api/documents/{id}/chunks/{chunk_id}` 提交 `{revision, chunk_version, text}`。两者均要求维护能力、管理范围和正文读取权；旧版保持发布状态，新任务完成后切换。人工编辑的切片保留派生身份，清除失准的原文跨度与目录定位。
- `POST /api/documents/{id}/reindex` 携带 `Idempotency-Key`，提交 `{base_url,model,dimension}`，要求文档维护、管理、读取及 `settings:update`。新代次重新向量化整个知识库已发布文档，准备期间继续使用旧代次，完整发布后原子切换快照与活动模型配置；失败保留旧代次，环境锁定字段不能覆盖。治理台账“索引代次”可提交此操作。
- `PUT /api/documents/{id}/status` 提交 `{revision, enabled}`；`DELETE /api/documents/{id}?revision=...` 逻辑删除。准备新版本期间也可停用或删除，成功后立即阻断当前读取、引用与历史证据，后台完成发布不会重新启用文档。取消尚未发布的修订，或显式取消安全失败的修订，会释放其待发布指针，旧版保留且允许再次修订；结果未知或裁决未完成的请求不能以取消绕过。
- `GET /api/chat/conversations`、`GET /api/chat/conversations/{id}`、`DELETE /api/chat/conversations/{id}` 要求 `chat:use` 且仅操作自己的会话；新的问答请求携带 `conversation_id` 继续会话。历史助手消息只在完整证据依赖仍可验证时进入提示，实际使用的历史依赖与本轮依赖一起持久化，并在发送前及每批 SSE 输出前重新检查。
- `GET /api/audits` 与 `/api/audits/{id}` 要求 `audit:read` 和已分配的运营范围。`audit:assign` 可通过 `/api/audit/assignees` 选择审计人员，用 `/api/users/{id}/operation-scope` 读取或修改显式用户/直属部门范围。未分配范围看到零条记录；范围在分页和计数之前生效，证据元数据另按审计人员当前读取权裁剪。未收集的拦截列表标为 `not_collected`，未知用量保持空值。

## 已运行验证

2026-11-14 在隔离库上，5 条真实 PG/TEI HTTP+worker 测试覆盖 TXT/创建幂等、真实 ready、完整增量快照、四维/能力/治理隔离、当前身份变化、目录、审计与 revision；实际 source publish 后平台失败继续读旧内容，重启补收口无新 embedding；真实推理成功但 receipt 保存失败为 UNKNOWN，重放无额外 HTTP。源 SQL 基础另有 15 BM25 / 5 vector 探针事件，不替代平台业务验收。

清洁 wheel 在新 venv 独立安装，工作目录在源码之外且无 PYTHONPATH：数字模块 1–4、平台/source SQL 资源、迁移、HTTP TXT→真实 PG/TEI ready 通过。前端 vue-tsc/Vite build 通过。这部分历史验证详见 [T04 导入验收](verification/knowledge-t04.md)；集成后的验证另行记录。

T05 问答与 T06 恢复的验收分别见 [T05 问答验收](verification/knowledge-t05.md) 与 [T06 恢复验收](verification/knowledge-t06.md)：问答成功/断流/错误路径使用无 API key 的 chat-only 隔离协议 fixture，真实 PostgreSQL/vector/BM25/embedding 链路不替换；不宣称 ANN、并发压力或真实聊天已经验证。
