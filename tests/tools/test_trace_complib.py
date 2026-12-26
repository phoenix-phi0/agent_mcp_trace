import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2]))  # 项目根，run_all 不设 PYTHONPATH
"""trace_server 把组件管理系统挂在 <前缀>/complib/：

1. 没登录：/complib/api/… 回 401，/complib/ 跳登录页。
2. 登录后：/complib → 301 /complib/；/complib/ 是 index.html；css/、js/ 能取；别的目录、路径穿越都是 404。
3. GET /complib/api/… 连查询串原样转给后端，状态码、正文原样带回（后端的 404 也是 404）。
4. POST /complib/api/…：要登录、要开写、要同源、要 application/json；过了才转发，请求体原样。
5. 后端不通：502，错误体和后端同形（error.code = BACKEND_UNAVAILABLE）。
6. 挂在子路径（/trace）下同样。
"""
import json
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tools import trace_server, trace_users

TOKEN = 'complib-test-token-0123456789abcdef'


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print('  ✓', msg)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def req(url, method='GET', body=None, headers=None):
    opener = urllib.request.build_opener(NoRedirect)
    r = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with opener.open(r, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read().decode('utf-8')
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode('utf-8')


SEEN = []
SEEN_HEADERS = []


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, method):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode('utf-8') if n else ''
        SEEN.append((method, self.path, body, self.headers.get('Content-Type')))
        SEEN_HEADERS.append(dict(self.headers))
        if self.path.startswith('/api/missing'):
            code, data = 404, {'error': {'code': 'NOT_FOUND', 'message': '没有'}}
        else:
            code, data = 200, {'method': method, 'path': self.path, 'body': body}
        raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._reply('GET')

    def do_POST(self):
        self._reply('POST')


def serve(runs, token, base, write):
    srv = ThreadingHTTPServer(('127.0.0.1', 0), trace_server.make_handler(runs, token, base, write))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}'


def cookie(url, base):
    origin = url
    code, h, _ = req(url + base + '/login', 'POST',
                     urllib.parse.urlencode({'key': TOKEN, 'next': base + '/'}).encode(),
                     {'Content-Type': 'application/x-www-form-urlencoded', 'Origin': origin})
    check(code == 303, f'[{base or "/"}] 登录成功')
    return (h.get('Set-Cookie') or '').split(';', 1)[0]


