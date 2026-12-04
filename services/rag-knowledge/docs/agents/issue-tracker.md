# Issue tracker: GitHub

本仓库的规格、探索地图与工单保存在 GitHub Issues。
仓库：https://github.com/yb2915722928-cpu/-

## 工单操作

在当前 DSH 环境中，使用 deck 工具管理工单、父子关系与阻塞关系。
操作前调用 deck_context，核对当前工作区、GitHub 后端及仓库。
开始处理、切换或完成工单时，使用 deck_issue_report 上报处理关系。

在其他环境中使用 gh CLI；仓库从 git remote -v 识别：

- 创建：gh issue create --title "..." --body-file <正文文件>
- 读取：gh issue view <number> --json number,title,body,labels,comments
- 列表：gh issue list --state open --json number,title,labels,assignees
- 评论：gh issue comment <number> --body-file <评论文件>
- 标签：gh issue edit <number> --add-label "..." / --remove-label "..."
- 关闭：gh issue close <number> --comment "..."

技能要求“发布到 issue tracker”时，创建 GitHub issue；
要求“读取相关工单”时，读取对应 issue。

## Pull requests as a triage surface

**PRs as a request surface: no.**

GitHub 的 issue 与 PR 共用编号。遇到裸编号时，先用 gh pr view <number>
检查是否为 PR，再回退到 gh issue view <number>。

## 探索地图

- 地图使用 wayfinder:map 标签。
- 子工单按技能类型使用 wayfinder:research、wayfinder:prototype、
  wayfinder:grilling 或 wayfinder:task 标签，认领后分配给负责开发者。
- 父子关系使用 GitHub 原生 sub-issues。不可用时，在子工单正文顶部写
  Part of #<map>，并在地图正文的任务列表中列出子工单。
- 阻塞关系使用 GitHub 原生 issue dependencies。不可用时，在子工单正文
  顶部写 Blocked by: #<n>, #<n>；所有阻塞工单关闭后才能处理。
- 使用 gh API 建立关系时，sub_issue_id 与 issue_id 使用 issue 的数据库
  id（gh api repos/{owner}/{repo}/issues/<number> --jq .id），而非工单编号或 node_id。
- 从地图中按顺序选择未关闭、未认领且阻塞已满足的子工单；第一次写操作认领工单。
- 解决子工单时记录答案、关闭工单，并在地图的 Decisions so far 中追加结论与链接。

## 标签词汇

分诊角色映射见 triage-labels.md。按所用技能的规则添加标签；
标签预先建齐不代表每张工单都必须添加分诊或 wayfinder 标签。
