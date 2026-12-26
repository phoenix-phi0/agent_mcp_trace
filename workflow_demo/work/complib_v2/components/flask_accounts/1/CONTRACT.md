# flask_accounts@1 契约

- 种类：功能块（kind=feature）。只依赖 Python 标准库、Flask、Werkzeug；账号逻辑、cookie、事务用同一 `_lib` 下的三个 @1 块（`depends`：`sqlite_store@1`、`auth_core@1`、`flask_auth_cookie@1`），块内 `from .. import auth_core, flask_auth_cookie, sqlite_store`，不绑定项目包名。
- 前提：`app` 由 `flask_app@1` 的 `create_app_base` 建出（CSRF 守卫、统一错误出口、`error.html`、配置键 `CLOCK` 都由它提供），`install_accounts` 在其返回后调用。块代码不 import `flask_app`；`get_conn`、`clock` 由调用方传入。
- 收割来源：摸底项目 B2 的 `api.py:37-68`（注册 / 登录 / 登出 API）与 `web.py:34-85`（同名页面）。
- 版本规则：整数版本，同版本内容不可覆盖，修复也发新版本（`flask_accounts@2`）。
- 复制进项目 `<包>/_lib/flask_accounts/`（含 `testing.py`、`templates/login.html`、`templates/register.html`）后**不得修改**；`lib_check` 对照 CATALOG 的 sha256 检查，哈希范围包含 `testing.py` 和默认模板。

## 接口

### `install_accounts(app, *, get_conn, clock, url_prefix='', api_prefix='/api', login_redirect='/') -> None`

按顺序：

1. 校验参数（错了抛异常，app 不被改动）：
   - `app` 是 `flask.Flask`，否则 `TypeError`；`get_conn`、`clock` 可调用，否则 `TypeError`。骨架传 `get_conn=flask_app.get_conn`、`clock=app.config['CLOCK']`（即 `create_app_base` 放进配置的同一个时钟）。`clock()` 须返回整数秒。
   - `url_prefix`：`''` 或形如 `/seg[/seg]`（以 `/` 开头、不以 `/` 结尾），且**不能**在 `/api` 下（页面走 HTML 错误出口）；否则 `ValueError`（非字符串 `TypeError`）。
   - `api_prefix`：`/api` 或以 `/api/` 开头（形如 `/api/v1`），以保证 API 走 JSON 错误出口；否则 `ValueError`。
   - `login_redirect`：本站绝对路径（以 `/` 开头、不以 `//` 开头），否则 `ValueError`。
   - 配置键 `ACCOUNTS_SESSION_TTL`：正整数秒，默认 `604800`（7 天），非法 `ValueError`。
   - 同一 app 已装过：`RuntimeError`。
2. 记录到 `app.extensions['flask_accounts']`（`get_conn`、`clock`、`url_prefix`、`api_prefix`、`login_redirect`、`login_url`）。
3. 用 `flask_auth_cookie.make_load_user(resolve)` 注册**身份加载器**（`app.before_request`，排在 `create_app_base` 已注册的 CSRF 守卫之后），`resolve(token) = auth_core.resolve_session(get_conn(), token, clock())`。顺序固定：CSRF → 身份加载 → 视图。
4. 在 app 上登记 `auth_core.AuthError`（及子类）和 `flask_auth_cookie.UnauthenticatedError` 的错误出口，格式与 `flask_app@1` 统一错误出口一致：`/api/` 前缀 `{"error": {"code", "message"}}`，其他路径渲染 `error.html`（上下文 `code`、`message`、`status`）。项目路由用 `login_required_api` 时，未登录即得 `401 UNAUTHENTICATED`，项目不必再把这些类放进 `error_types`。
5. 注册 `accounts_api_bp`（蓝图名 `accounts_api`，挂在 `api_prefix` 下）和 `accounts_web_bp`（蓝图名 `accounts_web`，挂在 `url_prefix` 下，自带 `template_folder`）。

`get_conn`、`clock` 以及三个前缀参数只能按关键字传；没有改变行为的布尔参数。可变部分只有配置键（`ACCOUNTS_SESSION_TTL`、`flask_auth_cookie` 的 `AUTH_COOKIE_*`）、模板覆盖、路由前缀。

### 其他导出
- `SCHEMA_STATEMENTS`：即 `auth_core.SCHEMA_STATEMENTS`（`users`、`sessions`，块自有表）。项目 `init_db` 里 `sqlite_store.init_schema(conn, SCHEMA_STATEMENTS + 业务表)`。块不自己建表。
- `accounts_api_bp`、`accounts_web_bp`：只给 `install_accounts` 注册，项目不要自己再注册。

