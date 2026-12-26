"""owner_scope@2：按属主过滤、创建时覆盖属主、属主列不可改。只依赖标准库。

代码行为与 @1 相同；@2 在 attrs 中声明所需列（user_id 整数必填，写）和上下文（user.id），供装配时补列与核对。
"""

import re

BLOCK_NAME = 'owner_scope'
BLOCK_VERSION = 2

_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def _check_column(column):
    if not isinstance(column, str):
        raise TypeError('column 必须是 str')
    if not _IDENT.fullmatch(column):
        raise ValueError('column 不是合法标识符: %r' % (column,))


def make_scope(column='user_id', *, is_admin=None):
    _check_column(column)
    if is_admin is not None and not callable(is_admin):
        raise TypeError('is_admin 必须可调用或为 None')

    def scope(op, ctx):
        user = ctx.user
        if user is None:
            raise RuntimeError('owner_scope: ctx.user 为 None')
        if is_admin is not None and is_admin(user):
            return {}
        return {column: user['id']}

    scope.errors = ()
    return scope


def make_accept(column='user_id'):
    _check_column(column)

    def accept(op, ctx, payload):
        if op == 'create':
            user = ctx.user
            if user is None:
                raise RuntimeError('owner_scope: ctx.user 为 None')
            out = dict(payload)
            out[column] = user['id']
            return out
        return dict(payload)

    accept.errors = ()
    return accept


def install(slots, column='user_id', *, is_admin=None):
    scope = make_scope(column, is_admin=is_admin)
    accept = make_accept(column)
    slots.add('scope', scope)
    slots.add('accept', accept)
    slots.register_immutable(column)
