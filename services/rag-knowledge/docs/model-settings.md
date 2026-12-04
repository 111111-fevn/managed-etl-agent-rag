# 模型配置与调用

T03 提供独立的 OpenAI-compatible Embedding 和 Chat 配置。管理员在“模型设置”保存并验证连接；Embedding 不依赖 Chat 凭据。运行环境见根目录 `.env.example`；问答阶段的 `CHAT_*` 预算字段另见 [TXT 导入、授权问答与恢复](knowledge.md)。

## 配置来源与密钥

逐字段采用环境变量 > PostgreSQL > 默认值，页面显示来源。环境变量存在（包括空字符串）即锁定对应字段；页面不能覆盖。默认地址和模型为空，默认不允许任何模型端点出站。

Embedding 环境变量为 `EMBEDDING_BASE_URL/API_KEY/MODEL/DIMENSION/TIMEOUT`，Chat 为 `CHAT_BASE_URL/API_KEY/MODEL/TIMEOUT`。BASE_URL 包含 API 前缀，例如 `http://127.0.0.1:18081/v1`；实际请求分别追加 `/embeddings` 和 `/chat/completions`。每类配置的 `timeout` 为正数秒数，独立持久化、显示来源并接受环境锁定。优先级为对应 `*_TIMEOUT` > 该类数据库 timeout > 默认 30 秒；旧 `MODEL_REQUEST_TIMEOUT` 仅兼容为未设置独立值时的默认值，不锁定两类表单。

密钥提交必须明确 `keep`、`replace` 或 `clear`；replace 使用 `value`。服务端只返回 `has_api_key`，不回显掩码占位符或明文。数据库密钥用 Fernet 加密，历史只记录非密钥配置。部署方应独立设置并保管 `MODEL_SETTINGS_ENCRYPTION_KEY`；缺省从 JWT_SECRET 派生，因此轮换 JWT_SECRET 后旧模型密钥需重新保存。更换独立加密密钥同样需要重新保存模型密钥。备份恢复必须保留相同的加密材料。

每次保存传 `expected_revision`，陈旧修订返回 409；保存成功显式提交事务。历史保存非密钥的有效配置快照，不包含 API key。读取、修改、连接验证分别要求当前的 `settings:read`、`settings:update`、`settings:test` 能力。

数据库 `revision` 只承担乐观锁；环境覆盖不虚增该修订。`effective_version` 是两类非密钥有效连接配置（地址、模型、维度及独立超时）的稳定 SHA-256，变化的环境值会产生不同版本，相同值恢复后复用原版本。来源标签、密钥存在标志、密钥本身及密钥摘要均不参与。GET、保存成功响应、运行时和安全回执共享该版本标识。

追加迁移 `0003a_model_effective_versions.sql` 持久化版本快照、首次关联的数据库修订与首次观测时间。初始默认配置、环境覆盖和实际调用捕获的版本通过专有短连接提交，不提交或关闭借入的业务连接，模型网络请求前该记录事务已结束。PUT 仅在设置提交成功之后记录生效快照；失败保存不产生生效版本。历史接口同时返回原数据库修订 `items` 与最近 100 个 `effective_versions`，旧历史保留原始快照：未捕获的 timeout 不伪造为当前默认值。

## 出站边界

`MODEL_ENDPOINT_ALLOWLIST` 是逗号分隔的精确最终端点列表。例如只启用本地 BGE：

```dotenv
MODEL_ENDPOINT_ALLOWLIST=http://127.0.0.1:18081/v1/embeddings
```

本地和私有地址也必须明确允许。保存校验配置中的两类端点；实际运行只校验当前调用类的允许列表，另一类尚未被允许的安全地址不会阻断本次合法调用。配置读取与版本捕获只检查 URL 安全，不产生出站请求；URL 凭据、query、fragment 在进入投影、历史或 hash 前即被拒绝。安全但未允许的配置可被追溯，实际调用仍明确拒绝。HTTP client 拒绝重定向，不使用环境代理，不自动重试。平台不会探测任意 URL。

