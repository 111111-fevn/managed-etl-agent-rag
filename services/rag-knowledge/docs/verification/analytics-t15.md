# T15 运营看板与指标复算

验证日期：2026-11-15。对应工单 #16；依赖 #15 的 FAQ 直答与逐次调用账本。

## 交付边界

- `POST /api/analytics/visits`：认证、启用且有 `chat:use` 的工作台进入/刷新上报 UUID。事件 ID 唯一；重试同一 ID 不重计，跨用户复用冲突。服务端记接收时间，不信任客户端用户/时间。浏览器 sessionStorage 保留未确认事件，下次进入用原 ID 补报；首次收到迟到事件计入收到时窗口。
- `GET /api/analytics/dashboard`、`details`、`scope`：要求 `analytics:read`，先读取当前明确运营用户/直属部门范围，再按可选用户缩小。无范围不返回历史轮次/访问。知识量另按当前内容读取 ACL：启用、有发布版本的文档及独立 FAQ 分列。
- 受运营范围授权的问答元数据用于数量、终态、调用用量、延时。问题、问题簇、引用身份/标题及明细还须完整实际依赖当前可读；包括未显示引用的历史依赖。未知/不完整/投影与源依赖不一致时整轮隐藏问题与引用。FAQ ACL 独立于来源文档。没有跨运营范围去标识汇总授权，故不提供该汇总。
- 同文问题簇版本为 `question-nfkc-casefold-space-v1`：NFKC、casefold、空白归一；这是确定性同文分组，不宣称语义聚类。簇成员随投影事实固定到版本，代表问题仅选自当前授权成员。
- 引用排行仅显示被引用资源，按 `(request_id, kind, knowledge_base_id, resource_id)` 每轮每资源一次；多个 chunk、版本不膨胀，文档/FAQ 身份不合并。所有实际依赖仍参与授权。
- 成功分母为 completed，含资料不足；failed/cancelled 单列且排除。FAQ 直接命中要求完整直答标志且账本无实际聊天调用；证据命中覆盖为充分证据或完整 FAQ 直答。页面不称领域覆盖率/答案正确率。
- 用量从 `chat_model_calls` 每次尝试投影，聊天输入/输出及 embedding 分列；provider、estimated、unknown、not_requested 分桶。已知 token 只是已知部分，另列缺失次数。未证明调用为零不补零；语义 FAQ 探测 miss + RAG 两次 embedding 完整保留。

## 异步与计时

`0019_analytics.sql` 为 source turn/terminal/call/evidence 更新建立事务变更队列。`AnalyticsWorker.run_once()` 使用 SKIP LOCKED、整轮 UPSERT 后同事务删除待办；重放重新入队，不能通过增量 `+=` 重计。异常回滚事实/队列，状态记录无敏感内容的投影错误，后续轮询重试。CLI：`python -m knowledge_platform.cli analytics-worker`；`--once` 处理一批，`--replay` 对全部历史幂等补偿。默认每批100、空闲轮询2秒。

正常异步目标 ≤60 秒是设计目标，未经生产负载 SLA 测量。API/UI 显示最近成功、范围内待办、最旧事件延迟、stale 和投影错误。未运行 worker 或失败时不伪称实时。访问为同步持久化去重，问答为异步事实投影。当前查询在范围内逐轮聚合，未做大数据量性能证明。

`accept-v2` 从数据库接受时间起算；HTTP 原始流第一个非空 delta 在 ASGI 输出前记录，幂等回放不覆盖；实际 FAQ 探测/检索调用分段计时并累计。总响应为接受→终态持久化时间戳（INSERT 的数据库时钟），不是提交回执之后的测量，也不是客户端端到端时延。旧 stream 计时作为缺失不混算。成功/故障/取消各自报告样本、缺失、均值、nearest-rank p50/p95 与固定分布桶。自然日使用 Asia/Shanghai，本周周一00:00，窗口半开 `[start,end)`。

## 验证证据

仅在明确授权的 `knowledge_integration_test` 写入/清理，未写生产库。真实 PG + pgvector/pg_search + BGE-M3（本机18081）运行；没有真实 Chat 凭据，Chat 使用协议夹具，不据此声称真实 Chat 服务或回答质量通过。

`tests/test_analytics_http.py` 共三个公共 HTTP 场景：

1. 固定周日16:01 UTC（上海周一00:01），重复 event_id、无工作台能力403、运营范围空/授权后2PV/1UV、上海周一起点。
2. 明确标记 `analytics-known-week-v1` 的已知账本复算：4完成/1故障/1取消；直接率 2/4、证据率3/4；同文簇4轮、FAQ每轮一次3轮；逐次 provenance 已知值/缺失数；总延时1000/2000/3000/4000ms → 均值2500、p50=2000、p95=4000；重放不重计；固定时钟推进61秒 stale、worker恢复；FAQ撤回即时隐藏依赖问题/资源。
3. 真实 PG/BGE 的文档导入→RAG、同key重试、FAQ直答、含未显示历史依赖的资料不足；三轮不重计、两个embedding尝试保留；真实首内容/检索/总时间戳；撤文档读取权后整轮敏感问题隐藏，独立FAQ保留；撤运营范围后归零。Chat为协议夹具。

最终限定 HTTP（上述三场景加 lost-terminal-ack 边界）为 `4 passed in 29.20s`。既有 Chat 边界复跑中发现并修正计时连接与 commit-ack adapter 的上下文兼容性，使用 closing + 显式事务。旧 missing-chat 测试在合入 #15 最新修正前按旧503断言失败，属于已知基线契约变化；已合入23c7c07的充分RAG/SSE失败断言，不改回实现行为。全量回归由集成负责人统一执行，不在该工单重复大套件。

`tests/browser_analytics.py` 在 Edge headless 真实打开后端与 Vite：发送RAG+精确FAQ、4个ECharts canvas、趋势/排行/分布、用户范围与日期切换、刷新PV+1、撤文档ACL后刷新隐藏问题/资源。已通过输出：`PASS Edge: visits/reload, ECharts trend/ranks/distribution, scope/period switch, ACL refresh; real PG+BGE, labelled Chat fixture`。轮次标记 `analytics-browser-chat-protocol`；截图为标记夹具数据，位于 `docs/verification/analytics-t15.png`，不冒充真实运营访问。

前端 `npm run build`（vue-tsc + Vite）通过；现有大包警告仍在（约2.74MB JS），未在此工单额外拆包。看板每30秒刷新；授权/网络失败清除旧数据和图表，不继续显示先前问题。后端/前端/浏览器进程均在测试 finally 终止，DB 可释放给集成验证。
