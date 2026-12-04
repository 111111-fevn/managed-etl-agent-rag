# #23 新现场 parent witness 读取失败（2026-11-16）

本轮获准执行源码为 65042a43b7e01244a54a557b164ea7423f96b039。全新 parent、独立 key/schema、history create/attest 通过，history 曾 arm，readiness 热启动后产生真实 ready；随后 history 因读取 parent 原始 witness 的 PermissionError 自行退出。**正式 strict 60 秒尚未开始，业务 Run 未提交，真实 L2 未完成。** 未放宽 2 秒、未改原始 t0、未重启 parent/history。

## 真实准备与命名冲突清理

新私有现场为 issue-18 工作树 .runtime/real-network-e3f11b0626ac；schema 为 issue23_managed_58a81dd0f88f45ac97fe04c2dda8bd4e。唯一 parent provision、prepare-schema 和真实重复 schema 握手通过，current_schema 正确、managed_commands/execution_runs 均 0。批准 Python base 为 sha256:cdd5f8f98a2ac6cd43ec2a28b9fe9814158a6b4962edfa80d8e07e58dfd957e8；本轮 tools image 为 sha256:39f295c517fdcf30d2be81b85d20873a525701ba493fbd83e7c3be1bf67ff3a2。容器 PATH 为空且无 Docker socket时，导入 session/readiness/watch_history_worker 和真实 schema 握手成功；runner 挂载最新 scripts 全目录，包括标准库 session 模块。

旧 3a19 namespace 四个固定 relay 名占用，故在新 create 前暂停。lead 授权只清理与旧 state/receipt 一致且 PG 0/0 的五个精确 owned IDs 及其空私网。保存身份、标签、网络 endpoint、只读 mount 审计，核 state.created 集合完全一致后删除并验证 absence；无卷删除，无共享服务修改，旧 parent 和全部配置/失败证据保留。初次清理审计错误要求 worker 有标签，删除前 fail closed；读部署源码确认 worker 本来无标签、四 relay 有旧 namespace 标签后，按精确 state/receipt/control mount 合同修正。

本轮唯一 create/attest 均 exit 0，receipt SHA256 7fe0181299e4a44c8f2a5211b77f9001c30bd8499201912c27534c9cc7272806，worker ID b4adcd5300bb95ef1889143032787115c944b072e3b6ac82a76e47f07b851fda。没有第二次 create/attest。

## 首错误、进程与读写路径

以下时间均为 UTC。readiness 最初在 armed 文件出现前启动，已于 2026-11-15T16:08:41.915523+00:00 退出；history 的 armed_at 为 16:08:44.169620+00:00。因 _binding 缺少 armed 文件，首次 warm 固定码 history_worker_readiness_not_ready，未创建 probe。lead 已允许 monitor 前热启动，所以在 armed 后单独启动 readiness；其实际 ready age 一次只读观察为 0.646718 秒，parent/history 未重启，strict 未开始。

history host 命令：

```powershell
& '<baseline>/.venv/Scripts/python.exe' .runtime/issue23_owned_writers.py history --runtime .runtime/real-network-e3f11b0626ac
```

私有 wrapper 只为 cooperative stop/1800 秒有界运行调用生产 watch_history_worker.main()，未替换观测器、门禁或时戳算法。其内部参数为 --environment <runtime>/environment.json --duration-seconds 1800。

history 最后原始 witness observed_at 为 2026-11-15T16:09:48.125307+00:00；history job 于约 16:09:49 退出 1。首 trace：

```text
scripts/watch_history_worker.py:46 watch_owned
    copy_atomic(parent_path, control/'parent-witness.json')
scripts/watch_history_worker.py:27 copy_atomic
    tmp=destination.with_name(destination.name+'.hosttmp');tmp.write_bytes(source.read_bytes());tmp.replace(destination)
PermissionError: [Errno 13] Permission denied: '<issue-18>/.runtime/real-network-e3f11b0626ac/witness.json'
```

失败发生在 source.read_bytes()，在目标临时文件写入之前；source 是 parent 的原始 witness.json，destination 是 history-owned/control/parent-witness.json。原异常只输出 Errno 13，未保存异常对象的 winerror，无法追溯区分 Windows 5 access denied 与 32 sharing violation。未重演原 proof，也没有把共享冲突当成已证明根因。

parent 独立命令：

```powershell
& '<baseline>/.venv/Scripts/python.exe' scripts/watch_real_network_witness.py --receipt <runtime>/network-receipt.json --witness <runtime>/witness.json --interval .2
```

