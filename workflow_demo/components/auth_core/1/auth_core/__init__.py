"""auth_core@1 —— 用户注册、登录、会话解析与注销（不含角色）。

收割自 library1/library/services/accounts.py:20-110。相对原版的改动：
- 去掉 current_app.config（哈希方法、会话 TTL 改为入参）和项目 AppError，错误类放在块内；
- authenticate + create_session 合成 login；
- 写函数不自开事务，进入时断言 conn.in_transaction（事务入口只有 sqlite_store.write_tx 或项目自己的同等入口）；
- resolve_session 纯只读：过期（expires_at <= now）直接返回 None，不再 DELETE；
- 公共入口不带 role；users 表只有 id/username/password_hash/created_at。
保留的已验证细节：UTF-8 不可编码（孤立代理）输入的处理、未知用户名用假哈希比对防时序、令牌只存 sha256 摘要。

只依赖标准库和 Werkzeug。本文件属于组件库，复制进项目后不得修改；需要变更请发新版本。
"""

from functools import lru_cache
import hashlib
import re
import secrets
import sqlite3

from werkzeug.security import check_password_hash, generate_password_hash

__all__ = [
    'register', 'login', 'resolve_session', 'destroy_session',
    'SCHEMA_STATEMENTS', 'OWNED_TABLES',
    'AuthError', 'ValidationError', 'UsernameTakenError', 'InvalidCredentialsError',
]

BLOCK_NAME = 'auth_core'
BLOCK_VERSION = 1

DEFAULT_HASH_METHOD = 'scrypt'

# 由项目拼进 sqlite_store.init_schema(conn, statements)。只读常量，块自有表。
SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
)""",
)

OWNED_TABLES = ('users', 'sessions')

_USERNAME_RE = re.compile(r'[A-Za-z0-9_]{3,32}')
_INVALID_CREDENTIALS_MESSAGE = 'invalid username or password'


class AuthError(Exception):
    """块内错误基类。code 为稳定错误码，http_status 只是建议值，由项目自己映射。"""

    code = 'AUTH_ERROR'
    http_status = 400

    def __init__(self, message=None):
        super().__init__(message or self.code)
        self.message = message or self.code


class ValidationError(AuthError):
    code = 'VALIDATION'
    http_status = 400


class UsernameTakenError(AuthError):
    code = 'USERNAME_TAKEN'
    http_status = 409


class InvalidCredentialsError(AuthError):
    code = 'INVALID_CREDENTIALS'
    http_status = 401


def _encodable_string(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:  # 孤立代理（lone surrogate）等
        return False
    return True


def _require_int(name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError('%s must be int' % name)


def _require_tx(conn, fn):
    if not conn.in_transaction:
        raise RuntimeError('auth_core.%s must be called inside a write transaction (use write_tx)' % fn)


def _token_hash(token):
    if not token or not _encodable_string(token):
        return None
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


@lru_cache(maxsize=8)
def _dummy_hash(method):
    return generate_password_hash('fixed-dummy-password', method=method)


def register(conn, username, password, now, hash_method=None):
    """在调用方已开的写事务内新建用户，返回 {id, username}。

    hash_method 只给测试用（加速），生产调用不得传。
    错误：ValidationError（用户名须 3–32 位字母数字下划线；密码须 8–128 个可 UTF-8 编码字符）、
    UsernameTakenError（不区分大小写重名）、RuntimeError（不在事务内）。
    """
    _require_tx(conn, 'register')
    _require_int('now', now)
    if not isinstance(username, str) or _USERNAME_RE.fullmatch(username) is None:
        raise ValidationError('username must be 3-32 letters, digits or underscore')
    if not isinstance(password, str) or not 8 <= len(password) <= 128 or not _encodable_string(password):
        raise ValidationError('password must be 8-128 encodable characters')
    if conn.execute('SELECT 1 FROM users WHERE username = ?', (username,)).fetchone() is not None:
        raise UsernameTakenError('username already exists')
    password_hash = generate_password_hash(password, method=hash_method or DEFAULT_HASH_METHOD)
    try:
        cursor = conn.execute(
            'INSERT INTO users(username, password_hash, created_at) VALUES (?, ?, ?)',
            (username, password_hash, now),
        )
    except sqlite3.IntegrityError as error:
        raise UsernameTakenError('username already exists') from error
    return {'id': cursor.lastrowid, 'username': username}


def login(conn, username, password, now, ttl, hash_method=None):
    """校验口令并新建会话，返回 {token, expires_at, user:{id, username}}。须在写事务内调用。

    未知用户名也会对假哈希做一次比对，耗时与真实用户相当（防时序枚举）。
    数据库只存 sha256(token)，明文 token 只出现在返回值里。expires_at = now + ttl。
    hash_method 只给测试用，生产调用不得传。
    错误：InvalidCredentialsError（用户名不存在 / 口令错 / 输入不可编码）、RuntimeError（不在事务内）、
    TypeError/ValueError（now、ttl 非整数或 ttl <= 0）。
    """
    _require_tx(conn, 'login')
    _require_int('now', now)
    _require_int('ttl', ttl)
    if ttl <= 0:
        raise ValueError('ttl must be > 0')
    if not _encodable_string(username) or not _encodable_string(password):
        raise InvalidCredentialsError(_INVALID_CREDENTIALS_MESSAGE)
    row = conn.execute(
        'SELECT id, username, password_hash FROM users WHERE username = ?', (username,),
    ).fetchone()
    password_hash = row[2] if row is not None else _dummy_hash(hash_method or DEFAULT_HASH_METHOD)
    matches = check_password_hash(password_hash, password)
    if row is None or not matches:
        raise InvalidCredentialsError(_INVALID_CREDENTIALS_MESSAGE)
    token = secrets.token_urlsafe(32)
    expires_at = now + ttl
    conn.execute(
        'INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)',
        (_token_hash(token), row[0], now, expires_at),
    )
    return {'token': token, 'expires_at': expires_at, 'user': {'id': row[0], 'username': row[1]}}


def resolve_session(conn, token, now):
    """纯只读：令牌有效（expires_at > now）返回 {id, username}，否则返回 None。

    不写库、不开事务；过期会话（含 expires_at == now）只是返回 None，不删除。
    非字符串、空串、含孤立代理的 token 返回 None。
    """
    _require_int('now', now)
    token_hash = _token_hash(token)
    if token_hash is None:
        return None
    row = conn.execute(
        'SELECT u.id, u.username FROM sessions s JOIN users u ON u.id = s.user_id '
        'WHERE s.token_hash = ? AND s.expires_at > ?',
        (token_hash, now),
    ).fetchone()
    if row is None:
        return None
    return {'id': row[0], 'username': row[1]}


def destroy_session(conn, token):
    """删除该令牌的会话（不存在 / 非法令牌静默忽略），返回 None。须在写事务内调用。"""
    _require_tx(conn, 'destroy_session')
    token_hash = _token_hash(token)
    if token_hash is not None:
        conn.execute('DELETE FROM sessions WHERE token_hash = ?', (token_hash,))
    return None
