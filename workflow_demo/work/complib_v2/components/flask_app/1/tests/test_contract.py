"""flask_app@1 契约测试。

运行方式（两种都只跑本文件，不复制进项目 tests/）：
- 组件库目录：在 components/flask_app/1 下 `python -m pytest -q tests`。
  被测包从 components/flask_app/1 与 components/sqlite_store/1 组装。
- 项目 vendoring 副本：设环境变量 COMPLIB_LIB_DIR=<项目>/<包>/_lib，再跑同一个文件。
  被测包直接取 <包>/_lib/ 下的 flask_app、sqlite_store（原文件，不复制）。

两种方式都把被测目录挂到一个合成父包 complib_ut 下（不 import 项目包本身，不执行项目代码），
所以块内 `from .. import sqlite_store` 能解析，且不依赖任何项目包名。

保证组（CATALOG.json guarantees 的 id，与下面的测试类一一对应，类属性 GUARANTEE 即 id）：
  factory     TestFactory     工厂与启动
  csrf        TestCsrf        Origin/Referer CSRF 守卫
  errors      TestErrors      统一错误出口与错误模板
  conn_clock  TestConnClock   请求内连接与 CLOCK
  fixtures    TestFixtures    testing.py 夹具
"""

import importlib
import os
import sqlite3
import sys
import time
import types
import uuid

import pytest
from flask import Blueprint, abort, current_app, jsonify, request

_HERE = os.path.dirname(os.path.abspath(__file__))
_BLOCK_DIR = os.path.dirname(_HERE)
_COMPONENTS = os.path.dirname(os.path.dirname(_BLOCK_DIR))
_PKG = 'complib_ut'


def _load():
    lib_dir = os.environ.get('COMPLIB_LIB_DIR')
    if lib_dir:
        paths = [os.path.abspath(lib_dir)]
    else:
        paths = [_BLOCK_DIR, os.path.join(_COMPONENTS, 'sqlite_store', '1')]
    pkg = sys.modules.get(_PKG)
    if pkg is None:
        pkg = types.ModuleType(_PKG)
        pkg.__path__ = paths
        sys.modules[_PKG] = pkg
    return (importlib.import_module(_PKG + '.flask_app'),
            importlib.import_module(_PKG + '.flask_app.testing'),
            importlib.import_module(_PKG + '.sqlite_store'))


flask_app, fa_testing, sqlite_store = _load()
create_app_base = flask_app.create_app_base
get_conn = flask_app.get_conn
write_tx = sqlite_store.write_tx

# 夹具：与项目 conftest 一样只 import
client = fa_testing.client
raw_client = fa_testing.raw_client
clock = fa_testing.clock

SCHEMA = ('CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)',)


class ProjError(Exception):
    """项目异常：不继承任何块类，只带三属性。"""

    def __init__(self, code, http_status, message):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message


class UnregisteredError(ProjError):
    pass


class _OtherError(Exception):
    code = 'OTHER'
    http_status = 418
    message = 'not registered'


def _proj_module(tmp_path, error_template=None):
    """在 tmp_path 下造一个空项目模块作为 import_name（决定 templates/ 位置）。"""
    name = 'cut_proj_' + uuid.uuid4().hex[:10]
    root = tmp_path / name
    root.mkdir()
    (root / '__init__.py').write_text('', encoding='utf-8')
    if error_template is not None:
        (root / 'templates').mkdir()
        (root / 'templates' / 'error.html').write_text(error_template, encoding='utf-8')
    if str(tmp_path) not in sys.path:
        sys.path.insert(0, str(tmp_path))
    return name


def _init_db(conn):
    sqlite_store.init_schema(conn, SCHEMA)


