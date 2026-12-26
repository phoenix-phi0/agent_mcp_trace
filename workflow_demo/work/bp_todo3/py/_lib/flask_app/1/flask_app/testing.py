"""flask_app@1 测试夹具（随块交付，复制进项目后不得修改）。

项目 tests/conftest.py 只需 import，不复制、不改：

    from <包>._lib.flask_app.testing import client, raw_client, clock  # noqa: F401

    @_fixture
    def app(tmp_path, clock):
        return create_app({'DATABASE': str(tmp_path / 't.db'), 'TESTING': True, 'CLOCK': clock})

- client：app.test_client()，每个请求自带 Origin: http://localhost（与测试客户端默认主机同源，CSRF 守卫放行）。
- raw_client：app.test_client()，不带 Origin/Referer（用来测 CSRF 拒绝）。
- clock：FakeClock 实例，可调用返回整数秒；advance(s) 前进、set(t) 设定。项目把它放进配置键 CLOCK。
client / raw_client 依赖项目自己定义的 app 夹具。本模块不 import pytest：只能在 pytest 进程里被 conftest 导入，
装饰器取自 sys.modules 里已加载的 pytest；否则抛 RuntimeError。
"""

import sys

__all__ = ['client', 'raw_client', 'clock', 'FakeClock', 'TEST_ORIGIN', 'DEFAULT_START']

TEST_ORIGIN = 'http://localhost'
DEFAULT_START = 1700000000

_pytest = sys.modules.get('pytest')
if _pytest is None:
    raise RuntimeError('flask_app.testing 只能在 pytest 下导入（sys.modules 里没有已加载的 pytest）')
_fixture = _pytest.fixture


class FakeClock:
    """可控时钟：clock() 返回当前整数秒。"""

    def __init__(self, start=DEFAULT_START):
        self.now = int(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += int(seconds)
        return self.now

    def set(self, value):
        self.now = int(value)
        return self.now


@_fixture
def clock():
    return FakeClock()


@_fixture
def client(app):
    c = app.test_client()
    c.environ_base['HTTP_ORIGIN'] = TEST_ORIGIN
    return c


@_fixture
def raw_client(app):
    return app.test_client()
