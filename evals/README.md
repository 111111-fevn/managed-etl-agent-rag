# A/B 对比评测套件（生成准确率 + RAGAS 检索质量 + Langfuse 轨迹）

本目录提供三层评测脚本，用于量化评估“无知识库基线（`none`）”与“开启 RAG 知识增强（`external_rag`）”的效果差异：

1. **ETL 计划生成 A/B 对比评测**（[run_generation_comparison.py](run_generation_comparison.py) / [run_real_domain_eval.py](run_real_domain_eval.py)）：
   - `run_generation_comparison.py`：基于 20 个标准测试用例（MySQL 7 + PostgreSQL 7 + CSV 6），对比无 RAG 与开启 RAG 下的**首次生成通过率**、**自动修复后通过率**、**平均检索耗时**与**知识引用分布**；同时验证敏感凭据拦截与跨租户零泄漏。
   - `run_real_domain_eval.py`：连接本地 Docker Compose 真实服务栈与在线大模型（如 DeepSeek）+ BGE-M3 向量检索，支持 10 例多行业真实业务口径（`domain10`，含报错后二次定向检索）与 20 例标准集（`standard20`）的端到端对比。
2. **RAG 检索质量与 RAGAS 评测**（[ragas_eval.py](ragas_eval.py)）：
   - **离线检索指标（无需外部 API Key）**：自动计算上下文覆盖率、领域关键词 `Hit@K`、`MRR`、目标表结构召回率与平均检索耗时；
   - **在线裁判打分（可选）**：配置 `RAGAS_LLM_*` 与 `RAGAS_EMBEDDING_*` 并安装 `pip install -e "./evals[ragas]"` 后，自动运行 RAGAS（`ContextPrecision`、`ContextRecall`、`Faithfulness`）。
3. **Langfuse 执行轨迹与实验导出**（[langfuse_eval.py](langfuse_eval.py)）：
   - 默认在本地生成脱敏后的 `langfuse_export.json`（含 `none` 与 `external_rag` 两组实验指标）；
   - 当配置 `LANGFUSE_ENABLED=true` 与对应密钥后，可将评测集与逐例得分一键推送至 Langfuse 看板。

## 快速运行

```powershell
# 1) 本地离线冒烟对比（无需 Docker、无需大模型 API Key，自动标记 real_model=false）
python evals/run_generation_comparison.py --mode controlled-demo --run-id demo-local
python evals/ragas_eval.py --run-dir evals/reports/demo-local
python evals/langfuse_eval.py --run-dir evals/reports/demo-local

# 2) 真实大模型多行业口径评测（需启动 Docker Compose 服务栈并在 .env 配置真实模型）
python evals/run_real_domain_eval.py --suite domain10 --run-id real-domain10
python evals/ragas_eval.py --run-dir evals/reports/real-domain10

# 3) 标准 20 例 HTTP 接口对比模式
python evals/run_generation_comparison.py `
  --mode http `
  --etl-url http://127.0.0.1:8000 `
  --fusion-url http://127.0.0.1:18100 `
  --tenant-slug demo `
  --username security_checker `
  --password "<bootstrap-password>" `
  --model-profile-id default `
  --bindings-file "<path-to-bindings.json>"
```
