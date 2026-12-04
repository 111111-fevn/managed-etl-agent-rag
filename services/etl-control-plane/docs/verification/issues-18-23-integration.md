# #18–#23 集成与验收状态

本次工作位于 `integration/issues-18-23`，起点 `3c53ee2384d3baf14783375f727bc15b4b8ac869`。原工作区的未提交修改未纳入本分支，未推送远端。

## 当前验收状态

| Issue | 已交付 | 仍缺条件 | 状态 |
| --- | --- | --- | --- |
| #18 | 受管模型接口、需求澄清、PG LangGraph checkpoint、恢复与不可变冻结 | 五项 AC 已对应真实模型公开 HTTP/PG 与独立 L1/UI 证据；不扩大为引擎 L2 | closed |
| #19 | 真实 Beat/Redis/Celery 每次独立 Preparation，独立审批、到期和漂移闭锁、中文 UI | 本票验收已通过 | closed |
| #20 | 持久 publication intent、真实 Doris/PG 故障恢复矩阵、并发/权限/幂等核对 | 五项 AC 已逐条对应真实故障与公开 API/UI 证据，#16 已 closed；矩阵不声明完整托管 L2 | closed |
| #21 | 默认加密与可选真实 Vault KVv2 同接口、权限/版本/不可用/轮转验证 | 最终自有身份真实 HTTP/PG/Redis/MySQL 与 Vault 1.18.3、全介质敏感扫描、异常会话及精确清理通过，五项 AC 已核对 | closed |
| #22 | 最多两次修复、每轮确定性门禁、人工澄清、受管 Profile、凭据 scope、版本不可变 | 22:44 独立真实修复场景已观察实际提案全部七门禁，预算失败仍阻塞、第三次 409；五项 AC 已核对，历史失败保留 | closed |
| #23 | 有界 lookback/复合水位、全历史合并数据面、受管历史队列/Stream Load 回执/监督、确认发布后原子推进水位 | 按维护者 2026-11-16 00:38 缩小为基础测试范围收口；完整 managed L2 未完成，不作通过声明 | closed（基础测试范围） |

#20/#21 的前置验收原由另一会话处理；维护者于 2026-11-15 21:55（Asia/Shanghai）明确确认 #16/#17 已满足其要求。本次不重复验收或修改 #13–#17，按本票自身条件收口。#1 仍有其他未完成实施票，不执行规格收口。

## 最终回归（2026-11-15）

