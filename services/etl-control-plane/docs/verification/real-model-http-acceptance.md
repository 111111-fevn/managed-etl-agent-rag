# #18 / #22 项目授权真实模型 HTTP 验收

本套脚本按用户授权读取显式私有 JSON 文件中的 `base_url` 与 `api_key`。不查找 DSH 或其他代理的配置，不读取环境中的模型凭据，不打印 endpoint、key、headers、原始配置、原始响应或对话。授权文件必须由部署者放入 ignored 私有目录；不要提交它。

## 两个不同的验收层级

`python scripts/verify_real_model_endpoint.py --credentials <private-authorized.json> --discover` 先请求真实 `/models`；确认模型后，用 `--model step-3.5-flash` 或 `--model step-3.7-flash` 请求最小合成澄清 JSON。它仅证明上游兼容协议与结构化输出，不能单独标记产品 L2。该 CLI 不跟随重定向、不重试、不 fallback；失败输出固定错误码与 HTTP 状态，不转发原始诊断。

`python scripts/verify_real_design_http.py --credentials <private-authorized.json> --identity <private-bootstrap.json>` 通过公开登录、元数据探测、Workflow、resume、repair、clarify、Candidate、Version API 验证产品行为。必须在已有 PostgreSQL 初始化基线、真实 MySQL/Doris 元数据连接、部署 SecretProvider 与资源白名单的后端环境中运行（`PYTHONPATH=backend:scripts`，Windows 为分号）。此脚本不会启动数据库、Redis、connector 或引擎。它复用 `isolated_api_fixture`：只将已有平台基线复制到随机临时 schema，全部设计写入该 schema，退出时删除该 schema；对已有 connector 只做元数据探测。设计链路不提交 ExecutionRun。

容器复验只挂载必要私有单文件只读：身份文件 `bootstrap-demo.json`、部署白名单 `connectors/resources.json`、显式授权模型 JSON。当前部署使用 `SECRET_PROFILE=encrypted`，SecretProvider 主密钥与 EvidenceSigner 私钥均通过私有 `--env-file` 注入，不额外挂载密钥文件；白名单路径为 `/run/identity/connectors/resources.json`。不挂载整个 `.runtime`。backend/scripts 源码目录只读挂载；不修改已有依赖或共享业务 schema。

模型只收到明确的人类业务需求、字段/表/连接引用等过滤元数据和 EtlPlan schema。脚本从现有合成验收方案读取明确的映射、质量和预算，转成普通人类需求；不向 Provider 注入预设答案、不替换真实 Provider、不预置模型输出。只有 `/clarify` 的人工确认明确提交当前实际模型原方案，并重新经过产品门禁，保持预算冲突，不能制造 ready。

## 受管 Profile

脚本只在当前进程内设置 `DESIGN_MODEL_PROFILES_JSON` 与 `REAL_ACCEPTANCE_MODEL_KEY`。两个成功配置分别为 `real-primary → step-3.5-flash` 与 `real-secondary → step-3.7-flash`，均是同一授权 StepFun 服务上的不同真实 model ID；默认 timeout 120 秒、max_retries 0。可用 `--primary-model` / `--secondary-model` 显式更换。`api_key_env` 是产品现有的 bootstrap 入口：首次使用把 key 封存到当前 tenant/project 的受管 SecretReference；公开 Profile/Workflow 投影必须为 `source=managed_secret,fallback=false`，不得包含 key 或 endpoint。

第三个负例 Profile `real-unavailable` 使用同一真实服务和已授权 key、刻意不存在的 `__real_acceptance_missing_model__`。这是上游实际拒绝分支，不是第三个可用模型。它应产生明确 `failed/model_unavailable`，没有 plan、Candidate 或 fallback。

## 可观察断言

