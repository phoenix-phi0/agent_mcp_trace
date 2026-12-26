import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2]))  # 项目根，run_all 不设 PYTHONPATH
"""流程查看器（tools/trace_desktop，Windows 桌面程序）的离线测试。

A. 纯函数（不依赖 pywebview）：地址校验和规范化、配置读写（只存地址 / 语言 / 窗口，别的键丢掉）、数据目录、
   窗口位置、守卫脚本拼装、错误页和设置页（中 / 日）、连通性检查、图标、打包参数；程序文件里没有真实服务器地址。
B. 页面（要 node + jsdom，没有就打印 SKIP 跳过这一半）：tests/e2e/trace_desktop_guard_check.js 打开
   trace_view.html、trace_server 的登录页、会议页（tools/meeting_web），注入 readonly_guard.js 后断言：
   非 GET 请求被拒、GET 照常、登录 POST 精确放行、操作按钮被隐藏且禁用、重画后新出现的按钮也被处理、提示中日两种。
"""
import http.server
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APPDIR = ROOT / 'tools' / 'trace_desktop'
GUARD = APPDIR / 'readonly_guard.js'
CHECK = ROOT / 'tests' / 'e2e' / 'trace_desktop_guard_check.js'
sys.path.insert(0, str(APPDIR))

import viewer_app as va          # noqa: E402

PASSED = 0


def check(cond, msg):
    global PASSED
    if not cond:
        raise AssertionError(msg)
    PASSED += 1
    print('  ✓', msg)


def raises(fn, code):
    try:
        fn()
    except va.UrlError as e:
        return e.code == code
    return False


# ---------------- A. 纯函数 ----------------

def test_import_without_webview():
    print('A0 不装 pywebview 也能导入')
    check('webview' not in sys.modules, '导入 viewer_app 没有连带导入 webview')


def test_normalize_url():
    print('A1 地址校验和规范化')
    n = va.normalize_url
    check(n('https://example.com/trace') == 'https://example.com/trace/', '补上结尾的 /')
    check(n('  https://example.com/trace/  ') == 'https://example.com/trace/', '去掉首尾空白')
    check(n('HTTPS://Example.COM/trace/') == 'https://example.com/trace/', '协议和主机名转小写')
    check(n('http://example.com:8765/trace/?lang=ja#run=x') == 'http://example.com:8765/trace/', '去掉查询串和 #，保留端口')
    check(n('https://example.com/trace/meeting/') == 'https://example.com/trace/', '贴的是会议页：退回查看器根')
    check(n('https://example.com/trace/login?next=%2Ftrace%2F') == 'https://example.com/trace/', '贴的是登录页：退回查看器根')
    check(n('https://example.com/trace/index.html') == 'https://example.com/trace/', '去掉 index.html')
    check(n('https://example.com') == 'https://example.com/', '只有主机名：规范成 /')
    check(n('http://[::1]:8765/trace') == 'http://[::1]:8765/trace/', 'IPv6 地址')
    check(n('https://example.com/a/b/trace') == 'https://example.com/a/b/trace/', '多级路径')
    check(raises(lambda: n(''), 'empty') and raises(lambda: n('   '), 'empty'), '空地址：empty')
    for bad in ('ftp://example.com/trace/', 'javascript:alert(1)', 'file:///C:/x', 'example.com/trace/', 'data:text/html,x'):
        check(raises(lambda b=bad: n(b), 'scheme'), f'不是 http/https 被拒：{bad}')
    check(raises(lambda: n('https:///trace/'), 'host'), '没有主机名：host')
    check(raises(lambda: n('https://user:pw@example.com/trace/'), 'userinfo'), '带用户名密码：userinfo')
    check(raises(lambda: n('https://example.com/trace/Ab3dEf6hIj9kLm2nOp/'), 'token'), '老地址 /<口令>/：拒绝，口令不进配置')
    check(raises(lambda: n('https://example.com/trace/Ab3dEf6hIj9kLm2nOp/meeting/'), 'token'), '老地址的会议页同样拒绝')
    check(n('https://example.com/agent_mcp_trace_viewer/') == 'https://example.com/agent_mcp_trace_viewer/', '长而无数字的路径不当口令')
    check(raises(lambda: n('https://example.com:abc/trace/'), 'bad'), '端口不是数字：bad')
    check(raises(lambda: n('https://example.com/tr ace/'), 'bad'), '中间有空格：bad')
    check(raises(lambda: n('https://example.com/a/../trace/'), 'bad'), '路径里有 ..：bad')
    for code in ('empty', 'scheme', 'host', 'userinfo', 'token', 'bad'):
        check(va.t('zh', 'err.' + code) and va.t('ja', 'err.' + code) and va.t('zh', 'err.' + code) != va.t('ja', 'err.' + code),
              f'错误提示 err.{code} 有中日两种')