def one(runs, web, base, backend_url):
    srv, url = serve(runs, TOKEN, base, True)
    try:
        print(f'挂在 {base or "/"}')
        code, _, body = req(url + base + '/complib/api/components')
        check(code == 401 and json.loads(body)['login'] == base + '/login', '没登录：接口 401')
        code, h, _ = req(url + base + '/complib/')
        check(code == 302 and h['Location'].startswith(base + '/login?'), '没登录：页面跳登录页')

        c = cookie(url, base)
        hc = {'Cookie': c}
        code, h, _ = req(url + base + '/complib', headers=hc)
        check(code == 301 and h['Location'] == base + '/complib/', '/complib → /complib/')
        code, h, body = req(url + base + '/complib/', headers=hc)
        check(code == 200 and 'text/html' in h['Content-Type'] and 'complib-index' in body, '/complib/ 是 index.html')
        code, h, body = req(url + base + '/complib/css/style.css', headers=hc)
        check(code == 200 and 'text/css' in h['Content-Type'] and 'complib-css' in body, 'css/ 能取')
        code, h, _ = req(url + base + '/complib/js/app.js', headers=hc)
        check(code == 200 and 'javascript' in h['Content-Type'], 'js/ 能取')
        for bad in ('/complib/test/secret.js', '/complib/js/../test/secret.js', '/complib/js/%2e%2e/test/secret.js',
                    '/complib/run_tests.sh'):
            code, _, body = req(url + base + bad, headers=hc)
            check(code == 404 and 'complib-secret' not in body, f'{bad} → 404')

        SEEN.clear()
        code, _, body = req(url + base + '/complib/api/search?q=a%20b&kind=x', headers=hc)
        d = json.loads(body)
        check(code == 200 and d['method'] == 'GET' and d['path'] == '/api/search?q=a%20b&kind=x',
              'GET 连查询串原样转发')
        code, _, body = req(url + base + '/complib/api/missing', headers=hc)
        check(code == 404 and json.loads(body)['error']['code'] == 'NOT_FOUND', '后端的 404 原样带回')

        payload = json.dumps({'project': '/x/y', '说明': '中文'}, ensure_ascii=False).encode('utf-8')
        jh = {'Cookie': c, 'Content-Type': 'application/json', 'Origin': url}
        SEEN.clear()
        code, _, body = req(url + base + '/complib/api/projects/backfill', 'POST', payload, jh)
        d = json.loads(body)
        check(code == 200 and d['method'] == 'POST' and d['path'] == '/api/projects/backfill'
              and json.loads(d['body']) == {'project': '/x/y', '说明': '中文'}, 'POST 同源 JSON：请求体原样转发')
        check(SEEN and SEEN[-1][3] == 'application/json', '转发时带 application/json')

        SEEN.clear()
        code, _, _ = req(url + base + '/complib/api/ecrs', 'POST', payload,
                         {'Content-Type': 'application/json', 'Origin': url})
        check(code == 401 and not SEEN, 'POST 没登录：401，后端没收到')
        code, _, _ = req(url + base + '/complib/api/ecrs', 'POST', payload, dict(jh, Origin='https://evil.example'))
        check(code == 403 and not SEEN, 'POST 别的网页发来：403，后端没收到')
        code, _, _ = req(url + base + '/complib/api/ecrs', 'POST', b'project=x',
                         dict(jh, **{'Content-Type': 'application/x-www-form-urlencoded'}))
        check(code in (400, 415) and not SEEN, 'POST 不是 JSON：拒收，后端没收到')
    finally:
        srv.shutdown()

    # 只读的查看服务：POST 一律不转
    srv, url = serve(runs, TOKEN, base, False)
    try:
        c = cookie(url, base)
        SEEN.clear()
        code, _, _ = req(url + base + '/complib/api/ecrs', 'POST', b'{}',
                         {'Cookie': c, 'Content-Type': 'application/json', 'Origin': url})
        check(code == 403 and not SEEN, '只读服务：POST 403，后端没收到')
        code, _, _ = req(url + base + '/complib/api/components', headers={'Cookie': c})
        check(code == 200, '只读服务：GET 照常转发')
    finally:
        srv.shutdown()