页面在发起连接验证前展示当前请求出口、发送内容和服务商保留策略。`MODEL_PROVIDER_RETENTION` 由部署方核实后填写，默认“未知；部署方需确认服务商的数据保留策略”，不是平台提供的保留保证。Embedding 会发送索引文本及语义查询问题，Chat 会发送问题、已授权证据及必要历史。连接验证仅发送固定短句。

## HTTP 与下游接缝

- `GET /api/settings`：有效配置、字段来源、非密钥供应商说明和修订。
- `PUT /api/settings`：`expected_revision` 和可选 `embedding/chat` 更新。字段只更新明确提交的部分；secret 操作缺省 keep。
- `GET /api/settings/history`：最近 100 个非密钥数据库修订及生效版本快照，含当前 `effective_version`。
- `POST /api/settings/test`：`{"kind":"embedding"}` 或 `{"kind":"chat"}`，Embedding 可提供 1–8 条 texts。每次点击发起一次真实请求；成功返回安全 receipt，失败返回可诊断 code/detail/request_id。

`knowledge_platform.models.ModelRuntime(db, settings)` 在构造时捕获同一次有效修订。`profile(kind='embedding') -> dict` 返回不含密钥的 `{base_url, model, dimension, timeout}`（Chat 无 dimension）副本；同一实例的后续调用始终使用该配置与当时捕获的密钥。document/query 角色共享此 profile，由 T04 的 source adapter 明确传递角色及冻结元数据。

`embed(texts, *, remaining=None) -> EmbeddingResult` 返回 `vectors` 与 `receipt`；不强制供应商返回的 model 等于请求别名（TEI 可能报告 `/model`）。验证向量数量、索引、维度和有限数值。

`stream_chat(messages, *, remaining=None) -> Iterator[ChatEvent]` 产生 `kind='delta'` 的文本增量和最后 `kind='receipt'` 的完整回执；必须收到合法字符串结束原因（`stop/length/tool_calls/content_filter/function_call`）和 `[DONE]`；结束原因类型、choices/delta 结构错误或提前结束均返回 `model_invalid_response`，不生成成功回执。`runtime.last_chat_receipt` 在事件和 finally 中更新，失败/取消保留已经获得的 usage、耗时与同一个请求标识，`outcome='incomplete'`；只有完整成功才为 `succeeded`。没有响应时为 None。回执由问答服务持久化并关联本轮请求、消息与会话。

`supports_deadline=True`。`remaining <= 0` 不发送请求并报告超时；有效 HTTPX timeout 为实例捕获的该类独立 timeout 与 remaining 的较小者，并在完成/每个 SSE 行检查总时间预算。同步 socket 读取采用有界阶段超时；取消是 best-effort，不承诺即时终止供应商工作。

receipt 使用供应商报告的 token 数；未报告的输入、输出、总量和 cost 均为 None，不冒充零。usage_source 为 provider 或 unknown；本地 request_id 用于关联，provider_request_id 来自响应头。TEI 不提供 receipt lookup，此接口也不提供假查询或失败自动重发。

`embedding_profile_fingerprint(config)` 根据最终 endpoint + model + dimension 计算，不包含 API key，因此密钥轮换兼容。保存和运行时共同调用 `get_published_embedding_profiles(db)` guard：该 guard 已接入真实 active published manifests 与非终态导入所需 profiles，创建导入与设置保存共用 singleton 行锁，避免捕获配置和提交待完成任务之间的竞态。活动发布或未解决导入所需的 embedding profile 会阻止不兼容修改，不兼容变更返回 409，须通过新代次重建和原子切换。

## 安全失败

未配置模型、认证失败、限流、连接错误、超时、超过服务输入预算（413）、维度不符和协议错误都有明确错误；不透传供应商 body 或密钥。HTTP 401 供应商错误被映射为模型认证失败 503，避免误触发平台登出。真实 Chat 由用户延后配置：问答的成功/断流/错误路径以无 API key 的 chat-only 隔离协议 fixture 验收，不替换真实 PostgreSQL/vector/BM25/embedding，也不宣称真实 Chat 质量或 usage 验收。
