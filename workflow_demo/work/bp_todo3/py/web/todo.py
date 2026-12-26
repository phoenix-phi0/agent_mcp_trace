"""待办列表页。增删改查一律经进程内调用已注册的 JSON 接口，不直接查库。"""
from pathlib import Path
from urllib.parse import urlencode

from flask import Blueprint, current_app, redirect, render_template, request, url_for

_TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
# 现有防护用到的请求头：Cookie 认会话，Origin/Referer 过写请求的 CSRF 守卫。
_FORWARDED_HEADERS = ("Cookie", "Origin", "Referer")

bp = Blueprint("todo_web", __name__, template_folder=str(_TEMPLATES))


def call_api(path, method="GET", json=None):
    """以当前请求的身份进程内调用 JSON 接口，返回 (状态码, JSON)。须在请求中调用。"""
    app = current_app._get_current_object()
    base_url = request.host_url
    headers = {name: request.headers[name] for name in _FORWARDED_HEADERS if name in request.headers}
    # 新的应用上下文隔离 g 和数据库连接。
    with app.app_context():
        with app.test_request_context(path, method=method, json=json, base_url=base_url, headers=headers):
            response = app.full_dispatch_request()
            return response.status_code, response.get_json(silent=True)


def render_list_page(done=(), status=200, error=None):
    """渲染列表页；done 是原样交给接口的 done 参数值。

    未登录一律 302 /login。接口报错时页面显示其消息并沿用其状态码，
    此时改列全部待办（全部也读不到就只显示错误）。
    """
    query = urlencode([("done", value) for value in done])
    code, data = call_api("/api/todo" + ("?" + query if query else ""))
    if code == 401:
        return redirect("/login")
    if code != 200:
        status, error = code, _error_message(data)
        code, data = call_api("/api/todo")
    items = data if code == 200 else None
    return render_template("todo_web/list.html", items=items, error=error), status


def _error_message(data):
    try:
        return data["error"]["message"]
    except (KeyError, TypeError):
        return "请求失败"


@bp.get("/")
def list_page():
    return render_list_page(request.args.getlist("done"))


def _action_result(code, data):
    """写接口结果 → 页面响应：2xx 回列表页，401 转登录，其余带错误渲染列表页。"""
    if 200 <= code < 300:
        return redirect(url_for("todo_web.list_page"))
    if code == 401:
        return redirect("/login")
    return render_list_page(status=code, error=_error_message(data))


def _form_title():
    return request.form.get("title", "").strip()


@bp.post("/todo")
def create_form():
    # 先用只读接口判登录：未登录优先于标题校验。
    code, data = call_api("/api/todo")
    if code != 200:
        return _action_result(code, data)
    title = _form_title()
    if not title:
        return render_list_page(status=400, error="标题不能为空")
    return _action_result(*call_api("/api/todo", method="POST", json={"title": title, "done": False}))


@bp.post("/todo/<int:key>/title")
def title_form(key):
    path = "/api/todo/%d" % key
    # 顺序：未登录 → 不存在/他人 → 标题校验。
    code, data = call_api(path)
    if code != 200:
        return _action_result(code, data)
    title = _form_title()
    if not title:
        return render_list_page(status=400, error="标题不能为空")
    # PUT 支持部分更新（生成层 validate(partial=True)），只发 title，done 不受影响。
    return _action_result(*call_api(path, method="PUT", json={"title": title}))


@bp.post("/todo/<int:key>/done")
def done_form(key):
    path = "/api/todo/%d" % key
    # 顺序：未登录 → 不存在/他人 → done 校验。
    code, data = call_api(path)
    if code != 200:
        return _action_result(code, data)
    values = request.form.getlist("done")
    if values not in (["0"], ["1"]):
        return render_list_page(status=400, error="done 只能是 0 或 1")
    # 部分更新，只发 done，标题不受影响。
    return _action_result(*call_api(path, method="PUT", json={"done": values == ["1"]}))


@bp.post("/todo/<int:key>/delete")
def delete_form(key):
    # 接口自身按 未登录 → 不存在/他人 报错，无需先读。
    return _action_result(*call_api("/api/todo/%d" % key, method="DELETE"))


def install_todo_web(app) -> None:
    """在实体路由安装之后调用一次。"""
    app.register_blueprint(bp)
