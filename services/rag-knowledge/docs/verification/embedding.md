# 本机 BGE-M3 真实推理验证

验证时间：2026-11-13 20:04:34 +08:00。工作树 `impl/embedding`，Windows + Docker Desktop Linux containers，CPU 推理。结果由[验证脚本](../../infra/embedding/verify.ps1)生成，完整本机 JSON 保存在主仓库忽略目录 `.local/embedding-verification.json`。可复现操作见[部署文档](../local-embedding.md)。

## 运行环境和服务

| 项目 | 实测结果 |
| --- | --- |
| 服务 | 独立 Compose 项目 `kb-embedding`，容器 `kb-bge-m3-tei` |
| 镜像 | `ghcr.io/huggingface/text-embeddings-inference:cpu-1.8`，实际 1.8.3 |
| 镜像 digest | `sha256:8de25e75ce39617f17f2f6c77d60a4f75b65e779ed5005420eb1400072a15c1c` |
| 加载权重 | 只读挂载副本的 `pytorch_model.bin`，无需转换 |
| OpenAI endpoint | `http://127.0.0.1:18081/v1/embeddings` |
| 请求 model / 响应 model | `bge-m3` / `/model`，TEI 返回本地加载路径 |
| 维度 | 6 条输入均为 1024 维；全部有限值，L2 范数距 1 小于 0.001 |
| pooling / dtype | CLS / float32 |
| 输入限制 | 512 tokens，关闭自动截断，单请求最多 8 条输入 |
| 健康状态 | `running`、`healthy`、`OOMKilled=false` |
| Docker 总内存 | 7.569 GiB |
| 服务采样内存 | 1.63 GiB，推理后瞬时采样，不代表峰值 |
| 常驻方式 | Docker `restart: unless-stopped`，无常驻宿主 job |

服务端日志确认 `Maximum number of tokens per request: 512`、`auto_truncate: false` 和 `Ready`。正式服务由[Compose 文件](../../infra/embedding/compose.yaml)和[启动脚本](../../infra/embedding/start.ps1)启动，已通过 `docker compose up -d --wait`。

首次用 8192 token 预算预热触发本容器 OOM（exit 137）；这证明本机当前资源不适合直接开放模型的完整窗口。最终部署用单独只读挂载的[句长配置](../../infra/embedding/sentence_bert_config.json)限制 TEI 接受的长度，无需改动权重或主机模型副本，也无需薄代理。中间排查的临时容器均已删除，最终仅保留 Compose 管理的服务。

## 模型副本一致性

父代理完成 30 个文件、约 4.272 GiB 的复制，失败文件数为 0。以下为本代理对授权源目录和目标副本分别计算 SHA256 的结果，三个文件均完全一致：

| 文件 | SHA256 |
| --- | --- |
| 配置 `config.json` | `26159E7AD065073448460117EB24B7A4572F6F4E78EADFF65DC0A11C052449FA` |
| 分词器 `tokenizer.json` | `21106B6D7DAB2952C1D496FB21D5DC9DB75C28ED361A05F5020BBBA27810DD08` |
| 主权重 `pytorch_model.bin` | `B5E0CE3470ABF5EF3831AA1BD5553B486803E83251590AB7FF35A117CF6AAD38` |

模型来源：官方 `BAAI/bge-m3` 离线权重包。运行副本：`<rag-project-root>\.local\models\bge-m3`。主权重大小 2,271,145,830 bytes。源文件仅做只读哈希核对，未从源目录执行程序，未修改源文件。模型大文件未纳入 Git。

## 语义、维度和稳定性

使用同一次 OpenAI 请求编码 6 条真实文本，服务报告 `prompt_tokens=80`、`total_tokens=80`，正式 Compose 上耗时 1.808 秒。时间包含请求开销，只是本机开发样例，不是吞吐基准。

| 索引 | 输入 |
| --- | --- |
| 0 | 如何重置知识库账户的密码？ |
| 1 | 忘记登录密码时，可以通过账户安全页面重设密码。 |
| 2 | How can I recover access to my knowledge base account? |
| 3 | Use the account security page to recover access when you cannot sign in. |
| 4 | 今天的足球比赛在体育场举行。 |
| 5 | The football match takes place at the stadium today. |

| 比较 | 相关 cosine | 无关 cosine |
| --- | --- | --- |
| 中文：0↔1 / 0↔4 | 0.694280122 | 0.307959540 |
| 英文：2↔3 / 2↔5 | 0.630921722 | 0.317067554 |
| 跨语言：0↔2 / 0↔5 | 0.752878949 | 0.305389819 |

三组相关性均至少比无关文本高 0.1。重复编码索引 0，cosine 为 1.0。首条向量前 8 个分量：

```text
[0.0022051085, -0.00844259, -0.009917295, -0.015096933,
 -0.008572506, -0.052873384, 0.049867675, -0.033853132]
```

这是本地模型执行的真实向量，不是哈希或随机占位。语义样例验证不替代业务领域检索评估。

## 超限与隔离检查

发送 `'hello ' * 600`，TEI tokenizer 计数为 1203 tokens，返回 HTTP 413：

```json
{"message":"Input validation error: `inputs` must have less than 512 tokens. Given: 1203","code":413,"type":"Validation"}
```

该请求未返回被截断的向量。原模型权重仍具备完整位置编码；512 是此次 CPU 部署的明确容量上限，调用方必须根据 tokenizer 长度重新切片。

验证后现有 `etl-agent-api-1`、`etl-agent-web-1`、`etl-connector-doris`、`etl-connector-mysql`、`etl-connector-postgres`、`etl-agent-postgres-1`、`etl-agent-redis-1` 均继续运行，原健康检查正常的容器仍为 healthy；其运行时长连续，未对其执行停止或重建。新增服务仅发布 `127.0.0.1:18081`。未下载或配置聊天模型。
