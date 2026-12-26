# login_required@1 契约

- 种类：组件（工厂函数）。只依赖标准库；不 import 基座、sqlite_store、其他组件。本文件不复制进项目。
- 职责：guard 钩子（指定操作上未登录一律拒绝）、install（把钩子挂到 guard 插槽）。
- 不负责：判角色/管理员、403、cookie 与会话（谁是 ctx.user 由别处决定）、建表、读写库。钩子只看 `ctx.user is None`，不读写库、不读系统时钟、不改 ctx。
- 错误码 `UNAUTHENTICATED` / 401 与 flask_auth_cookie 的 `UnauthenticatedError` 相同；按基座「同 code 同 http_status 可并存」规则（error_types）合并，两者可同时存在。

## 常量
`BLOCK_NAME = 'login_required'`，`BLOCK_VERSION = 1`。

## `UnauthenticatedError(Exception)`
`code = 'UNAUTHENTICATED'`，`http_status = 401`，`message` 缺省 `'authentication required'`（鸭子类型：三个属性齐全）。

## `make_guard(ops=None) -> guard(op, ctx)`
- 工厂：`ops is None` 表示所有操作；否则必须是 list 或 tuple，元素为 `('list','one','create','update','delete')` 中的 str，非空。
  - 类型不对（非 list/tuple，或元素非 str）→ `TypeError`；含未知操作、或为空序列 → `ValueError`。均在工厂时报。
- 钩子：`op` 属于 ops 且 `ctx.user is None` → 抛 `UnauthenticatedError`；否则返回 `None`。op 不在 ops 内时不管登录与否都放行。
- `guard.errors == (UnauthenticatedError,)`。

## `install(slots, ops=None) -> None`
先建钩子（参数错误抛 TypeError/ValueError，不会半装），再 `slots.add('guard', 钩子)`。不登记不可改列（不调用 register_immutable）。slots 缺 add → `AttributeError`。

## 错误汇总
| 异常 | 时机 |
|---|---|
| UnauthenticatedError（UNAUTHENTICATED/401） | 钩子被调用：op 属于 ops 且 ctx.user 为 None |
| TypeError | ops 非 None/list/tuple，或元素非 str（工厂/install 时） |
| ValueError | ops 为空序列，或含未知操作（工厂/install 时） |
| AttributeError | slots 缺 add |