def test_url_helpers():
    print('A2 地址拼法')
    b = 'https://example.com/trace/'
    check(va.meeting_url(b) == 'https://example.com/trace/meeting/', '会议页 = 查看器地址 + meeting/')
    check(va.login_path(b) == '/trace/login', '登录路径 = 路径 + login（和 trace_server 的 <base>/login 一致）')
    check(va.login_path('https://example.com/') == '/login', '挂在根上时登录路径 /login')
    check(va.origin_of('http://example.com:8765/trace/') == 'http://example.com:8765', '源')
    check(va.with_lang(b, 'ja') == b + '?lang=ja', '加 ?lang=ja')
    check(va.with_lang(b + '?lang=zh&x=1#run=a', 'ja') == b + '?x=1&lang=ja#run=a', '换掉旧的 lang，保留别的参数和 #')
    check(va.with_lang(b + '?lang=zh', 'xx') == b, '不认识的语言：去掉 lang')
    check(va.same_site(b + 'meeting/#/room/a', b) and va.same_site(b, b), '查看器下的页面算本站')
    check(not va.same_site('https://example.com/other/', b) and not va.same_site('https://evil.example/trace/', b)
          and not va.same_site('https://example.com/tracex/', b) and not va.same_site(None, b), '别的路径、别的站不算')


def test_dirs():
    print('A3 数据目录')
    win = va.app_dir({'APPDATA': r'C:\Users\u\AppData\Roaming'}, 'win32')
    check(str(win).replace('\\', '/').endswith('AppData/Roaming/AgentMcpViewer'), r'Windows：%APPDATA%\AgentMcpViewer')
    check(va.config_path({'APPDATA': 'X'}, 'win32').name == 'config.json', 'config.json')
    check(va.webview_dir({'APPDATA': 'X'}, 'win32').name == 'webview', 'webview 数据目录（cookie 在这）')
    check(va.app_dir({'XDG_CONFIG_HOME': '/tmp/x'}, 'linux') == Path('/tmp/x/AgentMcpViewer'), '非 Windows：XDG_CONFIG_HOME')


