# owner_scope@1 契约

- 种类：组件（工厂函数）。只依赖标准库 `re`；不 import 基座、sqlite_store、其他组件。本文件不复制进项目。
- 职责：scope 钩子（非管理员只看/改自己的行）、accept 钩子（仅 create 时覆盖属主列）、install（挂钩子并登记属主列不可改）。
- 不负责：判定管理员（`is_admin` 由参数传入）、guard 的 401/403、update 带属主列的 400（基座按登记表判）、建表、读写库。钩子只用 `ctx.user`，不调用 write_tx，不读系统时钟。

## 常量
`BLOCK_NAME = 'owner_scope'`，`BLOCK_VERSION = 1`。

## 列名校验（工厂时）
非 str → `TypeError`；str 但 `re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', column)` 不过（含 `'user_id\n'`）→ `ValueError`。

## `make_scope(column='user_id', *, is_admin=None) -> scope(op, ctx)`
- 工厂：先校验 column；`is_admin` 非 None 且不可调用 → `TypeError`。
- 钩子：先判 `ctx.user is None` → `RuntimeError`（在调用 is_admin 之前）；`is_admin` 不为 None 且 `is_admin(ctx.user)` 为真 → `{}`；否则 `{column: ctx.user['id']}`。只计算。
- `scope.errors == ()`。

## `make_accept(column='user_id') -> accept(op, ctx, payload)`
- 工厂：校验 column（同上）。
- `op == 'create'`：先判 `ctx.user is None` → `RuntimeError`；返回新 dict（`dict(payload)` 加 `column=ctx.user['id']`，覆盖伪造值，管理员也记自己）。
- 其他 op：原样返回 `dict(payload)`，不删不改 column（让基座发现不可改列并报 400）。
- 绝不修改入参 payload。`accept.errors == ()`。

## `install(slots, column='user_id', *, is_admin=None) -> None`
先建两个钩子（参数错误抛 TypeError/ValueError，不会半装），再 `slots.add('scope', …)`、`slots.add('accept', …)`、`slots.register_immutable(column)`。slots 缺方法 → `AttributeError`。

## 错误汇总
| 异常 | 时机 |
|---|---|
| TypeError | column 非 str；is_admin 非 None 且不可调用（工厂/install 时） |
| ValueError | column 不过 fullmatch（工厂/install 时） |
| RuntimeError | 钩子被调用时 ctx.user 为 None（scope；accept 仅 create） |
| AttributeError | slots 缺 add / register_immutable |
