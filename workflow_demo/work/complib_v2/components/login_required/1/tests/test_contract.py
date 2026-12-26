"""login_required@1 契约测试。包目录在本文件上一级（暂存布局与登记沙箱布局均适用）。"""

import ast
import os
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..')))

import login_required  # noqa: E402
from login_required import UnauthenticatedError, install, make_guard  # noqa: E402

ALL_OPS = ('list', 'one', 'create', 'update', 'delete')


class FakeSlots:
    def __init__(self):
        self.added = []
        self.immutable = []

    def add(self, name, hook):
        self.added.append((name, hook))

    def register_immutable(self, column):
        self.immutable.append(column)


def mkctx(user=None):
    return SimpleNamespace(conn=None, user=user, now=1000, entity='notes', current=None)


def test_constants():
    assert login_required.BLOCK_NAME == 'login_required'
    assert login_required.BLOCK_VERSION == 1


def test_error_duck_type():
    e = UnauthenticatedError()
    assert isinstance(e, Exception)
    assert e.code == 'UNAUTHENTICATED' and e.http_status == 401
    assert e.message == 'authentication required'
    assert UnauthenticatedError('x').message == 'x'


@pytest.mark.parametrize('op', ALL_OPS)
def test_all_ops_anonymous_raises(op):
    with pytest.raises(UnauthenticatedError):
        make_guard()(op, mkctx())


@pytest.mark.parametrize('op', ALL_OPS)
def test_all_ops_logged_in_ok(op):
    assert make_guard()(op, mkctx({'id': 1})) is None


def test_subset_ops():
    g = make_guard(('create', 'delete'))
    assert g('list', mkctx()) is None
    assert g('one', mkctx()) is None
    with pytest.raises(UnauthenticatedError):
        g('create', mkctx())
    with pytest.raises(UnauthenticatedError):
        g('delete', mkctx())
    assert g('create', mkctx({'id': 1})) is None
    g2 = make_guard(['list'])
    with pytest.raises(UnauthenticatedError):
        g2('list', mkctx())
    assert g2('update', mkctx()) is None


@pytest.mark.parametrize('bad', ['list', 5, {'list'}, 'create', object()])
def test_ops_type_error(bad):
    with pytest.raises(TypeError):
        make_guard(bad)
    with pytest.raises(TypeError):
        install(FakeSlots(), bad)


def test_ops_element_type_error():
    with pytest.raises(TypeError):
        make_guard(['list', 3])


@pytest.mark.parametrize('bad', [['drop'], ('list', 'nope'), [], ()])
def test_ops_value_error(bad):
    with pytest.raises(ValueError):
        make_guard(bad)
    s = FakeSlots()
    with pytest.raises(ValueError):
        install(s, bad)
    assert s.added == []


def test_errors_attr():
    assert make_guard().errors == (UnauthenticatedError,)
    assert make_guard(['list']).errors == (UnauthenticatedError,)


def test_install_registers_guard_only():
    s = FakeSlots()
    assert install(s) is None
    assert [n for n, _ in s.added] == ['guard']
    assert s.immutable == []
    s2 = FakeSlots()
    install(s2, ['create'])
    hook = s2.added[0][1]
    assert hook('list', mkctx()) is None
    with pytest.raises(UnauthenticatedError):
        hook('create', mkctx())
    assert s2.immutable == []


def test_install_missing_add():
    with pytest.raises(AttributeError):
        install(object())


def test_guard_does_not_touch_ctx():
    user = {'id': 1}
    ctx = mkctx(user)
    before = dict(vars(ctx))
    make_guard()('update', ctx)
    assert vars(ctx) == before and ctx.user is user
    anon = mkctx()
    with pytest.raises(UnauthenticatedError):
        make_guard()('list', anon)
    assert anon.user is None


def test_source_imports_stdlib_only():
    path = os.path.join(HERE, '..', 'login_required', '__init__.py')
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        assert not isinstance(node, (ast.Import, ast.ImportFrom)), '组件不应有任何 import'
