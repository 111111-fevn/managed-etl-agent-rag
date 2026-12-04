# 用持久租约 fencing、发布意图与人工裁决完成导入的深层恢复

T04 已让单次执行把解析、embedding、发布写成可恢复的阶段，但 claim 只按状态与租约到期挑选任务，任何一次失败都会回到"重新执行"：旧 worker 过期后仍可能续租并把结果写回，取消与发布意图之间没有共同裁决点，source 已发布而平台未收口的窗口只能靠"再跑一次"碰运气，模型请求结果不确定时重试等于盲目重新计费。T06 把这些恢复决定变成数据库里可判定的持久事实，而不是重试策略。

平台保存的 `knowledge_import_tasks` 增加 `next_run_at`、`cancelled_at`、`recovery_state`；执行者的阶段进度、检查点与失败写入都带同一组围栏条件 `lease_owner + lease_token + lease_expires_at > 数据库时钟 + 非终态`，更新 0 行即失去执行权并立即停止，旧 worker 无法把过期租约写活。每任务一条 PostgreSQL advisory SESSION 守卫由专用连接持有，覆盖"发起 source 请求 → 结果落库 → 退出"，领取到守卫前不接管；发布顺序固定为 task 守卫 → KB 守卫，不允许反向等待。心跳每 30 秒在自有短连接上把到期推到 now+180s，失败即取消本进程 deadline。同一任务的 `deadline_at` 在受理时固定，重启与重试都不刷新；退避为有界 5s/15s，`knowledge_max_attempts` 计数真实领取，诊断读取与对账收口不消耗次数。已失去租约且时间或次数预算用尽的工作任务，由非阻塞 task 守卫 → 文档/任务行锁 → source KB 守卫顺序收口；仍持守卫的活执行者直接跳过，不因租约过期与预算耗尽而覆盖其恢复状态。执行者退出后，收口读取冻结方案下的源请求状态与未完成的持久裁决意图：pending/unknown 或未完成意图仍转入 failed/awaiting_adjudication，保留原回执、profile 依赖及裁决入口；已确定的请求才转入预算失败，绝不伪记成功。待裁决任务与已提交发布意图的任务不由预算收口覆盖。取消不等待 task 守卫。安全重试逐个检查源请求：未发送可首次发送，已成功可复用，retryable 按决定恢复，pending/unknown 暂停，failed 拒绝重发。

取消与发布意图由同一个串行决定分出胜负：worker 只在任务行锁内、且围栏成立时，把 durable operation 从 planned 改成 publishing 并提交，然后才发 source publish；API 取消在同一个短事务里锁任务行并查看关联 operation。取消先提交，worker 的发布意图必然失败；发布意图先提交，取消返回 409 并让同一 operation 收口，绝不回滚指针。已 durable publishing 的 operation 不再进入 embedding 重试或取消路径，只由 reconcile 在 KB 守卫下补齐同一 target。

模型请求结果不确定（UNKNOWN）不是新的业务状态，而是 source 请求结论。任务记录为失败并带 `recovery_state='awaiting_adjudication'`，回执与 attempt 原样保留，worker 永不自动重发，心跳/租约/重启都不刷新它。本地 TEI 不支持状态查询，所以平台不提供"查到 succeeded 就标记成功并注入向量"的路径；只能由持当前能力与管理范围的操作者，凭保存的原始请求证据裁决 failed（安全放弃）或 retryable（可验证地未执行），裁决前后各写一条审计，中途崩溃按同一决定对账。retryable 才允许一次有界恢复执行，且仍受 deadline、attempt、退避约束。原预算已耗尽时仍允许完成 failed 或有证据的 retryable 源端裁决，但 retryable 只消除不确定状态，平台保持预算失败、无 next_run_at，不重新打开执行；原 deadline 与 attempt 不变。裁决意图保存决定编号、操作者、原因和原始请求/attempt/identity；源端部分裁决后崩溃，恢复要求同一证据与同一决定，只继续未决请求，完成审计引用原决定编号，后续新的 UNKNOWN 不复用旧决定。意图提交后重新核验当前能力和管理范围并取得文档/任务行锁，保证取消决定不会被覆盖。

任务管理复用 `POST /tasks/{id}/cancel`、`/retry`，新增裁决入口；三者都重新认证、核验当前能力与管理范围，同一投影返回。文件名仅原上传者或当前可读者可见，缺失与无读取权共用 404，错误只给通用码与可执行提示，不泄露原始文本、堆栈、provider 原始错误或凭证。
