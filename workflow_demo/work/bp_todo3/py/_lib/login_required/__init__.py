"""login_required@1：未登录守卫。guard 钩子在指定操作上 ctx.user 为 None 时抛 UnauthenticatedError。只依赖标准库。"""

BLOCK_NAME = 'login_required'
BLOCK_VERSION = 1

_ALL_OPS = ('list', 'one', 'create', 'update', 'delete')


class UnauthenticatedError(Exception):
    code = 'UNAUTHENTICATED'
    http_status = 401

    def __init__(self, message='authentication required'):
        super().__init__(message)
        self.message = message


def make_guard(ops=None):
    if ops is None:
        watched = frozenset(_ALL_OPS)
    else:
        if not isinstance(ops, (list, tuple)):
            raise TypeError('ops 必须是 None、list 或 tuple')
        if len(ops) == 0:
            raise ValueError('ops 不能为空')
        for op in ops:
            if not isinstance(op, str):
                raise TypeError('ops 元素必须是 str: %r' % (op,))
            if op not in _ALL_OPS:
                raise ValueError('未知操作: %r' % (op,))
        watched = frozenset(ops)

    def guard(op, ctx):
        if op in watched and ctx.user is None:
            raise UnauthenticatedError()
        return None

    guard.errors = (UnauthenticatedError,)
    return guard


def install(slots, ops=None):
    guard = make_guard(ops)
    slots.add('guard', guard)
