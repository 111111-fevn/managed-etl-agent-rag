# T06 导入失败恢复与安全重试验证

2026-11-14 在 `impl/t06` 对接管草稿完成修正后的验证。集成基线为 `c1899700072e0f37c9b65ea486039694950628f8`；提交前执行 `git merge integrate/issues-2-7`，结果为 `Already up to date.`。旧会话 13:46 的 36 passed 发生在最终修正之前，不作为本次最终证据。

## 环境和执行

- Windows、本仓库根 `.venv`；`PYTHONPATH` 指向本工作树 `src`，tokenizer 使用根 `.local/models/bge-m3/tokenizer.json`，`TEMP/TMP` 使用根 `.local/tmp`。
- PostgreSQL/pgvector/源全文检索扩展使用既有端口 55432，唯一可写测试库为 `knowledge_t06_test`。根 `.implementation/database.env` 由运行器在进程内读取，未输出凭据；未操作正式库、T05 测试库或其他容器。
- 真实 embedding 为既有 TEI `http://127.0.0.1:18081/v1/embeddings`、BGE-M3、1024 维。本地模型路径和服务地址只用于验证环境，未另启模型容器。
- 外部复用源 `<upstream-rag-core>` 保持只读。T06 只新增 SQL 迁移 `0006_import_recovery.sql`，维护 ADR0005。

```powershell
& '<rag-project-root>\.venv\Scripts\python.exe' '<rag-project-root>\.implementation\run_t06_tests.py' tests
& '<rag-project-root>\.venv\Scripts\python.exe' '<rag-project-root>\.implementation\run_t06_browser.py'
# 在本工作树 web 目录执行：
$env:TEMP='<rag-project-root>\.local\tmp'
$env:TMP=$env:TEMP
npm run build
```

## 本轮结果

| 检查 | 最终结果 |
| --- | --- |
| 平台全套 HTTP/数据库测试 `tests` | **42 passed in 94.93s**，无跳过 |
| 恢复、TXT 导入、权限定向验证 | 修正后 **13 passed in 55.70s**；全套另包含新增的取消期间 UNKNOWN 依赖保留测试 |
| Edge 最小浏览器 | **通过**：failure-diagnosis / safe-retry / cancel-before-publish / UNKNOWN-not-retryable |
| `vue-tsc --noEmit && vite build` | **通过**：1621 modules，最终 Vite 构建 6.80s |
| `git diff --check` | **通过** |

最终全套测试包含认证、组织、模型设置、TXT 导入、四维权限、发布一致性与本轮恢复检查。浏览器截图留在本工作树 `.implementation/browser-knowledge-recovery.png`，可见成功重试后的完成行、已取消行和等待确认的 UNKNOWN 行；截图不含登录凭据。

开发验证中先证明两个接管缺陷为红灯：部分裁决后重试 HTTP 返回 409「原始请求已变化，请核对保存的请求证据」；未发送任何请求的本地失败点击 retry 同样返回 409。完成最小修正后，两条定向测试分别通过，随后执行上述最终全套。

第一次前端构建因沿用系统临时目录报 esbuild `Access is denied`；按约定设置根 `.local/tmp` 后通过。浏览器新增重试路径首次出现画面停留排队，随后增加 worker 完成后的 HTTP `ready` 断言用于区分后台与界面状态，再执行四路径均通过。最终构建仅有超过 500 kB 的 bundle 提示，无类型或构建错误。

## 验证覆盖与恢复决定

- 真实 HTTP 上传幂等，重复请求沿用同一 task/version；retry 重复点击返回冲突，不刷新 `deadline_at` 或执行次数预算。退避持久化，默认 5/15 秒；环境配置必须使用 JSON 数组，例如 `KNOWLEDGE_RETRY_BACKOFF_SECONDS=[5,15]`。
- worker 所有执行写入核对 owner/token/未过期租约/非取消工作态。过期执行者不能用心跳复活；同任务 session guard 未释放时不接管、不重试、不裁决。retry/adjudicate 先取得 task guard，再取得文档及任务行锁；cancel 不等待 task guard。
- 进程在领取后中断且 deadline 或 attempt 已耗尽，维护收口给出明确失败；待裁决任务与持久 publishing 意图排除在该收口之外。
- retry 依据原始源请求分流：无 reservation 的切片可以首次发送；成功向量复用，发布前本地故障重试不重新向量化；pending/unknown 拒绝重发；retryable 仅在原预算内恢复；failed 拒绝重发。
- 原始请求状态按受理配置重建 scheme 和 KB 命名空间 identity。人工裁决只接受 failed/retryable，保存 decision id、actor、reason 与原 request/attempt/identity。部分裁决后崩溃，按未完成意图只继续未决请求；完成审计关联该意图，后续请求不沿用已完成的旧决定。提交意图后重新认证并重新锁定文档/任务，取消结果不会被覆盖。
- 在持久发布意图之前取消，任务围栏阻止发布；意图之后取消返回 409，由同一 operation/target/manifest 完成收口。source publish 之前、之后两种进程中断都能恢复，不重复 embedding、不产生额外知识单元/版本。task guard → KB guard 锁序固定。
- 失败或取消半成品经 HTTP 不可读取；旧发布内容继续可用。取消后对账不重新发布。取消发生在真实外部请求之后且回执丢失时，任务仍保持 cancelled，保存 `embedding_request_started` 和原请求记录，并继续限制不兼容模型配置，取消不代表未知计费依赖已解除。
- 列表、详情及操作沿用当前能力和管理范围；无范围返回 404，无能力返回 403。原文件名仅上传者或当前可读者可见；界面的取消/重试按钮也要求导入能力。错误投影不暴露原始 provider 错误、文本、堆栈或凭据。

## 真实依赖与故障 fixture 的边界

PG、源请求仓库、真实向量、索引发布、HTTP 接口和浏览器均为实际执行。UNKNOWN 场景由真实 TEI 推理完成后，在持久回执边界注入丢失来得到不确定结果；它是可重复的故障 fixture，不是 TEI 真实状态查询或未计费证明。部分裁决崩溃、本地发送前失败、发布前后崩溃也在相应接缝注入。

本地 TEI 不支持按请求号查询结果。平台不会把 UNKNOWN 伪记成功，不注入替代向量，不自动重发；有权操作者须凭外部证据裁决安全放弃或可重试。裁决是维护 API，当前界面只显示待确认说明并阻止普通 retry。测试中的 retryable 证据文本用于验证协议，不能替代部署时真实的提供方核查。

浏览器测试使用临时空闲端口启动独立 API/Vite，结束后在 finally 中终止。没有更改既有正式 API、PG 或 TEI 服务；最终没有需要保留的 T06 后台 job 或端口。
