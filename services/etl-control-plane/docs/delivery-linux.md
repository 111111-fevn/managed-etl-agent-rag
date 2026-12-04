# Linux 完整交付与运维（#29）

入口是仓库根目录 `compose.delivery.yaml`，独立 Compose project 固定为 `etl-delivery`，默认 Web/API 为本机 `18080/18000`，不复用现有 `etl-agent` 容器或数据库。目标 Linux x86_64、Docker Engine 27+、Compose v2.24+、Python 3.11+。建议至少 8 核、16 GiB 内存、40 GiB 可用磁盘；这是部署预算，尚未测得本交付启动峰值。Doris 宿主机先设 `sudo sysctl -w vm.max_map_count=2000000`，并持久化到系统配置。子网 `172.31.29.0/24` 须空闲。

## 固定版本

| 组件 | 交付版本 |
| --- | --- |
| Vue / Vite / Node / Nginx | 3.5.16 / 6.3.5 / 22.16.0 / 1.28.0（已有前端 Dockerfile 与 lock） |
| Python / FastAPI / LangGraph / Celery | 3.12.11 / 0.115.12 / 0.6.7 / 5.6.2（已有后端 requirements） |
| PostgreSQL / Redis | 17.6 / 7.4.5，命名卷持久化 |
| SeaTunnel Zeta | 2.3.12 `aa70e2d`，发行包 SHA512 校验，Temurin 17.0.15+6；JDBC/Doris/HTTP/LocalFile 连接器 2.3.12、PostgreSQL driver 42.7.7 与 MySQL driver 8.0.33 校验摘要 |
| MySQL | 8.0.46 |
| Doris | FE/BE 3.0.8，Compose 固定镜像 digest；须实查运行时版本与契约 `3.0.8-rc01 / 09b0cc49…` 一致后才可进入真实执行 |
| Vault（可选） | 1.18.3，文件存储、非 dev 模式 |

SeaTunnel 官方 2.3.12 镜像默认 Java 8，与本仓库 Java 17 契约不同，因此这里从校验过的发行包构建 Java 17 镜像。首次构建需要访问 Apache Archive 与 Maven Central。CSV 暂存文件由 Worker 写入 `.runtime/real/csv`，SeaTunnel 以 `/run/identity/real/csv` 只读挂载读取；部署资源的 `engine_execution_root` 必须与挂载路径一致。基础镜像版本固定；需要完全离线复现时，运维应归档实际 `docker image inspect` digest 和构建产物。

## 初始化与启动

在新 checkout / 独立交付目录运行，初始化会复用该目录已有 `.env` 密钥和资源策略。不要复制其他部署的 `.runtime`。

```bash
python3 scripts/delivery.py init
# init 首次构建 API，使用其 cryptography 从私钥导出 worker 公钥；不输出密钥
# 在 .env 填入实际模型配置；未配置时设计功能不得声称模型成功
python3 scripts/delivery.py up
python3 scripts/delivery.py bootstrap
python3 scripts/delivery.py health
```

打开 `http://127.0.0.1:18080`。独立账号凭据在私有 `.runtime/bootstrap-demo.json`，租户 `demo`。密码分别交付给申请人、两类审批人、操作员和审计员，不共享审批账号。对远程访问通过反向代理提供 TLS 并设 `COOKIE_SECURE=true`。不把 `.env`、Vault token、凭据文件、包含明文输入的任务文件纳入报告。

`health` 检查控制库/Redis 的实际版本与连通性、MySQL 数据数目、SeaTunnel `/overview` 和两个 Celery worker 的 ping。`up --wait` 使用 FE/BE 的各自健康检查；健康状态不证明业务查询、审批、质量与发布成功。Beat、publisher 可用 `docker compose -p etl-delivery -f compose.delivery.yaml logs --tail=50 beat publisher` 检查。

## 数据、复位与保留

MySQL 首次空卷初始化生成固定的 100 个用户、1000 条订单，50 条金额为负（5%）。更新金额比例不会删除运行与证据：

```bash
python3 scripts/delivery.py seed --invalid-percent 5
python3 scripts/delivery.py seed --invalid-percent 30
```

两种 seed 都保持 1000 条订单、100 个用户；测试计划须显式声明负金额规则以及 `20%` 中止阈值。30% 输入只证明输入数据准备好了，不证明监督中止或清理完成。Doris 初始化后需按资源策略创建业务库、单副本表和最低权限凭据；后台不内置 root 密码。连接资源白名单默认空，添加真实资源与授权后才可探测。

`docker compose -p etl-delivery -f compose.delivery.yaml down` 保留命名卷。完整演示数据复位是明确的破坏性操作，只作用于交付 project 的卷：

```bash
python3 scripts/delivery.py reset --confirm etl-delivery
python3 scripts/delivery.py up
python3 scripts/delivery.py bootstrap
python3 scripts/delivery.py seed --invalid-percent 5
```

复位删除控制库、Redis、MySQL、Doris、引擎日志与可选 Vault 卷；先归档所需证据。保留 `.env` 和 `.runtime` 文件便于使用原凭据；旧证据只作历史，不可作为复位后的运行证据。快照回滚必须走准备/独立审批和现有受管发布接口，不能用 reset 代替。备份要同时保留控制库、Doris 数据、密钥与证据校验材料，单独备份数据库无法恢复已加密凭据。

## 真实执行与验收边界

Compose 提供真实 Zeta/MySQL/Doris 进程和控制面 worker/publisher/beat/schedule-worker，数据网与控制网分开。它仍须接入现有 `scripts/real_l2_runner.py`、`scripts/verify_real_network_isolation.py` 的受管隔离网络、ingress、实时观察器与资源 manifest。默认没有网络收据，真实执行门禁保持拒绝；普通数据网不能替代观察器证明。不得手工伪造收据或将本文件的版本表当成实测结果。

已有 `docs/verification` 证据只描述其各自提交和环境。#29 必须在 #24–#28 集成后记录本次版本、资源、时间、输入、角色、run/command/job/snapshot/evidence 标识及实际断言；L0（规则/接口）、L1（模拟协议）、L2（真实引擎与库）分开。本票独立阶段未运行新完整 Compose、1000/100 联合搬运、30% 中止清理或两批回滚重放，均应记为 **未运行**。

## 可选 Vault

```bash
docker compose -p etl-delivery -f compose.delivery.yaml --profile vault up -d vault
docker compose -p etl-delivery -f compose.delivery.yaml exec vault vault operator init
# 按组织流程保存 recovery/unseal 材料并解封；不要写入验收日志
```

该 profile 使用隔离控制网内 HTTP（TLS 由运维配置）；选它时 `.env` 设置 `SECRET_PROFILE=vault`、`VAULT_ADDR=http://vault:8200`、`VAULT_ALLOW_INSECURE_HTTP=true`、`VAULT_TOKEN_FILE=/run/vault/token`，将限权 token 存入私有 `.runtime/vault/token`，按 `docs/verification/issues-21-vault-profile.md` 配置 KV 与最小策略。默认 encrypted profile 不需要 Vault。Vault 数据卷被 reset 清除后须重新初始化/解封；保留的旧 token 文件不能恢复已删除的 Vault 数据。
