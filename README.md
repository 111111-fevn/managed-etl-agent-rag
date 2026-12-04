# 企业级 ETL 智能开发平台（RAG 知识增强与自动修复）

面向 **MySQL / PostgreSQL / CSV 到 Apache Doris** 数据入仓场景的智能 ETL 开发平台。通过独立的 **RAG 检索增强网关**（`fusion-orchestrator`），将 **ETL 任务管控后端**（`etl-control-plane`）与 **多租户知识库**（`rag-knowledge`）解耦串联，解决大模型在企业数仓场景下“不懂内部业务口径、猜错表结构字段、违反引擎类型约束”的核心痛点，并提供完整的 A/B 对照评测、RAGAS 检索评估与 Langfuse 链路追踪闭环。

> **面试备战文档（针对【AI 应用开发岗】推荐阅读顺序：先抓 `1 -> 3 -> 5 -> 7`，`2/4/6` 了解业务边界防追问即可）**
> 1. [电商数仓包装指南](docs/电商数仓包装指南.md)：AI 应用岗简历定稿（版本 A）、45 秒 Agent/RAG 主场开场白与业务映射
> 2. [术语对照与避坑指南](docs/术语对照与避坑指南.md)：统一全套数字与边界底账，把生僻概念换成顺口大白话
> 3. [Agent与RAG基础指南](docs/Agent与RAG基础指南.md)：核心必考！LangGraph 状态机、结构化 JSON 控制、混合检索、RAG vs 微调/128K、RAGAS 结构化评测踩坑
> 4. [业务工作流与调度指南](docs/业务工作流与调度指南.md)：吃透高危写库 Agent 与通用问答 Agent 的核心差异及确定性兜底边界
> 5. [通用简历与高频面试问答](docs/通用简历与高频面试问答.md)：覆盖多租户隔离、敏感脱敏、权限缓存与向量降级等 16 道 AI 工程细节题
> 6. [数仓与大数据速成指南](docs/数仓与大数据速成指南.md)：20 分钟了解 Doris/SeaTunnel 背景常识，附“把话题拉回 AI 主场”控场答法
> 7. [二三面连环追问模拟卷](docs/二三面连环追问模拟卷.md)：8 大核心专题（含 `67/128` 错题归因、防时间穿越、跨天取消单等压轴题）实战对练

---

## 一、系统整体架构

三个核心服务职责单一、边界清晰：**ETL 后端专注计划校验、审批与任务执行**，**知识库专注多租户混合检索**，所有跨服务的表结构同步、权限校验、知识召回与上下文注入均收敛在中间层网关 `fusion-orchestrator` 中完成。

```mermaid
flowchart LR
    User["开发者 / 评测脚本"] -->|1. 登录并提交自然语言同步需求| Gateway["fusion-orchestrator :18100<br/>RAG 检索增强网关 & 工作台"]

    subgraph EtlService["ETL 任务管控服务 (etl-control-plane)"]
        EtlApi["etl-api :8000<br/>FastAPI + LangGraph 状态机"]
        EtlWeb["etl-web :8080"]
        EtlDB[("PostgreSQL + Redis")]
        EtlWeb --> EtlApi
        EtlApi --> EtlDB
    end

    subgraph RagService["多租户知识库服务 (rag-knowledge)"]
        RagApi["rag-api :18000<br/>项目级知识索引接口"]
        RagWeb["rag-web :15173"]
        RagDB[("PostgreSQL 17 :55432<br/>pgvector 向量 + pg_search BM25")]
        RagEmb["rag-embedding :18081<br/>BGE-M3 向量服务 (可选)"]
        RagWeb --> RagApi
        RagApi --> RagDB
        RagApi -.向量化.-> RagEmb
    end

    subgraph EvalObs["评测与链路追踪"]
        Evals["evals/<br/>A/B 对比 + RAGAS + Langfuse"]
        Langfuse["Langfuse :13000<br/>(可选观测面板)"]
    end

    Gateway -->|2. 校验项目权限 & 增量拉取脱敏表结构/规则| EtlApi
    Gateway -->|3. 幂等写入切片 / 多租户混合检索| RagApi
    Gateway -->|4. 注入精选参考片段 (<=12条) 驱动生成或修复| EtlApi
    Gateway -.异步上报执行耗时与命中轨迹.-> Langfuse
    Evals -->|无 RAG vs 开启 RAG 对照评测| Gateway
```

---

## 二、核心工程设计亮点

