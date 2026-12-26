# flask_accounts@2 契约

## 相对 @1 的变更与升级步骤

### 变更
- 删除 `url_prefix`：`install_accounts` 不再有该参数（传入抛 `TypeError`，app 不变）。页面路由固定在根路径：`/register`、`/login`、`/logout`。
- 包顶层 re-export 两个守卫：`flask_accounts.login_required_api`、`flask_accounts.login_required_web`，与 `flask_auth_cookie` 同名对象是同一对象，列入 `__all__`。
- `app.extensions['flask_accounts']` 键集合恰为五个：`get_conn`、`clock`、`api_prefix`、`login_redirect`、`login_url`（`login_url` 恒为 `/login`），没有 `url_prefix` 键。
- `testing.login_as` 保留，`api_prefix` 取自上述 extensions。
- `depends`：`sqlite_store@1`、`auth_core@1`、`flask_auth_cookie@1`、`flask_app@1`（契约测试组装 `flask_app`；块代码仍不 import `flask_app`）。**不依赖 `flask_accounts@1`**，两版本并存、不可同装。
- 新增「挂接点」一节（见下）。

### 升级步骤（@1 → @2）
1. 调用 `install_accounts` 时去掉 `url_prefix=` 参数（@1 默认值即根路径，行为不变；用过非空 `url_prefix` 的项目不能升级，见 not_for「非根路径挂载」）。
2. 项目里 `from flask_auth_cookie import login_required_api, login_required_web` 的地方，可改为从 `flask_accounts` 顶层导入（可选）。
3. 把 `<包>/_lib/flask_accounts/` 整个换成 `components/flask_accounts/2/flask_accounts/`，CONTRACT.json 的 `lib` 版本改为 2，ref 写 `lib:flask_accounts@2.<符号>`，验收项写 `flask_accounts@2+保证组 id`。`users`、`sessions` 表不变，无迁移。

### 固定行为（三项，已由契约测试断言，不可配置）
- pages：已登录访问 `GET /login` 仍 200 渲染登录表单，不跳转。
- register：注册成功不 flash（session 无 `_flashes`，跳转后 `GET /login` 无 flash 消息）。
- session：登录不支持 `next` 回跳；查询参数与表单字段里的 `next` 都被忽略，成功后一律 302 到 `login_redirect`。

### 不适用（not_for，命中任一条就用基本块 `sqlite_store` + `auth_core` + `flask_auth_cookie`，并在 `open_questions` 写明原因）
1. 已登录访问 /login 要跳转
2. 注册成功要 flash 提示
3. 登录 next 回跳
4. 非根路径挂载
5. 非浏览器写客户端（CSRF 守卫是第一个钩子，写请求须带同源 Origin）
6. 注册时选角色，或角色行须与用户行同事务写入

（与 BLOCK.json、CATALOG 的 `not_for` 一字一致；第 6 条是 @1「角色权限」的收窄，因块自己在注册内开事务，调用方事务无法并入。）

### 挂接点
项目要在块之上加钩子或读身份时，只依赖下列约定：
- `g.user` 为 `None` 或 `{"id", "username"}`；`g.session_token` 为 cookie 令牌或 `None`。
- 钩子次序：CSRF 守卫（`flask_app`）是**第一个** `before_request`；`load_user` 是 `install_accounts` 安装时注册的**最后一个** `before_request`。
- 项目自己的钩子必须在 `install_accounts` 之后注册，这样才能读到 `g.user`。
- `install_accounts` 之后注册的 `before_request` 只许：在 `g` 上设项目自己的字段，或对项目自己的路由拒绝请求（返回 / 抛错）。不许对块端点（`/register`、`/login`、`/logout`、`<api_prefix>/register|login|logout`）返回响应；不许用 `after_request` 改写块响应；不许重注册块路由。
- 块端点的函数名（Flask endpoint 内部名）不进契约，项目不得依赖。

## 总述

- 种类：功能块（kind=feature）。只依赖 Python 标准库、Flask、Werkzeug；账号逻辑、cookie、事务用同一 `_lib` 下的 @1 块（`depends`：`sqlite_store@1`、`auth_core@1`、`flask_auth_cookie@1`，另有 `flask_app@1` 见上），块内 `from .. import auth_core, flask_auth_cookie, sqlite_store`，不绑定项目包名。
- 前提：`app` 由 `flask_app@1` 的 `create_app_base` 建出（CSRF 守卫、统一错误出口、`error.html`、配置键 `CLOCK` 都由它提供），`install_accounts` 在其返回后调用。块代码不 import `flask_app`；`get_conn`、`clock` 由调用方传入。
- 收割来源：摸底项目 B2 的 `api.py:37-68`（注册 / 登录 / 登出 API）与 `web.py:34-85`（同名页面）。
- 版本规则：整数版本，同版本内容不可覆盖，修复也发新版本。
- 复制进项目 `<包>/_lib/flask_accounts/`（含 `testing.py`、`templates/login.html`、`templates/register.html`、`BLOCK.json`）后**不得修改**；`lib_check` 对照 CATALOG 的 sha256 检查，哈希范围包含 `testing.py`、默认模板和 `BLOCK.json`。

