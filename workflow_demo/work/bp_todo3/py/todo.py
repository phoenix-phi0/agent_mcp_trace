# -*- coding: utf-8 -*-
"""todo：实体基座（生成文件，每次重生，请勿手改）。

只从字段推：建表语句、行/dict 互转、必填/类型校验、按主键元组的增删改查、
外键存在性检查、TODO_EXISTS。业务规则一律经 slots 的六个插槽插入。
"""
import math
import sqlite3

from ._lib.sqlite_store import write_tx
from .slots import (ConfigError, Ctx, InvalidInputError, NotFoundError,
                    immutable_cols, run_accept, run_after_write,
                    run_before_write, run_guard, run_present, run_scope)

TABLE = 'todo'
COLUMNS = ['id', 'title', 'done', 'user_id', 'created_at']
PK = ['id']
DDL = ['CREATE TABLE IF NOT EXISTS todo (\n    id INTEGER PRIMARY KEY AUTOINCREMENT,\n    title VARCHAR(255) NOT NULL,\n    done INTEGER,\n    user_id INTEGER NOT NULL,\n    created_at INTEGER NOT NULL\n)']

# 每列：类型 / 必填 / 是否带默认 / 枚举选项 / 外键目标表
_FIELDS = {'title': {'type': '文本', 'required': True, 'has_default': False, 'options': [], 'ref': ''}, 'done': {'type': '布尔', 'required': False, 'has_default': False, 'options': [], 'ref': ''}, 'user_id': {'type': '整数', 'required': True, 'has_default': False, 'options': [], 'ref': ''}, 'created_at': {'type': '整数', 'required': True, 'has_default': False, 'options': [], 'ref': ''}}
_IMPLICIT_ID = True
_STR_TYPES = ("文本", "长文本", "日期", "文件", "多文件")


class TodoExistsError(Exception):
    code = 'TODO_EXISTS'
    http_status = 409

    def __init__(self, message="already exists"):
        super().__init__(message)
        self.message = message


_ExistsError = TodoExistsError


_COLS_SQL = ", ".join(COLUMNS)


def row_to_dict(row):
    """sqlite3.Row / 元组（按 COLUMNS 顺序）/ dict → dict。"""
    if isinstance(row, dict):
        out = dict(row)
    elif hasattr(row, "keys"):
        out = {c: row[c] for c in COLUMNS}
    else:
        out = dict(zip(COLUMNS, row))
    for c, spec in _FIELDS.items():
        if spec["type"] == "布尔" and out.get(c) is not None:
            out[c] = bool(out[c])
    return out


# ---------------------------------------------------------------- 校验

def _bad(msg):
    raise InvalidInputError(msg)


def _check_str(name, v):
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        _bad("%s: invalid string" % name)


def _norm_value(name, spec, v):
    """校验并规整单个值（None 已在调用处处理）。"""
    t = spec["type"]
    if t in _STR_TYPES or t == "枚举":
        if not isinstance(v, str):
            _bad("%s: must be a string" % name)
        _check_str(name, v)
        if t == "枚举" and v not in spec["options"]:
            _bad("%s: must be one of %s" % (name, ", ".join(spec["options"])))
        return v
    if t == "整数":
        if isinstance(v, bool) or not isinstance(v, int):
            _bad("%s: must be an integer" % name)
        return v
    if t == "小数":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            _bad("%s: must be a number" % name)
        if isinstance(v, float) and not math.isfinite(v):
            _bad("%s: must be a finite number" % name)
        return v
    if t == "布尔":
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, int) and v in (0, 1):
            return v
        _bad("%s: must be a boolean" % name)
    _bad("%s: unsupported type" % name)


def validate(data, partial=False):
    """校验 payload，返回规整后的新 dict。

    partial=False（create）：查必填（跳过带默认的列和隐式 id）、类型、未知列。
    partial=True（update）：只校验出现的列，不查必填；出现不可改列抛 InvalidInputError。
    """
    if not isinstance(data, dict):
        _bad("request body must be a JSON object")
    out = {}
    for name, v in data.items():
        if not isinstance(name, str):
            _bad("column name must be a string")
        if name not in COLUMNS or (_IMPLICIT_ID and name == "id"):
            _bad("unknown column: %s" % name)
    if partial:
        locked = immutable_cols(TABLE, PK) & set(data)
        if locked:
            _bad("immutable column: %s" % ", ".join(sorted(locked)))
    for name in COLUMNS:
        spec = _FIELDS.get(name)
        if spec is None:
            continue
        if name not in data:
            if not partial and spec["required"] and not spec["has_default"]:
                _bad("%s: required" % name)
            continue
        v = data[name]
        if v is None:
            if spec["required"]:
                _bad("%s: required" % name)
            out[name] = None
            continue
        out[name] = _norm_value(name, spec, v)
    return out


