# stamp@1 契约

创建时把指定列填为 `ctx.now`，该列创建后不可改。只依赖标准库。

## 接口
- `BLOCK_NAME = 'stamp'`，`BLOCK_VERSION = 1`
- `make_accept(column='created_at') -> accept(op, ctx, payload) -> dict`
  - `op == 'create'`：返回新 dict（payload 拷贝），`column = ctx.now`（覆盖已有/伪造值）。
  - 其他 op（如 `'update'`）：返回 `dict(payload)` 拷贝，不添加该列。
  - 不改入参；钩子带属性 `errors = ()`。
- `install(slots, column='created_at') -> None`：`slots.add('accept', make_accept(column))`，再 `slots.register_immutable(column)`。

## 错误
- `TypeError`：column 不是 str（工厂/install 时）。
- `ValueError`：column 不满足 `re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*')`（含 `'created_at\n'`）。
- `AttributeError`：slots 缺 `add` / `register_immutable`（列名先校验）。

## 不做
update 的 400（基座判）、updated_at、时间格式化、建表；不读系统时钟，不调用 write_tx，不 import 基座或其他组件。
