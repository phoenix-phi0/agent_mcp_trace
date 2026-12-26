"""stamp@1 契约测试。在块目录（components/stamp/1）下运行 pytest。"""

import ast
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCK_DIR = os.path.abspath(os.path.join(HERE, '..'))
sys.path.insert(0, BLOCK_DIR)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..', '..', '..', 'sqlite_store', '1')))

import stamp  # noqa: E402
from sqlite_store import connect, write_tx  # noqa: E402


class Ctx:
    def __init__(self, conn=None, now=1000, user=None, entity='items', current=None):
        self.conn, self.now, self.user, self.entity, self.current = conn, now, user, entity, current


class FakeSlots:
    def __init__(self):
        self.calls = []

    def add(self, name, hook):
        self.calls.append(('add', name, hook))

    def register_immutable(self, column):
        self.calls.append(('immutable', column))


class MiniBase:
    """迷你基座：update 的 payload 含已登记不可改列 → 400。"""

    def __init__(self):
        self.hooks, self.immutable = [], set()

    def add(self, name, hook):
        assert name == 'accept'
        self.hooks.append(hook)

    def register_immutable(self, column):
        self.immutable.add(column)

    def handle(self, op, ctx, payload):
        if op == 'update' and self.immutable & set(payload):
            return 400, None
        for h in self.hooks:
            payload = h(op, ctx, payload)
        return 200, payload


def test_constants():
    assert stamp.BLOCK_NAME == 'stamp' and stamp.BLOCK_VERSION == 1


def test_create_fills_and_overrides_without_mutating():
    hook = stamp.make_accept()
    p = {'title': 'a', 'created_at': 5}
    out = hook('create', Ctx(now=42), p)
    assert out == {'title': 'a', 'created_at': 42}
    assert out is not p and p == {'title': 'a', 'created_at': 5}
    assert hook('create', Ctx(now=7), {'title': 'b'})['created_at'] == 7


def test_update_does_not_add_column():
    hook = stamp.make_accept()
    p = {'title': 'x'}
    out = hook('update', Ctx(now=9), p)
    assert out == {'title': 'x'} and out is not p and 'created_at' not in out


def test_minibase_update_with_column_is_400():
    base = MiniBase()
    stamp.install(base)
    assert base.handle('update', Ctx(), {'created_at': 1})[0] == 400
    assert base.handle('update', Ctx(), {'title': 'x'})[0] == 200
    code, out = base.handle('create', Ctx(now=3), {'title': 'x'})
    assert code == 200 and out['created_at'] == 3


def test_created_at_kept_across_updates(tmp_path):
    conn = connect(str(tmp_path / 't.db'))
    try:
        with write_tx(conn):
            conn.execute('CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT, created_at INTEGER)')
        hook = stamp.make_accept()
        p = hook('create', Ctx(conn, now=100), {'title': 't0'})
        with write_tx(conn):
            conn.execute('INSERT INTO items(title, created_at) VALUES (?, ?)', (p['title'], p['created_at']))
        for now in (200, 300, 400):
            u = hook('update', Ctx(conn, now=now), {'title': 't%d' % now})
            with write_tx(conn):
                conn.execute('UPDATE items SET title=? WHERE id=1', (u['title'],))
        row = conn.execute('SELECT title, created_at FROM items WHERE id=1').fetchone()
        assert row['created_at'] == 100 and row['title'] == 't400'
    finally:
        conn.close()


def test_errors_empty_tuple():
    assert stamp.make_accept().errors == ()


def test_custom_column():
    out = stamp.make_accept('born_at')('create', Ctx(now=8), {'born_at': 1})
    assert out == {'born_at': 8}
    s = FakeSlots()
    stamp.install(s, 'born_at')
    assert ('immutable', 'born_at') in s.calls


@pytest.mark.parametrize('bad', ['created_at\n', '1a', 'a-b', ''])
def test_bad_names_value_error(bad):
    with pytest.raises(ValueError):
        stamp.make_accept(bad)
    s = FakeSlots()
    with pytest.raises(ValueError):
        stamp.install(s, bad)
    assert s.calls == []


@pytest.mark.parametrize('bad', [None, 1, b'x'])
def test_non_str_type_error(bad):
    with pytest.raises(TypeError):
        stamp.make_accept(bad)
    with pytest.raises(TypeError):
        stamp.install(FakeSlots(), bad)


def test_install_records_calls():
    s = FakeSlots()
    stamp.install(s)
    assert s.calls[0][:2] == ('add', 'accept') and callable(s.calls[0][2])
    assert s.calls[0][2].errors == ()
    assert s.calls[1] == ('immutable', 'created_at')


def test_install_slots_missing_methods():
    class OnlyAdd:
        def add(self, n, h):
            pass

    with pytest.raises(AttributeError):
        stamp.install(object())
    with pytest.raises(AttributeError):
        stamp.install(OnlyAdd())


def test_only_stdlib_imports():
    src = open(os.path.join(BLOCK_DIR, 'stamp', '__init__.py'), encoding='utf-8').read()
    mods = set()
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            mods |= {a.name.split('.')[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            assert n.level == 0
            mods.add((n.module or '').split('.')[0])
    assert mods <= set(sys.stdlib_module_names)
    assert 'time' not in mods and 'sqlite_store' not in mods
