# 知识库管理平台接口契约

版本：1.0。状态：设计定版，尚未实现。业务和安全语义以[需求规格](requirements.md)与[架构设计](architecture.md)为准；这里冻结模块交互边界与外部行为，不宣称接口已存在。路径和字段可在实施中兼容调整，不改变业务验收。

## 1. 通用约定

- API 前缀 `/api`，JSON，Bearer JWT；文件上传使用 multipart；问答使用带认证的 fetch SSE。ID 为字符串，时间为带时区 ISO8601。
- 分页列表 `{items: [], total: number}`，`page` 从 1 开始，默认每页 20、最大 100；`q` 是可选搜索。安全裁剪在分页及 total 计算之前执行，不能通过总数泄漏受限存在。
- 错误 `{code, detail, request_id}`；detail 不回显密钥、内部栈或受限资源信息。未登录 401，缺操作能力 403；读取不存在或不可读资源统一 404，管理范围拒绝使用不泄漏资源详情的 403/404 策略。
- 创建返回 201；任务接受返回 202；普通更新返回对象；成功逻辑删除返回 204。逻辑删除使后续读取立即不可用，后台物理清理另行记录。
- 修改正文、ACL、发布状态和管理人时携带 `If-Match` 或等价期望版本；冲突返回 409，不静默覆盖。上传、问答、发布和补充任务支持 `Idempotency-Key`，相同请求重试不重复计数或创建。
- 所有内容相关响应遵守当前读取 ACL；所有治理操作还检查操作能力与管理范围；日志相关响应另外检查运营范围。

## 2. 身份、操作能力与范围

`POST /auth/login` 输入 `username` 和 `密码字段`，返回 `{access_token,token_type:"bearer",expires_at,user}`。`GET /auth/me` 返回当前用户；`POST /auth/logout` 撤销当前登录会话并返回 204。

user：`{id,username,display_name,department_id,role_ids,permissions,enabled,authz_revision}`。JWT 标识身份/会话，不以其中旧部门或角色代替当前权威数据。

功能权限采用“资源:操作”粒度；菜单和按钮映射到相同权限。资源包括 knowledge、faq、gap、analytics、audit、department、user、role、settings、chat；操作按资源实际支持 read/create/update/delete/import/acl/assign/mine/publish/reject/cache/use 等定义。后台逐个端点检查，不用单一“管理员”角色放行全部操作。

ACL：`{global:boolean,department_ids:string[],role_ids:string[],user_ids:string[],revision}`。global 为平台已认证用户公开；默认 false，集合默认空；四维 OR；直属部门精确匹配。ACL 修改通过期望 revision 防止并发覆盖。

管理范围：文档创建人及显式管理人；运营范围：显式分配的用户/直属部门集合，两者不自动生成读取权。范围分配本身属于受控授权操作并留痕。

## 3. 组织和服务设置

| 接口 | 说明 |
| --- | --- |
| `GET/POST /departments`、`PUT/DELETE /departments/{id}` | 部门 `{id,name,parent_id,revision}`；校验循环、成员和子部门约束 |
| `GET/POST /roles`、`PUT/DELETE /roles/{id}` | 角色 `{id,name,permissions,revision}`；在用角色删除先显式处置用户及 ACL 引用 |
| `GET/POST /users`、`PUT/DELETE /users/{id}` | 账号、启用状态、直属部门、角色；创建提供初始 密码字段，更新不回传哈希或密钥 |
| `GET /directory` | 仅授权治理者可用的 ACL 选择目录，返回范围内部门/角色/人员 ID 和必要显示名，不是全平台通讯录 |
| `PUT /users/{id}/operation-scope` | 分配日志运营用户/部门范围；仅具备范围授权能力者可操作，记录前后差异 |
| `GET/PUT /settings` | embedding/chat 独立模型、地址、超时；切片、聚类、缓存、证据充分性规则及版本 |
| `POST /settings/test` | 指定 embedding/chat/解析类型，返回脱敏连接状态、维度/能力及错误码，不回显密钥 |
| `GET /health` | 最小存活状态和应用版本；详细模型/依赖就绪状态仅授权管理员查看 |

设置读取使用 `has_embedding_api_key`、`has_chat_api_key` 等布尔值表示密钥存在，不返回可复用明文或把 `***` 作为更新哨兵。密钥更新显式指定 keep/replace/clear 操作；replace 才附带新值。模型代次/维度变化创建重建任务，不把旧向量当作新模型向量继续查询。

