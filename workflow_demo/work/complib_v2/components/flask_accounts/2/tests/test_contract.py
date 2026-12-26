"""flask_accounts@2 契约测试（页面固定挂根路径，无 url_prefix）。

运行方式（两种都只跑本文件，不复制进项目 tests/）：
- 组件库目录：在 components/flask_accounts/2 下 `python -m pytest -q tests`。
  被测包从 components/flask_accounts/2、flask_app/1、sqlite_store/1、auth_core/1、flask_auth_cookie/1 组装。
- 项目 vendoring 副本：设环境变量 COMPLIB_LIB_DIR=<项目>/<包>/_lib，再跑同一个文件。
  被测包直接取 <包>/_lib/ 下的五块（原文件，不复制）。

两种方式都把被测目录挂到一个合成父包 complib_ut 下（不 import 项目包本身，不执行项目代码），
所以块内 `from .. import auth_core, flask_auth_cookie, sqlite_store` 能解析，且不依赖任何项目包名。
另有一条用例（TestInstall::test_vendored_copy_in_other_package_register_login_logout）把五块复制成
一个另起名字的项目包 <包>/_lib/ 下的 vendoring 副本，经 HTTP 测试客户端跑真实的注册→登录→业务写→登出。

保证组（CATALOG.json guarantees 的 id，与下面的测试类一一对应，类属性 GUARANTEE 即 id）：
  register  TestRegister  注册（API 与页面）
  session   TestSession   登录、登出与会话 cookie
  identity  TestIdentity  身份加载器与钩子顺序
  pages     TestPages     默认页面模板、表单字段与上下文变量
  install   TestInstall   install_accounts 参数、前缀、错误出口、非默认包名下的 vendoring 副本
  fixtures  TestFixtures  testing.py 夹具 login_as
"""

import ast
import importlib
import inspect
import os
import shutil
import sys
import types
import uuid

import pytest
from flask import Blueprint, Flask, g, jsonify

_HERE = os.path.dirname(os.path.abspath(__file__))
_BLOCK_DIR = os.path.dirname(_HERE)
_COMPONENTS = os.path.dirname(os.path.dirname(_BLOCK_DIR))
_PKG = 'complib_ut'
_BLOCKS = ('flask_accounts', 'flask_app', 'sqlite_store', 'auth_core', 'flask_auth_cookie')


def _block_src(name):
    """被测块实现包所在目录：COMPLIB_LIB_DIR/<块> 或 components/<块>/1/<块>。"""
    lib_dir = os.environ.get('COMPLIB_LIB_DIR')
    if lib_dir:
        return os.path.join(os.path.abspath(lib_dir), name)
    return os.path.join(_COMPONENTS, name, '2' if name == 'flask_accounts' else '1', name)


def _load():
    lib_dir = os.environ.get('COMPLIB_LIB_DIR')
    if lib_dir:
        paths = [os.path.abspath(lib_dir)]
    else:
        paths = [os.path.join(_COMPONENTS, b, '2' if b == 'flask_accounts' else '1') for b in _BLOCKS]
    pkg = sys.modules.get(_PKG)
    if pkg is None:
        pkg = types.ModuleType(_PKG)
        pkg.__path__ = paths
        sys.modules[_PKG] = pkg
    mods = {b: importlib.import_module(_PKG + '.' + b) for b in _BLOCKS}
    mods['fa_testing'] = importlib.import_module(_PKG + '.flask_app.testing')
    mods['acc_testing'] = importlib.import_module(_PKG + '.flask_accounts.testing')
    return mods


_M = _load()
accounts = _M['flask_accounts']
flask_app = _M['flask_app']
sqlite_store = _M['sqlite_store']
auth_core = _M['auth_core']
flask_auth_cookie = _M['flask_auth_cookie']
acc_testing = _M['acc_testing']
install_accounts = accounts.install_accounts

# 夹具：与项目 conftest 一样只 import
client = _M['fa_testing'].client
raw_client = _M['fa_testing'].raw_client
clock = _M['fa_testing'].clock
login_as = acc_testing.login_as

PW = 'password-123'
TTL = accounts.DEFAULT_SESSION_TTL
NOTES = ('CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL '
         'REFERENCES users(id), body TEXT NOT NULL)',)


