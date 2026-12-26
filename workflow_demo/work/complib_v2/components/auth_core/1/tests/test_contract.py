"""auth_core@1 契约测试。在块目录（components/auth_core/1）下运行 pytest。

事务入口用 sqlite_store@1（通过 sys.path 引入 ../../sqlite_store/1），auth_core 实现本身不 import 它。
"""

import hashlib
import os
import sqlite3
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, '..')))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, '..', '..', '..', 'sqlite_store', '1')))

import auth_core  # noqa: E402
from auth_core import (  # noqa: E402
    SCHEMA_STATEMENTS, InvalidCredentialsError, UsernameTakenError, ValidationError,
    destroy_session, login, register, resolve_session,
)
from sqlite_store import connect, init_schema, write_tx  # noqa: E402

FAST = 'pbkdf2:sha256:1000'  # 只在测试里传 hash_method
NOW = 1_000_000
PW = 'correct horse'

PROFILE_DDL = (
    'CREATE TABLE IF NOT EXISTS profiles ('
    ' user_id INTEGER PRIMARY KEY REFERENCES users(id),'
    " role TEXT NOT NULL CHECK(role IN ('reader','admin')))"
)


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / 'auth.db'))
    init_schema(c, list(SCHEMA_STATEMENTS) + [PROFILE_DDL])
    yield c
    c.close()


def _register(conn, username='alice', password=PW, now=NOW):
    with write_tx(conn):
        return register(conn, username, password, now, hash_method=FAST)


def _login(conn, username='alice', password=PW, now=NOW, ttl=3600):
    with write_tx(conn):
        return login(conn, username, password, now, ttl, hash_method=FAST)


def _count(conn, table, where='1', params=()):
    return conn.execute('SELECT count(*) FROM %s WHERE %s' % (table, where), params).fetchone()[0]


# ---- 常量与表 ----

def test_schema_statements_only_users_and_sessions(tmp_path):
    assert isinstance(SCHEMA_STATEMENTS, tuple)
    c = connect(str(tmp_path / 'x.db'))
    init_schema(c, SCHEMA_STATEMENTS)
    tables = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    assert tables == {'users', 'sessions'}
    cols = [r[1] for r in c.execute('PRAGMA table_info(users)')]
    assert cols == ['id', 'username', 'password_hash', 'created_at']
    assert auth_core.OWNED_TABLES == ('users', 'sessions')


def test_public_api_has_no_role():
    import inspect
    for fn in (register, login, resolve_session, destroy_session):
        assert 'role' not in inspect.signature(fn).parameters
    assert set(auth_core.__all__) >= {'register', 'login', 'resolve_session', 'destroy_session',
                                      'SCHEMA_STATEMENTS', 'ValidationError', 'UsernameTakenError',
                                      'InvalidCredentialsError'}


def test_block_does_not_import_sqlite_store_or_flask():
    src = open(auth_core.__file__, encoding='utf-8').read()
    assert 'import sqlite_store' not in src and 'from sqlite_store' not in src
    assert 'import flask' not in src and 'from flask' not in src
    assert 'current_app' not in src.split('"""', 2)[2]


# ---- register ----

def test_register_returns_id_and_username(conn):
    user = _register(conn)
    assert set(user) == {'id', 'username'}
    assert user['username'] == 'alice'
    row = conn.execute('SELECT username, password_hash, created_at FROM users WHERE id=?',
                       (user['id'],)).fetchone()
    assert row[0] == 'alice' and row[2] == NOW
    assert row[1].startswith('pbkdf2:sha256:1000$') and PW not in row[1]


def test_register_outside_transaction_raises(conn):
    with pytest.raises(RuntimeError):
        register(conn, 'alice', PW, NOW, hash_method=FAST)
    assert _count(conn, 'users') == 0
    assert not conn.in_transaction


@pytest.mark.parametrize('username', ['ab', 'a' * 33, 'bad name', 'ünï', '\ud800abc', None, 123])
def test_register_rejects_bad_username(conn, username):
    with pytest.raises(ValidationError) as ei:
        _register(conn, username=username)
    assert ei.value.code == 'VALIDATION'
    assert _count(conn, 'users') == 0


@pytest.mark.parametrize('password', ['short', 'x' * 129, 'abcdefg\ud800', None, b'bytespassword'])
def test_register_rejects_bad_password(conn, password):
    with pytest.raises(ValidationError):
        _register(conn, password=password)
    assert _count(conn, 'users') == 0


def test_register_duplicate_case_insensitive(conn):
    _register(conn, 'alice')
    with pytest.raises(UsernameTakenError) as ei:
        _register(conn, 'ALICE')
    assert ei.value.code == 'USERNAME_TAKEN'
    assert _count(conn, 'users') == 0 + 1


def test_extension_table_failure_rolls_back_and_name_reusable(conn):
    with pytest.raises(sqlite3.IntegrityError):
        with write_tx(conn):
            user = register(conn, 'bob', PW, NOW, hash_method=FAST)
            conn.execute('INSERT INTO profiles(user_id, role) VALUES (?, ?)', (user['id'], 'emperor'))
    assert not conn.in_transaction
    assert conn.execute("SELECT 1 FROM users WHERE username='bob'").fetchone() is None
    with write_tx(conn):
        user = register(conn, 'bob', PW, NOW, hash_method=FAST)
        conn.execute('INSERT INTO profiles(user_id, role) VALUES (?, ?)', (user['id'], 'admin'))
    assert conn.execute('SELECT role FROM profiles WHERE user_id=?', (user['id'],)).fetchone()[0] == 'admin'


