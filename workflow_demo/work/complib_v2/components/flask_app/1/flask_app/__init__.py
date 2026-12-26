"""flask_app@1 —— Flask 应用工厂：启动建库、Origin/Referer CSRF 守卫、统一错误出口、请求内连接、CLOCK。

收割自 booking_b2/booking/app.py:22-103 与 booking/db.py:26-59（摸底项目 B2 骨架）。相对原版的改动：
- 不绑定项目包名：蓝图由调用方经 blueprints 显式传入，不用 importlib 探测；
- 项目异常不再要求继承某个基类，带 code / http_status / message 三属性、经 error_types 传入即可；
- 不设默认 SECRET_KEY：非 TESTING 且未配置时启动抛 ValueError；
- 默认 error.html 随块交付（独立极简 HTML，不 extends base.html），项目同名模板优先；
- init_db 结束后连接仍在事务中视为错误（写必须走 sqlite_store.write_tx）。

只依赖标准库、Flask、Werkzeug，连接与事务用同一 _lib 下的 sqlite_store@1（包内相对导入）。
本文件属于组件库，复制进项目后不得修改；需要变更请发新版本。
"""

import logging
import sqlite3
import time
from urllib.parse import urlsplit

from flask import Blueprint, Flask, current_app, g, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from .. import sqlite_store

__all__ = ['create_app_base', 'get_conn', 'API_PREFIX', 'SAFE_METHODS', 'ERROR_TEMPLATE']

BLOCK_NAME = 'flask_app'
BLOCK_VERSION = 1

API_PREFIX = '/api/'
SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')
ERROR_TEMPLATE = 'error.html'
DEFAULT_BUSY_TIMEOUT_MS = 5000

_MESSAGES = {
    'NOT_FOUND': '资源不存在',
    'METHOD_NOT_ALLOWED': '方法不允许',
    'BUSY': '数据库繁忙，请稍后重试',
    'INTERNAL_ERROR': '服务器内部错误',
    'CSRF_REJECTED': '请求来源不合法',
}

_G_CONN = '_flask_app_conn'

logger = logging.getLogger(__name__)


def _default_clock():
    return int(time.time())


def _origin_of(url):
    if not url:
        return None
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return '%s://%s' % (parts.scheme.lower(), parts.netloc.lower())


def _is_api_path(path):
    return path.startswith(API_PREFIX)


def _error_response(code, status, message):
    """/api/ 前缀返回 {error:{code,message}}，其他渲染 error.html（上下文 code、message、status）。"""
    if _is_api_path(request.path):
        resp = jsonify({'error': {'code': code, 'message': message}})
        resp.status_code = status
        return resp
    html = render_template(ERROR_TEMPLATE, code=code, message=message, status=status)
    resp = current_app.make_response((html, status))
    resp.headers['Content-Type'] = 'text/html; charset=utf-8'
    return resp


def _is_busy(exc):
    if getattr(exc, 'sqlite_errorcode', None) == getattr(sqlite3, 'SQLITE_BUSY', 5):
        return True
    return 'database is locked' in str(exc)


def _validate_config(cfg):
    db = cfg.get('DATABASE')
    if not isinstance(db, str) or not db:
        raise ValueError('config DATABASE must be a non-empty str (SQLite file path)')
    bt = cfg.get('BUSY_TIMEOUT_MS', DEFAULT_BUSY_TIMEOUT_MS)
    if isinstance(bt, bool) or not isinstance(bt, int) or bt < 0:
        raise ValueError('config BUSY_TIMEOUT_MS must be a non-negative int')
    if not callable(cfg.get('CLOCK', _default_clock)):
        raise ValueError('config CLOCK must be callable')
    ao = cfg.get('ALLOWED_ORIGINS', ())
    if isinstance(ao, (str, bytes)) or not isinstance(ao, (list, tuple, set, frozenset)) \
            or not all(isinstance(x, str) and x for x in ao):
        raise ValueError('config ALLOWED_ORIGINS must be a list of non-empty str')
    if not cfg.get('TESTING'):
        key = cfg.get('SECRET_KEY')
        if not key or not isinstance(key, (str, bytes)):
            raise ValueError('config SECRET_KEY is required when TESTING is not set')


def get_conn():
    """请求（应用上下文）内的 SQLite 连接：首次调用经 sqlite_store.connect 建连，同一上下文复用；
    上下文结束时关闭，仍在事务中的先回滚。连接无活动事务，写操作必须走 sqlite_store.write_tx。"""
    conn = g.get(_G_CONN)
    if conn is None:
        cfg = current_app.config
        conn = sqlite_store.connect(cfg['DATABASE'], cfg['BUSY_TIMEOUT_MS'])
        setattr(g, _G_CONN, conn)
    return conn


