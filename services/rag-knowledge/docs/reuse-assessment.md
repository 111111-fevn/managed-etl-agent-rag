# 复用核实与实施边界

状态：只读静态核实，未执行源测试，未复制业务代码。此说明区分“源码存在”“能力可复用”与“在本项目运行通过”，三者不等同。

## 1. 复用约束与核实基线

源目录：`<upstream-rag-core>`。所有适配必须先复制到本仓库后进行；不得在源目录安装、运行生成缓存、修改配置、构建或写入文件。目标项目独立运行，不以访问源目录作为运行时依赖，不复制 `.env`、密钥、`.venv`、生成缓存或工作区临时产物。

本次读取时源 HEAD 为 `8cb5f888698039d6372392b430ec42c8495ccd4b`。该值只标识提交，不能保证工作区无未提交变动；下列 SHA256 为实际读取文件指纹，后续复制前应重新核对。

| 源内相对路径 | SHA256 |
| --- | --- |
| app/modules/1_documentIngestionAndParsing/format_routes.py | 7398ED2B127C13DE18B1831FF0FF71A5D548758BF3BCD162ACBEB715560F8FBD |
| app/modules/3_embeddingAndIndexing/contracts.py | BC78E1A40245956DFBDA0CF0D2D96C088829DC7C916C98C7C78AAF7EC658A5D4 |
| app/modules/4_retrievalAndFusion/contracts.py | 0A15EBAF7E03291D78900332246733D3EF8BA1BF53A6C74F583A255D48A422A0 |
| app/modules/4_retrievalAndFusion/fusion_contracts.py | F064D594C37A6D67059867314953CD9D8B8810CEB6EB0A1CB56BDDE5E0000ED2 |

## 2. 能力矩阵

| 领域 | 已见源码能力 | 本平台仍须补齐 |
| --- | --- | --- |
| 文档解析 | convert_file / convert_bytes、统一文档交接、格式路由、来源定位、解析诊断 | 上传/批量任务、文件与业务元数据、范围控制、UI、失败恢复 |
| 分块 | auto/fixed/structured/parent_child，字符或外部分词计数，表格与来源处理 | 平台默认配置、切片编辑版本、管理台账、重建编排 |
| Embedding 与索引 | 适配器契约、批次、限流、重试、receipt 与 UNKNOWN 恢复、PG 后端 | 真实远程 embedding 适配、模型配置、可部署流程 |
| 检索融合 | 文档/FAQ 各自向量和全文四路，RRF/加权融合、快照、预算、父片扩展、去重/MMR | 从用户身份计算授权范围、业务充分性评估、前端检索和错误反馈 |
| 权限 | AuthorizationScope 与 ReadScope、在召回内部缩小范围、不可读/不存在统一不可用 | 用户/部门/角色映射、四维 OR、RBAC、管理/运营范围、实时撤权 |
| FAQ | 独立 FAQ 身份、标准问答/变体、来源元数据、独立授权检索 | 聚类挖掘、审核、生命周期、FAQ 快速答案缓存和治理 UI |
| 最终问答 | 查询证据可供后续编排 | Prompt、真实聊天服务、多轮依赖、SSE、最终引用、历史撤权 |
| 平台运营 | 底层诊断及检索结果 | 会话采集、问答审计、PV/UV、Token、排行榜、看板、缺口与补充任务 |
| Web 平台 | API 和后续模块存在空占位 | FastAPI 应用、完整 API、Vue 控制台、部署与演示 |

`DeterministicEmbeddingAdapter` 是测试用哈希向量，不提供语义 embedding。模块 5/6 的占位不等于已有上下文构建、重排模型或生成服务；MMR 是多样性后处理，不等于 cross-encoder 重排。

## 3. 源接口语义须保留

源查询入口为 `RetrievalService.query` 的查询/知识库/authorization/conditions/snapshot/config/预算语义，返回 `RetrievalResult`。保留内容身份、快照、逐路状态、候选/融合贡献及后处理状态；不改成将全量授权切片传入内存检索。

