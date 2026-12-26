import re

import pytest
from flask import g

ORIGIN = {"Origin": "http://localhost"}
PASSWORD = "password-123"


def _app(tmp_path):
    from py.app import create_app
    return create_app(tmp_path / "web.db")


def _form_login(client, name):
    """经网页表单注册并登录，跟随跳转，返回登录后落地的响应。"""
    form = {"username": name, "password": PASSWORD}
    client.post("/register", data=form, headers=ORIGIN)
    return client.post("/login", data=form, headers=ORIGIN, follow_redirects=True)


def _add(client, title, done=False):
    response = client.post("/api/todo", json={"title": title, "done": done}, headers=ORIGIN)
    assert response.status_code == 201
    return response.get_json()["id"]


@pytest.fixture
def app(tmp_path):
    return _app(tmp_path)


@pytest.fixture
def alice(app):
    client = app.test_client()
    _form_login(client, "alice")
    return client


def test_form_login_lands_on_list_page(app):
    response = _form_login(app.test_client(), "alice")
    assert response.status_code == 200
    assert response.request.path == "/"
    assert response.mimetype == "text/html"
    assert 'action="/todo"' in response.text
    assert 'name="title"' in response.text


@pytest.mark.parametrize("query, shown, hidden", [
    ("", ["open-item", "closed-item"], []),
    ("?done=0", ["open-item"], ["closed-item"]),
    ("?done=1", ["closed-item"], ["open-item"]),
])
def test_filtered_content(alice, query, shown, hidden):
    _add(alice, "open-item")
    _add(alice, "closed-item", done=True)
    response = alice.get("/" + query)
    assert response.status_code == 200
    for title in shown:
        assert title in response.text
    for title in hidden:
        assert title not in response.text


def test_links_and_item_forms(alice):
    open_id = _add(alice, "open-item")
    closed_id = _add(alice, "closed-item", done=True)
    html = alice.get("/").text
    for href in ('href="/"', 'href="/?done=0"', 'href="/?done=1"'):
        assert href in html
    for key, target in ((open_id, "1"), (closed_id, "0")):
        for action in ("title", "done", "delete"):
            assert 'method="post" action="/todo/%d/%s"' % (key, action) in html
        form = re.search(r'action="/todo/%d/done">(.*?)</form>' % key, html, re.S).group(1)
        assert 'name="done" value="%s"' % target in form


@pytest.mark.parametrize("query", ["?done=2", "?done=", "?done=true", "?done=0&done=1"])
def test_invalid_done_is_400_with_message(alice, query):
    response = alice.get("/" + query)
    assert response.status_code == 400
    assert response.mimetype == "text/html"
    assert 'class="error"' in response.text


@pytest.mark.parametrize("query", ["", "?done=0", "?done=2"])
def test_anonymous_redirects_to_login(client, query):
    response = client.get("/" + query)
    assert response.status_code == 302
    assert response.headers["Location"] == "/login"


def test_title_is_escaped(alice):
    _add(alice, "<script>alert(1)</script>")
    html = alice.get("/").text
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_logout_form(alice):
    assert 'method="post" action="/logout"' in alice.get("/").text
    assert alice.post("/logout", headers=ORIGIN).status_code == 302
    assert alice.get("/").status_code == 302


def test_other_user_sees_nothing(app, alice):
    _add(alice, "alice-secret")
    bob = app.test_client()
    _form_login(bob, "bob")
    for query in ("", "?done=0", "?done=1"):
        response = bob.get("/" + query)
        assert response.status_code == 200
        assert "alice-secret" not in response.text
    assert "alice-secret" in alice.get("/").text


def _items(client):
    return client.get("/api/todo").get_json()


def _post(client, path, data):
    return client.post(path, data=data, headers=ORIGIN)


def _assert_error_page(response, status):
    assert response.status_code == status
    assert response.mimetype == "text/html"
    assert 'class="error"' in response.text
    assert 'action="/todo"' in response.text


def test_create_strips_title_and_redirects_to_list(alice):
    response = _post(alice, "/todo", {"title": "  buy milk \u3000"})
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert [(i["title"], i["done"]) for i in _items(alice)] == [("buy milk", False)]
    assert "<span>buy milk</span>" in alice.get("/").text


@pytest.mark.parametrize("done", [False, True])
def test_retitle_keeps_done(alice, done):
    key = _add(alice, "old-name", done=done)
    before = _items(alice)[0]
    response = _post(alice, "/todo/%d/title" % key, {"title": "  new-name  "})
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert _items(alice) == [{**before, "title": "new-name"}]
    html = alice.get("/").text
    assert "<span>new-name</span>" in html
    assert "old-name" not in html


