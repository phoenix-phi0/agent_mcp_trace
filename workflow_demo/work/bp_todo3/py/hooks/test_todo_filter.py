import pytest
from flask import Flask

from py.app import create_app
from py.hooks.todo_filter import install_todo_filter


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "todo.db")


def _client(app, username=None):
    client = app.test_client()
    client.environ_base["HTTP_ORIGIN"] = "http://localhost"
    if username is not None:
        body = {"username": username, "password": "password-123"}
        assert client.post("/api/register", json=body).status_code == 201
        assert client.post("/api/login", json=body).status_code == 200
    return client


def _add(client, title, done):
    assert client.post("/api/todo", json={"title": title, "done": done}).status_code == 201


def test_filter_by_done_keeps_structure(app):
    client = _client(app, "alice")
    _add(client, "open", False)
    _add(client, "closed", True)

    full = client.get("/api/todo")
    assert full.status_code == 200
    rows = full.get_json()
    assert [r["title"] for r in rows] == ["open", "closed"]

    for value, expected in (("0", rows[0]), ("1", rows[1])):
        res = client.get("/api/todo?done=" + value)
        assert res.status_code == 200
        assert res.content_type == full.content_type
        assert res.get_json() == [expected]
        assert res.content_length == len(res.get_data())


@pytest.mark.parametrize("query", [
    "done=2", "done=", "done=true", "done=0&done=1", "done=1&done=1",
])
def test_invalid_done_is_400_in_existing_error_format(app, query):
    client = _client(app, "alice")
    existing = client.post("/api/todo", json={})
    assert existing.status_code == 400

    res = client.get("/api/todo?" + query)
    assert res.status_code == 400
    assert res.content_type == existing.content_type
    body = res.get_json()
    assert set(body) == {"error"}
    assert set(body["error"]) == set(existing.get_json()["error"])
    assert body["error"]["code"] == existing.get_json()["error"]["code"]


@pytest.mark.parametrize("query", ["done=1", "done=2"])
def test_anonymous_gets_same_error_as_unfiltered(app, query):
    client = _client(app)
    plain = client.get("/api/todo")
    res = client.get("/api/todo?" + query)
    assert plain.status_code == 401
    assert res.status_code == plain.status_code
    assert res.get_json() == plain.get_json()


def test_other_users_rows_stay_hidden(app):
    alice = _client(app, "alice")
    _add(alice, "alice-open", False)
    _add(alice, "alice-closed", True)
    bob = _client(app, "bob")

    for value in ("0", "1"):
        res = bob.get("/api/todo?done=" + value)
        assert res.status_code == 200
        assert res.get_json() == []


def test_install_fails_without_list_route():
    with pytest.raises(RuntimeError):
        install_todo_filter(Flask(__name__))
