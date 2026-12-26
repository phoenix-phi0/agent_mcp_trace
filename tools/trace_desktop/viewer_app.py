"""流程查看器：Windows 桌面程序，打开阿里云上的编排查看器（tools/trace_server.py 的 /trace/）和会议页（/trace/meeting/），只看不操作。

    python viewer_app.py                 # 需要 pywebview（Windows 上用系统自带的 Edge WebView2）
    python viewer_app.py --reset-url     # 启动时重新填地址

数据都在 %APPDATA%\\AgentMcpViewer\\：
    config.json   只存 查看器地址、语言、窗口大小位置（绝不存口令）
    webview\\      WebView2 的用户数据目录（登录 cookie 在这里，删掉就是退出登录）

只读：每个页面加载后注入 readonly_guard.js（拦非 GET 请求、藏操作按钮），这是客户端限制，
真正的只读要靠服务器端（trace_server.py 不加 --write，或以后加只读账号）。

本文件上半部分是纯函数（配置读写、地址校验、文字、错误页），不依赖 pywebview，测试直接 import；
pywebview 只在 main() 里导入。
"""
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

APP_NAME = "AgentMcpViewer"
EXAMPLE_URL = "https://example.com/trace/"
LANGS = ("zh", "ja")
DEFAULT_SIZE = (1280, 860)
MIN_SIZE = (640, 480)
MAX_SIZE = (10000, 10000)
CONFIG_KEYS = ("url", "lang", "width", "height", "x", "y")       # config.json 只认这几个键，别的一律丢掉

TEXT = {
    "zh": {
        "title": "流程查看器",
        "menu.view": "查看",
        "menu.refresh": "刷新",
        "menu.runs": "运行列表",
        "menu.meeting": "会议页",
        "menu.browser": "在浏览器中打开当前页",
        "menu.settings": "设置",
        "menu.url": "设置地址…",
        "menu.lang": "语言 / 言語",
        "menu.zh": "中文",
        "menu.ja": "日本語",
        "menu.help": "帮助",
        "menu.about": "关于",
        "about.title": "关于 流程查看器",
        "about.body": ("流程查看器：只读查看编排流程和会议。\n"
                       "只读是程序在页面上做的限制（拦写请求、藏操作按钮），不能挡住有意绕过；"
                       "真正的只读要服务器端设置。\n"
                       "数据目录：{dir}\n删除其中的 webview 文件夹即可清除登录。"),
        "setup.title": "设置查看器地址",
        "setup.lead": "填写编排查看器的地址（服务器上 trace_server 的 /trace/ 页面）。",
        "setup.example": "例如：" + EXAMPLE_URL,
        "setup.note": "地址里不要带访问口令；打开后在查看器自己的登录页登录一次，之后会记住。程序不保存口令。",
        "setup.save": "保存并打开",
        "setup.cancel": "取消",
        "err.empty": "请填写地址",
        "err.scheme": "地址要以 http:// 或 https:// 开头",
        "err.host": "地址里没有主机名",
        "err.userinfo": "地址里不能带用户名或密码",
        "err.token": "地址里看起来带了访问口令。请去掉口令那一段，打开后在登录页登录",
        "err.bad": "地址格式不对",
        "conn.title": "连不上查看器",
        "conn.lead": "打不开 {url}",
        "conn.hint": "请检查网络、地址是否正确、服务器是否在运行。",
        "conn.detail": "详细信息：{detail}",
        "conn.retry": "重试",
        "conn.settings": "设置地址",
        "conn.checking": "正在连接…",
        "lang.restartNote": "菜单文字会在下次启动时换成所选语言。",
    },
    "ja": {
        "title": "フロービューア",
        "menu.view": "表示",
        "menu.refresh": "再読み込み",
        "menu.runs": "実行一覧",
        "menu.meeting": "会議ページ",
        "menu.browser": "現在のページをブラウザで開く",
        "menu.settings": "設定",
        "menu.url": "アドレスを設定…",
        "menu.lang": "语言 / 言語",
        "menu.zh": "中文",
        "menu.ja": "日本語",
        "menu.help": "ヘルプ",
        "menu.about": "このアプリについて",
        "about.title": "フロービューアについて",
        "about.body": ("フロービューア：オーケストレーションの流れと会議を閲覧専用で表示します。\n"
                       "閲覧専用はアプリがページ上で行う制限（書き込み要求の遮断、操作ボタンの非表示）で、"
                       "意図的な回避は防げません。本当の閲覧専用はサーバー側で設定してください。\n"
                       "データフォルダ：{dir}\nその中の webview フォルダを削除するとログイン情報が消えます。"),
        "setup.title": "ビューアのアドレス設定",
        "setup.lead": "オーケストレーション・ビューアのアドレス（サーバーの trace_server の /trace/ ページ）を入力してください。",
        "setup.example": "例：" + EXAMPLE_URL,
        "setup.note": "アドレスにアクセス用パスワードを含めないでください。開いた後、ビューアのログインページで一度ログインすれば記憶されます。アプリはパスワードを保存しません。",
        "setup.save": "保存して開く",
        "setup.cancel": "キャンセル",
        "err.empty": "アドレスを入力してください",
        "err.scheme": "アドレスは http:// または https:// で始めてください",
        "err.host": "アドレスにホスト名がありません",
        "err.userinfo": "アドレスにユーザー名やパスワードを含めないでください",
        "err.token": "アドレスにアクセス用パスワードが含まれているようです。その部分を外し、ログインページでログインしてください",
        "err.bad": "アドレスの形式が正しくありません",
        "conn.title": "ビューアに接続できません",
        "conn.lead": "{url} を開けません",
        "conn.hint": "ネットワーク、アドレス、サーバーが動いているかを確認してください。",
        "conn.detail": "詳細：{detail}",
        "conn.retry": "再試行",
        "conn.settings": "アドレスを設定",
        "conn.checking": "接続中…",
        "lang.restartNote": "メニューの文字は次回起動時に選んだ言語になります。",
    },
}


