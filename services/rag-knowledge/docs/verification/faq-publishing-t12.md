# #14 FAQ 独立发布与检索验收

实现分支 `implement/issue-14`，基于 `a52df74`，父票 #1。已合并集成分支 `6058452` 的 #12 候选挖掘和 #13 缺口实现，候选发布按真实 API 契约核验。

## 已实现的边界

- FAQ 自身的四轴 OR 读取 ACL、维护人/候选运营范围、能力分别校验。来源读取权不授权 FAQ 维护；撤销来源权限后 FAQ 本身仍可修订/撤回。来源列表按当前文档权限投影，隐藏不可读来源的身份、标题、摘要和下载地址。
- 显式标准问答、相似问法、ACL、期望 revision 发布/修订；索引准备成功后在组织锁和知识库发布锁下复核身份及版本，事务更新 FAQ、ACL、快照指针。失败保留已上线版本；并发期望版本冲突返回 409。
- 复用真实 `PostgresFAQBM25RetrievalStore`，FAQ 问法向量/BM25 与文档向量/BM25 四路融合，按快照 `required_indexes` 启用路线。旧文档快照保持两路；文档后续发布保留 FAQ 内容和索引方案。
- 聊天持久化、引用重读、审计及历史依赖使用 typed FAQ identity/version；FAQ 的来源注记不成为实际证据依赖。当前 FAQ 状态、版本及 ACL 在模型输出和历史读取时重验。
- Web 入口 `FAQ维护`：发布、已审核候选选择、标准问题/答案/相似问法、四类独立 ACL、修订及撤回；聊天 FAQ 引用读取 FAQ 答案。

## 自动核验

仅使用独占 `knowledge_integration_test`，真实本机 PostgreSQL + BGE-M3 (`http://127.0.0.1:18081/v1`)；未修改共享服务或配置。

`tests/test_faq_http.py` 的五个集中 HTTP 场景，加审计旧文档候选兼容场景 `tests/test_audit_http.py::test_scope_limits_rows_and_hidden_candidate_count_before_page`：**6 passed in 46.77s**。新增部署版本变化的真实回归先复现 FAQ vector 路线 `partial`，修复后完整四路通过。FAQ 重编码在文档发布意图之前完成，复用持久请求状态和人工裁定入口；新旧代次原子切换。

1. 发布、建议、旧 revision 409、成功修订、真实 FAQ vector/BM25、撤回。
2. 来源可读不能授予维护；撤销来源权限隐藏全部来源身份；来源撤权仍可修订；FAQ 自身 ACL 撤权立即裁剪读取、建议与检索。
3. 无 `knowledge:read` 的 FAQ 读者可使用 FAQ；typed FAQ 证据/引用持久化；来源撤权不影响实际 FAQ 历史；后续文档发布保留 FAQ 和真实四路检索；FAQ 撤回使引用及依赖历史失效。
4. source snapshot 已发布后注入业务事务失败，平台指针仍指旧版本且真实检索完整；重新发布可恢复；并发修订仅一方成功、另一方 409。
5. 真实 HTTP 聊天收集、真实 BGE 候选挖掘；未审核发布返回 409；审核后发布继承当前可读来源注记，候选状态同步 published 并增加 revision；重复旧版本返回 409；撤销来源 ACL 后仍可独立修订、撤回。

聊天模型使用仓库 `ChatProtocolServer` 协议 fixture，证明 HTTP/SSE、授权、依赖和持久化行为，不声称真实托管 Chat 的回答质量。最终浏览器与前端构建由主代理在集成分支执行并补充记录。
