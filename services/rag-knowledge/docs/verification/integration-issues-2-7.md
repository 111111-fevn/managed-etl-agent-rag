# #2–#7 集成验收与双轴审查收口

2026-11-14。本轮接续交接完成 #5–#7，保留此前已关闭的 #2–#4；范围不包括 #8–#17，父规格 #1 保持开启。代码仅在本仓库运行；`<upstream-rag-core>` 为只读复用源。本地交付分支为 `integrate/issues-2-7`，未 push、创建 PR 或合入 main。

## 提交与审查范围

- 固定审查基点：`c1591a123f457529cac22120b57d60d4a94c94eb`。
- T04 已集成于 `c189970`；T06 实现 `13ff862`、T05 实现 `45cf30b` 由专用合并者顺序合入，初始审查 HEAD 为 `ec47b7f446eba52091740b04573eb0337df9020f`。
- 初始审查使用 `git diff BASE...HEAD` 与 `git log BASE..HEAD --oneline`，238 个文件、35 条提交。两个独立只读审查者分别检查 Standards 与 Spec。
- 全部发现交给同一实现者在 `impl/review-fixes` 修复，提交 `d6bed5277344dc460fe83604bd32a36694b4049a`。专用合并者无冲突合入 `b092cbaf1ea37261fc02c2c83b396bc949a91ee9`，父提交为 `ec47b7f` 与 `d6bed52`。

## 双轴审查结果

| 审查轴 | 初始发现 | 修复后独立复核 |
| --- | --- | --- |
| Standards | 3项，最严重P2：有限配置边界、SSE重放顺序、可能的tokenizer计数重复与分叉 | 3项全部解决；未解决0、新增直接问题0，当前无最高严重项。审查者另运行13项配置测试，通过 |
| Spec | 4项，最严重P1：UNKNOWN预算竞态、裁剪后充分性、瞬时终态补偿、SSE重放顺序 | 4项全部解决；未解决0、新增直接问题0，当前无最高严重项 |

重叠的 SSE 问题只实施一次修复，两个审查轴分别复核。修复细节、红绿证据及能力边界见[统一修复验证](review-fixes.md)，不改写 [T04](knowledge-t04.md)、[T05](knowledge-t05.md)、[T06](knowledge-t06.md) 的历史测试数字。

UNKNOWN 的组合故障准确覆盖：真实 TEI 返回后、receipt 持久化边界阻塞且执行者仍活，此时强制租约过期并耗尽 deadline 或 attempt。活执行者持有任务锁时跳过收口；退出后保留待裁决状态及模型依赖；耗尽预算后的 retryable 裁决不重开执行、不刷新预算、不二次调用或发布。没有把此测试描述为供应商网络 socket 尚未返回。

实际 Prompt 文本经条数/token裁剪后重新判充分，审计保留候选及实际文本两层判断。终态补偿冻结原答案和完整审计，最多3次本地幂等写入，覆盖首次失败后恢复、提交成功但确认丢失及持续故障，不重新调用模型。

## 自动与浏览器验证

| 阶段 | 环境与结果 |
| --- | --- |
| 初始合并回归 | 独占 `knowledge_integration_test`，71 passed / 211.23s，无skip |
| 修复最终回归 | 独占 `knowledge_review_test`，93 passed / 220.25s，退出码0；包含原用例及22个新增参数化用例 |
| Python与差异检查 | compileall通过；将源CRLF识别为合法换行后diff --check通过，不改源副本字节 |
| 最小Edge浏览器 | 初始合并代码上两组通过：认证SSE、Markdown/高亮、代码与整答复制、精确引用/切片定位/下载、撤权后不足；失败诊断、安全重试、取消、UNKNOWN禁止盲重试。临时服务均关闭 |
| 前端 | npm ci：81 packages、0 vulnerabilities；vue-tsc与Vite通过，1842 modules / 11.59s。主bundle 2168.11kB、gzip 711.81kB，有>500kB提示 |
| 最终wheel | 修复合并后离线重建通过：172个Python/SQL资源、13个SQL；从wheel导入问答/worker/复用模块并读取0005/0006迁移成功 |

修复没有前端业务变化，保留已经通过的浏览器及构建证据，不重复无变化的UI验收。最终完整回归在修复树执行；合并仅增加merge提交，文件内容一致，没有为了相同内容再次运行全套。测试均使用真实 PostgreSQL 17.11、pgvector 0.8.6、pg_search 0.26.4 及真实 BGE-M3 TEI 1024维；只有 Chat 使用无密钥协议 fixture。正式库从未运行pytest。

## 正式环境复验

正式数据库只补齐 `0005_chat.sql`、`0006_import_recovery.sql`，不重建PG/TEI、不重bootstrap、不创建重复资料。修复合并后重启既有 `http://127.0.0.1:18000` API，认证 readiness 返回全部迁移；只读复验既有 TXT 任务ready、发布版本及切片数不变，正文与下载内容正常，最后退出验证登录会话。机器结果保存在忽略目录 `.local/integrated-install-verification.json`。API、常驻导入worker、PostgreSQL和TEI保留运行。

## 工单与工作树收口

GitHub #2–#7 均为closed；本轮将 #5、#6、#7 更新到100%，逐票补充验收核对及完成上报。#1与#8–#17保持open。T05关闭继续遵守已经确认的真实Chat延期约定。

清理前确认 `t04`、`t05`、`t06`、`review-fixes` 四个实现树均无未提交修改，全部HEAD均为集成分支祖先；最终回归日志另存根忽略目录。四个工作树已使用正常 `git worktree remove` 移除，保留实现分支与提交供追溯。最终只保留根集成工作树；tracked状态干净，用户原有 `.scratch/` 交接资料保持未跟踪且未删除。

## 验收边界

真实 Chat 由用户明确延后。当前结果证明兼容协议、权限/撤权与故障处理、持久化、SSE及UI行为；不能据fixture声称真实Chat供应商可用性、回答质量、实际usage或费用已经验收。真实PG、vector/BM25和embedding没有用fixture替代。ANN、并发压力及父规格后续工单仍按原范围处理。
