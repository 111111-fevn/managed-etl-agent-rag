# PostgreSQL 基础设施验证

验证日期：2026-11-13（Asia/Shanghai）。在 `impl/infra` worktree 真实构建并启动；原复用目录未参与构建或运行。配置说明见[本项目 PostgreSQL 环境](../postgres.md)。

## 精确版本和发布可用性

| 输入 | 实际来源与锁定 |
| --- | --- |
| PostgreSQL | 官方 Debian bookworm `linux/amd64`，17.11，Debian `17.11-1.pgdg12+2`；OCI manifest SHA256 `73bedc9eaa0121b92b9b26bb52e5141b3f6f37479c7ef913c0160455763ca80a` |
| pgvector | [v0.8.6 commit](https://github.com/pgvector/pgvector/tree/8ee86c96f0fd72390f890aa8a336fda6d3ab4c6c)，tar SHA256 `d076a3098010905fd60256649327809651f6288327db6413f0938305f62ea299`；从源码编译 |
| pg_search | [v0.26.4 官方发布](https://github.com/paradedb/paradedb/releases/tag/v0.26.4)，2026-10-29 发布，tag 解引用 commit `727a888fd2801f013d765b1936c6e8eb3a3edf15`；bookworm PG17 amd64 deb SHA256 `b53f5cf32ed36680c1a6f7911a3027433c27db96871f046da1329a68141abd67` |

GitHub release API 对 pg_search v0.26.4 返回 HTTP 200，发布产物实际下载成功，不存在本次版本不可用的问题。pgvector 的 release API 返回 404，但 git ref v0.8.6 返回 200 且 tar 实际可下载；没有把缺少 GitHub Release 当成缺少版本。pg_search deb 文件名带 `0.26.4-1PARADEDB`，实际包元数据 `Version=0.26.4`，构建断言检查后者。

最终构建通过源 tar/deb SHA256 检查和共享库 `ldd` 检查。首次部署镜像标识为 `sha256:f014cc6892552b280a8ad60dc3cd55a14e49144fe257b18babb50fdf85188a0e`，标签为 `knowledge-platform-postgres:17.11-vector0.8.6-search0.26.4`。构建工具包来自 apt，不把该镜像标识承诺为跨时间逐字节可复现。

## 部署与隔离

实际执行：

```powershell
docker compose --env-file '<主工作区>/.implementation/database.env' -f infra/postgres/compose.yaml config --quiet
docker compose --env-file '<主工作区>/.implementation/database.env' -f infra/postgres/compose.yaml up -d --no-build --wait
```

结果：`knowledge-platform-postgres Healthy`。仅发布 `127.0.0.1:55432` 至容器 `5432`；数据挂载为新建 Docker volume `knowledge-platform-postgres-data`，目标 `/var/lib/postgresql/data`，新建网络 `knowledge-platform_default`。内存上限 768 MiB、CPU 上限 1、共享内存 256 MiB；冒烟后单次 `docker stats` 观测约 43.84 MiB / 768 MiB（非容量测试）。

随机本地开发凭据只写主工作区忽略的 `.implementation/database.env`，包含正式库连接和 `TEST_DATABASE_URL`，未提交或在输出中打印密码。`git -C <主工作区> check-ignore .implementation/database.env` 实际返回该文件路径。构建缓存也被 Git 忽略。数据库是 `knowledge_platform` 和独立的 `knowledge_test`，账户均为 `knowledge_platform`。容器通过 `host.docker.internal:55432` 使用初始化密码完成 TCP 认证，返回正式库/当前用户和容器端口 5432，验证宿主发布端口实际可达。

现有 `etl-connectors-postgres:17.11-126f44c116f1` 镜像是 Alpine/musl，官方 pg_search bookworm 产物需要 glibc，因此选用独立官方 Debian PG 镜像。没有对任何 ETL 容器执行更新、重启、停止、删除或卷写入，也没有修改其它项目。

开始与结束只读核对发现：`etl-connector-doris`、`etl-connector-mysql`、`etl-connector-postgres`、`etl-agent-postgres-1`、`etl-agent-redis-1` 的容器 ID、StartedAt、RestartCount 全部一致。另两个 ETL 实例观察到外部重建，不能声称所有 ETL 的观测值未变化：

| 实例 | 起始 ID / StartedAt UTC | 结束 ID / StartedAt UTC |
| --- | --- | --- |
| etl-agent-web-1 | `18c783ee33d9` / `2026-11-13T11:24:58.285286899Z` | `a0d8b749c311` / `2026-11-13T12:05:42.067375852Z` |
| etl-agent-api-1 | `5d4c6f72fa22` / `2026-11-13T11:28:41.052371238Z` | `e76bd1ea7648` / `2026-11-13T12:10:13.772579207Z` |

上述变化已通知父代理；本任务所有 Docker 变更命令仅针对本项目镜像、网络、卷、容器及匿名一次性基础镜像检查容器，未操作这两个 ETL 实例。各 ETL 的 RestartCount 观测均为 0。

## 扩展与真实查询

运行[验证 SQL](../../infra/postgres/verify.sql)：

```powershell
docker exec knowledge-platform-postgres psql -X -U knowledge_platform -d knowledge_platform -v ON_ERROR_STOP=1 -f /opt/knowledge-platform/verify.sql
```

实际输出：

```text
PostgreSQL 17.11 (Debian 17.11-1.pgdg12+2) on x86_64-pc-linux-gnu
server_version_num = 170011
shared_preload_libraries = pg_search
pg_search | 0.26.4
vector    | 0.8.6

CREATE INDEX   -- HNSW
CREATE INDEX   -- BM25
id | distance
1  | 0
2  | 0.28284270931360533

id | body                        | score
1  | knowledge platform search   | 0.47000363
2  | knowledge database handbook | 0.47000363

version/vector/BM25 assertions passed; smoke fixtures rolled back
```

查询使用 `embedding <-> '[1,0,0]'::vector` 和 `body @@@ 'knowledge'`、`paradedb.score(id)`。两个结果 ID 数组均断言 `[1,2]`，不匹配或版本不符即失败退出。测试表和索引位于事务内 `infra_smoke` schema，末尾 ROLLBACK；后续 `to_regnamespace('infra_smoke') IS NULL` 返回 `t`。三个样本仅证明索引创建和基本算子/打分可用，不证明生产 HNSW 查询计划、中文召回质量或负载能力。

另查 `knowledge_test`：`pg_search=0.26.4`、`vector=0.8.6`。`SELECT * FROM paradedb.version_info()` 返回 `version=0.26.4, build_mode=release`。探测 `paradedb.version()` 返回 `function paradedb.version() does not exist`；通过目录查询发现该版本支持的函数名为 `version_info()`，随后成功。

实际出现两条非失败警告：`key_field is deprecated as of 0.26.0 and is a no-op; it no longer needs to be provided`；以及 `Aggregate Scan not used: unsupported aggregate function: array_agg`（验证断言聚合使用普通 PG 执行，BM25 查询结果仍正确）。为保留实际复用调用兼容性，冒烟记录保留警告，未假称运行无警告。

## 网络故障与已完成回退

- Docker Hub 直连超时；Docker daemon 拉取 ECR token 遇 EOF；镜像代理 blob 遇 EOF。使用 Windows 宿主 curl 拉取 ECR 官方 OCI manifest/config/layers，逐项验证 SHA256，通过[导入脚本](../../infra/postgres/import-base.ps1) 打包 OCI 并 `docker load`，未替换镜像字节。
- Windows curl 初遇 `CRYPT_E_REVOCATION_OFFLINE (0x80092013)`；使用 `--ssl-revoke-best-effort` 保留证书校验并允许撤销检查服务离线。未使用 `--insecure`。
- OCI 本地导入后 Docker/containerd 保留非规范镜像名，构建误触发外部拉取 403；显式建立 `docker.io/library/knowledge-platform-postgres-base:17.11-bookworm` 标签后解决。
- Debian HTTP 软件源反复 `502 Bad Gateway`；切换阿里云 Debian 签名镜像，保留 PGDG 获取精确 17.11 开发包。避免 apt 安装 server-dev 的传递 LLVM 依赖，改为提取 headers/PGXS 并以 `with_llvm=no` 编译 pgvector。
- 容器 curl 对 GitHub/codeload 间歇失败：`curl: (35) OpenSSL SSL_connect: SSL_ERROR_SYSCALL`。宿主先前已下载相同版本产物，放入忽略的构建缓存；Dockerfile 只读挂载、重新验证固定 SHA256/元数据，完成构建。默认仍支持原始 URL 下载，任何校验失败都会停止。

父代理另行在该最终严格环境完成应用 migrate/bootstrap/login 和带 `settings:read` 的健康调用，并报告 `retrieval_ready=true` 和三个精确版本；该集成记录由父代理维护，本记录的独立验收范围为上述数据库和查询验证。
