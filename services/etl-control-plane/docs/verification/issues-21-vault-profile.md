# #21：可选 Vault KVv2 凭据 Profile

本票保留默认的 `encrypted` Profile，并增加可选的 `vault` Vault KVv2 Profile。两个 Profile 共用 `SecretProvider.seal(reference, plaintext)` / `open(reference)` 接口，因此连接登记、只读探查、双人审批轮转、事务 CAS、撤销和幂等重放不改变公共 API 合同。连接列表和控制台只显示 Profile 名称，不返回 Vault 地址、路径、版本、令牌或明文。

## Profile 配置

默认部署使用 AES-GCM：

- `SECRET_PROFILE` 省略或设置为 `encrypted`。
- `SECRET_MASTER_KEY` 必须由部署环境注入，为 Base64 编码的 32 字节密钥。
- 缺少或格式错误的主密钥会阻止 API、Celery worker 和 Outbox publisher 启动；服务不会生成临时密钥或回退到另一 Profile。Vault 模式按自己的配置合同启动，不要求默认加密主密钥。

Vault 部署设置 `SECRET_PROFILE=vault`，并注入：

- `VAULT_ADDR`：服务根地址，不允许账号、查询串、片段或任意路径。
- `VAULT_TOKEN_FILE`（优先）或 `VAULT_TOKEN`：每次请求读取；令牌不写入数据库、日志或证据。
- 可选 `VAULT_KV_MOUNT`（默认 `secret`）、`VAULT_KV_PREFIX`（默认 `etl-agent`）、`VAULT_CACERT` 和 `VAULT_TIMEOUT_SECONDS`。
- 非回环 HTTP 默认拒绝；隔离测试必须显式设置 `VAULT_ALLOW_INSECURE_HTTP=true`，生产环境使用 TLS。
- Compose 的 API、L1 API/worker/publisher 均传递同一 Profile 和 Vault 参数，并将宿主 `.runtime/vault` 只读挂载至 `/run/vault`。令牌文件可配置为 `/run/vault/token`，CA 可配置为 `/run/vault/ca.pem`；文件由部署者管理，轮换时替换文件且保持容器用户可读。不要将整个身份目录挂载给 worker/publisher。

Vault KVv2 使用每个 SecretReference 的 scoped context 哈希作为相对路径，以 `cas=0` 创建不可覆盖的新版本，并把返回版本固定写入引用 locator。读取时同时校验 locator、context 和 Vault 返回版本；网络不可用、ACL 拒绝、版本删除、格式错误或 Profile 不匹配均 fail closed，不回退到 AES-GCM 或其他凭据。

所有 API、执行运行时、清理、发布、终止和轮转路径都通过同一部署选择的 `SecretProvider` facade。既有 `SecretReference` 的 nonce/ciphertext 字段继续承载默认密文或显式 Vault locator，不需要迁移；Vault locator 不包含明文。

## 历史真实验收（保留执行记录）

下述旧 runner 曾复用已运行 API 的环境与身份目录，不能满足本轮最小挂载边界；此处只保留历史命令，不作为本轮推荐复验方式。当前方式见文末的自有身份验收命令。历史执行只创建并清理自身 Vault，不重启或删除共享服务：

```powershell
python scripts/test_secret_profiles.py
python scripts/run_issue21_acceptance.py
```

脚本在 `.runtime/issue21/verification.json` 写入不含凭据的结论。验收覆盖：默认加密和 Vault 两种 Profile 的真实 HTTP 登记、真实 MySQL 只读探查、独立双审批轮转、旧引用撤销和幂等重放；Vault ACL 拒绝、固定版本读取、latest 变更隔离、删除版本拒绝、令牌文件更新、Vault 连接拒绝、API/证据敏感值扫描。`real_seatunnel_l2_verified=false` 是刻意保留的能力边界，不将控制面证据冒充 SeaTunnel L2。

如需检查本票临时容器，仅按 `etl-issue21-vault-<random>` 名称模式定位；验收脚本在 `finally` 中只删除自己创建的精确名称。不要打印环境变量、令牌、主密钥、连接密码或 bootstrap 文件内容。

## 2026-11-15 集成后复核

在本票工作树快进合入集成提交 `e6e092b` 后，重新执行 `python scripts/run_issue21_acceptance.py`，两个 Profile 的真实 HTTP 合同以及 Vault ACL/版本/不可用/令牌更新/敏感扫描全部通过，结果更新至 `.runtime/issue21/verification.json`。本票临时 Vault 容器已清理；共享服务未启动、重建或重启，#17 最终验收未执行。

公开 Compose 配置合同先失败于缺少只读 Vault 文件挂载，再补齐 base API 与 L1 共享运行配置和各进程只读挂载；随后以下命令通过：