def _proj_module(tmp_path, templates=None):
    """在 tmp_path 下造一个空项目模块作为 import_name（决定 templates/ 位置）。"""
    name = 'cut_proj_' + uuid.uuid4().hex[:10]
    root = tmp_path / name
    root.mkdir()
    (root / '__init__.py').write_text('', encoding='utf-8')
    if templates:
        (root / 'templates').mkdir()
        for fn, text in templates.items():
            (root / 'templates' / fn).write_text(text, encoding='utf-8')
    if str(tmp_path) not in sys.path:
        sys.path.insert(0, str(tmp_path))
    return name


def _init_db(conn):
    sqlite_store.init_schema(conn, accounts.SCHEMA_STATEMENTS + NOTES)


def _business_bp():
    bp = Blueprint('biz', __name__)

    @bp.get('/api/me')
    @flask_auth_cookie.login_required_api
    def me():
        return jsonify(user=g.user)

    @bp.get('/api/whoami')
    def whoami():
        return jsonify(user=g.get('user'), token=g.get('session_token'))

    @bp.post('/api/notes')
    @flask_auth_cookie.login_required_api
    def add_note():
        with sqlite_store.write_tx(flask_app.get_conn()) as c:
            c.execute('INSERT INTO notes(user_id, body) VALUES (?, ?)', (g.user['id'], 'n'))
        return jsonify(ok=True), 201

    @bp.post('/api/poke')
    def poke():
        return jsonify(user=g.get('user'))

    @bp.get('/home')
    @flask_auth_cookie.login_required_web
    def home():
        return 'home of %s' % g.user['username']

    return bp


class CountingConn:
    """包一层 get_conn，记录调用次数（测钩子顺序用）。"""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return flask_app.get_conn()


def make_app(tmp_path, clock, *, templates=None, get_conn=None, config=None, **install_kw):
    cfg = {'DATABASE': str(tmp_path / 'app.db'), 'TESTING': True, 'CLOCK': clock}
    cfg.update(config or {})
    app = flask_app.create_app_base(_proj_module(tmp_path, templates), cfg, init_db=_init_db,
                                    blueprints=(_business_bp(),))
    install_accounts(app, get_conn=get_conn or flask_app.get_conn, clock=app.config['CLOCK'], **install_kw)
    return app


@pytest.fixture
def app(tmp_path, clock):
    return make_app(tmp_path, clock)


def _err(resp):
    return resp.get_json()['error']


def _db(app):
    return sqlite_store.connect(app.config['DATABASE'])


def _count(app, table):
    conn = _db(app)
    try:
        return conn.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
    finally:
        conn.close()


def _cookie(client, name='auth_token'):
    c = client.get_cookie(name)
    return c.value if c is not None else None


def _set_cookie_header(resp):
    return [v for k, v in resp.headers.items() if k.lower() == 'set-cookie']


def _register(client, username='alice', password=PW, prefix='/api'):
    return client.post(prefix + '/register', json={'username': username, 'password': password})


def _login(client, username='alice', password=PW, prefix='/api'):
    return client.post(prefix + '/login', json={'username': username, 'password': password})


def test_block_under_test_location():
    """被测文件来自 COMPLIB_LIB_DIR（vendoring 副本）或组件库块目录，而不是别处。"""
    for name, mod in (('flask_accounts', accounts), ('flask_app', flask_app), ('sqlite_store', sqlite_store),
                      ('auth_core', auth_core), ('flask_auth_cookie', flask_auth_cookie)):
        assert os.path.dirname(os.path.abspath(mod.__file__)) == _block_src(name)
        assert mod.__name__ == _PKG + '.' + name
    assert acc_testing.__name__ == _PKG + '.flask_accounts.testing'
    path = os.path.abspath(accounts.__file__).replace(os.sep, '/')
    if not os.environ.get('COMPLIB_LIB_DIR'):
        assert 'flask_accounts/2' in path and 'flask_accounts/1' not in path


