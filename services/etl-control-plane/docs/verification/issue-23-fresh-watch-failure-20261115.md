# #23 新 namespace 连续门禁失败证据（2026-11-15）

## 结论与范围

本轮使用执行源码 `0937f0086e53f77578880e67204e39ff4455a2e1`，新建 parent、独立签名 key/schema 和 history 私网，create、attest 各执行一次并成功；60 秒连续生产门禁首样本即失败，随后 history watcher 自行因慢轮退出。没有提交产品 Run，没有进行 gateway takeover，没有声称真实 L2 合格。2 秒门禁未放宽，失败后没有重启 watcher、重做 create/attest 或重放业务。

私有现场保留于 issue-18 工作树 `.runtime/real-network-3a19fd58a14d`；该目录含私有配置，不应整体上传。本文只记录非秘密摘要和计数。旧 proof/ready 均已过期，不能作为当前资格。

## 真正通过的准备步骤

- 显式宿主静态 SeaTunnel 分发启动全新 parent，本轮 tools image 为 `sha256:ae9bcf3d5a26e4b493fd100b3ff5da2bba699be6c827775899623c8d0f7942ba`；批准的 Python base 为 `sha256:cdd5f8f98a2ac6cd43ec2a28b9fe9814158a6b4962edfa80d8e07e58dfd957e8`。
- schema `issue23_managed_27f3aa7f267c4319a7e1568deed354eb` 首次创建成功；真实 PostgreSQL 重复握手复用同一 schema/current_schema，commands/runs 均为 0。
- history create exit 0；本地 tag 与镜像 ID 构建前后检查、RootFS/Config/history lineage 校验通过。attest exit 0；receipt SHA256 为 `1a8a9b5f6385f87d48d0ff7e9c9cc760596dfad9ceff44d285f91b14954fcd8e`。
- history worker arm，真实 PG/Celery readiness 曾报告正确 schema 和唯一 `managed_history` 队列。一次 ready 成功不能证明持续新鲜。

## 失败与诊断证据

所有以下时间为 UTC。唯一 60 秒监测于 `2026-11-15T15:13:33.378745+00:00` 开始，首样本阶段 `worker_ready` 即抛 `ValueError: history_worker_ready_invalid_or_stale`，成功样本数 0，单调时钟耗时约 0.016 秒。监测调用生产 parent/history/ready validators，并检查原始 proof/manifest 字节不变。失败报告未保存该首样本 ready age，不能从后续值倒推首样本精确原因。

后续只读字段比较显示 ready 的 format、worker 身份、schema、公钥 hash、receipt、队列及 node 均匹配，当时 age 为 2.887332 秒。另一个 10 秒只读观察共 50 个样本：31 个文件缺失、18 个 age 超过 2 秒，最小 age 1.844 秒、最大 4.271 秒；可见两个 observed_at 相隔 4.117267 秒。该观察没有刷新 ready，也没有用重试覆盖失败结果。

history watcher 随后自行 exit 1，错误链为 `scripts/watch_history_worker.py:36` → `scripts/watch_history_network_witness.py:151` → `ValueError: history_network_observation_too_slow`。当时实现没有分步耗时诊断，无法恢复究竟是 inspect、网络 namespace 读取还是 Docker 调度拖慢该轮。

可证伪假设：

1. readiness 在串行 inspect/exec/inspect 之前设置 observed_at，验证耗时加发布间隔消耗 2 秒窗口；需要同负载下分段计时验证。
2. 某次探测超过 2 秒或失败会删除 ready，造成缺失窗口；50 样本支持缺失现象，仍需原始失败分步耗时定位。
3. schema/key/receipt/worker 漂移；后续字段全匹配，证据降低此假设优先级，但不能替代首样本原始快照。
4. readiness writer 提前退出；其后仍产生成功输出且由授权手动停止，降低此假设优先级；history 慢轮为另一独立失败。

授权收口前做过一次只读公开 `probe_history_worker` 分段计时，不写 ready：总计 1.031 秒，首次 inspect 0.062 秒、容器内 exec 0.922 秒、末次 inspect 0.047 秒，探测通过。此时 history 及其 5 个 reader 已退出，不能据此认定原负载下的唯一根因，也不能用它补足连续 60 秒验收。容器内探测包含 SQLAlchemy/Celery 导入与 PG/current_schema、实际 active_queues 查询。

## 收口与真实缺口

- history watcher 经 finally 清理后，只读核查本轮 worker/四 relay namespace 关联 reader 数为 0。没有擅自删除其他容器。
- parent job `pwsh-a33b66cce2d1485b`、readiness job `pwsh-1e078b20d6624b0d` 按 lead 授权停止并收集 killed 终态；history job `pwsh-b48ade46ab9a40cf` 自行 completed/exit 1。所有相关 jobs 已收集，无 running/stopping job。
- 收口真实 PG 事务执行 `SET TRANSACTION READ ONLY`，current_schema 与本轮 handshake 一致，`managed_commands=0`、`execution_runs=0`，随后 rollback。`gateway-takeover` 和 `issue23-result.json` 均不存在。
- 保留 namespace、worker、四 relay 和失败证据；未重试、未 purge、未改变共享服务、未自行 push/关闭票。
- initial/delta/replay 全表 1055 行、watermark、publication reconcile、放大率和 budget veto 的真实 managed Run 均未执行。#23 真实 L2 仍未完成。

## 执行源码摘要

以下 SHA256 是工作树实际文件字节（包含本机换行），Git blob 用于独立比较仓库内容。合入集成文档 tip 后，四个关键脚本相对执行源码无 diff。

| 文件 | 实际字节 SHA256 | Git blob |
| --- | --- | --- |
| scripts/watch_history_network_witness.py | `18694f4865952dfe1da9031137e85f015a0a09d7033e1fc371990ec62756c11c` | `5a79665ed710c4c1aa971ef35facbfe98d0b9f31` |
| scripts/history_worker_readiness.py | `3590149088697becbbb9a5fd72d7db2f9819fd8c6e747d9aabc4ab42a970d8a8` | `c4f11bc67ae75f1e7b9a7c1ecad661ab7810586e` |
| scripts/watch_history_worker.py | `7c32771734f5f35d54890dcf95b3c51952e4a24dd68fa890b7c84a924bb3b2f5` | `47ac78bd1735c9076f89347c7ada6c7f814a425a` |
| scripts/deploy_history_worker.py | `99f8cf465a303bf11c39612d02c5dfc269cbfb63635e139a75b368a123f8ee80` | `d6f1a48d8d79d81658a966b36b332e2dbff3ef33` |

安全本地结果：`continuous-proof-result.json`、`readiness-one-probe-timing.json`、`failure-readonly-final-audit.json`。没有将环境文件、公钥原文、业务行或凭据写入此提交。
