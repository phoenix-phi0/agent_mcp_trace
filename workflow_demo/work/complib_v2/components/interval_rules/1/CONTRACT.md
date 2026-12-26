# interval_rules@1 契约

时间区间 `[start, end)` 规则的 before_write 钩子工厂：no_overlap / aligned / max_span / not_past。只依赖标准库，不 import 基座或其他组件。

## 接口
- `BLOCK_NAME = 'interval_rules'`，`BLOCK_VERSION = 1`
- 五个异常类（互不继承共用基类，均为 `class X(Exception)`，类属性 `code`/`http_status`，`__init__(message=None)` 设 `self.message`）：
  `InvalidIntervalError('INVALID_INTERVAL',400)`、`NotPastError('IN_THE_PAST',400)`、`NotAlignedError('NOT_ALIGNED',400)`、`SpanTooLongError('SPAN_TOO_LONG',400)`、`OverlapError('OVERLAP',409)`。
- `make_before_write(table, *, start='start_ts', end='end_ts', id_col='id', no_overlap=False, overlap_by=(), aligned=None, max_span=None, not_past=False) -> before_write(op, ctx, data) -> dict`
  - 钩子带 `errors = (InvalidIntervalError, NotPastError, NotAlignedError, SpanTooLongError, OverlapError)`。
- `install(slots, table, **rules) -> None`：`slots.add('before_write', make_before_write(table, **rules))`；不登记不可改列。

ctx 为鸭子对象：`conn`、`now`（整数秒）、`current`（Mapping 或 None）、`user`、`entity`。

## 钩子判断顺序
1. op 不是 create/update（含 delete）→ 原样返回 data，不读库、不看 current。
2. update 且 data 不含 start、end、任何 overlap_by 列 → 原样返回，不看 current。
3. 触发矩阵（仅已开启的规则）：data 含 start 才查 not_past；含 start 或 end 才查区间非空、aligned、max_span；含 start、end 或任一 overlap_by 列才查 no_overlap。
4. update 且要做任一检查：`ctx.current` 为 None → `RuntimeError`（即使 data 带齐 start/end/分组列，因需 `current[id_col]` 排除自身）。
5. 取值：create 用 `data.get`；update 缺的端和分组值取 `ctx.current`。create 缺 start/end 或为 None、或 update 合并后任一端仍为 None → 跳过全部区间规则，原样返回。
6. 检查顺序：not_past（start < ctx.now 违反，等于通过）→ 区间非空（end>start，否则 InvalidIntervalError）→ aligned（start 与 end 都 % aligned == 0）→ max_span（end-start <= max_span）→ no_overlap。
   no_overlap：在 `ctx.conn` 上 `SELECT 1 FROM {table} WHERE {start} < ? AND {end} > ? [AND {col} IS ?]… [AND {id_col} != ?（仅 update，值 current[id_col]）] LIMIT 1`，参数为新 end、新 start、分组值…；半开区间，首尾相接不重叠；分组值 None 也按 `IS ?` 比较；有行 → OverlapError。
7. 通过原样返回 data。只读 ctx.conn，不写、不开事务、不调 write_tx、不读系统时钟。

## 错误
- 五个异常见上。
- `RuntimeError`：update 需做检查但 ctx.current 为 None。
- `TypeError`（工厂时）：table/start/end/id_col/overlap_by 元素非 str；overlap_by 非 tuple/list；aligned/max_span 是 bool 或非 int。
- `ValueError`（工厂时）：名称是 str 但不过 `re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*')`（尾部换行也拒）；aligned/max_span 是 int 但 <= 0。
- `AttributeError`：install 时 slots 缺 `add`。

## 不做
开事务（并发安全靠调用方在 write_tx 内调用钩子）、字段改名、时区、建表、必填/类型 400。