def _routes(seen):
    bp = Blueprint('t', __name__)

    @bp.get('/api/ok')
    def api_ok():
        return jsonify(ok=True)

    @bp.route('/api/echo', methods=['POST', 'PUT', 'PATCH', 'DELETE'])
    def api_echo():
        seen.append('view')
        return jsonify(origin=request.headers.get('Origin'))

    @bp.post('/page/echo')
    def page_echo():
        seen.append('view')
        return 'ok'

    @bp.get('/api/only-get')
    def api_only_get():
        return 'x'

    @bp.get('/page/only-get')
    def page_only_get():
        return 'x'

    @bp.get('/api/boom')
    def api_boom():
        raise RuntimeError('secret detail')

    @bp.get('/page/boom')
    def page_boom():
        raise RuntimeError('secret detail')

    @bp.get('/api/opfail')
    def api_opfail():
        get_conn().execute('SELECT * FROM no_such_table')

    @bp.get('/api/busy')
    def api_busy():
        with write_tx(get_conn()) as c:
            c.execute("INSERT INTO items(name) VALUES ('x')")
        return 'unreachable'

    @bp.get('/page/busy')
    def page_busy():
        return api_busy()

    @bp.get('/api/proj')
    def api_proj():
        raise ProjError('ROOM_TAKEN', 409, '<b>已被预订</b>')

    @bp.get('/page/proj')
    def page_proj():
        raise ProjError('ROOM_TAKEN', 409, '<b>已被预订</b>')

    @bp.get('/api/unregistered')
    def api_unregistered():
        raise UnregisteredError('X', 409, 'x')

    @bp.get('/api/other')
    def api_other():
        raise _OtherError()

    @bp.get('/api/bad')
    def api_bad():
        abort(400)

    @bp.get('/dir/')
    def a_dir():
        return 'dir'

    @bp.get('/api/conn')
    def api_conn():
        a, b = get_conn(), get_conn()
        seen.append(a)
        return jsonify(same=a is b, in_tx=a.in_transaction,
                       fk=a.execute('PRAGMA foreign_keys').fetchone()[0],
                       bt=a.execute('PRAGMA busy_timeout').fetchone()[0])

    @bp.get('/api/leave-open')
    def api_leave_open():
        conn = get_conn()
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("INSERT INTO items(name) VALUES ('dangling')")
        return 'left open'

    @bp.post('/api/items')
    def api_items():
        with write_tx(get_conn()) as c:
            c.execute('INSERT INTO items(name) VALUES (?)', (request.get_json()['name'],))
        return jsonify(ok=True), 201

    @bp.get('/api/items')
    def api_items_list():
        rows = get_conn().execute('SELECT name FROM items ORDER BY id').fetchall()
        return jsonify([r['name'] for r in rows])

    @bp.get('/api/now')
    def api_now():
        return jsonify(now=current_app.config['CLOCK']())

    return bp


def make_app(tmp_path, seen=None, import_name=None, **overrides):
    seen = [] if seen is None else seen
    cfg = {'DATABASE': str(tmp_path / 'app.db'), 'TESTING': True}
    cfg.update(overrides)
    app = create_app_base(import_name or _proj_module(tmp_path), cfg, init_db=_init_db,
                          blueprints=(_routes(seen),), error_types=(ProjError,))
    app.seen = seen
    return app


@pytest.fixture
def app(tmp_path, clock):
    return make_app(tmp_path, CLOCK=clock)


def _err(resp):
    return resp.get_json()['error']


def test_block_under_test_location():
    """被测文件来自 COMPLIB_LIB_DIR（vendoring 副本）或组件库块目录，而不是别处。"""
    lib_dir = os.environ.get('COMPLIB_LIB_DIR')
    expect_fa = os.path.join(os.path.abspath(lib_dir), 'flask_app') if lib_dir else os.path.join(_BLOCK_DIR, 'flask_app')
    expect_ss = os.path.join(os.path.abspath(lib_dir), 'sqlite_store') if lib_dir else \
        os.path.join(_COMPONENTS, 'sqlite_store', '1', 'sqlite_store')
    assert os.path.dirname(os.path.abspath(flask_app.__file__)) == expect_fa
    assert os.path.dirname(os.path.abspath(sqlite_store.__file__)) == expect_ss
    assert fa_testing.__name__ == _PKG + '.flask_app.testing'


