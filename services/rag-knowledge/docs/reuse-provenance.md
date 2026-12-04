# 模块1–4复用副本来源与验证

2026-11-13：将已核实的源代码原样复制为本项目复用基线。此提交只提供副本和来源记录，不表示 #5 / #6 / #7 的业务、API、真实模型或 PostgreSQL 集成已完成。复用边界沿用 [复用评估](reuse-assessment.md)。

## 来源与目标

- 只读源：`<upstream-rag-core>`；源 HEAD：`8cb5f888698039d6372392b430ec42c8495ccd4b`。
- 复制前源 `git --no-optional-locks status --short` 只报告既有 `?? .scratch/wt53/i/`，因此 HEAD 不等于全工作区清洁声明；该目录未复制。
- 目标 worktree：`<rag-project-root>\.worktrees\reuse`，分支 `impl/reuse`，开始时 clean，基于 `c1591a123f457529cac22120b57d60d4a94c94eb`。
- 目标包根为 `src`。全部 `app` 代码从目标副本导入，运行时不需要源目录。源目录未安装依赖、未执行 Python/测试/代码，未写入或产生缓存。

## 复制范围

总计 **142 个文件，552307 字节**：136 个 Python 文件、6 个 SQL 文件。复制后逐文件计算源/目标 SHA256，142/142 完全一致；本提交未修改副本逻辑。

| 目标范围 | Python | SQL | 说明 |
| --- | ---: | ---: | --- |
| [模块1](../src/app/modules/1_documentIngestionAndParsing/__init__.py) 所在完整包 | 83 | 0 | 格式分派、解析、统一交接，保留数字目录兼容层和 canonical 包 |
| [模块2](../src/app/modules/2_documentChunking/__init__.py) 所在完整包 | 8 | 0 | 切片及来源、父子关系处理 |
| [模块3](../src/app/modules/3_embeddingAndIndexing/__init__.py) 所在完整包 | 10 | 0 | embedding 契约、批次、持久请求恢复和存储桥接 |
| [模块4](../src/app/modules/4_retrievalAndFusion/__init__.py) 所在完整包 | 27 | 5 | 权威内容、快照、向量/全文/FAQ、融合与预算 |
| 包外层与 shared models（下列清单） | 8 | 1 | 共享身份、deadline、PG/receipt 与 schema |

```text
src/app/__init__.py
src/app/modules/__init__.py
src/app/models/__init__.py
src/app/models/embedding.py
src/app/models/deadline.py
src/app/models/db/__init__.py
src/app/models/db/deadline.py
src/app/models/db/pgvector.py
src/app/models/db/pgvector_schema.sql
src/app/modules/4_retrievalAndFusion/migrations/001_authoritative_content.sql
src/app/modules/4_retrievalAndFusion/migrations/002_vector_snapshots.sql
src/app/modules/4_retrievalAndFusion/migrations/003_document_bm25.sql
src/app/modules/4_retrievalAndFusion/migrations/004_faq_authority.sql
src/app/modules/4_retrievalAndFusion/migrations/005_faq_bm25.sql
```

四模块内筛选 `*.py`、`*.sql`，使用 robocopy `/S /XD __pycache__ tests .venv venv .pytest_cache /R:0 /W:0 /XJ`，再复制上述 shared 文件。保留模块1的 `pdfAndDocxExtraction`、`audioTranscriptionAndVideoUnderstanding`、`unifiedDocumentHandoff` 及其数字目录别名；模块4动态依赖模块3，后两者依赖 shared models，不能只取四个 initializer。

未复制 `.env`、凭据、虚拟环境、缓存、测试/夹具、源临时产物、模块5/6或 API 空占位。模块内4个 CLI `__main__` 文件属于原包结构，已保留但未执行。本轮没有新增业务测试或改动业务/API、依赖声明、项目说明。

## 锚点指纹

四个源文件与目标副本均重新计算 SHA256，和先前评估一致。

| 目标文件（源相对路径去掉目标 `src/`） | SHA256 |
| --- | --- |
| [format_routes.py](../src/app/modules/1_documentIngestionAndParsing/format_routes.py) | 7398ED2B127C13DE18B1831FF0FF71A5D548758BF3BCD162ACBEB715560F8FBD |
| [embedding contracts.py](../src/app/modules/3_embeddingAndIndexing/contracts.py) | BC78E1A40245956DFBDA0CF0D2D96C088829DC7C916C98C7C78AAF7EC658A5D4 |
| [retrieval contracts.py](../src/app/modules/4_retrievalAndFusion/contracts.py) | 0A15EBAF7E03291D78900332246733D3EF8BA1BF53A6C74F583A255D48A422A0 |
| [fusion_contracts.py](../src/app/modules/4_retrievalAndFusion/fusion_contracts.py) | F064D594C37A6D67059867314953CD9D8B8810CEB6EB0A1CB56BDDE5E0000ED2 |

## 目标验证及环境

使用 **CPython 3.12.8**。T01 的解释器缺解析依赖，故只借其解释器创建 reuse 自己的 `.venv`；依赖安装与 uv cache 均局限 reuse 的 `.venv`，没有更改 T01。该环境由 Git 忽略，不随提交分发；下列是此次验证环境记录，不是平台依赖锁。

| 依赖 | 验证版本 |
| --- | --- |
| charset-normalizer | 3.5.2 |
| beautifulsoup4 / markdownify | 4.15.0 / 1.2.3 |
| pypdf / python-docx | 6.21.2 / 1.2.0 |
| openpyxl / python-pptx | 3.1.5 / 1.0.2 |
| Pillow / python-dotenv | 12.2.0 / 1.2.2 |
| psycopg / psycopg-binary | 3.3.9 / 3.3.9 |

