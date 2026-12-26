"""rename_fields@1 —— 对外字段名 start/end 与库内列名互换（accept 与 present 两头）。

只依赖标准库。钩子只读入参，不改入参，返回新 dict。
"""

import re

__all__ = ['make_accept', 'make_present', 'install', 'RenameConflictError']

BLOCK_NAME = 'rename_fields'
BLOCK_VERSION = 1

_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


class RenameConflictError(Exception):
    code = 'INVALID_INPUT'
    http_status = 400

    def __init__(self, message=None):
        if message is None:
            message = 'external field and its internal column name given together'
        self.message = message
        super().__init__(message)


def _check_args(start, end):
    for s in (start, end):
        if not isinstance(s, str):
            raise TypeError('column name must be str')
        if not _IDENT.fullmatch(s):
            raise ValueError('invalid column name: %r' % (s,))
    if start == end:
        raise ValueError('start and end must differ')
    if start == 'end' or end == 'start':
        raise ValueError('internal column name collides with another external key')


def make_accept(start='start_ts', end='end_ts'):
    """返回 accept(op, ctx, payload)：外部 start/end → 内部列名。"""
    _check_args(start, end)
    pairs = (('start', start), ('end', end))

    def accept(op, ctx, payload):
        out = dict(payload)
        for ext, col in pairs:
            if ext == col or ext not in out:
                continue
            if col in out:
                raise RenameConflictError('both %r and %r given' % (ext, col))
            out[col] = out.pop(ext)
        return out

    accept.errors = (RenameConflictError,)
    return accept


def make_present(start='start_ts', end='end_ts'):
    """返回 present(ctx, row)：内部列名 → 外部 start/end。"""
    _check_args(start, end)
    pairs = (('start', start), ('end', end))

    def present(ctx, row):
        if isinstance(row, dict) or not hasattr(row, 'keys'):
            d = dict(row)
        else:
            d = {k: row[k] for k in row.keys()}
        for ext, col in pairs:
            if ext == col or col not in d:
                continue
            d[ext] = d.pop(col)
        return d

    present.errors = ()
    return present


def install(slots, start='start_ts', end='end_ts'):
    """挂 accept 与 present 两个插槽；不登记不可改列。"""
    slots.add('accept', make_accept(start, end))
    slots.add('present', make_present(start, end))
