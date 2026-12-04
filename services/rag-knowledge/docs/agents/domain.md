# Domain Docs

## 布局

本仓库采用 single-context：前后端共用领域术语和架构决策，整个仓库共用根目录的一份 GLOSSARY.md，
架构决定放在根目录的 docs/adr/。

## 探索前读取

- 探索业务代码前，读取根目录 GLOSSARY.md。
- 调整架构或涉及已有决定时，读取 docs/adr/ 中相关的 ADR。
- 文档尚不存在时直接继续；首次明确术语或架构决定时，由
  /domain-modeling 按需创建相应文档。

本次初始化仅记录布局。GLOSSARY.md 留到首次写下术语时创建；
本布局无需 GLOSSARY-MAP.md 或各子项目的 GLOSSARY.md。

## 统一术语

在工单标题、重构建议、诊断假设与测试名称中，使用 GLOSSARY.md 定义的术语。
需要的概念尚未收录时，先核实是否属于项目用语；确有缺口时交给
/domain-modeling 明确。

## ADR 冲突

建议与现有 ADR 冲突时，明确指出冲突的 ADR 及重新讨论的理由。
