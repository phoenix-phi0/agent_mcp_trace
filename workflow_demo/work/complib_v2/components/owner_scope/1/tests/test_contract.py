"""owner_scope@1 契约测试。在块目录（components/owner_scope/1）下运行 pytest。"""

import ast
import os
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..')))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..', '..', '..', 'sqlite_store', '1')))

import owner_scope  # noqa: E402
from owner_scope import install, make_accept, make_scope  # noqa: E402
from sqlite_store import connect, write_tx  # noqa: E402


class FakeSlots:
    def __init__(self):
        self.added = []
        self.immutable = []

    def add(self, name, hook):
        self.added.append((name, hook))

    def register_immutable(self, column):
        self.immutable.append(column)


def mkctx(conn=None, user=None):
    return SimpleNamespace(conn=conn, user=user, now=1000, entity='notes', current=None)


class Counter:
    def __init__(self, result=True):
        self.calls = 0
        self.result = result

    def __call__(self, user):
        self.calls += 1
        return self.result


@pytest.fixture
def conn():
    c = connect(':memory:')
    c.execute('CREATE TABLE notes(id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT)')
    c.execute("INSERT INTO notes(id,user_id,title) VALUES (1,1,'a'),(2,2,'b')")
    yield c
    c.close()


def test_constants():
    assert owner_scope.BLOCK_NAME == 'owner_scope'
    assert owner_scope.BLOCK_VERSION == 1


def test_scope_normal_and_admin(conn):
    user = {'id': 7}
    assert make_scope()('list', mkctx(conn, user)) == {'user_id': 7}
    assert make_scope(is_admin=lambda u: False)('list', mkctx(conn, user)) == {'user_id': 7}
    assert make_scope(is_admin=lambda u: True)('list', mkctx(conn, user)) == {}
    assert make_scope('owner')('list', mkctx(conn, user)) == {'owner': 7}


def test_user_none_raises_before_is_admin():
    c = Counter()
    with pytest.raises(RuntimeError):
        make_scope(is_admin=c)('list', mkctx())
    with pytest.raises(RuntimeError):
        make_accept()('create', mkctx(), {'title': 'x'})
    assert c.calls == 0


def test_accept_create_overrides_forged():
    payload = {'title': 't', 'user_id': 999}
    out = make_accept()('create', mkctx(user={'id': 5}), payload)
    assert out == {'title': 't', 'user_id': 5}
    assert payload == {'title': 't', 'user_id': 999}
    assert out is not payload


def test_accept_create_admin_records_self():
    out = make_accept()('create', mkctx(user={'id': 1, 'admin': True}), {'user_id': 3})
    assert out['user_id'] == 1


def test_accept_update_keeps_payload():
    payload = {'title': 'x', 'user_id': 9}
    out = make_accept()('update', mkctx(user={'id': 5}), payload)
    assert out == payload and out is not payload
    assert make_accept()('update', mkctx(user=None), {'title': 'x'}) == {'title': 'x'}


def test_errors_attr():
    assert make_scope().errors == ()
    assert make_accept().errors == ()


@pytest.mark.parametrize('bad', ['user_id\n', '1a', 'a b', ''])
def test_bad_column_value_error(bad):
    with pytest.raises(ValueError):
        make_scope(bad)
    with pytest.raises(ValueError):
        make_accept(bad)
    with pytest.raises(ValueError):
        install(FakeSlots(), bad)


@pytest.mark.parametrize('bad', [5, None])
def test_bad_column_type_error(bad):
    with pytest.raises(TypeError):
        make_scope(bad)
    with pytest.raises(TypeError):
        make_accept(bad)
    with pytest.raises(TypeError):
        install(FakeSlots(), bad)


def test_is_admin_not_callable():
    with pytest.raises(TypeError):
        make_scope(is_admin='x')
    s = FakeSlots()
    with pytest.raises(TypeError):
        install(s, is_admin='x')
    assert s.added == [] and s.immutable == []


def test_install_registers():
    s = FakeSlots()
    assert install(s) is None
    assert [n for n, _ in s.added] == ['scope', 'accept']
    assert s.immutable == ['user_id']
    s2 = FakeSlots()
    install(s2, 'owner', is_admin=lambda u: True)
    assert [n for n, _ in s2.added] == ['scope', 'accept']
    assert s2.immutable == ['owner']
    assert s2.added[0][1]('list', mkctx(user={'id': 1})) == {}
    assert s2.added[1][1]('create', mkctx(user={'id': 1}), {})['owner'] == 1


def test_install_missing_methods():
    with pytest.raises(AttributeError):
        install(object())

    class OnlyAdd:
        def add(self, n, h):
            pass
    with pytest.raises(AttributeError):
        install(OnlyAdd())


# ---- 迷你基座 ----

def mini_update(slots, conn, user, row_id, payload):
    hooks = dict(slots.added)
    ctx = mkctx(conn, user)
    body = hooks['accept']('update', ctx, payload)
    if any(k in slots.immutable for k in body):
        return 400
    where = hooks['scope']('update', ctx)
    sql = 'UPDATE notes SET title=? WHERE id=?'
    args = [body['title'], row_id]
    for k, v in where.items():
        sql += ' AND %s=?' % k
        args.append(v)
    with write_tx(conn) as c:
        cur = c.execute(sql, args)
    return 404 if cur.rowcount == 0 else 200


def test_mini_base_update_with_owner_column_400(conn):
    s = FakeSlots()
    install(s)
    assert mini_update(s, conn, {'id': 1}, 1, {'title': 'z', 'user_id': 2}) == 400
    assert conn.execute('SELECT title FROM notes WHERE id=1').fetchone()[0] == 'a'


def test_mini_base_admin_edits_other_keeps_owner(conn):
    s = FakeSlots()
    install(s, is_admin=lambda u: u.get('admin'))
    assert mini_update(s, conn, {'id': 1, 'admin': True}, 2, {'title': 'new'}) == 200
    row = conn.execute('SELECT user_id, title FROM notes WHERE id=2').fetchone()
    assert (row[0], row[1]) == (2, 'new')


def test_mini_base_user_edits_other_404(conn):
    s = FakeSlots()
    install(s, is_admin=lambda u: u.get('admin'))
    assert mini_update(s, conn, {'id': 1}, 2, {'title': 'new'}) == 404
    assert conn.execute('SELECT title FROM notes WHERE id=2').fetchone()[0] == 'b'
    assert mini_update(s, conn, {'id': 1}, 1, {'title': 'mine'}) == 200


def test_source_imports_stdlib_only():
    path = os.path.join(HERE, '..', 'owner_scope', '__init__.py')
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, '不得相对导入'
            mods.add((node.module or '').split('.')[0])
    assert mods == {'re'}
