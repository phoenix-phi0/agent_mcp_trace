"""flask_accounts@2 —— 账号功能块：注册、登录、登出（API 与页面）和身份加载器。

@2 相对 @1：去掉 url_prefix（页面固定挂根路径 /register、/login、/logout）；顶层 re-export
login_required_api、login_required_web；extensions 键集合固定为五个。

收割自摸底项目 B2 的 api.py:37-68 与 web.py:34-85（账号相关路由）。相对原版的改动：
- 不绑定项目包名：同 _lib 下的 auth_core、flask_auth_cookie、sqlite_store 用包内相对导入；
- 连接与时钟由调用方经 install_accounts(get_conn=..., clock=...) 传入，块内不读项目模块；
- 会话 TTL 读配置键 ACCOUNTS_SESSION_TTL（默认 7 天），cookie max_age 与 TTL 一致；
- 默认 register.html / login.html 随块交付（独立极简 HTML），项目 templates/ 下同名模板优先；
- 块自己登记 auth_core.AuthError 与 flask_auth_cookie.UnauthenticatedError 的错误出口（/api/ 前缀 JSON 信封，
  其他渲染 error.html），与 flask_app@1 的统一错误出口同一格式；
- 已登录时再次登录，旧会话在同一写事务里删除。
可变部分只有配置键、模板覆盖、路由前缀；没有改变行为的布尔参数。

前提：app 由 flask_app@1 的 create_app_base 建出（CSRF 守卫已是第一个 before_request、错误出口与 error.html 已就位），
install_accounts 在其返回后调用，于是请求钩子顺序固定为 CSRF → 身份加载 → 视图。

只依赖标准库、Flask、Werkzeug 和同一 _lib 下的三个 @1 块。本文件属于组件库，复制进项目后不得修改；需要变更请发新版本。
"""

from flask import Blueprint, Flask, current_app, g, jsonify, redirect, render_template, request

from .. import auth_core, flask_auth_cookie, sqlite_store

__all__ = [
    'install_accounts', 'accounts_api_bp', 'accounts_web_bp',
    'SCHEMA_STATEMENTS', 'DEFAULT_SESSION_TTL', 'TTL_CONFIG_KEY', 'EXTENSION_KEY',
    'REGISTER_TEMPLATE', 'LOGIN_TEMPLATE', 'login_required_api', 'login_required_web',
]

BLOCK_NAME = 'flask_accounts'
BLOCK_VERSION = 2

EXTENSION_KEY = 'flask_accounts'
TTL_CONFIG_KEY = 'ACCOUNTS_SESSION_TTL'
DEFAULT_SESSION_TTL = 7 * 24 * 3600
REGISTER_TEMPLATE = 'register.html'
LOGIN_TEMPLATE = 'login.html'
ERROR_TEMPLATE = 'error.html'
LOGIN_URL = '/login'

# 守卫 re-export：与 flask_auth_cookie 同名对象是同一个。
login_required_api = flask_auth_cookie.login_required_api
login_required_web = flask_auth_cookie.login_required_web

# 块自有表即 auth_core 的 users、sessions：项目 init_db 里拼进 sqlite_store.init_schema(conn, ...)。
SCHEMA_STATEMENTS = auth_core.SCHEMA_STATEMENTS

_MSG_BODY = 'request body must be a JSON object'
_MSG_FIELDS = 'username and password must be strings'

accounts_api_bp = Blueprint('accounts_api', __name__)
accounts_web_bp = Blueprint('accounts_web', __name__, template_folder='templates')


# ---------------------------------------------------------------------------
# 安装

def _check_prefix(name, value, *, allow_empty):
    if not isinstance(value, str):
        raise TypeError('%s must be str' % name)
    if value == '' and allow_empty:
        return value
    if not value.startswith('/') or value.endswith('/') or '//' in value or '\\' in value \
            or any(c.isspace() for c in value):
        raise ValueError("%s must look like '/seg' (leading slash, no trailing slash): %r" % (name, value))
    return value


