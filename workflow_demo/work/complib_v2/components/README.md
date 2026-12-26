# 组件库（components）

从已验证的历史项目里收割出来、可以原样复制进新项目的代码块。第一批只做 Flask + SQLite 族：

| 块 | 种类 | 做什么 | 依赖 |
|---|---|---|---|
| `sqlite_store@1` | 基本块 | `connect` 只建连设 PRAGMA；`write_tx` 用 `BEGIN IMMEDIATE`、嵌套抛错；`init_schema(conn, statements)` 单事务逐句建表 | 标准库 |
| `auth_core@1` | 基本块 | `register / login / resolve_session / destroy_session`，无角色；令牌只存摘要、假哈希防时序、孤立代理安全；导出 `SCHEMA_STATEMENTS`（users、sessions） | Werkzeug |
| `flask_auth_cookie@1` | 适配块 | `make_load_user(resolve)`、`login_required_api`（抛 `UnauthenticatedError`）、`login_required_web`（跳 `/login`）、安全默认的 `set/clear_session_cookie` | Flask |

v2 新增（v1 三块不变）：

| 块 | 种类 | 做什么 | 依赖 |
|---|---|---|---|
| `flask_app@1` | 应用工厂 | `create_app_base(import_name, config, *, init_db, blueprints=(), error_types=())`、请求内 `get_conn()`；Origin/Referer CSRF 守卫、统一错误出口（`/api/` JSON 信封与 `error.html`）、配置键 `CLOCK`、缺 `SECRET_KEY` 启动失败；`testing.py` 夹具 `client / raw_client / clock` | `sqlite_store@1`，Flask |
| `flask_accounts@1` | 功能块 | `install_accounts(app, *, get_conn, clock, url_prefix='', api_prefix='/api', login_redirect='/')`：在 `create_app_base` 建出的 app 上装注册 / 登录 / 登出（API 与页面，`register.html` / `login.html` 可被同名模板覆盖）和身份加载器（CSRF → 身份加载 → 视图）；`testing.py` 夹具 `login_as`。not_for：注册须与业务记录同成同败、注册要额外字段或验证步骤、角色权限 | `sqlite_store@1`、`auth_core@1`、`flask_auth_cookie@1`；须与 `flask_app@1` 同用 |
| `flask_accounts@2` | 功能块 | 同 @1，差别：`install_accounts(app, *, get_conn, clock, api_prefix='/api', login_redirect='/')` **没有 `url_prefix`**（传入抛 `TypeError`），页面固定根路径 `/register`、`/login`、`/logout`；包顶层 re-export 守卫 `login_required_api`、`login_required_web`（与 `flask_auth_cookie` 同名对象为同一对象）。完整行为、not_for、保证组按其 `CONTRACT.md` | `sqlite_store@1`、`auth_core@1`、`flask_auth_cookie@1`、`flask_app@1` |

v2 的 CATALOG 条目多三个字段：`guarantees`（3–6 个保证组，每组 `id`、对应测试类、组内细项）、`covered`（块已保证、项目不再测的行为，架构师抄进骨架模块的「不做什么」）、`not_for`（命中任一条就不选这块）。块目录 `testing.py` 是夹具，项目 `tests/conftest.py` 只 import；它和默认模板都在 `files` 的哈希范围里。v2 块的契约测试可直接在项目 vendoring 副本上跑：`COMPLIB_LIB_DIR=<项目>/<包>/_lib python -m pytest -q components/<块>/<版本>/tests`。

总目录是 `CATALOG.json`：每块的接口（签名、行为、错误）、实现文件 sha256、独占模式、自有表、用法。**信任根是 CATALOG，不是项目里的 BLOCK.json。**
每块目录 `<块>/<版本>/` 下有实现包、`CONTRACT.md`（完整契约）和 `tests/test_contract.py`（契约测试，在块目录里 `python -m pytest -q tests` 运行）。

## 怎么选块

按三件事逐项核对，再决定选不选：

1. **表所有权**：块自有表（`auth_core` 的 `users`、`sessions`）只能由块读写，项目不得加列 / ALTER / 重定义。业务属性（role、status……）建 1:1 扩展表 `user_id INTEGER PRIMARY KEY REFERENCES users(id)`，由项目自己的 `write_tx` 事务写入。注意 `flask_accounts` 自己开写事务，不在调用方的同一事务里，所以扩展表行不与注册同事务写入（要同成同败的场景属于 `flask_accounts` 的 not_for）。能接受这个模型再选 `auth_core`。
2. **读写副作用**：`auth_core` 写函数不自开事务、要求调用方先进 `write_tx`；`resolve_session` 纯只读。项目所有事务都走 `sqlite_store.write_tx`。
3. **错误映射**：块抛自己的错误类（`auth_core.ValidationError / UsernameTakenError / InvalidCredentialsError`、`flask_auth_cookie.UnauthenticatedError`），项目用 errorhandler 映射成自己的错误响应格式。

### S / M / L 分级

| 级 | 条件 | 选块 | 项目自己写 |
|---|---|---|---|
| S | 浏览器 cookie 站、0 硬 not_for、0 适配 | `sqlite_store` + `flask_app` + `flask_accounts@2` | 骨架（`app.py`、`db.py`、`auth.py` re-export、`conftest`、冒烟测试）和业务模块 |
| M | 同 S，但有 1–2 处适配 | 同三块，加 `<包>/adapters.py` | 同 S，加 `adapters.py` |
| L | 命中任一硬 not_for，或超过 2 处适配 | 必选 `sqlite_store`，其余块吻合才拆用 | 账号自写 |

级间只增不换（S → M 只是加 `adapters.py`；M → L 不推翻已用的块）。

