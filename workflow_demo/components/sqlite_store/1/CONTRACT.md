# sqlite_store@1 契约

- 种类：基本块（kind=basic）。只依赖 Python 标准库 `sqlite3`、`contextlib`。
- 收割来源：`workflow_demo/work/wallet_arch_h0/wallet/db.py:48-64`。拆掉了原版 `connect` 里顺带建表（:78）和内嵌 `_SCHEMA`；不收割 survey1 的进程级 `_SCHEMAS` 登记表。
- 版本规则：整数版本，同版本内容不可覆盖，修复也发新版本（`sqlite_store@2`）。
- 复制进项目 `<包>/_lib/sqlite_store/` 后**不得修改**；`lib_check` 会对照 CATALOG 的 sha256 检查。

## 接口

### `connect(path, busy_timeout_ms=5000) -> sqlite3.Connection`
- 只建连和设 PRAGMA：`isolation_level=None`（关闭 sqlite3 模块隐式事务）、`PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout=<busy_timeout_ms>`，并设 `row_factory=sqlite3.Row`。
- 不建表、不建父目录、不开事务。
- 错误：`busy_timeout_ms` 不是非负 int（含 bool）→ `ValueError`；路径不可打开 → `sqlite3.OperationalError`。

### `write_tx(conn)`（上下文管理器，`with write_tx(conn) as c:`，`c is conn`）
- 进入：`BEGIN IMMEDIATE`（立刻拿写锁，避免读后升级写锁时的死锁/丢失更新）。
- 正常退出 `COMMIT`；块内任何异常（含 `BaseException`）先 `ROLLBACK` 再原样抛出。
- 嵌套规则：进入时 `conn.in_transaction` 已为真（嵌套 `write_tx`，或调用方手工 `BEGIN`）→ 抛 `RuntimeError`，**不直通**、也不替调用方回滚。嵌套在外层 `write_tx` 内发生时，异常传到外层，外层整体回滚。
- 错误：拿不到写锁超过 busy_timeout → `sqlite3.OperationalError('database is locked')`，此时连接不在事务中。

### `init_schema(conn, statements) -> None`
- `statements`：有序的**单条** DDL 字符串序列（list/tuple/生成器均可）。传单个字符串 → `TypeError`；元素非 str → `TypeError`；一项里含多条语句 → `sqlite3.ProgrammingError`。
- 在一个 `write_tx` 内逐句 `conn.execute`。任一句失败则全部回滚（包括之前已执行成功的 DDL），原异常抛出。
- 已在事务内调用 → 按嵌套规则抛 `RuntimeError`。
- 块内禁止 `executescript`（它会先隐式 COMMIT，破坏事务边界）。项目侧要可重复执行时自己写 `IF NOT EXISTS`。

## 所有权与独占

- 不拥有任何表。表集完全由各项目传入的 `statements` 决定，同进程多个应用互不影响。
- 独占模式（块外 `.py` 不得出现，`lib_check` 检查）：`\bBEGIN\b`、`\.commit\(`、`sqlite3\.connect`、`\.executescript\(`。项目所有事务都走 `write_tx`，所有连接都走 `connect`。

## 验收点（tests/test_contract.py）

- 同进程两个应用的表集互相独立。
- 第二条 DDL 失败时第一条也回滚。
- 嵌套 `write_tx` 抛 `RuntimeError`，外层回滚；调用方手工事务内调用也抛错。
- `BEGIN IMMEDIATE`：第一个写事务尚未写数据时第二个写者已拿不到锁；4 线程 × 25 次读改写无丢失更新。
- `connect` 设好 PRAGMA 且不建表、不建目录。

## 用法

```python
from mypkg._lib.sqlite_store import connect, write_tx, init_schema
conn = connect(path)
init_schema(conn, APP_SCHEMA_STATEMENTS)
with write_tx(conn):
    conn.execute('INSERT ...')
```
