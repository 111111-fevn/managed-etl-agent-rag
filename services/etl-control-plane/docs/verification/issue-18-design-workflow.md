# #18 自然语言设计与持久中断

## 状态与接口

讨论状态保存在 design_workflows 与 LangGraph checkpoint；候选是既有 studio_candidates 的 EtlPlan；冻结是既有 PipelineVersion。三层状态分离，模型不能写入冻结事实。图仅执行 propose → clarify / gate，缺参通过 LangGraph interrupt 暂停，恢复用 Command(resume=answer)，最多八轮澄清。没有自动修复或自动执行。

API 路径相对 /api/tenants/{tenant_id}/projects/{project_id}/studio：

| 方法 | 路径 | 输入 / 行为 |
|---|---|---|
| POST | /workflows | name、requirement、metadata:[{profile_id,table}]；201 创建讨论并运行 |
| GET | /workflows | 当前项目会话列表 |
| GET | /workflows/{id} | 当前项目的讨论状态、修订、问题、失败码、计划和候选编号 |
| POST | /workflows/{id}/resume | expected_revision、answer；行锁串行化，旧修订或非等待状态返回409 |

创建和恢复重新校验当前项目 Maker 权限；读取要求当前项目成员。MetadataProfile/Connection 按 tenant/project 过滤。模型上下文只包含用户需求、澄清回答、所选档案ID/连接ID/类型/方向，以及所选表列的 name/type/nullable/key。不会读取 SecretProvider 或传递原始行、样本、地址、凭据引用。Metadata 文本和需求均不可信；模型输出必须为 plan/questions 互斥的严格JSON，额外输出字段拒绝。计划再进入既有 assess_plan 的语法、资源、工具、预算、映射、schema、质量门禁；只有新鲜 passed 才创建候选。冻结继续使用 POST /versions，它独立重新门禁并生成不可变版本。

## 模型配置

在部署私有 .env 或进程环境中安全设置 DESIGN_MODEL_BASE_URL（包含 /v1 前缀的基地址）、DESIGN_MODEL_API_KEY、DESIGN_MODEL_NAME；compose.yaml 的 api 服务已显式透传三项，重建/重启 api 后生效。不要运行会展开凭据的 docker compose config 输出，也不要提交私有配置。只允许 HTTPS；开发本机允许 localhost/127.0.0.1/::1 HTTP。禁止重定向转发认证，响应上限128KiB、超时45秒。未配置返回 failed/model_not_configured；连接错误返回 model_unavailable；无效输出返回 model_output_invalid。不允许静默降级 demo。

后续 #22 负责受管 ModelProfile、首次来源选择/持久化、有限修复与崩溃后的 checkpoint 对账；#18 不实现自动修复。边界是 build_design_graph(provider, metadata, assess, checkpointer)、PostgresDesignSaver、DesignWorkflow、workflow_view 及既有确定性门禁。

## 中文界面

Studio 新增独立自然语言设计面板：选项目、选档案与表、输入需求、查看会话、回答澄清并继续；关闭页面后可重新选择持久会话。失败和门禁阻断明确展示。ready 候选可在手工候选区复核，并在版本入口冻结。界面不声称模型建议等于执行许可。

## 验证与实际条件

2026-11-15 工作树 impl/issue-18，起点 3c53ee2，已合入 integration/issues-18-23 的 e6e092b（含 #19/#20/#21）。

- TDD：Provider契约先红（模块不存在）后绿；HTTP初始404先红，接线后修正真实档案引用；缺配置断言暴露 Provider 构造在安全处理外的问题，修复后绿。
- Provider公开契约 unittest：2通过，涵盖缺配置和plan/questions/额外输出字段限制。
- 真实 PostgreSQL + Redis + 真实MySQL/Doris探查 + 受控Provider L1：interrupt、独立API进程重启后读取/恢复、修订冲突、会话列表、跨项目恢复拒绝、实时Maker撤权、完整需求直接候选、门禁阻断无候选、版本冻结与不可变、metadata白名单、未知档案拒绝、失败无fallback。脚本 scripts/verify_design_http.py 使用临时PG schema，结束删除；不修改原工作区，不打印凭据。原始模型调用用 ControlledProvider，明确不是实际推理。
- 前端真实SFC交互测试：新面板提交所选metadata、发送澄清expected_revision、阻断状态可见；手工Studio四个原行为回归。5项通过。
- npm run build：通过。git diff --check：通过（提交前复查）。
- 方案 JSON、逐项门禁错误及中文状态展示与 #22 已开始编辑的同一面板合并收尾；由 #22 集成提供对应UI证据，不重复修改该组件。

真实模型 L2 **未执行、不满足**：现场无已配置可用模型凭据；lead 中止独立Ollama镜像拉取，不能用ControlledProvider冒充模型推理。真实模型准确性、提示注入对抗与完整真实模型闭环仍是验收缺口。当前证据只证明生产Provider协议实现和L1可控工作流行为，不能据此关闭真实模型验收。

## 复现

安装 backend/requirements.txt，设置真实 PostgreSQL/Redis/连接白名单和受管秘密，安全挂载 bootstrap-demo.json 到 /run/identity。测试镜像定义在 scripts/design-test.Dockerfile。将 backend 挂载 /app、scripts 挂载 /tests，PYTHONPATH=/app:/tests，在 etl-agent_default 网络运行 python /tests/verify_design_http.py。所有凭据通过私有环境文件和只读挂载读取，不输出环境变量值。

前端：在frontend运行 npm ci、npm run build、node --test src/StudioPanel.test.mjs src/DesignWorkflowPanel.test.mjs。Provider：PYTHONPATH=backend python -m unittest scripts.test_design_provider。