注：`flask_accounts@2` 的 `depends` 闭包（含 `auth_core@1`、`flask_auth_cookie@1`）要一并复制，所以 S / M 实际是五块：`sqlite_store`、`flask_app`、`auth_core`、`flask_auth_cookie`、`flask_accounts@2`。令牌走请求头的纯 API、只用 SQLite 不要账号的项目属于 L：只选 `sqlite_store`（要账号时再加 `auth_core`，不选 `flask_auth_cookie`）。

目录里有匹配的块却没选，要在设计的 `open_questions` 里写理由。

## 切块判据

三问全是才成块：

- **a. 能整块拆换**：去掉它，其余功能照跑。同自有表、同事务、同钩子顺序的归为一块；跨这三条边界就拆开。
- **b. 接口窄**：挂接面能在契约里列完，可变处只有配置、模板、扩展表。要项目往块内事务写业务行的，只做「调用方事务内调用」的无路由辅助块。
- **c. 证据**：至少 2 个项目有需求证据，其中 1 个已验收。

带自有路由、模板、钩子的功能块必须整换；只能嵌入调用方事务或路由的能力，只做无路由辅助块。举例：

- 角色不成块，走适配（见下）。
- 通知最多做辅助块（表 + 函数）。
- 文件上传最多做函数级辅助块。
- 后两者暂不建。

## 适配层规则

只加不改（不改块内文件，只在块外加代码）：

- `install_accounts` 之后注册的 `before_request` 只许在 `g` 上设项目自己的字段，或对项目自己的路由拒绝请求；不许对块端点返回响应，不许用 `after_request` 改写块响应，不许重注册块路由。
- 适配代码写在项目 `<包>/adapters.py`，属骨架模块：架构师在骨架约定里给签名，项目自测。
- 一个项目超过 2 处适配，整体退回自写（L 级）。
- 角色适配做法：建 `user_roles(user_id, role)`（`user_id` 主键，引用 `users.id`），无行即默认角色；安装后钩子设 `g.role`；`role_required` 叠在 `login_required_api` 上。

## 怎么复制

以包名 `shop`、块 `auth_core@1` 为例：

```bash
mkdir -p shop/_lib && touch shop/_lib/__init__.py
cp -r components/auth_core/1/auth_core shop/_lib/auth_core
# v1 三块不带 BLOCK.json，不要自行添加；v2 块的 BLOCK.json 随实现包一起复制
```

项目里这样用：

```python
from shop._lib.sqlite_store import connect, write_tx, init_schema
from shop._lib.auth_core import SCHEMA_STATEMENTS, register, login
```

只复制实现包（`<块>/` 目录，v2 块含 `testing.py`、`templates/` 和 `BLOCK.json`），不复制 `tests/`、`CONTRACT.md`。有 `depends` 的块（如 `flask_app@1` 依赖 `sqlite_store@1`）要把依赖块一起复制到同一个 `_lib/` 下。

## 禁止改块内文件

- `<包>/_lib/<块>/` 下的文件**一个字都不能改**（包括加注释、格式化）。`lib_check` 会对照 CATALOG 的 sha256 和文件集合，改了就报 `hash_mismatch`；改文件的同时改 BLOCK.json 也没用。
- 块不合适时在块外写适配代码；块本身有缺陷时发新版本（`auth_core@2`），同版本内容不可覆盖。老项目不自动升级，升级走改项目流程（change_plan），有表变动时用旧库副本验迁移。
- 独占模式：块外不得出现 `BEGIN`、`.commit(`、`sqlite3.connect`、`.executescript(`（选了 sqlite_store 时），`generate_password_hash`、`check_password_hash`（选了 auth_core 时）——这些事只能经块做。

## 在 CONTRACT.json 里声明

顶层加 `lib` 字段：

```json
{
  "lib": [
    {"block": "sqlite_store", "version": 1},
    {"block": "auth_core", "version": 1},
    {"block": "flask_auth_cookie", "version": 1}
  ]
}
```

模块 `uses` 里引用块符号时 `ref` 写 `lib:auth_core@1.login`，`signature / behavior / errors` 从 CATALOG 照抄。data_model 里块自有表标 `owner: "lib:auth_core@1"`。

## 版本与变更管理

- 版本号是整数；同版本不可覆盖，任何字节变化都发新版；`depends` 钉死版本。
- 主库 `CATALOG.json` 是唯一信任根。项目在自己 `CONTRACT.json` 顶层 `lib` 记 块@版本（和 sha256），`_lib/<块>/` 带 `BLOCK.json` 的块按下条处理。
- `BLOCK.json`：带 guarantees 的块必带；v1 三块库内不带，项目副本勿自行添加（`lib_check` 报 `file_extra`）。
- 老项目不自动升；要升走改项目流程。
- 块改动流程：写理由 → 新目录全量拷贝再改 → `CONTRACT.md` 开头写变更单 → 各版本契约测试全过 → `CATALOG` 追加条目。
- 契约测试留在版本目录随版本走；旧保证组 id 不改义。

## 检查

```bash
python tools/lib_check.py <项目目录>   # 可加 --catalog components/CATALOG.json、--run-tests
python tools/lib_check.py --catalog-only --catalog components/CATALOG.json   # 核对库自身
```

检查三件事：块文件集合与 sha256 对得上 CATALOG（且 `_lib/__init__.py` 存在）；块外没有独占模式、没有对块自有表的 ALTER/DROP/CREATE；声明的每个块都被项目代码（非 `_lib`、非测试）import 了。最后一行输出 JSON `{ok, blocks, problems}`，有问题退出码 1。没有 `lib` 字段时按项目里的 `*/_lib/<块名>/` 推断。全量回归：`.venv/bin/python -m pytest -q -p no:cacheprovider tests`（`run_tests.sh` 只是薄包装）。
