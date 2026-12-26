"""端到端集成测试：JSON 路径与配置。只用 test_client，库都在 tmp_path 下。"""
import html
import re
import sqlite3

import pytest

from py.app import create_app

# 写请求须带同源 Origin，否则会先被 CSRF 守卫挡成 403，测不到登录校验。
ORIGIN = "http://localhost"
PASSWORD = "plain-Secret-pw-93"
BAD_DONE = ["done=", "done=true", "done=2", "done=0&done=1", "done=1&done=1", "done=0&done=0"]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "integration.db"


@pytest.fixture
def app(db_path):
    return create_app(db_path, "integration-secret")


def _client(app):
    client = app.test_client()
    client.environ_base["HTTP_ORIGIN"] = ORIGIN
    return client


def _register(client, name, password=PASSWORD):
    return client.post("/api/register", json={"username": name, "password": password})


def _login(client, name, password=PASSWORD):
    return client.post("/api/login", json={"username": name, "password": password})


def _user(app, name):
    client = _client(app)
    assert _register(client, name).status_code == 201
    assert _login(client, name).status_code == 200
    return client


def _add(client, title, done=False):
    response = client.post("/api/todo", json={"title": title, "done": done})
    assert response.status_code == 201
    return response.get_json()


def _list(client, query=""):
    response = client.get("/api/todo" + query)
    assert response.status_code == 200
    return response.get_json()


def _assert_error(response, status, code):
    assert response.status_code == status
    assert response.get_json()["error"]["code"] == code


