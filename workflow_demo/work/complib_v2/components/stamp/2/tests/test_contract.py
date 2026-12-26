"""stamp@2 契约测试。被测包须在导入路径上（库内运行或契约沙箱）。"""

import ast
import os
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..')))

import stamp  # noqa: E402


class FakeSlots:
    def __init__(self):
        self.calls = []

    def add(self, name, hook):
        self.calls.append(('add', name, hook))

    def register_immutable(self, column):
        self.calls.append(('immutable', column))


def ctx(now=1000):
    return SimpleNamespace(conn=None, now=now, user=None, entity='items', current=None)


def test_constants():
    assert (stamp.BLOCK_NAME, stamp.BLOCK_VERSION) == ('stamp', 2)


def test_create_fills_and_overrides_without_mutating():
    payload = {'title': 'a', 'created_at': 5}
    out = stamp.make_accept()('create', ctx(42), payload)
    assert out == {'title': 'a', 'created_at': 42}
    assert payload == {'title': 'a', 'created_at': 5}


def test_update_does_not_add_column():
    payload = {'title': 'x'}
    out = stamp.make_accept()('update', ctx(9), payload)
    assert out == {'title': 'x'} and out is not payload


def test_errors_empty_tuple():
    assert stamp.make_accept().errors == ()


def test_custom_column():
    assert stamp.make_accept('born_at')('create', ctx(8), {'born_at': 1}) == {'born_at': 8}
    slots = FakeSlots()
    stamp.install(slots, 'born_at')
    assert ('immutable', 'born_at') in slots.calls


@pytest.mark.parametrize('bad, error', [('created_at\n', ValueError), ('1a', ValueError), ('', ValueError),
                                        (None, TypeError), (1, TypeError)])
def test_bad_column(bad, error):
    slots = FakeSlots()
    with pytest.raises(error):
        stamp.make_accept(bad)
    with pytest.raises(error):
        stamp.install(slots, bad)
    assert slots.calls == []


def test_install_records_calls():
    slots = FakeSlots()
    assert stamp.install(slots) is None
    assert slots.calls[0][:2] == ('add', 'accept') and callable(slots.calls[0][2])
    assert slots.calls[1:] == [('immutable', 'created_at')]


def test_install_slots_missing_methods():
    with pytest.raises(AttributeError):
        stamp.install(object())


def test_only_stdlib_imports():
    with open(stamp.__file__, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split('.')[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            mods.add((node.module or '').split('.')[0])
    assert mods == {'re'}
