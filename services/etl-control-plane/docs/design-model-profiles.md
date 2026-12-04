# 受管设计模型与有限修复

模型调用只生成结构化 EtlPlan。接入由部署人员管理，浏览器只能选择配置列表中的 Profile ID，不能提交 endpoint、API key、任意请求头或模型供应商参数。Profile 列表只返回 ID、中文名称、模型名、是否已配置、调用来源以及受管超时/重试策略；不会返回 endpoint、凭据、环境变量名。

部署可配置 DESIGN_MODEL_PROFILES_JSON，内容为以下结构的 JSON 数组（最多 20 项）：

```json
[
  {"id":"primary","label":"主设计模型","base_url":"https://provider.example/v1","model":"deployment-model-a","api_key_env":"ETL_DESIGN_PRIMARY_KEY"},
  {"id":"secondary","label":"第二设计模型","base_url":"https://other.example/v1","model":"deployment-model-b","api_key_env":"ETL_DESIGN_SECONDARY_KEY"}
]
```

环境变量中的 key 仅作为首次 bootstrap 输入：首次按 Profile ID、tenant、project 生成确定性 SecretReference 并由 SecretProvider 密封；之后每次使用仅从该项目域引用授权解密，永不把环境 key 直接传给模型 provider。已有引用不覆盖；bootstrap key 可在密封持久化后从环境移除。部署的密钥管理器注入 bootstrap key，不要写入仓库、前端、API 请求、工作流 checkpoint 或证据文件。配置仅支持 HTTPS；本机受控协议测试可使用 localhost/127.0.0.1 的 HTTP。拒绝 URL 内嵌认证、query、fragment、重复 ID、内联 API key 与未知配置字段。不配置列表时兼容 DESIGN_MODEL_BASE_URL / DESIGN_MODEL_API_KEY / DESIGN_MODEL_NAME，公开为 default Profile。未配置凭据或缺少 SecretProvider 主密钥时 fail closed，返回明确的 model_not_configured，不会启用演示回退。

有限自动修复由 Maker 对阻塞的工作流显式启动，每次请求最多进行一轮逻辑生成，可在下一轮切换受管 Profile。首次生成不算修复，最多额外修复两轮；每轮可按部署策略重试暂时性传输失败，重试不另计逻辑修复次数。每轮重新执行既有完整确定性门禁，展示修复前后、门禁结果和停止原因。成功、业务问题、受保护变更、协议失败或上限都会停止。次数在调用前独立提交到 PostgreSQL checkpoint；崩溃不会退还次数。读取会话时持有行锁恢复未完成修复为 repair_interrupted，不自动重放外部请求；相同或过期修订号再次提交返回 409。

资源、预算、工具、已有业务字段映射、质量规则、清洗、过滤、删除/空表规则，以及整个 incremental 配置均不能由模型自行批准变化。增量时间字段、编码、回看窗口和上界（时间与主键）使用类型敏感比较，任何变化均转人工确认；模型上下文只投影已知增量字段，不携带额外属性。即使提案通过技术门禁，仍转人工澄清并保留原计划。Maker 可提交确认说明和完整 EtlPlan 进行人工澄清；该接口只重新校验、不调用模型、不重置修复次数，并持久记录确认人及方案前后。通过后形成新的候选；已冻结版本保持不变，再冻结产生新 PipelineVersion，并重新准备和审批执行。

部署可为每个 Profile 设置 timeout_seconds（整数 1..120，默认 45）和 max_retries（整数 0..2，默认 0）。单次网络操作使用该超时；只对超时、连接异常、HTTP 408/429/5xx 做有限重试，最多 1 + max_retries 次传输。HTTP 400 等非暂时错误、无效响应、凭据回显立即失败；不切换其他配置、不伪造成功。

模型凭据也可使用项目域 SecretReference。配置示例（所有引用由部署人员管理，浏览器仍只传 Profile ID）：

配置可使用部署创建的 SecretReference ID，并提供 secret_tenant_id、secret_project_id 与 bootstrap_key_env。首次调用时，仅当引用不存在且凭据有效时才密封并创建；之后从项目域引用解密，绝不覆盖已有密文。拒绝引用范围不符、撤销或空密文；bootstrap 凭据成功持久化后可从环境移除。密钥不得进入模型上下文、API响应、日志、artifact 或 checkpoint。

修复只向模型发送白名单结构：已授权 Schema、需求、已提供答案及失败门禁标识；不会转发原始校验异常、上游错误正文、业务样本、连接凭据。模型响应和门禁结果不能授权执行。

公开接口均在 /api/tenants/{tenant_id}/projects/{project_id} 下：GET /studio/model-profiles 列举受管配置；POST /studio/workflows 的 profile_id 选择初次生成配置；POST /studio/workflows/{id}/repair 接收 expected_revision 和可选 profile_id；POST /studio/workflows/{id}/clarify 接收 expected_revision、answer、完整 plan。会话读模型包含 repair_count、repair_history、human_confirmations、profile_id、model_source，均从持久 checkpoint 投影。模型错误只显示安全码；合法 JSON 回显当前授权 key 也会在进入提案前拒绝。

验收分层必须如实区分：L1 受控 HTTP 对端可以验证 OpenAI 兼容协议、两个 Profile 的 model 路由、错误无回退和敏感哨兵，但不能证明真实模型语义质量。2026-11-15 维护者授权真实模型后，step-3.5-flash 与 step-3.7-flash 已通过公开 HTTP/隔离 PostgreSQL 的设计生成、Profile 切换与不可变冻结验证；独立真实修复场景也观察到实际提案的全部七项门禁，预算门禁失败时保持阻塞，并拒绝第三次修复。真实模型偶发 model_output_invalid 等失败记录保留，不修改响应、不放宽校验或使用演示回退。这些证据属于设计工作流范围，不代表部署中的模型配置、SeaTunnel 引擎 L2 或父规格整体验收。受控回归见 docs/verification/issue-22-2026-11-15.md，真实执行与明确限制见 docs/verification/real-model-http-acceptance.md 及 real-model-http-result.json。
