# flask_app@1 契约

- 种类：应用工厂（kind=app_factory）。只依赖 Python 标准库、Flask、Werkzeug；连接与写事务用 `sqlite_store@1`（`depends`），块内 `from .. import sqlite_store`，不绑定项目包名。
- 收割来源：`workflow_demo/work/booking_b2/booking/app.py:22-103`、`booking/db.py:26-59`。去掉了 importlib 探测蓝图（改为 `blueprints` 显式传入）、项目 `AppError` 基类（改为三属性鸭子类型 + `error_types`）、`config.py` 里的默认 `SECRET_KEY`。
- 版本规则：整数版本，同版本内容不可覆盖，修复也发新版本（`flask_app@2`）。
- 复制进项目 `<包>/_lib/flask_app/`（含 `testing.py`、`templates/error.html`）后**不得修改**；`lib_check` 对照 CATALOG 的 sha256 检查，哈希范围包含 `testing.py` 和默认模板。

## 接口

### `create_app_base(import_name, config, *, init_db, blueprints=(), error_types=()) -> Flask`

按顺序：

1. 校验 `config`（dict）：
   - `DATABASE`：必填，非空字符串（SQLite 文件路径）。
   - `BUSY_TIMEOUT_MS`：非负 int，默认 5000。
   - `CLOCK`：可调用，返回当前整数秒；默认 `int(time.time())`。
   - `ALLOWED_ORIGINS`：非空字符串的列表，默认 `[]`（本站源总是放行，不必写）。
   - `TESTING` 不为真时必须有非空 `SECRET_KEY`，否则 `ValueError`。块**不设**默认密钥（没有 `'dev-secret'`）。
   - 配置错在调用 `init_db` 之前就抛出。
2. `Flask(import_name)` 并写入配置。`import_name` 决定项目 `templates/` 的位置。
3. 用 `sqlite_store.connect(DATABASE, BUSY_TIMEOUT_MS)` 开一条连接（`in_transaction` 为假），调 `init_db(conn)`。里面的写必须走 `sqlite_store.write_tx`（建表用 `init_schema`）。
   - `init_db` 抛异常：**原样抛出**（同一个异常对象），不返回 app，连接已关闭。
   - `init_db` 返回时连接仍在事务中：回滚并抛 `RuntimeError`。
   - 无论成败启动连接都关闭；`init_db` 只调一次。
4. 注册请求内连接回收（teardown）、CSRF 守卫（**应用的第一个 `before_request`**）、错误出口、默认模板。
5. 按 `blueprints` 给定顺序注册蓝图。

错误：`init_db` 的异常原样上抛；`RuntimeError`（init_db 留下未结束事务）；`ValueError`（配置）；`TypeError`（`config` 不是 dict、`init_db` 不可调用、`blueprints` 元素不是 `flask.Blueprint` 或传了单个 Blueprint、`error_types` 元素不是 `Exception` 子类或传了单个类）。`init_db`、`blueprints`、`error_types` 只能按关键字传。

### `get_conn() -> sqlite3.Connection`
- 应用上下文（请求）内首次调用时建连，同一上下文复用同一连接；无活动事务，`foreign_keys=ON`，`busy_timeout=BUSY_TIMEOUT_MS`。
- 上下文结束时关闭；仍在事务中的先回滚（未提交的写不落库）。
- 写操作：`with write_tx(get_conn()) as conn: ...`。
- 错误：应用上下文外调用 → `RuntimeError`。

### CSRF 守卫（内置，无开关）
- `GET`、`HEAD`、`OPTIONS` 不检查；其他方法都检查，包括 `/api/` 下的。
- 请求带 `Origin` 时，`Origin` 的源（scheme://host[:port]，小写）必须是本站源（`request.host_url`）或在 `ALLOWED_ORIGINS` 里；`Origin: null` 拒绝。
- 不带 `Origin` 时看 `Referer` 的源，规则同上；两者都没有 → 拒绝。`Origin` 存在时不再看 `Referer`。
- 拒绝：`403`，code `CSRF_REJECTED`，走统一错误出口；视图和之后注册的 `before_request` 钩子都不执行。
- 后续块（如 `flask_accounts`）在 `create_app_base` 返回后用 `app.before_request` 注册身份加载，自然排在守卫之后，顺序为 CSRF → 身份加载 → 视图。

### 统一错误出口
- 路径以 `/api/` 开头：JSON `{"error": {"code": ..., "message": ...}}`。
- 其他路径（含裸 `/api`，无尾斜杠）：渲染 `error.html`，上下文 `code`、`message`、`status`，`Content-Type: text/html; charset=utf-8`。
- 固定映射：

| 情况 | 状态 | code |
|---|---|---|
| 路由不存在 | 404 | `NOT_FOUND` |
| 方法不允许（保留 `Allow` 头） | 405 | `METHOD_NOT_ALLOWED` |
| `sqlite3.OperationalError` 且是 SQLite 忙（`database is locked`） | 503 | `BUSY` |
| 其他 `OperationalError`、未处理异常（记日志，不回显异常文本） | 500 | `INTERNAL_ERROR` |
| CSRF 拒绝 | 403 | `CSRF_REJECTED` |
| 其他 4xx `HTTPException`（如 `abort(400)`） | 原状态 | 名称大写下划线（`BAD_REQUEST`） |

