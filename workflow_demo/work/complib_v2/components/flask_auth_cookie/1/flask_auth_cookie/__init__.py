"""flask_auth_cookie@1 —— Flask 下基于 cookie 的会话加载、登录守卫与 cookie 读写（适配块）。

收割自 todo_site2/app/auth/guards.py:12-58。相对原版的改动：
- 去掉对 app.errors.AppError、app.db、.service 的依赖：API 未登录抛块内 UnauthenticatedError，
  由项目 errorhandler 映射成自己的 401 JSON；令牌解析由项目传入 resolve(token)（项目在里面绑定当前连接和时钟）；
- cookie 参数改为显式入参，或读约定配置键（AUTH_COOKIE_NAME / AUTH_COOKIE_SECURE /
  AUTH_COOKIE_SAMESITE / AUTH_COOKIE_PATH / AUTH_COOKIE_MAX_AGE），都没有时用安全默认值；
- 不依赖任何项目包名。
只依赖 Flask / Werkzeug。本文件属于组件库，复制进项目后不得修改；需要变更请发新版本。
"""

from functools import wraps

from flask import current_app, g, has_app_context, redirect, request

__all__ = [
    'make_load_user', 'login_required_api', 'login_required_web',
    'set_session_cookie', 'clear_session_cookie', 'UnauthenticatedError',
    'DEFAULT_COOKIE_NAME', 'LOGIN_URL',
]

BLOCK_NAME = 'flask_auth_cookie'
BLOCK_VERSION = 1

DEFAULT_COOKIE_NAME = 'auth_token'
LOGIN_URL = '/login'
_DEFAULTS = {
    'AUTH_COOKIE_NAME': DEFAULT_COOKIE_NAME,
    'AUTH_COOKIE_SECURE': True,
    'AUTH_COOKIE_SAMESITE': 'Lax',
    'AUTH_COOKIE_PATH': '/',
    'AUTH_COOKIE_MAX_AGE': None,
}


class UnauthenticatedError(Exception):
    """API 守卫在未登录时抛出。项目用 app.errorhandler(UnauthenticatedError) 映射成自己的 401 响应。"""

    code = 'UNAUTHENTICATED'
    http_status = 401

    def __init__(self, message='Authentication required'):
        super().__init__(message)
        self.message = message


def _opt(explicit, key):
    if explicit is not None:
        return explicit
    if has_app_context():
        value = current_app.config.get(key)
        if value is not None:
            return value
    return _DEFAULTS[key]


def make_load_user(resolve, cookie_name=None):
    """返回一个无参函数 load_user，供 app.before_request 注册。

    load_user 读 cookie（名字：cookie_name 入参 > 配置 AUTH_COOKIE_NAME > 'auth_token'），
    设 g.session_token = 令牌或 None，g.user = resolve(token)（无令牌时为 None，不调用 resolve）。
    resolve 抛出的异常原样上抛。
    """
    if not callable(resolve):
        raise TypeError('resolve must be callable')

    def load_user():
        token = request.cookies.get(_opt(cookie_name, 'AUTH_COOKIE_NAME')) or None
        g.session_token = token
        g.user = resolve(token) if token else None

    return load_user


def login_required_api(view):
    """g.user 为 None 时抛 UnauthenticatedError，否则调用视图。"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.get('user') is None:
            raise UnauthenticatedError()
        return view(*args, **kwargs)

    return wrapper


def login_required_web(view):
    """g.user 为 None 时返回 302 跳转到 /login，否则调用视图。"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.get('user') is None:
            return redirect(LOGIN_URL)
        return view(*args, **kwargs)

    return wrapper


def set_session_cookie(response, token, max_age=None, *, cookie_name=None, secure=None,
                       samesite=None, path=None):
    """在 response 上写会话 cookie 并返回 response。

    固定 HttpOnly；secure 默认 True、samesite 默认 'Lax'、path 默认 '/'；
    max_age 为 None 时取配置 AUTH_COOKIE_MAX_AGE，再没有则为浏览器会话 cookie。
    项目应把 max_age 设为与 auth_core.login 的 ttl 一致。
    """
    if not isinstance(token, str) or not token:
        raise ValueError('token must be a non-empty str')
    max_age = _opt(max_age, 'AUTH_COOKIE_MAX_AGE')
    response.set_cookie(
        _opt(cookie_name, 'AUTH_COOKIE_NAME'),
        token,
        max_age=int(max_age) if max_age is not None else None,
        httponly=True,
        samesite=_opt(samesite, 'AUTH_COOKIE_SAMESITE'),
        path=_opt(path, 'AUTH_COOKIE_PATH'),
        secure=bool(_opt(secure, 'AUTH_COOKIE_SECURE')),
    )
    return response


def clear_session_cookie(response, *, cookie_name=None, secure=None, samesite=None, path=None):
    """删除会话 cookie（同名同 path 写过期 cookie）并返回 response。"""
    response.delete_cookie(
        _opt(cookie_name, 'AUTH_COOKIE_NAME'),
        path=_opt(path, 'AUTH_COOKIE_PATH'),
        httponly=True,
        samesite=_opt(samesite, 'AUTH_COOKIE_SAMESITE'),
        secure=bool(_opt(secure, 'AUTH_COOKIE_SECURE')),
    )
    return response
