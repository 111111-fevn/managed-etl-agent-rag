# #20 发布恢复实施与验证

## 实现与接线

核心提交 f2a35e58c74f974b5dc584438a39a4bb088325fd：持久 PublicationObservation、当前 Operator 的原意图核对 API、运行详情中的观测历史、中文核对入口。POST /api/tenants/{tenant_id}/projects/{project_id}/runs/{run_id}/publication/reconcile 接受 intent_id 与 idempotency_key，返回原记录；同一运行、原意图、当前职责及项目范围始终重新核验。prepared 阶段不能使用恢复入口。

恢复只读核对原正式表和原 shadow 身份，不能重新发送交换 SQL。精确交换后身份才能在同一个 PostgreSQL 事务内确认 intent、PublishedSnapshot、ExecutionRun、证据并释放 TargetOwnership；交换前身份、观测失败或不匹配继续隔离。确认快照保留旧表至少七天。页面响应未知时保留原运行、原意图、原幂等键，切换运行不能把请求重绑到另一对象。

PublicationObservation 在已存在的 Base.metadata.create_all 迁移入口注册，无需修改 main.py、models.py 或 migrations.py。#23 可在 PublicationService.reconcile 的确认事务中接入增量水位提交；这里不提前声明该功能已实现。

## 真实故障矩阵

验证源码：scripts/verify_issue20_real_recovery.py；机器证据：issue-20-real-recovery.json。2026-11-15 在已运行的 Doris 与 PostgreSQL 上执行，合并集成分支 b90964dc8361587aac9d03269c273a243ff1a178 后通过。完工前再合并 f518298ade1633749495094e827d7eae723c4119；这一步仅更新 #18/#19 验证脚本和文档，没有改变发布生产代码、恢复矩阵脚本或其依赖。

| 故障 | 真实注入及物理结果 | 公开恢复和持久结果 |
| --- | --- | --- |
| 交换前失败 | MySQL 协议代理收到 ALTER 后、转发前关闭连接；正式表和 shadow 仍是原 partition IDs | 四个独立进程请求后 intent=unknown、before_state_observed_no_replay；snapshot=0，所有权与隔离保留，无交换重放 |
| 交换响应丢失 | 代理将 ALTER 发给真实 Doris，收到真实 OK 包后丢弃响应；对象 marker 和 partition IDs 已交换 | 公开核对确认 published；snapshot=1，旧表至少保留七天，所有权释放；重复/并发/新进程请求不再写 Doris |
| PostgreSQL 确认 COMMIT 失败 | 实际交换成功；仅对该 intent 的 published_snapshots INSERT 触发 DEFERRABLE INITIALLY DEFERRED 外键故障 | 首次确认事务整体回滚：intent=dispatching、run=publication_pending、snapshot=0、所有权保留、观测仍为 accepted；移除故障后新进程只读核对成功并只生成一个快照 |

COMMIT 注入器先独立证明 INSERT 在事务内成功、提交抛出真实 SQLSTATE 23503、业务行全部回滚。非事务 sequence 分别记录探针和快照触发共两次，证明公开 API 确认路径确实抵达快照 INSERT；不使用 ORM 回调假造提交失败。

每场景四个新 OS 进程：首次、同键重试、两路并发新键，共 12 个进程。每个进程构造公开 ASGI POST 核对与正常 GET 运行路由，后台执行真实服务，然后比较公开结果、PG 持久事实与 Doris 实际身份。代理计数为 ALTER 收到 3、实际转发 2、成功 OK 丢弃 1、恢复写入 0。同时断言正式结果数据和旧表数据，身份比较包含集群/库/表、marker、partition IDs、schema 与 schema_sha256。项目证据链每个成功 intent 只有一次 publication.confirmed。

## 已执行回归

- scripts/verify_issue20_real_recovery.py：三场景真实 Doris/PG 故障矩阵通过；12 个独立进程；公开重复及并发恢复、真实 COMMIT 回滚通过。
- scripts/verify_real_publication_fixtures.py：16 项 PostgreSQL 签名 P1 与公开恢复契约回归通过。此脚本的外部 Doris、网络和引擎是替身，仅作为控制面回归证据。
- frontend/src/RunsPanel.test.mjs：两项真实 SFC 渲染测试通过，覆盖中文物理依据/观测展示、丢响应保留键、跨运行拒绝重绑、职责撤销、prepared 禁用与非 Operator 隐藏入口。
- node --test src/*.test.mjs：7 项前端行为测试通过；npm run build 通过。
- git diff --check 通过。

## 复现与验证边界

在项目的 API Python 运行环境中，用 DATABASE_URL 指向专用测试 PostgreSQL，PYTHONPATH 包含 backend 与 scripts；ISSUE20_DORIS_CONFIG 指向只读私有 Doris 测量配置。可选 ISSUE20_DORIS_HOST、ISSUE20_DORIS_PORT、ISSUE20_DORIS_DATABASE、ISSUE20_DORIS_CLUSTER 指定实际目标。执行 python scripts/verify_issue20_real_recovery.py；单独证明提交注入器可加 --probe-commit。不要输出配置或环境变量值。此次以镜像 etl-agent-aliyun-api:3.22.2、网络 etl-agent_default，挂载本工作树代码和私有配置运行，未修改运行中 API 容器代码。

本矩阵种入历史 dispatching intent，以验证 #20 的恢复边界。历史审批/完整引擎运行没有在该矩阵重演，原部署适配器工厂与认证传输是明确测试接缝，真实 DorisObjects 的观测/交换、协议故障和 PostgreSQL 事务并非 mock。公开请求通过 ASGI 传输进入实际路由；没有另起 HTTP 服务或终止整个托管 worker。因此 real_l2_qualified=false，不作为完整托管 Run L2 或 #13–17 前置票验收，也不代替独立的网络/凭据/授权生产资格检查。

仅创建随机自有 PostgreSQL schema、issue20_UUID 正式表及由本运行导出的 shadow。PG schema 在验证结束后删除；所有 Doris 正式/旧表均保留，清单及完整身份在 JSON 证据中，无 DROP 或原资源修改。私有配置仅在内存安全加载，报告不含凭据。

早期验证脚本错误已经定位修复：命令 UUID 与 marker 曾不是同一来源，改为先持久唯一 command/run 再创建对象；COMMIT 故障改为独立证明过的数据库约束；审计事件按项目链计数，避免把租户与项目投影重复计入。失败轮次不作为通过证据。
