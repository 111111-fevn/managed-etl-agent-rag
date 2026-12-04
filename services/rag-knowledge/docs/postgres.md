# 本项目 PostgreSQL 开发环境

本项目独立运行 PostgreSQL **17.11**、pgvector **0.8.6**、pg_search **0.26.4**，与复用模块的严格运行时检查一致。镜像、初始化 SQL、冒烟 SQL 均在本仓库；运行时不访问复用源目录。

## 隔离和资源

| 项目 | 固定值 |
| --- | --- |
| Compose project | `knowledge-platform` |
| 容器 / 镜像 | `knowledge-platform-postgres` / `knowledge-platform-postgres:17.11-vector0.8.6-search0.26.4` |
| TCP | `127.0.0.1:55432` → 容器 `5432` |
| 数据卷 | `knowledge-platform-postgres-data` |
| 内存 / CPU | 768 MiB / 1 CPU |
| PG 内存 | shared_buffers 128 MiB、work_mem 8 MiB、maintenance_work_mem 64 MiB；最多 50 个连接 |

Compose 创建本项目专用网络。没有使用现有 ETL 容器、卷、网络或凭据。只对本文件指定的 Compose project 操作，不运行全局清理。

此配置面向本地开发：`POSTGRES_USER` 是初始化超级用户，业务运行账户的最小权限应由后续部署独立配置。768 MiB 是开发资源上限，不是生产容量保证。

## 版本与构建输入

[Dockerfile](../infra/postgres/Dockerfile) 默认从 AWS ECR 的 Docker 官方 PostgreSQL 镜像镜像站读取不可变 `linux/amd64` manifest：

```text
public.ecr.aws/docker/library/postgres:17.11-bookworm@sha256:73bedc9eaa0121b92b9b26bb52e5141b3f6f37479c7ef913c0160455763ca80a
```

