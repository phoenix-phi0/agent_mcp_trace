# 组件库（components）

从已验证的历史项目里收割出来、可以原样复制进新项目的代码块。第一批只做 Flask + SQLite 族：

| 块 | 种类 | 做什么 | 依赖 |
|---|---|---|---|
| `sqlite_store@1` | 基本块 | `connect` 只建连设 PRAGMA；`write_tx` 用 `BEGIN IMMEDIATE`、嵌套抛错；`init_schema(conn, statements)` 单事务逐句建表 | 标准库 |
| `auth_core@1` | 基本块 | `register / login / resolve_session / destroy_session`，无角色；令牌只存摘要、假哈希防时序、孤立代理安全；导出 `SCHEMA_STATEMENTS`（users、sessions） | Werkzeug |
| `flask_auth_cookie@1` | 适配块 | `make_load_user(resolve)`、`login_required_api`（抛 `UnauthenticatedError`）、`login_required_web`（跳 `/login`）、安全默认的 `set/clear_session_cookie` | Flask |

总目录是 `CATALOG.json`：每块的接口（签名、行为、错误）、实现文件 sha256、独占模式、自有表、用法。**信任根是 CATALOG，不是项目里的 BLOCK.json。**
每块目录 `<块>/<版本>/` 下有实现包、`CONTRACT.md`（完整契约）和 `tests/test_contract.py`（契约测试，在块目录里 `python -m pytest -q tests` 运行）。

## 怎么选块

按三件事逐项核对，再决定选不选：

1. **表所有权**：块自有表（`auth_core` 的 `users`、`sessions`）只能由块读写，项目不得加列 / ALTER / 重定义。业务属性（role、status……）建 1:1 扩展表 `user_id INTEGER PRIMARY KEY REFERENCES users(id)`，和 `register` 在同一个 `write_tx` 里写。能接受这个模型再选 `auth_core`。
2. **读写副作用**：`auth_core` 写函数不自开事务、要求调用方先进 `write_tx`；`resolve_session` 纯只读。项目所有事务都走 `sqlite_store.write_tx`。
3. **错误映射**：块抛自己的错误类（`auth_core.ValidationError / UsernameTakenError / InvalidCredentialsError`、`flask_auth_cookie.UnauthenticatedError`），项目用 errorhandler 映射成自己的错误响应格式。

常见组合：
- 浏览器 cookie 会话的 Flask 站点：`sqlite_store` + `auth_core` + `flask_auth_cookie`。
- 令牌走请求头的纯 API：只选 `sqlite_store` + `auth_core`，**不选** `flask_auth_cookie`。
- 只用 SQLite、不要账号：只选 `sqlite_store`。

目录里有匹配的块却没选，要在设计的 `open_questions` 里写理由。

## 怎么复制

以包名 `shop`、块 `auth_core@1` 为例：

```bash
mkdir -p shop/_lib && touch shop/_lib/__init__.py
cp -r workflow_demo/components/auth_core/1/auth_core shop/_lib/auth_core
# 可选：shop/_lib/auth_core/BLOCK.json，内容照抄 CATALOG 该块的 name/version/files/exclusive_patterns
```

项目里这样用：

```python
from shop._lib.sqlite_store import connect, write_tx, init_schema
from shop._lib.auth_core import SCHEMA_STATEMENTS, register, login
```

只复制实现包（`<块>/` 目录），不复制 `tests/`、`CONTRACT.md`。

## 禁止改块内文件

- `<包>/_lib/<块>/` 下的文件**一个字都不能改**（包括加注释、格式化）。`lib_check` 会对照 CATALOG 的 sha256 和文件集合，改了就报 `hash_mismatch`；改文件的同时改 BLOCK.json 也没用。
- 块不合适时在块外写适配代码；块本身有缺陷时发新版本（`auth_core@2`），同版本内容不可覆盖。老项目不自动升级，升级走一次 change_plan，有表变动时用旧库副本验迁移。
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

## 检查

```bash
python data/tmp/complib/lib_check.py <项目目录>   # 可加 --catalog <CATALOG.json>
```

检查三件事：块文件集合与 sha256 对得上 CATALOG（且 `_lib/__init__.py` 存在）；块外没有独占模式、没有对块自有表的 ALTER/DROP/CREATE；声明的每个块都被项目代码（非 `_lib`、非测试）import 了。最后一行输出 JSON `{ok, blocks, problems}`，有问题退出码 1。没有 `lib` 字段时按项目里的 `*/_lib/<块名>/` 推断。
