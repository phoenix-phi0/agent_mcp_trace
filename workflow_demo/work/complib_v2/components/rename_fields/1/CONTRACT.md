# rename_fields@1 契约

- 种类：组件（工厂函数）。只依赖标准库（`re`），不 import 基座或其他组件。
- 作用：对外字段名 `start`/`end` 与库内列名（默认 `start_ts`/`end_ts`）互换：accept 把外部键改成列名，present 把列名改回外部键。

## provides

- `BLOCK_NAME = 'rename_fields'`，`BLOCK_VERSION = 1`
- `make_accept(start='start_ts', end='end_ts') -> accept(op, ctx, payload)`
  - 返回新 dict，不改入参；外部键 `start`→列名 start，`end`→列名 end；只改出现的键，不补键；其他键原样。
  - 外部键与其内部列名同时出现且二者不同名（如 `start` 与 `start_ts`）→ 抛 `RenameConflictError`。
  - 内部列名与自身外部键同名（如 `start='start'`）时该键透传，不做冲突检查。
  - `accept.errors == (RenameConflictError,)`。
- `make_present(start='start_ts', end='end_ts') -> present(ctx, row)`
  - row 可为 `sqlite3.Row` 或 Mapping，返回新 dict：内部列 start→`'start'`，end→`'end'`，其余键原样；row 无该列则不产生外部键；原内部键不再出现；同名时原样保留。
  - `present.errors == ()`。
- `install(slots, start='start_ts', end='end_ts')`：`slots.add('accept', …)` 再 `slots.add('present', …)`；不登记不可改列；slots 缺 `add` 时抛 `AttributeError`。
- `RenameConflictError(message=None)`：`code='INVALID_INPUT'`，`http_status=400`，`message` 缺省为非空说明文字；鸭子类型，不继承基座类。

## 错误（工厂时，make_accept / make_present 共用）

- `start`/`end` 不是 str → `TypeError`。
- 不满足 `re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*')`（含尾部换行）→ `ValueError`。
- `start == end` → `ValueError`。
- 内部列名等于另一个外部键（`start='end'` 或 `end='start'`）→ `ValueError`。

## 不负责

- 不可改列登记（不调用 `register_immutable`）。
- 值校验。
- 除 start/end 之外的字段改名。
- 建表。
