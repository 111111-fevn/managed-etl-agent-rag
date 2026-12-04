# T05：授权单轮问答验证

验证日期：2026-11-14。实现分支 `impl/t05`，工单 #6。测试接缝为平台公开 HTTP、实际导入 worker 与少量浏览器路径。

## 环境和边界

- 真实 PostgreSQL/pgvector：本机55432；本实现者所有运行仅用独占 `knowledge_t05_test`，没有访问正式业务数据和T06测试库。
- 真实 BGE-M3 TEI：本机18081，1024维，使用本地真实 tokenizer；无模型下载。
- Chat：每次测试启动随机端口、无密钥、仅OpenAI chat/SSE协议的fixture；不借用密钥，不验证真实Chat可用性、生成质量或真实usage。fixture会按场景报告或省略usage，未报告字段保留null。
- 测试账号在隔离库中临时创建；运行器从根忽略环境文件读取连接信息，不输出凭据。`PYTHONPATH`指向实现树，`TEMP/TMP`为根`.local/tmp`。
- HTTP与浏览器测试支持通过conninfo解析严格允许 `knowledge_t05_test` / `knowledge_integration_test`，在迁移和清理前检查。后者仅供协调者运行；本实现未使用。固定语料随测试提交，不依赖根工作树临时文件。

## 已执行验证

完整HTTP套件首次最终回归：`tests/test_chat_http.py`，**28 passed in 91.21s**（job `pwsh-7970ae1fed75494d`）。覆盖：

- 授权检索真实向量/BM25路线、数据库前置ACL过滤与FAQ空范围；精确证据/版本/快照/来源、模型回执及单终态落库。
- 空特征、未覆盖问题、保修费用及其他型号维护周期的资料不足；固定AX-100与E17支持问题。
- 直属部门、角色、显式用户授权；流中撤销会话/角色/ACL后停止后续回答；引用归属和文档当前有效性。
- 真实隔离库活动向量表临时重命名vector列，制造技术故障；finally恢复列名。证明路线失败/partial不伪装资料不足，也不调用Chat。
- Chat限流、非法协议、断流、length/content_filter非正常结束，单error且不缓存部分答案。
- HTTP实际网络断开、重复请求重放不重复调用、同键正文冲突、并发begin只接收一轮、失活accepted恢复且不误杀活流。
- 问题token上限及完整消息文本预算（系统/问题/标签/尾部/证据），本地counter显式禁截断/补齐；不声称供应商chat模板/usage预算。

额外终态持久化故障回归：使用隔离库真实触发器拒绝 `chat_terminal_events` 写入，检查单meta/单error、无done、无成功终态缓存；finally删除触发器与函数。新增故障用例与迁移后的可移植固定语料主链一起执行，**2 passed, 27 deselected in 16.72s**（job `pwsh-563884f53ed34ccf`）。因此当前共有29项HTTP用例，原28项全量通过，新增1项单独通过；没有同时重复全量运行。

最小浏览器：`tests/browser_chat.py`，Edge headless真实HTTP路径通过（job `pwsh-9c4d4b2381de4ab2`）。检查登录、知识问答导航、authenticated fetch SSE、Markdown、代码高亮、代码/回答剪贴板、引用精确切片定位、原文下载、ACL撤销后新问题统一资料不足及无引用。无pageerror。截图在实现树忽略目录`.implementation/browser-chat.png`，人工查看通过。

临时端口：API60508、Vite60509、Chat fixture60493；浏览器运行finally终止全部子进程。HTTP fixture/网络服务均由测试上下文管理，测试结束关闭。没有保留服务供外部访问。

前端：`npm run build`（`vue-tsc --noEmit && vite build`）通过（job `pwsh-00578e42de164c17`）。Vite仅有bundle大小提示；首次未设置根TEMP时esbuild临时文件删除失败，设置规定TEMP/TMP后成功，无源码绕过。

## 合并验证

实现提交 `e96af6e` 后合并集成T06恢复实现 `976b860051ad45687f1614c17c15e28a9919f01e`，无冲突；检查配置同时保留恢复退避和Chat预算。由于索引/worker发生变化，仅补公开HTTP主链、真实vector故障与幂等重放冒烟：**3 passed, 26 deselected in 14.33s**（job `pwsh-1a11d2bd4adc4732`）。浏览器和构建结果不重复执行。随后同步协调者预算说明文档提交 `0a635903f6f61f34b04a8c36eb3955eb84fd9c2d`，仅文档无业务变动。

## 红绿证据和未验证项

已有草稿曾在ACL修订改变后继续`done`，公开HTTP回归先失败再修复全部证据ACL修订复核。完整prompt预算回归先证明仅扣证据不足，再改为完整消息文本计数并通过。草稿语法、权限更新路径及测试token长度假设在运行中修正，最终结果如上；未将失败尝试计为通过。

真实Chat尚未配置，答案质量和供应商实际usage未通过；fixture回答不可当作质量证据。真实Chat配置后应在相同固定语料重复正/负问题、断流和usage观察，再记录独立结果。模型调用审计保留未知usage为null，不填零或估算冒充真实值。
