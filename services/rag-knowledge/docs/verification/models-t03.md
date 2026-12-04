# T03 模型配置与真实 BGE 验收

首次模型验收：2026-11-13 21:09:53 +08:00；审查修正复验：2026-11-14 08:30–08:44 +08:00。工作树 `.worktrees/t03`，本实施代理测试只使用独占 PostgreSQL 数据库 `knowledge_t03_test`。没有读写正式业务库或原只读复用项目；下文正式演示环境证据由父代理提供并单独标注。

## 真实模型结果

通过本次新增的 `knowledge_platform.models.ModelRuntime` 调用已部署 CPU TEI 1.8.3 的 `http://127.0.0.1:18081/v1/embeddings`。请求 model 为 `bge-m3`，响应 model 为 `/model`；模型别名差异被正确接受。

一次请求 6 条文本：

1. 猫坐在窗边。
2. 一只猫在窗台晒太阳。
3. 数据库索引提高查询速度。
4. A cat is sitting by the window.
5. The kitten enjoys sunlight at the window.
6. The database server handles transactions.

结果为 6 条、每条 1024 维、全部有限数值。新 adapter 实测余弦相似度：

| 比较 | 相关 | 无关 |
| --- | ---: | ---: |
| 中文，1–2 对比 1–3 | 0.810562 | 0.301765 |
| 英文，4–5 对比 4–6 | 0.770553 | 0.418890 |
| 跨语言，1–4 对比 1–6 | 0.872601 | 0.414350 |

回执 request_id 为 `454e7500-4f8e-4651-a21a-ddc8454f8fc8`，耗时 1562ms，供应商报告 input_tokens=62、total_tokens=62。output_tokens、cost、provider_request_id 为 None，usage_source=provider，不把未知量记成 0。

将 `知识` 重复 600 次发送到同一新 adapter，真实 TEI 拒绝，平台返回 HTTP 413 / `model_input_too_large`，提示减少文本或调整分块。平台没有截断，也没有自动重试。当前部署限制是每条 512 tokens（不是字符数），最多 8 条输入；T04 负责用同一 tokenizer 按预算分块。

## 浏览器与 HTTP

使用已安装 Microsoft Edge 的 Playwright headless 浏览器、自己工作树的独立 npm 依赖及临时目录，启动临时验收 API/Vite，验收后进程全部退出。`tests/browser_models.py` 完成：

- 真实账号登录，导航至模型设置，保存本地 BGE 配置；
- 刷新后 PostgreSQL 持久配置仍在；
- Chat 模型环境字段显示锁定且不可修改；
- 展示出口、发送内容、未知保留策略和非密钥配置历史；
- 页面发起真实 Embedding 连接验证，返回 1 条 1024 维向量；供应商报告 input_tokens=7，output_tokens=None，页面正确显示输出未知。

HTTP 验收使用真实 PostgreSQL；本地 HTTP protocol fixture 明确没有模型推理。覆盖设置重启保留、secret keep/replace/clear、修订冲突、当前权限、环境优先锁定、空配置、真实 HTTP 协议解析、SSE delta/receipt、未知 usage、模型别名、密钥轮换兼容、实例捕获配置，以及供应商 401/429/413、重定向、超时、不合法格式、维度不符和无自动重试。兼容 guard 采用明确的 hook fixture；真实 published/pending profiles 由 T04 接入后验收。

额外小断言覆盖 remaining=0 不发送请求、完整流带剩余预算，以及流提前结束后保留已知 input_tokens=11、output_tokens=None 的 incomplete 回执。

生产前端构建执行 vue-tsc 与 Vite。系统临时目录在本会话有访问限制，TEMP/TMP 指定到本工作树 `.implementation/browser-temp` 后构建通过。现有 Element Plus 整体 bundle 产生 >500kB 提示，不影响本次构建结果。

## 合并后最终检查

2026-11-14 08:15 +08:00，在本工作树合并 integration `f6b48c72f02dc82f886373c8a6f295338f14a759` 后复验：完整 HTTP 套件 **19 passed**（T03 模型 12、认证 3、组织 4），包括上述 remaining、partial receipt 和环境 URL 凭据不回显断言。随后同一次验收运行的真实 Edge 浏览器保存/刷新/环境锁/历史/本地 BGE 1024 维连接验证通过；vue-tsc 与 Vite 生产构建通过。只使用 `knowledge_t03_test`。pytest 存在现有 Starlette/httpx deprecation warning，Vite 存在整体 bundle 大小提示，均未使检查失败。

## 审查发现与修正复验

原审查的三项 P2 均已修正：