def test_config():
    print('A4 配置读写')
    tmp = Path(tempfile.mkdtemp(prefix='amv_cfg_'))
    try:
        p = tmp / 'sub' / 'config.json'
        d = va.load_config(p)
        check(d == {'url': None, 'lang': 'zh', 'width': 1280, 'height': 860, 'x': None, 'y': None}, '没有文件：默认值')
        saved = va.save_config(p, {'url': 'https://example.com/trace', 'lang': 'ja', 'width': 1000, 'height': 700, 'x': 10, 'y': 20,
                                   'password': 'secret-should-not-be-saved', 'token': 'Ab3dEf6hIj9kLm2nOp', 'cookie': 'c'})
        raw = json.loads(p.read_text(encoding='utf-8'))
        check(sorted(raw) == sorted(va.CONFIG_KEYS), '文件里只有 url/lang/width/height/x/y 六个键')
        text = p.read_text(encoding='utf-8')
        check('secret' not in text and 'Ab3dEf6hIj9kLm2nOp' not in text and 'cookie' not in text, '口令、token、cookie 之类不写进文件')
        check(raw['url'] == 'https://example.com/trace/', '地址规范化后存')
        check(va.load_config(p) == saved == {'url': 'https://example.com/trace/', 'lang': 'ja', 'width': 1000, 'height': 700, 'x': 10, 'y': 20},
              '读回来和写进去的一样')
        check(not list(p.parent.glob('.config-*')), '没有留下临时文件')
        p.write_text('{坏的 json', encoding='utf-8')
        check(va.load_config(p)['url'] is None, '文件坏了：回默认值，不报错')
        p.write_text(json.dumps({'url': 'ftp://x/', 'lang': 'en', 'width': 50, 'height': 'big', 'x': True, 'y': 3}), encoding='utf-8')
        d = va.load_config(p)
        check(d['url'] is None and d['lang'] == 'zh' and (d['width'], d['height']) == (1280, 860) and d['x'] is None,
              '不合格的值都换成默认')
        p.write_text(json.dumps({'url': 'https://example.com/trace/Ab3dEf6hIj9kLm2nOp/'}), encoding='utf-8')
        check(va.load_config(p)['url'] is None, '旧配置里带口令的地址不用')
        p.write_text('[1,2]', encoding='utf-8')
        check(va.load_config(p)['lang'] == 'zh', '不是对象：默认值')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_geometry():
    print('A5 窗口大小位置')
    cfg = va.clean_config({'width': 900, 'height': 600, 'x': 100, 'y': 50})
    check(va.fit_geometry(cfg, [(0, 0, 1920, 1080)]) == (900, 600, 100, 50), '在屏幕里：照用')
    check(va.fit_geometry(cfg, None) == (900, 600, 100, 50), '拿不到屏幕信息：照用')
    off = va.clean_config({'width': 900, 'height': 600, 'x': 3000, 'y': 50})
    check(va.fit_geometry(off, [(0, 0, 1920, 1080)]) == (900, 600, None, None), '原来在拔掉的副屏上：位置不用，大小保留')
    check(va.fit_geometry(off, [(0, 0, 1920, 1080), (1920, 0, 1920, 1080)]) == (900, 600, 3000, 50), '副屏还在：照用')


def test_guard_script():
    print('A6 守卫脚本拼装')
    s = va.guard_script('https://example.com/trace/', 'ja')
    head, _, body = s.partition('\n')
    cfg = json.loads(head[len('window.__AMV_GUARD_CFG = '):].rstrip(';'))
    check(cfg == {'origin': 'https://example.com', 'base': '/trace/', 'lang': 'ja'}, '配置：源、base、语言')
    check(body == GUARD.read_text(encoding='utf-8'), '后面是 readonly_guard.js 原文')
    check(va.guard_config('http://example.com:8765/', 'xx') == {'origin': 'http://example.com:8765', 'base': '/', 'lang': 'zh'},
          '挂在根上 base 是 /；不认识的语言按中文')
    g = GUARD.read_text(encoding='utf-8')
    check('只读模式：不能操作' in g and '閲覧専用モード：操作できません' in g, '提示文字中日两种')
    check('var ACTION_SELECTORS = [' in g, '操作控件选择器集中在 ACTION_SELECTORS 一个列表里')
    check('客户端限制' in g and '服务器端' in g, '守卫注释写明只是客户端限制')