def test_default_hash_method_is_used_when_not_given(conn, monkeypatch):
    seen = []
    real = auth_core.generate_password_hash

    def spy(password, method):
        seen.append(method)
        return real(password, method=FAST)

    monkeypatch.setattr(auth_core, 'generate_password_hash', spy)
    with write_tx(conn):
        register(conn, 'carol', PW, NOW)
    assert seen == [auth_core.DEFAULT_HASH_METHOD]


# ---- login ----

def test_login_returns_token_and_stores_only_digest(conn):
    user = _register(conn)
    res = _login(conn, ttl=600)
    assert set(res) == {'token', 'expires_at', 'user'}
    assert res['expires_at'] == NOW + 600
    assert res['user'] == {'id': user['id'], 'username': 'alice'}
    token = res['token']
    assert isinstance(token, str) and len(token) >= 32
    rows = conn.execute('SELECT * FROM sessions').fetchall()
    assert len(rows) == 1
    for value in tuple(rows[0]):
        assert value != token and (not isinstance(value, str) or token not in value)
    assert rows[0]['token_hash'] == hashlib.sha256(token.encode()).hexdigest()


def test_login_outside_transaction_raises(conn):
    _register(conn)
    with pytest.raises(RuntimeError):
        login(conn, 'alice', PW, NOW, 60, hash_method=FAST)
    assert _count(conn, 'sessions') == 0


def test_login_wrong_password_and_unknown_user_same_error(conn):
    _register(conn)
    with pytest.raises(InvalidCredentialsError) as e1:
        _login(conn, password='wrong password')
    with pytest.raises(InvalidCredentialsError) as e2:
        _login(conn, username='nobody')
    assert e1.value.code == e2.value.code == 'INVALID_CREDENTIALS'
    assert str(e1.value) == str(e2.value)
    assert _count(conn, 'sessions') == 0


def test_login_unknown_user_still_checks_a_dummy_hash(conn, monkeypatch):
    calls = []
    real = auth_core.check_password_hash

    def spy(pwhash, password):
        calls.append(pwhash)
        return real(pwhash, password)

    monkeypatch.setattr(auth_core, 'check_password_hash', spy)
    with pytest.raises(InvalidCredentialsError):
        _login(conn, username='ghost')
    assert len(calls) == 1 and calls[0].startswith('pbkdf2:sha256:1000$')


@pytest.mark.parametrize('username,password', [('\ud800', PW), ('alice', '\udfffpassword'), (None, PW)])
def test_login_unencodable_input_is_invalid_credentials(conn, username, password):
    _register(conn)
    with pytest.raises(InvalidCredentialsError):
        _login(conn, username=username, password=password)


@pytest.mark.parametrize('ttl', [0, -1, 1.5, True])
def test_login_rejects_bad_ttl(conn, ttl):
    _register(conn)
    with pytest.raises((TypeError, ValueError)):
        _login(conn, ttl=ttl)


# ---- resolve_session ----

def test_resolve_valid_and_boundary_expiry_is_read_only(conn):
    user = _register(conn)
    res = _login(conn, now=NOW, ttl=100)
    token = res['token']
    assert resolve_session(conn, token, NOW + 99) == {'id': user['id'], 'username': 'alice'}

    statements = []
    conn.set_trace_callback(statements.append)
    before = conn.total_changes
    assert resolve_session(conn, token, NOW + 100) is None  # expires_at == now
    assert resolve_session(conn, token, NOW + 10_000) is None
    conn.set_trace_callback(None)
    assert conn.total_changes == before
    assert not conn.in_transaction
    assert statements and all(s.lstrip().upper().startswith('SELECT') for s in statements)
    assert _count(conn, 'sessions') == 1  # 过期会话没被删


@pytest.mark.parametrize('token', ['', None, 123, '𐀀x', 'not-a-real-token'])
def test_resolve_bad_tokens_return_none(conn, token):
    _register(conn)
    _login(conn)
    assert resolve_session(conn, token, NOW) is None


def test_resolve_with_plaintext_digest_does_not_authenticate(conn):
    _register(conn)
    _login(conn)
    digest = conn.execute('SELECT token_hash FROM sessions').fetchone()[0]
    assert resolve_session(conn, digest, NOW) is None


def test_resolve_works_inside_or_outside_transaction(conn):
    _register(conn)
    token = _login(conn)['token']
    assert resolve_session(conn, token, NOW) is not None
    with write_tx(conn):
        assert resolve_session(conn, token, NOW) is not None


# ---- destroy_session ----

def test_destroy_session(conn):
    _register(conn)
    t1 = _login(conn)['token']
    t2 = _login(conn)['token']
    with write_tx(conn):
        assert destroy_session(conn, t1) is None
    assert resolve_session(conn, t1, NOW) is None
    assert resolve_session(conn, t2, NOW) is not None
    with write_tx(conn):
        destroy_session(conn, t1)            # 已删：静默
        destroy_session(conn, '\ud800')      # 孤立代理：静默
        destroy_session(conn, None)
    assert _count(conn, 'sessions') == 1


def test_destroy_outside_transaction_raises(conn):
    _register(conn)
    token = _login(conn)['token']
    with pytest.raises(RuntimeError):
        destroy_session(conn, token)
    assert resolve_session(conn, token, NOW) is not None


def test_errors_are_block_local_with_codes():
    for cls, code, status in [(ValidationError, 'VALIDATION', 400),
                              (UsernameTakenError, 'USERNAME_TAKEN', 409),
                              (InvalidCredentialsError, 'INVALID_CREDENTIALS', 401)]:
        assert issubclass(cls, auth_core.AuthError)
        assert cls.code == code and cls.http_status == status
        assert cls.__module__ == 'auth_core'