### 1. 面向结构化数仓场景的分层切片与混合检索
- **按业务语义切分而非按字数硬切**：数据源表结构按“单表 Schema 卡片”切分（超大宽表自动按列分页并保留表头上下文），校验错误码手册按“单个错误码排障卡”切分，配合业务指标口径词典与 Doris/SeaTunnel 引擎规范，共维护 5 类结构化知识。
- **多路召回 + RRF 融合 + 类别保底均衡**：结合 `pg_search` BM25 全文检索、`pgvector`（BGE-M3）语义向量检索与“SQL 表名/列名 + 中文业务词条（`【...】`）”精确匹配，经倒数排名融合（RRF）与最大边缘相关（MMR）去重后，再执行**按类别保底均衡**，防止高频业务词典挤占全部 Top-K 名额而漏掉关键表结构或引擎规则。

### 2. 大模型不直接碰库：结构化 JSON 校验 + 报错二次检索修复
- **先生成中间计划，再做代码级静态校验**：大模型只负责把自然语言需求翻译为结构化 JSON（`EtlPlan`），由后端 Python 校验器逐项检查表白名单、字段覆盖率、源/目标类型兼容性、可空列非空约束（`not_null`）和运行行数/字节上限；检索到的知识仅作为提示词参考，绝不能绕过代码校验规则。
- **报错定向二次检索（Self-Repair）**：若首次生成的配置未通过静态校验（如漏配 `nullability` 或超出资源上限），网关会自动提取失败项、错误码及候选计划中的字段名，定向召回对应的排障手册发起自动修复（最多重试 2 次，且严禁自动篡改源表、目标表等核心业务意图）。

### 3. 多租户硬隔离、短时权限缓存与敏感信息拦截
- **数据库级多租户隔离**：知识库通过数据库 `CHECK` 约束与 SQL `WHERE` 条件严格限制查询范围，仅返回当前 `(tenant_id, project_id)` 专属知识及平台公共只读规则，杜绝跨租户串数据。
- **会话透传 + 短时权限缓存**：网关透传用户真实登录 Cookie 向 ETL 后端核验项目权限；同时对权限校验结果做基于 `SHA-256(Session)` 的短时内存缓存（默认 10 秒，退出登录立即失效），兼顾安全性与高频检索低延迟。
- **三道敏感信息过滤**：导出端自动剔除样本行与密钥引用；知识入库与网关组装前均对正文及元数据递归扫描连接串、私钥、API Key、密码赋值等特征，命中即拦截；ETL 后端仅落盘引用片段的 SHA-256 指纹用于审计追溯。

### 4. 核心校验严拦截、非核心依赖稳降级
- **核心边界严进严出**：未登录、越权访问其他租户项目、手工词典试图覆盖系统同步的表结构、或内容命中密钥特征时，直接返回 `401 / 403 / 409 / 422` 拒绝执行。
- **外围故障优雅降级**：当 RAG 知识库网络超时或 Langfuse 监控不可达时，网关自动降级为空参考继续完成 ETL 计划生成，并在 `retrieval_trace` 中明确标记降级原因，避免外围波动阻塞主业务。

---

## 三、目录结构与服务端口

```text
managed-etl-agent-rag/
├── docs/
│   ├── 电商数仓包装指南.md          # 1. 电商数仓视角包装指南（简历模板、45秒开场与电商高频追问）
│   ├── 术语对照与避坑指南.md        # 2. 生僻术语大白话对照 + 全套统一数字与边界底账表
│   ├── Agent与RAG基础指南.md        # 3. 基础 Agent 与 RAG 通用原理必补指南（结合本项目答法）
│   ├── 业务工作流与调度指南.md      # 4. 核心业务难题、数据结构、工作链与调度深挖指南
│   ├── 通用简历与高频面试问答.md    # 5. 通用版简历模板与 16 道系统工程细节追问 Q&A
│   ├── 数仓与大数据速成指南.md      # 6. 零基础30分钟速成：必补的5个数仓与Doris/SeaTunnel常识
│   └── 二三面连环追问模拟卷.md      # 7. 二面/三面高压现场：8组多轮连环追问与终极压轴模拟卷
├── scripts/
│   ├── init_fusion_env.py              # 一键生成本地随机开发密钥 .env（不提交 Git）
│   └── sync_upstreams.ps1              # 模块源码同步维护脚本（可选）
├── services/
│   ├── knowledge_contract_common.py    # 跨服务共享的长度约束、类别常量与敏感凭据扫描规则
│   ├── etl-control-plane/              # ETL 任务生成、静态规则校验、审批与 SeaTunnel/Doris 执行管控
│   ├── rag-knowledge/                  # 多租户混合检索知识库（PG17 + pgvector + pg_search BM25）
│   └── fusion-orchestrator/            # RAG 检索增强网关（增量游标同步、权限缓存、混合检索代理、工作台 UI）
├── evals/
│   ├── run_generation_comparison.py    # 标准 20 例（无 RAG vs 开启 RAG）A/B 对比评测
│   ├── run_real_domain_eval.py         # 真实大模型 + 多行业业务口径端到端评测（含报错二次检索）
│   ├── ragas_eval.py                   # 离线检索指标（Hit@K / MRR）+ 在线 RAGAS 裁判评分
│   └── langfuse_eval.py                # Langfuse 实验数据集与逐例得分导出/推送
├── compose.yaml                        # Docker Compose 统一编排（按内部子网隔离，支持可选 profile）
└── pyproject.toml                      # 根目录统一 Pytest 测试配置
```

