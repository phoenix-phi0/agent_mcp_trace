"""interval_rules@1 —— 时间区间规则钩子工厂（no_overlap / aligned / max_span / not_past）。

只依赖标准库。钩子只在 ctx.conn 上读，不写、不开事务、不调 write_tx、不读系统时钟（时间用 ctx.now）。
"""

import re

__all__ = [
    'InvalidIntervalError', 'NotPastError', 'NotAlignedError', 'SpanTooLongError',
    'OverlapError', 'make_before_write', 'install', 'BLOCK_NAME', 'BLOCK_VERSION',
]

BLOCK_NAME = 'interval_rules'
BLOCK_VERSION = 1

_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


class InvalidIntervalError(Exception):
    code = 'INVALID_INTERVAL'
    http_status = 400

    def __init__(self, message=None):
        self.message = message if message is not None else 'end must be greater than start'
        Exception.__init__(self, self.message)


class NotPastError(Exception):
    code = 'IN_THE_PAST'
    http_status = 400

    def __init__(self, message=None):
        self.message = message if message is not None else 'start is in the past'
        Exception.__init__(self, self.message)


class NotAlignedError(Exception):
    code = 'NOT_ALIGNED'
    http_status = 400

    def __init__(self, message=None):
        self.message = message if message is not None else 'start/end not aligned'
        Exception.__init__(self, self.message)


class SpanTooLongError(Exception):
    code = 'SPAN_TOO_LONG'
    http_status = 400

    def __init__(self, message=None):
        self.message = message if message is not None else 'interval too long'
        Exception.__init__(self, self.message)


class OverlapError(Exception):
    code = 'OVERLAP'
    http_status = 409

    def __init__(self, message=None):
        self.message = message if message is not None else 'interval overlaps an existing one'
        Exception.__init__(self, self.message)


def _check_ident(value, what):
    if not isinstance(value, str):
        raise TypeError('%s must be str' % what)
    if not _IDENT.fullmatch(value):
        raise ValueError('invalid %s: %r' % (what, value))


def _check_pos_int(value, what):
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError('%s must be int or None' % what)
    if value <= 0:
        raise ValueError('%s must be > 0' % what)


def make_before_write(table, *, start='start_ts', end='end_ts', id_col='id',
                      no_overlap=False, overlap_by=(), aligned=None,
                      max_span=None, not_past=False):
    """返回 before_write(op, ctx, data) -> dict。"""
    _check_ident(table, 'table')
    _check_ident(start, 'start')
    _check_ident(end, 'end')
    _check_ident(id_col, 'id_col')
    if not isinstance(overlap_by, (tuple, list)):
        raise TypeError('overlap_by must be tuple or list')
    for c in overlap_by:
        _check_ident(c, 'overlap_by column')
    _check_pos_int(aligned, 'aligned')
    _check_pos_int(max_span, 'max_span')
    group = tuple(overlap_by)

    sql = 'SELECT 1 FROM %s WHERE %s < ? AND %s > ?' % (table, start, end)
    for c in group:
        sql += ' AND %s IS ?' % c
    sql_upd = sql + ' AND %s != ? LIMIT 1' % id_col
    sql += ' LIMIT 1'

    def before_write(op, ctx, data):
        if op not in ('create', 'update'):
            return data
        is_update = op == 'update'
        if is_update:
            group_in = any(c in data for c in group)
            if start not in data and end not in data and not group_in:
                return data
            do_past = not_past and start in data
            do_iv = start in data or end in data
            do_overlap = no_overlap
            if not (do_past or do_iv or do_overlap):
                return data
            if ctx.current is None:
                raise RuntimeError('ctx.current is required for update')
            cur = ctx.current
            s = data[start] if start in data else cur[start]
            e = data[end] if end in data else cur[end]
        else:
            do_past = not_past
            do_iv = True
            do_overlap = no_overlap
            s = data.get(start)
            e = data.get(end)
        if s is None or e is None:
            return data

        if do_past and s < ctx.now:
            raise NotPastError()
        if do_iv:
            if not e > s:
                raise InvalidIntervalError()
            if aligned is not None and (s % aligned != 0 or e % aligned != 0):
                raise NotAlignedError()
            if max_span is not None and e - s > max_span:
                raise SpanTooLongError()
        if do_overlap:
            params = [e, s]
            for c in group:
                if c in data:
                    params.append(data[c])
                elif is_update:
                    params.append(ctx.current[c])
                else:
                    params.append(None)
            if is_update:
                params.append(ctx.current[id_col])
            row = ctx.conn.execute(sql_upd if is_update else sql, params).fetchone()
            if row is not None:
                raise OverlapError()
        return data

    before_write.errors = (InvalidIntervalError, NotPastError, NotAlignedError,
                           SpanTooLongError, OverlapError)
    return before_write


def install(slots, table, **rules):
    """slots.add('before_write', make_before_write(table, **rules))；不登记不可改列。"""
    hook = make_before_write(table, **rules)
    slots.add('before_write', hook)
