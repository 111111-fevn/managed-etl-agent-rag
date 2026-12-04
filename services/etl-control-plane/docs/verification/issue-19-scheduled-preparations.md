# Issue #19 scheduled Preparation verification

## Scope

Celery Beat wakes a durable recurring schedule. Each due occurrence creates one new 24-hour Preparation with no inherited approvals. The scheduler does not create an ExecutionRun, ManagedCommand, Outbox, or execution capability; Operator Commit remains the only execution entry point. This schedule accepts a frozen full version as input; it does not claim incremental mode support.

## Automated acceptance

Run scripts/run_issue19_fixture.ps1 against the already-running API container and its real PostgreSQL/Redis services. The fixture creates an isolated PostgreSQL schema and a unique Redis queue, then exercises public HTTP APIs and a real Celery worker/Beat process. It verifies Maker-only schedule creation and CAS, concurrent duplicate ticks produce one trigger and Preparation, a later occurrence has independent empty approvals, no execution rows are created, pause/revision invalidates prior approval, and disabled schedules stop. It restarts Beat and sends duplicate broker wake messages, then verifies occurrence count remains stable.

## Evidence on merged HEAD afc41ea

- scripts/run_issue19_fixture.ps1: passed. Output included real Celery Beat -> Redis -> isolated worker -> two independent pending Preparations and Beat restart and duplicate broker wakes retain occurrence identity.
- The same fixture real PostgreSQL HTTP contract passed: Maker-only/CAS, concurrent duplicate tick creates one Preparation, the next occurrence gets a distinct Preparation with zero inherited approvals, no run/command/outbox, and pause/revision invalidation with disabled schedule stop.
- frontend npm run build passed using Vite 6.3.5; 25 modules transformed.
- python -m compileall -q backend/app/schedules.py backend/app/schedule_runtime.py backend/app/preparations.py backend/app/main.py backend/app/migrations.py scripts/verify_schedules_http.py passed.
- git diff --check passed.

The fixture uses the running L1 managed connector setup for actual resource checks and real PostgreSQL, Redis, Celery Beat, and worker delivery. It is not evidence for L2 or real Doris execution. No credentials/config values are printed.

## 集成准备单回归修复（2026-11-15）

在 e6e092b 上使用集成私有 envfile 和 `--volumes-from etl-agent-api-1` 复现了既有 `verify_preparations_fixtures.py` 首次准备单申请 409：版本冻结事实与当前受管检查不同。该 fixture 直接引用从 public 克隆的历史版本，冻结事实不保证适用于当前受管环境。对比共享工厂提取前后的主体，去除缩进和新增的可选 schedule_trigger 后完全相同；没有放宽或修改冻结事实漂移门禁。

修复仅改变隔离 fixture：保留旧版本计划模板，通过公开 API 对源端与目标端 probe，创建新 Candidate，再冻结新版本后测试准备单。业务代码不变。修复前上述命令稳定复现 409；修复后在相同真实环境连续运行准备单和调度两套脚本均 exit 0。准备单覆盖过期边界、审批与拒绝跨越过期时间、Schema/策略/凭据漂移、普通样本统计不失效及 GET 本地只读；调度覆盖真实 Beat/Redis/worker、重复 tick、独立审批和暂停失效。仅时钟与显式 Schema 错误回复使用测试进程 fixture，不将其作为真实外部故障证据。

最终已合并集成 tip `510eb62`（含 #18 设计工作流），使用 `etl-agent-issue18-test:latest` 再次运行两套脚本，均 exit 0。容器挂载本工作树 backend 到 `/app:ro`、scripts 到 `/tests:ro`，`PYTHONPATH=/app:/tests`，网络为 `etl-agent_default`，凭据安全来自集成 `.runtime/regression.env` 和 `--volumes-from etl-agent-api-1`。未输出 envfile 内容，也未修改原工作区。
