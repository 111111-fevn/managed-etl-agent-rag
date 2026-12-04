# T11 / GitHub #12：FAQ 挖掘和候选审核

## 交付范围

迁移 `0014_faq_mining.sql` 提供持久配置、任务、候选、候选成员和审核记录。`faq_mining` 包对后续 #14 开放候选安全投影；它不创建已发布 FAQ，也不自动发布。

独立进程 `python -m knowledge_platform.cli mining-worker` 轮询到期配置并执行持久队列；`--once` 调度到期项并最多执行一项。生产应与现有导入 worker 分开运行，使用平台同一数据库及模型配置。`MiningWorker(settings, clock=...)` 支持受控时钟。配置保存立即到期；启用时以当前调度时刻加间隔推进 `next_run_at`，停机期间不补发多个相同窗口。

任务 `queued → running → succeeded/failed`；claim 用行锁和 `SKIP LOCKED`，有 10 分钟租约。崩溃租约在下次轮询标为 `worker_interrupted`，可显式重试；重试同一任务、同一固定时间窗口，attempt 增加。模型故障仅保存安全 code，不返回 provider 文本。配置修订后旧任务安全失败，需按新配置创建任务。

## 权限与范围

配置、任务、候选由 `owner_id` 归属运营人员。`faq:read` 查看本人配置/任务和当前运营范围内的候选；`faq:mine` 创建或修改配置、手动触发和重试；`faq:update` 编辑；`faq:reject` 驳回；这些写操作均通过当前身份和组织事务锁复核。审核必须同时能读取候选。管理员能力不绕过归属或范围。

复用 `audit_operation_scopes` 的明确用户和直属部门范围：`audit:assign` 分配，受配人员可以具有 `audit:read`、`faq:read` 或 `gap:read`。页面提供分配控件及本人的范围提示。部门不递归包含子部门。

配置分区必须是当前授权的子集。SQL 在查取样本时先同时限定“当前授权 ∩ 配置分区”，再取时间窗和 completed 问答；同样条件用于候选当前投影。部门成员变化、范围收缩后，频次、原始问法和代表问题动态裁剪；无可见样本的候选整条隐藏。任务响应不返回旧范围统计。远程 embedding 完成后，事务提交前再次核对身份、范围版本、配置版本及样本集合。

内容读取独立依当前 `knowledge:read`、ACL、启用/发布状态、当前文档版本及 chunk identity 复核。候选参考只引用当前可读资料，不复制旧生成答案。没有参考时明确 `needs_evidence`，参考答案为空。人工草稿保存审核样本及来源依赖；两者任一变化，`review_stale=true` 且隐藏旧草稿，需重新审核。

## 语义与幂等

现有 `ModelRuntime.embed` 调用真实 BGE，按 32 条分批；重复问法仅嵌入一次，每个真实 request_id 只计一次。确定顺序的 complete-link 聚类要求簇内所有不同问法的余弦都达到阈值，避免单链把不同意图串联。频次门槛只在分区和范围裁剪后判断。

候选记录方法 `faq-complete-link-cosine-v1`、模型、endpoint/model/dimension 的指纹、阈值；投影基于当前可见问法计算最小两两相似度 `evaluation.cohesion`（单一问法为 1）。它是相似度而非答案正确率。任务内部保存模型 receipts。

手动触发必须给 `Idempotency-Key`，同一所有者/键返回原任务；键跨配置冲突为409。调度键由配置、revision、due 时刻构成。重跑按簇成员重用候选，原子替换成员；已合并或过期的簇移除活动成员，保留审核历史。member 主键防重复计数。相同成员重跑不增加审核版本；成员变化增加 revision。编辑/驳回都校验 expected revision，记录 actor、前后版本、原文或驳回原因，不允许覆盖已发布状态。

## API 和 #14 复用契约

所有路径在 `/api/faq-mining`：

| 路径 | 方法 | 用途 |
| --- | --- | --- |
| `/scope` | GET | 当前本人运营范围 |
| `/configs` | GET/POST | 列表/创建（201） |
| `/configs/{id}` | PUT | 含 revision 的配置替换 |
| `/jobs` | GET/POST | 最近100项技术状态/幂等入队（202） |
| `/jobs/{id}` | GET | 单任务状态 |
| `/jobs/{id}/retry` | POST | `{attempt}` 乐观重试失败任务（202） |
| `/candidates` | GET | page/page_size，裁剪后 total |
| `/candidates/{id}` | GET/PUT | 当前安全详情 / `{revision,question,answer}` 编辑 |
| `/candidates/{id}/reject` | POST | `{revision,reason}` 驳回 |

#14 应导入 `faq_mining.service.candidate_for_review(db, actor, candidate_id, lock=True)`，得到 `(raw_row, safe_view)`。在 `organization_change(..., 'faq:publish')` 中验证 expected revision、`safe_view.eligible`、`not safe_view.review_stale`、`raw_row.reviewed_by` 和 `raw_row.status == 'edited'`，只发布安全投影的 question/answer；不要直接发布 raw draft。发布成功后事务内将候选 status 标为 published 并增加 revision。已发布 FAQ 的独立生命周期/ACL 由 #14 负责。

`faq_candidates`: id/config_id/owner_id/cluster_key/question/answer/status/revision/evaluation/window_start/window_end/reviewed_by/reviewed_at/review_scope/review_evidence/last_job_id/created_at/updated_at。`faq_candidate_members(candidate_id,request_id)` 是活动样本关联；`faq_candidate_reviews` 是只追加审核历史。状态 pending/edited/rejected 由 #12 使用，published 预留给 #14。

## 实测与浏览器集成流程

只运行独占 `knowledge_review_test`，真实 PostgreSQL 和 `http://127.0.0.1:18081/v1` BGE-M3（1024维）；Python 为根 `.venv/Scripts/python.exe`，PYTHONPATH 指向本工作树 src。3 个集中 HTTP 纵切测试在 `tests/test_faq_mining_http.py`：

1. 受控时钟：首次到期创建1任务，重复调度0，61分钟后1；相同 HTTP 幂等键返回同一持久任务。
2. 标注样本51条退款3种问法，另1条直属客服退款，10条发票不同意图负样本、60条范围外退款负样本。真实 BGE 聚成1退款候选，频次52，退款3种问法；重试与重跑无重复；模拟 embedding 错误只验失败处理，重试时恢复真实 BGE。编辑冲突409，撤出直属部门即时裁剪为51并隐藏旧稿；编辑/驳回历史与写权限检验；撤销全部范围清空列表并详情404。
3. 真正 `/api/documents/import` → 导入 worker → 两次 `/api/chat` → 持久问答 → 挖掘：真实 BGE 检索/embedding，产生2次频次和当前证据；撤销来源 ACL 后参考和人工草稿全部隐藏。Chat 生成使用现有 ChatProtocolServer 协议 fixture，此项不证明真实 Chat 模型答案质量。

2026-11-15 最终集中测试通过 `3 passed in 12.77s`。未运行其他库、未改共享服务配置。

前端由主集成构建并浏览器验证：登录有 faq:read/mine/update/reject 的人员 → “FAQ 候选” → 分配范围 → 新建配置（7天/50次/0.82）→ 立即挖掘 → 独立 mining-worker 消费 → 刷新任务与候选 → 查看审核显示原始问法、52次、模型版本和当前证据 → 填代表问题及人工答案保存 → 刷新确认版本和状态 → 填驳回原因驳回 → 撤运营范围或来源 ACL 后刷新确认无旧来源/旧答案。5秒轮询只在队列有进行中任务且列表可见时触发；关闭组件清理轮询。
