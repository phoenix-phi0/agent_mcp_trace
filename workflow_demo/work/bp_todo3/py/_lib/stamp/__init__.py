"""stamp@2 —— 创建时把指定列填为 ctx.now，并登记该列创建后不可改。

只依赖标准库。钩子只用 ctx.now，不读系统时钟，不调用 write_tx。
代码行为与 @1 相同；@2 在 attrs 中声明所需列（created_at 整数必填，写），供装配时补列与核对。
"""

import re

__all__ = ['make_accept', 'install']

BLOCK_NAME = 'stamp'
BLOCK_VERSION = 2

_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def _check_column(column):
    if not isinstance(column, str):
        raise TypeError('column must be str')
    if not _IDENT.fullmatch(column):
        raise ValueError('invalid column name: %r' % (column,))


def make_accept(column='created_at'):
    """返回 accept(op, ctx, payload)：create 时 payload[column]=ctx.now，其他 op 原样拷贝。"""
    _check_column(column)

    def accept(op, ctx, payload):
        out = dict(payload)
        if op == 'create':
            out[column] = ctx.now
        return out

    accept.errors = ()
    return accept


def install(slots, column='created_at'):
    """挂 accept 钩子并登记 column 不可改。"""
    hook = make_accept(column)
    slots.add('accept', hook)
    slots.register_immutable(column)
