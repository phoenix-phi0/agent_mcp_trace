"""sqlite_store@1 契约测试。在块目录（components/sqlite_store/1）下运行 pytest。"""

import os
import sqlite3
import sys
import threading

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import sqlite_store  # noqa: E402
from sqlite_store import connect, init_schema, write_tx  # noqa: E402


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / 'app.db')


# ---- connect ----

def test_connect_sets_pragmas_and_creates_nothing(db_path):
    conn = connect(db_path, busy_timeout_ms=1234)
    try:
        assert conn.isolation_level is None
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 1234
        assert conn.row_factory is sqlite3.Row
        assert not conn.in_transaction
        assert _tables(conn) == set()
    finally:
        conn.close()


def test_connect_default_busy_timeout(db_path):
    conn = connect(db_path)
    assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
    conn.close()


@pytest.mark.parametrize('bad', [-1, 1.5, '10', True])
def test_connect_rejects_bad_timeout(db_path, bad):
    with pytest.raises(ValueError):
        connect(db_path, busy_timeout_ms=bad)


def test_connect_does_not_create_parent_dir(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        connect(str(tmp_path / 'missing' / 'x.db'))


# ---- write_tx ----

def test_write_tx_commits(db_path):
    conn = connect(db_path)
    init_schema(conn, ['CREATE TABLE t (v INTEGER)'])
    with write_tx(conn) as c:
        assert c is conn
        assert conn.in_transaction
        conn.execute('INSERT INTO t VALUES (1)')
    assert not conn.in_transaction
    other = connect(db_path)
    assert other.execute('SELECT count(*) FROM t').fetchone()[0] == 1


def test_write_tx_rolls_back_on_exception(db_path):
    conn = connect(db_path)
    init_schema(conn, ['CREATE TABLE t (v INTEGER)'])
    with pytest.raises(KeyError):
        with write_tx(conn):
            conn.execute('INSERT INTO t VALUES (1)')
            raise KeyError('boom')
    assert not conn.in_transaction
    assert conn.execute('SELECT count(*) FROM t').fetchone()[0] == 0


def test_nested_write_tx_raises_runtime_error_and_outer_rolls_back(db_path):
    conn = connect(db_path)
    init_schema(conn, ['CREATE TABLE t (v INTEGER)'])
    with pytest.raises(RuntimeError):
        with write_tx(conn):
            conn.execute('INSERT INTO t VALUES (1)')
            with write_tx(conn):
                conn.execute('INSERT INTO t VALUES (2)')
    assert not conn.in_transaction
    assert conn.execute('SELECT count(*) FROM t').fetchone()[0] == 0


def test_write_tx_refuses_when_caller_opened_transaction(db_path):
    conn = connect(db_path)
    conn.execute('BEGIN')
    with pytest.raises(RuntimeError):
        with write_tx(conn):
            pass
    assert conn.in_transaction  # 不替调用方回滚、也不直通
    conn.execute('ROLLBACK')


def test_write_tx_takes_write_lock_immediately(db_path):
    """BEGIN IMMEDIATE：尚未写任何数据时，第二个写者就拿不到锁。"""
    a = connect(db_path)
    init_schema(a, ['CREATE TABLE t (v INTEGER)'])
    b = connect(db_path, busy_timeout_ms=0)
    with write_tx(a):
        with pytest.raises(sqlite3.OperationalError):
            with write_tx(b):
                pass
        assert not b.in_transaction
    with write_tx(b):
        b.execute('INSERT INTO t VALUES (1)')


def test_concurrent_writers_do_not_lose_updates(db_path):
    conn = connect(db_path)
    init_schema(conn, ['CREATE TABLE c (id INTEGER PRIMARY KEY, n INTEGER NOT NULL)'])
    with write_tx(conn):
        conn.execute('INSERT INTO c VALUES (1, 0)')
    errors = []

    def worker():
        try:
            w = connect(db_path, busy_timeout_ms=10000)
            for _ in range(25):
                with write_tx(w):
                    n = w.execute('SELECT n FROM c WHERE id=1').fetchone()[0]
                    w.execute('UPDATE c SET n=? WHERE id=1', (n + 1,))
            w.close()
        except Exception as e:  # pragma: no cover - 失败时才走到
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert conn.execute('SELECT n FROM c WHERE id=1').fetchone()[0] == 100


# ---- init_schema ----

def test_two_apps_in_same_process_have_independent_tables(tmp_path):
    a = connect(str(tmp_path / 'a.db'))
    b = connect(str(tmp_path / 'b.db'))
    init_schema(a, ['CREATE TABLE IF NOT EXISTS alpha (id INTEGER PRIMARY KEY)'])
    init_schema(b, ['CREATE TABLE IF NOT EXISTS beta (id INTEGER PRIMARY KEY)',
                    'CREATE TABLE IF NOT EXISTS gamma (id INTEGER PRIMARY KEY)'])
    # 再连一次、再 init 一次，也不会把别的应用的表带进来
    a2 = connect(str(tmp_path / 'a.db'))
    init_schema(a2, ['CREATE TABLE IF NOT EXISTS alpha (id INTEGER PRIMARY KEY)'])
    assert _tables(a2) == {'alpha'}
    assert _tables(b) == {'beta', 'gamma'}


def test_second_ddl_failure_rolls_back_first(db_path):
    conn = connect(db_path)
    with pytest.raises(sqlite3.OperationalError):
        init_schema(conn, ['CREATE TABLE first (id INTEGER PRIMARY KEY)',
                           'CREATE TABLE broken (id INTEGER PRIMARY KEY'])
    assert not conn.in_transaction
    assert _tables(conn) == set()
    assert _tables(connect(db_path)) == set()


def test_init_schema_inside_transaction_raises(db_path):
    conn = connect(db_path)
    with pytest.raises(RuntimeError):
        with write_tx(conn):
            init_schema(conn, ['CREATE TABLE t (id INTEGER)'])
    assert _tables(conn) == set()


def test_init_schema_rejects_string_and_multi_statement(db_path):
    conn = connect(db_path)
    with pytest.raises(TypeError):
        init_schema(conn, 'CREATE TABLE t (id INTEGER)')
    with pytest.raises(sqlite3.ProgrammingError):
        init_schema(conn, ['CREATE TABLE t1 (id INTEGER); CREATE TABLE t2 (id INTEGER)'])
    assert _tables(conn) == set()
    assert not conn.in_transaction


def test_init_schema_is_idempotent_with_if_not_exists(db_path):
    conn = connect(db_path)
    stmts = ('CREATE TABLE IF NOT EXISTS t (id INTEGER)', 'CREATE INDEX IF NOT EXISTS i ON t(id)')
    init_schema(conn, stmts)
    init_schema(conn, stmts)
    assert _tables(conn) == {'t'}


def test_block_never_uses_executescript_or_module_registry():
    src = open(sqlite_store.__file__, encoding='utf-8').read()
    assert '.executescript(' not in src
    assert '_SCHEMAS' not in src
    assert set(sqlite_store.__all__) == {'connect', 'write_tx', 'init_schema'}