def test_pages():
    print('A7 程序自己的页面')
    url = 'https://example.com/trace/?x=<b>'
    for lang, retry, settings in (('zh', '重试', '设置地址'), ('ja', '再試行', 'アドレスを設定')):
        h = va.error_page(lang, url, 'Connection refused')
        check(retry in h and settings in h, f'连不上的页面（{lang}）：有「{retry}」「{settings}」')
        check('<b>' not in h and '&lt;b&gt;' in h, f'连不上的页面（{lang}）：地址转义')
        check('Connection refused' in h and 'pywebview.api' in h and 'a.retry()' in h and 'a.open_settings()' in h,
              f'连不上的页面（{lang}）：显示原因，按钮调程序接口')
    check('连不上查看器' in va.error_page('zh', url) and 'ビューアに接続できません' in va.error_page('ja', url), '标题中日两种')
    s = va.setup_page('zh', None)
    check(va.EXAMPLE_URL in s and 'save_url' in s and 'id="cancel"' not in s, '首次填地址：示例地址、保存，没有取消')
    check('id="cancel"' in va.setup_page('ja', 'https://example.com/trace/', can_cancel=True), '已有地址时可以取消')
    check('<input type="password"' not in s and 'password' not in s.lower(), '设置页没有口令输入框')
    check(set(va.TEXT['zh']) == set(va.TEXT['ja']), '程序文字中日两套键一致')
    check(va.t('zh', 'title') == '流程查看器', '窗口标题「流程查看器」')
    for k in ('menu.refresh', 'menu.runs', 'menu.meeting', 'menu.lang', 'menu.url', 'menu.browser', 'menu.about'):
        check(va.t('zh', k) and va.t('ja', k), f'菜单项 {k} 中日都有')


def test_reachable():
    print('A8 连通性检查')
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    ok, detail = va.check_reachable(f'http://127.0.0.1:{port}/trace/', timeout=3)
    check(not ok and detail, '端口没人听：连不上，带原因')

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(302 if self.path.startswith('/trace/') else 401)
            self.send_header('Location', '/trace/login?next=%2Ftrace%2F')
            self.send_header('Content-Length', '0')
            self.end_headers()
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        check(va.check_reachable(f'http://127.0.0.1:{srv.server_address[1]}/trace/', timeout=3) == (True, ''),
              '回 302 跳登录页：算连得上（不跟跳转）')
        check(va.check_reachable(f'http://127.0.0.1:{srv.server_address[1]}/x', timeout=3) == (True, ''), '回 401：算连得上')
    finally:
        srv.shutdown()
        srv.server_close()


def test_icon_and_build():
    print('A9 图标和打包参数')
    import make_icon
    import build_windows
    data = make_icon.ico()
    reserved, kind, count = struct.unpack('<HHH', data[:6])
    check((reserved, kind, count) == (0, 1, len(make_icon.SIZES)), 'ICO 头：图标类型、7 个尺寸')
    check(data[6 + 16 * count:][:8] == b'\x89PNG\r\n\x1a\n', '图像是 PNG')
    check((APPDIR / 'icon.ico').is_file() and (APPDIR / 'icon.ico').read_bytes()[:4] == b'\0\0\1\0', '仓库里有生成好的 icon.ico')
    args = build_windows.pyinstaller_args()
    check('--onefile' in args and '--windowed' in args and args[args.index('--name') + 1] == '流程查看器', 'PyInstaller --onefile --windowed，名字 流程查看器')
    check(args[args.index('--icon') + 1].endswith('icon.ico') and any('readonly_guard.js' in a for a in args), '带图标、把守卫脚本打进去')
    bat = (APPDIR / 'build_windows.bat').read_bytes()
    check(b'\r\n' in bat and all(b < 128 for b in bat), 'build_windows.bat 是 CRLF、纯 ASCII（不受代码页影响）')
    check(b'requirements.txt' in bat and b'build_windows.py' in bat and b'venv' in bat, 'bat：建 venv、装依赖、打包')
    req = (APPDIR / 'requirements.txt').read_text(encoding='utf-8')
    check('pywebview>=5,<6' in req and 'pyinstaller>=6,<7' in req, 'requirements 固定大版本')
    check((APPDIR / 'run_from_source.bat').is_file() and (APPDIR / 'README.md').is_file(), '有 run_from_source.bat 和 README.md')