- 3xx（如末尾斜杠重定向）原样返回。
- `error_types`：项目异常类的元组。实例带 `code`、`http_status`、`message` 三个属性即可，不必继承块里的任何类；登记类的子类也被接住，未登记的类走 500。
- 默认 `error.html` 随块交付（`flask_app/templates/error.html`），是独立的极简 HTML，**不** `extends base.html`。项目在自己 `templates/error.html` 放同名模板即覆盖（项目模板优先于块模板）。页面文本经 Jinja 自动转义。

### 配置键 `CLOCK`
- `app.config['CLOCK']` 总是可调用：未配置时为返回整数秒的默认时钟，配置了则原样保存。项目和其他块取当前时间都用它（如 `current_app.config['CLOCK']()`）。

## 测试夹具 `flask_app/testing.py`

项目 `tests/conftest.py` 只 import，不复制、不改：

```python
import pytest
from shop._lib.flask_app.testing import client, raw_client, clock  # noqa: F401
from shop.app import create_app

@pytest.fixture
def app(tmp_path, clock):
    return create_app({'DATABASE': str(tmp_path / 't.db'), 'TESTING': True, 'CLOCK': clock})
```

- `client(app)`：`app.test_client()`，每个请求自带 `Origin: http://localhost`（测试客户端默认主机的源），写请求通过 CSRF 守卫。
- `raw_client(app)`：不带 `Origin` / `Referer`，用来测 CSRF 拒绝。
- `clock()`：`FakeClock`（默认 1700000000；`clock()` 返回 int，`advance(s)`、`set(t)`）。
- `client`、`raw_client` 依赖项目定义的 `app` 夹具。`testing.py` 不 import pytest：只能在 pytest 进程里被 conftest 导入，夹具装饰器取自 `sys.modules` 里已加载的 pytest，否则抛 `RuntimeError`。

## 独占模式（块外 `.py` 不得出现，`lib_check` 检查）

- `request.headers.get('Origin' | 'Referer')`：CSRF 只在块里做。
- `errorhandler(404 | 405 | 500 | Exception | HTTPException)`、`register_error_handler(同上)`：统一错误出口只在块里；项目异常经 `error_types` 接入。

## 不适用（not_for）

- 写接口要给不带 `Origin`/`Referer` 的非浏览器客户端用（脚本、服务间调用）：守卫对所有非安全方法生效，没有豁免。
- 错误格式不是上面的 JSON 信封 + `error.html`，或 API 前缀不是 `/api/`。
- 存储不是单个 SQLite 文件，或要连接池 / 每请求多个连接。
- 需要 CORS 预检或令牌式 CSRF 等按路由的规则。

## 保证组（契约测试 `tests/test_contract.py`，类属性 `GUARANTEE` 即 id）

| id | 测试类 | 内容 |
|---|---|---|
| `factory` | `TestFactory` | init_db 无事务连接、异常原样抛出、留事务报错、SECRET_KEY 规则、配置校验、关键字参数、蓝图顺序 |
| `csrf` | `TestCsrf` | 安全方法放行、本站与 ALLOWED_ORIGINS 放行、外站 / null / 缺失拒绝、Referer 兜底、守卫先于其他钩子 |
| `errors` | `TestErrors` | /api/ 与页面两种出口的 404/405/503/500、error_types、其他 4xx、转义、默认模板独立、同名模板覆盖 |
| `conn_clock` | `TestConnClock` | get_conn 复用与回收、teardown 回滚、上下文外报错、CLOCK 默认与配置 |
| `fixtures` | `TestFixtures` | client 带 Origin、raw_client 不带、FakeClock |

组内细项写在随包 `flask_app/BLOCK.json`（`guarantees[].items`，另含 `test_class`、`covered`、`not_for`；CATALOG 条目不含细项，只保留组 ID、测试类映射、covered、not_for 与文件哈希，核对脚本从 BLOCK.json 核对细项），供 QA 查；项目约定只引用 `flask_app@1+保证组 id`。

## 运行契约测试

- 组件库目录：在 `components/flask_app/1` 下 `python -m pytest -q tests`（被测包由 `components/flask_app/1` 与 `components/sqlite_store/1` 组装）。
- 项目 vendoring 副本：`COMPLIB_LIB_DIR=<项目>/<包>/_lib python -m pytest -q components/flask_app/1/tests`。被测文件直接取 `<包>/_lib/flask_app`、`<包>/_lib/sqlite_store`，挂在合成父包 `complib_ut` 下，不 import 项目包本身。契约测试不复制进项目 `tests/`。

## 用法（骨架 app.py）

```python
from shop._lib.flask_app import create_app_base
from shop.db import init_db
from shop.errors import AppError
from shop.api import api_bp   # 后续模块各自向这里追加一行

def create_app(config=None):
    return create_app_base(__name__, config or {}, init_db=init_db,
                           blueprints=(api_bp,), error_types=(AppError,))
```