# ---------------------------------------------------------------------------
class TestFactory:
    GUARANTEE = 'factory'

    def test_init_db_gets_connection_without_transaction_and_runs_once(self, tmp_path):
        calls = []

        def init_db(conn):
            calls.append((isinstance(conn, sqlite3.Connection), conn.in_transaction))
            sqlite_store.init_schema(conn, SCHEMA)
            with write_tx(conn):
                conn.execute("INSERT INTO items(name) VALUES ('seed')")

        app = create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'a.db'), 'TESTING': True},
                              init_db=init_db, blueprints=(_routes([]),))
        assert calls == [(True, False)]
        assert app.test_client().get('/api/items').get_json() == ['seed']

    def test_init_db_exception_propagates_unchanged(self, tmp_path):
        boom = KeyError('schema broke')
        seen_conn = []

        def init_db(conn):
            seen_conn.append(conn)
            raise boom

        with pytest.raises(KeyError) as ei:
            create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'a.db'), 'TESTING': True},
                            init_db=init_db)
        assert ei.value is boom
        with pytest.raises(sqlite3.ProgrammingError):  # 启动连接已关闭
            seen_conn[0].execute('SELECT 1')

    def test_init_db_failing_inside_write_tx_rolls_back(self, tmp_path):
        db = str(tmp_path / 'a.db')

        def init_db(conn):
            sqlite_store.init_schema(conn, SCHEMA)
            with write_tx(conn):
                conn.execute("INSERT INTO items(name) VALUES ('half')")
                raise ValueError('second step failed')

        with pytest.raises(ValueError, match='second step failed'):
            create_app_base(_proj_module(tmp_path), {'DATABASE': db, 'TESTING': True}, init_db=init_db)
        conn = sqlite_store.connect(db)
        assert conn.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0
        conn.close()

    def test_init_db_leaving_transaction_open_is_rejected_and_rolled_back(self, tmp_path):
        db = str(tmp_path / 'a.db')

        def init_db(conn):
            sqlite_store.init_schema(conn, SCHEMA)
            conn.execute('BEGIN')
            conn.execute("INSERT INTO items(name) VALUES ('dangling')")

        with pytest.raises(RuntimeError, match='open transaction'):
            create_app_base(_proj_module(tmp_path), {'DATABASE': db, 'TESTING': True}, init_db=init_db)
        conn = sqlite_store.connect(db)
        assert conn.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0
        conn.close()

    @pytest.mark.parametrize('secret', [None, ''])
    def test_missing_secret_key_outside_testing_raises_value_error(self, tmp_path, secret):
        cfg = {'DATABASE': str(tmp_path / 'a.db')}
        if secret is not None:
            cfg['SECRET_KEY'] = secret
        called = []
        with pytest.raises(ValueError, match='SECRET_KEY'):
            create_app_base(_proj_module(tmp_path), cfg, init_db=called.append)
        assert called == []  # 配置错在 init_db 之前就拒绝

    def test_testing_without_secret_key_has_no_default_secret(self, tmp_path):
        app = create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'a.db'), 'TESTING': True},
                              init_db=_init_db)
        assert not app.config.get('SECRET_KEY')

    def test_production_with_secret_key_starts(self, tmp_path):
        app = create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'a.db'), 'SECRET_KEY': 'k' * 32},
                              init_db=_init_db)
        assert app.config['SECRET_KEY'] == 'k' * 32 and not app.testing

    @pytest.mark.parametrize('cfg', [
        {'TESTING': True},
        {'TESTING': True, 'DATABASE': ''},
        {'TESTING': True, 'DATABASE': 'x.db', 'CLOCK': 123},
        {'TESTING': True, 'DATABASE': 'x.db', 'ALLOWED_ORIGINS': 'https://a.example'},
        {'TESTING': True, 'DATABASE': 'x.db', 'BUSY_TIMEOUT_MS': -1},
    ])
    def test_bad_config_raises_value_error(self, tmp_path, cfg):
        with pytest.raises(ValueError):
            create_app_base(_proj_module(tmp_path), cfg, init_db=_init_db)

    def test_init_db_and_options_are_keyword_only(self, tmp_path):
        with pytest.raises(TypeError):
            create_app_base(_proj_module(tmp_path), {'DATABASE': 'x.db', 'TESTING': True}, _init_db)

    def test_blueprints_registered_in_given_order(self, tmp_path):
        first, second = Blueprint('first', __name__), Blueprint('second', __name__)
        first.add_url_rule('/same', 'same', lambda: 'first')
        second.add_url_rule('/same', 'same', lambda: 'second')
        second.add_url_rule('/only-second', 'only', lambda: 'second only')
        app = create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'a.db'), 'TESTING': True},
                              init_db=_init_db, blueprints=(first, second))
        c = app.test_client()
        assert c.get('/same').get_data(as_text=True) == 'first'
        assert c.get('/only-second').get_data(as_text=True) == 'second only'
        names = list(app.blueprints)
        assert names.index('first') < names.index('second')

    @pytest.mark.parametrize('kw', [
        {'blueprints': ('not a blueprint',)},
        {'blueprints': Blueprint('solo', __name__)},
        {'error_types': (ValueError, 'x')},
        {'error_types': ProjError},
    ])
    def test_bad_blueprints_or_error_types_raise_type_error(self, tmp_path, kw):
        with pytest.raises(TypeError):
            create_app_base(_proj_module(tmp_path), {'DATABASE': str(tmp_path / 'a.db'), 'TESTING': True},
                            init_db=_init_db, **kw)