def identity_checks(runs):
    def personal_cookie(url, key):
        code, h, _ = req(url + '/login', 'POST',
                         urllib.parse.urlencode({'key': key}).encode(),
                         {'Content-Type': 'application/x-www-form-urlencoded', 'Origin': url})
        assert code == 303
        return h['Set-Cookie'].split(';', 1)[0]

    def call(url, method, headers):
        if method == 'POST':
            parsed = urllib.parse.urlsplit(url)
            origin = f'{parsed.scheme}://{parsed.netloc}'
            headers = dict(headers, Origin=origin, **{'Content-Type': 'application/json'})
        return req(url + '/complib/api/components', method, b'{}' if method == 'POST' else None, headers)

    def forwarded(url, method, headers, expected, header='X-Remote-User'):
        SEEN_HEADERS.clear()
        code, _, _ = call(url, method, headers)
        received = {k.lower(): v for k, v in SEEN_HEADERS[-1].items()} if SEEN_HEADERS else {}
        check(code == 200 and len(SEEN_HEADERS) == 1 and received.get(header.lower()) == expected
              and (header == 'X-Remote-User' or 'x-remote-user' not in received),
              f'{method} {header} = {expected!r}')

    with patch.dict(os.environ, {'TRACE_USERS': str(runs.parent / 'users.json')}):
        os.environ.pop('TRACE_COMPLIB_IDENTITY_HEADER', None)
        key = trace_users.add('li.si')
        chinese_key = trace_users.add('张三')
        srv, url = serve(runs, TOKEN, '', True)
        try:
            personal = personal_cookie(url, key)
            public = cookie(url, '')
            chinese = personal_cookie(url, chinese_key)
            for method in ('GET', 'POST'):
                forwarded(url, method, {'Cookie': personal}, 'li.si')
                forwarded(url, method, {'Cookie': personal, 'X-Remote-User': 'forged'}, 'li.si')
                forwarded(url, method, {'Cookie': public, 'X-Remote-User': 'forged'}, None)
                forwarded(url + '/' + TOKEN, method, {'Cookie': personal, 'X-Remote-User': 'forged'}, None)

            os.environ['TRACE_COMPLIB_IDENTITY_HEADER'] = 'X-Complib-User'
            for method in ('GET', 'POST'):
                spoof = {'X-Remote-User': 'forged', 'X-Complib-User': 'forged'}
                forwarded(url, method, dict(spoof, Cookie=personal), 'li.si', 'X-Complib-User')
                forwarded(url, method, dict(spoof, Cookie=public), None, 'X-Complib-User')
            os.environ.pop('TRACE_COMPLIB_IDENTITY_HEADER')

            def rejected(ck, label):
                for method in ('GET', 'POST'):
                    SEEN_HEADERS.clear()
                    code, _, body = call(url, method, {'Cookie': ck, 'X-Remote-User': 'forged'})
                    check(code == 400 and json.loads(body)['error']['code'] == 'INVALID_INPUT'
                          and not SEEN_HEADERS, f'{method} {label}：400，后端未收到请求')

            rejected(chinese, '非 latin-1 用户名')
            # 正常建账号禁止控制字符；模拟已有异常账号，仍用真实签名会话验证转发边界。
            with patch.object(trace_users, 'stamp', return_value='test-fingerprint'):
                for bad in ('li\r\nX-Injected: yes', 'li\x00', 'li\x7f', 'li\x85'):
                    ck = 'trace_session=' + trace_server.make_user_session(TOKEN, bad)
                    rejected(ck, repr(bad))
            # 孤立代理字符无法签成 UTF-8 会话；直接模拟解出的异常用户名。
            with patch.object(trace_server, 'session_user', return_value='li\ud800'):
                rejected(personal, '孤立代理字符用户名')
        finally:
            srv.shutdown()
            srv.server_close()

        srv, url = serve(runs, None, '', True)
        try:
            for method in ('GET', 'POST'):
                forwarded(url, method, {'Cookie': personal, 'X-Remote-User': 'forged'}, None)
                os.environ['TRACE_COMPLIB_IDENTITY_HEADER'] = 'X-Complib-User'
                forwarded(url, method, {'X-Complib-User': 'forged'}, None, 'X-Complib-User')
                os.environ.pop('TRACE_COMPLIB_IDENTITY_HEADER')
        finally:
            srv.shutdown()
            srv.server_close()


def run():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        runs = d / 'runs'
        runs.mkdir()
        web = d / 'web'
        (web / 'css').mkdir(parents=True)
        (web / 'js').mkdir()
        (web / 'test').mkdir()
        (web / 'index.html').write_text('<!doctype html><html><head></head><body>complib-index</body></html>', encoding='utf-8')
        (web / 'css' / 'style.css').write_text('/* complib-css */', encoding='utf-8')
        (web / 'js' / 'app.js').write_text('// app', encoding='utf-8')
        (web / 'test' / 'secret.js').write_text('// complib-secret', encoding='utf-8')
        (web / 'run_tests.sh').write_text('# complib-secret', encoding='utf-8')

        be = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
        threading.Thread(target=be.serve_forever, daemon=True).start()
        backend_url = f'http://127.0.0.1:{be.server_address[1]}'
        old = {k: os.environ.get(k) for k in ('TRACE_COMPLIB_DIR', 'TRACE_COMPLIB_BACKEND')}
        os.environ['TRACE_COMPLIB_DIR'] = str(web)
        os.environ['TRACE_COMPLIB_BACKEND'] = backend_url
        try:
            one(runs, web, '', backend_url)
            one(runs, web, '/trace', backend_url)
            identity_checks(runs)

            print('后端不通')
            be.shutdown()
            be.server_close()
            srv, url = serve(runs, TOKEN, '', True)
            try:
                c = cookie(url, '')
                code, _, body = req(url + '/complib/api/components', headers={'Cookie': c})
                e = json.loads(body)['error']
                check(code == 502 and e['code'] == 'BACKEND_UNAVAILABLE', '502 BACKEND_UNAVAILABLE（和后端错误体同形）')
                check(str(web) not in body, '错误信息不带服务器上的静态目录路径')
            finally:
                srv.shutdown()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    print('全部通过')


if __name__ == '__main__':
    run()