## 接口

### `install_accounts(app, *, get_conn, clock, api_prefix='/api', login_redirect='/') -> None`

按顺序：

1. 校验参数（错了抛异常，app 不被改动）：
   - `app` 是 `flask.Flask`，否则 `TypeError`；`get_conn`、`clock` 可调用，否则 `TypeError`。骨架传 `get_conn=flask_app.get_conn`、`clock=app.config['CLOCK']`。请求时 `clock()` 须返回整数秒（否则 `TypeError`→500）。
   - 传入 `url_prefix`（已删除）：`TypeError`。
   - `api_prefix`：`/api` 或以 `/api/` 开头（形如 `/api/v1`），以 `/` 开头、不以 `/` 结尾、无 `//`、`\`、空白，保证 API 走 JSON 错误出口；否则 `ValueError`（非字符串 `TypeError`）。
   - `login_redirect`：本站绝对路径（以 `/` 开头、不以 `//` 开头、无 `\`），否则 `ValueError`（非字符串 `TypeError`）。
   - 配置键 `ACCOUNTS_SESSION_TTL`：正整数秒，默认 `604800`（7 天，写回 app.config），非法 `ValueError`。
   - 同一 app 已装过：`RuntimeError`。
2. 记录到 `app.extensions['flask_accounts']`，恰好五个键：`get_conn`、`clock`、`api_prefix`、`login_redirect`、`login_url`（`'/login'`）。
3. 用 `flask_auth_cookie.make_load_user(resolve)` 注册**身份加载器**（`app.before_request`，是安装时最后一个 before_request，排在 CSRF 守卫之后），`resolve(token) = auth_core.resolve_session(get_conn(), token, clock())`。顺序固定：CSRF → 身份加载 → 视图。
4. 登记 `auth_core.AuthError`（及子类）和 `flask_auth_cookie.UnauthenticatedError` 的错误出口，格式与 `flask_app@1` 统一错误出口一致：`/api/` 前缀 `{"error": {"code", "message"}}`，其他路径渲染 `error.html`（上下文 `code`、`message`、`status`）。项目路由用 `login_required_api` 时，未登录即得 `401 UNAUTHENTICATED`，项目不必再把这些类放进 `error_types`。
5. 注册 `accounts_api_bp`（蓝图名 `accounts_api`，挂在 `api_prefix` 下）和 `accounts_web_bp`（蓝图名 `accounts_web`，无前缀，自带 `template_folder`）。

`get_conn`、`clock`、`api_prefix`、`login_redirect` 只能按关键字传；没有改变行为的布尔参数。可变部分只有配置键（`ACCOUNTS_SESSION_TTL`、`flask_auth_cookie` 的 `AUTH_COOKIE_*`）、模板覆盖、`api_prefix`、`login_redirect`。

### 其他导出
- `login_required_api`、`login_required_web`：`flask_auth_cookie` 同名守卫的 re-export（同一对象，列入 `__all__`）。API 守卫未登录抛 `UnauthenticatedError`（401 UNAUTHENTICATED），页面守卫 302 `/login`。
- `SCHEMA_STATEMENTS`：即 `auth_core.SCHEMA_STATEMENTS`（`users`、`sessions`，块自有表）。项目 `init_db` 里 `sqlite_store.init_schema(conn, SCHEMA_STATEMENTS + 业务表)`。块不自己建表。
- `accounts_api_bp`、`accounts_web_bp`：只给 `install_accounts` 注册，项目不要自己再注册。
- 常量：`EXTENSION_KEY = 'flask_accounts'`、`TTL_CONFIG_KEY = 'ACCOUNTS_SESSION_TTL'`、`DEFAULT_SESSION_TTL = 604800`、`REGISTER_TEMPLATE`、`LOGIN_TEMPLATE`。

### API（`api_prefix` 下，默认 `/api`；请求体 JSON `{"username", "password"}`）

| 路由 | 成功 | 失败 |
|---|---|---|
| `POST /api/register` | `201 {"id", "username"}`；不登录、不发 cookie | `400 VALIDATION`（体不是 JSON 对象、字段不是字符串、用户名须 3–32 位字母数字下划线、口令 8–128 个可编码字符）；`409 USERNAME_TAKEN`（不区分大小写） |
| `POST /api/login` | `200 {"user": {"id", "username"}, "expires_at"}`；`expires_at = clock() + TTL`；写会话 cookie（令牌不出现在响应体）；同一写事务内删除请求所带旧令牌的会话（已登录时令牌更换，仅余一条会话） | `400 VALIDATION`（体 / 字段类型）；`401 INVALID_CREDENTIALS`（用户名不存在与口令错同一消息，不发 cookie，原会话保留） |
| `POST /api/logout` | `200 {"ok": true}`；删除当前会话、清 cookie | `401 UNAUTHENTICATED`（未登录） |