# ---------------------------------------------------------------------------
class TestCsrf:
    GUARANTEE = 'csrf'

    def test_safe_methods_pass_without_origin(self, raw_client):
        assert raw_client.get('/api/ok').status_code == 200
        assert raw_client.head('/api/ok').status_code == 200

    def test_same_origin_post_passes(self, client, app):
        resp = client.post('/api/echo')
        assert resp.status_code == 200 and app.seen == ['view']

    @pytest.mark.parametrize('method', ['post', 'put', 'patch', 'delete'])
    def test_unsafe_method_without_origin_or_referer_rejected_api(self, raw_client, app, method):
        resp = getattr(raw_client, method)('/api/echo')
        assert resp.status_code == 403
        assert _err(resp)['code'] == 'CSRF_REJECTED'
        assert app.seen == []  # 视图没有执行

    def test_rejection_on_page_renders_error_html(self, raw_client, app):
        resp = raw_client.post('/page/echo')
        assert resp.status_code == 403
        assert resp.mimetype == 'text/html'
        assert 'CSRF_REJECTED' in resp.get_data(as_text=True)
        assert app.seen == []

    @pytest.mark.parametrize('origin', ['https://evil.example', 'null', 'http://localhost.evil.example'])
    def test_foreign_origin_rejected(self, raw_client, origin):
        resp = raw_client.post('/api/echo', headers={'Origin': origin})
        assert resp.status_code == 403 and _err(resp)['code'] == 'CSRF_REJECTED'

    def test_allowed_origins_config_passes(self, tmp_path, clock):
        app = make_app(tmp_path, ALLOWED_ORIGINS=['https://front.example/'])
        c = app.test_client()
        assert c.post('/api/echo', headers={'Origin': 'https://front.example'}).status_code == 200
        assert c.post('/api/echo', headers={'Origin': 'https://other.example'}).status_code == 403

    def test_referer_used_when_origin_absent(self, raw_client):
        ok = raw_client.post('/api/echo', headers={'Referer': 'http://localhost/form?x=1'})
        assert ok.status_code == 200
        bad = raw_client.post('/api/echo', headers={'Referer': 'https://evil.example/page'})
        assert bad.status_code == 403
        junk = raw_client.post('/api/echo', headers={'Referer': 'not a url'})
        assert junk.status_code == 403

    def test_origin_takes_precedence_over_referer(self, raw_client):
        resp = raw_client.post('/api/echo', headers={'Origin': 'https://evil.example',
                                                     'Referer': 'http://localhost/'})
        assert resp.status_code == 403

    def test_guard_runs_before_later_before_request_hooks(self, app, raw_client, client):
        hook_calls = []
        app.before_request(lambda: hook_calls.append(request.path))
        assert raw_client.post('/api/echo').status_code == 403
        assert hook_calls == []
        assert client.post('/api/echo').status_code == 200
        assert hook_calls == ['/api/echo']


