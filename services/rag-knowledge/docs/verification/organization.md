# T02 组织与操作权限验证

验证日期：2026-11-13。实现分支：`impl/t02`，实现提交 `0b7020a`，原实现基线 `a5a282d`；本次补录前已合入最新集成提交 `d8889e0`。HTTP 与构建由实施代理执行，正式迁移及浏览器验收由父代理执行；本次仅补录其已完成的证据，不重复运行测试。工单 #3 的收口由父代理负责。

## 环境

- 使用父代理已部署的真实 PostgreSQL 17.11，单独创建 `knowledge_t02_test`，与正式库 `knowledge_platform`、共享测试库 `knowledge_test` 隔离。
- 使用根仓库现有 Python 虚拟环境，`PYTHONPATH` 明确指向 T02 worktree 的 `src`。没有安装新依赖，没有操作只读复用源。
- 测试仅新增唯一用户名/角色名和自己的业务记录，不执行全表 truncate。
- 迁移保留 `0001_identity.sql`，新增 `0002_organization.sql`。

## HTTP 公开行为

[组织 HTTP 测试](../../tests/test_organization_http.py) 通过 HTTP 使用真实数据库，不 mock 内部模块。新增4条纵向行为测试，并运行既有3条认证回归：

```text
7 passed
```

| 测试 | 验证行为 |
| --- | --- |
| `test_department_tree_rejects_cycles_concurrent_cycles_and_stale_changes` | 自指、成环、在用部门删除被拒；两次同时相互移动只能一条成功；旧版本409；应用重建后树和版本持久；合法删除204 |
| `test_multi_role_capabilities_and_server_changes_apply_to_existing_token` | 多角色能力合并；查看/新增/删除能力相互独立；拒绝未知能力及伪造请求属性；角色能力撤销、角色成员调整、直属部门变更、停用立即影响同一旧令牌；在用角色/部门删除409 |
| `test_user_edit_cannot_bypass_assignment_and_failed_changes_are_atomic` | `user:update`、`user:create` 不能绕过 `user:assign`；省略角色不清空；非法角色引用回滚资料/角色/版本/审计；旧用户版本409 |
| `test_capability_tree_and_audited_lifecycle_survive_restart` | 独立资源操作树；角色版本和CRUD；无角色账号没有自动能力；审计记录操作者、前后值和时间；应用重建后审计仍在；用户删除后旧会话失效；响应/审计无密码及哈希 |

运行时将 `TEST_DATABASE_URL` 设为独立测试库连接串，然后执行：

```powershell
$env:PYTHONPATH = "$PWD\src"
& '<rag-project-root>\.venv\Scripts\python.exe' -m pytest -q
```

缺少 `TEST_DATABASE_URL` 时测试按既有约定 skip，不将其算作验证成功。测试库连接信息由父代理本地环境文件提供，未提交到仓库。

## 前端检查

部门树、用户管理、角色能力树已接入工作空间。菜单按同名 `read` 能力显示，操作按钮按对应 create/update/delete/assign 能力显示。成功提交后通过 `identity-changed` 通知 App；窗口重新激活、403也刷新 `/auth/me`，不使用轮询。

使用已有根仓库 `web/node_modules` 的 junction 复用依赖，类型检查与构建均在 T02 的 `web` 目录执行：

```powershell
node node_modules/vue-tsc/bin/vue-tsc.js --noEmit
# 本机 esbuild 在系统临时目录清理文件失败，构建时使用独立临时目录。
$t02Temp = New-Item -ItemType Directory -Path '../.implementation/build-temp' -Force
$env:TEMP = $t02Temp.FullName
$env:TMP = $t02Temp.FullName
$env:TMPDIR = $t02Temp.FullName
node node_modules/vite/bin/vite.js build
```

类型检查和生产构建均成功。Vite 给出 Element Plus 整包体积大于500kB提示；不影响构建结果。

## 正式迁移与浏览器验收

父代理在正式数据库 `knowledge_platform` 成功执行 `0002_organization.sql`，并重启根仓库 API。随后针对根仓库运行中的应用执行浏览器验收，报告以下结果：

| 检查 | 结果 |
| --- | --- |
| 部门树展示及上级部门树选择器 | 通过 |
| 角色能力 checkbox 树可点击选择 | 通过 |
| 只读用户隐藏新增、编辑操作及用户管理菜单 | 通过 |
| 只读用户直接 `POST /api/departments` | 403 |
| 浏览器运行错误 | `browserErrors=[]` |

父代理本地忽略目录中的 [浏览器验收脚本](../../.implementation/browser/organization.mjs) 最终输出检查项全部为 `true`。前三次运行仅调整测试定位方式：Element Plus select 的 placeholder 不在 input、原生 checkbox input 隐藏、异步计数需等待；改为定位可见 wrapper 后通过，未因此修改产品代码。

浏览器验收产生的临时用户、角色、部门均在 `finally` 中按当前 `revision` 删除，管理员和只读用户会话均已退出。该浏览器证据覆盖上述可见交互与只读能力；并发成环、版本冲突、审计持久化及旧令牌即时失效的证据来自前述真实 PG HTTP 测试。

## 后续接口交接

- `GET /capabilities` 复用引导管理员的既有 `ADMIN_PERMISSIONS`，要求 `role:read`，没有通配符或“管理员自动放行”。仅描述功能操作，不授予内容读取、管理范围或运营范围。
- `organization_audits` 表只存组织变更，字段为 `id text PK, actor_id text, actor_name text, entity_type text, entity_id text, action text, before_data jsonb, after_data jsonb, created_at timestamptz`。除两个 JSON 可空外其余非空，时间默认 `now()`；索引 `(entity_type,entity_id,created_at DESC)`。操作者无外键，保留账号删除后的历史。
- 查询 `GET /organization/audits` 要求 `audit:read`，支持可选 `entity_id` 和通用分页；不查询后续知识/问答审计。T04使用独立知识审计并按对象范围检查，不将组织能力变成内容旁路。
- `organization.py` 中 `audit(db, actor, kind, entity_id, action, before, after)` 只写上述组织表、不提交事务；`organization_change(db, user: Identity, permission: str)` 使用事务级 advisory lock `721391048`，锁后重读会话/当前身份与能力，成功出口提交。无需为后续内容审计新增共享抽象。
- T04后续 ACL 外键引用现有 `departments/roles/users`，各表 ID 都是 UUID 字符串 text。引用存在时删除由 FK 转409；未自动清除 ACL。
- 当前用户页选项依靠部门/角色列表及其 read 能力，因此仅 `user:assign` 而无 `role:read` 时可见分配入口但不可浏览选项；仅用户写能力而无部门查看能力时部门选择禁用。父代理已确认由 T04统一 `/directory` 的组织分配/ACL最小选择器补齐并替换 UI，不在 T02增加重复 endpoint。