| 服务模块 | Compose 服务名 | 本机映射端口 | 说明 |
|---|---|---:|---|
| **RAG 检索增强网关 & 工作台** | `fusion-orchestrator` | **`18100`** | 增量同步、检索增强代理、可视化调试工作台 `/`、接口文档 `/docs` |
| ETL 管控后端 API | `etl-api` | `8000` | 自然语言工作流、规则校验、审批与任务管控 API |
| ETL 管控前端控制台 | `etl-web` | `8080` | ETL 可视化管理界面 |
| RAG 知识库 API | `rag-api` | `18000` | 知识库管理接口 + `/api/managed-knowledge/*` |
| RAG 知识库前端 | `rag-web` | `15173` | 知识库文档与权限管理界面 |
| RAG 数据库 | `rag-postgres` | `55432` | PostgreSQL 17 + `pgvector` + `pg_search` |
| 本地向量模型服务 | `rag-embedding` | `18081` | 可选 `--profile embedding`（本地 BGE-M3 TEI） |
| 本地 Langfuse 看板 | `langfuse` | `13000` | 可选 `--profile observability` |

---

## 四、快速启动指南

1. **生成本地随机密钥配置 `.env`**（已在 `.gitignore` 中忽略，不会泄露明文）：
   ```powershell
   python scripts/init_fusion_env.py
   ```
   > 如需启用在线大模型（如 DeepSeek），在 `.env` 中填入 `DESIGN_MODEL_BASE_URL=https://api.deepseek.com`、`DESIGN_MODEL_API_KEY`、`DESIGN_MODEL_NAME=deepseek-chat` 即可。

2. **一键启动核心服务并初始化演示账号**：
   ```powershell
   docker compose up -d --build
   # 初始化 demo 租户与演示角色账号（初始随机密码保存在 .runtime/etl/bootstrap-demo.json）
   docker compose exec -T etl-api python -m app.bootstrap
   ```
   如需同时启动本地 BGE-M3 向量服务或 Langfuse 链路观测面板：
   ```powershell
   docker compose --profile embedding --profile observability up -d
   ```

3. **打开浏览器体验**：
   - 检索增强工作台与 Swagger 文档：`http://127.0.0.1:18100/` 、`http://127.0.0.1:18100/docs`
   - ETL 管控台：`http://127.0.0.1:8080/`
   - 知识库管理端：`http://127.0.0.1:15173/`
   - Langfuse 观测台（开启 `observability` 时）：`http://127.0.0.1:13000/`

---

## 五、运行测试与 A/B 对比评测

### 1. 本地自动化单元测试与集成测试
在仓库根目录直接执行：
```powershell
pytest -q
```
覆盖多租户检索隔离、敏感凭据拦截、增量游标同步、旧表切片自动清理、短时权限缓存与登出失效、类别保底均衡及网关超时降级等全部核心逻辑。

### 2. 零依赖离线冒烟评测（无需 Docker 与 API Key）
快速验证 20 个标准同步用例在“无 RAG”与“开启 RAG”下的完整流程、自动修复与评测报表生成（报告自动标注 `real_model=false`）：
```powershell
python evals/run_generation_comparison.py --mode controlled-demo --run-id demo-local
python evals/ragas_eval.py --run-dir evals/reports/demo-local
python evals/langfuse_eval.py --run-dir evals/reports/demo-local
```

### 3. 真实大模型 + BGE-M3 混合检索对比评测（`real_model=true`）
启动 Docker Compose 服务栈并在 `.env` 配置真实大模型与向量服务后，一键运行多行业业务口径对比（电商 GMV、SaaS MRR、物流履约、财务总账、CRM 主数据）：
```powershell
python evals/run_real_domain_eval.py --suite domain10 --run-id real-domain10
python evals/ragas_eval.py --run-dir evals/reports/real-domain10
python evals/langfuse_eval.py --run-dir evals/reports/real-domain10
```
评测报告输出在 `evals/reports/<run-id>/` 下，包含 `comparison_report.md`、`ragas_report.md`、`traces.jsonl` 与 `langfuse_export.json`。