配置中的外部地址只能使用部署允许的服务端点；解析服务相关凭据沿用复制源所需选项，环境变量/安全配置与 UI 设置的优先级在实施说明中唯一规定。

### 3.1 T02 已实现的组织接口

部门、角色、用户 CRUD 已实现；本段为当前实现的细化，其余章节仍按各实施票交付。

- `GET /departments?tree=true` 返回完整树形 `{items,total}`；默认列表支持 `q/page/page_size`。部门创建和更新输入 `{name,parent_id}`，更新另带 `revision`；直属部门为空用 `null`。拒绝自身/下级作为上级（422），有子部门或成员时删除失败（409）。
- 角色创建/更新输入 `{name,permissions}`，更新另带 `revision`。能力来自 `GET /capabilities` 的资源/操作树 `{items:[{id,label,children:[{id,label}]}]}`；此接口检查 `role:read`，不接受通配符或未知能力。角色仍被用户或后续 ACL 引用时不可删除（409）。
- 用户创建输入 `{username,display_name,密码字段,department_id?,role_ids?,enabled?}`，密码至少12位；返回 `{id,username,display_name,department_id,role_ids,enabled,revision,authz_revision}`。更新仅提交字段生效，账号名固定；省略 `role_ids` 保持原分配，显式 `[]` 清空；`department_id:null` 解除直属部门。密码和哈希不出现在用户响应或组织审计中。
- GET 列表检查对应 `资源:read`；POST/PUT/DELETE 分别检查 `资源:create/update/delete`。角色分配另检查 `user:assign`：仅含 `role_ids` 的 PUT 只要求 `user:assign`，与资料修改一起提交时同时要求 `user:update`。创建附带非空角色也必须有 `user:assign`。
- PUT 的 `revision` 放在 JSON；DELETE 通过 `?revision=N` 传入。缺少对象404，版本冲突409，引用冲突409；失败不落业务变更或组织审计。
- 组织写操作在同一串行事务内重查当前会话、启用状态和能力，然后检查版本/循环/引用、保存变更及审计，提交后才返回成功。用户角色、直属部门、启用状态及角色能力变更提升相关用户 `authz_revision`；当前身份仍每次从服务端重读，不依赖 JWT 内旧属性。
- `GET /organization/audits?entity_id=…&page=1&page_size=20` 检查 `audit:read`，返回 `{items,total}`，条目含 `{id,actor_id,actor_name,entity_type,entity_id,action,before_data,after_data,created_at}`。只记录组织变更；与问答审计 `/audits` 的内容/运营范围独立。

前端部门、用户、角色菜单分别使用对应 `read` 能力，按钮使用各操作能力。提交成功、窗口重新激活及403时刷新当前身份。当前组织选项依靠部门/角色读取接口；只有分配能力而无目录读取能力时，选择器由后续统一 `/directory` 联调补齐，T02不扩张普通列表读取权限。

## 4. 知识单元与治理视图

读取投影 document：`{id,title,format,category,acl,enabled,status,published_version,pending_version,chunk_count,updated_at,revision}`。状态区分草稿、准备中、就绪、失败、已删除；`enabled` 与处理状态分别表示是否允许服务。

治理投影 management_document：`{id,created_by,manager_ids,format,processing_status,enabled,acl,revision,can_read,title}`；无读取权时 title 为空，禁止附带内容摘要、文件名或原文件地址。治理者已被授权的最小资源存在信息只用于管理路径，不流入普通问答、搜索或联想。

| 接口 | 语义 |
| --- | --- |
| `GET /documents` | 默认只列当前可读文档 |
| `GET /documents?view=manage` | 管理范围内治理投影；用于定位默认拒绝的导入文档及配置 ACL |
| `POST /documents` | 创建文本知识；输入 title/category/content/acl，返回逐阶段处理任务 |
| `GET /documents/{id}` | 当前可读正文与版本；无权或不存在统一 404 |
| `PUT /documents/{id}` | 更新标题/分类/正文/启用状态；正文更新创建新版本，返回任务及旧可用版本 |
| `DELETE /documents/{id}` | 管理范围+删除操作权；提交逻辑删除并提升授权版本 |
| `PUT /documents/{id}/acl` | 管理范围+ACL 配置能力；无需借正文读取获得管理入口；显式授权并审计 |
| `PUT /documents/{id}/managers` | 显式分配管理人，校验分配能力与资源范围 |
| `GET /documents/{id}/download` | 重新检查当前读取权及文件版本；使用受鉴权下载或短时绑定凭据，不能留下永久公开地址 |
| `GET /documents/{id}/chunks` | 当前可读切片列表 `{id,document_id,document_version,chunk_version,text,order,source}` |
| `PUT /documents/{id}/chunks/{chunk_id}` | 更新切片 text；需操作权+管理范围+读取权，创建派生版本并重新索引 |

