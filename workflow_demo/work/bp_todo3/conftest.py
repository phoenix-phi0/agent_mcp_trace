import pytest


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    # 没传 db_path 的测试落到临时目录，不碰环境里指向的库，也不在项目里建 app.db。
    monkeypatch.setenv("DB_PATH", str(tmp_path / "app.db"))


@pytest.fixture
def client(tmp_path):
    from py.app import create_app
    return create_app(tmp_path / "test.db").test_client()