# ---------------------------------------------------------------------------
class TestRegister:
    GUARANTEE = 'register'

    def test_api_register_creates_user(self, app, client):
        r = _register(client)
        assert r.status_code == 201
        body = r.get_json()
        assert body['username'] == 'alice' and isinstance(body['id'], int)
        conn = _db(app)
        row = conn.execute('SELECT username, password_hash FROM users').fetchone()
        conn.close()
        assert row['username'] == 'alice' and PW not in row['password_hash']

    def test_register_does_not_log_in(self, app, client):
        r = _register(client)
        assert not _set_cookie_header(r)
        assert client.get('/api/me').status_code == 401
        assert _count(app, 'sessions') == 0

    def test_duplicate_username_case_insensitive_409(self, app, client):
        assert _register(client).status_code == 201
        r = _register(client, 'ALICE')
        assert r.status_code == 409 and _err(r)['code'] == 'USERNAME_TAKEN'
        assert _count(app, 'users') == 1

    @pytest.mark.parametrize('username,password', [
        ('ab', PW), ('bad name', PW), ('x' * 33, PW), ('alice', 'short'), ('alice', 'p' * 129),
        ('alice', '\ud800' * 8),
    ])
    def test_invalid_input_400_validation_no_row(self, app, client, username, password):
        r = client.post('/api/register', data='{"username": %s, "password": %s}' % (
            _json_str(username), _json_str(password)), content_type='application/json')
        assert r.status_code == 400 and _err(r)['code'] == 'VALIDATION'
        assert _count(app, 'users') == 0

    @pytest.mark.parametrize('kw', [
        {'data': 'not json', 'content_type': 'text/plain'},
        {'json': ['alice', PW]},
        {'json': {'username': 'alice'}},
        {'json': {'username': 'alice', 'password': 12345678}},
    ])
    def test_bad_body_400_validation(self, client, kw):
        r = client.post('/api/register', **kw)
        assert r.status_code == 400 and _err(r)['code'] == 'VALIDATION'

    def test_web_register_redirects_to_login(self, app, client):
        assert client.get('/register').status_code == 200
        r = client.post('/register', data={'username': 'bob', 'password': PW})
        assert r.status_code == 302 and r.headers['Location'].endswith('/login')
        assert not _set_cookie_header(r)
        assert _count(app, 'users') == 1

    def test_web_register_success_no_flash(self, tmp_path, clock):
        app = make_app(tmp_path, clock, config={'SECRET_KEY': 'k-for-session'})  # 有密钥，flash 才可能写入
        client = app.test_client()
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        r = client.post('/register', data={'username': 'bob', 'password': PW})
        assert r.status_code == 302 and r.headers['Location'].endswith('/login')
        with client.session_transaction() as sess:
            assert '_flashes' not in sess
        r = client.get(r.headers['Location'])
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert 'flash' not in html.lower() and 'class="error"' not in html
        with client.session_transaction() as sess:
            assert '_flashes' not in sess

    def test_web_register_errors_rerender_with_username(self, app, client):
        _register(client, 'bob')
        r = client.post('/register', data={'username': 'Bob', 'password': PW})
        assert r.status_code == 409
        html = r.get_data(as_text=True)
        assert 'value="Bob"' in html and 'username already exists' in html and PW not in html
        r = client.post('/register', data={'username': 'zed', 'password': 'short'})
        assert r.status_code == 400 and 'value="zed"' in r.get_data(as_text=True)
        r = client.post('/register', data={})
        assert r.status_code == 400
        assert _count(app, 'users') == 1


def _json_str(s):
    import json
    return json.dumps(s)