def test_no_real_address():
    print('A10 程序和文档里没有真实服务器地址')
    found = []
    for f in APPDIR.iterdir():
        if f.suffix in ('.py', '.js', '.md', '.bat', '.txt'):
            for u in re.findall(r'https?://[^\s"\'<>)`]+', f.read_text(encoding='utf-8')):
                host = re.sub(r'^https?://', '', u).split('/')[0].split(':')[0]
                if host not in ('example.com', '127.0.0.1', 'localhost', 'evil.example', 'claude.com'):
                    found.append(f'{f.name}: {u}')
    check(not found, '只出现 example.com 之类示例地址' + (f'（发现 {found}）' if found else ''))


class _Evt:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def fire(self, *a):
        for h in self.handlers:
            h(*a)


class _FakeWindow:
    def __init__(self, title, kw):
        self.title, self.kw = title, kw
        self.url = kw.get('url')            # html 页面时 None（WebView2 上程序自己的页面不是 http 地址）
        self.loaded_js, self.destroyed, self.log = [], False, []
        self.events = type('E', (), {})()
        for n in ('loaded', 'resized', 'moved', 'closing'):
            setattr(self.events, n, _Evt())

    def get_current_url(self):
        return self.url

    def load_url(self, url):
        self.url = url
        self.log.append(('url', url))
        self.events.loaded.fire()

    def load_html(self, text):
        self.url = None
        self.log.append(('html', text))
        self.events.loaded.fire()

    def evaluate_js(self, js):
        self.loaded_js.append(js)

    def destroy(self):
        self.destroyed = True
        self.events.closing.fire()


class _FakeWebview:
    """只模拟 viewer_app 用到的那点 pywebview 接口（create_window 带 menu 参数，即 5.x 按窗口设菜单）。"""
    def __init__(self):
        self.windows, self.start_kw = [], None
        self.screens = []

    def create_window(self, title, url=None, html=None, js_api=None, width=800, height=600, x=None, y=None,
                      min_size=(200, 100), text_select=False, menu=None):
        w = _FakeWindow(title, dict(url=url, html=html, js_api=js_api, width=width, height=height, x=x, y=y, menu=menu))
        self.windows.append(w)
        return w

    def start(self, **kw):
        self.start_kw = kw