```powershell
python scripts/verify_profile_compose.py --env-file ../integration-18-23/.runtime/regression.env
```

脚本以合成非敏感配置核对 base、L1、base+L1 三种组合的实际 Compose 输出：默认仍为 `encrypted`，选择 Vault 后 API/worker/publisher 的 Profile 和地址、mount、prefix、令牌文件、CA、超时一致，文件挂载均只读。对指定的回归环境仅运行 `config --quiet`，不显示 resolved config 或底层诊断。回归环境文件只有 `DATABASE_URL` 而没有 `POSTGRES_PASSWORD`，脚本仅在内存从 URL 派生该必填插值变量；缺少的 `COMMAND_PUBLIC_KEY` 使用明确的配置校验占位值（不作为签名验证证据）。不修改环境文件，不创建或更新服务。

本次静默配置验证替代此前“工作树没有 .env，未执行 Compose config”的缺口；它验证配置传播与语法，不声称已在部署中的各 worker 上运行 Vault，也不计入 SeaTunnel L2。

## 2026-11-15 标准 Profile 与服务启动修复后的验收

此前记录属于历史执行，不能据此认定标准 `SECRET_PROFILE=vault` 已通过。本次子进程测试在标准值上复现了拒绝启动，确认 Profile/locator 的语义常量受污染后恢复为 `vault` / `vault-v1`；只修改对应代码常量及合同测试，不读取、替换或打印部署凭据。另复现 worker 能在缺少主密钥时加载、publisher 先进入数据库轮询的缺陷，在二者共同加载点增加 SecretProvider 配置验证。后端修复提交 `a56402188f1809e0931a6d5d31761e1fc93f5711`。

标准 Vault 的前端 Profile 原先显示“存储 Profile 未知”。实际 ConnectionsPanel SFC 测试先断言两个职责槽应有的两个 Vault 标签失败，修复后同时验证 Profile、业务版本和安全引用；前端修复提交 `f10a8476a26527b150846fcc7c245db7a6b5bd20`。

`2026-11-15T14:25:44.982268+00:00` 的历史一轮基于合入集成提交 `e6dbaf974a93036345aa2d6d653bd9b15eed415d` 的代码 `27a5a4bc0c53167589de1e18c832d4aefb4318eb`。审查随后确认：该 runner 整仓只读挂载会让 `.runtime`/身份目录可达，因此撤回“没有挂载任何身份目录”的结论；只扫描 row_to_json 不能覆盖 hex 编码的 bytea，因此也不能把那一轮的持久化 JSON 扫描认定为完整二进制扫描。旧报告的这两项边界结论已被本轮结果替代。

修复提交 `36a3a616b084a2f28acae63da7c2ca095de9d195` 限制挂载、扫描 DBAPI 原始二进制、在响应失败时 finally 追踪会话、严格校验成功报告，并观察临时 Vault 删除后确实不存在。随后 `5730aad418d25231da43574bd3e665fd6c7fdc08` 让宿主在验证及清理全部成功后才发布报告，并在新轮开始删除自身精确报告路径上的旧结果，避免失败沿用旧成功。两份脚本由 `scripts/run_issue21_isolated_acceptance.py` 调用 `scripts/verify_issue21_isolated.py`。本轮只挂载 backend、scripts 两个只读目录、明确指定的 connector secret 单文件、自建资源白名单单文件及本次输出目录；没有整仓或身份目录挂载。只复用已运行的 PostgreSQL、Redis、MySQL，两个全新随机 schema 分别建立本次自己的六个账号和项目，签名/AES key 在临时 verifier 内生成，没有克隆 public 业务行；MySQL 只做只读探查，Vault 1.18.3 不发布宿主端口。

最终真实服务验收被测提交为 `5730aad418d25231da43574bd3e665fd6c7fdc08`。其后仅宿主输入失败路径由 `d7f5a89bf27e57197256a9f99ca10c74096bb035` 修复：刚解析完参数即删除自有旧报告，早于环境文件读取、JSON 解码和必需键访问。缺失环境文件、缺少 Redis 配置、损坏资源 JSON、缺少资源键四条回归均先失败后通过；六项证据边界测试最终通过。这个离线入口修复没有重复运行真实服务，也不更改下述服务验收时间。真实服务扫描计数及清理观察以文末最终结果为准；原始脱敏报告为 `.runtime/issue21-isolated/verification.json`，归档副本为 `docs/verification/issue-21-isolated-result.json`。

安全复验命令（参数使用部署者已授权的单文件路径；不输出 resolved 配置或凭据）：