# ---------------------------------------------------------------------------
class TestSession:
    GUARANTEE = 'session'

    def test_api_login_sets_cookie_and_returns_user(self, app, client, clock):
        _register(client)
        r = _login(client)
        assert r.status_code == 200
        body = r.get_json()
        assert body['user']['username'] == 'alice' and body['expires_at'] == clock() + TTL
        token = _cookie(client)
        assert token and token not in r.get_data(as_text=True)
        sc = ' '.join(_set_cookie_header(r)).lower()
        assert 'httponly' in sc and 'samesite=lax' in sc and 'path=/' in sc and 'secure' in sc
        assert 'max-age=%d' % TTL in sc
        assert client.get('/api/me').get_json()['user']['username'] == 'alice'

    def test_bad_credentials_401_same_message(self, client):
        _register(client)
        r1 = _login(client, password='wrong-password')
        r2 = _login(client, username='nobody')
        for r in (r1, r2):
            assert r.status_code == 401 and _err(r)['code'] == 'INVALID_CREDENTIALS'
            assert not _set_cookie_header(r)
        assert _err(r1)['message'] == _err(r2)['message']

    def test_ttl_config_and_expiry_by_clock(self, tmp_path, clock):
        app = make_app(tmp_path, clock, config={'ACCOUNTS_SESSION_TTL': 60})
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        _register(c)
        r = _login(c)
        assert r.get_json()['expires_at'] == clock() + 60
        assert 'max-age=60' in ' '.join(_set_cookie_header(r)).lower()
        clock.advance(59)
        assert c.get('/api/me').status_code == 200
        clock.advance(1)
        r = c.get('/api/me')
        assert r.status_code == 401 and _err(r)['code'] == 'UNAUTHENTICATED'

    def test_api_logout_destroys_session_and_clears_cookie(self, app, client):
        _register(client)
        _login(client)
        token = _cookie(client)
        r = client.post('/api/logout')
        assert r.status_code == 200 and r.get_json() == {'ok': True}
        assert _cookie(client) is None
        assert _count(app, 'sessions') == 0
        client.set_cookie('auth_token', token)  # 重放旧令牌
        assert client.get('/api/me').status_code == 401

    def test_api_logout_without_login_401(self, client):
        r = client.post('/api/logout')
        assert r.status_code == 401 and _err(r)['code'] == 'UNAUTHENTICATED'

    def test_relogin_replaces_previous_session(self, app, client):
        _register(client)
        _login(client)
        old = _cookie(client)
        _login(client)
        assert _cookie(client) != old and _count(app, 'sessions') == 1

    def test_failed_relogin_keeps_existing_session(self, app, client):
        _register(client)
        _login(client)
        assert _login(client, password='wrong-password').status_code == 401
        assert _count(app, 'sessions') == 1 and client.get('/api/me').status_code == 200

    def test_web_login_redirects_and_sets_cookie(self, app, client):
        _register(client)
        r = client.post('/login', data={'username': 'alice', 'password': PW})
        assert r.status_code == 302 and r.headers['Location'] == '/'
        assert _cookie(client) and client.get('/home').get_data(as_text=True) == 'home of alice'

    @pytest.mark.parametrize('how', ['query', 'form'])
    def test_web_login_ignores_next(self, client, how):
        _register(client)
        data = {'username': 'alice', 'password': PW}
        if how == 'query':
            r = client.post('/login?next=/x', data=data)
        else:
            r = client.post('/login', data=dict(data, next='/x'))
        assert r.status_code == 302 and r.headers['Location'] == '/'
        assert _cookie(client)

    def test_web_login_failure_rerenders_401(self, client):
        _register(client)
        r = client.post('/login', data={'username': 'alice', 'password': 'wrong-password'})
        assert r.status_code == 401
        html = r.get_data(as_text=True)
        assert 'value="alice"' in html and 'invalid username or password' in html
        assert _cookie(client) is None

    def test_web_logout(self, app, client):
        _register(client)
        _login(client)
        r = client.post('/logout')
        assert r.status_code == 302 and r.headers['Location'].endswith('/login')
        assert _cookie(client) is None and _count(app, 'sessions') == 0
        r = client.post('/logout')  # 未登录也只是跳回登录页
        assert r.status_code == 302