# ---------------------------------------------------------------- 内部工具

def _check_body(payload):
    if not isinstance(payload, dict):
        _bad("request body must be a JSON object")


def _key(key):
    if not isinstance(key, (tuple, list)) or len(key) != len(PK):
        _bad("key must be a tuple of %d value(s)" % len(PK))
    return tuple(key)


def _not_found():
    return NotFoundError("%s not found" % TABLE)


def _scope(op, ctx):
    s = run_scope(op, ctx) or {}
    for c in s:
        if c not in COLUMNS:
            raise ConfigError("scope column %r not in %s" % (c, TABLE))
    return s


def _filter_pairs(filters):
    if filters is None:
        return []
    if not isinstance(filters, dict):
        _bad("filters must be a dict")
    pairs = []
    for name, v in filters.items():
        if not isinstance(name, str) or name not in COLUMNS:
            _bad("unknown filter column: %r" % (name,))
        if v is None:
            _bad("%s: filter value must not be null" % name)
        spec = _FIELDS.get(name, {"type": "整数"})  # 隐式 id
        t = spec["type"]
        if t == "枚举":
            # 筛选只校验字符串类型，不要求属于当前枚举选项。
            spec = {"type": "文本"}
        v = _norm_value(name, spec, v)
        if t == "整数" and not -(2**63) <= v <= 2**63 - 1:
            _bad("%s: integer out of range" % name)
        if t == "小数":
            try:
                v = float(v)
            except OverflowError:
                _bad("%s: must be a finite number" % name)
            if not math.isfinite(v):
                _bad("%s: must be a finite number" % name)
        pairs.append((name, v))
    return pairs


def _conds(pairs):
    """[(列, 值)] → (WHERE 片段, 参数)。None 用 IS NULL。"""
    parts, params = [], []
    for c, v in pairs:
        if v is None:
            parts.append("%s IS NULL" % c)
        else:
            parts.append("%s = ?" % c)
            params.append(v)
    return (" WHERE " + " AND ".join(parts)) if parts else "", params


def _read_one(conn, key, scope):
    pairs = list(zip(PK, key)) + list(scope.items())
    where, params = _conds(pairs)
    row = conn.execute("SELECT %s FROM %s%s" % (_COLS_SQL, TABLE, where), params).fetchone()
    return None if row is None else row_to_dict(row)


def _ref_col(conn, col, ref):
    for r in conn.execute("PRAGMA foreign_key_list(%s)" % TABLE).fetchall():
        if r[3] == col:
            return r[4] or "id"
    return "id"


def _check_fks(conn, data):
    for name, v in data.items():
        spec = _FIELDS.get(name)
        if not spec or not spec["ref"] or v is None:
            continue
        rc = _ref_col(conn, name, spec["ref"])
        if conn.execute("SELECT 1 FROM %s WHERE %s = ?" % (spec["ref"], rc), (v,)).fetchone() is None:
            raise NotFoundError("%s.%s: %s not found" % (TABLE, name, spec["ref"]))


def _hook_data(data):
    for c in data:
        if c not in COLUMNS:
            raise ConfigError("hook returned unknown column %r for %s" % (c, TABLE))
    return data


def _map_integrity(e):
    msg = str(e)
    if "UNIQUE constraint failed" in msg or "PRIMARY KEY" in msg:
        return _ExistsError("%s already exists" % TABLE)
    if "FOREIGN KEY constraint failed" in msg:
        return NotFoundError("%s: referenced record not found" % TABLE)
    return None


def _execute_write(conn, sql, params):
    try:
        return conn.execute(sql, params)
    except sqlite3.IntegrityError as e:
        err = _map_integrity(e)
        if err is None:
            raise
        raise err from e


