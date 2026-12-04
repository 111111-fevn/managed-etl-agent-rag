# 专用历史合并 worker 网络

本片段只运行 managed_history；旧 real manifest/receipt 合同保持独立。worker 无签名密钥、Docker socket、NET_ADMIN 或证据写权限。观察器是可信宿主进程，拥有 Docker 权限。

使用专用 internal IPv4 Docker 网络，只允许固定 PG、Redis、Doris FE SQL 与唯一批准 BE HTTP。服务不在该网络时，使用 compose.relay.yaml 的四个自有固定 TCP relay；worker 仍仅加入 internal 网络，relay 分别连接该网络及一个明确的上游 bridge，不发布端口、不携带凭据、不挂载文件、只读且 cap_drop=ALL。当前 relay 程序与门禁固定批准角色的容器名、端口和 bridge；IP 由具名上游在批准 bridge 上的可信实时观测冻结，后续漂移拒绝，不能传入任意上游。Vault Profile 需要额外受控端点，当前四端点合同仅适配默认 encrypted Profile。URL 使用固定私有 IP，禁用 DNS、metadata、回环和公网。现有 real manifest 负责物理 Doris 身份及权限；history manifest 的 parent_manifest_sha256 绑定它。

设置 compose 中的 HISTORY_WORKER_IMAGE（不可变镜像 digest）、HISTORY_WORKER_CONTAINER、HISTORY_WORKER_ENV、HISTORY_EVIDENCE_DIR、HISTORY_CONTROL_DIR、HISTORY_WORKER_IP、HISTORY_NETWORK_NAME。env 文件不含 EVIDENCE_SIGNING_KEY，只包含 scoped PG/Redis/SecretProvider 配置。证据目录是宿主独占、worker 只读的目录 bind，保证原子替换 witness 可见；每次重建前移除 armed 文件。

部署方在证据目录创建 deployment.json：format=history-worker-deployment/v1、parent_manifest_sha256、resources[resource-id]。资源 entry 的精确字段为 resource_fingerprint、writer_resource_fingerprint、physical_cluster_id、database、backend_route（host/port/backend_id）、sql_route（host/port）、worker_role=history、queue=managed_history、network_receipt_sha256（引导前留空）。独立 allowlist.json 仅有 postgres、redis、doris_sql、doris_backend 四个键，各值仅含 host 和整数 port。Doris 两项必须等于 entry 的相应路由。

## 启动顺序

针对当前隔离的 #23 runtime，先确认父 runtime 的 environment.json、history-schema-request.json、resources.json、manifest.json、network-receipt.json 和 witness.json 均由其 owner 准备好；不要读取或复制 environment/bootstrap 到 worker control mount。部署助手不提交 Run：

```powershell
python scripts/deploy_history_worker.py create --environment <runtime>/environment.json --tools-image <tools-image> --base-image sha256:<approved-base-image-id>
python scripts/deploy_history_worker.py attest --environment <runtime>/environment.json --tools-image <tools-image> --base-image sha256:<approved-base-image-id>
python scripts/watch_history_worker.py --environment <runtime>/environment.json --parent-witness <runtime>/witness.json
```

create 只建本次 runtime 名称空间内的专用 worker/relay；worker 入口在证明合格前保持 inert。create 在启动 worker 前、attest 在生成证明前，都读取并通过父网络 gate 校验当前 witness，原子发布初始副本到 history-owned/control/parent-witness.json。缺失、过期或身份不符会拒绝；初始副本不能替代持续观察。

父可信 watcher 支持重复的 --witness-copy 参数。例如启动阶段可为 scripts/watch_real_network_witness.py 增加 --witness-copy <runtime>/history-owned/control/parent-witness.json，每次验证成功后原子发布该副本。只挂载 control 目录，不能挂载含凭据的整个 runtime，也不能单独 bind witness 文件（atomic replace 会换 inode）。每个副本文件只能有一个 writer：启动 scripts/watch_history_worker.py 之前，先将父 watcher 配置为不再输出同一 control 副本，由 history watcher 接管复制与校验。父 watcher 继续刷新其原始 witness.json。交接期间超过两秒即 gate 拒绝，不放宽时限、不复用旧观察。

history watcher 同时验证父网络和 history 网络，每次把两个 witness 原子复制到 worker 只读 control 目录；只有两项验证均通过才写 armed 和 history-worker-armed.json（schema、公钥 SHA256、worker 名称/镜像、receipt 原始 SHA256）。这仅允许入口启动 Celery，不证明 Celery 已就绪。daemon 错误、漂移或 watcher 退出停止刷新，两秒后网络门禁拒绝；armed 文件本身不能替代实时 gate。限定观察窗口可为 `watch_history_worker.py` 增加 `--duration-seconds 60`：reader 准备完成后使用 monotonic 计时，到期正常返回并在 finally 回收本次 reader；异常仍抛出并执行相同清理。默认不设期限。单次 Docker 调用和清理各有自身 timeout，此参数不代表进程总时长硬上限，也不替代结束后对临时 reader 实际消失的核对。不得复用过期 receipt/witness。

另起一个独立可信宿主进程运行 `python scripts/history_worker_readiness.py --runtime <runtime> --watch`，保持上述网络 watcher 持续运行；`--once` 只做一次只读诊断。该进程只对 receipt 中的精确容器 ID 执行安全 inspect 和只读 exec，比较实际 PG `current_schema()`、`COMMAND_PUBLIC_KEY` 的 SHA256，并以容器实际 hostname 定向 Celery `inspect.active_queues`，要求唯一队列为 managed_history；不提交或清除任务，不输出环境、公钥值或错误进程输出。前后容器 ID、名称、image、StartedAt、RestartCount、running 和 hostname 均须一致，采集超过两秒拒绝。成功后宿主原子写 history-worker-ready.json，失败删除自己原来的 ready。独立进程保证 Celery 超时不阻塞网络 proof 刷新。