def test_app_with_fake_webview():
    print('A11 程序流程（假的 pywebview）')
    import types
    menu_mod = types.ModuleType('webview.menu')

    class Menu:
        def __init__(self, title, items):
            self.title, self.items = title, items

    class MenuAction:
        def __init__(self, title, function):
            self.title, self.function = title, function

    class MenuSeparator:
        title = '-'
    menu_mod.Menu, menu_mod.MenuAction, menu_mod.MenuSeparator = Menu, MenuAction, MenuSeparator
    sys.modules['webview.menu'] = menu_mod
    tmp = Path(tempfile.mkdtemp(prefix='amv_app_'))

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header('Location', '/trace/login')
            self.send_header('Content-Length', '0')
            self.end_headers()
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_address[1]}/trace/'
    try:
        wv = _FakeWebview()
        app = va.App(wv, tmp / 'config.json', tmp)
        app.start()
        w0 = wv.windows[0]
        check(w0.title == '流程查看器' and w0.kw['html'] and '设置查看器地址' in w0.kw['html'], '首次启动：标题「流程查看器」，先显示填地址页')
        check(wv.start_kw['private_mode'] is False and wv.start_kw['storage_path'] == str(tmp / 'webview'), 'WebView2 用持久的数据目录（cookie 记住）')
        titles = [m.title for m in w0.kw['menu']]
        flat = [i.title for m in w0.kw['menu'] for i in m.items]
        check(titles == ['查看', '设置', '帮助'] and '刷新' in flat and '运行列表' in flat and '会议页' in flat
              and '在浏览器中打开当前页' in flat and '设置地址…' in flat and '语言 / 言語' in flat, '菜单：刷新、运行列表、会议页、浏览器打开、设置地址、语言、关于')
        api = w0.kw['js_api']
        r = api.save_url('ftp://example.com/')
        check(r == {'ok': False, 'error': va.t('zh', 'err.scheme')}, '设置页填错地址：回中文错误')
        r = api.save_url(base.rstrip('/'))
        check(r['ok'] and w0.url == base + '?lang=zh', '保存地址后打开查看器（带 ?lang=zh）')
        check(len(w0.loaded_js) == 1 and w0.loaded_js[0].startswith('window.__AMV_GUARD_CFG = ')
              and '"base": "/trace/"' in w0.loaded_js[0], '页面加载后注入只读守卫（带 base）')
        check(api.save_url('https://example.com/trace/') == {'ok': False, 'error': ''} and app.cfg['url'] == base,
              '远端页面调 pywebview.api 改地址：不理')
        app.open_meeting()
        check(w0.url == base + 'meeting/?lang=zh' and len(w0.loaded_js) == 2, '菜单「会议页」：打开 meeting/，再注入守卫')
        w0.events.resized.fire(1111, 777)
        w0.events.moved.fire(w0, 30, 40)
        app.set_lang('ja')
        w1 = wv.windows[-1]
        check(w0.destroyed and w1 is not w0 and w1.title == 'フロービューア', '切日语：按新语言新建窗口，旧窗口关掉')
        check(w1.kw['url'] == base + 'meeting/?lang=ja' and (w1.kw['width'], w1.kw['height'], w1.kw['x'], w1.kw['y']) == (1111, 777, 30, 40),
              '新窗口留在同一页（lang=ja），大小位置照旧')
        check([m.title for m in w1.kw['menu']] == ['表示', '設定', 'ヘルプ'], '菜单换成日文')
        saved = json.loads((tmp / 'config.json').read_text(encoding='utf-8'))
        check(saved == {'url': base, 'lang': 'ja', 'width': 1111, 'height': 777, 'x': 30, 'y': 40}, 'config.json：地址、语言、窗口大小位置')
        # 连不上：友好的错误页
        srv.shutdown()
        srv.server_close()
        app.open_runs()
        kind, text = w1.log[-1] if w1.log else ('', '')
        check(kind == 'html' and 'ビューアに接続できません' in text and '再試行' in text, '连不上：显示日文错误页，带「再試行」')
        check(len(w1.loaded_js) == 0, '程序自己的页面不注入守卫')
        app.window.kw['js_api'].retry()
        check(w1.log[-1][0] == 'html', '错误页上点重试：还是连不上就仍显示错误页')
    finally:
        try:
            srv.server_close()
        except Exception:
            pass
        sys.modules.pop('webview.menu', None)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------- B. 页面 ----------------

def jsdom_env():
    env = dict(os.environ)
    paths = [p for p in (env.get('NODE_PATH', ''), str(ROOT / 'tests' / 'e2e' / 'node_modules'), str(ROOT / 'node_modules')) if p]
    env['NODE_PATH'] = os.pathsep.join(paths)
    node = shutil.which('node')
    if not node:
        return None, env
    r = subprocess.run([node, '-e', "require('jsdom')"], env=env, capture_output=True, text=True)
    return (node if r.returncode == 0 else None), env