### API（`api_prefix` 下，默认 `/api`；请求体 JSON `{"username", "password"}`）

| 路由 | 成功 | 失败 |
|---|---|---|
| `POST /api/register` | `201 {"id", "username"}`；不登录、不发 cookie | `400 VALIDATION`（体不是 JSON 对象、字段不是字符串、用户名须 3–32 位字母数字下划线、口令 8–128 个可编码字符）；`409 USERNAME_TAKEN`（不区分大小写） |
| `POST /api/login` | `200 {"user": {"id", "username"}, "expires_at"}`；`expires_at = clock() + TTL`；写会话 cookie（令牌不出现在响应体）；已登录时令牌更换，旧会话被替换（仅余一条会话） | `400 VALIDATION`（体 / 字段类型）；`401 INVALID_CREDENTIALS`（用户名不存在与口令错同一消息，不发 cookie，原会话保留） |
| `POST /api/logout` | `200 {"ok": true}`；删除当前会话、清 cookie | `401 UNAUTHENTICATED`（未登录） |

错误都是 `{"error": {"code", "message"}}`。`GET` 这三个路由走 `flask_app` 的 `405 METHOD_NOT_ALLOWED`。

### 页面（`url_prefix` 下，默认无前缀）

| 路由 | 行为 |
|---|---|
| `GET /register`、`GET /login` | 渲染 `register.html` / `login.html`，上下文 `error=None`、`username=''` |
| `POST /register` | 表单字段 `username`、`password`。成功 `302` 到 `url_prefix + '/login'`（不登录）；失败按错误码状态（400 / 409）重新渲染 `register.html`，上下文 `error=消息`、`username=提交的用户名`（口令不回显） |
| `POST /login` | 成功 `302` 到 `login_redirect` 并写会话 cookie；失败 `401` 重新渲染 `login.html`（`error`、`username`） |
| `POST /logout` | 删除当前会话（未登录则什么都不删）、清 cookie，`302` 到 `url_prefix + '/login'` |

`GET /logout` 走 `flask_app` 的 `405`（HTML）。所有写请求都先过 `flask_app` 的 CSRF 守卫（浏览器表单自带 Origin）。

### 会话 cookie
- 由 `flask_auth_cookie.set_session_cookie / clear_session_cookie` 写：名字默认 `auth_token`，`HttpOnly`，`Secure`、`SameSite=Lax`、`Path=/` 为默认，可用配置键 `AUTH_COOKIE_NAME / AUTH_COOKIE_SECURE / AUTH_COOKIE_SAMESITE / AUTH_COOKIE_PATH` 改；`Max-Age` 固定等于 `ACCOUNTS_SESSION_TTL`。
- 数据库只存令牌摘要（`auth_core`）。会话在 `clock() >= expires_at` 时失效（身份加载得 `None`）。

### 身份加载
- 每个请求（CSRF 通过后）：`g.session_token` = cookie 令牌或 `None`；`g.user` = `{"id", "username"}` 或 `None`（无 cookie、令牌未知、已过期）。
- 项目受保护路由用 `flask_auth_cookie.login_required_api`（未登录 `401 UNAUTHENTICATED` JSON）或 `login_required_web`（`302 /login`）。注意 `login_required_web` 固定跳 `/login`：`url_prefix` 非空时页面守卫的跳转目标与登录页不一致，项目需自行处理（或保持默认前缀）。

### 默认模板
- `flask_accounts/templates/login.html`、`register.html`：独立极简 HTML，**不** `extends` / `include` 任何模板；表单 `method="post"`，`action` 用 `url_for` 指向本块路由，字段 `username`、`password`；显示 `error`（经 Jinja 转义），`username` 回填。
- 项目在自己 `templates/` 放同名模板即覆盖（应用模板目录优先于蓝图模板目录）。覆盖模板可用的上下文变量只承诺 `error`、`username`；表单须提交字段 `username`、`password`。

## 测试夹具 `flask_accounts/testing.py`

项目 `tests/conftest.py` 只 import，不复制、不改：

```python
import pytest
from shop._lib.flask_app.testing import client, raw_client, clock  # noqa: F401
from shop._lib.flask_accounts.testing import login_as              # noqa: F401
from shop.app import create_app

@pytest.fixture
def app(tmp_path, clock):
    return create_app({'DATABASE': str(tmp_path / 't.db'), 'TESTING': True, 'CLOCK': clock})
```