# ---------------------------------------------------------------------------
class TestErrors:
    GUARANTEE = 'errors'

    def test_404_api_json_and_page_html(self, client):
        api = client.get('/api/nope')
        assert api.status_code == 404
        assert api.get_json() == {'error': {'code': 'NOT_FOUND', 'message': api.get_json()['error']['message']}}
        assert api.get_json()['error']['message']
        page = client.get('/nope')
        assert page.status_code == 404 and page.mimetype == 'text/html'
        assert 'NOT_FOUND' in page.get_data(as_text=True)

    def test_bare_api_404_is_html_but_api_prefix_404_is_json(self, client):
        bare = client.get('/api')
        assert bare.status_code == 404 and bare.mimetype == 'text/html'
        assert 'NOT_FOUND' in bare.get_data(as_text=True)
        sub = client.get('/api/不存在')
        assert sub.status_code == 404 and sub.mimetype == 'application/json'
        assert sub.get_json()['error']['code'] == 'NOT_FOUND'

    def test_405_api_json_and_page_html_keep_allow_header(self, client):
        api = client.post('/api/only-get')
        assert api.status_code == 405 and _err(api)['code'] == 'METHOD_NOT_ALLOWED'
        assert 'GET' in api.headers['Allow']
        page = client.post('/page/only-get')
        assert page.status_code == 405 and page.mimetype == 'text/html'
        assert 'METHOD_NOT_ALLOWED' in page.get_data(as_text=True)
        assert 'GET' in page.headers['Allow']

    def test_busy_database_maps_to_503(self, tmp_path):
        app = make_app(tmp_path, BUSY_TIMEOUT_MS=50)
        holder = sqlite_store.connect(app.config['DATABASE'])
        holder.execute('BEGIN IMMEDIATE')
        try:
            c = app.test_client()
            api = c.get('/api/busy')
            assert api.status_code == 503 and _err(api)['code'] == 'BUSY'
            page = c.get('/page/busy')
            assert page.status_code == 503 and page.mimetype == 'text/html'
            assert 'BUSY' in page.get_data(as_text=True)
        finally:
            holder.execute('ROLLBACK')
            holder.close()

    def test_unexpected_exception_maps_to_500_without_leaking_detail(self, client):
        api = client.get('/api/boom')
        assert api.status_code == 500 and _err(api)['code'] == 'INTERNAL_ERROR'
        assert 'secret detail' not in api.get_data(as_text=True)
        page = client.get('/page/boom')
        assert page.status_code == 500 and page.mimetype == 'text/html'
        assert 'INTERNAL_ERROR' in page.get_data(as_text=True)
        assert 'secret detail' not in page.get_data(as_text=True)

    def test_non_busy_operational_error_is_500(self, client):
        resp = client.get('/api/opfail')
        assert resp.status_code == 500 and _err(resp)['code'] == 'INTERNAL_ERROR'

    def test_error_types_caught_by_three_attributes(self, client):
        api = client.get('/api/proj')
        assert api.status_code == 409
        assert api.get_json() == {'error': {'code': 'ROOM_TAKEN', 'message': '<b>已被预订</b>'}}
        page = client.get('/page/proj')
        assert page.status_code == 409 and page.mimetype == 'text/html'
        body = page.get_data(as_text=True)
        assert 'ROOM_TAKEN' in body and '&lt;b&gt;' in body and '<b>已被预订' not in body

    def test_subclass_of_registered_type_is_caught_unregistered_type_is_500(self, client):
        assert client.get('/api/unregistered').status_code == 409
        other = client.get('/api/other')
        assert other.status_code == 500 and _err(other)['code'] == 'INTERNAL_ERROR'

    def test_other_http_errors_use_same_envelope_and_redirects_pass(self, client):
        bad = client.get('/api/bad')
        assert bad.status_code == 400 and _err(bad)['code'] == 'BAD_REQUEST'
        redirect = client.get('/dir')
        assert redirect.status_code in (301, 308)

    def test_default_error_template_is_standalone(self, client):
        path = os.path.join(os.path.dirname(flask_app.__file__), 'templates', 'error.html')
        with open(path, encoding='utf-8') as f:
            src = f.read()
        assert '{% extends' not in src and 'base.html' not in src
        body = client.get('/nope').get_data(as_text=True)
        assert body.lstrip().lower().startswith('<!doctype html>')
        assert '404' in body

    def test_project_template_with_same_name_overrides_default(self, tmp_path):
        name = _proj_module(tmp_path, error_template='PROJECT-ERROR {{ status }} {{ code }} {{ message }}')
        app = make_app(tmp_path, import_name=name)
        body = app.test_client().get('/nope').get_data(as_text=True)
        assert body.startswith('PROJECT-ERROR 404 NOT_FOUND')


