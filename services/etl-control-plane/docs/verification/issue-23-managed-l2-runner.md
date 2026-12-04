# #23 增量真实 L2 Runner（准备态）

## 范围

[scripts/verify_issue23_managed_l2.py](../../scripts/verify_issue23_managed_l2.py) 是 #23 专属的增量验证 runner。它不复用既有演示表或历史 namespace，不修改共享服务配置。资源准备阶段只创建新的网络、MySQL 数据库/表/只读用户和 Doris 自有目标表；未知 DDL 或网络结果保留 intent 和已创建对象，不重试、不删除。

`--provision-parent` 只到 `prepared_waiting_history`，不会启动产品 API、Celery worker 或提交 Run。`run_public` 只有在四份 history proof 文件通过 runtime 校验且真实 worker readiness 有效时才继续。

## 数据与公开流程

离线 fixture 固定覆盖：初始 1000 行；第二次 source 变更 157 行（包含 lower-bound、lookback 外、较新更新、同时间戳主键 tie）；完整目标应为 1055 行。`--self-test` 输出固定摘要和 whole-table SHA，并明确 `real_l2_qualified:false`，不能把离线测试当成真实 L2。

真实流程使用公开 HTTP API：连接/探查、candidate、version、`pipeline.publish` preparation、data/security 双审批、capability、commit、等待 `supervision_passed` 与 history finished、publish、等待 published、全表列比较和 watermark 比较，最后调用同一 intent 的 reconcile，确认不会再次推进 watermark。第三次 replay 使用新 Run，不能把相同 upper 当作同一 publication intent。

## 环境契约与安全

runtime 必须是 `issue23-managed-l2-environment/v1`，显式包含 parent API/PostgreSQL/Redis、source、target、backend route、网络 receipt/witness、engine/ingress 地址。应用环境从私有配置的 `application` 加载。凭据只读入内存，日志和结果不写凭据值；manifest 绑定 runtime、连接器、资源 fingerprint、writer fingerprint、backend identity 和 receipt digest。

history worker 冷启动注入 isolated schema，完成 relay/deployment/receipt/witness 校验后再 arm。`--stage-history-handoff` 在不启动容器时校验三份 handoff：parent manifest SHA、指定 target 唯一资源、worker/queue 标记、receipt SHA、资源绑定、witness receipt、四 relay 固定字段和不可变镜像，并拒绝含密钥字段；仅原子复制三份非秘密文件。它不会创建 allowlist、写 receipt、运行 watcher 或 arm。`--validate-runtime` 和真实 Run 要求 `history-deployment.json`、`history-network-receipt.json`、`history-witness.json`、`relay-attestation.json`，缺任一项 fail closed。

Run 还要求真实 Celery/PG 探针写入的 `history-worker-ready.json` 在 2 秒 TTL 内，并绑定同一 schema、command public key hash、receipt SHA、精确 worker 身份及唯一 `managed_history` 队列；容器执行可用 `--external-gateway`，宿主按隔离约束准备 ingress，worker 不持有 Docker socket。parent manifest 按解析后的规范 JSON 计算 SHA；receipt 绑定原始字节 SHA。

## 已有验证与真实缺口

- runner compile 和 `--self-test` 通过：初始 1000、第二次 157、目标 1055，SHA `8b8dad23c696a43175d03bf80c2977f017576beafc79e2b8eb80085c639cc02d`。
- staging helper 合成绑定可暂存三份文件；manifest 不匹配或 secret 字段拒绝且不复制。这不证明实时 relay 或 witness。
- `--prepare-schema` 通过真实 PostgreSQL：两次同一 isolated schema，公钥持久化，带 search_path 的 `current_schema()` 正确，`managed_commands`/`execution_runs` 为 0。先写 creation intent，未知结果拒绝重新创建。
- 历史 namespace 的 create/attest、arm 和 readiness 曾真实通过，但后续 watcher 遇到 `history_network_observation_too_slow` 并 fail closed；没有提交产品 Run，不构成 L2。之后共享 Docker/服务故障及清理已经由主代理处理，旧 witness/ready 不能用于新现场。完整增量 managed L2 仍需重新验证。

本日最新全新 namespace 的 create/attest 已通过，但连续 60 秒 strict 门禁失败，随后 history watcher 慢轮退出；收口真实 PG commands/runs 均为 0。详见[本轮连续门禁失败证据](issue-23-fresh-watch-failure-20261115.md)。该结果不构成真实 L2。

## 冷启动静态分发（2026-11-15）

私有配置仍由显式 baseline 和主 API 的五项应用设置安全加载；baseline 不再提供待执行 Python 脚本。parent isolation、identity 验证和 ingress 固定加载当前工作树脚本。冷启动必须传 `--distribution-dir`，不依赖已删除的旧 probe 容器。

离线预检：

```powershell
python scripts/verify_real_network_isolation.py --validate-distribution --distribution-dir "<approved-seatunnel-static-directory>"
```

只读取 bin/lib/starter/plugins/connectors 与 13 份允许配置，拒绝链接、缺失 launcher/config 和固定 JDBC/Doris connector、MySQL driver 摘要不符。完整静态文件列表及 SHA256 形成 tree digest；复制到新 runtime 后再核对源与副本，并保存 `distribution-snapshot.json`。logs、临时任务和 checkpoint 不复制。HTTP connector 从 baseline 显式历史 artifact 读取，按固定 SHA256 独立核验。目录 digest 是现场快照，不证明完整 Apache tar 来源；保留下载包只有 10,887,168 字节，SHA512 不匹配且解读遇到 EOF，未使用或重新解压。实际引擎自报版本/commit 与 connector 门禁保留。

真实保留目录测试 5 项通过：公开 CLI 验证目录缺失、合法目录、driver 被替换、必要配置缺失；公开 stage 接口验证合法空 `plugins` 必需目录仍被复制，且副本能通过相同 CLI 校验。后者先复现 `distribution_directory_incomplete` 红灯，再通过显式创建全部必需目录修复。测试子进程 PATH 为空，无 Docker 可用，不把离线校验视为实时网络、history 或 L2。旧 #13–17 诊断调用不传该参数时保持原 probe 行为。

## 运行顺序（凭据不输出）

```powershell
python scripts/verify_issue23_managed_l2.py --self-test
python scripts/verify_issue23_managed_l2.py --provision-parent --baseline "<baseline-private-config>" --backend "<integration-backend>" --distribution-dir "<approved-seatunnel-static-directory>"
python scripts/verify_issue23_managed_l2.py --prepare-schema --runtime "<runtime>"
# 等待 history worker 冷启动并写入真实绑定的 ready；持续 watcher 不得中断或放宽 TTL。
python scripts/verify_issue23_managed_l2.py --validate-runtime --runtime "<runtime>"
python scripts/verify_issue23_managed_l2.py --stage-history-handoff --parent-runtime "<parent-runtime>" --history-handoff "<history-handoff>" --resource-id "<target_resource_id>" --destination "<private-worker-handoff>"
python scripts/verify_issue23_managed_l2.py --runtime "<runtime>"
```

最后一条仅在 lead 确认 history queue、四 relay/witness 和最终 #23 backend 已集成后执行。失败写入 runtime 私有结果/错误文件，未知物理状态保留现场，不能盲目重跑。
