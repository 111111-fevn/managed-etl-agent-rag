# #24 PostgreSQL / CSV 受管源

实现沿用 EtlPlan → 冻结版本 → Prepare/双审/Commit → Worker → SeaTunnel → 受管 ingress → Doris 的边界。PostgreSQL 使用 Jdbc、原冻结 schema 和只读凭据，仍以 max_rows+1 的上限暴露截断预算。首版 PG/CSV 仅支持 bounded_full，增量保持原 MySQL 契约。

CSV 上传上限 2 MiB。完整严格 UTF-8/RFC4180 探查逐列统计最大 UTF-8 字节宽度，生成 varchar(n)；空列宽度为1，超过 Doris varchar 容量的列为 string。原文件 sha256 和受管引用冻结进版本，文件变化须重新上传、探查、冻结和审批。已有宽泛 text CSV 档案需重新探查。空字段按 NULL 判定，文本不隐式转换成数字。

Worker 完整校验原文件后，在私有共享目录物化 JSONL；每个逻辑记录的 `__etl_csv_record` 序号为稳定身份，相同内容的不同行仍独立判定。SeaTunnel LocalFile 读取 JSONL 并走原 Http ingress、质量、字节监督、停止和发布门禁。受限预处理不扩展为控制面业务搬运通道。空数据文件尚未核验引擎语义，整批拒绝。

解析或指纹失败发生在目标占用/影子建表/提交之前，持久化 `source_parse_failed` 和 QualityReport：source_read/parsed 为 null，已判定/拒绝均0，报告禁止发布，不伪造 ErrorRecord。执行后未证明完整读取时仅保存受管入口实测已解析数，保存脱敏读取不完整诊断，保持闭锁。API 使用原运行详情的 execution.quality；中文运行页展示源引用、诊断和未知计数。

## 核心验证

在工作树运行：

```powershell
../../.venv/Scripts/python.exe scripts/test_issue24_sources.py
../../.venv/Scripts/python.exe -m compileall -q backend/app
node --test frontend/src/StudioPanel.test.mjs frontend/src/RunsPanel.test.mjs
git diff --check
```

2个核心用例覆盖 PG Schema/驱动/有界SQL、CSV严格解析/重复内容不同身份/NULL/宽度/真实文件清理/LocalFile编译/解析失败质量报告。它们不证明 L2。

## 隔离真实验证前置

1. `python scripts/prepare_issue24_sources.py --output <隔离制品目录>` 仅下载并校验固定PG42.7.7、LocalFile2.3.12 jars，不安装或修改运行服务。PG jar放隔离SeaTunnel lib，LocalFile jar放connectors；检查分发包提供的 Hadoop3 optional依赖。
2. 可信部署观察实际引擎文件SHA1/SHA256，只有与 `app.real_engine.SOURCE_ARTIFACTS` 相符时，才把对应 `source_artifacts` 写入部署 manifest。缺少时 Worker 以 source_runtime_artifact_unverified 拒绝；不能仅填字段冒充观测。
3. CSV资源白名单需声明绝对 `execution_root`（Worker私有目录）、`engine_execution_root`（同目录在引擎的绝对POSIX挂载），引擎只读挂载。该目录不在API静态文件目录。原CSV root仍为既有上传目录。终态证明后Worker清理命令精确路径；目录/权限变化时保留文件并记录 source_file_cleanup=retained，由部署侧核对，不删除未知文件。
4. 原网络proof仍必须满足真实存活见证、UTF-8、无凭据泄漏和引擎只能经原ingress写入。PG源须在隔离source relay允许的原3306地址/端口转发到PG5432；不能给引擎新增任意直连或用旧MySQL网络证明冒充新PG路由。
5. 配置隔离PG业务schema/table、CSV（中文、带逗号引号、重复行、空字段），使用真实Profile生成冻结EtlPlan；经原Prepare/审批/Commit触发真实执行，查询jobId、Doris双路和报告。损坏CSV在受管探查/推进/Worker任一步应整批闭锁，确认没有引擎作业、ErrorRecord或正式发布。

当前：子代理Docker named pipe 被工作区sandbox拒绝；未启动或更改公共服务，未执行L2。子代理核心文件生命周期测试遇Windows tempfile新目录权限拒绝；lead已在可用权限执行同一脚本，2 tests OK。Python compileall与git diff --check通过。前端既有2个核心文件的node --test被sandbox的spawn EPERM阻断，待lead执行；不将环境失败伪称通过。