source 包含可用的页码、段落、结构路径、上游来源 ID、定位准确性及解析诊断。人工编辑后保留上游关系，但将位置准确性标为派生/失效，不能仍显示为原文精确引句。

## 5. 导入与任务

`POST /documents/import`：多个 `files` 字段，可带 category、ACL JSON 及目录显示分组；返回 202 `{items:[task],total}`。支持 PDF/MD/DOCX/TXT，其他后缀明确拒绝；目录枚举由前端完成，服务器不按客户端相对路径写文件。

任务：`{id,document_id,filename,status,stage,progress,attempt,error_code,error_message,created_at,updated_at}`；filename 仅向原上传者显示其已知文件名；后来分配的治理者还须通过文档读取 ACL 才显示，否则为空。列表、详情和重试响应使用相同投影，不作为受限文档搜索结果。

`GET /tasks`、`GET /tasks/{id}` 仅返回任务归属/管理范围内结果；`POST /tasks/{id}/retry` 与 `POST /tasks/{id}/cancel` 校验能力和期望状态。状态含 queued/parsing/embedding/indexing/ready/failed/cancelled。错误不会把原文片段或密钥作为失败说明返回。

任务幂等、租约、重启恢复、版本切换和删除清理按架构设计执行；“ready”只在完整发布后出现。

## 6. 会话、流式问答与引用

`GET/POST /conversations`、`GET/DELETE /conversations/{id}`；仅本人。会话 `{id,title,updated_at,messages?}`；message `{id,role,content,status,citations,created_at}`，失效生成答复 content 使用通用占位。实际证据依赖闭包存服务端，不向普通用户暴露受限依赖 ID。

`POST /chat` 输入 `{question,conversation_id?}`，question 为非空有界字符串。接收后使用当前身份和操作能力处理。SSE 每条事件由 event 行与 JSON data 行构成，空行结束：

| 事件 | data | 时点 |
| --- | --- | --- |
| meta | `{conversation_id,request_id,path}`，path 为 faq_exact/faq_semantic/retrieval | 确定应答路径后 |
| delta | `{content}` | 每个输出批次完成权限检查后 |
| citations | `{items:[citation]}` | 仅含当前可展示引用；完成前再次复核 |
| done | `{audit_id,usage,latency,faq_direct_hit,status}` | 完整完成一次，status=completed |
| error | `{code,detail,retryable}` | 模型/依赖故障、权限变化或中断；不再发送 done |

usage 区分 embedding/chat Token、提供方报告与估算/未知；latency 包含 first_output_ms、total_ms。无依据时可以完成通用资料不足答复，并单独记录 evidence_status=insufficient；不能把失败事件计为完整问答。

引用是类型化对象：公共字段 `{id,kind,title,text,source}`；kind=document 时附 `{document_id,document_version,chunk_id,chunk_version}`；kind=faq 时附 `{faq_id,faq_version}`，不强行套 document_id。普通用户的 FAQ 引用首先指向 FAQ 本身；只有具备来源文档读取权时才附源文档引用。

`GET /citations/{id}` 再查当前身份、资源状态和版本；无权、缺失、旧版本统一 404。`GET /suggestions` 返回当前已授权 FAQ 的建议问题和明确公开的通用问题，不从全局提问日志直接联想。

历史返回及模型上下文检查实际证据依赖闭包，不仅检查引用卡片。账号/权限变化后的流式处理按轮次开始、模型提交前、每个 SSE 输出批次前检查；失效停止后续输出，不能承诺追回已发送数据。

## 7. FAQ、缺口与补充任务

FAQ：`{id,question,answer,variants,frequency,confidence,status,source_refs,acl,enabled,cache_enabled,version,revision,updated_at}`。confidence 表示有版本的候选评价器得分，不是源 RRF 分数或答案正确概率；评价方法未标定时为空并显示待评估。status=candidate/published/rejected/withdrawn；enabled 与缓存开关独立。

