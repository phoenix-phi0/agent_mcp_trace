"""flask_auth_cookie@1 契约测试。在块目录（components/flask_auth_cookie/1）下运行 pytest。"""

import os
import sys

import pytest
from flask import Flask, g, jsonify, make_response

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')))

import flask_auth_cookie  # noqa: E402
from flask_auth_cookie import (  # noqa: E402
    UnauthenticatedError, clear_session_cookie, login_required_api, login_required_web,
    make_load_user, set_session_cookie,
)

GOOD = 'good-token'


def _make_app(config=None, cookie_name=None):
    app = Flask(__name__)
    app.config.update(config or {})
    calls = []

    def resolve(token):
        calls.append(token)
        return {'id': 1, 'username': 'alice'} if token == GOOD else None

    app.before_request(make_load_user(resolve, cookie_name=cookie_name))

    @app.errorhandler(UnauthenticatedError)
    def _unauth(err):
        return jsonify({'error': {'code': err.code, 'message': err.message}}), 401

    @app.get('/api/me')
    @login_required_api
    def api_me():
        return jsonify(user=g.user, token=g.session_token)

    @app.get('/page')
    @login_required_web
    def page():
        return 'hello ' + g.user['username']

    @app.get('/public')
    def public():
        return jsonify(user=g.user, token=g.session_token)

    @app.post('/login')
    def do_login():
        return set_session_cookie(make_response('ok'), GOOD, 3600)

    @app.post('/logout')
    def do_logout():
        return clear_session_cookie(make_response('bye'))

    app.resolve_calls = calls
    return app


def _set_cookie_headers(resp):
    return resp.headers.getlist('Set-Cookie')


def test_api_guard_unauthenticated_raises_block_error():
    app = _make_app()
    client = app.test_client()
    resp = client.get('/api/me')
    assert resp.status_code == 401
    assert resp.get_json() == {'error': {'code': 'UNAUTHENTICATED', 'message': 'Authentication required'}}
    assert app.resolve_calls == []  # 没有 cookie 不调用 resolve


def test_api_guard_without_errorhandler_propagates_error():
    app = Flask(__name__)
    app.config['PROPAGATE_EXCEPTIONS'] = True
    app.before_request(make_load_user(lambda t: None))

    @app.get('/x')
    @login_required_api
    def x():
        return 'no'

    with pytest.raises(UnauthenticatedError):
        app.test_client().get('/x')


def test_web_guard_redirects_to_login():
    client = _make_app().test_client()
    resp = client.get('/page')
    assert resp.status_code == 302
    assert resp.headers['Location'].endswith('/login')


def test_bad_token_is_unauthenticated():
    app = _make_app()
    client = app.test_client()
    client.set_cookie('auth_token', 'forged')
    assert client.get('/api/me').status_code == 401
    assert client.get('/page').status_code == 302
    assert app.resolve_calls == ['forged', 'forged']


def test_good_token_passes_both_guards_and_sets_g():
    client = _make_app().test_client()
    client.set_cookie('auth_token', GOOD)
    resp = client.get('/api/me')
    assert resp.status_code == 200
    assert resp.get_json() == {'user': {'id': 1, 'username': 'alice'}, 'token': GOOD}
    assert client.get('/page').get_data(as_text=True) == 'hello alice'


def test_public_route_sees_none_without_cookie():
    resp = _make_app().test_client().get('/public')
    assert resp.get_json() == {'user': None, 'token': None}


def test_set_cookie_secure_defaults():
    resp = _make_app().test_client().post('/login')
    (header,) = _set_cookie_headers(resp)
    assert header.startswith('auth_token=good-token;')
    low = header.lower()
    assert 'httponly' in low
    assert 'secure' in low
    assert 'samesite=lax' in low
    assert 'path=/' in low
    assert 'max-age=3600' in low


def test_login_then_cookie_roundtrip():
    client = _make_app().test_client()
    client.post('/login')
    assert client.get('/api/me').status_code == 200
    resp = client.post('/logout')
    (header,) = _set_cookie_headers(resp)
    low = header.lower()
    assert header.startswith('auth_token=;')
    assert 'max-age=0' in low or 'expires=thu, 01 jan 1970' in low
    assert 'httponly' in low and 'path=/' in low
    assert client.get('/api/me').status_code == 401


def test_config_keys_override_defaults():
    app = _make_app({'AUTH_COOKIE_NAME': 'sid', 'AUTH_COOKIE_SECURE': False,
                     'AUTH_COOKIE_SAMESITE': 'Strict', 'AUTH_COOKIE_PATH': '/app'})
    client = app.test_client()
    (header,) = _set_cookie_headers(client.post('/login'))
    low = header.lower()
    assert header.startswith('sid=good-token;')
    assert 'secure' not in low
    assert 'samesite=strict' in low and 'path=/app' in low
    client.set_cookie('sid', GOOD)
    assert client.get('/api/me').status_code == 200


def test_explicit_args_override_config():
    app = Flask(__name__)
    app.config.update(AUTH_COOKIE_NAME='sid', AUTH_COOKIE_SECURE=False, AUTH_COOKIE_MAX_AGE=10)
    with app.test_request_context():
        resp = set_session_cookie(make_response('x'), 'tok', cookie_name='other', secure=True,
                                  samesite='Strict', path='/p')
        (header,) = _set_cookie_headers(resp)
    low = header.lower()
    assert header.startswith('other=tok;')
    assert 'secure' in low and 'samesite=strict' in low and 'path=/p' in low and 'max-age=10' in low


def test_explicit_cookie_name_for_loader():
    app = _make_app({'AUTH_COOKIE_NAME': 'ignored'}, cookie_name='mine')
    client = app.test_client()
    client.set_cookie('mine', GOOD)
    assert client.get('/api/me').status_code == 200


def test_set_cookie_without_max_age_is_session_cookie():
    app = Flask(__name__)
    with app.test_request_context():
        (header,) = _set_cookie_headers(set_session_cookie(make_response('x'), 'tok'))
    assert 'max-age' not in header.lower() and 'expires' not in header.lower()


@pytest.mark.parametrize('bad', ['', None, 5])
def test_set_cookie_rejects_bad_token(bad):
    app = Flask(__name__)
    with app.test_request_context():
        with pytest.raises(ValueError):
            set_session_cookie(make_response('x'), bad, 60)


def test_make_load_user_requires_callable():
    with pytest.raises(TypeError):
        make_load_user(None)


def test_block_has_no_project_dependencies():
    import ast
    tree = ast.parse(open(flask_auth_cookie.__file__, encoding='utf-8').read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add(node.module.split('.')[0])
    assert imported <= {'functools', 'flask', 'werkzeug'}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert not names & {'AppError', 'get_db', 'admin_required'}
    assert UnauthenticatedError.code == 'UNAUTHENTICATED' and UnauthenticatedError.http_status == 401