def _check_ttl(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError('config %s must be a positive int (seconds)' % TTL_CONFIG_KEY)
    return value


def install_accounts(app, *, get_conn, clock, api_prefix='/api', login_redirect='/'):
    """在 create_app_base 返回的 app 上装账号功能。

    依次：校验参数与配置 ACCOUNTS_SESSION_TTL → 注册身份加载器（app.before_request，排在 CSRF 守卫之后）
    → 登记 AuthError / UnauthenticatedError 错误出口 → 注册 accounts_api_bp（api_prefix 下
    POST /register、/login、/logout）与 accounts_web_bp（无前缀，GET/POST /register、/login，POST /logout）。
    返回 None。每个 app 只能装一次。
    """
    if not isinstance(app, Flask):
        raise TypeError('app must be a flask.Flask instance')
    if not callable(get_conn):
        raise TypeError('get_conn must be callable')
    if not callable(clock):
        raise TypeError('clock must be callable')
    api_prefix = _check_prefix('api_prefix', api_prefix, allow_empty=False)
    if api_prefix != '/api' and not api_prefix.startswith('/api/'):
        raise ValueError("api_prefix must be '/api' or start with '/api/' (JSON error exit): %r" % api_prefix)
    if not isinstance(login_redirect, str):
        raise TypeError('login_redirect must be str')
    if not login_redirect.startswith('/') or login_redirect.startswith('//') or '\\' in login_redirect:
        raise ValueError('login_redirect must be a same-site absolute path: %r' % login_redirect)
    if EXTENSION_KEY in app.extensions:
        raise RuntimeError('flask_accounts is already installed on this app')
    ttl = _check_ttl(app.config.get(TTL_CONFIG_KEY, DEFAULT_SESSION_TTL))
    app.config[TTL_CONFIG_KEY] = ttl

    app.extensions[EXTENSION_KEY] = {
        'get_conn': get_conn,
        'clock': clock,
        'api_prefix': api_prefix,
        'login_redirect': login_redirect,
        'login_url': LOGIN_URL,
    }

    def resolve(token):
        return auth_core.resolve_session(get_conn(), token, clock())

    app.before_request(flask_auth_cookie.make_load_user(resolve))
    app.register_error_handler(auth_core.AuthError, _handle_block_error)
    app.register_error_handler(flask_auth_cookie.UnauthenticatedError, _handle_block_error)
    app.register_blueprint(accounts_api_bp, url_prefix=api_prefix)
    app.register_blueprint(accounts_web_bp)
    return None


# ---------------------------------------------------------------------------
# 内部工具

def _ext():
    return current_app.extensions[EXTENSION_KEY]


def _now():
    now = _ext()['clock']()
    if isinstance(now, bool) or not isinstance(now, int):
        raise TypeError('clock() must return int seconds')
    return now


def _ttl():
    return current_app.config[TTL_CONFIG_KEY]


def _handle_block_error(e):
    """与 flask_app@1 统一错误出口同格式：/api/ 前缀 JSON 信封，其他渲染 error.html（code、message、status）。"""
    code, status, message = e.code, e.http_status, e.message
    if request.path.startswith('/api/'):
        resp = jsonify({'error': {'code': code, 'message': message}})
        resp.status_code = status
        return resp
    html = render_template(ERROR_TEMPLATE, code=code, message=message, status=status)
    resp = current_app.make_response((html, status))
    resp.headers['Content-Type'] = 'text/html; charset=utf-8'
    return resp


def _json_credentials():
    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict):
        raise auth_core.ValidationError(_MSG_BODY)
    username, password = data.get('username'), data.get('password')
    if not isinstance(username, str) or not isinstance(password, str):
        raise auth_core.ValidationError(_MSG_FIELDS)
    return username, password


def _form_credentials():
    username = request.form.get('username')
    password = request.form.get('password')
    return (username if isinstance(username, str) else ''), (password if isinstance(password, str) else '')


def _do_register(username, password):
    conn = _ext()['get_conn']()
    with sqlite_store.write_tx(conn):
        return auth_core.register(conn, username, password, _now())


def _do_login(username, password):
    """新建会话；已登录（带有效或无效旧令牌）时同一事务里删掉旧令牌的会话。"""
    conn = _ext()['get_conn']()
    old = g.get('session_token')
    with sqlite_store.write_tx(conn):
        result = auth_core.login(conn, username, password, _now(), _ttl())
        if old:
            auth_core.destroy_session(conn, old)
    return result


def _do_logout():
    token = g.get('session_token')
    if token:
        conn = _ext()['get_conn']()
        with sqlite_store.write_tx(conn):
            auth_core.destroy_session(conn, token)


# ---------------------------------------------------------------------------
# API（api_prefix 下，错误走 JSON 信封）

@accounts_api_bp.post('/register')
def api_register():
    username, password = _json_credentials()
    user = _do_register(username, password)
    return jsonify({'id': user['id'], 'username': user['username']}), 201


@accounts_api_bp.post('/login')
def api_login():
    username, password = _json_credentials()
    result = _do_login(username, password)
    resp = jsonify({'user': result['user'], 'expires_at': result['expires_at']})
    flask_auth_cookie.set_session_cookie(resp, result['token'], max_age=_ttl())
    return resp


@accounts_api_bp.post('/logout')
def api_logout():
    if g.get('user') is None:
        raise flask_auth_cookie.UnauthenticatedError()
    _do_logout()
    resp = jsonify({'ok': True})
    flask_auth_cookie.clear_session_cookie(resp)
    return resp


# ---------------------------------------------------------------------------
# 页面（url_prefix 下；表单字段 username、password；模板上下文 error、username）

def _page(template, error=None, username='', status=200):
    return render_template(template, error=error, username=username), status


@accounts_web_bp.route('/register', methods=['GET', 'POST'])
def register_page():
    if request.method == 'GET':
        return _page(REGISTER_TEMPLATE)
    username, password = _form_credentials()
    try:
        _do_register(username, password)
    except auth_core.AuthError as e:
        return _page(REGISTER_TEMPLATE, e.message, username, e.http_status)
    return redirect(_ext()['login_url'])


@accounts_web_bp.route('/login', methods=['GET', 'POST'])
def login_page():
    if request.method == 'GET':
        return _page(LOGIN_TEMPLATE)
    username, password = _form_credentials()
    try:
        result = _do_login(username, password)
    except auth_core.AuthError as e:
        return _page(LOGIN_TEMPLATE, e.message, username, e.http_status)
    resp = redirect(_ext()['login_redirect'])
    flask_auth_cookie.set_session_cookie(resp, result['token'], max_age=_ttl())
    return resp


@accounts_web_bp.post('/logout')
def logout_page():
    _do_logout()
    resp = redirect(_ext()['login_url'])
    flask_auth_cookie.clear_session_cookie(resp)
    return resp
