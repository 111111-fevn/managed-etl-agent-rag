# 双轴审查修复验证

本记录只描述固定 review BASE `c1591a123f457529cac22120b57d60d4a94c94eb`、HEAD `ec47b7f446eba52091740b04573eb0337df9020f` 后的六类修复，不改写 T04/T05/T06 的历史验收数字。实现位于独占 `impl/review-fixes` 工作树。

## 环境与边界

- 使用现有 Python 虚拟环境、真实 PostgreSQL（127.0.0.1:55432）、pgvector、pg_search/BM25 与真实 BGE-M3 TEI（127.0.0.1:18081）；独立数据库仅为 `knowledge_review_test`，未访问正式库或协调者的 integration 测试库，未 drop 数据库。
- 本树 ignored 运行器只读取根 ignored 数据库配置构造 conninfo，设置本树 `src` 为 PYTHONPATH；使用既有完整 tokenizer 与根临时目录，不重建服务、不下载模型、不改只读复用源。
- HTTP/worker 使用真实 PostgreSQL 与 embedding；只有 Chat 为无密钥 chat-only 协议 fixture。未验证真实 Chat 可用性、答案质量、实际供应商 usage 或费用，不索取凭据。没有前端业务修改，未重复 build/浏览器验收。

## 发现、红绿与修复

| 发现 | 红阶段证据 | 修复及绿阶段证据 |
| --- | --- | --- |
| Settings 空/非正退避及非有限超时 | 真实构造 Settings：原实现 6 failed、7 passed；空/负/零退避和三个正 infinity 被错误接受 | 非空且逐项正整数退避，三个 timeout 必须有限且为正。13 个 Settings 用例覆盖 NaN、正负 infinity、合法值；不需数据库替身 |
| 首发与重放 SSE 顺序 | 重放先 citations 后 delta，被完整有序序列断言捕获 | 首发检查 meta→delta+→citations→done，重放检查 meta→delta→可选 citations→done；失败仍单 error，资料不足无空 citations |
| 重复 tokenizer/潜在隐式截断 | 给真实 tokenizer 保存 truncation=16、padding=32 后，经公开导入与真实 worker/TEI 原实现失败 embedding_unknown | 导入和问答共用按路径缓存的 counter，显式 no_truncation/no_padding，完整输入计数；回归 ready、多切片各≤480 token、70 次原文全部保留。真实 TEI 上限仍512。根实际 tokenizer 的 configured/full 计数均为3003，没有声称根 JSON 原先存在512截断 |
| UNKNOWN 被预算收口掩盖 | deadline/attempt 耗尽×failed/retryable 四组合原实现均在执行者仍活时错误改为 failed | 非阻塞 task guard→文档/任务行锁→源 KB guard；活执行者跳过。退出后依据 pending/unknown 及持久 adjudication intent 保留 awaiting_adjudication。耗尽预算仍能安全裁决；retryable 不重新打开执行，不刷新 deadline/attempt。真实恢复组15 passed/50.05s，包含既有取消不等待、部分裁决崩溃恢复 |
| Prompt 裁剪丢失唯一支持 | 数量限制和 token 预算两例：原候选充分但实际仅保留不覆盖声明，原实现错误调用 Chat | v2 对实际发送文本（含 span 截取）重判；保存 prompt_text 与原检索判断，实际不足统一提示、无 Chat 调用、无引用、无受限提示。两例只用两份文档，数量配置为1；token 例断言实际发生 span 截取 |
| 终态落库瞬时失败丢失原结果 | 真实 PG sequence+trigger 首次 INSERT 失败，原实现仅 error、无 done | 同 request/outcome/payload/答案/完整审计快照最多3次本地幂等写入，间隔50/100ms，不再调用模型。真实提交后丢失确认的 SQL 边界回归也通过，仅认可完全相同的已提交事件和原子审计投影。持续 trigger 失败断言恰好3次、单 error、无 done、无成功缓存 |

UNKNOWN 的组合故障具体为：**真实 TEI 调用后的 receipt 持久化边界阻塞，执行者仍活**，此时强制 lease 过期并耗尽 deadline 或 attempt；不是供应商网络 socket 尚未返回的中途故障模拟。断言一次 embedding 请求、无二次调用/发布、UNKNOWN 期间 profile 依赖保留、裁决后预算不重开。不能从预算耗尽推断未计费或成功。原有持久裁决意图与当前身份/管理范围复核沿用，取消路径不等待 task guard。

终态补偿只在进程存活时保存原结果，不引入新分布式队列；持续数据库故障时不能强写同一数据库，崩溃后仍可 interrupted。整个流只启动一次终态写入流程，补偿耗尽后清理不会再生成 cancelled 等不同结果。

## 最终回归

问答 HTTP 定向整组（新增提交确认丢失用例之前）32 passed/114.99s；提交确认丢失单独1 passed/6.33s。Prompt/终态第一轮定向绿5 passed/23.23s。

最终完整回归：`python .review_checks.py` 在独占 `knowledge_review_test` 上 **93 passed in 220.25s (0:03:40)**，退出码0；包含所有原测试及本轮22个新增参数化用例。`python -m compileall -q src tests` 通过，`git -c core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol diff --check` 通过。第一次全套启动后在最终 diff 复核时停止，以补充“终态补偿耗尽后禁止清理另写结果”的保护与次数断言；随后运行时中断丢失 job 登记，未将无可取结果的运行计为通过。最终重跑使用 ignored 持久日志记录上述实际结果。

配套更新 ADR 0005、ADR 0006、问答说明及 README 的专用测试库/真实 TEI/tokenizer 要求。测试数据库白名单只最小增加 `knowledge_review_test`，没有允许任意数据库。最终检查 integration tip 仍为 `ec47b7f446eba52091740b04573eb0337df9020f`，执行 merge 返回 Already up to date；无新增业务变化，不重复全测。测试结束后 review 库其他连接数0、故障注入触发器数0，无本轮临时 Python 服务残留。