- `AuthorizationScope` 是调用方已经确认的可见范围，不是身份认证或四维权限决策器。只限定知识库可能同时放行文档和 FAQ；平台必须分别明确文档和 FAQ 范围，空集合代表无权。
- `conditions` 是只能继续收窄的业务过滤；它不能替代服务端身份、也不能把 OR 授权错误改成 AND。
- `read(identity, scope)` 对不存在、不可见、无权均可返回 None；普通用户不从该结果探测受限存在。
- 源快照冻结内容/当时 scope，不保证平台权限永不改变；当前 ACL/身份/状态仍须复核。
- 源分数契约明确 scores are not correctness probabilities；保留 raw_score、metric、normalized_score、contribution，另做可回答性和 FAQ 匹配标定。
- 源 FAQ 的 source 元数据不建立自动文档 ACL 继承。源文档撤权/删除不自动改变独立 FAQ；原文来源展示另行鉴权。
- complete/partial/incomplete 与逐路 success/empty/failed/timeout/not_executed 必须保留；失败不得伪装 complete-empty。

## 4. 复制闭包建议

实施时以导入分析和测试核实闭包，至少包括模块 1–4 完整包结构及其内部资源、迁移，和以下共享依赖：

- `app/models/embedding.py`。
- `app/models/deadline.py`、`app/models/db/deadline.py`。
- `app/models/db/pgvector.py`、`app/models/db/pgvector_schema.sql`。
- 模块 4 的 migration 001–005 及其导入的公共组件。

上述路径是静态审计识别的复制候选；最终以实际 import/迁移验证为准，不因只复制四个目录而遗漏公共 SQL/模型/资源。数字开头的模块目录保留源既有装载结构，不能随意改名导致导入断裂。相关解析与检索测试可以复制后在目标运行，不把测试夹具当业务运行模式。

## 5. 解析路由

单独上传的必需文件优先沿用源本地解析能力；需要 OCR 或源指定托管处理的路由依实际配置执行。源 ZIP 中部分 PDF/DOCX/XLSX/PPTX/HTML/MHTML 条目使用 MinerU 托管路径，保留这一行为，不宣布整个解析体系完全离线。

本平台强制验收 PDF/MD/DOCX/TXT。额外格式和 ZIP 没有自动成为产品承诺；浏览器目录拖拽展开文件，与压缩包托管路由不同。扫描 PDF、空文本层或局部缺失必须有可诊断结果，非空文本层也不保证解析完整。

解析配置可能需要 STEP_API_KEY/STEP_BASE_URL/STEP_MODEL/STEP_ASR_MODEL/MINERU_API_TOKEN 等源选项；只列配置项，不索取或复制真实凭据。服务方、外发数据及留存策略在部署环境说明中核实。

## 6. 依赖与部署核实

Python 目标版本至少 3.11。源 requirements 当前列：charset-normalizer>=3.4,<4；beautifulsoup4==4.15.0；markdownify==1.2.3；pypdf==6.21.2；python-docx==1.2.0；openpyxl==3.1.5；python-pptx==1.0.2；Pillow==12.2.0；python-dotenv==1.2.2；psycopg[binary]>=3.2,<4。该清单不是新平台完整依赖锁；FastAPI、前端、真实模型适配等依赖仍需实施确定。

源全文检索静态约定组合：PostgreSQL 17.11、pgvector 0.8.6、pg_search 0.26.4，对应源记录 commit `727a888fd2801f013d765b1936c6e8eb3a3edf15`。不能据此宣称宿主机、Docker 镜像、SQL 或 Windows/Linux 构建组合已验证；必须在目标环境记录实际版本及真实检索结果。

## 7. 后续必须形成的证据

1. 副本脱离源路径可导入、安装和启动，源文件指纹保持不变。
2. PG 扩展构建/加载、迁移、全文与向量路由实际查询可运行。
3. 四种格式和 OCR 样本解析/定位准确，失败不会上线半成品。
4. 真实 embedding/chat 的接口、维度、流式、取消、usage 与故障分类正确。
5. 授权范围、引用/下载、历史、FAQ 缓存与流式撤权均通过接口验收。
6. 源测试在副本中执行，并区分确定性适配测试与真实服务集成测试；静态源码中的测试存在不等于通过。
7. 两条业务演示、指标复算、任务恢复、备份恢复及性能基线有可重现记录。

当前本说明不填任何测试通过数、召回率、并发或耗时结论。