def t(lang, key, **kw):
    lang = lang if lang in LANGS else "zh"
    s = TEXT[lang].get(key) or TEXT["zh"][key]
    return s.format(**kw) if kw else s


# ---- 数据目录 ----

def app_dir(env=None, platform=None, home=None):
    """%APPDATA%\\AgentMcpViewer；非 Windows（开发、测试）用 ~/.config/AgentMcpViewer。"""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if platform.startswith("win"):
        base = env.get("APPDATA") or str(Path(home or Path.home()) / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    base = env.get("XDG_CONFIG_HOME") or str(Path(home or Path.home()) / ".config")
    return Path(base) / APP_NAME


def config_path(env=None, platform=None, home=None):
    return app_dir(env, platform, home) / "config.json"


def webview_dir(env=None, platform=None, home=None):
    return app_dir(env, platform, home) / "webview"


# ---- 地址 ----

class UrlError(ValueError):
    """地址不合格；code 是 TEXT 里 err.* 的后半段。"""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


_TOKENISH = re.compile(r"[A-Za-z0-9_-]{16,}")
_TAIL_PAGES = ("index.html", "meeting", "login", "logout")


def _looks_like_token(seg):
    return bool(_TOKENISH.fullmatch(seg)) and any(c.isdigit() for c in seg) and any(c.isalpha() for c in seg)


def normalize_url(raw):
    """查看器地址：必须 http/https、有主机名、不带用户名密码；去掉查询串和 #；
    贴的是会议页、登录页地址时退回查看器根；规范成以 / 结尾。地址里像带了口令（老地址 /<口令>/）就拒绝，
    免得口令被写进 config.json。不合格抛 UrlError。"""
    s = (raw or "").strip()
    if not s:
        raise UrlError("empty")
    if any(c in s for c in "\r\n\t ") or "\\" in s:
        raise UrlError("bad")
    try:
        parts = urlsplit(s)
        port = parts.port          # 端口不是数字时这里抛 ValueError
    except ValueError:
        raise UrlError("bad")
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UrlError("scheme")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UrlError("userinfo")
    host = (parts.hostname or "").lower()
    if not host:
        raise UrlError("host")
    netloc = ("[" + host + "]" if ":" in host else host) + (f":{port}" if port is not None else "")
    segs = [x for x in parts.path.split("/") if x]
    if any(x in (".", "..") for x in segs):
        raise UrlError("bad")
    while segs and segs[-1] in _TAIL_PAGES:
        segs.pop()
    if any(_looks_like_token(x) for x in segs):
        raise UrlError("token")
    path = "/" + "/".join(segs) + ("/" if segs else "")
    return urlunsplit((scheme, netloc, path, "", ""))


def runs_url(base):
    return base


def meeting_url(base):
    return base + "meeting/"


def login_path(base):
    """登录页路径（trace_server.py：<base>/login，POST 验口令）。只读守卫只放行这一个路径的 POST。"""
    return urlsplit(base).path + "login"


def origin_of(url):
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def with_lang(url, lang):
    """地址加上 ?lang=zh|ja（查看器和会议页认，并写进 localStorage ui_lang）；已有的 lang 换掉。"""
    p = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != "lang"]
    if lang in LANGS:
        q.append(("lang", lang))
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))


