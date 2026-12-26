"""flask_accounts@1 测试夹具（随块交付，复制进项目后不得修改）。

项目 tests/conftest.py 只需 import，不复制、不改：

    from <包>._lib.flask_app.testing import client, raw_client, clock  # noqa: F401
    from <包>._lib.flask_accounts.testing import login_as              # noqa: F401

    def test_x(client, login_as):
        user = login_as(client, 'alice', 'password-123')

- login_as：夹具，值是函数 login_as(client, username, password) -> {id, username}。
  走真实路由：先 POST <api_prefix>/register（201 新建，或 409 USERNAME_TAKEN 表示已存在，都接受），
  再 POST <api_prefix>/login（必须 200），会话 cookie 留在该 client 上。api_prefix 取自
  install_accounts 记在 app.extensions['flask_accounts'] 里的值。任一步状态不对抛 AssertionError（带响应体）。
  client 须是带 Origin 的 flask_app.testing.client（raw_client 会被 CSRF 拒绝）。
本模块不 import pytest：只能在 pytest 进程里被 conftest 导入，装饰器取自 sys.modules 里已加载的 pytest；
否则抛 RuntimeError。
"""

import sys

__all__ = ['login_as', 'do_login_as']

_pytest = sys.modules.get('pytest')
if _pytest is None:
    raise RuntimeError('flask_accounts.testing 只能在 pytest 下导入（sys.modules 里没有已加载的 pytest）')
_fixture = _pytest.fixture

_EXTENSION_KEY = 'flask_accounts'


def do_login_as(client, username, password):
    """确保账号存在后经真实登录路由登录，返回 {id, username}。"""
    ext = client.application.extensions.get(_EXTENSION_KEY)
    if ext is None:
        raise AssertionError('flask_accounts is not installed on this app (call install_accounts)')
    prefix = ext['api_prefix']
    body = {'username': username, 'password': password}
    r = client.post(prefix + '/register', json=body)
    if r.status_code not in (201, 409):
        raise AssertionError('register %s -> %s %s' % (username, r.status_code, r.get_data(as_text=True)))
    if r.status_code == 409 and (r.get_json(silent=True) or {}).get('error', {}).get('code') != 'USERNAME_TAKEN':
        raise AssertionError('register %s -> 409 %s' % (username, r.get_data(as_text=True)))
    r = client.post(prefix + '/login', json=body)
    if r.status_code != 200:
        raise AssertionError('login %s -> %s %s' % (username, r.status_code, r.get_data(as_text=True)))
    return r.get_json()['user']


@_fixture
def login_as():
    return do_login_as