parent 写入路径仍为原子方法：scripts/watch_real_network_witness.py:54-56 在同目录写 witness.json.hosttmp 后 replace(witness.json)。它在 history 失败后持续刷新至 16:12:14.074677+00:00，随后按授权停止。当前同路径只读成功，文件属性 Archive、无 readonly；ACL 未保护且继承允许规则，Administrators/System 完全控制、Authenticated Users 修改、Users 读取。当前 ACL/读取成功仅描述收口时状态，不能证明首错误原因。未改权限、未添加泛重试、未修改产品代码。

## 收口和证据边界

- history job pwsh-bae1e125ed574698 自行 exit 1，生产 finally 执行 stop_reader。只读检查本轮 worker/四 relay netns 关联 reader 数为 0。
- readiness job pwsh-fdf2c3332dd54538 通过 stop-ready 标记走正常 context exit，exit 0，history-worker-ready.json 已删除；其最终时间为 16:11:29.328277+00:00。
- parent job pwsh-39bb93f7784044eb 按 lead 既定收口授权停止并 collect killed 终态。所有相关 jobs 已收集，无 running/stopping job。
- 最终真实 PG READ ONLY 事务核同一 schema，managed_commands=0/execution_runs=0 后 rollback。gateway-takeover、issue23-result.json、continuous-proof-result.json 均不存在。strict elapsed 为 0，不把 warming 成功计入连续门禁。
- remote 实际状态：owned worker ExecIDs=[]，docker top 不含长驻 probe，5reader absent；ready artifact absent。但**未取得历史具体 exec ID 的真实 ExecInspect 退出证据**。回看 Docker events 两小时仅返回 256 条，owned probe 事件不在返回集合，不能从空集合重建 exec ID，也不能把 ExecIDs=[] 当成具体 ExecInspect。未启动新 probe 补证。
- 非秘密本地结果：previous-owned-readonly-audit.json、previous-owned-cleanup.json、probe-exec-cleanup.json、failure-final-audit.json、owned-safe-docker-events.json。禁止整体上传含环境/凭据的 runtime。

后续需要 Windows 原子替换共享读取诊断/修复及新现场重新验收；本轮 initial/delta/replay 全表1055、realLoadBytes/watermark、1054 veto 等真实 managed 业务均未执行。合入最新集成文档 tip 0e5024cd1a1662903bd89c55782635ee1a6ab661 后，关键执行脚本相对批准源码无 diff。本文仅证据交付，无自行 push/关闭票。

## 固定字段缺口与下轮审计准备

| 字段 | 本轮结果 |
| --- | --- |
| worker_container_id | b4adcd5300bb95ef1889143032787115c944b072e3b6ac82a76e47f07b851fda |
| probe_exec_id | 未记录，不能从空 events 恢复 |
| stdin_eof_sent | readiness 正常退出上下文；未独立取得远程 EOF 事实 |
| exec_inspect_running | 未观测；不得记 false |
| exec_inspect_exit_code | 未观测；不得记 0 |
| worker_exec_ids_at_cleanup | []，仅当前容器快照 |
| remote_probe_process_absent | docker top 观察通过；不代替具体 exec inspect |
| owned_readers_remaining | 0 |
| readiness_artifact_absent | true |
| managed_commands / execution_runs | 0 / 0，真实只读事务 |
| strict_started / product_run_submitted | false / false |

lead 批准准备私有宿主只读审计脚本：从 writers 启动前订阅 Engine events，只对白名单精确 owned container IDs 保存 exec_create/start/die 的 execID、containerID、action、timeNano；不保存 command、ProcessConfig、Env 或载荷。对捕获 ID 的 GET /exec/{id}/json 仅取 ID、ContainerID、Running、ExitCode、Pid，持久 worker 需取得 Running=false 的真实结果。reader 删除后 404 只记录不可检查及已捕获 exec_die/absence，不冒充退出检查通过。审计 stream 纳入 job 跟踪，正常 finally 退出；准备不完整则 strict 前失败，不事后补 probe。

operator strict 采样器也必须复用通过审查的 Windows shared-delete 原始字节读取 helper，避免自己的裸读阻止 parent 原子替换；不扩展 backend 修改，原始字节、原始 t0、actual now 和生产 validator 保持。本文记录要求，等待该 helper 最终审查/合入；没有启动新 runtime/writers。
