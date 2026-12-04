# 外部 RAG 知识库融合前置契约（`knowledge-contract-v1`）

本文档定义本平台面向下游外部 RAG 融合项目的稳定上游契约（对应 [ADR-0005](adr/0005-external-knowledge-boundary.md) 与 [GLOSSARY.md](../GLOSSARY.md) 中的 `KnowledgeReference`、`KnowledgeExport`）。

核心原则：**本仓库不内置向量库，也不反向回调外部 RAG 服务**。外部融合项目通过两个受控边界对接本平台：
1. **拉取脱敏资产建索引**：调用只读导出接口 `GET /api/tenants/{tenant_id}/projects/{project_id}/knowledge-exports`；
2. **推模式注入不可信参考**：在设计工作流、澄清恢复、有限自修复与 `external_rag` Benchmark 阶段传入 `knowledge_refs`。

---

## 1. 脱敏资产只读导出（`KnowledgeExport`）

```http
GET /api/tenants/{tenant_id}/projects/{project_id}/knowledge-exports?kinds=metadata_profiles,frozen_versions,gate_rules&updated_after=2026-12-01T00:00:00Z
```

- **权限**：复用 `project_scope`（当前项目已授权成员只读）；每次导出均写入 `knowledge.exported` 审计事件。
- **导出类别（`kinds`，默认全部）**：
  - `metadata_profiles`：当前项目每个受管连接的**最新**脱敏 `MetadataProfile`（仅保留表/列结构与近似统计，剔除 `samples` 及 `secret_reference_id`/`secret_version`）；
  - `frozen_versions`：当前项目已冻结 `PipelineVersion` 的逻辑计划与映射（`normalized_plan` 与编译器版本，不含凭据 URI 与未冻结 `Candidate`）；
  - `gate_rules`：平台固定的确定性门禁、有限修复约束与错误码排障手册（`scope=global_readonly`）。
- **增量同步**：将响应中的 `next_cursor` 作为下一次请求的 `updated_after` 传入。
- **单条导出项结构**（与 `KnowledgeReference` 入参字段直接对齐）：
  - `ref_id`、`export_kind`、`source_kind`、`scope`（`project_scoped` 或 `global_readonly`）、`tenant_id`、`project_id`、`updated_at`、`title`、`metadata`、`payload`、`content`、`content_sha256`。

---

## 2. 受控外部知识注入（`KnowledgeReference`）

支持可选 `knowledge_refs: list[KnowledgeReference]` 的 4 个入口（默认空列表，100% 兼容无 RAG 调用）：

| 场景 | HTTP 入口 | 审计留痕 |
|---|---|---|
| 新建自然语言设计 | `POST /api/tenants/{tenant_id}/projects/{project_id}/studio/workflows` | `WorkflowState.knowledge_citations` + `knowledge.referenced` |
| 澄清恢复 | `POST /api/tenants/{tenant_id}/projects/{project_id}/studio/workflows/{workflow_id}/resume` | 同上（按轮次追加） |
| 有限自动修复（≤2 次） | `POST /api/tenants/{tenant_id}/projects/{project_id}/studio/workflows/{workflow_id}/repair` | `repair_history[].knowledge_citations` + `knowledge.referenced` |
| 生成对比评测 | `POST /api/tenants/{tenant_id}/projects/{project_id}/benchmarks/generation/reports/{report_id}/next` | 用例 `knowledge_citations` + `summary.knowledge_summary` |

### `KnowledgeReference` 字段与 Fail-Closed 校验规则

```json
{
  "ref_id": "doc:glossary:valid-order#1",
  "source_kind": "glossary",
  "scope": "project_scoped",
  "tenant_id": "<current-tenant-id>",
  "project_id": "<current-project-id>",
  "title": "有效订单业务口径",
  "content": "有效订单指 status IN (2, 3) 且排除测试账号。",
  "content_sha256": "<optional-64-hex-sha256-of-content>"
}
```

- **数量与长度**：单次最多 `12` 条，每条 `content` 不超过 `2000` 字符，`extra='forbid'`。
- **来源枚举（`source_kind`）**：`glossary`、`metadata_summary`、`engine_rule`、`frozen_version_example`、`error_playbook`。
- **作用域隔离（`scope`）**：
  - `project_scoped`：`tenant_id` 与 `project_id` 必须严格等于当前请求路径中的租户和项目；
  - `global_readonly`：`tenant_id` 与 `project_id` 必须为空，且仅允许 `glossary` / `engine_rule` / `error_playbook`（禁止项目元数据或冻结版本伪装为全局知识）。
- **凭据特征拦截与 Fail-Closed**：任意一条出现超限、字段不合法、重复 `ref_id`、作用域越权、摘要不匹配或命中高置信凭据特征（密码赋值、Bearer/Basic Token、私钥块、带密码连接串、常见 API Key 前缀），整批返回 `422` 并记录脱敏 `knowledge.rejected` 证据事件（绝不将疑似凭据原文写入日志或审计），且不扣减修复次数、不推进 Benchmark 用例。
- **不可信与仅指纹原则**：模型 System Prompt 显式声明 `knowledge_references` 与用户输入同属不可信参考；检查点与审计账本**只存引用指纹**（`ref_id`、`source_kind`、`scope`、`content_sha256`、`phase`、`round`），不落盘外部正文；外部知识绝不能跳过 `EtlPlan` 门禁或放宽 `QualityContract` / 预算 / 独立审批。

---

## 3. 同口径“无 RAG vs 有 RAG”评测对接

1. **创建基线报告（无 RAG）**：`POST .../benchmarks/generation/reports`，`knowledge_mode: "none"`（默认）。此模式下 `/next` 若传入非空 `knowledge_refs` 直接返回 `422`（`mode_disallowed`），防止污染基线。
2. **创建增强报告（外部 RAG）**：`POST .../benchmarks/generation/reports`，`knowledge_mode: "external_rag"`。
3. **逐例推进**：外部融合项目调用 `GET .../reports/{report_id}` 读取下一条 `pending` 用例的 `requirement` 与 `metadata`，查询你的 RAG 知识库召回 `KnowledgeReference`，再通过 `POST .../reports/{report_id}/next` 提交 `{"knowledge_refs": [...]}`。
4. **对比统计**：报告 `summary` 自动输出 `knowledge_mode` 与 `knowledge_summary`（`cases_with_knowledge`、`total_citations`、`avg_citations_per_completed_case`、`source_kind_counts`），并与原有 20 例固定分母、`first_accuracy`、`final_accuracy`、`real_model` 隔离口径完全兼容。

> 说明：本阶段未配置真实 OpenAI 兼容模型 API Key，测试/演示 Provider 仅用于验证契约与回归，`summary.real_model` 与 `target_met` 严格保持隔离；配好真实模型 Key 后即可直接按上述步骤产出正式 `knowledge_mode=none` 基线报告。