| 接口 | 说明 |
| --- | --- |
| `GET/POST /faqs`、`PUT/DELETE /faqs/{id}` | 读者只见已授权已发布项；治理投影由管理和运营范围控制；正文编辑要能读取该 FAQ |
| `POST /faqs/mine` | 人工补充触发范围内异步挖掘，返回 task；后台另按 settings 中的可配置周期与显式运营分区自动触发，达到阈值新增/更新候选，未达不推荐，重跑不重复累计；不能先全局聚类再过滤结果 |
| `POST /faqs/{id}/publish` | 审核者对拟发布问答和独立 ACL 作一次明确审核；检查期望版本和发布能力 |
| `POST /faqs/{id}/reject` | 拒绝候选，记录原因与审核人，不写应答缓存 |
| `POST /faqs/{id}/withdraw` | 撤回发布，立即阻止后续缓存和问答读取 |
| `PUT /faqs/{id}/cache` | 切换缓存加速；关闭缓存不等于撤回 FAQ，仍可走授权检索 |
| `GET /gaps`、`PUT /gaps/{id}` | 当前运营范围内缺口及状态 |
| `POST /gaps/{id}/task` | 幂等创建补充任务或返回已有活动任务；输入 title/assignee_id |
| `GET /knowledge-tasks`、`PUT /knowledge-tasks/{id}` | 负责人、状态、关联文档 ID、验证记录；文档仍单独鉴权 |

source_refs 是后台受控的类型化引用；给读者投影时裁剪无权源文的 ID/标题/片段，不能借公开 FAQ 暴露来源存在。FAQ 自身 ACL 不与来源做交集，也不随原文撤权自动变更。

gap：`{id,question,department_id,frequency,score_type,highest_score,evaluation_version,suggested_category,status,task_id,created_at,updated_at}`。最高分显示其原始含义，可空；不强制所有度量归一到 0~1。缺口仅由成功、完整检索后的证据不足产生，技术故障另行记录。

## 8. 访问事件、看板与审计

`POST /events/visit` 输入 `{event_id,page:"chat",occurred_at}`，用户由会话身份确定；对有效工作台访问幂等计 PV，不能让客户端指定他人 ID。其他页面访问不混入问答工作台 PV。

`GET /analytics?days=7` 返回 `{pv,uv,knowledge_count,faq_count,total_questions,completed_questions,failed_questions,faq_direct_hit_rate,evidence_coverage_rate,avg_latency_ms,token_usage,question_ranking,knowledge_ranking,daily,latency_distribution,scope,timezone,definitions}`。

definitions 带各指标分母与排除规则；scope 表示本次汇总范围。排行先裁剪日志运营范围和证据读取权再聚合。跨范围只显示明确授权的去标识汇总，不给未经授权的提问文本或资源标题。

`GET /audits` 与 `GET /audits/{id}` 在 audit:read 和运营范围内返回安全投影：`{id,conversation_id,user_id,created_at,question?,authorization_revision,snapshots,retrieval_status,routes,allowed_evidence,blocked_collection_status,blocked_ids?,usage,latency,faq_direct_hit,result_status}`。

源权限前置过滤不提供完整的未授权候选清单。未收集时 `blocked_collection_status=not_collected,blocked_ids=null`；实际复核中拒绝的证据仅写受控内部记录，普通投影不展示其存在。`null` 与“检查后确实没有拦截”的空数组语义不同；不得为填满原审计字段额外执行全库未授权检索。

## 9. 内部模块边界

### 9.1 解析 / 切片

接收受控原文件、明确格式和业务版本；输出统一文档/切片、来源定位、诊断、完整性状态。保留源统一交接接口与字符/Token、auto/fixed/structured/parent-child 等能力；平台首版默认策略须依据样本验证，不能将 deterministic 分块宣传为语义模型分块。

### 9.2 索引 / 检索

沿用源检索入口语义：查询文本、知识库集合、可信 AuthorizationScope、可选业务过滤和快照、检索配置/时间预算；返回 RetrievalResult，而非“传入全部切片、返回 list”。

AuthorizationScope 分开限定文档 ID 与 FAQ ID；客户端不能构造。PG 在各召回路由内执行范围限制，再做文档向量、文档全文、FAQ 向量、FAQ 全文融合；保留快照一致性与后处理状态。

返回契约包括：complete/partial/incomplete、逐路状态和失败原因、选中证据及候选池、知识库/快照/文档或 FAQ 完整版本身份、来源、原始分数/metric、归一化贡献及融合排序。分数不是正确率；证据充分性和 FAQ 匹配决策由独立、已标定且版本化的规则负责。