- `python -m unittest test_vault_reconciliation test_history_stream test_history_supervision test_issue23_history_staging test_design_repair test_design_provider test_model_profiles test_model_profiles_protocol test_secret_profiles test_runtime_supervision`：44 项通过。它们是离线/受控协议验证，不代表 L2。
- `node --test src/DesignWorkflowPanel.test.mjs`：3 项真实 Vue SFC 交互通过。
- Vite 生产构建：通过，30 modules。
- 两轴 code-review 已完成，并修复调度 PATCH 隐式移动触发时间、Vault 远端写成功但 PG 回滚后的 CAS 重试、历史 Decimal/FLOAT/DOUBLE 摘要和范围门禁问题。
- `fd27a9d`：显式调度起点、Vault 确定性引用恢复、共享历史值规范化。
- `ae4764f`：历史数值范围检查及 DOUBLE 到有限 JSON float 映射；合法数值、越界、布尔/NaN/Inf 与流/摘要一致性回归通过。
- `5f39bb7`（合并 `50c327d`）：持久 CREATE dispatch/settled、永久 control fence、冻结 specification 绑定、精确对象恢复、全部 absence 后释放 owner；合并后 compileall、44 项离线回归及 diff-check 通过。
- 最后两轴静态复审：新增必须修复的确定性产品代码缺陷 0；PG 并发与第三历史对象清理测试现已通过，见后续补验。
- `3c9364c`（合并 `c8f425d`）：补充第三 history 对象与独立 LoadRun 原回执、CREATE/DROP 丢响应、unknown 保留 owner、全部对象 absence 后释放，以及真正 in-flight completion 与永久 veto 交错的测试；仅 AST/diff-check 通过，未执行 PG 场景。复审提出的任意 Watermark 测试 key 问题已由 `b48e090`（合并 `cf98e0f`）修正：提交运行前通过产品 freeze_incremental 冻结真实 key/binding/before，签名命令、Preparation、EngineAttempt 请求及 HistoryBuild 使用同一合同；未知和清理后的断言核对该运行的 Watermark，AST/py_compile/diff-check 通过；独立规格复审确认任意 key 问题已修正、未发现新增具体 fixture bug；随后 PG 行为补验已通过，见下一条。
- `2d5961a`：修正 cleanup fixture 的 `load_handle` 为 UUID（与 `managed_load_runs.command_id` 的 `String(36)` 对齐）。隔离 PG 运行 `verify_history_cleanup_fixtures.py` 通过 9 场景；`verify_history_runtime_fixtures.py`、`verify_incremental_api_fixtures.py`、`verify_incremental_publication_fixtures.py`、`verify_history_queue.py` 均通过。真实 MySQL+Doris 数据面 `verify_incremental_data_plane.py` 对 1,055 行完整影子表逐行对照通过，含边界晚到、并列时间戳、重跑、失败不变；该套件、publication observer 和 queue 仍明确 `real_l2_qualified:false`。history relay/network fixtures 通过，`real_l2_claim=false`。
- #22 补验：`verify_design_repair_http.py`、`verify_incremental_repair_http.py`、`verify_model_profile_secrets_http.py` 均通过真实 HTTP/隔离 PostgreSQL；覆盖两次上限、进程重启与回滚恢复、完整门禁、人工确认、两个受控模型 Profile 路由、不可变冻结、SecretReference 封存/去除 bootstrap/跨 scope 与吊销拒绝、一次计数内的 transient retry、响应与 checkpoint 脱敏。使用 `EXECUTION_ADAPTER=disabled` 与克隆连接匹配的部署白名单，未开启引擎执行；不声明真实模型 L2。测试脚本旧 source 断言改为 `managed_secret`。
- 已删除 7 个干净实施工作树并保留分支；含私有 `.runtime`、未提交脚本或最终测试补充的工作树保留，原工作区和 #11–#13 工作树未动。

## 环境阻断与现场

截至先前阻断轮次，项目尚无授权真实模型配置；维护者现已提供，凭据仅存入忽略目录并通过真实服务认证，未借用 harness 凭据。Docker backend 曾返回 `connect tcp 192.168.65.7:2376: no route to host` 且 PG 域名解析不可用。之后曾通过隔离容器和 PG 套件确认恢复；最新只读检查发现服务再次停止，见本节末尾。未重启共享服务。

旧 #23 私有 runtime 为 prepared/unarmed，其已退出容器的 witness 不复用。新随机 parent/runtime `real-network-d369a3f1e4f942f38090f04e8ecb7f6f` 的唯一 create 与唯一 attest 均 exit 0；使用已核验 Python/LangGraph worker image `sha256:cdd5f8f98a2ac6cd43ec2a28b9fe9814158a6b4962edfa80d8e07e58dfd957e8`（不使用 Doris/JDK connector image），创建 4 个隔离 relay 与 1 个 worker。独立 readiness 首次在 1.6 秒内通过真实 PG schema、公钥 SHA256、receipt、精确 worker 身份及唯一 `managed_history` 队列核对；当时 commands/runs=0、无 gateway takeover、未提交 product Run。随后 history watcher 因 `history_network_observation_too_slow` 退出，history witness 与 worker-ready 超过两秒 TTL；三个 watcher 已全部停止，历史 readiness 不再有效。未重试 create/attest、未 Run，容器/网络/文件现场保留，不能称为 L2。

后续只读 Docker 检查把这次 attest 失败定位到地址契约：固定 SQL relay 上游为 `etl-connector-doris` 的 `172.19.0.6:9030`，而当前同一容器在 `etl-agent_default` 的实际地址为 `172.19.0.5`；PostgreSQL `.2`、Redis `.3` 与 Doris backend `172.20.0.10` 均匹配。容器运行状态与身份字段存在，失败来自固定地址和实际地址不一致。已把环境 IP 常量改成以具名上游、批准 bridge、端口与可信实时观测冻结的 endpoint；network gate、TCP relay 与 Docker verifier 使用同一批准角色合同。`.5` 合法路径、整数/非私网/错误端口拒绝已通过离线回归；原始失败文件保留；旧五容器及空私有网络经精确身份复核后已移除，后续全新 overlay 的部署结果见下文。

