from ._lib import flask_accounts, sqlite_store
from .mount import component_modules


def schema_statements():
    """账号表加清单内各组件的自有表；同一语句只执行一次。实体表由 install.py 建。"""
    statements = list(flask_accounts.SCHEMA_STATEMENTS)
    for module in component_modules():
        statements.extend(getattr(module, "SCHEMA_STATEMENTS", ()))
    return tuple(dict.fromkeys(statements))


def init_db(conn):
    sqlite_store.init_schema(conn, schema_statements())