# ---------------------------------------------------------------------------
class TestIdentity:
    GUARANTEE = 'identity'

    def test_anonymous_and_logged_in_identity(self, client):
        assert client.get('/api/whoami').get_json() == {'user': None, 'token': None}
        _register(client)
        user = _login(client).get_json()['user']
        body = client.get('/api/whoami').get_json()
        assert body['user'] == user and body['token'] == _cookie(client)

    def test_hook_registered_after_install_sees_g_user(self, tmp_path, clock):
        seen = []
        app = make_app(tmp_path, clock)

        @app.before_request
        def _record():
            seen.append(g.get('user'))

        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        assert c.get('/api/whoami').status_code == 200
        assert seen[-1] is None
        _register(c)
        user = _login(c).get_json()['user']
        assert seen[-1] is None  # 登录请求本身还未带 cookie
        assert c.get('/api/whoami').status_code == 200
        assert seen[-1] == {'id': user['id'], 'username': 'alice'} and set(seen[-1]) == {'id', 'username'}
        hooks = app.before_request_funcs[None]
        assert hooks[0].__name__ == 'csrf_guard' and hooks[-1].__name__ == '_record'

    def test_garbage_or_unknown_cookie_is_anonymous(self, client):
        client.set_cookie('auth_token', 'not-a-real-token')
        assert client.get('/api/whoami').get_json()['user'] is None
        assert client.get('/api/me').status_code == 401

    def test_hook_order_csrf_then_identity_then_view(self, tmp_path, clock):
        counting = CountingConn()
        app = make_app(tmp_path, clock, get_conn=counting)
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        _register(c)
        _login(c)
        token = _cookie(c)
        raw = app.test_client()
        raw.set_cookie('auth_token', token)
        before = counting.calls
        r = raw.post('/api/poke')
        assert r.status_code == 403 and _err(r)['code'] == 'CSRF_REJECTED'
        assert counting.calls == before  # 被 CSRF 拒绝时身份加载没执行（没取连接）
        r = c.post('/api/poke')
        assert r.status_code == 200 and r.get_json()['user']['username'] == 'alice'
        hooks = app.before_request_funcs[None]
        assert hooks[0].__name__ == 'csrf_guard' and hooks[-1].__name__ == 'load_user'

    def test_login_required_api_on_project_route_401_envelope(self, client):
        r = client.post('/api/notes')
        assert r.status_code == 401
        assert _err(r) == {'code': 'UNAUTHENTICATED', 'message': 'Authentication required'}

    def test_login_required_web_on_project_page_redirects(self, client):
        r = client.get('/home')
        assert r.status_code == 302 and r.headers['Location'].endswith('/login')

    def test_identity_uses_given_clock(self, app, client, clock):
        _register(client)
        _login(client)
        clock.advance(TTL)
        assert client.get('/api/whoami').get_json()['user'] is None


# ---------------------------------------------------------------------------
class TestPages:
    GUARANTEE = 'pages'

    @pytest.mark.parametrize('path', ['/login', '/register'])
    def test_default_pages_standalone_with_fixed_fields(self, client, path):
        r = client.get(path)
        assert r.status_code == 200 and r.mimetype == 'text/html'
        html = r.get_data(as_text=True)
        assert html.lstrip().lower().startswith('<!doctype html>')
        assert 'name="username"' in html and 'name="password"' in html
        assert 'method="post"' in html and ('action="%s"' % path) in html
        assert 'value=""' in html

    def test_logged_in_get_login_still_renders_form(self, client):
        _register(client)
        _login(client)
        r = client.get('/login')
        assert r.status_code == 200 and 'name="username"' in r.get_data(as_text=True)

    def test_default_templates_do_not_extend_base(self):
        for fn in ('login.html', 'register.html'):
            with open(os.path.join(_block_src('flask_accounts'), 'templates', fn), encoding='utf-8') as f:
                text = f.read()
            assert 'extends' not in text and 'include' not in text

    def test_project_templates_override_and_get_context(self, tmp_path, clock):
        tpl = {'login.html': 'P-LOGIN[{{ error }}][{{ username }}]',
               'register.html': 'P-REG[{{ error }}][{{ username }}]'}
        app = make_app(tmp_path, clock, templates=tpl)
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        assert c.get('/login').get_data(as_text=True) == 'P-LOGIN[None][]'
        assert c.get('/register').get_data(as_text=True) == 'P-REG[None][]'
        r = c.post('/login', data={'username': 'ghost', 'password': PW})
        assert r.get_data(as_text=True) == 'P-LOGIN[invalid username or password][ghost]'
        r = c.post('/register', data={'username': 'x', 'password': PW})
        assert r.get_data(as_text=True).startswith('P-REG[username must be') and r.status_code == 400

    def test_page_text_escaped(self, client):
        r = client.post('/register', data={'username': '<script>x</script>', 'password': PW})
        html = r.get_data(as_text=True)
        assert r.status_code == 400 and '<script>' not in html and '&lt;script&gt;' in html

    def test_api_wrong_method_uses_json_exit(self, client):
        r = client.get('/api/login')
        assert r.status_code == 405 and _err(r)['code'] == 'METHOD_NOT_ALLOWED'
        r = client.get('/logout')
        assert r.status_code == 405 and r.mimetype == 'text/html'


