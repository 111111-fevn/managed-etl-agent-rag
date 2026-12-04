# T13 FAQ 直答与缓存验证（GitHub #15）

验证日期：2026-11-15。实现基线：`fd1bdf381e84fc387fb95e19b6685812cf9a1a88`，分支 `implement/issue-15`。本记录只覆盖 #15；未推送、未关闭工单。

## 环境与证据边界

- Windows；共享 Python 虚拟环境与前端依赖，工作树独立运行。
- 真实 PostgreSQL / pgvector / pg_search，全部清库操作只使用独占的 `knowledge_t05_test`，未接触其他库。
- 真实本机 BGE-M3 TEI：`http://127.0.0.1:18081/v1`，请求模型 `bge-m3`，返回模型 `/model`，1024 维。
- 语义标定和语义 HTTP、浏览器直答均真实调用 embedding。浏览器与语义直答测试的 Chat URL/model 未配置；直答不依赖 Chat 配置。
- 缓存关闭后的普通 RAG 和既有幂等回归使用本地 Chat 协议 fixture，仅证明协议、授权和调用记录，不代表真实 Chat 答案质量验收。当前环境没有真实 Chat 配置，这项验收仍未完成。

## 实现契约

精确规则 `faq-normalized-nfkc-casefold-v1` 对标准问题及变体做 NFKC、casefold、去空白与尾部问句标点规范化。当前可读 FAQ 中有且只有一个匹配才直答。精确路径不请求 embedding 或 Chat。

语义规则 `faq-bge-m3-1024-cosine-v1` 使用 FAQ 向量路由的原始余弦，阈值 `0.86`，前两条不同 FAQ 候选差距至少 `0.04`，并要求型号标识与否定词集合和某个标准/相似问题一致。规则只对 `bge-m3` / 1024 生效；其他 embedding 配置走普通检索。此规则不使用 RRF/归一化融合分数作为概率。

版本方案标识：`scheme:v2:9c356612b3a67bdcd384fc33a992e8b011235ed0d4f7ece8c63cbda35e539e2f`。终态和审计记录规则版本、方案标识、原始分数、独立 embedding/chat 用量与耗时；模型回执记录请求和返回模型。语义直答每次重新 embedding，不宣称零模型成本，也不保存语义答案文本。

迁移 `0018_faq_cache.sql` 只保存问题键、FAQ id、FAQ version 与规则版本，不保存答案。缓存命中仍从当前权威版本读取答案，应用当前身份、FAQ 独立 ACL、发布/启用状态和版本。输出按 512 字符分批，在答案批次、引用与 done 前复验；成功终态后才写版本定位缓存。改版不能读取旧答案，停用/撤回/删除不能靠旧定位条目绕过权威状态。FAQ 来源文档权限不替代 FAQ 自身权限。

缓存开关要求独立的 `faq:cache` 和当前维护范围、revision；只有 `faq:update` 不能切换缓存。关闭只停止直答，FAQ 保留授权检索。启用开关要求 `faq:update` 和当前维护范围、revision，关闭后 FAQ 不可读。工作台显示精确/语义/普通检索路径与缓存命中标签，保留可再次核权打开的 typed FAQ 引用。单个逻辑请求沿用唯一终态，重试不新增命中终态或模型调用。

## 真实语义标定

固定标准问题“AX-100 何时清洁”、变体“AX-100清洁周期”；每条分数为对这两个真实向量的最大余弦。14 次单输入 embedding（2 条基准 + 12 条探针）合计 7072 ms。一次批量 14 条超过本机模型输入限制，因此改为逐条调用。

| 探针 | 预期 | 最大原始余弦 |
| --- | --- | ---: |
| AX-100多久清洗一次滤网 | 直答 | 0.868466 |
| AX-100的清洁间隔是多久 | 直答 | 0.923963 |
| 请问AX-100何时需要清洁？ | 直答 | 0.948147 |
| AX-100应该什么时候清洁 | 直答 | 0.983020 |
| BX-200何时清洁 | 拒绝直答 | 0.854037 |
| AX-100何时更换滤网 | 拒绝直答 | 0.829825 |
| AX-100何时保修 | 拒绝直答 | 0.834797 |
| AX-100清洁时要断电吗 | 拒绝直答 | 0.841646 |
| AX-100不用清洁吗 | 拒绝直答 | 0.874211 |
| AX-100电机温度上限是多少 | 拒绝直答 | 0.672506 |
| 今天的天气如何 | 拒绝直答 | 0.393509 |
| AX-100滤网清洁后如何安装 | 拒绝直答 | 0.738305 |

“AX-100不用清洁吗”高于一条正确改写，证明单一余弦阈值不足。否定词一致约束阻止该误命中，型号一致约束防止跨型号直答。这是有限设备维护样本的标定，不代表通用语义正确率；`0.04` 候选差距是保守歧义门槛，本次单 FAQ 样本不能估计跨 FAQ 误匹配率。扩大业务语料或更换模型后应重新标定并变更规则版本。

## 必要 HTTP 验证与真实延时

`tests/test_faq_cache_http.py` 只有三个业务场景，复用现成 HTTP fixture；另复用既有超长问题和幂等重放两项回归。命令由独立的忽略 runner 注入真实测试 DSN，固定库名 `knowledge_t05_test`；共享 runner 未修改。