def _order_sql(order_by):
    if order_by is None:
        items = [(c, "asc") for c in PK]
    else:
        if isinstance(order_by, (str, bytes)) or not hasattr(order_by, "__iter__"):
            raise ConfigError("order_by must be a sequence of columns or (column, direction)")
        items = []
        for it in order_by:
            if isinstance(it, str):
                col, d = it, "asc"
            elif isinstance(it, (tuple, list)) and len(it) == 2:
                col, d = it
            else:
                raise ConfigError("bad order_by item: %r" % (it,))
            if not isinstance(col, str) or col not in COLUMNS:
                raise ConfigError("order_by column %r not in %s" % (col, TABLE))
            if not isinstance(d, str) or d.lower() not in ("asc", "desc"):
                raise ConfigError("order_by direction must be asc or desc: %r" % (d,))
            items.append((col, d.lower()))
        if not items:
            items = [(c, "asc") for c in PK]
    return ", ".join("%s %s" % (c, d.upper()) for c, d in items)


# ---------------------------------------------------------------- 读

def one(conn, user, now, key):
    ctx = Ctx(conn, user, now, TABLE)
    run_guard("one", ctx)
    key = _key(key)
    row = _read_one(conn, key, _scope("one", ctx))
    if row is None:
        raise _not_found()
    return run_present(ctx, row)


def list_rows(conn, user, now, order_by=None, filters=None):
    return _list(conn, user, now, order_by, filters)


def _list(conn, user, now, order_by, filters, raw_error=None):
    ctx = Ctx(conn, user, now, TABLE)
    run_guard("list", ctx)
    if raw_error is not None:
        raise raw_error
    pairs = _filter_pairs(filters)
    scope = _scope("list", ctx)
    where, params = _conds(list(scope.items()) + pairs)
    order_sql = _order_sql(order_by)
    rows = conn.execute("SELECT %s FROM %s%s ORDER BY %s"
                        % (_COLS_SQL, TABLE, where, order_sql), params).fetchall()
    return [run_present(ctx, row_to_dict(r)) for r in rows]


# ---------------------------------------------------------------- 写

def create(conn, user, now, payload):
    ctx = Ctx(conn, user, now, TABLE)
    run_guard("create", ctx)
    _check_body(payload)
    data = validate(run_accept("create", ctx, payload))
    with write_tx(conn):
        _check_fks(conn, data)
        data = _hook_data(run_before_write("create", ctx, data))
        cols = [c for c in COLUMNS if c in data]
        if cols:
            sql = "INSERT INTO %s (%s) VALUES (%s)" % (
                TABLE, ", ".join(cols), ", ".join("?" for _ in cols))
        else:
            sql = "INSERT INTO %s DEFAULT VALUES" % TABLE
        cur = _execute_write(conn, sql, [data[c] for c in cols])
        key = tuple(data[c] if c in data else cur.lastrowid for c in PK)
        row = _read_one(conn, key, {})
        run_after_write("create", ctx, row)
    return run_present(ctx, row)


def update(conn, user, now, key, payload):
    ctx = Ctx(conn, user, now, TABLE)
    run_guard("update", ctx)
    key = _key(key)
    _check_body(payload)
    data = validate(run_accept("update", ctx, payload), partial=True)
    with write_tx(conn):
        cur_row = _read_one(conn, key, _scope("update", ctx))
        if cur_row is None:
            raise _not_found()
        _check_fks(conn, data)
        ctx.current = cur_row
        data = _hook_data(run_before_write("update", ctx, data))
        cols = [c for c in COLUMNS if c in data]
        if cols:
            where, wparams = _conds(list(zip(PK, key)))
            _execute_write(conn, "UPDATE %s SET %s%s" % (
                TABLE, ", ".join("%s = ?" % c for c in cols), where),
                [data[c] for c in cols] + wparams)
        new_key = tuple(data.get(c, k) for c, k in zip(PK, key))
        row = _read_one(conn, new_key, {})
        run_after_write("update", ctx, row)
    return run_present(ctx, row)


def delete(conn, user, now, key):
    ctx = Ctx(conn, user, now, TABLE)
    run_guard("delete", ctx)
    key = _key(key)
    with write_tx(conn):
        row = _read_one(conn, key, _scope("delete", ctx))
        if row is None:
            raise _not_found()
        run_before_write("delete", ctx, dict(row))
        where, params = _conds(list(zip(PK, key)))
        conn.execute("DELETE FROM %s%s" % (TABLE, where), params)
        run_after_write("delete", ctx, dict(row))
    return None