部署 helper 复审发现的 parent witness 缺失与 mutable tools tag 来源问题已修复：可信父 witness 经验证后复制到只读 control 目录，持续 watcher 原子替换；构建产物核对批准 base 的完整 RootFS 前缀、继承 Config、平台与 history。`acb6785`、`cf16b2d` 和 `b5af80b` 已集成，derived/history 8 个拒绝用例接入普通 fixture；watcher 前置文件失败不启动 reader、启动后异常必清理的 5 个用例通过。联合 deploy/network/relay/TCP fixture、父 witness 43 cases、11 文件编译及 diff-check 通过，未运行 Docker/build/attest/Run。

最新 Spec 复审发现的 ready 名称与证据含义问题已由 `46d9d28` 修复并合入 `f9381d6`：网络 watcher 仅发布 armed，独立可信宿主探针读取真实 PG `current_schema()`、公钥 SHA256 与按实际 hostname 定向的 Celery `active_queues`，前后复核精确容器身份；无 Docker runner 消费与当前 receipt、worker、schema/key hash、专用队列和两秒 TTL 绑定的 ready。12 项 readiness、3 项 staging 和部署异常回归通过；两轴复审均无剩余代码缺陷。上述复审时仅有离线与静态证据；随后真实连接和首次采集已通过，但持续采集超时、完整 managed Run 仍未通过，见下文，不能靠手工 marker 代替。

新私有 overlay `real-network-d369a3f1e4f942f38090f04e8ecb7f6f` 曾完成真实 bootstrap：唯一 create 与唯一 attest 均 exit 0，history watcher 曾发布 armed，独立 readiness 在 1.6 秒内核对 PG schema、公钥哈希、receipt SHA256、精确 worker ID/image/start/restart 与唯一 `managed_history` 队列。快照 `history-bootstrap-validation.json` 记录 schema `issue23_managed_58706784bd064afd886c315ec1ac74ba`、worker restart=0、commands/runs=0、六项证明文件存在、gateway takeover=false；这只是时点证据。随后 history watcher 退出，精确错误 `history_network_observation_too_slow`；history witness 与 worker-ready 已过 2 秒新鲜度，所有 watcher 均已停止，不能用于提交 Run。容器/网络/文件现场保留、没有删除或重试 create/attest、没有 gateway takeover 或 product Run；`real_l2_qualified=false`。四个自有 relay 的双网络附着是设计合同（internal 加一个批准上游 bridge），不会据此操作共享网络本体。此前旧 runtime 的失败现场仍保留，未复用其 witness。

`7f2ed57` 修正 managed runner 预算：真实成功路径的 overlap delta 与 full history 各 1,055 行，放大率恰为产品门禁 2.0；窄窗口边界保持为单独的非 L2 夹具。另加正常审批/Commit 后 `max_rows=1,054` 的运行期预算 veto 场景，断言 `rows_exceeded`、发布 veto、正式表与水位不变，不调用发布 API。`0de39af` 又补充成功路径实测断言：从公开 GET 的 observation/metrics 与冻结 supervision contract 读取 measured `source_read`、`final_output`、`amplification`，缺失/零值/非 measured/有 reasons 或超过 2.0 均拒绝。runner self-test、12 readiness、3 staging 和 diff-check 通过；真实部署与 veto 终态尚未运行。

2026-11-15 19:50（Asia/Shanghai）只读复核发现，同一 history worker 已退出：`Running=false`、`ExitCode=255`、`OOMKilled=false`、`Error` 为空、`FinishedAt=2026-11-15T11:36:50.382660993Z`。本轮两次只读 exec 在进入 Python 前即被 Docker 拒绝，没有执行业务查询。未重启或替换 worker，未重新生成证明或提交 Run；因此计划中的 60 秒持续观测也未执行。同次只读检查发现共享 PostgreSQL、Redis、Doris 也在 `2026-11-15T11:36:50.380–.384Z` 同毫秒区间退出 255，四个自有 relay 同样 exited；这是跨服务停止的证据，具体宿主原因尚未证实，不能仅据 exit 255 推断 history worker 应用错误。没有启动共享服务。并发采集和协作退出修复继续在离线测试中验证。

