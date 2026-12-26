"""rename_fields@1 契约测试。在块目录（components/rename_fields/1）下运行 pytest。"""

import ast
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCK_DIR = os.path.abspath(os.path.join(HERE, '..'))
sys.path.insert(0, BLOCK_DIR)

import rename_fields  # noqa: E402
from rename_fields import (  # noqa: E402
    RenameConflictError, install, make_accept, make_present)


class Ctx:
    def __init__(self, conn=None):
        self.conn = conn


class FakeSlots:
    def __init__(self):
        self.added = []
        self.immutable = []

    def add(self, slot, hook):
        self.added.append((slot, hook))

    def register_immutable(self, column):
        self.immutable.append(column)


@pytest.fixture
def conn():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, title TEXT, start_ts INTEGER, end_ts INTEGER)')
    yield c
    c.close()


# 1
def test_accept_full_and_partial_no_mutation():
    acc = make_accept()
    p = {'start': 1, 'end': 2, 'title': 'x'}
    out = acc('create', Ctx(), p)
    assert out == {'start_ts': 1, 'end_ts': 2, 'title': 'x'}
    assert out is not p
    assert p == {'start': 1, 'end': 2, 'title': 'x'}
    out2 = acc('update', Ctx(), {'start': 5})
    assert out2 == {'start_ts': 5}
    assert 'end_ts' not in out2


# 2
@pytest.mark.parametrize('payload', [
    {'start': 1, 'start_ts': 2},
    {'end': 1, 'end_ts': 2},
])
def test_accept_conflict_raises(payload):
    with pytest.raises(RenameConflictError) as ei:
        make_accept()('create', Ctx(), payload)
    e = ei.value
    assert e.code == 'INVALID_INPUT'
    assert e.http_status == 400
    assert isinstance(e.message, str) and e.message


def test_conflict_error_shape():
    assert RenameConflictError.__bases__ == (Exception,)
    assert RenameConflictError('m').message == 'm'
    assert RenameConflictError().message


# 3
def test_errors_attributes():
    assert make_accept().errors == (RenameConflictError,)
    assert make_present().errors == ()


# 4
def test_custom_same_name_start():
    acc = make_accept(start='start', end='end_ts')
    assert acc('create', Ctx(), {'start': 1, 'end': 2}) == {'start': 1, 'end_ts': 2}
    assert acc('create', Ctx(), {'start': 1, 'start_ts': 9}) == {'start': 1, 'start_ts': 9}
    pr = make_present(start='start', end='end_ts')
    assert pr(Ctx(), {'start': 1, 'end_ts': 2}) == {'start': 1, 'end': 2}


# 5
def test_present_row_and_dict(conn):
    conn.execute("INSERT INTO events VALUES(1,'t',10,20)")
    row = conn.execute('SELECT * FROM events').fetchone()
    pr = make_present()
    expect = {'id': 1, 'title': 't', 'start': 10, 'end': 20}
    for src in (row, dict(row)):
        out = pr(Ctx(conn), src)
        assert out == expect
        assert 'start_ts' not in out and 'end_ts' not in out


def test_present_missing_columns_no_external_keys():
    out = make_present()(Ctx(), {'id': 1, 'title': 't'})
    assert out == {'id': 1, 'title': 't'}
    out = make_present()(Ctx(), {'start_ts': 3})
    assert out == {'start': 3}


# 6
def test_roundtrip(conn):
    acc, pr = make_accept(), make_present()
    d = acc('create', Ctx(conn), {'start': 1, 'end': 2, 'title': 'x'})
    conn.execute('INSERT INTO events(title,start_ts,end_ts) VALUES(:title,:start_ts,:end_ts)', d)
    row = conn.execute('SELECT * FROM events').fetchone()
    out = pr(Ctx(conn), row)
    assert out['start'] == 1 and out['end'] == 2 and out['title'] == 'x'
    assert 'start_ts' not in out


def test_roundtrip_custom_columns():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.execute('CREATE TABLE ev(id INTEGER PRIMARY KEY, begin_at INTEGER, finish_at INTEGER)')
    d = make_accept('begin_at', 'finish_at')('create', Ctx(c), {'start': 3, 'end': 4})
    assert d == {'begin_at': 3, 'finish_at': 4}
    c.execute('INSERT INTO ev(begin_at,finish_at) VALUES(:begin_at,:finish_at)', d)
    row = c.execute('SELECT * FROM ev').fetchone()
    out = make_present('begin_at', 'finish_at')(Ctx(c), row)
    assert out == {'id': 1, 'start': 3, 'end': 4}
    c.close()


# 7
@pytest.mark.parametrize('factory', [make_accept, make_present])
class TestFactoryErrors:
    def test_trailing_newline(self, factory):
        with pytest.raises(ValueError):
            factory(start='start_ts\n')
        with pytest.raises(ValueError):
            factory(end='end_ts\n')

    @pytest.mark.parametrize('bad', [1, None])
    def test_non_str(self, factory, bad):
        with pytest.raises(TypeError):
            factory(start=bad)
        with pytest.raises(TypeError):
            factory(end=bad)

    def test_same_name(self, factory):
        with pytest.raises(ValueError):
            factory(start='x', end='x')

    @pytest.mark.parametrize('bad', ['a-b', '1a', '', 'a b'])
    def test_invalid_chars(self, factory, bad):
        with pytest.raises(ValueError):
            factory(start=bad)
        with pytest.raises(ValueError):
            factory(end=bad)

    def test_collides_with_other_external_key(self, factory):
        with pytest.raises(ValueError):
            factory(start='end')
        with pytest.raises(ValueError):
            factory(end='start')


# 8
def test_install_registers_both_hooks():
    s = FakeSlots()
    install(s)
    assert [n for n, _ in s.added] == ['accept', 'present']
    assert s.added[0][1].errors == (RenameConflictError,)
    assert s.added[1][1].errors == ()
    assert s.immutable == []


def test_install_custom_names():
    s = FakeSlots()
    install(s, 'begin_at', 'finish_at')
    assert s.added[0][1]('create', Ctx(), {'start': 1}) == {'begin_at': 1}


def test_install_without_add_raises():
    with pytest.raises(AttributeError):
        install(object())


# 9
def test_only_stdlib_imports():
    src_path = os.path.join(BLOCK_DIR, 'rename_fields', '__init__.py')
    with open(src_path, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            mods.add((node.module or '').split('.')[0])
    assert mods <= set(sys.stdlib_module_names)


def test_block_constants():
    assert rename_fields.BLOCK_NAME == 'rename_fields'
    assert rename_fields.BLOCK_VERSION == 1