pgvector 从 [v0.8.6 的 commit](https://github.com/pgvector/pgvector/tree/8ee86c96f0fd72390f890aa8a336fda6d3ab4c6c) 构建，源码 tar SHA256 为 `d076a3098010905fd60256649327809651f6288327db6413f0938305f62ea299`。编译清空 `OPTFLAGS`，避免依赖构建机的 `-march=native`。

pg_search 使用 [v0.26.4 官方发布](https://github.com/paradedb/paradedb/releases/tag/v0.26.4) 的 `postgresql-17-pg-search_0.26.4-1PARADEDB-bookworm_amd64.deb`，SHA256 为 `b53f5cf32ed36680c1a6f7911a3027433c27db96871f046da1329a68141abd67`，tag 解引用至 `727a888fd2801f013d765b1936c6e8eb3a3edf15`。提取扩展文件，不通过该包升级 PostgreSQL。构建和 SQL 都检查精确版本；下载失败即失败，不替换成其它版本。

构建需访问 ECR、Debian/PGDG 软件源、GitHub/codeload。Debian 源通过阿里云镜像读取并保留 apt 签名校验，PGDG 精确版本开发包只提取 headers/PGXS，禁用 LLVM bitcode，避免引入编译器大依赖。基础镜像和扩展字节有 digest/checksum 锁；编译工具的间接系统包来自 apt，故这里承诺可复现版本与功能，不宣称镜像逐字节可重复。

## 本地凭据

本次部署的凭据位于主工作区的 `.implementation/database.env`。该目录被 Git 忽略；不要提交、粘贴到报告、运行会打印完整环境的 `docker compose config` / `docker inspect`。文件包含 `POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD`、`PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER`、`PGPASSWORD`、`DATABASE_URL`、`DATABASE_DSN` 和 `TEST_DATABASE_URL`。应用可使用正式库的两个 URI，或采用标准 `PG*` 变量；`TEST_DATABASE_URL` 指向同容器的独立 `knowledge_test` 数据库。两个数据库均安装指定版本扩展。

新机器可在 PowerShell 7 生成一次随机凭据（已有文件时拒绝覆盖）：

```powershell
$repo = (Get-Location).Path # 在目标项目主工作区执行
$envFile = Join-Path $repo '.implementation/database.env'
New-Item -ItemType Directory -Force (Split-Path $envFile) | Out-Null
if (Test-Path $envFile) { throw '凭据文件已存在，保留原文件' }
$dbPassword = [Convert]::ToHexString([System.Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
@(
  'POSTGRES_DB=knowledge_platform', 'POSTGRES_USER=knowledge_platform',
  "POSTGRES_PASSWORD=$dbPassword", 'PGHOST=127.0.0.1', 'PGPORT=55432',
  'PGDATABASE=knowledge_platform', 'PGUSER=knowledge_platform', "PGPASSWORD=$dbPassword",
  "DATABASE_URL=postgresql://knowledge_platform:${dbPassword}@127.0.0.1:55432/knowledge_platform",
  "DATABASE_DSN=postgresql://knowledge_platform:${dbPassword}@127.0.0.1:55432/knowledge_platform",
  "TEST_DATABASE_URL=postgresql://knowledge_platform:${dbPassword}@127.0.0.1:55432/knowledge_test"
) | Set-Content $envFile -Encoding utf8NoBOM
```

这些变量仅在新数据卷初始化时创建用户和数据库；更改文件不会自动更改已有数据库密码。连接应用前在进程内读取文件，不把秘密拼进命令行或输出。

## 构建、启动和验证

从任意目录指定本项目路径，不依赖源项目。以下 `$repo` 指含本提交的 checkout；worktree 中的凭据可指向主工作区：

```powershell
$repo = '<rag-project-root>'
$envFile = Join-Path $repo '.implementation/database.env'
$compose = Join-Path $repo 'infra/postgres/compose.yaml'
docker compose --env-file $envFile -f $compose config --quiet
docker compose --env-file $envFile -f $compose build
docker compose --env-file $envFile -f $compose up -d --wait

docker exec knowledge-platform-postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /opt/knowledge-platform/verify.sql'
```

若 Docker daemon 无法访问 registry，而 Windows 宿主可访问 ECR，可用[宿主导入脚本](../infra/postgres/import-base.ps1) 下载并逐层核对官方 OCI digest，再构建：

```powershell
& (Join-Path $repo 'infra/postgres/import-base.ps1')
docker build --build-arg POSTGRES_BASE=knowledge-platform-postgres-base:17.11-bookworm `
  -t knowledge-platform-postgres:17.11-vector0.8.6-search0.26.4 `
  (Join-Path $repo 'infra/postgres')
docker compose --env-file $envFile -f $compose up -d --no-build --wait
```

缓存保存在目标项目忽略的 `.implementation` 目录。脚本保留 TLS 证书验证；Windows curl 的 `--ssl-revoke-best-effort` 只允许撤销检查服务离线时继续，manifest/config/layers 仍逐项检查 SHA256。该回退不更换基础镜像内容。

若构建容器访问 GitHub TLS 失败，可先在宿主下载两个扩展产物到忽略的构建缓存，再运行同一个 build。Dockerfile 通过只读 BuildKit mount 取缓存，缺缓存时自动访问原始 URL；两条路径均执行相同 SHA256 和版本断言：

```powershell
$extensionCache = Join-Path $repo 'infra/postgres/.implementation'
New-Item -ItemType Directory -Force $extensionCache | Out-Null
curl.exe --ssl-revoke-best-effort -fL --retry 3 `
  'https://codeload.github.com/pgvector/pgvector/tar.gz/8ee86c96f0fd72390f890aa8a336fda6d3ab4c6c' `
  -o (Join-Path $extensionCache 'pgvector-0.8.6.tar.gz')
if ($LASTEXITCODE -ne 0) { throw 'pgvector 下载失败' }
curl.exe --ssl-revoke-best-effort -fL --retry 3 `
  'https://github.com/paradedb/paradedb/releases/download/v0.26.4/postgresql-17-pg-search_0.26.4-1PARADEDB-bookworm_amd64.deb' `
  -o (Join-Path $extensionCache 'pg_search-0.26.4.deb')
if ($LASTEXITCODE -ne 0) { throw 'pg_search 下载失败' }
```

发布文件名带 `1PARADEDB`，实际 deb `Version` 字段为 `0.26.4`；构建检查实际元数据。

[初始化 SQL](../infra/postgres/initdb/010-extensions.sql) 只在空卷上执行，创建指定版本扩展。[测试库初始化脚本](../infra/postgres/initdb/020-test-database.sh) 创建 `knowledge_test` 并安装同版本扩展。已有卷若缺扩展，应先检查版本，再显式执行该 SQL；不能把 `up` 健康等同于扩展已安装。

[验证 SQL](../infra/postgres/verify.sql) 检查 `server_version_num=170011` 和两个 `extversion`，创建事务内的 `infra_smoke` 测试表、HNSW 与 BM25 索引，真正执行向量距离及带分数的 BM25 查询，并断言结果 ID 为 `[1,2]`。最后回滚夹具。已有同名 schema 时会失败，避免覆盖别人的数据。本验证不替代业务迁移、中文分词召回或权限集成验收。

## 停启、备份和保留数据

```powershell
docker compose --env-file $envFile -f $compose stop
docker compose --env-file $envFile -f $compose start --wait
```

`down` 默认保留本项目数据卷；不要加 `--volumes`，也不要用 `docker system prune`。备份可在容器内运行 `pg_dump -Fc` 到明确的临时文件，再 `docker cp` 到本项目备份目录，避免 Windows 文本重定向破坏二进制。恢复须先选定专用数据库，使用 `pg_restore --exit-on-error`；备份不包含本地凭据文件，应分别保管。

实际版本、查询结果、网络故障和隔离核对见[部署验证记录](verification/postgres.md)。
