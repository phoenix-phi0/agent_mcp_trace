# auth_core@1 契约

- 种类：基本块（kind=basic）。依赖标准库和 Werkzeug（`werkzeug.security`）。**不 import sqlite_store、不 import Flask**。
- 收割来源：`workflow_demo/work/library1/library/services/accounts.py:20-110`。去掉 `current_app.config`（:37、:82）与项目 `AppError`；`authenticate`(:61) 与 `create_session`(:76) 合成 `login`；去掉 `resolve_session` 里的过期 DELETE；公共入口不带 role。
- 保留的已验证细节：UTF-8 不可编码输入（孤立代理）处理、未知用户名对假哈希比对防时序枚举、令牌只存 sha256 摘要、用户名不区分大小写唯一。
- 版本规则：整数版本，同版本内容不可覆盖。复制进项目 `<包>/_lib/auth_core/` 后**不得修改**。

## 数据模型（块自有表）

`SCHEMA_STATEMENTS`（只读 tuple，由项目拼进 `sqlite_store.init_schema`）只含两张表：

| 表 | 列 | owner |
|---|---|---|
| users | id INTEGER PK AUTOINCREMENT, username TEXT UNIQUE COLLATE NOCASE, password_hash TEXT, created_at INTEGER | `lib:auth_core@1` |
| sessions | id INTEGER PK AUTOINCREMENT, token_hash TEXT UNIQUE, user_id → users(id) ON DELETE CASCADE, created_at INTEGER, expires_at INTEGER | `lib:auth_core@1` |

项目 CONTRACT.json 的 data_model 对这两张表标 `owner: "lib:auth_core@1"`。

- **users 表禁止加列、禁止 ALTER/重定义**。业务属性（role、status、余额等）一律建 1:1 扩展表：`user_id INTEGER PRIMARY KEY REFERENCES users(id)`，并与 `register` 在**同一个** `write_tx` 内写入。
- 例：`CREATE TABLE profiles (user_id INTEGER PRIMARY KEY REFERENCES users(id), role TEXT NOT NULL CHECK(role IN ('reader','admin')))`。

## 事务规则

- 写函数（`register`、`login`、`destroy_session`）**不自开事务**，进入时断言 `conn.in_transaction`，不在事务内 → `RuntimeError`。事务入口只有 `sqlite_store.write_tx`（或项目里等价的单一入口）。
- `resolve_session` 纯只读：只执行一条 SELECT，不写库、不开事务，事务内外都可调。

## 接口

### `register(conn, username, password, now, hash_method=None) -> {id, username}`
- username：`[A-Za-z0-9_]{3,32}`；password：str、8–128 字符、可 UTF-8 编码（含孤立代理即拒绝）。`now`：int 秒。
- 错误：`ValidationError`（code `VALIDATION`）；`UsernameTakenError`（code `USERNAME_TAKEN`，不区分大小写，含并发插入时的唯一约束冲突）；`RuntimeError`（不在事务内）；`TypeError`（now 非 int）。
- 失败时不留下任何行（调用方事务回滚）。

### `login(conn, username, password, now, ttl, hash_method=None) -> {token, expires_at, user:{id, username}}`
- 校验口令，成功则插入一条会话：`token = secrets.token_urlsafe(32)`，库里只存 `sha256(token)`；`expires_at = now + ttl`。
- 未知用户名也对固定假哈希做一次 `check_password_hash`（防时序枚举）。用户名/口令不可编码时直接 `InvalidCredentialsError`。
- 错误：`InvalidCredentialsError`（code `INVALID_CREDENTIALS`，未知用户与错口令同一错误同一消息）；`RuntimeError`（不在事务内）；`TypeError`/`ValueError`（now、ttl 非 int 或 ttl ≤ 0）。

### `resolve_session(conn, token, now) -> {id, username} | None`
- 有效条件 `expires_at > now`；**`expires_at == now` 已过期**，返回 None 且不删除会话行。
- token 非 str、空串、含孤立代理、未知 → None。直接传摘要值也不会被认可。
- 错误：`TypeError`（now 非 int）。

### `destroy_session(conn, token) -> None`
- 删除该令牌的会话；不存在或非法令牌静默忽略。错误：`RuntimeError`（不在事务内）。

### `hash_method`
- **只给测试用**（如 `'pbkdf2:sha256:1000'` 加速）。生产调用不得传，默认 `DEFAULT_HASH_METHOD='scrypt'`。

### 错误类
`AuthError`（基类，属性 `code`、`http_status`、`message`）→ `ValidationError`(VALIDATION, 400)、`UsernameTakenError`(USERNAME_TAKEN, 409)、`InvalidCredentialsError`(INVALID_CREDENTIALS, 401)。`http_status` 只是建议，项目在自己的 errorhandler 里映射。

### 常量
`SCHEMA_STATEMENTS`、`OWNED_TABLES = ('users', 'sessions')`、`DEFAULT_HASH_METHOD`。

## 独占

块外 `.py` 不得出现 `generate_password_hash`、`check_password_hash`（`lib_check` 检查）；块外 DDL 不得 ALTER / 重定义 / DROP `users`、`sessions`。

## 验收点（tests/test_contract.py）

- 事务外调用 `register`/`login`/`destroy_session` 抛 `RuntimeError`。
- 扩展表插入失败时整个事务回滚，users 里查不到该用户名，同名可再次注册。
- 过期令牌（`expires_at == now`）返回 None，且不写库（trace 只有 SELECT、`total_changes` 不变、会话行仍在）。
- 孤立代理：用户名/口令/令牌含孤立代理分别得到 VALIDATION / INVALID_CREDENTIALS / None。
- 令牌只存摘要；未知用户名仍比对假哈希。

## 用法

```python
from mypkg._lib.sqlite_store import connect, write_tx, init_schema
from mypkg._lib.auth_core import SCHEMA_STATEMENTS, register, login, resolve_session
init_schema(conn, SCHEMA_STATEMENTS + APP_STATEMENTS)
with write_tx(conn):
    user = register(conn, name, pw, now)
    conn.execute('INSERT INTO profiles(user_id, role) VALUES (?, ?)', (user['id'], 'reader'))
```