# ---------------------------------------------------------------------------
class TestConnClock:
    GUARANTEE = 'conn_clock'

    def test_get_conn_reused_within_request_and_closed_after(self, app, client):
        data = client.get('/api/conn').get_json()
        assert data == {'same': True, 'in_tx': False, 'fk': 1, 'bt': 5000}
        conn = app.seen[-1]
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')
        client.get('/api/conn')
        assert app.seen[-1] is not conn

    def test_busy_timeout_from_config(self, tmp_path):
        app = make_app(tmp_path, BUSY_TIMEOUT_MS=1234)
        assert app.test_client().get('/api/conn').get_json()['bt'] == 1234

    def test_open_transaction_rolled_back_at_teardown(self, client):
        assert client.get('/api/leave-open').status_code == 200
        assert client.get('/api/items').get_json() == []

    def test_write_tx_on_request_conn_persists(self, client):
        assert client.post('/api/items', json={'name': 'a'}).status_code == 201
        assert client.get('/api/items').get_json() == ['a']

    def test_get_conn_outside_app_context_raises(self):
        with pytest.raises(RuntimeError):
            get_conn()

    def test_get_conn_in_plain_app_context(self, app):
        with app.app_context():
            conn = get_conn()
            assert conn is get_conn()
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')

    def test_default_clock_is_int_seconds(self, tmp_path):
        app = make_app(tmp_path)
        now = app.config['CLOCK']()
        assert isinstance(now, int) and abs(now - time.time()) < 5

    def test_configured_clock_used(self, app, client, clock):
        assert app.config['CLOCK'] is clock
        assert client.get('/api/now').get_json() == {'now': clock()}
        clock.advance(90)
        assert client.get('/api/now').get_json() == {'now': fa_testing.DEFAULT_START + 90}


# ---------------------------------------------------------------------------
class TestFixtures:
    GUARANTEE = 'fixtures'

    def test_client_sends_origin(self, client):
        assert client.post('/api/echo').get_json() == {'origin': fa_testing.TEST_ORIGIN}

    def test_raw_client_sends_no_origin(self, raw_client):
        assert raw_client.get('/api/ok').request.headers.get('Origin') is None
        assert raw_client.post('/api/echo').status_code == 403

    def test_clock_fixture(self, clock):
        assert clock() == fa_testing.DEFAULT_START
        assert clock.advance(10) == fa_testing.DEFAULT_START + 10
        assert clock.set(5) == 5 and clock() == 5

    def test_fake_clock_custom_start(self):
        c = fa_testing.FakeClock(start=42.9)
        assert c() == 42 and isinstance(c(), int)

    def test_fixtures_importable_by_name(self):
        for name in ('client', 'raw_client', 'clock'):
            assert name in fa_testing.__all__
            assert getattr(fa_testing, name) is not None