```powershell
python scripts/run_issue21_isolated_acceptance.py --env-file <authorized-env-file> --connector-secrets <authorized-connectors-secrets.json> --connector-resources <authorized-resources.json>
```

| 本票验收条件 | 本次证据与结论 |
| --- | --- |
| 真 Vault 读写、ACL、固定版本、不可用；保持双审批与单次执行 | encrypted/vault 均通过真实 HTTP + PostgreSQL/Redis/MySQL 登记、探查、独立双审批、角色/自审批/审批前拒绝、轮转、旧引用撤销与同 key 幂等重放。Vault 真 ACL 拒绝时旧绑定不变，成功后只产生一次逻辑执行；指定版本不被 latest 替代、删指定版本拒绝、令牌文件更新、真实 TCP 拒绝均通过。 |
| 共用 SecretProvider，默认加密独立可用，缺主密钥启动失败 | 无网络容器内默认 encrypted 合同通过；实际 API lifespan、Celery app loader、publisher 入口缺主密钥均拒绝，坏格式/长度拒绝；valid encrypted 和 vault 的 worker/publisher 模块加载通过，Vault 不要求 AES 主密钥。四个启动测试加两个 locator 恢复测试共六项通过。 |
| Vault 故障 fail closed，无静默回退 | 真实 ACL/不可达下创建或候选轮转返回 503、探查 502、提交 409，不新增连接或替换旧绑定；Profile mismatch 合同拒绝；删版本和错误 context/version 拒绝。 |
| API、日志、制品、消息无明文；UI 只展示安全引用/版本/Profile | 本轮扫描公共响应、应用 stdout/stderr/INFO 日志、两份实际 evidence/export 制品、数据库原始 DBAPI 值（含所有 bytea/blob 字段）和行 JSON，以及一条 1055 字节真实 Celery/Redis 消息；具体计数见文末。均无本次 MySQL 凭据、Vault 根/ACL token、自建签名/AES key、账号密码。两个真实 PG bytea 明文负探针被拒绝，补齐 JSON hex 编码盲区。消息经生产 etl.drive 序列化送至专属队列，解码参数仅 command_id、kwargs 为空；该任务未由 worker 执行。实际前端 SFC 验证两个职责槽的 Profile、版本和安全引用。 |
| 如实声明真实覆盖与边界 | 报告保留 `external_database_credential_changed=false`、`real_seatunnel_l2_verified=false`。本次用已有有效只读数据库密码验证受管引用轮转，没有更改外部数据库用户密码。HTTP 运行的是实际应用路由和鉴权/事务，但用独立 schema 的数据库依赖及自建 app state、关闭 lifespan，未把它计为共享 API 部署、worker Vault 运行或完整 SeaTunnel L2。 |

清理由删除后的查询断言核对：两个自有 schema、一个自有队列及 binding、十二个自有会话 key 均不存在。其中两个会话由真实成功登录后故意要求错误状态码触发的响应失败产生；cookies 已在 finally 中捕获。自有 Vault 精确删除后又用精确 name 查询观察为空，宿主临时凭据目录已删除。没有停止、删除或重建其他容器。六个边界测试均经历 RED→GREEN，另覆盖 HTTP 状态、JSON、敏感值检查及记录器四种失败后的 cookie 收集，非 JSON/null/空/failed/证据缺失的 0 退出报告被拒绝，失败不遗留上一轮成功报告。

本次所需服务仅为 PostgreSQL、Redis、只读 MySQL 以及自有临时 Vault；无需 SeaTunnel 或 Doris。可复查的非敏感运行输出为 `.runtime/issue21-isolated/verification.json`、`.runtime/issue21-isolated/application.log` 及两个 `evidence-*.json`。API 输出、数据库原始字符串及 bytes/bytearray/memoryview 在内存逐条扫描，日志和导出先扫描后落盘。宿主只输出已验证的脱敏成功报告；失败时给出固定通用原因，不回显容器原始 stdout/stderr。验证器内部错误只产生类型、位置与消息哈希，最终报告只由宿主在严格验证和清理成功后发布。

最终成功执行于 `2026-11-15T14:43:08.407085+00:00`，被测代码 `5730aad418d25231da43574bd3e665fd6c7fdc08`：公共响应 123557 字节、应用日志 11296 字节、持久化原始值 133678 字节（其中 12 个 blob 字段共 696 字节）、行 JSON 176425 字节、2 份 evidence 制品、1 条 1055 字节 broker 消息。两个 DBAPI 二进制负探针、两个失败响应会话追踪探针均到达并通过；两个 schema、十二个会话和队列/binding 已删除，`own_vault_absence_observed=true`。上述边界不扩展到未执行的 SeaTunnel L2 或部署中 worker 的 Vault 作业。
