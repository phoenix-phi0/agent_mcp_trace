import json
import os
import secrets
from pathlib import Path

from . import _lib

# 旧件按 name/version/name 落盘，按清单顺序把版本目录加入包搜索路径。
_root = Path(__file__).parent / "_lib"
for _part in json.loads((_root / "MANIFEST.json").read_bytes())["parts"]:
    _name, _version = _part.rsplit("@", 1)
    if not _name.isidentifier() or not _version.isdecimal():
        continue
    _dir = _root / _name / _version
    if (_dir / _name / "__init__.py").is_file():
        _lib.__path__.append(str(_dir))

from ._lib.flask_accounts import install_accounts
from ._lib.flask_app import create_app_base, get_conn
from .db import init_db
from .install import install
from .mount import mount_components
from .wiring import after_install, plug_components


def create_app(db_path=None, secret=None):
    # 只有 None 才读环境变量；空串环境变量视为未设置。
    if db_path is None:
        db_path = os.environ.get("DB_PATH") or "app.db"
    if secret is None:
        secret = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    # create_app_base 拒绝空密钥：显式传 "" 时先用占位值通过校验，返回后立即设回。
    config = {"DATABASE": str(db_path), "SECRET_KEY": secrets.token_hex(32) if secret == "" else secret}
    app = create_app_base(__package__, config, init_db=init_db)
    app.secret_key = secret
    install_accounts(app, get_conn=get_conn, clock=app.config["CLOCK"])
    plug_components(app)
    mount_components(app)
    install(app)
    after_install(app)
    return app