BAD_FORMS = [{}, {"title": ""}, {"title": " \t\u3000 "}]


@pytest.mark.parametrize("form", BAD_FORMS)
def test_create_blank_title_is_400_without_write(alice, form):
    _add(alice, "keep-me")
    before = _items(alice)
    response = _post(alice, "/todo", form)
    _assert_error_page(response, 400)
    assert "keep-me" in response.text
    assert _items(alice) == before


@pytest.mark.parametrize("form", BAD_FORMS)
def test_retitle_blank_title_is_400_without_write(alice, form):
    key = _add(alice, "keep-me", done=True)
    before = _items(alice)
    response = _post(alice, "/todo/%d/title" % key, form)
    _assert_error_page(response, 400)
    assert "keep-me" in response.text
    assert _items(alice) == before


@pytest.mark.parametrize("form", [{"title": "hijack"}, {"title": "  "}, {}])
def test_anonymous_create_redirects_without_write(app, alice, form):
    _add(alice, "keep-me")
    before = _items(alice)
    response = _post(app.test_client(), "/todo", form)
    assert response.status_code == 302
    assert response.headers["Location"] == "/login"
    assert _items(alice) == before


@pytest.mark.parametrize("form", [{"title": "hijack"}, {"title": "  "}, {}])
def test_anonymous_retitle_redirects_without_write(app, alice, form):
    key = _add(alice, "keep-me")
    before = _items(alice)
    for target in (key, 999999):
        response = _post(app.test_client(), "/todo/%d/title" % target, form)
        assert response.status_code == 302
        assert response.headers["Location"] == "/login"
    assert _items(alice) == before


@pytest.mark.parametrize("form", [{"title": "hijack"}, {"title": "  "}, {}])
def test_retitle_foreign_or_missing_key_is_404_without_write(app, alice, form):
    key = _add(alice, "alice-secret")
    before = _items(alice)
    bob = app.test_client()
    _form_login(bob, "bob")
    for target in (key, 999999):
        response = _post(bob, "/todo/%d/title" % target, form)
        _assert_error_page(response, 404)
        assert "alice-secret" not in response.text
    assert _items(alice) == before
    assert _items(bob) == []


@pytest.mark.parametrize("path", ["/todo", "/todo/{key}/title"])
def test_form_actions_keep_csrf_guard(alice, path):
    key = _add(alice, "keep-me")
    before = _items(alice)
    response = alice.post(path.format(key=key), data={"title": "forged"},
                          headers={"Origin": "http://evil.example"})
    assert response.status_code == 403
    assert _items(alice) == before


@pytest.mark.parametrize("path", ["/todo", "/todo/{key}/title"])
def test_other_api_4xx_renders_list_page_with_same_status(app, alice, path):
    """接口返回其他 4xx（这里让写接口返回 409）：同状态码渲染列表页并显示其消息。"""
    key = _add(alice, "keep-me")
    before = _items(alice)

    def conflict(**kwargs):
        return {"error": {"code": "TODO_EXISTS", "message": "api-conflict"}}, 409

    for op in ("create", "update"):
        app.view_functions["pybase_todo_" + op] = conflict
    response = _post(alice, path.format(key=key), {"title": "new-name"})
    _assert_error_page(response, 409)
    assert "api-conflict" in response.text
    assert "keep-me" in response.text
    assert _items(alice) == before


def test_call_api_forwards_session_and_origin_for_writes(app, alice):
    """后续表单动作复用的进程内调用：写请求须过 CSRF 守卫，且不污染外层 g。"""
    from py.web.todo import call_api

    cookie = "auth_token=" + alice.get_cookie("auth_token").value
    with app.test_request_context("/todo", method="POST", base_url="http://localhost/",
                                  headers={"Cookie": cookie, **ORIGIN}):
        g.marker = "outer"
        status, body = call_api("/api/todo", method="POST", json={"title": "via-call", "done": False})
        assert g.marker == "outer"
    assert status == 201
    assert body["title"] == "via-call"
    assert "via-call" in alice.get("/").text


def _row(client, key):
    """列表页里某条待办的 <li> 片段。"""
    html = client.get("/").text
    for row in re.findall(r"<li>(.*?)</li>", html, re.S):
        if 'action="/todo/%d/delete"' % key in row:
            return row
    return None


def _assert_to_list(response):
    assert response.status_code == 302
    assert response.headers["Location"] == "/"