- `login_as`：夹具，值是函数 `login_as(client, username, password) -> {"id", "username"}`。**走真实路由**：先 `POST <api_prefix>/register`（201 或 409 `USERNAME_TAKEN` 都接受），再 `POST <api_prefix>/login`（须 200），会话 cookie 留在该 `client` 上。`api_prefix` 取自 `app.extensions['flask_accounts']`。任一步不对抛 `AssertionError`（带响应体）；用不带 Origin 的 `raw_client` 会被 CSRF 拒绝而失败。
- `client`、`raw_client`、`clock` 归 `flask_app@1`，本块不重复定义。`testing.py` 不 import pytest：只能在 pytest 进程里被 conftest 导入，夹具装饰器取自 `sys.modules` 里已加载的 pytest，否则抛 `RuntimeError`。

## 独占模式（块外 `.py` 不得出现，`lib_check` 检查）

- `make_load_user(`：身份加载只由本块注册。
- `set_session_cookie(`、`clear_session_cookie(`：会话 cookie 只由本块写。
- `resolve_session(`：项目读 `g.user`，不自己解析令牌。

## 不适用（not_for，命中任一条就用基本块 `sqlite_store` + `auth_core` + `flask_auth_cookie`，并在 `open_questions` 写明原因）

- 注册须与业务记录同成同败（同一事务里建用户和业务行）。
- 注册要额外字段或验证步骤（邮箱、确认口令、验证码、邀请码等）。
- 角色权限。

## 保证组（契约测试 `tests/test_contract.py`，类属性 `GUARANTEE` 即 id）

| id | 测试类 | 内容 |
|---|---|---|
| `register` | `TestRegister` | API 注册 201、不自动登录、重名 409、输入非法 400 且不落库、页面注册跳登录页与出错回填 |
| `session` | `TestSession` | 登录 200 与 cookie 属性、凭据错 401 同消息、TTL 配置与按 clock 过期、登出删会话清 cookie、未登录登出 401、重登替换旧会话、页面登录 / 登出 |
| `identity` | `TestIdentity` | g.user / g.session_token、无效 cookie 匿名、CSRF → 身份加载 → 视图顺序、login_required_api 401 信封、login_required_web 跳转 |
| `pages` | `TestPages` | 默认模板独立可渲染、固定表单字段、项目同名模板覆盖与上下文 error/username、转义、错误方法 405 |
| `install` | `TestInstall` | 签名与仅关键字、参数与 TTL 校验、重复安装、蓝图与路由、前缀与 login_redirect、页面路径的块错误走 error.html、随包 import 范围、**非默认包名下 vendoring 副本的真实注册→登录→业务写→登出** |
| `fixtures` | `TestFixtures` | login_as 走真实路由、已存在用户、错口令失败、无 Origin 失败、跟随 api_prefix、testing.py 不 import pytest |

组内细项写在随包 `flask_accounts/BLOCK.json`（`guarantees[].items`，另含 `test_class`、`covered`、`not_for`；CATALOG 条目不含细项，只保留组 ID、测试类映射、covered、not_for 与文件哈希，核对脚本从 BLOCK.json 核对细项），供 QA 查；项目约定只引用 `flask_accounts@1+保证组 id`。

## 运行契约测试

- 组件库目录：在 `components/flask_accounts/1` 下 `python -m pytest -q tests`（被测包由 `components/{flask_accounts,flask_app,sqlite_store,auth_core,flask_auth_cookie}/1` 组装）。
- 项目 vendoring 副本：`COMPLIB_LIB_DIR=<项目>/<包>/_lib python -m pytest -q components/flask_accounts/1/tests`。被测文件直接取 `<包>/_lib/` 下五块，挂在合成父包 `complib_ut` 下，不 import 项目包本身。契约测试不复制进项目 `tests/`。
- 两种方式下 `TestInstall::test_vendored_copy_in_other_package_register_login_logout` 都会把被测五块复制到临时目录里一个另起名字的包 `<包>/_lib/` 下，用一个最小骨架 `app.py` 经 HTTP 测试客户端跑真实注册、登录、业务写、登出。

## 用法（骨架 app.py）

```python
from shop._lib.flask_app import create_app_base, get_conn
from shop._lib.flask_accounts import install_accounts
from shop.db import init_db            # init_schema(conn, flask_accounts.SCHEMA_STATEMENTS + 业务表)
from shop.errors import AppError
from shop.notes import notes_bp        # 后续模块各自向 blueprints 追加一行

def create_app(config=None):
    app = create_app_base(__name__, config or {}, init_db=init_db,
                          blueprints=(notes_bp,), error_types=(AppError,))
    install_accounts(app, get_conn=get_conn, clock=app.config['CLOCK'])
    return app
```
