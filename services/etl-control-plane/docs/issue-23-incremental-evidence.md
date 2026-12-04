# #23 订单水位增量：安全核心与证据

状态：部分实现，**不是完整 Run / L2 验收通过**。票保持打开。2026-11-15 独立工作树验证；不替代 #20/#21 的前置验收。

## 已实现的有限契约

- `bounded_incremental`，单整数非空源主键，更新时间只接受非空 BIGINT 的 UTC epoch 微秒。输入 JSON 整数范围不超过 ±9007199254740991；时间非负，回看不超过 86400000000 微秒。未宣称 timestamp/datetime 传输支持。
- Maker 显式配置本版本的包含式 `(updated_at_us, primary_key)` 上边界。真实 JDBC SQL 使用包含式回看时间下界、词典序上界和稳定时间/主键排序，仍取原行预算 + 1 以识别溢出。
- PG 保存水位版本、游标、规范源受管引用、维度状态扩展位。准备/版本冻结来自相同计划编译事实；当前水位变化会使旧事实失效。维度状态此票仅保留契约，不实施 #24 刷新。
- 发布确认后才在 #20 原有同一 PG 事务中更新水位、记录匹配的快照 before/after、标记运行 published 并释放目标所有权。未知结果不推进，事务失败全部回滚；保留快照能对应规范状态。
- Doris SQL 合并契约：完整旧历史 UNION ALL 增量，按主键取更新时间最新值，同更新时间增量优先。历史业务行不进入控制面 API 或 PG。
- 源 source_read/evaluated 是增量阶段；完整 Shadow 输出独立计量。全部目标写入 = 增量有效 + 增量拒绝 + 完整历史复制；放大率继续除以 source_read，不能静默改分母。原行数/字节/时间/放大预算仍适用，必要扩大须新计划与审批。
- 中文配置及运行 UI 展示有限编码、回看、上界、水位、规范状态、未通过的历史计量。

## 当前闭锁及剩余工作

真实 Doris 3.0.8 SQL INSERT SELECT 返回 VISIBLE，但 SHOW LOAD 的非空写入 LoadBytes 为 0，不能证明历史 sink accepted-write bytes，因此产品不以该途径执行完整历史复制。现已接入独立 history worker：Doris 计算完整合并，SSCursor 有界读取后通过受管 Stream Load 写入独立 Shadow，逐批保留原始 LoadBytes 回执；控制面只保存描述符、摘要和回执。独立正式观察一旦看到派发中、未知、过期、停机或授权失效即永久闭锁，不给予宽限期。工作进程必须完成源表达式与物理 Shadow 的全量有序 SHA256、主键及质量校验，再经 history_tick 与发布前门禁重验原预算、原日志、网络和对象身份。缺部署或证明时仍拒绝写入或发布。

上述接线已经提交并有 PG 并发屏障、队列及原子水位协议证据。三类 history 对象的持久 CREATE/清理已扩展，真实 PG 九项故障测试覆盖 CREATE/DROP 丢响应、原始 LoadRun 未知保留 owner、三对象全部 absence 后释放，以及失败期间水位保持不变；这仍是协议证据。当前正在全新随机 owned 范围贯通独立网络冷启动、持续 parent/history/worker-ready 证明与受管完整 Run / L2，尚无完成结果，因此本票仍开放。

规范源目前契约为批准映射后的订单历史引用，不等于保留全部未映射源字段；#24 若需要额外源字段，应先显式扩充规范状态契约并重新审批。物理删除及窗口外晚到数据不支持，需单独获批全量重建；不会伪装捕获。

## 证据层次与实际结果

1. `scripts/verify_incremental_api_fixtures.py`：实际公开 ASGI HTTP 路由 + 随机独立真实 PG schema。配置验证、候选保存读取、不可变版本 freeze、公共 Preparation HTTP 经 #19 共用 factory 保留增量影响/计量/双审批、unsafe 输入拒绝、已持久水位回看和相同时间主键倒退拒绝全部通过。连接档案和 actor 为夹具；不是外部完整 Run。
2. `scripts/verify_incremental_publication_fixtures.py`：真实 PG + 公开 PublicationService 的已派发历史意图协议；Doris 观察器是假对象。unknown 不推进，注入确认 commit 故障后水位/快照/运行/所有权共同回滚，之后只读确认一次原子推进，重复核对不再递增、不交换。不是正式前置授权或 L2。
3. `scripts/verify_incremental_data_plane.py`：随机自有真实 MySQL 和 Doris 数据库；使用产品实际生成的查询和 SQL 合并契约，仅单协议诊断，不经过受管 Run。1200 源行、1000 旧历史行、157 增量行、完整 Shadow 1055 行全部值对照；SHA256 `11fef2aa44d766a7e9458d02ef96d8e87549622419dd80d28c773835876d53b6`。覆盖同时间主键上界、包含式下界晚到、窗口外排除、新更新时间、同时间增量覆盖、重复/回放；失败后原表1000行和历史1055行逐行保持一致。没有用行数替代内容比较。finally 仅删除本次随机自有数据库。
4. `scripts/verify_history_runtime_fixtures.py`：真实独立 PG schema；缺原始命令拒绝，sender 持 tenant 锁时正式观察仍在 2 秒内关闭派发中负载，迟到回执或 worker 完成不能清除永久 veto。`scripts/verify_history_queue.py`：prepared-only、到期唤醒、重复交付及不可接管均通过。只证明控制/队列协议，不是完整 Run。
5. `scripts/verify_real_publication_fixtures.py`：原有签名双审批 PG 发布协议在新增 history polling 后通过。夹具显式把 history dispatcher 的 session factory 指向随机 schema，避免其默认参数捕获全局 Session；未修改公共 schema 或应用启动。该套件不替代其他会话对前置票的验收。
6. `npm run build`：中文 Vue 配置和运行组件生产构建通过；未启动替代应用、未宣称现有 GUI 已部署新构建。

## 可复现执行

Docker 使用网络 etl-agent_default、基础镜像 etl-agent-aliyun-api:3.22.2。导入 #22 全模型注册的协议夹具使用 scripts/design-test.Dockerfile 构建的 etl-agent-design-test:issue23，并显式设置 EXECUTION_ADAPTER=real；只在测试镜像补齐已锁定 langgraph 依赖，不绕过产品模块。PG 隔离环境文件路径：`<etl-project-root>/.runtime/regression.env`。挂载本树 backend 到 /app:ro、scripts 到 /tests:ro，并设 PYTHONPATH=/app:/tests；执行上述各 Python 脚本。真实数据面脚本额外挂载原工作区的 .runtime/connectors/secrets.json 到 /private/secrets.json:ro；只读取密钥，不输出值、不修改原树。所有状态及业务测试资源都在随机 owned 范围。