`c7d190d` 已由 `2c22d5f` 集成：完整 worker 与 relay/upstream 身份检查前后保持相等，网络和五个命名空间原始 firewall 读取改为最多六路并发，不缓存观测、不改开始时间或两秒截止。7 项回归覆盖并发成功、精确两秒、超时、worker/upstream 漂移、采集异常和旧 witness 不被覆盖；实际 ThreadPoolExecutor 的六方 barrier 证明六路确实重叠。另有 4 项 duration、12 项 readiness、部署 fixture、network/relay fixture 与 diff-check 通过。两轴静态审查均 0 项具体问题。这些是离线证据；虚拟 200ms 单调用模型的关键路径为 1.4s，不代表现场持续新鲜度已经合格。2026-11-15 20:26 Asia/Shanghai 再次只读确认 worker、共享 PG/Redis/Doris 仍 running=false/exit255，故本轮未运行 60 秒真实观察或完整 managed Run，保持 #23 open。

详细证据见同目录各 issue 验收文档。未知物理结果不盲目重放、不删除未知对象。

## 授权恢复与真实补验（2026-11-15 22:00 起，Asia/Shanghai）

- 按维护者授权先清理此前本项目创建的 58 个 ETL/历史 relay/witness 容器、18 个无引用派生镜像和 13 个空私有网络，保留八个持久数据卷、宿主证据与需要的基础镜像；未使用 prune、未删卷、未操作其他项目。完整私有 inspect 备份和逐对象清理回执保存在 ignored `.runtime`。随后按原 Compose 重建 PostgreSQL、Redis、MySQL、connector PostgreSQL 与 Doris。
- 最新 API 由本集成代码构建并保留原 identity/runtime 挂载；健康检查通过，PG 17.11 与 Redis 8.0.4 均可达。前端生产构建 30 modules 通过，网页 `http://127.0.0.1:8080/` HTTP 200 且返回当前 `index-DMA1qoOA.js`；同源 `/api/health` 通过。私有恢复 Dockerfile 初次误用了非 Alpine nginx 的 `conf.d` 路径，导致启动失败；改为镜像原合同 `http.d/default.conf` 后 `nginx -t` 与 HTTP 验证通过，产品 nginx 配置未改。
- `a564021`、`f10a847` 修复标准 `vault` Profile/标记字符串以及 Celery/outbox 默认加密缺主密钥时的启动拒绝；五项启动/CAS 测试、独立默认加密契约、ConnectionsPanel SFC 通过，静态复核无具体剩余缺陷。真实标准 Vault 复验通过，等待最终清理回执与证据提交。
- `7dcc649`、`09a2c75`、`d25ab611`（已合入 `7bdea141`）补充真实模型验收脚本和脱敏证据；两次完整真实成功、一轮真实失败均保留。22:15 单次 secondary failed 的具体固定码未保存，不能推断原因；22:18 同一产品代码复验成功，未改 Provider 或模型答复。两个成功矩阵、受限安全诊断及范围详见 `real-model-http-acceptance.md` / `real-model-http-result.json`。这只声明设计范围真实验收，不替代引擎或父规格完整指标。
- `fc8b03b`、`f7f076a`（合入 `8b9df945`）让冷启动显式从经固定 JAR 摘要核验的宿主分发目录复制，使用当前工作树 helpers，保留空必需目录；源/副本 52 文件树 SHA256 相同。两轴审查发现的空 plugins 问题已修复并复核清除，不声明损坏归档的 SHA512 已验证。已放行全新 namespace 的 #23 parent/bootstrap、60 秒严格连续新鲜度证明及后续完整 managed Run；旧 witness 不复用，结果尚待运行。
- 22:40 恢复环境回归：verify_schedules_http.py 通过真实 Beat→Redis→独立 worker、重启/重复唤醒、独立 Preparation 与审批、暂停后无显式 start_at 重新启用返回 422 且游标不变；隔离 PG 的 verify_history_cleanup_fixtures.py（9 场景）、verify_history_runtime_fixtures.py、verify_incremental_publication_fixtures.py、verify_incremental_api_fixtures.py 全部通过。Doris observer 为受控协议替身的夹具仍明确 real_l2_qualified:false。
- 67cae82（合入 4c0aaca）加强真实模型修复证据：每个实际产生的 after 必须有 syntax/resources/tools/budget/mapping/schema/quality 七项门禁。历史响应未保存，不能追溯证明每轮完整门禁，已下调旧 JSON/文档结论。新完整链在 secondary 生成时出现 model_output_invalid；一次定点同请求诊断返回 ready、finish_reason=stop、JSON/ModelProposal 有效，未复现历史错误。保留严格失败与非确定性记录，转为独立真实 repair 场景验收，避免无关完整生成阻断目标验证。
- 22:44 独立真实 repair-only 验收通过：primary 实际生成预算 100001 的阻塞方案，secondary 第一次提问、第二次实际提案含全部七门禁（预算 false、其余六项 true）；保留预算冲突、count=2、第三次 409、无 Run、公开响应/审计秘密扫描通过。05c21f4 合入 3b43c548，独立审查无问题，根离线 11 项契约通过，#22 已按五项 AC 关闭。
- #21 最终归档 b2941a7 合入 233f244：真实服务验收对应 5730aad/14:43:08Z，后续输入失败清除旧报告的 d7f5a89 仅经离线验证。六项 runner/证据边界测试通过、独立审查无剩余问题；原始值含 bytea、响应、日志、制品和真实 broker 消息均经过敏感检查，自有资源删除后观察通过，#21 已按五项 AC 关闭。详细计数和未执行条件见 issue-21 专项报告。
- 22:55 历史状态核对：#18–#22 均已关闭，仅 #23 保持 open。恢复后的新 parent real-network-44d1818103d1 已准备；history create 把本地 config image ID 错当 RepoDigest，远端 manifest 查询遇到 403。state.created=[]，无 history network/relay/worker、无 product Run。独立工作树正在修复本地 tag 构建引用，保留不可变 ID、RootFS、Config、platform、history 全部校验；修复集成后使用全新 runtime，旧 witness 不复用。