错误都是 `{"error": {"code", "message"}}`。`GET` 这三个路由走 `flask_app` 的 `405 METHOD_NOT_ALLOWED`。

### 页面（固定根路径）

| 路由 | 行为 |
|---|---|
| `GET /register`、`GET /login` | 渲染 `register.html` / `login.html`，上下文 `error=None`、`username=''`；已登录访问 `GET /login` 仍 200 渲染表单 |
| `POST /register` | 表单字段 `username`、`password`。成功 `302` 到 `/login`（不登录、不 flash）；失败按错误码状态（400 / 409）重新渲染 `register.html`，上下文 `error=消息`、`username=提交的用户名`（口令不回显） |
| `POST /login` | 成功 `302` 到 `login_redirect` 并写会话 cookie（忽略任何 `next`）；失败 `401` 重新渲染 `login.html`（`error`、`username`） |
| `POST /logout` | 删除当前会话（未登录则什么都不删）、清 cookie，`302` 到 `/login` |

`GET /logout` 走 `flask_app` 的 `405`（HTML）。所有写请求都先过 `flask_app` 的 CSRF 守卫（浏览器表单自带 Origin）。

### 会话 cookie
- 由 `flask_auth_cookie.set_session_cookie / clear_session_cookie` 写：名字默认 `auth_token`，`HttpOnly`，`Secure`、`SameSite=Lax`、`Path=/` 为默认，可用配置键 `AUTH_COOKIE_NAME / AUTH_COOKIE_SECURE / AUTH_COOKIE_SAMESITE / AUTH_COOKIE_PATH` 改；`Max-Age` 固定等于 `ACCOUNTS_SESSION_TTL`。
- 数据库只存令牌摘要（`auth_core`）。会话在 `clock() >= expires_at` 时失效（身份加载得 `None`）。

### 身份加载
- 每个请求（CSRF 通过后）：`g.session_token` = cookie 令牌或 `None`；`g.user` = `{"id", "username"}` 或 `None`（无 cookie、令牌未知、已过期）。
- 项目受保护路由用 `login_required_api`（未登录 `401 UNAUTHENTICATED` JSON）或 `login_required_web`（`302 /login`，与块的登录页路径一致）。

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

## 保证组（契约测试 `tests/test_contract.py`，类属性 `GUARANTEE` 即 id）

| id | 测试类 | 内容 |
|---|---|---|
| `register` | `TestRegister` | API 注册 201、不自动登录、重名 409、输入非法 400 且不落库、页面注册跳登录页与出错回填、注册成功不 flash |
| `session` | `TestSession` | 登录 200 与 cookie 属性、凭据错 401 同消息、TTL 配置与按 clock 过期、登出删会话清 cookie、未登录登出 401、重登替换旧会话、页面登录 / 登出、登录忽略 next |
| `identity` | `TestIdentity` | g.user / g.session_token、无效 cookie 匿名、CSRF → 身份加载 → 视图顺序、login_required_api 401 信封、login_required_web 跳转、顶层 re-export、安装后注册的钩子可见 g.user |
| `pages` | `TestPages` | 默认模板独立可渲染、固定表单字段、项目同名模板覆盖与上下文 error/username、转义、错误方法 405、已登录 GET /login 仍渲染表单 |
| `install` | `TestInstall` | 签名与仅关键字、url_prefix 抛 TypeError、参数与 TTL 校验、重复安装、extensions 五键、蓝图与路由、api_prefix 与 login_redirect、页面路径的块错误走 error.html、随包 import 范围、被测块位于 flask_accounts/2、**非默认包名下 vendoring 副本的真实注册→登录→业务写→登出** |
| `fixtures` | `TestFixtures` | login_as 走真实路由、已存在用户、错口令失败、无 Origin 失败、跟随 api_prefix、testing.py 不 import pytest |

组内细项写在随包 `flask_accounts/BLOCK.json`（`guarantees[].items`，另含 `test_class`、`covered`、`not_for`；CATALOG 条目不含细项，只保留组 ID、测试类映射、covered、not_for 与文件哈希，核对脚本从 BLOCK.json 核对细项），供 QA 查；项目约定只引用 `flask_accounts@2+保证组 id`。

## 运行契约测试

- 组件库目录：在 `components/flask_accounts/2` 下 `python -m pytest -q tests`（被测包由 `components/flask_accounts/2` 与 `components/{flask_app,sqlite_store,auth_core,flask_auth_cookie}/1` 组装）。
- 项目 vendoring 副本：`COMPLIB_LIB_DIR=<项目>/<包>/_lib python -m pytest -q components/flask_accounts/2/tests`。被测文件直接取 `<包>/_lib/` 下五块，挂在合成父包 `complib_ut` 下，不 import 项目包本身。契约测试不复制进项目 `tests/`。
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
    # 项目自己的 before_request / 蓝图在此之后注册
    return app
```