启动顺序是：网络 watcher 产生 armed → 独立宿主 readiness watcher 产生 ready → 启动无 Docker 权限的公开 API runner。runner 只从可信宿主只读挂载消费 ready，要求两秒 TTL（从探针开始时刻计）、schema、公钥 hash、完整 worker ID/name/image/start/restart、专用队列和当前 receipt 原始 SHA256 全部相符；旧 history-schema-ready.json 或 armed 不能替代 ready。原有两个实时网络 gate 保持生效。使用完毕只清理 state.json 列出的本次专属资源，绝不处理共享容器或旧 runtime。

create 在任何构建前，只通过安全 Docker inspect 读取固定上游容器在批准 bridge 上的 running、IPv4、NetworkID 与 EndpointID，不读取 Env。角色、容器名、端口与 bridge 固定，IP 从该观测冻结到 deployment 的 upstream_endpoint；例如合法 Doris FE 地址 .5 不需要改环境常量。attest 与持续观察仍必须匹配冻结的 endpoint 和原始容器身份，漂移时拒绝。

worker 与 relay 构建均使用合法且已有的本地显式 tag（允许 registry:port/name:tag），拒绝空值、裸 sha256 ID、@digest、空白和换行；worker 从批准 image ID 的 RepoTags 中选择合法 tag，relay 使用 --tools-image 指定的 tag。不使用 RepoDigests：本地导入镜像可能含 repo@configID，Docker inspect 能解析并不代表它是可拉取的 registry manifest。每个 docker build 显式 --pull=false，并紧邻构建前核对该 tag 指向批准的不可变 image ID；两个构建结束后再复核两个 tag。还验证输出镜像的 RootFS 层前缀与批准 base 完全相同、恰好新增 Dockerfile 的两个文件系统层、平台及全部未覆盖 Config 继承一致，并核对预期入口、worker 命令和 relay 用户。还要求镜像 history 的尾部（CreatedBy、Size、Comment）与批准 base 完全一致，新增部分恰为四条预期 Dockerfile 指令；BuildKit 的 COPY/RUN 路径和参数必须匹配，不能只认层数。当前只支持上述 BuildKit history 表示形式；classic builder 或未知形式均拒绝，不放松验证。任何来源不匹配在网络或容器创建前拒绝。state.json 的 build_provenance 保存批准 base ID、完整层/Config、输出 ID/层/Config、精确 base 与构建 history、FROM 引用及 Dockerfile 摘要；该文件属于可信宿主私有材料，不挂载到 worker，不作为公开无敏感信息的证据输出。配置 image ID 不是 registry manifest digest，禁止直接写 FROM sha256:<config-id>。这些离线检查不代表本轮已重建或验收保留现场。

1. 使用 compose 创建 worker。入口等待 /run/history/armed，尚不启动 Celery。restart=no 要求重建后重新核验。需要跨 bridge 时先从仓库根目录构建 Dockerfile.relay，并以其精确 image ID 配置 HISTORY_RELAY_IMAGE，启动四个无凭据 relay；证据部署文档顶层增加 relays，四键为 postgres/redis/doris_sql/doris_backend，每项为 name、upstream_container、upstream_endpoint（host/port）、image_id。allowlist 指向四个 relay 在 internal 网络内的固定 IP/端口。宿主 bootstrap 前不启动任何业务任务。
2. 在宿主运行 python scripts/prepare_history_network.py，参数 --container、--tools-image、--deployment、--resource-id、--allowlist、--receipt、--witness。所有文件路径指向上述宿主目录。工具镜像必须包含 /venv/bin/python3、iptables-save/restore、ip6tables-save/restore。引导器只操作指定专用容器，清除 Docker DNS 及其它规则，安装双栈默认 DROP、已建立 INPUT 和四端点 TCP OUTPUT。为每个 relay 安装独立双栈规则：只允许历史 internal 子网访问固定监听端口、已建立的双向响应以及固定单一上游 TCP，清除 DNS 与其它规则。生成回执、摘要与初次 witness。
3. 宿主持续运行 python scripts/watch_history_network_witness.py，参数 --deployment、--resource-id、--receipt、--witness。由宿主服务管理；成功刷新后再创建 armed 文件启动 Celery。

原始 receipt 摘要、资源、路由、容器 ID/镜像/开始时间/restart、挂载来源/tmpfs、网络 endpoint/netns 和实际规则必须相同。观察开始时间作为 witness 时间戳，采集达到两秒即拒绝；每轮完整检查 worker 与 relay/upstream 身份配置，在前后检查之间用最多六个线程并行读取网络和五个命名空间的原始 firewall，不缓存结果。并行只缩短独立采集的等待，不保证现场持续新鲜度，必须另做真实持续观察。观察器退出或漂移后停止刷新，两秒后门禁拒绝。非 filter 表中的额外规则也拒绝。relay 的原始 ID、image、启动时间、重启、command、只读/无权限/无挂载/无凭据环境、两个 network endpoint、固定 upstream 容器 ID/image/启动时间/网络以及实际 firewall 每次重复观察；任何变化停止刷新。观察辅助容器仅由宿主持有 NET_ADMIN，其命名空间精确绑定原容器，结束时清理；worker/relay 均不持有该权限。

产品工厂必须在 DDL、source.open 及每次 before_send 前调用 verify_history_network。该协议不替代 Capability、SecretRef、原始 Doris LoadBytes、budget/owner 和发布确认。离线测试 python scripts/verify_history_network_fixtures.py；网络协议测试不等于完整 #23 L2 验收。