## 持续探测与界面补验（2026-11-15 23:40，Asia/Shanghai）

新 parent real-network-3a19fd58a14d 的真实 create/attest 已通过；连续 60 秒 strict 门禁在首轮失败，随后 watcher 因 history_network_observation_too_slow 退出。未 takeover 或提交 product Run，收口 PG commands/runs=0，watcher 已全部停止收集，五个 reader 删除后观察通过；详见 issue-23-fresh-watch-failure-20261115.md。持续探测正改为受挑战长驻子进程，每轮仍读真实 PG、活跃队列和双栈防火墙，不缓存、不放宽两秒门槛。复审要求原始 t0 贯穿绑定读取，并修复子孙进程持有管道时 close 等待 20 秒的问题；最终复核前不启动下一次真实运行。

IncrementalRunState 四项新增 SFC 行为测试及全部 14 项前端测试、Vite 构建 30 modules 通过。界面展示持久水位/所属快照、历史阶段、闭锁原因和有限窗口边界；旧快照水位不推断为本次 Run 已发布。已部署原 web 服务，HTTP 8080 返回当前 index-C-lhhOPt.js，同源 health=ok。

## 持续探测修复集成（2026-11-16 00:00，Asia/Shanghai）

集成提交 65042a43b7e01244a54a557b164ea7423f96b039 已包含 readiness 固定起点、原始 t0/PID 复核、五 namespace 每轮新挑战与双栈防火墙读取、自有进程树有界退出和远端 Python watchdog。退出清理失败仍撤销就绪标记并释放锁。两轴消费者审查和共享协议独立复核均无剩余阻塞；根集成 50 项测试（8.561 秒）及 network/relay/deploy 三组离线契约通过，累计 diff-check 通过。远端 idle 10 秒/probe 3 秒是退出上限，证据时效仍为原始开始时间起两秒。上述结果不声明真实门禁通过；已放行全新 namespace 的连续 60 秒生产 validators 验证及后续 managed Run，真实 Docker ExecInspect 退出与五个 reader 删除后观察仍需收集。

## 原子证据读取故障（2026-11-16 00:13，Asia/Shanghai）

新 runtime real-network-e3f11b0626ac 已通过隔离 schema 0 命令/0 Run、history create/attest。history writer 在 strict 开始前于 watch_history_worker.py:27 的 source.read_bytes() 读取 parent witness.json 时抛出 PermissionError [Errno13]，随后执行 finally；本轮没有 product Run，也没有 60 秒通过声明。armed 前 readiness 曾因缺标记退出，在 armed 后正常启动，不能把此次文件读错误归因为就绪或两秒慢码。Windows 原子替换共享冲突目前仅是假设，正在以真实 Win32 句柄复现与独立复核诊断，禁止宽泛吞掉访问错误或重签旧证据时间。远端退出、五 reader 缺席和 PG0 收口证据由运行方收集；旧 namespace 和失败记录保留。