已通过：

1. `python -B -I` 从目标 `src` 动态装载 **132 个非 CLI 模块路径**，包括数字包和兼容层；断言每个已加载 `app` 模块的 `__file__` 均在目标 `src` 下。未把源目录加入 `sys.path`，未运行源测试。
2. **6 个 SQL 资源**均存在且可按 UTF-8 读取，内容非空；只读资源检查不代表已执行迁移。
3. 142 个复制文件逐一与源计算 SHA256，一致；目标 `src/app` 未产生 `.pyc`。
4. 原样保留源 CRLF 字节，暂存时使用一次性的 `git -c core.autocrlf=false add`，未更改 Git 配置。普通 diff --check 将 CR 视为行尾空白；以 `git -c core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol diff --cached --check` 正确识别 CRLF 后通过，其余默认空白检查仍启用。

动态导入可在具备上述依赖的目标环境复核：从项目根以 `python -B -I -c` 执行下述代码，或将其放入目标忽略目录的一次性脚本。不将验证脚本变为重复的业务测试。

```python
from pathlib import Path
import importlib
import sys
root = (Path.cwd() / "src").resolve()
sys.path.insert(0, str(root))
for path in sorted((root / "app").rglob("*.py")):
    if path.name == "__main__.py":
        continue
    parts = path.relative_to(root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    loaded = importlib.import_module(".".join(parts))
    assert Path(loaded.__file__).resolve().is_relative_to(root)
for name, loaded in tuple(sys.modules.items()):
    if name == "app" or name.startswith("app."):
        assert Path(loaded.__file__).resolve().is_relative_to(root)
```

尚未验证：解析质量、切片业务验收、真实模型 API、限流/超时/UNKNOWN 的集成行为、PG扩展加载/迁移/查询、授权与实时撤权。没有运行源测试、数据库或外部模型服务。以上导入检查只证明此副本在记录环境中的导入闭包。

## 关键入口和适配点

- **解析/切片（#5）**：[模块1入口](../src/app/modules/1_documentIngestionAndParsing/__init__.py) `convert_file(path, *, format=None, source=None, business_id=None, version=None, **options)` / `convert_bytes(data, *, format, source, business_id=None, version=None, **options)` 返回 HandoffReport；[切片入口](../src/app/modules/2_documentChunking/pipeline.py) `chunk_report(report, *, config=None)` 等返回 ChunkingResult。TXT 默认严格UTF8/BOM优先，自动探测保留警告；切片默认500字符/0重叠/auto。保留来源、诊断和父子关系，partial 不自动发布。
- **稳定身份与修订**：[ContentRecord.from_chunk](../src/app/modules/4_retrievalAndFusion/contracts.py) 显式接收 knowledge_base_id、document_version、chunk_version、完整 parent EvidenceIdentity。交接的 document-1 等为报告局部ID，入库前映射平台稳定ID；模块2 Chunk.version 不能替代两个修订，直接送模块3会报 `Chunk requires document_version and chunk_version`。
- **Embedding（#6）**：[index_chunks / resolve_index_requests / adjudicate_index_request](../src/app/modules/3_embeddingAndIndexing/flow.py) 对接 [RequestAttempt/PG](../src/app/models/db/pgvector.py)，先原子预留持久请求再外发，unknown 不自动重试，pending 重启按 unknown；只有明确 retryable 可重发。已成功receipt而索引写失败，只复用向量补写。真实适配器须实现 document/query roles、版本/维度/指纹与真实 deadline；DeterministicEmbeddingAdapter 仅为测试哈希向量。
- **恢复命名空间**：[index_documents](../src/app/modules/4_retrievalAndFusion/vector.py) 将 document_id 编成 `canonical_json(["retrieval", schema, knowledge_base_id, document_id])`；恢复必须重建同一 namespaced ChunkRecord、scheme与修订，不可直接用未编码的 ContentRecord.to_chunk_record() 查原请求。模块4拒绝隐式长文本转换，修改文本应形成新权威修订。
- **PG（#5–#7）**：最外层 [PostgresFAQBM25RetrievalStore](../src/app/modules/4_retrievalAndFusion/faq_bm25_postgres.py) 的 migrate 继承链为 authority001 → shared pgvector schema → vector002 → docBM25 003 → FAQ004 → FAQBM25 005；分层独立事务。完整 BM25 强制 PostgreSQL17.11/vector0.8.6/pg_search0.26.4，pg_search需预装；源码明确SQL/backend尚未集成验证。共享schema的16000维上限不代表ANN上限，模块4 ANN最多2000维。
- **授权检索（#7）**：[RetrievalService.query](../src/app/modules/4_retrievalAndFusion/service.py) 接收 query 与 keyword-only knowledge_base_ids、authorization、conditions、snapshot_ids、config、exact_terms、remaining、body_dedup_prover。由 [prepare/publish/pin/read](../src/app/modules/4_retrievalAndFusion/postgres.py) 固定明确内容修订和一次查询scope；授权/快照过滤在召回内部先于top-K。AuthorizationScope只给KB会放行文档与FAQ，平台应分别给显式范围，空tuple拒绝。旧快照不能替代当前ACL；查询恢复、引用/下载和历史读取仍需当前权限复核。保留complete/partial/incomplete及逐路状态，禁止全失败伪装成功空结果。

源依赖清单范围、托管/OCR路径和目标真实集成验收继续以 [复用评估](reuse-assessment.md) 为准。后续实施需在目标依赖声明中明确解析/PG依赖并验证干净安装；本次按基础准备范围未改项目依赖声明。