```text
python .implementation/run_issue15.py test tests/test_faq_cache_http.py tests/test_chat_http.py::test_question_over_the_token_budget_is_rejected tests/test_chat_http.py::test_repeated_key_replays_one_result -x -s
5 passed in 40.74s

python .implementation/run_issue15.py test tests/test_faq_http.py::test_four_routes_typed_faq_history_does_not_depend_on_sources tests/test_chat_http.py::test_vector_route_failure_is_a_technical_error -x
2 passed in 18.74s

# 最终复审修正：专用缓存能力 + meta.path 契约
python .implementation/run_issue15.py test tests/test_faq_cache_http.py tests/test_chat_http.py::test_authorized_turn_streams_answer_with_typed_evidence tests/test_chat_http.py::test_question_over_the_token_budget_is_rejected -x
5 passed in 46.45s

# 集成回归补修：真实提交丢 ACK + 充分证据缺 Chat + FAQ 兼容
python .implementation/run_issue15.py test tests/test_chat_http.py::test_lost_terminal_commit_ack_recognizes_only_the_original_committed_result tests/test_chat_http.py::test_chat_model_not_configured_fails_required_generation_without_collecting_gap tests/test_faq_cache_http.py::test_semantic_boundary_without_configured_chat tests/test_faq_cache_http.py::test_exact_cache_revalidates_revision_acl_and_switch -x
4 passed in 44.73s
```

最终复审复用上述 HTTP 场景补充：当前维护范围内只有 `faq:update`、没有 `faq:cache` 返回 403；拥有 `faq:cache` 且在维护范围内成功切换，没有读取/维护范围仍返回 404。meta 在确定路径后携带准确 `faq_exact/faq_semantic/retrieval`；路径判定前失败则先补默认 retrieval meta 再 error，每轮只发一个 meta。超长问题旧场景先复现 `KeyError: 'path'`，修正后通过；前端类型检查再次通过。没有重跑浏览器全链。

集成回归发现精确查询新增的连接上下文不兼容既有真实提交丢 ACK 注入代理。先复现该原场景失败（1 failed in 5.98s，SSE 为 meta/error），只将纯读查询改成现有的 `closing(connect(settings))`，完整保留原始真实 PG 提交、原终态匹配和唯一终态断言。旧缺 Chat 测试要求无证据请求在开流前 503，已改为发布真实文档、充分检索后必须生成的场景：单一 meta/retrieval 后 error/model_not_configured、失败终态、无完整答案且不入知识缺口。删除未引用的 `check_chat_ready`，保留路由仍使用的 `fail_before_stream`；同步问答文档中的历史和 FAQ 契约。本次补修未重跑全量、浏览器或前端构建。

覆盖：全角/空白/标点规范化冷命中、热命中、唯一终态重放、跨身份预热不泄露、无管理能力拒绝接口、缓存关闭继续授权 RAG、改版新答案、撤权、停用/再启用、撤回；两条语义正例与型号/条件/否定/无关负例；长标准答案输出过程中停用，后续批次停止、无 done、终态完整答案为空、版本缓存为空，重试仍失败。

下面是该次运行的单次测量，不是统计基准；并行构建等本机负载会影响结果。HTTP 完整耗时从发请求到读取完整 SSE，包含真实 PG 授权、证据和终态持久化。`first_output_ms` 是服务端第一条非空答案 delta 前时间；持久化 `total_ms` 采于终态写入开始，不能冒充完整客户端耗时。

| 请求 | 完整 HTTP ms | 服务端 first_output ms | 终态写入前 ms | embedding 次数 / 模型 ms | Chat 次数 |
| --- | ---: | ---: | ---: | --- | ---: |
| 规范化精确冷请求 | 588 | 250 | 375 | 0 / 0 | 0 |
| 同问题版本定位热请求 | 485 | 203 | 343 | 0 / 0 | 0 |
| AX-100多久清洗一次滤网 | 1358 | 969 | 1156 | 1 / 454 | 0 |
| AX-100的清洁间隔是多久 | 1331 | 1079 | 1204 | 1 / 562 | 0 |

语义正例分别由 provider 报告 10、11 个 input/total token，output_tokens 为 null；没有伪填为零。未请求的精确 embedding/Chat 和语义 Chat 为 `not_requested` / `no_call`，tokens 明确为零。语义负例回退普通检索时，本实现可能进行两次 embedding（语义探测 + 普通检索），该次完整 HTTP 为 2690–2836 ms，两个调用均记录，未隐藏额外成本。

## 浏览器与构建

Edge headless 在独立临时端口运行本分支的生产前端构建与真实 API，已退出服务器。验证冷精确、热缓存标签、完整标准答案、打开 FAQ 原文引用、语义标签、维护界面关闭直答、关闭后 FAQ 仍可搜索；`page_errors=[]`，Chat 完全未配置。

- [精确热命中与 FAQ 引用原文](faq-cache-t13-exact.png)
- [真实语义直答与 FAQ 引用](faq-cache-t13-semantic.png)

`vue-tsc --noEmit` 与 Vite 生产构建通过（1854 modules）。共享依赖通过工作树 junction 使用；esbuild 默认 Windows TEMP 清理曾遇访问拒绝，设置为工作树 `.local/tmp/issue15` 后构建成功。现有大 bundle 警告仍存在。

## 限制

- 真实 Chat 答案质量与完整 RAG Chat 外部验收尚未完成；协议 fixture 结果不替代它。
- 本次延时是有限单次本机样本，语义路径需要真实模型调用，不能宣称端到端毫秒直答或零 embedding 成本。
- 精确匹配为消除多个可读 FAQ 的歧义，会检查当前可读问题集合；缓存为版本定位记录，不承诺大规模 FAQ 的查询复杂度或延时收益。
- 缓存关闭、撤权、正文改版和停用/撤回已有 HTTP 证据；物理删除由 FK cascade 与当前版本/ACL读取约束，本票不增加独立物理删除管理流程。
