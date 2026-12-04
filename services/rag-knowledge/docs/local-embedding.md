# 本机 BGE-M3 embedding

独立使用 Docker CPU 推理，OpenAI 兼容地址为 `http://127.0.0.1:18081/v1/embeddings`，请求 `model="bge-m3"`，输出 1024 维、L2 归一化的真实稠密向量。中文、英文及跨语言实测见[验证记录](verification/embedding.md)。此部署不下载聊天模型，不更改 ETL 容器。

## 模型和镜像

- 模型已经从用户授权目录复制到主仓库忽略目录 `.local/models/bge-m3`，工作树共享该副本；源目录仅用于复制和 SHA256 核对，没有运行或修改源文件。
- 副本至少需要 `config.json`、`tokenizer.json`、`pytorch_model.bin` 和随模型提供的分词器文件。保留完整副本最稳妥；无需 safetensors 转换，也无需 ONNX 外部数据参与此次推理。
- 使用本机现有 `ghcr.io/huggingface/text-embeddings-inference:cpu-1.8`，实际版本 1.8.3。Compose 固定已验证镜像 digest，`pull_policy: never`，不会隐式拉取镜像。
- 只读挂载整个副本，另用[部署配置](../infra/embedding/sentence_bert_config.json)覆盖容器内的 `sentence_bert_config.json`。主机模型副本的文件和权重保持不变。`HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1` 禁止模型在线获取。

## 启动、检查、停止

在仓库根目录或对应工作树执行 PowerShell 7：

```powershell
./infra/embedding/start.ps1
./infra/embedding/verify.ps1 -OutputPath .local/embedding-verification.json
./infra/embedding/start.ps1 -Action status
./infra/embedding/start.ps1 -Action logs
./infra/embedding/start.ps1 -Action down
```

[启动脚本](../infra/embedding/start.ps1)通过 Git common-dir 找到主仓库的 `.local/models/bge-m3`，因此从工作树也能直接启动。也可以显式传入副本路径：

```powershell
./infra/embedding/start.ps1 -ModelPath '<rag-project-root>\.local\models\bge-m3'
```

需要 Docker Desktop/Linux containers 已运行，并且指定镜像已经在本机。脚本等待健康检查，最多 300 秒。容器名 `kb-bge-m3-tei`，独立 Compose 项目 `kb-embedding`，重启策略 `unless-stopped`；不需要常驻 PowerShell job。Docker 服务恢复后容器可自动启动；手动 `down` 后需重新执行启动脚本。部署只绑定主机 loopback 端口 18081，无身份认证，供本机开发使用。

若将工作树提交集成到主仓库，已运行容器的额外配置挂载仍指向启动时的工作树；删除工作树前应从主仓库重新执行启动脚本，Compose 会重建容器并更新挂载路径。

## 请求示例

```powershell
$body = @{ model = 'bge-m3'; input = @('如何重置账户密码？', 'How can I recover account access?') } | ConvertTo-Json
Invoke-RestMethod -Uri 'http://127.0.0.1:18081/v1/embeddings' `
  -Method Post -ContentType 'application/json; charset=utf-8' `
  -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
```

OpenAI SDK 的 `base_url` 使用 `http://127.0.0.1:18081/v1`；`model` 使用 `bge-m3`，没有配置 API key。部分 SDK 要求填写非空 key，可用本地占位值；服务自身未启用鉴权。TEI 接受请求中的 `bge-m3`，但响应 `model` 字段为其加载目录 `/model`。这是单模型部署，TEI 不以请求的模型名作路由或校验，不应把这里当作多模型网关。

容器内的 `localhost` 指该容器自身。其他 Docker 服务应由主基础设施配置适当的主机地址或专用共享网络；本配置只发布 loopback，不额外开放 LAN 访问。

## 容量和行为

- CPU float32，CLS pooling，1024 维；不使用哈希、随机数或伪造向量。TEI 默认返回归一化向量。
- 每条输入最多 512 个 tokenizer tokens，包含特殊 token；不是 512 字符。原模型的长上下文能力没有在本机配置中开放。
- 自动截断关闭。超出上限的 OpenAI 请求返回 HTTP 413 和实际 token 长度；调用方应重新切片，不能根据字符数保证满足限制。不要通过传入截断选项绕过此约定。
- 单个请求最多 8 条输入；并发请求最多 8，批次 token 预算 512。超过批次总预算时由 TEI 调度拆批，超长的单条输入仍拒绝。
- 限制 OMP/MKL/Rayon 为 4 线程，tokenizer 为 2 workers。CPU 和内存仍与其他本机服务共享；此配置不是负载隔离方案。
- 本机 Docker 总内存约 7.57 GiB。8192 token 预热曾触发 OOM，512 token 配置已通过健康检查和真实推理。增加窗口、并发前应先增加 Docker 可用内存并重新验证；不要停用已有 ETL 容器来挤出资源。

[验证脚本](../infra/embedding/verify.ps1)检查响应数、1024 维、有限值、归一化、中英文与跨语言相关性、重复稳定性，以及超长输入明确失败。输出仅保存前 8 个向量分量，不写入整批大型向量。语义样例验证的是当前服务确实执行合理的真实推理，不代表领域检索质量评估。