- 缺映射、质量和预算的需求必须真实提问并进入 `interrupted`，没有 Candidate。
- 新 Python 进程只携带同一 PostgreSQL schema 和部署配置，不携带 graph、plan 或模型响应；GET 必须读到原问题与 revision，再由同一 Workflow 的公开 resume 使用真实模型生成方案。跨项目已有 membership 的恢复仍为 404，陈旧 revision 为 409。
- 完整人类需求由两个实际模型分别生成 EtlPlan，核对业务选择，经过全部确定性门禁，冻结成两个不同不可变 Version；PATCH 409，GET 与 bundle SHA256 保持不变。旧冻结方案省略 `allow_empty` 与新方案显式 `false` 仅按产品既有默认值视为等价；true、预算、资源等变化仍失败。
- 显式 max_rows=100001 的真实生成方案必须在预算门禁被挡住；切换第二 Profile 发起最多两次真实修复。若模型尝试改变受保护字段或提问，必须 `human_required`，人工确认保留当前原方案和冲突重新门禁，不重置 repair_count。第三次修复 409，GET 仍为 count=2。
- 对修复历史中 `after is not None` 的每条实际提案，必须具有 assessment，且 gates 至少覆盖 syntax/resources/tools/budget/mapping/schema/quality 七项；门禁失败结果合法，缺 assessment、空列表、缺项或重复单项不能通过。只有提问或失败而没有提案的记录可不含 assessment。此断言已在 22:44 独立真实修复场景中验证；旧运行的证据限制仍保留。
- 真实不存在 model 的请求明确失败，无成功方案或演示回退；设计前后的公开 Run 列表相同。所有公开 HTTP 成功/错误响应以及公开审计投影扫描实际 key、endpoint 和身份密码，仅报告检查结果，不保存这些值。

## 本次执行记录（2026-11-15，Asia/Shanghai）

真实 `/models` 返回 HTTP 200，并列出 `step-3.5-flash` 与 `step-3.7-flash`。最小澄清请求分别 HTTP 200、结构有效、3 个问题，耗时约 3.92 秒 / 4.09 秒。其他列出的模型未据此声称已生成验证。

2026-11-15 22:11 完整产品公开 HTTP + 隔离真实 PostgreSQL 运行 exit 0、`passed=true`，没有注入模型答案。`step-3.5-flash` 完成缺参真实提问与新进程恢复后真实生成，`step-3.7-flash` 完成完整需求真实生成；两者的 syntax/resources/tools/budget/mapping/schema/quality 七项门禁均通过。两个 Version ID 分别为 `8eb1c091-4fca-4a30-bcd0-6407ae562893` 与 `31ed41db-4b0a-43d2-9493-c32c11a49cf5`，同一业务合同的 bundle SHA256 均为 `9bea03593f90f14fb3cdaab890fb75d9671dc311896fe973cd597dddc17a4ab7`；PATCH 409 后 GET 冻结内容与哈希不变。ID 只用于本次临时 schema 内的断言，schema 已按 fixture finally 清理，不能视为仍可在线查询的长期版本。

真实第二 Profile 的第 1、2 次修复均返回 `human_required`；随后使用公开 `/clarify` 明确保留实际原方案与 max_rows=100001 冲突，两次都重新被预算门禁挡住且不重置计数。第三次修复 HTTP 409，GET repair_count=2。不存在模型的真实上游请求明确 `failed/model_unavailable`，没有 plan/Candidate/fallback，重新 GET 保持失败。跨项目恢复 404、陈旧 revision 409、完整问题/答案历史、设计前后 ExecutionRun 列表相等、公开响应与审计投影的实际秘密扫描均通过。

最初两轮在验收脚本断言处 exit 1：旧版缺省 allow_empty 与显式 false 被误判，以及把每轮问答对象误认为三条消息。修正后用独立测试保留真实业务变化的拒绝，并重新执行完整真实链路通过；未改产品 Provider、模型答复或业务计划以制造成功。离线安全/语义契约 4 项通过，compileall 通过。这些离线检查本身不代表 L2。

合并集成产品修复至 `f6eb022` 后，22:15 的追加复验在第二真实模型完整生成阶段返回 `failed`，脚本输出 `real_workflow_failed`，exit 1；此前缺参提问与 primary 新进程恢复已通过。该次临时 schema 已清理，未保存原始响应，因此不能事后恢复具体 `failure.code`，不能断言是上游、结构输出或产品回归。为下一次失败增加了固定安全错误码白名单输出，未知值仍不输出；新增安全诊断测试先红后绿，产品代码、业务要求和模型参数均未改。

