---
status: accepted
---

# 外部知识增强采用推模式不可信引用与统一脱敏导出边界

本平台面向外部 RAG 知识库融合时，不内置向量检索引擎，也不从控制面反向回调外部知识服务；外部知识仅以推模式 `KnowledgeReference` 在设计、澄清恢复、有限修复及受控 Benchmark 阶段进入，同时平台通过统一的只读 `KnowledgeExport` 接口按 `Tenant` 与 `Project` 授权导出最新脱敏 `MetadataProfile`、已冻结 `PipelineVersion` 与固定门禁/质量错误码目录。相比在本仓库内嵌 RAG 或由后端直接拉取外部服务，这换取了清晰的跨仓解耦、零反向网络信任依赖，以及与既有控制面一致的权限隔离与审计可追溯性。

代价是调用方（融合编排层）需负责外部检索调度、按错重召回与增量拉取同步；平台服务端则坚持 Fail-Closed 校验：作用域不匹配、超限、非法类别或命中凭据特征的 `KnowledgeReference` 整批拒收并记录脱敏拒绝事件，`WorkflowState` 与 `EvidenceEvent` 仅保留引用指纹不落盘外部正文，且外部知识始终视为不可信参考，绝不能绕过 `EtlPlan` 确定性门禁、放宽 `QualityContract`/预算或跳过独立审批（与 [ADR-0001](0001-structured-plan-source-of-truth.md)、[ADR-0002](0002-transactional-authorization-and-managed-command.md) 保持一致）。
