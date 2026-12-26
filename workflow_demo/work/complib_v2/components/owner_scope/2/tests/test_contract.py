"""owner_scope@2 契约测试。被测包须在导入路径上（库内运行或契约沙箱）。"""

import ast
import os
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..')))

import owner_scope  # noqa: E402
from owner_scope import install, make_accept, make_scope  # noqa: E402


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
    assert (owner_scope.BLOCK_NAME, owner_scope.BLOCK_VERSION) == ('owner_scope', 2)


def test_scope_normal_admin_and_custom_column():
    user = {'id': 7}
    assert make_scope()('list', mkctx(user)) == {'user_id': 7}
    assert make_scope(is_admin=lambda u: False)('list', mkctx(user)) == {'user_id': 7}
    assert make_scope(is_admin=lambda u: True)('list', mkctx(user)) == {}
    assert make_scope('owner')('list', mkctx(user)) == {'owner': 7}


def test_user_none_raises_before_is_admin():
    calls = []
    with pytest.raises(RuntimeError):
        make_scope(is_admin=calls.append)('list', mkctx())
    with pytest.raises(RuntimeError):
        make_accept()('create', mkctx(), {'title': 'x'})
    assert calls == []


def test_accept_create_overrides_forged_without_mutating():
    payload = {'title': 't', 'user_id': 999}
    assert make_accept()('create', mkctx({'id': 5}), payload) == {'title': 't', 'user_id': 5}
    assert payload == {'title': 't', 'user_id': 999}


def test_accept_update_keeps_payload():
    payload = {'title': 'x', 'user_id': 9}
    out = make_accept()('update', mkctx({'id': 5}), payload)
    assert out == payload and out is not payload


def test_errors_attr():
    assert make_scope().errors == () and make_accept().errors == ()


@pytest.mark.parametrize('bad, error', [('user_id\n', ValueError), ('1a', ValueError), ('', ValueError),
                                        (5, TypeError), (None, TypeError)])
def test_bad_column(bad, error):
    slots = FakeSlots()
    for call in (make_scope, make_accept, lambda c: install(slots, c)):
        with pytest.raises(error):
            call(bad)
    assert slots.added == [] and slots.immutable == []


def test_is_admin_not_callable():
    slots = FakeSlots()
    with pytest.raises(TypeError):
        install(slots, is_admin='x')
    assert slots.added == [] and slots.immutable == []


def test_install_registers():
    for args, column in (((), 'user_id'), (('owner',), 'owner')):
        slots = FakeSlots()
        assert install(slots, *args) is None
        assert [name for name, _ in slots.added] == ['scope', 'accept']
        assert slots.immutable == [column]


def test_install_missing_methods():
    with pytest.raises(AttributeError):
        install(object())


def test_source_imports_stdlib_only():
    with open(owner_scope.__file__, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, '不得相对导入'
            mods.add((node.module or '').split('.')[0])
    assert mods == {'re'}
