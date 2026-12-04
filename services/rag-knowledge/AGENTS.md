# 项目指引

## 代码复用边界

- 当前项目的代码与配置修改均在本仓库完成。
- `<upstream-rag-core>` 为只读复用源；将所需代码复制到本仓库后再适配。
- 新项目独立运行，源目录中的代码、依赖和生成文件均保持不变。

## Agent skills

### Issue tracker

规格、探索地图与工单使用 GitHub Issues。创建、读取或更新工单前，See docs/agents/issue-tracker.md。

### Triage labels

使用默认五角色分诊标签。处理分诊状态前，See docs/agents/triage-labels.md。

### Domain docs

采用 single-context：根目录共用一份 GLOSSARY.md，架构决定放 docs/adr/。探索业务代码、定义术语或调整架构前，See docs/agents/domain.md。