def run_check(node, env, mode, target):
    r = subprocess.run([node, str(CHECK), mode, str(target), str(GUARD)], env=env, capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        raise AssertionError(f'{mode} 检查脚本出错：{r.stderr[-2000:]}')
    return json.loads(r.stdout.strip().splitlines()[-1])


def gone(st):
    """隐藏且（是控件的话）禁用、打了标记。"""
    return bool(st) and st['marked'] and st['hidden'] and st['disabled'] in (True, None)


def check_requests(o, where):
    f = o['fetch']
    blocked = lambda x: not x['reached'] and ('rejected' in x or x.get('status') == 403)
    check(f['getRuns']['reached'] and f['head']['reached'], f'{where}：GET / HEAD 照常发出')
    check(all(blocked(f[k]) for k in ('postApprove', 'postStart', 'putSubmit', 'deleteRun', 'requestObj')),
          f'{where}：fetch 的 POST / PUT / DELETE（含 Request 对象、小写 post）被拒，没发出去')
    check(f['loginPost']['reached'] and f['loginRelative']['reached'], f'{where}：登录 POST（<base>/login）放行')
    check(all(blocked(f[k]) for k in ('loginOtherPath', 'loginSubPath', 'loginRootPath', 'loginOtherOrigin', 'loginPut')),
          f'{where}：/trace/login2、/trace/api/login、/login、别的站的 /trace/login、PUT login 都不放行')
    check(o['toastZh'] == '只读模式：不能操作', f'{where}：中文提示「只读模式：不能操作」')
    check(o['toastJa'] == '閲覧専用モード：操作できません', f'{where}：日文提示「閲覧専用モード：操作できません」')
    check(o['xhr']['postError'] and o['xhr']['sent'] == ['GET', 'POST'], f'{where}：XHR POST 被拒（触发 error），GET 和登录 POST 照常')
    check(o['beacon']['api'] is False and o['beacon']['sent'] == ['http://127.0.0.1:8765/trace/login'], f'{where}：sendBeacon 只放行登录地址')
    fm = o['form']
    check(fm['postApi']['prevented'] and not fm['postApi']['reachedPage'], f'{where}：POST 表单提交被拦，页面的处理函数收不到')
    check(not fm['getSearch']['prevented'] and not fm['postLogin']['prevented'], f'{where}：GET 表单、登录表单照常提交')
    check(fm['postLogin2']['prevented'] and fm['submitMethodBlocked'], f'{where}：POST 到 /trace/login2 被拦；form.submit() 也被拦')
    reached = [x for x in o['nonGetReached'] if not x.endswith('/trace/login')]
    check(not reached, f'{where}：发出去的非 GET 请求只有登录' + (f'（多了 {reached}）' if reached else ''))


def test_viewer(node, env):
    print('B1 查看器 trace_view.html')
    o = run_check(node, env, 'viewer', ROOT / 'tools' / 'trace_view.html')
    check(not o['errors'], f'页面没有脚本错误 {o["errors"][:3]}')
    check(o['beforeGuard']['newRunVisible'], '前提：开放写接口的页面画出了「新建运行」')
    check(gone(o['newRun']) and not o['newRunClick']['reachedPage'], '「新建运行」被隐藏禁用，点了也到不了页面')
    check(o['startPanel']['marked'] and o['startPanel']['hidden'], '新建运行面板隐藏')
    check(all(s and not s['inAction'] and not s['marked'] for s in o['langButtons']) and len(o['langButtons']) == 2, '页面自己的语言切换不动')
    check(o['badge'] == '只读', '角落有「只读」标记')
    r = o['rerender']
    for k, name in (('approve', '通过'), ('revise', '改了再通过'), ('reject', '打回'), ('exec', '执行'), ('execAs', '换卡执行'),
                    ('resume', '继续'), ('abort', '中止'), ('submit', '提交'), ('pause', '暂停'), ('cfgOpen', '修改运行配置'),
                    ('startGo', '开始运行'), ('hostSubmit', '提交改动'), ('card', '换卡下拉'), ('json', 'JSON 输入框')):
        check(gone(r[k]), f'重画后出现的「{name}」也被隐藏禁用')
    check(r['act']['hidden'] and r['act']['marked'], '「由我来做」整块隐藏')
    check(not r['timer']['inAction'] and not r['timer']['marked'], '计时器 span[data-start] 不受影响')
    check(not r['runPlan']['inAction'] and not r['runConfig']['inAction'] and not r['runPlan']['marked'],
          '分配清单、运行配置本身照常看，只藏按钮')
    check(gone(o['reenabled']), '页面把按钮重新 enable 后又被禁用')
    check(not o['approveClick']['reachedPage'], '点「通过」被拦在捕获阶段')
    check(len(o['selectors']) >= 20, '选择器列表从守卫里可以读出来')
    check_requests(o, '查看器')


def test_login(node, env):
    print('B2 登录页（trace_server.login_page）')
    from tools import trace_server
    tmp = Path(tempfile.mkdtemp(prefix='amv_login_'))
    try:
        page = tmp / 'login.html'
        page.write_bytes(trace_server.login_page('/trace', '/trace/'))
        o = run_check(node, env, 'login', page)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    check(o['formAction'] == 'login' and o['formMethod'] == 'post', '登录表单：POST 到 login（解析出来就是 /trace/login）')
    check(not o['formState']['hidden'] and not o['password']['disabled'] and not o['button']['disabled'], '登录表单、口令框、按钮都照常可用')
    check(not o['submit']['prevented'] and o['submit']['reachedPage'], '提交登录表单放行')
    check(o['submitMethodAllowed'], 'form.submit() 登录也放行')
    check(o['loginFetch']['reached'], 'fetch POST login 放行')
    check(o['noCfg']['prevented'], '没有配置（不知道 base）时连登录也不放行')
    check(o['wrongBase']['prevented'] and o['wrongBaseToast'] == '閲覧専用モード：操作できません', 'base 不对时不放行（日文提示）')


def test_meeting(node, env):
    print('B3 会议页 tools/meeting_web')
    o = run_check(node, env, 'meeting', ROOT / 'tools' / 'meeting_web')
    check(not o['errors'], f'页面没有脚本错误 {o["errors"][:3]}')
    check(o['beforeGuard']['navNewVisible'] and o['beforeGuard']['newMeeting'], '前提：开放写接口的会议页画出了「开会」')
    check(gone(o['navNew']) and gone(o['newMeeting']), '顶栏和列表的「开会」被隐藏')
    check(not o['navList']['hidden'] and not o['langSwitch']['hidden'] and not o['navList']['inAction'], '「会议列表」和语言切换不动')
    rm = o['room']
    check(rm['title'], '进得了会议室（守卫装好之后整页重画）')
    check(gone(rm['formArea']) and gone(rm['speechForm']), '重画后出现的发言区被隐藏')
    check(gone(rm['speechText']) and gone(rm['speechSubmit']) and gone(rm['speechAgree']), '发言框、发送按钮、认可勾选都被禁用')
    check(not rm['minutes']['hidden'], '会议记录照常显示')
    check(rm['speechSubmitEvent']['prevented'] and not rm['speechSubmitEvent']['reachedPage'] and rm['speechReached'] == 0,
          '硬提交发言表单也被拦，没有发出请求')
    check(rm['viewerLinkTarget'] is None, '「在查看器里看」链接去掉 target=_blank，留在本窗口')
    d = o['done']
    check(d['handoff'] and gone(d['handoffArea']) and gone(d['handoff']), '会后「交给流程」被隐藏')
    check(d['decision'] and not d['decision']['inAction'] and not d['decision']['hidden'], '会议结论照常显示')
    st = o['start']
    check(gone(st['form']) and gone(st['submit']) and gone(st['topic']), '开会页：表单、议题框、开会按钮被隐藏禁用')
    check_requests(o, '会议页')


def main():
    for fn in (test_import_without_webview, test_normalize_url, test_url_helpers, test_dirs, test_config, test_geometry,
               test_guard_script, test_pages, test_reachable, test_icon_and_build, test_no_real_address, test_app_with_fake_webview):
        fn()
    node, env = jsdom_env()
    if not node:
        print('SKIP 页面部分：没有 node 或 jsdom（npm ci --prefix tests/e2e，或设 NODE_PATH）')
    else:
        test_viewer(node, env)
        test_login(node, env)
        test_meeting(node, env)
    print(f'通过 {PASSED} 项')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except AssertionError as e:
        print('  ✗', e)
        sys.exit(1)