22:18 同一合并产品代码的针对性分类复验完整 exit 0、`passed=true`，此前单次失败未再出现。此次真实第二 Profile 修复依次为 `blocked` 与 `repair_exhausted`（相应 history outcome 同名），仍保留预算 100001、count=2、第三次 409，当时脚本仅在 assessment 非空时检查 gates 非空，不能由此证明每条实际修复提案都重新执行完整七项门禁。两个新 Version 为 `3b463a19-73ef-416e-8671-bb7be9671ddf` / `944035c3-14d8-4847-9982-50aa3fb1c460`，均通过七项门禁且 bundle SHA256 均为 `6e43c7a86253c745b0510aae9fd4e607fb0e3fa356ea9d9c005475b94a6824a1`。此运行与前一成功运行使用不同探测 Profile ID，跨运行 bundle hash 不要求相等。真实不存在模型仍明确失败，无 fallback；本结果不表示服务每次都能成功，不覆盖或删除前述单次失败。全部离线安全/语义/安全诊断契约现为 5 项。

历史修复门禁证据补注：上述 22:11 / 22:18 真实运行均使用旧弱断言，未保存完整修复响应，无法事后补验其 assessment 完整性；这两次历史运行不能证明真实模型修复的“每提案完整七门禁”。已有受控 HTTP + 真实隔离 PostgreSQL 验证作为独立补充：[受控修复脚本](../../scripts/verify_design_repair_http.py#L214) 显式核对完整七项，[集成记录](issues-18-23-integration.md#L30) 记录该测试通过；这只能补充受控协议/产品行为证据，不能升级为真实模型逐提案证明。本次新增 3 项离线契约测试先红后绿，连同原有契约共 8 项通过，未新增真实模型调用。

22:36 在集成产品 `4c0aaca` 上使用补强断言追加完整真实链路，exit 1，固定阶段为 `real_second_profile_complete_requirement`、固定错误为 `real_workflow_failed:model_output_invalid`。primary 缺参提问、新进程恢复与冻结已通过；失败发生在修复场景之前，所以没有修复门禁观测，不能记为强断言通过。临时 schema 清理经单独查询确认，原始响应未保存。

对该间歇失败先列出四个可证伪假设：4096 completion token 截断、content 缺失/类型不符、JSON 可读但严格 ModelProposal 不合法、长需求导致结构偏离。随后仅对同一 865 字符 secondary 完整需求做一次精确公开 HTTP 探针：真实状态 ready，finish_reason=stop，content 1125 字符、reasoning 2851 字符，completion_tokens=1462，JSON 与严格 ModelProposal 均合法。此探针未复现失败，不能确定 22:36 的历史根因，也没有据此放宽产品 schema、提高 token 上限或修改模型答复。新增可选 `--diagnose-shapes` 只读观察原 Provider 的返回形状：白名单 finish_reason、长度、token 数、字段存在性、固定 schema 错误类别；不记录原始消息、reasoning、业务内容、配置或任意错误文本，诊断失败不影响原调用。

22:44 使用 `--scenario repair-only --diagnose-shapes` 的独立真实公开 HTTP + 隔离 PostgreSQL 场景 exit 0、passed=true。该入口复用完整链路原有修复流程，跳过与修复无关的缺参恢复、第二模型独立完整生成、冻结和负例步骤；不修改或替换任何模型提案。primary `step-3.5-flash` 真实生成 max_rows=100001 的 blocked 种子；secondary `step-3.7-flash` 第 1 次修复真实提问，after 为 null，公开 clarify 明确保留原实际方案与预算冲突；第 2 次提交真实方案，状态 repair_exhausted。其公开 repair_history assessment 完整包含 syntax/resources/tools/budget/mapping/schema/quality：budget=false，其余六项=true。脚本要求至少出现一条真实 after 提案，避免仅提问的空证明；对每条实际提案验证完整七项。repair_count=2、第三次修复 409、预算保护、无 ExecutionRun、公开响应和审计秘密扫描均通过。三条上游响应的 finish_reason 均为 stop，JSON 与严格 ModelProposal 合法，completion_tokens 分别 1030/2357/763；只保存这些形状与门禁结果。此场景补齐真实修复逐提案门禁证明，不把它标为完整链路重跑成功。

离线检查现为 12 项：7 项业务/失败码/修复门禁契约、3 项只输出安全形状的诊断契约、2 项 HTTP/CLI 秘密扫描契约；新增测试均先红后绿。产品文件未更改。机器可读历史成功、失败、探针与补充修复结果见 [安全结果记录](real-model-http-result.json)。

范围限制：本套件不提交引擎 Run，不证明真实数据执行、Doris 发布或 UI 浏览器交互，也不能替代 #1 的完整 20 例指标矩阵。运行的是现有真实 connector 元数据与合成验收合同，未向模型发送业务行。
