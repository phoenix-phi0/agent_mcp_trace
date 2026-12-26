# flask_auth_cookie@1 契约

- 种类：适配块（kind=adapter）。依赖 Flask（`current_app`、`g`、`request`、`redirect`、`has_app_context`）。不依赖任何项目包名，不依赖 auth_core / sqlite_store。
- 收割来源：`workflow_demo/work/todo_site2/app/auth/guards.py:12-58`。去掉 `app.errors.AppError`（:8、:22）、`app.db.get_db`、`.service.get_user_by_token`；cookie 参数改为入参 / 约定配置键。
- 适用：浏览器 cookie 会话的 Flask 项目。**令牌走请求头的纯 API 项目只选 sqlite_store + auth_core，不选本块。** `admin_required` 不在本块（角色是项目扩展表的事）。
- 复制进项目 `<包>/_lib/flask_auth_cookie/` 后**不得修改**。

## 配置（优先级：显式入参 > `app.config` 约定键 > 安全默认值）

| 键 | 默认 |
|---|---|
| AUTH_COOKIE_NAME | `'auth_token'` |
| AUTH_COOKIE_SECURE | `True` |
| AUTH_COOKIE_SAMESITE | `'Lax'` |
| AUTH_COOKIE_PATH | `'/'` |
| AUTH_COOKIE_MAX_AGE | `None`（浏览器会话 cookie） |

HttpOnly 固定开启、不可关闭。本地 http 开发需要时显式设 `AUTH_COOKIE_SECURE=False`。

## 接口

### `make_load_user(resolve, cookie_name=None) -> load_user`
- `resolve(token) -> user | None` 由项目提供，在里面绑定当前请求的连接和时钟，例如 `lambda t: auth_core.resolve_session(get_db(), t, now())`。
- 返回无参函数，项目注册为 `app.before_request(load_user)`。它设 `g.session_token`（无 cookie 或空值为 None）和 `g.user`（无令牌时为 None 且**不调用** resolve）。resolve 抛的异常原样上抛。
- 错误：resolve 不可调用 → `TypeError`。

### `login_required_api(view)`
- 装饰器。`g.user` 为 None → 抛块内 `UnauthenticatedError`（`code='UNAUTHENTICATED'`、`http_status=401`、`message`）。项目用 `@app.errorhandler(UnauthenticatedError)` 映射成自己的 401 JSON。

### `login_required_web(view)`
- 装饰器。`g.user` 为 None → 返回 302 跳转 `/login`（常量 `LOGIN_URL`）。

### `set_session_cookie(response, token, max_age=None, *, cookie_name=None, secure=None, samesite=None, path=None) -> response`
- 写 HttpOnly 会话 cookie。`max_age` 应与 `auth_core.login` 的 `ttl` 一致。token 非空 str，否则 `ValueError`。

### `clear_session_cookie(response, *, cookie_name=None, secure=None, samesite=None, path=None) -> response`
- 以同名同 path 写过期 cookie 清除。

## 验收点（tests/test_contract.py）

- 未登录：API 守卫抛 `UnauthenticatedError`（项目 errorhandler 得 401 JSON；无 handler 时异常上抛）；页面守卫 302 到 `/login`；伪造令牌同样处理。
- 已登录：两个守卫放行，`g.user`、`g.session_token` 正确。
- set cookie 默认带 HttpOnly、Secure、SameSite=Lax、Path=/；配置键和显式入参能覆盖；clear 后再访问为 401。
- 块只 import functools / flask。