# ---------------------------------------------------------------------------
_PROJECT_APP = '''
from flask import Blueprint, g, jsonify

from {pkg}._lib.flask_accounts import SCHEMA_STATEMENTS, install_accounts
from {pkg}._lib.flask_app import create_app_base, get_conn
from {pkg}._lib.flask_auth_cookie import login_required_api
from {pkg}._lib.sqlite_store import init_schema, write_tx

notes_bp = Blueprint('notes', __name__)


@notes_bp.post('/api/notes')
@login_required_api
def add_note():
    with write_tx(get_conn()) as c:
        c.execute('INSERT INTO notes(user_id, body) VALUES (?, ?)', (g.user['id'], 'hello'))
    return jsonify(ok=True), 201


@notes_bp.get('/api/notes')
@login_required_api
def my_notes():
    rows = get_conn().execute('SELECT body FROM notes WHERE user_id = ?', (g.user['id'],)).fetchall()
    return jsonify([r['body'] for r in rows])


def init_db(conn):
    init_schema(conn, SCHEMA_STATEMENTS + (
        'CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL '
        'REFERENCES users(id), body TEXT NOT NULL)',))


def create_app(config):
    app = create_app_base(__name__, config, init_db=init_db, blueprints=(notes_bp,))
    install_accounts(app, get_conn=get_conn, clock=app.config['CLOCK'])
    return app
'''


