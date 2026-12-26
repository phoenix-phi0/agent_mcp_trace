"""只读配置 ComplibConfig。

纯内存计算：构造时只派生路径，不创建目录、不读写任何文件。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from complib_mgr.errors import FatalError

DEFAULT_COMPLIB_DIR = Path(__file__).resolve().parents[2] / "complib_v2/components"
DEFAULT_BASE_SLOTS_PATH = Path(__file__).resolve().parents[2] / "booking_d/booking/slots.py"


class ConfigError(FatalError):
    """配置非法：退出码 2。"""


def _checked_path(value: object, field_name: str) -> Path:
    """把输入规范成 Path；空字符串、非路径类型、含 NUL 字符均视为非法。"""
    if isinstance(value, str):
        if value == "" or value.strip() == "":
            raise ConfigError(f"{field_name} 不能为空字符串")
    elif not isinstance(value, os.PathLike):
        raise ConfigError(f"{field_name} 必须是路径，实际为 {type(value).__name__}")
    path = Path(value)  # type: ignore[arg-type]
    if "\x00" in str(path):
        raise ConfigError(f"{field_name} 含非法字符 NUL")
    return path


@dataclass(frozen=True)
class ComplibConfig:
    """组件库与基座的路径配置。

    未显式给出的派生路径（相对 complib_dir 的父目录）：
      state_path     -> complib_dir.parent / "STATE.json"
      changes_dir    -> complib_dir.parent / "changes"
      baselines_dir  -> complib_dir.parent / "baselines"
      archives_dir   -> complib_dir.parent / "archives"
    catalog_path 缺省 None，由 registry 按依序探测确定。
    """

    complib_dir: Path = DEFAULT_COMPLIB_DIR
    state_path: Path | None = None
    changes_dir: Path | None = None
    baselines_dir: Path | None = None
    base_slots_path: Path = DEFAULT_BASE_SLOTS_PATH
    catalog_path: Path | None = None
    archives_dir: Path | None = None
    trusted_operators: tuple[str, ...] = ()
    trusted_identity_header: str | None = None

    def __post_init__(self) -> None:
        complib_dir = _checked_path(self.complib_dir, "complib_dir")
        base_slots_path = _checked_path(self.base_slots_path, "base_slots_path")
        if not isinstance(self.trusted_operators, tuple) or any(
            not isinstance(operator, str) or not operator.strip()
            for operator in self.trusted_operators
        ):
            raise ConfigError("trusted_operators 必须是非空白字符串组成的元组")
        if self.trusted_identity_header is not None and (
            not isinstance(self.trusted_identity_header, str)
            or not self.trusted_identity_header.strip()
        ):
            raise ConfigError("trusted_identity_header 必须是非空白字符串或 None")
        object.__setattr__(self, "complib_dir", complib_dir)
        object.__setattr__(self, "base_slots_path", base_slots_path)

        parent = complib_dir.parent
        if self.state_path is None:
            object.__setattr__(self, "state_path", parent / "STATE.json")
        if self.changes_dir is None:
            object.__setattr__(self, "changes_dir", parent / "changes")
        if self.baselines_dir is None:
            object.__setattr__(self, "baselines_dir", parent / "baselines")
        if self.archives_dir is None:
            object.__setattr__(self, "archives_dir", parent / "archives")