1. **独立超时（closed）**：原实现只有全局 `MODEL_REQUEST_TIMEOUT`，未满足架构与接口契约中 Embedding/Chat 各自配置的要求。现两类 `timeout` 独立持久化、展示 env/db/default 来源与环境锁；实例冻结该值并取 `min(timeout, remaining)`。HTTP 用延迟协议 fixture 验证一次请求超时和不重试；浏览器验证 Embedding 保存 42 秒、刷新保留，Chat 环境锁定 12 秒。
2. **生效配置版本（closed）**：原环境值切换仍使用相同数据库修订，历史无法追溯实际调用配置。现保留 `expected_revision` 乐观锁，以排除密钥、密钥摘要、密钥存在标志与来源标签的稳定 `effective_version` 标识两类有效配置，追加 `0003a_model_effective_versions.sql` 持久化快照；GET、历史、运行时和回执使用同一标识。HTTP 验证默认配置、环境切换/恢复、密钥轮换不改变版本、重启历史保留、陈旧修订 409，以及审计短连接不会提交借入连接的业务修改，且出站前记录已可见。旧数据库历史保持原始快照，未记录的 timeout 不补造。
3. **SSE 结束结构（closed）**：原任意 truthy `finish_reason`（包括对象）加 `[DONE]` 可被误判成功。现检查事件/choices/delta 结构及 OpenAI 结束原因字符串合法值；对象、未知字符串和错误结构返回安全 `model_invalid_response`，仅保留 incomplete 回执，错误与回执不回显 fixture 私有值。

生效版本实现引出的直接隔离回归亦已修正：最初构造运行时对两类端点同时检查允许列表，导致另一个模型的未允许地址阻断本类合法调用。现 URL 安全校验仍在投影/hash 前执行；运行调用只检查当前类的精确端点允许列表，PUT 仍检查保存配置的两类端点。双向 HTTP 断言验证 Embedding 可用而 Chat 未允许、以及 Chat 可用而 Embedding 未允许；仅合法的一类产生一次出站调用。

修正原三项后，完整 HTTP 套件 **24 passed**（T03 模型 17、认证 3、组织 4，26.12 秒）；同阶段 vue-tsc 与 Vite 构建通过，真实 Edge 浏览器独立超时、环境锁、生效版本/历史/回执和 BGE 1024 维验收通过。该次真实 BGE 回执 `61191b83-5ecf-4b5f-8b2d-0d8d9f831ac8`，875ms，input_tokens=7、total_tokens=7、output_tokens/cost/provider_request_id=None，请求 `bge-m3`、返回 `/model`，生效版本 `be2135bcadfe274a5497f5a13fb0c44994f53ee53daede92c6dc93cd6ab42563`。

随后纯后端隔离修补后，完整 HTTP 再验 **26 passed**（T03 模型 19、认证 3、组织 4，27.86 秒）。未重复已通过的 UI/build；仍只有既有 Starlette/httpx deprecation warning 和 Vite bundle 提示。全部测试仅连接 `knowledge_t03_test`，浏览器临时 API/Vite 已退出，所有自有后台 job 已收集，无遗留运行 job。

## 正式演示环境证据（父代理提供）

2026-11-14，父代理在审查修补前的根仓库正式演示实例完成实际验证：`0003_model_settings.sql` 已迁移，本地 BGE 配置数据库修订 1；真实连接返回 1 条 1024 维向量，回执 `601315df-2377-4f20-90b5-a533a0ac1b7e`，797ms，input_tokens=7、total_tokens=7。未配置 Chat 返回 HTTP 503 / `model_not_configured`。

同日，父代理将修补合入 integration `7d424066a9dff9d6c387ddd11d2a5d62147cf10e`，CLI 实际返回 `applied: [0003a_model_effective_versions.sql]`，随后重启端口 18000 的正式 API。通过真实 HTTP 检查保存状态、调用 BGE 和查询历史：数据库修订仍为 1，Embedding/Chat 独立 timeout 均为 30.0 秒；有效配置 `effective_version` 为 `a23e00e43b0ce2c9091728f95fec54baaae1a0d49355a0adb4f466e3805ead8a`，GET settings、receipt、history 的当前版本一致，`effective_versions` 包含对应持久行。

修补后的真实 BGE 请求返回 1 条 1024 维向量，request_id=`105ae619-dbef-4a7d-9877-61d197786dbc`，500ms，input_tokens=7、total_tokens=7，output_tokens/cost/provider_request_id=None，请求 `bge-m3`、返回 `/model`，outcome=`succeeded`。Chat 仍因用户选择稍后配置而返回 HTTP 503 / `model_not_configured`，退出登录成功。本段仅记录父代理的正式实例实测结果；本实施代理没有改正式库、根 `.env` 或占用其 API/Web 端口。版本与回执标识均为非密钥审计信息。

本次范围止于 T03；T04–T07 文档接缝说明是未来接入约定，本次没有实施知识导入、发布索引或问答任务。

## Chat 边界

用户明确选择稍后配置自己的 Chat 服务。本次未索取凭据、未借用其他项目密钥、未下载 Chat 模型，也没有真实 Chat 推理验收。Chat 的 SSE 完整流、提前结束及部分 usage 只用明确标注的 HTTP protocol fixture 验证，不能视为真实 Chat 已验收。TEI 没有 receipt lookup；本实现没有伪造 lookup 或错误后自动重发。

复跑说明：设置独占 `TEST_DATABASE_URL`，以工作树 `src` 为 PYTHONPATH，执行 `python -m pytest -q`；浏览器另安装可选 playwright 并在 `web` 完成独立 `npm ci`，执行 `python tests/browser_models.py`。浏览器脚本会清空该测试库中的模型设置与历史，仅可指向隔离测试库。本次未提交任何数据库或模型凭据。