def _vendored_project(tmp_path):
    """合成一个另起名字的项目包：<包>/_lib/ 下放五块的 vendoring 副本，<包>/app.py 是骨架。"""
    pkg = 'meadow_' + uuid.uuid4().hex[:8]
    root = tmp_path / 'proj'
    lib = root / pkg / '_lib'
    lib.mkdir(parents=True)
    (root / pkg / '__init__.py').write_text('', encoding='utf-8')
    (lib / '__init__.py').write_text('', encoding='utf-8')
    for name in _BLOCKS:
        shutil.copytree(_block_src(name), str(lib / name),
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', 'BLOCK.json'))
    (root / pkg / 'app.py').write_text(_PROJECT_APP.format(pkg=pkg), encoding='utf-8')
    sys.path.insert(0, str(root))
    return pkg, root


class TestInstall:
    GUARANTEE = 'install'

    def test_signature(self):
        sig = inspect.signature(install_accounts)
        params = sig.parameters
        assert list(params) == ['app', 'get_conn', 'clock', 'api_prefix', 'login_redirect']
        assert params['app'].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        for n in ('get_conn', 'clock', 'api_prefix', 'login_redirect'):
            assert params[n].kind is inspect.Parameter.KEYWORD_ONLY
        assert params['get_conn'].default is inspect.Parameter.empty
        assert params['clock'].default is inspect.Parameter.empty
        assert (params['api_prefix'].default, params['login_redirect'].default) == ('/api', '/')

    def _base(self, tmp_path, **cfg):
        c = {'DATABASE': str(tmp_path / 'b.db'), 'TESTING': True}
        c.update(cfg)
        return flask_app.create_app_base(_proj_module(tmp_path), c, init_db=_init_db)

    def test_positional_options_rejected(self, tmp_path):
        app = self._base(tmp_path)
        with pytest.raises(TypeError):
            install_accounts(app, flask_app.get_conn, app.config['CLOCK'])

    @pytest.mark.parametrize('kw,exc', [
        ({'get_conn': None}, TypeError), ({'clock': 5}, TypeError),
        ({'api_prefix': ''}, ValueError), ({'api_prefix': '/rest'}, ValueError), ({'api_prefix': '/apix'}, ValueError),
        ({'api_prefix': '/api/'}, ValueError), ({'login_redirect': '//evil.example'}, ValueError),
        ({'login_redirect': 'https://evil.example/'}, ValueError),
    ])
    def test_bad_arguments(self, tmp_path, kw, exc):
        app = self._base(tmp_path)
        args = {'get_conn': flask_app.get_conn, 'clock': app.config['CLOCK']}
        args.update(kw)
        with pytest.raises(exc):
            install_accounts(app, **args)
        assert 'flask_accounts' not in app.extensions

    @pytest.mark.parametrize('value', ['/x', '', None, '/accounts'])
    def test_url_prefix_removed_raises_typeerror(self, tmp_path, value):
        app = self._base(tmp_path)
        with pytest.raises(TypeError):
            install_accounts(app, get_conn=flask_app.get_conn, clock=app.config['CLOCK'], url_prefix=value)
        assert 'flask_accounts' not in app.extensions

    def test_extensions_keys_exact_and_login_url(self, app):
        ext = app.extensions['flask_accounts']
        assert set(ext) == {'get_conn', 'clock', 'api_prefix', 'login_redirect', 'login_url'}
        assert 'url_prefix' not in ext
        assert ext['login_url'] == '/login'

    def test_guards_reexported_same_objects(self):
        assert accounts.login_required_api is flask_auth_cookie.login_required_api
        assert accounts.login_required_web is flask_auth_cookie.login_required_web
        assert 'login_required_api' in accounts.__all__ and 'login_required_web' in accounts.__all__

    def test_app_must_be_flask(self):
        with pytest.raises(TypeError):
            install_accounts(object(), get_conn=flask_app.get_conn, clock=lambda: 0)

    @pytest.mark.parametrize('ttl', [0, -5, True, '60', 1.5])
    def test_bad_ttl_config(self, tmp_path, ttl):
        app = self._base(tmp_path, ACCOUNTS_SESSION_TTL=ttl)
        with pytest.raises(ValueError):
            install_accounts(app, get_conn=flask_app.get_conn, clock=app.config['CLOCK'])

    def test_install_twice_rejected(self, app):
        with pytest.raises(RuntimeError):
            install_accounts(app, get_conn=flask_app.get_conn, clock=app.config['CLOCK'])

    def test_blueprints_and_routes(self, app):
        assert {'accounts_api', 'accounts_web'} <= set(app.blueprints)
        rules = {(r.rule, m) for r in app.url_map.iter_rules() for m in r.methods if m in ('GET', 'POST')}
        for rule in ('/api/register', '/api/login', '/api/logout', '/register', '/login', '/logout'):
            assert (rule, 'POST') in rules
        assert ('/register', 'GET') in rules and ('/login', 'GET') in rules
        assert ('/logout', 'GET') not in rules and ('/api/login', 'GET') not in rules

    def test_prefixes_and_login_redirect(self, tmp_path, clock):
        app = make_app(tmp_path, clock, api_prefix='/api/v1', login_redirect='/home')
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        assert _register(c, prefix='/api/v1').status_code == 201
        r = _register(c, 'x', prefix='/api/v1')
        assert r.status_code == 400 and _err(r)['code'] == 'VALIDATION'  # 自定义 api 前缀仍在 /api/ 下走 JSON 出口
        assert c.post('/api/register', json={}).status_code == 404
        assert 'action="/login"' in c.get('/login').get_data(as_text=True)
        assert c.get('/accounts/login').status_code == 404
        r = c.post('/login', data={'username': 'alice', 'password': PW})
        assert r.status_code == 302 and r.headers['Location'] == '/home'
        r = c.post('/logout')
        assert r.status_code == 302 and r.headers['Location'].endswith('/login')
        r = c.post('/register', data={'username': 'bob', 'password': PW})
        assert r.headers['Location'].endswith('/login')

    def test_block_error_on_page_path_renders_error_html(self, tmp_path, clock):
        app = make_app(tmp_path, clock)

        @app.get('/page/needs-api-guard')
        @flask_auth_cookie.login_required_api
        def _p():
            return 'x'

        r = app.test_client().get('/page/needs-api-guard')
        assert r.status_code == 401 and r.mimetype == 'text/html'
        assert 'UNAUTHENTICATED' in r.get_data(as_text=True)

    def test_block_source_imports(self):
        """随包代码只 import 标准库、flask、werkzeug 和同级块（相对导入）；testing.py 不 import pytest。"""
        allowed_abs = {'flask', 'werkzeug', 'sys', 'functools'}
        for fn in ('__init__.py', 'testing.py'):
            path = os.path.join(_block_src('flask_accounts'), fn)
            with open(path, encoding='utf-8') as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        assert a.name.split('.')[0] in allowed_abs, (fn, a.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        assert node.level == 2 and node.module is None, (fn, ast.dump(node))
                        assert {a.name for a in node.names} <= {'auth_core', 'flask_auth_cookie', 'sqlite_store'}
                    else:
                        assert node.module.split('.')[0] in allowed_abs, (fn, node.module)

    def test_vendored_copy_in_other_package_register_login_logout(self, tmp_path, clock):
        """五块作为 <另起名字的包>/_lib 下的 vendoring 副本，经 HTTP 跑真实注册→登录→业务写→登出。"""
        pkg, root = _vendored_project(tmp_path)
        try:
            proj_app = importlib.import_module(pkg + '.app')
            app = proj_app.create_app({'DATABASE': str(tmp_path / 'proj.db'), 'TESTING': True, 'CLOCK': clock})
            acc_mod = sys.modules[pkg + '._lib.flask_accounts']
            assert os.path.dirname(acc_mod.__file__) == str(root / pkg / '_lib' / 'flask_accounts')
            assert 'flask_accounts' in app.extensions
            c = app.test_client()
            c.environ_base['HTTP_ORIGIN'] = 'http://localhost'

            # API：注册 → 登录 → 业务写 → 登出 → 被拒
            assert c.post('/api/notes').status_code == 401
            assert _register(c, 'carol').status_code == 201
            r = _login(c, 'carol')
            assert r.status_code == 200 and r.get_json()['user']['username'] == 'carol'
            assert c.post('/api/notes').status_code == 201
            assert c.get('/api/notes').get_json() == ['hello']
            assert c.post('/api/logout').status_code == 200
            r = c.post('/api/notes')
            assert r.status_code == 401 and _err(r)['code'] == 'UNAUTHENTICATED'

            # 页面：注册 → 登录 → 登出
            w = app.test_client()
            w.environ_base['HTTP_ORIGIN'] = 'http://localhost'
            assert 'name="username"' in w.get('/register').get_data(as_text=True)
            r = w.post('/register', data={'username': 'dave', 'password': PW})
            assert r.status_code == 302 and r.headers['Location'].endswith('/login')
            r = w.post('/login', data={'username': 'dave', 'password': PW})
            assert r.status_code == 302 and _cookie(w)
            assert w.post('/api/notes').status_code == 201 and w.get('/api/notes').get_json() == ['hello']
            r = w.post('/logout')
            assert r.status_code == 302 and _cookie(w) is None
            assert w.get('/api/notes').status_code == 401
        finally:
            sys.path.remove(str(root))
            for name in [m for m in sys.modules if m == pkg or m.startswith(pkg + '.')]:
                del sys.modules[name]


# ---------------------------------------------------------------------------
class TestFixtures:
    GUARANTEE = 'fixtures'

    def test_login_as_registers_and_logs_in_via_routes(self, app, client, login_as):
        user = login_as(client, 'erin', PW)
        assert user['username'] == 'erin' and _cookie(client)
        assert client.get('/api/me').get_json()['user'] == user
        assert _count(app, 'users') == 1 and _count(app, 'sessions') == 1

    def test_login_as_existing_user(self, app, client, login_as):
        _register(client, 'erin')
        user = login_as(client, 'erin', PW)
        assert user['username'] == 'erin' and _count(app, 'users') == 1

    def test_login_as_wrong_password_fails(self, client, login_as):
        login_as(client, 'erin', PW)
        with pytest.raises(AssertionError):
            login_as(client, 'erin', 'other-password')

    def test_login_as_rejected_without_origin(self, raw_client, login_as):
        with pytest.raises(AssertionError):
            login_as(raw_client, 'erin', PW)

    def test_login_as_follows_api_prefix(self, tmp_path, clock, login_as):
        app = make_app(tmp_path, clock, api_prefix='/api/v2')
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        assert login_as(c, 'erin', PW)['username'] == 'erin'

    def test_login_as_requires_installed_block(self, tmp_path, login_as):
        app = flask_app.create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'x.db'), 'TESTING': True},
                                        init_db=lambda conn: None)
        with pytest.raises(AssertionError):
            login_as(app.test_client(), 'erin', PW)

    def test_testing_module_does_not_import_pytest(self):
        with open(os.path.join(_block_src('flask_accounts'), 'testing.py'), encoding='utf-8') as f:
            tree = ast.parse(f.read())
        names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        names += [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        assert 'pytest' not in names
        assert callable(acc_testing.do_login_as) and 'login_as' in acc_testing.__all__