## Windows 证据文件修复复核（2026-11-16 00:30，Asia/Shanghai）

核心修复 3e2e07aa9a0fcc9a1b16b165217f2b05263dd599 已合入 277bc786b51d9b1aa2aaaae49c99cebd598c2b19。Windows 当前文件读取共享 READ/WRITE/DELETE，仅错误 2/32 在固定总 50ms 内重开，5 等错误立即失败，截止和晚到成功句柄均严格处理；已存在目标使用 ReplaceFileW，首次发布仅按精确缺失分支处理。四个 publisher 复用 helper，原始字节、t0、实际 now 与两秒门禁不变；独立正确性复核无剩余阻塞。

必须区分可用性证据：严格 3000 代无间隔压力读方有两次 Win32 32 耗尽 50ms，写方零错、零损坏，失败断言和记录保留；未通过放大预算挑绿。60 秒现实频率临时目录实验零错、零损坏：parent 发布 300、history/ready 各 120、host 读 600、history copy 300；最大读取 16ms/发布 32ms/复制 47ms，最后采样 59.907s。该结果不替代 Docker/PG/Celery 门禁。根 Linux collector 回归 45 项通过（2 项 Windows 专属跳过），Windows 定向六项测试中句柄计数由 157 增至 165 的一项失败，正在诊断真实泄漏与进程级计数波动，未直接放宽断言；新真实 writers 暂缓。

00:34 诊断已完成：独立纯 ctypes 首次成功 ReplaceFileW 既有目标新增恰好 8 个 Semaphore，后续 1000 次不增；原测试仅预热目标不存在分支。8808b76ded4518b5546964c21f3f83b4bdb71708 仅补预热既有目标分支，随后三批各 100 次仍每批严格句柄数相等，无容差或生产修改；独立复核无阻塞。已合入 bc3e9c98a5d6b7c38cdb78f8410c2b15b112ffec，根代理重跑原六项定向测试 1.731s 全通过。已授权运行方在新 namespace 执行严格 60 秒及完整 managed Run；旧 e3f 五个自有对象和空网络已精确核对删除并保留审计，仍未宣称新的现场门禁通过。

## 最终收口：按维护者基础测试范围（2026-11-16 00:41，Asia/Shanghai）

维护者明确要求：“完成 23 的基础测试就行，不要完美。”该指令取代继续扩展完整现场验收的安排。#18–#22 保持已完成状态，不追加测试；#23 按已实现功能及基础回归收口，完整现场 managed L2 不作为本次完成条件。

- 基础数据流与监督回归：根集成 `test_history_stream`、`test_history_supervision` 共 11 项，2026-11-16 00:39 在无网络容器中全部通过。
- 已有基础验证：真实隔离 PG 的增量 API、确认发布后水位原子推进/回滚/并发、九项三对象清理通过；真实 MySQL+Doris 1,055 行完整结果对照通过，覆盖同时间戳、重跑、晚到边界与失败不变。以上数据面/协议测试不等同完整受管 Run。
- 必要回归：已有 14 项 Vue SFC/生产构建、持续探测 50 项测试及三组离线隔离契约通过；Windows 精确六项复验通过。未因本次缩小范围重新扩测。
- 作业收口：运行方全部 jobs 为 terminal，running/stopping 为空，parent/strict 已取消并收集，history cooperative stop/finally exit0，audit 正常关闭 exit0；ready 在停止前已失败且 artifact 已撤销。strict 未实际开始，commands/runs=0，未接管 gateway。
- 保留限制：没有连续 60 秒现场通过，也没有完整 initial/delta/replay 发布、真实 LoadBytes/放大率和运行期预算拒绝的整链证明；外部审计 prepared=false/cleanup_complete=false/remoteEOF=false，不宣称远端审计完整通过。自有新 worker、四 relay、私网和忽略目录证据保留，未继续诊断或重建。

代码位于本集成分支，原工作区未提交改动未覆盖，未推送远端。父规格 #1 尚有其他实施票，不关闭父规格。
