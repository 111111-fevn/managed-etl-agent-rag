# T01 独立启动与登录闭环验证

验证日期：2026-11-13。执行方：父代理；本记录整理其实际执行结果，未重复运行测试。

## 环境与范围

- 认证数据库：新建、独立的临时实例 `knowledge-auth-check`，PostgreSQL **17.11**，不是本机既有 ETL 实例。
- 后端地址：`http://127.0.0.1:18000`。
- 前端地址：`http://127.0.0.1:15173`，开发代理指向上述后端。
- 浏览器：Chrome，视口 **1440 × 1000**。
- 验证对象：初始账号引导、持久化身份与会话、登录、当前身份、刷新恢复、过期/停用拒绝和退出。

该临时 PostgreSQL 仅用于认证链路验证。本记录不提供 `pgvector` / `pg_search` 的安装、版本兼容或检索能力证明；严格扩展验证由基础设施任务在 [PostgreSQL 验证记录](postgres.md) 中单独记录。

## HTTP 公开行为

父代理针对真实 PostgreSQL 执行 [认证 HTTP 测试](../../tests/test_auth_http.py)，结果：

```text
3 passed in 2.90s
```

| 测试 | 已验证行为 |
| --- | --- |
| `test_login_survives_restart_and_logout_revokes_old_token` | 重复引导不覆盖密码；未登录拒绝；错误账号和密码统一失败信息；登录返回当前细分能力；重建应用后原会话仍可读取身份；退出后旧令牌被拒绝；无效令牌被拒绝 |
| `test_expired_signed_token_cannot_access_identity` | 已过期但签名有效的 JWT 不能访问当前身份 |
| `test_account_disabled_on_server_invalidates_existing_session` | 服务端停用账号后，既有会话立即不能访问当前身份 |

测试使用真实 PostgreSQL 持久化身份及会话，没有使用 SQLite 或数据库替身。能力检查验证返回细分资源操作且没有通配符，不代表拥有这些能力的管理员获得全库正文读取权。

## 浏览器最小链路

父代理以 Chrome 执行登录工作台的 smoke 验证，报告如下：

| 检查 | 结果 |
| --- | --- |
| 登录并进入工作台 | `true` |
| 查看当前身份 | `true` |
| 刷新页面后恢复登录状态 | `true` |
| 退出登录 | `true` |
| 浏览器错误 | `browserErrors=[]` |

## 最终 PostgreSQL 部署检查

父代理随后完成最终实例 `knowledge-platform-postgres` 的部署，地址限定在 loopback `55432`，PostgreSQL **17.11**。在该最终实例上，业务迁移与初始管理员引导均成功，API 已重新启动于 `18000`。上述三条 HTTP 测试和浏览器结果来自独立临时认证实例，未将它们表述为在最终实例上的重复执行结果。

最终实例的扩展版本、预加载及真实 HNSW/BM25 查询证据由 [PostgreSQL 验证记录](postgres.md) 另行维护。

## 结论与边界

T01 的独立启动及登录/身份/退出闭环已经过真实 PostgreSQL HTTP 测试和浏览器验证。运行命令及可配置端口见 [启动说明](../../README.md)。

当前浏览器验证覆盖登录页、当前身份和空工作台入口，尚无角色业务管理 UI；本记录不宣称 #3 / #4 或后续知识、检索、问答业务已经实现或通过验收。T01 工单收口由父代理汇总本记录及严格 PostgreSQL 扩展验证证据后处理。
