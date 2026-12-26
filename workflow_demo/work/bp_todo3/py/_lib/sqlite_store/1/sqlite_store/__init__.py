"""sqlite_store@1 —— SQLite 连接、写事务、建表。

收割自 wallet_arch_h0/wallet/db.py:48-64（write_tx 嵌套抛错语义）。
相对原版的改动：connect 不再顺带建表、不再自建父目录；去掉内嵌 _SCHEMA；
init_schema 改收显式 statements（不做进程级登记表）。

只依赖标准库。块内禁止 executescript（它会先隐式 COMMIT，破坏事务边界）。
本文件属于组件库，复制进项目后不得修改；需要变更请发新版本。
"""

import contextlib
import sqlite3

__all__ = ['connect', 'write_tx', 'init_schema']

BLOCK_NAME = 'sqlite_store'
BLOCK_VERSION = 1


def connect(path, busy_timeout_ms=5000):
    """建连并设置 PRAGMA；不建表、不建目录、不开事务。

    - isolation_level=None：关闭 sqlite3 模块的隐式事务，事务只由 write_tx 开。
    - PRAGMA foreign_keys=ON、PRAGMA busy_timeout=<busy_timeout_ms>。
    - row_factory=sqlite3.Row。
    """
    if isinstance(busy_timeout_ms, bool) or not isinstance(busy_timeout_ms, int) or busy_timeout_ms < 0:
        raise ValueError('busy_timeout_ms must be a non-negative int')
    conn = sqlite3.connect(path, isolation_level=None, timeout=busy_timeout_ms / 1000.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=%d' % busy_timeout_ms)
        conn.execute('PRAGMA foreign_keys=ON')
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def write_tx(conn):
    """写事务：进入时 BEGIN IMMEDIATE（立即拿写锁），正常退出 COMMIT，任何异常 ROLLBACK 后原样抛出。

    连接已在事务中（包括嵌套 write_tx、或调用方手工开的事务）时抛 RuntimeError，不直通。
    """
    if conn.in_transaction:
        raise RuntimeError('write_tx cannot be nested: connection already in a transaction')
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


def init_schema(conn, statements):
    """在一个 write_tx 内按顺序逐句执行 statements（每项一条 DDL）。

    任一句失败则整体回滚并抛出原异常。statements 不能是单个字符串。
    已在事务内调用时按 write_tx 嵌套规则抛 RuntimeError。
    """
    if isinstance(statements, (str, bytes)):
        raise TypeError('statements must be a sequence of single SQL statements, not a string')
    statements = tuple(statements)
    for stmt in statements:
        if not isinstance(stmt, str):
            raise TypeError('each statement must be str')
    with write_tx(conn):
        for stmt in statements:
            conn.execute(stmt)