def _read_only(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_json_full_flow(app):
    client = _client(app)
    assert _register(client, "alice").status_code == 201
    assert _login(client, "alice").status_code == 200

    first = _add(client, "first")
    second = _add(client, "second")
    path = "/api/todo/%d" % first["id"]

    response = client.put(path, json={"title": "renamed"})
    assert response.status_code == 200
    assert response.get_json() == {**first, "title": "renamed"}

    response = client.put(path, json={"done": True})
    assert response.status_code == 200
    done_row = {**first, "title": "renamed", "done": True}
    assert response.get_json() == done_row
    assert client.get(path).get_json() == done_row

    assert _list(client) == [done_row, second]
    assert _list(client, "?done=0") == [second]
    assert _list(client, "?done=1") == [done_row]

    assert client.delete(path).status_code == 200
    _assert_error(client.get(path), 404, "NOT_FOUND")
    assert _list(client) == [second]
    assert _list(client, "?done=1") == []

    assert client.post("/api/logout").status_code == 200
    _assert_error(client.get("/api/todo"), 401, "UNAUTHENTICATED")


def test_json_users_are_isolated(app):
    alice = _user(app, "alice")
    bob = _user(app, "bob")
    alice_rows = [_add(alice, "alice-open"), _add(alice, "alice-done", True)]
    bob_row = _add(bob, "bob-open")

    assert _list(bob) == [bob_row]
    assert _list(bob, "?done=0") == [bob_row]
    assert _list(bob, "?done=1") == []
    assert _list(alice) == alice_rows

    for row in alice_rows:
        path = "/api/todo/%d" % row["id"]
        _assert_error(bob.get(path), 404, "NOT_FOUND")
        _assert_error(bob.put(path, json={"title": "hijack", "done": not row["done"]}),
                      404, "NOT_FOUND")
        _assert_error(bob.delete(path), 404, "NOT_FOUND")

    assert _list(alice) == alice_rows
    assert _list(bob) == [bob_row]


@pytest.mark.parametrize("state", ["anonymous", "logged_out", "replayed_cookie"])
def test_json_todo_requires_login_and_writes_nothing(app, state):
    alice = _user(app, "alice")
    row = _add(alice, "keep-me")
    path = "/api/todo/%d" % row["id"]

    if state == "anonymous":
        outsider = _client(app)
    else:
        # 复用 alice 本人的会话：登出后连自己的数据也不能再碰。
        outsider = _client(app)
        assert _login(outsider, "alice").status_code == 200
        token = outsider.get_cookie("auth_token").value
        assert outsider.post("/api/logout").status_code == 200
        if state == "replayed_cookie":
            # 登出后旧令牌须在服务端失效，不能只靠清 cookie。
            outsider.set_cookie("auth_token", token)

    for response in (
        outsider.get("/api/todo"),
        outsider.get("/api/todo?done=0"),
        outsider.get("/api/todo?done=1"),
        outsider.get(path),
        outsider.post("/api/todo", json={"title": "intruder", "done": False}),
        outsider.put(path, json={"title": "hijack", "done": True}),
        outsider.delete(path),
    ):
        _assert_error(response, 401, "UNAUTHENTICATED")

    assert _list(alice) == [row]


def test_json_wrong_password_and_duplicate_name_rejected(app):
    client = _client(app)
    assert _register(client, "alice").status_code == 201

    _assert_error(_login(client, "alice", "wrong-password-1"), 401, "INVALID_CREDENTIALS")
    _assert_error(client.get("/api/todo"), 401, "UNAUTHENTICATED")

    _assert_error(_register(client, "alice", "another-password-2"), 409, "USERNAME_TAKEN")
    # 重名注册不能覆盖原密码。
    _assert_error(_login(client, "alice", "another-password-2"), 401, "INVALID_CREDENTIALS")
    assert _login(client, "alice").status_code == 200


@pytest.mark.parametrize("query", BAD_DONE)
def test_json_invalid_done_is_400_when_logged_in(app, query):
    alice = _user(app, "alice")
    _add(alice, "one")
    _assert_error(alice.get("/api/todo?" + query), 400, "INVALID_INPUT")


@pytest.mark.parametrize("query", BAD_DONE)
def test_json_invalid_done_is_unauthenticated_when_anonymous(app, query):
    _assert_error(_client(app).get("/api/todo?" + query), 401, "UNAUTHENTICATED")


def test_no_plaintext_password_in_any_column_and_hashes_are_salted(app, db_path):
    for name in ("alice", "bob"):
        _add(_user(app, name), name + "-item")

    conn = _read_only(db_path)
    try:
        tables = _tables(conn)
        assert {"users", "sessions", "todo"} <= tables
        for table in tables:
            for row in conn.execute('SELECT * FROM "%s"' % table):
                for value in row:
                    raw = value if isinstance(value, bytes) else str(value).encode()
                    assert PASSWORD.encode() not in raw, table
        hashes = [r[0] for r in conn.execute("SELECT password_hash FROM users ORDER BY id")]
    finally:
        conn.close()
    assert len(hashes) == 2
    assert all(hashes)
    assert hashes[0] != hashes[1]


def test_create_app_without_arguments_uses_environment(monkeypatch, tmp_path):
    db = tmp_path / "from_env.db"
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("SECRET_KEY", "secret-from-env")
    assert not db.exists()

    app = create_app()

    assert db.is_file()
    assert app.secret_key == "secret-from-env"
    conn = _read_only(db)
    try:
        assert {"users", "sessions", "todo"} <= _tables(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 网页路径。L（网页登录成功后的跳转目标）= "/"：flask_accounts@2 install_accounts 的 login_redirect 默认值。
L = "/"


def _form(client, path, data=None):
    return client.post(path, data={} if data is None else data)


def _web_user(app, name):
    client = _client(app)
    form = {"username": name, "password": PASSWORD}
    response = _form(client, "/register", form)
    assert (response.status_code, response.headers["Location"]) == (302, "/login")
    response = _form(client, "/login", form)
    assert (response.status_code, response.headers["Location"]) == (302, L)
    return client


def _rows(client, query=""):
    """列表页上的待办：[(key, 标题, 状态文字)]。"""
    response = client.get(L + query)
    assert response.status_code == 200
    assert response.mimetype == "text/html"
    rows = []
    for item in re.findall(r"<li>(.*?)</li>", response.text, re.S):
        key = re.search(r'action="/todo/(\d+)/delete"', item)
        if key is None:  # “暂无待办”占位行
            continue
        title, state = re.findall(r"<span>(.*?)</span>", item, re.S)
        rows.append((int(key.group(1)), html.unescape(title), state))
    return rows


def _assert_to_list(response):
    assert response.status_code == 302
    assert response.headers["Location"] == L


def _assert_error_page(response, status):
    assert response.status_code == status
    assert response.mimetype == "text/html"
    assert re.search(r'class="error">[^<]+<', response.text)


def test_web_full_flow(app):
    client = _web_user(app, "alice")
    assert _rows(client) == []

    _assert_to_list(_form(client, "/todo", {"title": "first-name"}))
    _assert_to_list(_form(client, "/todo", {"title": "other-item"}))
    (key, title, state), other = _rows(client)
    assert (title, state) == ("first-name", "未完成")
    assert other[1:] == ("other-item", "未完成")

    _assert_to_list(_form(client, "/todo/%d/title" % key, {"title": "second-name"}))
    assert _rows(client) == [(key, "second-name", "未完成"), other]

    _assert_to_list(_form(client, "/todo/%d/done" % key, {"done": "1"}))
    done_row = (key, "second-name", "已完成")
    assert _rows(client) == [done_row, other]
    assert _rows(client, "?done=0") == [other]
    assert _rows(client, "?done=1") == [done_row]

    # 已完成条目改标题后仍是已完成。
    _assert_to_list(_form(client, "/todo/%d/title" % key, {"title": "third-name"}))
    assert _rows(client, "?done=1") == [(key, "third-name", "已完成")]

    _assert_to_list(_form(client, "/todo/%d/done" % key, {"done": "0"}))
    open_row = (key, "third-name", "未完成")
    assert _rows(client) == [open_row, other]
    assert _rows(client, "?done=0") == [open_row, other]
    assert _rows(client, "?done=1") == []

    _assert_to_list(_form(client, "/todo/%d/delete" % key))
    assert _rows(client) == [other]

    response = _form(client, "/logout")
    assert (response.status_code, response.headers["Location"]) == (302, "/login")
    response = client.get(L)
    assert (response.status_code, response.headers["Location"]) == (302, "/login")


def test_web_users_are_isolated(app):
    alice = _web_user(app, "alice")
    bob = _web_user(app, "bob")
    _assert_to_list(_form(alice, "/todo", {"title": "alice-open"}))
    _assert_to_list(_form(alice, "/todo", {"title": "alice-done"}))
    done_key = _rows(alice)[1][0]
    _assert_to_list(_form(alice, "/todo/%d/done" % done_key, {"done": "1"}))
    _assert_to_list(_form(bob, "/todo", {"title": "bob-item"}))
    alice_rows = _rows(alice)
    bob_rows = _rows(bob)
    assert [r[1:] for r in alice_rows] == [("alice-open", "未完成"), ("alice-done", "已完成")]
    assert [r[1:] for r in bob_rows] == [("bob-item", "未完成")]

    for query in ("", "?done=0", "?done=1"):
        assert "alice-" not in bob.get(L + query).text
        assert "bob-item" not in alice.get(L + query).text

    for key, _, state in alice_rows:
        for action, form in (("title", {"title": "hijack"}),
                             ("done", {"done": "0" if state == "已完成" else "1"}),
                             ("delete", {})):
            response = _form(bob, "/todo/%d/%s" % (key, action), form)
            _assert_error_page(response, 404)
            assert "alice-" not in response.text
    assert _rows(alice) == alice_rows
    assert _rows(bob) == bob_rows

    path = "/todo/%d/delete" % done_key
    _assert_to_list(_form(alice, path))
    _assert_error_page(_form(alice, path), 404)
    assert _rows(alice) == alice_rows[:1]


@pytest.mark.parametrize("state", ["anonymous", "logged_out", "replayed_cookie"])
def test_web_requires_login_and_writes_nothing(app, state):
    alice = _web_user(app, "alice")
    _assert_to_list(_form(alice, "/todo", {"title": "keep-me"}))
    before = _list(alice)
    key = before[0]["id"]

    outsider = _client(app)
    if state != "anonymous":
        response = _form(outsider, "/login", {"username": "alice", "password": PASSWORD})
        assert response.status_code == 302
        token = outsider.get_cookie("auth_token").value
        assert _form(outsider, "/logout").status_code == 302
        if state == "replayed_cookie":
            outsider.set_cookie("auth_token", token)

    responses = [outsider.get(L + query) for query in ("", "?done=0", "?done=1")]
    responses += [
        _form(outsider, "/todo", {"title": "intruder"}),
        _form(outsider, "/todo/%d/title" % key, {"title": "hijack"}),
        _form(outsider, "/todo/%d/done" % key, {"done": "1"}),
        _form(outsider, "/todo/%d/delete" % key),
    ]
    for response in responses:
        assert response.status_code == 302
        assert response.headers["Location"] == "/login"
        assert "keep-me" not in response.text
    assert _list(alice) == before


@pytest.mark.parametrize("form", [{}, {"title": ""}, {"title": " \t\r\n\u3000 "}])
@pytest.mark.parametrize("action", ["create", "retitle"])
def test_web_missing_or_blank_title_is_400_without_write(app, action, form):
    alice = _web_user(app, "alice")
    _assert_to_list(_form(alice, "/todo", {"title": "keep-me"}))
    before = _list(alice)
    path = "/todo" if action == "create" else "/todo/%d/title" % before[0]["id"]

    response = _form(alice, path, form)

    _assert_error_page(response, 400)
    assert "keep-me" in response.text
    assert _list(alice) == before


@pytest.mark.parametrize("form", [{}, {"done": ""}, {"done": "2"}, {"done": "-1"},
                                  {"done": "true"}, {"done": ["1", "1"]}])
@pytest.mark.parametrize("done", [False, True])
def test_web_invalid_done_form_is_400_without_write(app, done, form):
    alice = _web_user(app, "alice")
    key = _add(alice, "keep-me", done)["id"]
    before = _list(alice)

    _assert_error_page(_form(alice, "/todo/%d/done" % key, form), 400)

    assert _list(alice) == before


@pytest.mark.parametrize("query", BAD_DONE)
def test_web_invalid_done_query_is_400(app, query):
    alice = _web_user(app, "alice")
    _assert_error_page(alice.get(L + "?" + query), 400)


@pytest.mark.parametrize("payload", ["<script>alert(1)</script>",
                                     '"><script>alert(1)</script>'])
def test_web_script_title_is_escaped(app, payload):
    alice = _web_user(app, "alice")

    def assert_escaped():
        for query in ("", "?done=0"):
            text = alice.get(L + query).text
            assert "<script" not in text
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
        assert [r[1] for r in _rows(alice)] == [payload]
        # 改标题框的 value 属性不能被引号闭合。
        value = re.search(r'name="title" value="([^"]*)"', alice.get(L).text).group(1)
        assert html.unescape(value) == payload

    _assert_to_list(_form(alice, "/todo", {"title": payload}))
    assert_escaped()

    # 经改标题表单写入的同样要转义。
    path = "/todo/%d/title" % _rows(alice)[0][0]
    _assert_to_list(_form(alice, path, {"title": "plain"}))
    _assert_to_list(_form(alice, path, {"title": payload}))
    assert_escaped()


# ---------------------------------------------------------------------------
# 按参考文本 integration 的场景，一个场景一个函数。


def test_scenario_web_full_flow(app):
    """场景：网页全流程。"""
    client = _client(app)
    form = {"username": "alice", "password": PASSWORD}
    response = _form(client, "/register", form)
    assert (response.status_code, response.headers["Location"]) == (302, "/login")
    response = client.post("/login", data=form, follow_redirects=True)
    assert response.status_code == 200
    assert response.request.path == L
    assert 'action="/todo"' in response.text
    assert _rows(client) == []

    _assert_to_list(_form(client, "/todo", {"title": "alpha"}))
    _assert_to_list(_form(client, "/todo", {"title": "beta"}))
    first, second = _rows(client)
    a, b = first[0], second[0]
    assert first[1:] == ("alpha", "未完成")
    assert second[1:] == ("beta", "未完成")
    _assert_to_list(_form(client, "/todo/%d/title" % a, {"title": "alpha-2"}))
    assert _rows(client) == [(a, "alpha-2", "未完成"), second]
    _assert_to_list(_form(client, "/todo/%d/done" % a, {"done": "1"}))

    assert _rows(client, "?done=0") == [second]
    assert _rows(client, "?done=1") == [(a, "alpha-2", "已完成")]
    assert _rows(client) == [(a, "alpha-2", "已完成"), second]

    _assert_to_list(_form(client, "/todo/%d/delete" % b))
    assert _rows(client) == [(a, "alpha-2", "已完成")]
    response = _form(client, "/logout")
    assert (response.status_code, response.headers["Location"]) == (302, "/login")
    response = client.get(L)
    assert (response.status_code, response.headers["Location"]) == (302, "/login")


def test_scenario_json_full_flow(app):
    """场景：JSON 全流程。"""
    client = _client(app)
    assert _register(client, "alice").status_code == 201
    assert _login(client, "alice").status_code == 200

    first = _add(client, "alpha")
    second = _add(client, "beta")
    assert (first["title"], first["done"]) == ("alpha", False)
    assert (second["title"], second["done"]) == ("beta", False)
    path = "/api/todo/%d" % first["id"]
    response = client.put(path, json={"title": "alpha-2"})
    assert response.status_code == 200
    assert response.get_json() == {**first, "title": "alpha-2"}
    done_row = {**first, "title": "alpha-2", "done": True}
    response = client.put(path, json={"done": True})
    assert response.status_code == 200
    assert response.get_json() == done_row

    assert _list(client) == [done_row, second]
    assert _list(client, "?done=0") == [second]
    assert _list(client, "?done=1") == [done_row]
    _assert_error(client.get("/api/todo?done=x"), 400, "INVALID_INPUT")

    assert client.delete("/api/todo/%d" % second["id"]).status_code == 200
    assert _list(client) == [done_row]
    assert client.post("/api/logout").status_code == 200
    _assert_error(client.get("/api/todo"), 401, "UNAUTHENTICATED")


def test_scenario_web_and_json_consistency_and_isolation(app):
    """场景：两端数据一致与用户隔离。"""
    alice = _web_user(app, "alice")
    _assert_to_list(_form(alice, "/todo", {"title": "alice-private"}))
    before = _list(alice)
    assert [(r["title"], r["done"]) for r in before] == [("alice-private", False)]
    key = before[0]["id"]
    assert _rows(alice) == [(key, "alice-private", "未完成")]

    bob = _web_user(app, "bob")
    assert _rows(bob) == []
    assert "alice-private" not in bob.get(L).text
    assert _list(bob) == []

    path = "/api/todo/%d" % key
    _assert_error(bob.get(path), 404, "NOT_FOUND")
    _assert_error(bob.put(path, json={"title": "hijack", "done": True}), 404, "NOT_FOUND")
    assert _list(alice) == before
    _assert_error(bob.delete(path), 404, "NOT_FOUND")
    assert _list(alice) == before
    for action, form in (("title", {"title": "hijack"}), ("done", {"done": "1"}), ("delete", {})):
        response = _form(bob, "/todo/%d/%s" % (key, action), form)
        _assert_error_page(response, 404)
        assert "alice-private" not in response.text
        assert _list(alice) == before
    assert _rows(alice) == [(key, "alice-private", "未完成")]


def test_scenario_config_schema_and_password_storage(monkeypatch, tmp_path):
    """场景：配置、建表与密码存储。"""
    db = tmp_path / "scenario_env.db"
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("SECRET_KEY", "scenario-secret")

    app = create_app()
    assert app.secret_key == "scenario-secret"
    assert db.is_file()
    conn = _read_only(db)
    try:
        assert {"users", "sessions", "todo"} <= _tables(conn)
    finally:
        conn.close()

    for name in ("alice", "bob"):
        assert _register(_client(app), name).status_code == 201

    conn = _read_only(db)
    try:
        for table in _tables(conn):
            for row in conn.execute('SELECT * FROM "%s"' % table):
                for value in row:
                    raw = value if isinstance(value, bytes) else str(value).encode()
                    assert PASSWORD.encode() not in raw, table
        hashes = [r[0] for r in conn.execute("SELECT password_hash FROM users ORDER BY id")]
    finally:
        conn.close()
    assert len(hashes) == 2 and all(hashes)
    assert hashes[0] != hashes[1]
    # 库文件及其附属文件（如有 WAL）的原始字节里也不含明文。
    for file in tmp_path.glob("scenario_env.db*"):
        assert PASSWORD.encode() not in file.read_bytes(), file.name
