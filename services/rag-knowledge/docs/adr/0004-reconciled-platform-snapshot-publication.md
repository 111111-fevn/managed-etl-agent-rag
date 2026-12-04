# 用平台活动快照对账 source 的独立发布事务

复制源的 prepare/publish 自行创建连接并提交，平台文档版本与任务状态无法和它们形成同一个数据库事务。平台因此保存 durable publish operation（基线、目标快照、完整成员与索引绑定），在每知识库的数据库 advisory session lock 下先对账、再合并并发布完整快照，最后同一平台事务切换 `knowledge_bases.active_snapshot_id`、文档发布版本和任务 ready；所有业务读取及后续检索必须显式使用平台活动快照。

source 已发布而平台收口失败时继续服务旧活动快照，恢复者只补齐同一 operation。不能直接跟随 source publications，也不能在新文档 prepare 时遗漏旧文档。session lock 跨越 source 的独立事务并覆盖首次发布；当前 ACL 和身份仍每次重新核验，活动内容快照不保存永久读取权。T04 实现此最小收口协议；租约 fencing、取消、UNKNOWN 裁决和完整恢复 UI 由 #7 在同 worker 阶段边界扩展。