def _close_conn(exc=None):
    conn = g.pop(_G_CONN, None)
    if conn is None:
        return
    try:
        if conn.in_transaction:
            conn.rollback()
    finally:
        conn.close()


def _check_error_types(error_types):
    if isinstance(error_types, type):
        raise TypeError('error_types must be a sequence of exception classes')
    out = tuple(error_types)
    for cls in out:
        if not (isinstance(cls, type) and issubclass(cls, Exception)):
            raise TypeError('error_types items must be Exception subclasses: %r' % (cls,))
    return out


def _check_blueprints(blueprints):
    if isinstance(blueprints, Blueprint):
        raise TypeError('blueprints must be a sequence of Blueprint objects')
    out = tuple(blueprints)
    for bp in out:
        if not isinstance(bp, Blueprint):
            raise TypeError('blueprints items must be flask.Blueprint: %r' % (bp,))
    return out


def create_app_base(import_name, config, *, init_db, blueprints=(), error_types=()):
    """建 Flask 应用。顺序：校验配置 → 一条无事务连接上调 init_db(conn)（异常原样抛出，不返回 app）
    → 注册连接回收、CSRF 守卫（第一个 before_request）、错误出口 → 按序注册 blueprints。"""
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise TypeError('config must be a dict')
    if not callable(init_db):
        raise TypeError('init_db must be callable')
    blueprints = _check_blueprints(blueprints)
    error_types = _check_error_types(error_types)

    cfg = dict(config)
    _validate_config(cfg)
    cfg.setdefault('BUSY_TIMEOUT_MS', DEFAULT_BUSY_TIMEOUT_MS)
    cfg.setdefault('CLOCK', _default_clock)
    cfg['ALLOWED_ORIGINS'] = list(cfg.get('ALLOWED_ORIGINS', ()))

    app = Flask(import_name)
    app.config.update(cfg)

    conn = sqlite_store.connect(cfg['DATABASE'], cfg['BUSY_TIMEOUT_MS'])
    try:
        init_db(conn)
        if conn.in_transaction:
            conn.rollback()
            raise RuntimeError('init_db left an open transaction; writes must use sqlite_store.write_tx')
    finally:
        try:
            if conn.in_transaction:
                conn.rollback()
        finally:
            conn.close()

    app.teardown_appcontext(_close_conn)

    def csrf_guard():
        if request.method in SAFE_METHODS:
            return None
        allowed = {_origin_of(o) or o.rstrip('/') for o in app.config['ALLOWED_ORIGINS']}
        allowed.add(_origin_of(request.host_url))
        origin = request.headers.get('Origin')
        if origin is not None:
            ok = _origin_of(origin) in allowed
        else:
            ok = _origin_of(request.headers.get('Referer')) in allowed
        if ok:
            return None
        return _error_response('CSRF_REJECTED', 403, _MESSAGES['CSRF_REJECTED'])

    app.before_request(csrf_guard)

    def handle_project_error(e):
        return _error_response(e.code, e.http_status, e.message)

    for cls in error_types:
        app.register_error_handler(cls, handle_project_error)

    @app.errorhandler(HTTPException)
    def handle_http(e):
        if e.code is None or e.code < 400:
            return e  # 路由重定向等非错误响应原样返回
        if e.code == 404:
            return _error_response('NOT_FOUND', 404, _MESSAGES['NOT_FOUND'])
        if e.code == 405:
            resp = _error_response('METHOD_NOT_ALLOWED', 405, _MESSAGES['METHOD_NOT_ALLOWED'])
            allow = e.get_response().headers.get('Allow')
            if allow:
                resp.headers['Allow'] = allow
            return resp
        code = (e.name or 'HTTP_ERROR').upper().replace(' ', '_').replace("'", '')
        return _error_response(code, e.code, e.description or e.name)

    @app.errorhandler(sqlite3.OperationalError)
    def handle_operational(e):
        if _is_busy(e):
            return _error_response('BUSY', 503, _MESSAGES['BUSY'])
        return handle_unexpected(e)

    @app.errorhandler(Exception)
    def handle_unexpected(e):
        logger.exception('unhandled exception')
        return _error_response('INTERNAL_ERROR', 500, _MESSAGES['INTERNAL_ERROR'])

    # 默认 error.html 放在块自带蓝图的模板目录：项目 templates/ 下的同名模板优先。
    app.register_blueprint(Blueprint('flask_app_block', __name__, template_folder='templates'))
    for bp in blueprints:
        app.register_blueprint(bp)
    return app