def same_site(url, base):
    """url 是不是在查看器下（同源且路径在 base 下）。"""
    if not url or not base:
        return False
    try:
        u, b = urlsplit(url), urlsplit(base)
    except ValueError:
        return False
    return (u.scheme, u.netloc.lower()) == (b.scheme, b.netloc.lower()) and (u.path + "/").startswith(b.path)


# ---- 配置 ----

def _int_or_none(v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = int(v)
    return v if lo <= v <= hi else None


def clean_config(raw):
    """只留认识的键、类型和范围都对的值；别的（包括口令之类）一律丢掉。"""
    raw = raw if isinstance(raw, dict) else {}
    out = {"url": None, "lang": "zh", "width": DEFAULT_SIZE[0], "height": DEFAULT_SIZE[1], "x": None, "y": None}
    if isinstance(raw.get("url"), str):
        try:
            out["url"] = normalize_url(raw["url"])
        except UrlError:
            out["url"] = None
    if raw.get("lang") in LANGS:
        out["lang"] = raw["lang"]
    w = _int_or_none(raw.get("width"), MIN_SIZE[0], MAX_SIZE[0])
    h = _int_or_none(raw.get("height"), MIN_SIZE[1], MAX_SIZE[1])
    if w and h:
        out["width"], out["height"] = w, h
    x = _int_or_none(raw.get("x"), -20000, 20000)
    y = _int_or_none(raw.get("y"), -20000, 20000)
    if x is not None and y is not None:
        out["x"], out["y"] = x, y
    return out


def load_config(path):
    """读不到、坏了都回默认值，不抛错。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    return clean_config(raw)


def save_config(path, cfg):
    """先 clean 再写（原子替换）；返回实际写下的内容。"""
    data = clean_config(cfg)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({k: data[k] for k in CONFIG_KEYS}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return data


def fit_geometry(cfg, screens=None):
    """窗口大小位置：位置不在任何屏幕里（拔了副屏）就不用，让系统摆。screens：[(x, y, w, h), …]，None 表示不检查。"""
    w, h, x, y = cfg["width"], cfg["height"], cfg["x"], cfg["y"]
    if x is not None and screens:
        cx, cy = x + min(w, 200) // 2, y + 10            # 标题栏左边一点要在某个屏幕里，才拖得动
        if not any(sx <= cx < sx + sw and sy <= cy < sy + sh for sx, sy, sw, sh in screens):
            x = y = None
    return w, h, x, y


# ---- 只读守卫 ----

def resource_dir():
    """打包后（PyInstaller）资源在 sys._MEIPASS；源码运行时就是本文件所在目录。"""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def guard_config(base, lang):
    return {"origin": origin_of(base), "base": urlsplit(base).path, "lang": lang if lang in LANGS else "zh"}


def guard_script(base, lang, source=None):
    """注入页面的整段脚本：先设 window.__AMV_GUARD_CFG，再是 readonly_guard.js。"""
    if source is None:
        source = (resource_dir() / "readonly_guard.js").read_text(encoding="utf-8")
    cfg = json.dumps(guard_config(base, lang), ensure_ascii=True).replace("</", "<\\/")
    return f"window.__AMV_GUARD_CFG = {cfg};\n{source}"


# ---- 程序自己的页面（首次填地址、连不上）----

_PAGE_CSS = """body{font:15px/1.7 system-ui,"Microsoft YaHei","Yu Gothic UI",sans-serif;background:#f6f6f4;color:#222;
margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center}
.box{background:#fff;border:1px solid #ddd;border-radius:10px;padding:26px 28px;width:min(560px,90vw);box-shadow:0 2px 10px #0001}
h1{font-size:19px;margin:0 0 10px}p{margin:6px 0}.hint{color:#666;font-size:13px}
.err{color:#b3261e;font-size:13px;min-height:1.4em}code,.mono{font-family:Consolas,monospace;word-break:break-all}
input{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #bbb;border-radius:6px;font-size:15px;margin:8px 0 2px}
.row{margin-top:16px;display:flex;gap:10px}
button{padding:8px 18px;border:1px solid #2d5be3;border-radius:6px;background:#fff;color:#2d5be3;font-size:15px;cursor:pointer}
button.primary{background:#2d5be3;color:#fff}"""


def _page(lang, title, body, script):
    return (f'<!doctype html><html lang="{"ja" if lang == "ja" else "zh-CN"}"><head><meta charset="utf-8">'
            f"<title>{html.escape(title)}</title><style>{_PAGE_CSS}</style></head>"
            f'<body><div class="box">{body}</div><script>window.__AMV_INTERNAL=true;{script}</script></body></html>')


def setup_page(lang, current=None, error=None, can_cancel=False):
    """填地址的页面。按钮调 window.pywebview.api.save_url(地址) → {ok, error}。"""
    body = (f"<h1>{html.escape(t(lang, 'setup.title'))}</h1>"
            f"<p>{html.escape(t(lang, 'setup.lead'))}</p>"
            f'<input id="url" type="url" spellcheck="false" autocomplete="off" placeholder="{html.escape(EXAMPLE_URL)}"'
            f' value="{html.escape(current or "")}">'
            f'<p class="hint">{html.escape(t(lang, "setup.example"))}</p>'
            f'<p class="err" id="err" role="alert">{html.escape(error or "")}</p>'
            f'<p class="hint">{html.escape(t(lang, "setup.note"))}</p>'
            f'<div class="row"><button class="primary" id="save">{html.escape(t(lang, "setup.save"))}</button>'
            + (f'<button id="cancel">{html.escape(t(lang, "setup.cancel"))}</button>' if can_cancel else "")
            + "</div>")
    script = ("function api(){return window.pywebview&&window.pywebview.api;}"
              "function save(){var a=api();if(!a)return;document.getElementById('save').disabled=true;"
              "a.save_url(document.getElementById('url').value).then(function(r){"
              "if(!r||!r.ok){document.getElementById('err').textContent=(r&&r.error)||'';"
              "document.getElementById('save').disabled=false;}});}"
              "document.getElementById('save').onclick=save;"
              "document.getElementById('url').addEventListener('keydown',function(e){if(e.key==='Enter')save();});"
              "var c=document.getElementById('cancel');if(c)c.onclick=function(){var a=api();if(a)a.cancel_settings();};"
              "document.getElementById('url').focus();")
    return _page(lang, t(lang, "setup.title"), body, script)


def error_page(lang, url, detail=""):
    """连不上时的页面（中 / 日），带「重试」「设置地址」。detail 只放连接错误的说明，不含口令。"""
    body = (f"<h1>{html.escape(t(lang, 'conn.title'))}</h1>"
            f"<p>{t(lang, 'conn.lead', url='<span class=mono>' + html.escape(url or '') + '</span>')}</p>"
            f"<p>{html.escape(t(lang, 'conn.hint'))}</p>"
            + (f'<p class="hint">{html.escape(t(lang, "conn.detail", detail=detail))}</p>' if detail else "")
            + f'<p class="hint" id="state"></p>'
            f'<div class="row"><button class="primary" id="retry">{html.escape(t(lang, "conn.retry"))}</button>'
            f'<button id="settings">{html.escape(t(lang, "conn.settings"))}</button></div>')
    script = ("function api(){return window.pywebview&&window.pywebview.api;}"
              f"document.getElementById('retry').onclick=function(){{var a=api();if(!a)return;"
              f"document.getElementById('state').textContent={json.dumps(t(lang, 'conn.checking'))};a.retry();}};"
              "document.getElementById('settings').onclick=function(){var a=api();if(a)a.open_settings();};")
    return _page(lang, t(lang, "conn.title"), body, script)


def check_reachable(url, timeout=8.0):
    """连得上就算（任何 HTTP 状态码都算，包括 302 跳登录、401）；连不上回 (False, 原因)。不带 cookie、不跟跳转。"""
    import socket
    import ssl
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "AgentMcpViewer"})
    try:
        with opener.open(req, timeout=timeout) as r:
            r.read(1)
        return True, ""
    except urllib.error.HTTPError:
        return True, ""
    except urllib.error.URLError as e:
        return False, str(e.reason)
    except (socket.timeout, TimeoutError):
        return False, "timeout"
    except (OSError, ValueError) as e:
        return False, str(e)


def about_text(lang, data_dir):
    return t(lang, "about.body", dir=str(data_dir))


# ---- 程序（需要 pywebview）----

class Api:
    """程序自己的页面（填地址、连不上）调用的接口：window.pywebview.api.*。不收、不碰口令。"""
    def __init__(self, app):
        self._app = app

    # 远端页面也拿得到 window.pywebview.api：只在程序自己的页面上才响应
    def save_url(self, value):
        if not self._app.on_internal_page():
            return {"ok": False, "error": ""}
        return self._app.save_url(value)

    def cancel_settings(self):
        if self._app.on_internal_page():
            self._app.cancel_settings()

    def retry(self):
        if self._app.on_internal_page():
            self._app.retry()

    def open_settings(self):
        if self._app.on_internal_page():
            self._app.show_settings()


class App:
    def __init__(self, webview, cfg_path, data_dir, reset_url=False):
        self.webview = webview
        self.cfg_path = cfg_path
        self.data_dir = data_dir
        self.cfg = load_config(cfg_path)
        if reset_url:
            self.cfg["url"] = None
        self.window = None
        self.target = None              # 上一次要打开的地址（重试用）
        self.guard_src = (resource_dir() / "readonly_guard.js").read_text(encoding="utf-8")
        import inspect
        self.window_menu = "menu" in inspect.signature(webview.create_window).parameters

    @property
    def lang(self):
        return self.cfg["lang"]

    def save(self):
        try:
            self.cfg = save_config(self.cfg_path, self.cfg)
        except OSError:
            pass

    # 菜单
    def build_menu(self):
        from webview.menu import Menu, MenuAction, MenuSeparator
        L = self.lang
        return [
            Menu(t(L, "menu.view"), [
                MenuAction(t(L, "menu.refresh"), self.refresh),
                MenuAction(t(L, "menu.runs"), self.open_runs),
                MenuAction(t(L, "menu.meeting"), self.open_meeting),
                MenuSeparator(),
                MenuAction(t(L, "menu.browser"), self.open_in_browser),
            ]),
            Menu(t(L, "menu.settings"), [
                MenuAction(t(L, "menu.url"), self.show_settings),
                Menu(t(L, "menu.lang"), [
                    MenuAction(t(L, "menu.zh"), lambda: self.set_lang("zh")),
                    MenuAction(t(L, "menu.ja"), lambda: self.set_lang("ja")),
                ]),
            ]),
            Menu(t(L, "menu.help"), [MenuAction(t(L, "menu.about"), self.about)]),
        ]

    def create_window(self, url=None, html_text=None):
        w, h, x, y = fit_geometry(self.cfg, self._screens())
        kw = dict(width=w, height=h, min_size=MIN_SIZE, js_api=Api(self), text_select=True)
        if x is not None:
            kw.update(x=x, y=y)
        if self.window_menu:
            kw["menu"] = self.build_menu()
        if html_text is not None:
            kw["html"] = html_text
        else:
            kw["url"] = url
        win = self.webview.create_window(t(self.lang, "title"), **kw)
        def loaded(*a):
            self.on_loaded(win)
        win.events.loaded += loaded
        win.events.resized += self.on_resized
        win.events.moved += self.on_moved
        win.events.closing += self.on_closing
        return win

    def _screens(self):
        try:
            return [(s.x, s.y, s.width, s.height) for s in self.webview.screens]
        except Exception:
            return None

    # 窗口事件
    # 不同版本的 pywebview 可能把窗口对象作为第一个参数传进来：只取里面的整数
    @staticmethod
    def _two_ints(a):
        n = [x for x in a if isinstance(x, int) and not isinstance(x, bool)]
        return (n[0], n[1]) if len(n) >= 2 else None

    def on_resized(self, *a):
        v = self._two_ints(a)
        if v:
            self.cfg["width"], self.cfg["height"] = v

    def on_moved(self, *a):
        v = self._two_ints(a)
        if v:
            self.cfg["x"], self.cfg["y"] = v

    def on_closing(self, *a):
        self.save()

    def on_loaded(self, win):
        try:
            url = win.get_current_url() or ""
        except Exception:
            url = ""
        if not url.startswith(("http://", "https://")):
            return                                  # 程序自己的页面
        base = self.cfg["url"] or url
        try:
            win.evaluate_js(guard_script(base, self.lang, self.guard_src))
        except Exception:
            pass

    # 导航
    def go(self, url):
        """先试连一下：连不上显示友好的错误页，而不是白屏。"""
        self.target = url
        ok, detail = check_reachable(url)
        if ok:
            self.window.load_url(url)
        else:
            self.window.load_html(error_page(self.lang, url, detail))

    def open_runs(self):
        if self.cfg["url"]:
            self.go(with_lang(runs_url(self.cfg["url"]), self.lang))
        else:
            self.show_settings()

    def open_meeting(self):
        if self.cfg["url"]:
            self.go(with_lang(meeting_url(self.cfg["url"]), self.lang))
        else:
            self.show_settings()

    def on_internal_page(self):
        try:
            url = self.window.get_current_url() or ""
        except Exception:
            url = ""
        return not url.startswith(("http://", "https://"))

    def current_site_url(self):
        try:
            url = self.window.get_current_url()
        except Exception:
            url = None
        return url if same_site(url, self.cfg["url"]) else None

    def refresh(self):
        url = self.current_site_url()
        if url:
            ok, detail = check_reachable(url)
            if ok:
                self.window.evaluate_js("location.reload()")
            else:
                self.target = url
                self.window.load_html(error_page(self.lang, url, detail))
        elif self.target:
            self.go(self.target)
        else:
            self.open_runs()

    def retry(self):
        if self.target:
            self.go(self.target)
        else:
            self.open_runs()

    def open_in_browser(self):
        import webbrowser
        url = self.current_site_url() or self.cfg["url"]
        if url:
            webbrowser.open(url)

    def show_settings(self):
        self._back = self.current_site_url()
        self.window.load_html(setup_page(self.lang, self.cfg["url"], can_cancel=bool(self.cfg["url"])))

    def cancel_settings(self):
        back = getattr(self, "_back", None) or (self.cfg["url"] and with_lang(self.cfg["url"], self.lang))
        if back:
            self.go(back)

    def save_url(self, value):
        try:
            url = normalize_url(value)
        except UrlError as e:
            return {"ok": False, "error": t(self.lang, "err." + e.code)}
        self.cfg["url"] = url
        self.save()
        self.go(with_lang(url, self.lang))
        return {"ok": True, "url": url}

    def set_lang(self, lang):
        if lang not in LANGS:
            return
        self.cfg["lang"] = lang
        self.save()
        url = self.current_site_url()
        if self.window_menu:
            # 菜单是建窗口时定的：换语言就新建一个同样大小位置的窗口，旧的关掉（cookie 在同一个数据目录，不用重登）
            old = self.window
            target = with_lang(url, lang) if url else None
            if target:
                self.window = self.create_window(url=target)
            elif self.cfg["url"]:
                self.window = self.create_window(url=with_lang(self.cfg["url"], lang))
            else:
                self.window = self.create_window(html_text=setup_page(lang))
            old.destroy()
            return
        try:
            self.window.set_title(t(lang, "title"))
        except Exception:
            pass
        if url:
            self.window.evaluate_js(f"try{{localStorage.setItem('ui_lang',{json.dumps(lang)})}}catch(e){{}}")
            self.go(with_lang(url, lang))
        else:
            self.window.load_html(setup_page(lang, self.cfg["url"], can_cancel=bool(self.cfg["url"])))

    def about(self):
        try:
            self.window.create_confirmation_dialog(t(self.lang, "about.title"), about_text(self.lang, self.data_dir))
        except Exception:
            pass

    def start(self):
        if self.cfg["url"]:
            start_url = with_lang(self.cfg["url"], self.lang)
            ok, detail = check_reachable(start_url)
            self.target = start_url
            self.window = (self.create_window(url=start_url) if ok
                           else self.create_window(html_text=error_page(self.lang, start_url, detail)))
        else:
            self.window = self.create_window(html_text=setup_page(self.lang))
        storage = webview_dir_from(self.data_dir)
        storage.mkdir(parents=True, exist_ok=True)
        kw = dict(private_mode=False, storage_path=str(storage))
        if not self.window_menu:
            kw["menu"] = self.build_menu()
        self.webview.start(**kw)
        self.save()


def webview_dir_from(data_dir):
    return Path(data_dir) / "webview"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    import webview                              # 只有真运行时才要 pywebview
    try:
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview.settings["ALLOW_DOWNLOADS"] = False
    except Exception:
        pass
    data = app_dir()
    data.mkdir(parents=True, exist_ok=True)
    App(webview, data / "config.json", data, reset_url="--reset-url" in argv).start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