def test_full_flow_add_retitle_done_undone_delete(alice):
    _assert_to_list(_post(alice, "/todo", {"title": "first-name"}))
    key = _items(alice)[0]["id"]
    row = _row(alice, key)
    assert "<span>first-name</span>" in row and "<span>未完成</span>" in row

    _assert_to_list(_post(alice, "/todo/%d/title" % key, {"title": "second-name"}))
    row = _row(alice, key)
    assert "<span>second-name</span>" in row and "<span>未完成</span>" in row
    assert "first-name" not in alice.get("/").text
    before = _items(alice)[0]

    _assert_to_list(_post(alice, "/todo/%d/done" % key, {"done": "1"}))
    assert _items(alice) == [{**before, "done": True}]
    row = _row(alice, key)
    assert "<span>second-name</span>" in row and "<span>已完成</span>" in row
    assert "second-name" in alice.get("/?done=1").text
    assert "second-name" not in alice.get("/?done=0").text

    _assert_to_list(_post(alice, "/todo/%d/done" % key, {"done": "0"}))
    assert _items(alice) == [{**before, "done": False}]
    row = _row(alice, key)
    assert "<span>second-name</span>" in row and "<span>未完成</span>" in row
    assert "second-name" in alice.get("/?done=0").text
    assert "second-name" not in alice.get("/?done=1").text

    _assert_to_list(_post(alice, "/todo/%d/delete" % key, {}))
    assert _items(alice) == []
    html = alice.get("/").text
    assert "second-name" not in html and "暂无待办" in html


BAD_DONE_FORMS = [{}, {"done": ""}, {"done": "2"}, {"done": "true"}, {"done": " 1"},
                  {"done": ["0", "1"]}]


@pytest.mark.parametrize("form", BAD_DONE_FORMS)
@pytest.mark.parametrize("done", [False, True])
def test_bad_done_is_400_without_write(alice, form, done):
    key = _add(alice, "keep-me", done=done)
    before = _items(alice)
    response = _post(alice, "/todo/%d/done" % key, form)
    _assert_error_page(response, 400)
    assert "keep-me" in response.text
    assert _items(alice) == before


DONE_AND_DELETE = [
    ("/todo/%d/done", {"done": "1"}),
    ("/todo/%d/done", {"done": "2"}),
    ("/todo/%d/done", {}),
    ("/todo/%d/delete", {}),
]


@pytest.mark.parametrize("path, form", DONE_AND_DELETE)
def test_anonymous_done_and_delete_redirect_without_write(app, alice, path, form):
    key = _add(alice, "keep-me")
    before = _items(alice)
    for target in (key, 999999, 10 ** 30):
        response = _post(app.test_client(), path % target, form)
        assert response.status_code == 302
        assert response.headers["Location"] == "/login"
    assert _items(alice) == before


@pytest.mark.parametrize("path, form", DONE_AND_DELETE)
def test_done_and_delete_foreign_or_missing_key_is_404_without_write(app, alice, path, form):
    key = _add(alice, "alice-secret")
    before = _items(alice)
    bob = app.test_client()
    _form_login(bob, "bob")
    for target in (key, 999999, 10 ** 30):
        response = _post(bob, path % target, form)
        _assert_error_page(response, 404)
        assert "alice-secret" not in response.text
    _assert_error_page(_post(alice, path % 999999, form), 404)
    assert _items(alice) == before
    assert _items(bob) == []


def test_repeated_delete_and_deleted_key_are_404(alice):
    key = _add(alice, "gone")
    _add(alice, "keep-me")
    _assert_to_list(_post(alice, "/todo/%d/delete" % key, {}))
    before = _items(alice)
    assert [i["title"] for i in before] == ["keep-me"]
    for action, form in (("delete", {}), ("done", {"done": "1"}), ("done", {"done": "2"})):
        response = _post(alice, "/todo/%d/%s" % (key, action), form)
        _assert_error_page(response, 404)
        assert "keep-me" in response.text
    assert _items(alice) == before


def test_get_delete_does_not_delete(alice):
    key = _add(alice, "keep-me")
    before = _items(alice)
    assert alice.get("/todo/%d/delete" % key).status_code == 405
    assert _items(alice) == before


@pytest.mark.parametrize("action", ["done", "delete"])
def test_done_and_delete_keep_csrf_guard(alice, action):
    key = _add(alice, "keep-me")
    before = _items(alice)
    response = alice.post("/todo/%d/%s" % (key, action), data={"done": "1"},
                          headers={"Origin": "http://evil.example"})
    assert response.status_code == 403
    assert _items(alice) == before