授权范围不持有原目录依赖，源库不负责用户部门/角色映射、当前身份、实时撤权、平台管理权限或运营范围；这些由业务层补齐。内容返回/Prompt/SSE 前的实时复核不能因为已有 ReadScope 而省略。

### 9.3 模型

真实 embedding：输入文本批次，输出与模型代次绑定、维度一致的向量与使用量/失败信息。真实 chat：输入授权 Prompt 与历史，输出增量及 usage，支持取消和超时。地址、密钥和模型独立配置。哈希测试向量或协议替身只用于明确标注的测试，不是用户运行时的回退答案。

## 10. 请求、事件与治理细化

- 上传超过大小/数量限制返回 413；参数或状态不合法 422；调用限流 429；依赖不可用 503；服务超时 504。401/403/404/409 的安全语义见通用约定。SSE 已返回 200 后不能再改 HTTP 状态，后续业务/技术失败使用 error 事件及稳定 code；客户端需分别处理连接前与流内错误。
- 可分页 GET 的默认包装遵循通用约定。directory 返回 `{departments,roles,users}` 三个范围内列表，suggestions 返回 `{items}`；单个 conversation 的 messages 是按游标分页的列表，不无限装载全部历史。departments 的 tree 查询返回树形 items；GET settings/health 是单个对象。
- PUT 文档正文、切片、ACL、管理人或发布状态是指定子资源的完整替换，必填字段在实现的 OpenAPI 中明确；用户/设置更新为“仅提交字段生效”，省略不清空，显式 clear 才删除密钥。所有修改均检查期望版本，不由空数组含糊表达未提交。
- 发布请求包含 `{expected_version,question,answer,variants,acl,enabled,cache_enabled}`，代表审核者看到的完整拟发布内容与受众；服务端再次核对审核操作权、维护/运营范围，以及本次生成或编辑实际重新读取的参考证据读取权，成功后生成新发布版本。仅以可读 FAQ 自身文本改版/重新发布时不回溯其源文档 ACL；source_refs 关系不自动递归展开为生成消息依赖，只有本次实际使用的证据才纳入依赖闭包。
- 候选 FAQ 另有 `{cluster_id,visible_examples,time_window,evaluation_version}`；示例/频次来自运营范围内记录，不能拼接其他域的问题。候选的参考资料不足时不伪造标准答案，可标为待补依据。
- chat 请求另外支持 client_request_id；接收后分配 message_id，meta 事件携带这两个 ID 与 request_id。幂等键相同而请求正文不同返回 409。事件序列为 meta、若干 delta、可选 citations、一个 done，或在终态前以一个 error 结束；不发送空壳成功。
- citation.id 是服务端生成的稳定引用记录 ID，绑定资源类型、版本和会话证据身份，不等同 chunk_id；解析该 ID 仍检查当前身份。源证据身份用于内部对照，不能由客户端构造任意范围。
- 客户端断连时服务端尽力取消后续模型生成和输出；已产生成本如实记录。若后台终态审计尚未写入，持久化完成事件重试补偿，唯一逻辑请求键确保最多一条终态记录、一次提问计数；不能缓存半截答案。
- 缺口任务含 resolution_document_id、resolution_version、verification_query 与 verification_result；验证通过 resolved，重新不足可 reopened。导入任务和知识补充任务使用不同实体与状态。
- analytics 计算先固定同一时间窗/可见范围；evidence_coverage_rate 与 FAQ 直接命中率共用成功完成问答分母，资料不足计完成，故障/取消不计完成。正常运行下异步刷新设计目标不超过 60 秒，响应显示数据更新时间；出错可重放补偿，验收逐项复算。
- 模型配置优先级：部署环境设置覆盖持久化设置，持久化设置覆盖无密钥默认值；UI 对环境锁定字段显示只读来源，不暗示修改已经生效。所有路由、模型代次与端点来源在受控设置中可诊断，秘密值不显示。
- 后台任务的尝试次数、退避、文件/批次上限、超时及物理清理期限必须在启动配置中给出有限正值并可读取诊断；具体容量依部署环境确定。重试使用既有总 deadline 和源 UNKNOWN receipt 恢复协议，不无条件刷新预算。

## 11. 未实施与交付约束

本契约不产生代码、不强制新的内部函数签名。后续交付使用原生开发启动与可复现的数据库/服务启动方案，明确真实依赖；不在文档阶段安装或运行。保留源包导入闭包，复制后在目标仓库适配；源项目中的空 API 与生成模块不能当作现成平台能力。
