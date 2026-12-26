"""M1 主数据只读注册表（本文件目前含 CATALOG 快照载入与共用字节解析）。

只读：所有读取经 store_tx.read_consistent，无任何写调用。
"""

from __future__ import annotations

import copy
import dataclasses
import errno
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from complib_mgr import pdm_model, store_tx
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import FatalError
from complib_mgr.models import (
    BlockEntry,
    BlockFiles,
    CatalogSnapshot,
    RegistrySnapshot,
    StateEntry,
    StateSnapshot,
    canonical_sha256,
)
from complib_mgr.pdm_model import PartModel


class StateLoadError(FatalError):
    """STATE 缺失、不可读、为空、解析失败或结构损坏（退出码 2）。"""

    exit_code = 2


class CatalogLoadError(FatalError):
    """CATALOG 缺失、不可读或不是合法的 JSON 对象/blocks 数组（退出码 2）。"""

    exit_code = 2


def _abs(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def load_catalog_only(
    catalog_path: Path, complib_dir: Path | None = None
) -> CatalogSnapshot:
    """经 read_consistent 读指定 CATALOG 快照，blocks 保持文件顺序。"""
    path = _abs(Path(catalog_path))
    try:
        got = store_tx.read_consistent([path])
    except OSError as exc:
        raise CatalogLoadError(f"CATALOG 不可读：{path}（{exc}）") from exc
    return _parse_catalog(path, complib_dir, got.get(path))


def _fail(path: Path, why: str) -> CatalogLoadError:
    return CatalogLoadError(f"CATALOG 无效：{path}（{why}）")


def _parse_catalog(
    path: Path, complib_dir: Path | None, data: bytes | None
) -> CatalogSnapshot:
    """由已读出的原始字节生成快照；data 为 None 表示文件缺失。"""
    if data is None:
        raise _fail(path, "文件缺失")
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _fail(path, f"不是合法 JSON：{exc}") from exc
    if not isinstance(doc, dict):
        raise _fail(path, "顶层不是 JSON 对象")
    blocks = doc.get("blocks")
    if not isinstance(blocks, list):
        raise _fail(path, "blocks 不是数组")
    entries = tuple(_parse_entry(path, i, raw) for i, raw in enumerate(blocks))
    return CatalogSnapshot(
        path=path,
        complib_dir=complib_dir,
        blocks=entries,
        catalog_sha=hashlib.sha256(data).hexdigest(),
    )


def _str_tuple(path: Path, idx: int, field: str, value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise _fail(path, f"blocks[{idx}].{field} 必须是字符串数组")
    return tuple(value)


def _interface(path: Path, idx: int, value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(line for line in value.splitlines() if line.strip())
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict) and isinstance(item.get("symbol"), str):
                out.append(item["symbol"])  # 旧条目：对象列表取符号名
            else:
                raise _fail(path, f"blocks[{idx}].interface 元素必须是字符串或带 symbol 的对象")
        return tuple(out)
    raise _fail(path, f"blocks[{idx}].interface 必须是字符串或数组")


def _parse_entry(path: Path, idx: int, raw: Any) -> BlockEntry:
    if not isinstance(raw, dict):
        raise _fail(path, f"blocks[{idx}] 不是对象")
    name, version = raw.get("name"), raw.get("version")
    if not isinstance(name, str) or not name:
        raise _fail(path, f"blocks[{idx}].name 必须是非空字符串")
    if isinstance(version, bool) or not isinstance(version, int):
        raise _fail(path, f"blocks[{idx}].version 必须是整数")
    kind = raw.get("kind")
    if not isinstance(kind, str):
        raise _fail(path, f"blocks[{idx}].kind 必须是字符串")

    files = raw.get("files")
    if isinstance(files, dict):
        # 旧字典：键相对块目录（<name>/...），实际位于 <name>/<version>/<键>
        files_t = tuple(f"{name}/{version}/{k}" for k in files)
    elif isinstance(files, list) and all(isinstance(x, str) for x in files):
        files_t = tuple(files)
    else:
        raise _fail(path, f"blocks[{idx}].files 必须是数组或对象")

    compat = raw.get("compat")
    if compat is None:
        compat_t: tuple[int, ...] = ()
    elif isinstance(compat, list) and all(
        isinstance(x, int) and not isinstance(x, bool) for x in compat
    ):
        compat_t = tuple(compat)
    else:
        raise _fail(path, f"blocks[{idx}].compat 必须是整数数组")

    attrs = raw.get("attrs", {})
    if attrs is None:
        attrs = {}
    if not isinstance(attrs, dict):
        raise _fail(path, f"blocks[{idx}].attrs 必须是对象")
    replaces = raw.get("replaces")
    if replaces is not None and not isinstance(replaces, str):
        raise _fail(path, f"blocks[{idx}].replaces 必须是字符串或 null")
    rb = raw.get("requires_base")
    if rb is not None and not isinstance(rb, dict):
        raise _fail(path, f"blocks[{idx}].requires_base 必须是对象或 null")
    schema = raw.get("schema")
    if schema is not None and (isinstance(schema, bool) or not isinstance(schema, int)):
        raise _fail(path, f"blocks[{idx}].schema 必须是整数")

    return BlockEntry(
        part_id=f"{name}@{version}",
        name=name,
        version=version,
        kind=kind,
        schema=schema,
        files=files_t,
        tests=_str_tuple(path, idx, "tests", raw.get("tests")),
        depends=_str_tuple(path, idx, "depends", raw.get("depends")),
        interface=_interface(path, idx, raw.get("interface")),
        attrs=dict(attrs),
        replaces=replaces,
        compat=compat_t,
        requires_base=rb,
        raw=raw,
        entry_sha=canonical_sha256(raw),
    )


# ---------------------------------------------------------------------------
# load_registry
# ---------------------------------------------------------------------------

_STATUSES = ("active", "停止新用", "禁用")
_READ_FAIL_PREFIXES = ("读取文件失败：", "不是普通文件：", "拒绝读取符号链接：")


def _locate_catalog(config: ComplibConfig, override: Path | None) -> Path:
    """显式路径（override > config.catalog_path）只读它，不存在由读取阶段报 CatalogLoadError；
    两者都为 None 时依序探测 complib_dir/CATALOG.json、complib_dir.parent/CATALOG.json。"""
    if override is not None:
        return _abs(Path(override))
    if config.catalog_path is not None:
        return _abs(Path(config.catalog_path))
    present = [_abs(config.complib_dir / "CATALOG.json"), _abs(config.complib_dir.parent / "CATALOG.json")]
    for c in present:
        if os.path.lexists(c):
            return c
    return present[0]


def is_default_catalog(config: ComplibConfig) -> bool:
    """纯计算：config.catalog_path 为 None，或其规范化路径等于默认探测位置之一时为 True。

    规范化用 Path.resolve(strict=False)，两边都规范化后比较。不读文件、不写任何东西。
    规范化失败（如符号链接循环）时保守返回 False，即不把 PARTS.json 与该 CATALOG 绑定。
    """
    if config.catalog_path is None:
        return True
    try:
        target = Path(config.catalog_path).resolve(strict=False)
        defaults = {
            (config.complib_dir / "CATALOG.json").resolve(strict=False),
            (config.complib_dir.parent / "CATALOG.json").resolve(strict=False),
        }
    except (OSError, RuntimeError, ValueError):
        return False
    return target in defaults


def _state_fail(path: Path, why: str) -> StateLoadError:
    return StateLoadError(f"STATE 无效：{path}（{why}）")


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _parse_state(path: Path, data: bytes | None) -> StateSnapshot:
    if data is None:
        raise _state_fail(path, "文件缺失")
    if not data.strip():
        raise _state_fail(path, "文件为空")
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _state_fail(path, f"不是合法 JSON：{exc}") from exc
    if not isinstance(doc, dict):
        raise _state_fail(path, "顶层不是 JSON 对象")
    rev = doc.get("rev")
    if not _is_int(rev) or rev < 1:
        raise _state_fail(path, "rev 必须是正整数")
    raw_entries = doc.get("entries")
    if not isinstance(raw_entries, dict):
        raise _state_fail(path, "entries 不是对象")
    entries: dict[str, StateEntry] = {}
    for pid, item in raw_entries.items():
        if not isinstance(item, dict):
            raise _state_fail(path, f"entries[{pid}] 不是对象")
        status, since = item.get("status"), item.get("since_rev")
        if status not in _STATUSES:
            raise _state_fail(path, f"entries[{pid}].status 非法")
        if not _is_int(since) or not 1 <= since <= rev:
            raise _state_fail(path, f"entries[{pid}].since_rev 必须是 1..rev 的整数")
        entries[pid] = StateEntry(part_id=pid, status=status, since_rev=since)
    preferred = doc.get("preferred")
    if not isinstance(preferred, list) or not all(isinstance(x, str) for x in preferred):
        raise _state_fail(path, "preferred 必须是字符串数组")
    legacy = doc.get("legacy_attrs", {})
    if legacy is None:
        legacy = {}
    if not isinstance(legacy, dict) or not all(isinstance(v, dict) for v in legacy.values()):
        raise _state_fail(path, "legacy_attrs 必须是 {零件号: 对象}")
    return StateSnapshot(
        path=path,
        rev=rev,
        entries=entries,
        preferred=tuple(preferred),
        legacy_attrs=legacy,
        state_sha=hashlib.sha256(data).hexdigest(),
    )


def _map_read_error(
    exc: Exception, catalog_path: Path, state_path: Path | None
) -> Exception:
    """把可归因到单个文件的读取错误映射为 Catalog/StateLoadError；其余原样保留。"""

    def which(text: str) -> Path | None:
        hit = [p for p in (catalog_path, state_path) if p is not None and str(p) in text]
        return hit[0] if len(hit) == 1 else None

    target: Path | None = None
    if isinstance(exc, store_tx.ReadOnlyRecoveryError):
        return exc
    if isinstance(exc, store_tx.StoreIOError):
        if str(exc).startswith(_READ_FAIL_PREFIXES):
            target = which(str(exc))
    elif isinstance(exc, OSError):
        fn = getattr(exc, "filename", None)
        target = which(os.fspath(fn)) if fn is not None else catalog_path
    if target is None:
        return exc
    if state_path is not None and target == state_path:
        return StateLoadError(f"STATE 不可读：{target}（{exc}）")
    return CatalogLoadError(f"CATALOG 不可读：{target}（{exc}）")


def _merge_legacy(
    catalog: CatalogSnapshot, state: StateSnapshot | None
) -> CatalogSnapshot:
    if state is None or not state.legacy_attrs:
        return catalog
    blocks = []
    for b in catalog.blocks:
        extra = state.legacy_attrs.get(b.part_id)
        if b.schema is None and extra:
            b = dataclasses.replace(b, attrs={**b.attrs, **copy.deepcopy(extra)})
        blocks.append(b)
    return dataclasses.replace(catalog, blocks=tuple(blocks))


def load_registry(
    config: ComplibConfig,
    *,
    require_state: bool = True,
    catalog_override: Path | None = None,
) -> RegistrySnapshot:
    """一次 read_consistent 读 CATALOG（及 STATE），解析并合并旧条目 legacy_attrs。"""
    catalog_path = _locate_catalog(config, catalog_override)
    state_path = _abs(Path(config.state_path)) if require_state else None
    paths = [catalog_path] + ([state_path] if state_path is not None else [])
    try:
        got = store_tx.read_consistent(paths)
    except (OSError, store_tx.StoreIOError) as exc:
        mapped = _map_read_error(exc, catalog_path, state_path)
        if mapped is exc:
            raise
        raise mapped from exc
    reg, _ = _parse_registry(config, catalog_path, state_path, got)
    return reg


def _parse_registry(
    config: ComplibConfig,
    catalog_path: Path,
    state_path: Path | None,
    got: dict[Path, bytes | None],
) -> tuple[RegistrySnapshot, CatalogSnapshot]:
    pure_catalog = _parse_catalog(catalog_path, config.complib_dir, got.get(catalog_path))
    state = _parse_state(state_path, got.get(state_path)) if state_path is not None else None
    catalog = _merge_legacy(pure_catalog, state)
    return RegistrySnapshot(
        config=config,
        catalog=catalog,
        state=state,
        by_part={b.part_id: b for b in catalog.blocks},
    ), pure_catalog


def load_part_model(
    config: ComplibConfig, *, require_state: bool = True
) -> tuple[RegistrySnapshot, PartModel]:
    """一次一致读 CATALOG、可选 STATE 及默认目录绑定的 PARTS.json。"""
    catalog_path = _locate_catalog(config, None)
    state_path = _abs(Path(config.state_path)) if require_state else None
    model_path = pdm_model.model_path(config)
    parts_path = _abs(model_path) if is_default_catalog(config) else None
    paths = [catalog_path] + [p for p in (state_path, parts_path) if p is not None]
    try:
        got = store_tx.read_consistent(paths)
    except (OSError, store_tx.StoreIOError) as exc:
        mapped = _map_read_error(exc, catalog_path, state_path)
        if mapped is exc:
            raise
        raise mapped from exc

    reg, pure_catalog = _parse_registry(config, catalog_path, state_path, got)
    data = got.get(parts_path) if parts_path is not None else None
    if data is not None:
        model = pdm_model.parse_model(data, model_path)
        model = pdm_model.overlay_catalog(model, pure_catalog.blocks)
        if len(reg.by_part) != len(reg.catalog.blocks):
            raise pdm_model.PartModelLoadError("CATALOG 零件号重复", source="derive")
    else:
        try:
            model = pdm_model.derive_model(pure_catalog.blocks, model_path)
        except pdm_model.PartInputError as exc:
            raise pdm_model.PartModelLoadError(str(exc), source="derive") from exc
    return reg, model


# ---------------------------------------------------------------------------
# read_block_files
# ---------------------------------------------------------------------------


def read_block_files(
    config: ComplibConfig,
    part_id: str,
    reg: RegistrySnapshot | None = None,
) -> BlockFiles:
    """按条目声明的 files/tests 相对路径，经一次 read_consistent 读出原始字节。

    schema:2 条目经路径检查定位到 <组件库根>/<名>/<版本>/<rel>，不回退旧位置；
    旧条目仍为 <组件库根>/<rel>。返回键均为条目声明的 <rel>。
    reg 为空时内部 load_registry(config, require_state=False)；已给出则直接查 reg.by_part。
    只读，不缓存。未知 part_id、schema:2 路径不合规或越界、任一声明文件缺失抛 CatalogLoadError。
    """
    if reg is None:
        reg = load_registry(config, require_state=False)
    entry = reg.by_part.get(part_id)
    if entry is None:
        raise CatalogLoadError(f"CATALOG 中不存在零件：{part_id}")

    base = _abs(Path(config.complib_dir))
    artifact_rel = tuple(entry.files)
    test_rel = tuple(entry.tests)
    if entry.schema == 2:
        try:
            abs_of = {rel: resolve_block_file_path(base, entry.name, entry.version, rel)
                      for rel in (*artifact_rel, *test_rel)}
        except ValueError as exc:
            raise CatalogLoadError(f"零件 {part_id} 的文件路径不合规：{exc}") from exc
    else:
        abs_of = {rel: _abs(base / rel) for rel in (*artifact_rel, *test_rel)}
    batch = list(dict.fromkeys(abs_of.values()))
    got = store_tx.read_consistent(batch)

    missing = [rel for rel in (*artifact_rel, *test_rel) if got.get(abs_of[rel]) is None]
    if missing:
        raise CatalogLoadError(
            f"零件 {part_id} 声明的文件缺失：{', '.join(sorted(set(missing)))}"
        )

    return BlockFiles(
        part_id=part_id,
        artifact_files={rel: got[abs_of[rel]] for rel in artifact_rel},  # 已排除 None
        test_files={rel: got[abs_of[rel]] for rel in test_rel},  # 已排除 None
    )


# ---------------------------------------------------------------------------
# schema:2 路径检查（只读，不写盘；旧条目不使用）
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(r"[1-9][0-9]*")


def _check_text(value: str, what: str) -> None:
    """拒绝代理字符、NUL、反斜杠。代理字符一律拒绝（Python str 中成对的代理也无法按 UTF-8 编码）。"""
    if any("\ud800" <= ch <= "\udfff" for ch in value):
        raise ValueError(f"{what} 含代理字符")
    if "\x00" in value:
        raise ValueError(f"{what} 含 NUL")
    if "\\" in value:
        raise ValueError(f"{what} 含反斜杠")


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not name:
        raise ValueError("name 须为非空字符串")
    if name != name.strip():
        raise ValueError(f"name 首尾不得含空白：{name!r}")
    if name in (".", ".."):
        raise ValueError(f"name 不得为 {name!r}")
    if "/" in name:
        raise ValueError("name 不得含 '/'")
    _check_text(name, "name")
    return name


def _check_version(version: object) -> str:
    if isinstance(version, bool):
        raise ValueError("version 不得为 bool")
    if isinstance(version, int):
        if version < 1:
            raise ValueError("version 须为正整数")
        return str(version)
    if isinstance(version, str):
        if _VERSION_RE.fullmatch(version) is None:
            raise ValueError(f"version 须匹配 [1-9][0-9]*：{version!r}")
        return version
    raise ValueError("version 须为正整数或其字符串形式")


def _lstat_not_symlink(path: Path) -> None:
    """路径本身是符号链接（含悬空）即拒绝；不存在允许；其他 OSError 拒绝。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"无法检查路径：{path}（{exc}）") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"拒绝符号链接：{path}")


def block_root_dir(complib_dir: Path, name: str, version: int | str) -> Path:
    """返回 <组件库根>/<名>/<版本> 的未 resolve 路径（只读）。

    对 <名>、<名>/<版本> 两级 lstat：符号链接（含悬空）拒绝，不存在允许；
    不检查 complib_dir 及其上级（允许经符号链接访问）。
    """
    name = _check_name(name)
    ver = _check_version(version)
    name_dir = Path(complib_dir) / name
    root = name_dir / ver
    _lstat_not_symlink(name_dir)
    _lstat_not_symlink(root)
    return root


def resolve_block_file_path(
    complib_dir: Path, name: str, version: int | str, rel_path: str
) -> Path:
    """返回 <组件库根>/<名>/<版本>/<rel_path> 的未 resolve 路径（只读）。

    rel_path 按原始字符串 split('/') 检查：空段、'.'、'..' 均拒绝；整串纯空白拒绝。
    resolve 结果须严格位于 <名>/<版本>/ 之内；链接循环由 os.stat 的 ELOOP 直接判定，
    不依赖 resolve 是否抛错。
    """
    root = block_root_dir(complib_dir, name, version)
    if not isinstance(rel_path, str):
        raise ValueError("rel_path 须为字符串")
    _check_text(rel_path, "rel_path")
    if rel_path.strip() == "":
        raise ValueError("rel_path 为空或纯空白")
    for seg in rel_path.split("/"):
        if seg == "":
            raise ValueError(f"rel_path 含空段：{rel_path!r}")
        if seg in (".", ".."):
            raise ValueError(f"rel_path 含 {seg!r}：{rel_path!r}")

    candidate = root / rel_path
    try:
        os.stat(candidate)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"链接循环：{candidate}") from exc
        raise ValueError(f"无法检查路径：{candidate}（{exc}）") from exc

    try:
        root_real = root.resolve(strict=False)
        real = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法解析路径：{candidate}（{exc}）") from exc
    if real == root_real or root_real not in real.parents:
        raise ValueError(f"解析后越出 <名>/<版本>/：{rel_path!r}")
    return candidate
