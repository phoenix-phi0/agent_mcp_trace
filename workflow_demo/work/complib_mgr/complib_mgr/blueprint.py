"""项目蓝图的发布校验、独占实例化、实做 BOM 对账与反查。"""

from __future__ import annotations

import argparse
import ast
import builtins
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence, Set
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from itertools import combinations
from pathlib import Path
from typing import Any

from complib_mgr import archive, assembly, conformance, part_protocol, registry, rules, runner, store_tx
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ComplibError, FatalError, ValidationProblemError
from complib_mgr.models import TestRunReport, canonical_sha256, is_runtime_artifact_path
from complib_mgr.pdm_model import PartNotFoundError, PartRevision


# ---------------------------------------------------------------------------
# 模块默认值（只读引用，不读 config.base_slots_path）
# ---------------------------------------------------------------------------

DEFAULT_GENERATOR_ROOT = Path(__file__).resolve().parents[2] / "agent_mcp_pybase"
DEFAULT_BASE_SLOTS = Path(__file__).resolve().parents[2] / "complib_v2/base/slots.py"


# ---------------------------------------------------------------------------
# 错误层级
# ---------------------------------------------------------------------------


class BlueprintError(ValidationProblemError):
    """蓝图校验类错误：退出码 1。"""

    exit_code = 1


class BlueprintTargetExistsError(BlueprintError):
    """目标目录已存在或抢占失败：退出码 1。"""

    exit_code = 1


class BlueprintValidationError(BlueprintError):
    """输入、路径、专用件或发布校验不符：退出码 1。"""

    exit_code = 1


class BlueprintSmokeTestError(BlueprintError):
    """冒烟失败：退出码 1，并携带保留下来的项目目录与测试报告。"""

    exit_code = 1

    def __init__(self, message: str, project_dir: Path, report: Any = None) -> None:
        super().__init__(message)
        self.project_dir = project_dir
        self.report = report


class BlueprintGeneratorError(FatalError):
    """生成器失败或包目录不唯一：退出码 2。"""

    exit_code = 2


class BlueprintLoadError(FatalError):
    """蓝图、桩、生成器或模板目录缺失、损坏或不可读：退出码 2。"""

    exit_code = 2


class BlueprintIOError(FatalError):
    """文件系统 IO 错误：退出码 2，附出错路径与清理结果。"""

    exit_code = 2

    def __init__(self, message: str, path: Path, cleanup_error: str | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.cleanup_error = cleanup_error


class BlueprintConflictError(BlueprintError):
    """发布前发现外部改动或在途操作，或与既有蓝图状态冲突：退出码 1。"""

    exit_code = 1


class AssemblyError(BlueprintError):
    """装配五阶段门禁失败：退出码 1。

    errors 按 (entity or '', column or '', component or '') 排序；cause 同时设为 __cause__。
    """

    exit_code = 1

    def __init__(self, message: str, *, stage: str, code: str,
                 errors: Sequence[AssemblyErrorItem] = (),
                 cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.errors = tuple(sorted(
            errors, key=lambda e: (e.entity or "", e.column or "", e.component or "")))
        self.cause = cause
        self.__cause__ = cause

    def to_dict(self) -> dict[str, Any]:
        """JSON 形式：顶层键恰为 stage、code、errors、cause；每个错误项键恰为六个。"""
        return {
            "stage": self.stage,
            "code": self.code,
            "errors": [asdict(item) for item in self.errors],
            "cause": None if self.cause is None else {
                "type": type(self.cause).__name__,
                "message": str(self.cause),
            },
        }


# ---------------------------------------------------------------------------
# 数据模型（全部 frozen，字段顺序即约定顺序）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CustomPartSlot:
    """蓝图预留位：一个可由专用件填充的挂载点。"""

    id: str
    mount_point: str
    allowed_uses: tuple[str, ...]
    forbidden: tuple[str, ...]
    default_paths: tuple[str, ...]


@dataclass(frozen=True)
class CustomPartInput:
    """实例化时传入的一个专用件。slot_id 为 None 表示蓝图外新增。"""

    name: str
    spec: str
    slot_id: str | None = None
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class BlueprintManifest:
    """<blueprints_dir>/<名>/<版>/blueprint.json 的内存形式。"""

    schema: int
    name: str
    version: int
    slots_api: int
    shell_files: tuple[str, ...]
    smoke_test: str
    initial_modules: tuple[Any, ...]
    wiring_slot: CustomPartSlot
    slots: tuple[CustomPartSlot, ...]
    default_entity_components: tuple[str, ...] = ()
    component_manifest_path: str | None = None
    default_operations: tuple[str, ...] = ()
    base_interfaces: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class InstantiateResult:
    """instantiate 成功后的摘要。"""

    project_dir: Path
    blueprint_rev_id: str
    package_name: str
    blueprint_json_path: Path
    contract_path: Path
    smoke_report: TestRunReport
    standard_part_ids: tuple[str, ...]
    custom_parts: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class BomFileEntry:
    """BOM 行下的一个文件核对结果。"""

    path: str
    status: str
    recorded_sha: str | None
    actual_sha: str | None
    detail: str | None


@dataclass(frozen=True)
class BomRow:
    """实做 BOM 的一行：生成基座、外壳、标准件、专用件、装配清单或无归属文件。"""

    part_id: str | None
    category: str
    name: str
    slot_id: str | None
    rev: int | None
    status: str
    files: tuple[BomFileEntry, ...]


@dataclass(frozen=True)
class BlueprintCheckReport:
    """check 的结果。"""

    ok: bool
    blueprint_rev_id: str
    project_dir: Path
    parts_updated: tuple[str, ...]
    bom: tuple[BomRow, ...]
    summary: Mapping[str, int]


@dataclass(frozen=True)
class AssemblyErrorItem:
    """装配门禁的一条错误：阶段、错误码、涉及的实体/列/组件及原因。"""

    code: str
    stage: str
    entity: str | None
    column: str | None
    component: str | None
    reason: str


@dataclass(frozen=True)
class ColumnRequirement:
    """组件声明的一个所需列。"""

    name: str
    type: str
    required: bool
    access: str


@dataclass(frozen=True)
class ComponentDeclaration:
    """组件的装配声明（来自其 attrs）。"""

    part_id: str
    name: str
    version: int
    requires_columns: tuple[ColumnRequirement, ...]
    requires_context: tuple[str, ...]
    owned_tables: tuple[str, ...]
    has_declaration: bool


# ---------------------------------------------------------------------------
# 摘要函数
# ---------------------------------------------------------------------------

_BLUEPRINT_JSON = "blueprint.json"


def _file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_tree_sha(root: Path) -> str:
    """返回模板目录的规范化摘要：canonical_sha256({POSIX 相对路径: 文件字节 sha256})。

    - 按 is_runtime_artifact_path 跳过运行产物（__pycache__、.venv、*.pyc 等）。
    - 遍历不跟随链接；root 本身或树内任一文件、目录是符号链接即报错。
    - root 缺失、不是目录、不可读，或其中任一文件不可读，抛 BlueprintLoadError。
    """
    root = Path(root)
    if os.path.islink(root):
        raise BlueprintLoadError(f"模板目录不得是符号链接：{root}")
    if not root.is_dir():
        raise BlueprintLoadError(f"模板目录缺失或不是目录：{root}")

    def _on_walk_error(exc: OSError) -> None:
        raise BlueprintLoadError(f"模板目录不可读：{exc.filename or root}") from exc

    digests: dict[str, str] = {}
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_walk_error):
        count += len(dirnames) + len(filenames)
        if count > _LIMIT:
            raise BlueprintLoadError("模板目录条目过多")
        here = Path(dirpath)
        for name in (*dirnames, *filenames):
            if re.search(r"[\ud800-\udfff]", name):
                raise BlueprintLoadError("模板路径无法编码")
            child = here / name
            if os.path.islink(child):
                raise BlueprintLoadError(f"模板目录含符号链接：{child}")
        for name in filenames:
            path = here / name
            rel = path.relative_to(root).as_posix()
            if is_runtime_artifact_path(rel):
                continue
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise BlueprintLoadError(f"模板文件不可读：{path}") from exc
            digests[rel] = _file_sha256(data)
    return canonical_sha256(digests)


def _require_plain_dir(base: Path) -> None:
    if os.path.islink(base):
        raise BlueprintLoadError(f"蓝图目录不得是符号链接：{base}")
    if not base.is_dir():
        raise BlueprintLoadError(f"蓝图目录缺失：{base}")


def _checked_segments(rel: str) -> tuple[str, ...]:
    """校验 shell_files 中的一条路径，返回其路径段。越界即报错。"""
    if not isinstance(rel, str):
        raise BlueprintLoadError(f"shell_files 条目须为字符串：{rel!r}")
    if rel == "" or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        raise BlueprintLoadError(f"shell_files 路径非法或越界：{rel!r}")
    if re.search(r"[\ud800-\udfff]", rel):
        raise BlueprintLoadError("路径无法编码")
    segments = tuple(rel.split("/"))
    if any(seg in ("..", ".", "") for seg in segments):
        raise BlueprintLoadError(f"shell_files 路径非法或越界：{rel!r}")
    return segments


def _read_plain_file(base: Path, segments: Sequence[str]) -> bytes:
    """沿 base 逐段拼接路径，任一层是链接即报错；缺失或不可读亦报错。"""
    cur = base
    for seg in segments:
        cur = cur / seg
        if os.path.islink(cur):
            raise BlueprintLoadError(f"蓝图路径含符号链接：{cur}")
    if not cur.is_file():
        raise BlueprintLoadError(f"蓝图文件缺失：{cur}")
    try:
        return cur.read_bytes()
    except OSError as exc:
        raise BlueprintLoadError(f"蓝图文件不可读：{cur}") from exc


def compute_shell_sha(blueprint_dir: Path) -> str:
    """返回蓝图外壳摘要：canonical_sha256({相对路径: sha256})。

    范围恰为 blueprint.json 加其 shell_files 列出的文件；shell_files 路径按字面使用，
    <pkg> 不展开。清单缺失或损坏（含 shell_files 不是字符串列表）、所列文件缺失、
    路径越界（绝对路径、..、反斜杠、NUL）或任一层是链接，均抛 BlueprintLoadError。
    """
    base = Path(blueprint_dir)
    _require_plain_dir(base)

    manifest_bytes = _read_plain_file(base, (_BLUEPRINT_JSON,))
    try:
        data = json.loads(manifest_bytes.decode("utf-8"))
    except ValueError as exc:
        raise BlueprintLoadError(f"blueprint.json 损坏：{exc}") from exc
    if not isinstance(data, dict):
        raise BlueprintLoadError("blueprint.json 顶层须为对象")
    shell_files = data.get("shell_files")
    if not isinstance(shell_files, list) or not all(isinstance(x, str) for x in shell_files):
        raise BlueprintLoadError("blueprint.json 的 shell_files 须为字符串列表")

    digests: dict[str, str] = {_BLUEPRINT_JSON: _file_sha256(manifest_bytes)}
    for rel in shell_files:
        segments = _checked_segments(rel)
        digests[rel] = _file_sha256(_read_plain_file(base, segments))
    return canonical_sha256(digests)


_OUTSIDE = "蓝图外新增"
_METADATA = ("BLUEPRINT.json", "CONTRACT.json")
_LIMIT = 100000
# 对账只忽略约定列出的名字，不沿用范围更宽的 is_runtime_artifact_path。
_CHECK_IGNORED = {".venv", "__pycache__", ".pytest_cache"}
_DB_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal")


def publish_lock_path(project_dir: Path) -> Path:
    """发布锁文件路径：项目目录的父目录下，名含项目绝对路径的 sha256。只计算路径，不建文件。"""
    resolved = project_dir.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()
    return resolved.parent / (".complib-lock-" + digest + ".lock")


def _require(condition, message):
    if not condition:
        raise BlueprintValidationError(message)


def _text(value):
    _require(isinstance(value, str) and value.strip() and not re.search(r"[\ud800-\udfff\0]", value),
             f"须为可编码的非空字符串：{value!r}")
    return value


def _positive(n):
    return type(n) is int and n > 0


def _digest(s):
    return isinstance(s, str) and re.fullmatch("[a-f0-9]{64}", s)


def _relative(s):
    try:
        _checked_segments(s)
    except BlueprintLoadError as exc:
        raise BlueprintValidationError(f"相对路径非法：{s!r}") from exc
    return s


def _segment(s):
    _require("/" not in _relative(s), "须为单一路径段")
    return s


def _sequence(items):
    _require(isinstance(items, Sequence) and not isinstance(items, (str, bytes)), "须为序列")
    return items


def _expand(path, pkg):
    return "/".join(pkg if s == "<pkg>" else s for s in path.split("/"))


def _json_bytes(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _load(raw):
    try:
        data = json.loads(raw.decode())
        if not isinstance(data, dict):
            raise ValueError("须为对象")
        _json_bytes(data)
        return data
    except (ValueError, RecursionError) as exc:
        raise BlueprintLoadError(f"蓝图 JSON 损坏：{exc}") from exc


def _revision(config, rid):
    _, model = registry.load_part_model(config)
    rev = model.revisions.get(rid) if isinstance(rid, str) else None
    if rev is None:
        raise PartNotFoundError(f"修订不存在：{rid!r}")
    return model, rev


def _directory(config, root, name, version):
    base = Path(root) if root is not None else config.complib_dir.parent / "blueprints"
    _segment(name)
    _require_plain_dir(base)
    base /= name
    _require_plain_dir(base)
    base /= str(version)
    _require_plain_dir(base)
    return base


def _slot(obj):
    def strings(key, validate):
        return tuple(validate(x) for x in _sequence(obj[key]))
    return CustomPartSlot(_text(obj["id"]), _text(obj["mount_point"]),
                          strings("allowed_uses", _text), strings("forbidden", _text),
                          strings("default_paths", _relative))


def _names(items):
    names = tuple(_text(x) for x in _sequence(items))
    _require(names and len(names) == len(set(names)), "须为非空且不重复的字符串列表")
    return names


def _interfaces(value):
    """base_interfaces：{接口名: 正整数版本}，bool 不算整数。"""
    _require(isinstance(value, dict), "base_interfaces 须为对象")
    for name, version in value.items():
        _text(name)
        _require(_positive(version), f"接口版本须为正整数：{name}")
    return dict(value)


def _manifest(base):
    data = _load(_read_plain_file(base, (_BLUEPRINT_JSON,)))
    try:
        _require(_positive(data["schema"]) and data["schema"] in (1, 2, 3)
                 and _positive(data["version"]) and _positive(data["slots_api"]), "清单版本非法")
        files = tuple(_relative(x) for x in _sequence(data["shell_files"]))
        _require(len(files) == len(set(files)) and data["smoke_test"] in files, "外壳文件或冒烟路径非法")
        _require("<pkg>/__init__.py" in files, "外壳缺少 <pkg>/__init__.py")
        _require("<pkg>/slots.py" not in files, "slots.py 只能来自基座桩")
        modules = tuple(_sequence(data["initial_modules"]))
        _require(modules, "缺少初始模块")
        for m in modules:
            _text(m["name"])
            _require(_sequence(m["provides"]), "模块缺少 provides")
            for interface in m["provides"]:
                _text(interface["name"])
                _text(interface["signature"])
            for use in _sequence(m.get("uses", [])):
                _text(use["ref"])
                _text(use["signature"])
        wiring = _slot(data["wiring_slot"])
        slots = tuple(_slot(s) for s in _sequence(data["slots"]))
        _require(wiring.id == "wiring" and len(wiring.default_paths) == 1
                 and "*" not in wiring.default_paths[0], "装配位须为 wiring 和单一固定路径")
        _require(len({s.id for s in (*slots, wiring)}) == 1 + len(slots), "预留位重复")
        _require(all(s.id != _OUTSIDE for s in slots), "预留位不能使用蓝图外新增")
        components, component_path, operations = (), None, ()
        interfaces: dict[str, int] = {}
        if data["schema"] in (2, 3):
            components = _names(data["default_entity_components"])
            operations = _names(data["default_operations"])
            component_path = _relative(data["component_manifest_path"])
            _require(component_path not in (*files, "<pkg>/slots.py", "model.entity", *_METADATA),
                     "组件清单路径与其他锁定文件冲突")
            _require(wiring.default_paths[0] in files, "外壳缺少装配位初稿")
        if data["schema"] == 3:
            _require("base_interfaces" in data, "schema=3 缺少 base_interfaces")
            interfaces = _interfaces(data["base_interfaces"])
            _require(interfaces.get("slots") == data["slots_api"],
                     "base_interfaces 须含 slots，且版本等于 slots_api")
            _require("app" not in data or isinstance(data["app"], dict), "app 须为对象")
        return BlueprintManifest(data["schema"], _segment(data["name"]), data["version"],
                                 data["slots_api"], files, data["smoke_test"], modules, wiring, slots,
                                 components, component_path, operations, interfaces)
    except (KeyError, TypeError, AttributeError) as exc:
        raise BlueprintValidationError(f"清单字段非法：{exc}") from exc


def _base_bytes(path, api=None):
    path = Path(path) if path is not None else DEFAULT_BASE_SLOTS
    try:
        spec = conformance.inspect_base_slots(path)
    except conformance.BaseLoadError as exc:
        raise BlueprintLoadError(str(exc)) from exc
    _require(api is None or spec.slots_api == api, "SLOTS_API 不符")
    raw = _read_plain_file(path.parent, (path.name,))
    if _file_sha256(raw) != spec.sha256:
        raise BlueprintLoadError("读取期间桩已改变")
    return raw


def _published(config, model, rev, root):
    attrs = rev.attrs
    _require(rev.state == "released" and not rev.has_code, "须为已发布的无代码修订")
    _require(_digest(attrs.get("shell_sha")) and _digest(attrs.get("generator_template_sha"))
             and _positive(attrs.get("slots_api")), "蓝图发布字段非法")
    name = model.masters[rev.master_id].name
    base = _directory(config, root, name, rev.rev)
    m = _manifest(base)
    _require((m.name, m.version, m.slots_api) == (name, rev.rev, attrs["slots_api"]), "蓝图身份不符")
    _require(compute_shell_sha(base) == attrs["shell_sha"], "外壳摘要不符")
    return base, m


def load_blueprint_manifest(config: ComplibConfig, blueprint_rev_id: str, *,
                            blueprints_dir: Path | None = None,
                            base_slots_path: Path | None = None) -> tuple[PartRevision, Path, BlueprintManifest]:
    model, rev = _revision(config, blueprint_rev_id)
    base, m = _published(config, model, rev, blueprints_dir)
    _base_bytes(base_slots_path, m.slots_api)
    return rev, base, m


def where_used_blueprint(config: ComplibConfig, blueprint_rev_id: str,
                         project_dirs: Sequence[Path]) -> dict[str, Any]:
    _, rev = _revision(config, blueprint_rev_id)
    _require(not rev.has_code, "不是无代码装配件")
    return assembly.where_used_full(config, "master", rev.master_id, project_dirs,
                                    target_rev_id=blueprint_rev_id)


# 两个通配自动机同步前进。星号可空转到下一位置，或消费一个符号并留在原位。
# 外层符号是路径段，内层符号是字符。末段 ** 至少要有一个文件名。
def _intersect(a, b, star, compatible, literal=False):
    pending = [(0, 0)]
    seen = set()
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(a) and j == len(b):
            return True
        x = i < len(a) and a[i] == star
        y = not literal and j < len(b) and b[j] == star
        if x:
            pending.append((i+1, j))
        if y:
            pending.append((i, j+1))
        if i < len(a) and j < len(b) and (x or y or compatible(a[i], b[j])):
            pending.append((i + (not x), j + (not y)))
    return False


def _overlap(left, right, *, literal=False):
    a, b = left.split("/"), right.split("/")
    if a[-1] == "**":
        a.append("*")
    if not literal and b[-1] == "**":
        b.append("*")
    def matches(x, y):
        if "*" not in x and (literal or "*" not in y):
            return x == y
        return _intersect(x, y, "*", str.__eq__, literal)
    return _intersect(a, b, "**", matches, literal)


def _validate_paths(paths, locked=(), pkg=None):
    for a, b in combinations(paths, 2):
        _require(not _overlap(a, b), f"路径重叠：{a}、{b}")
    for a in paths:
        for b in (*_METADATA, "model.entity", *locked):
            _require(not _overlap(a, b, literal=True), f"路径命中锁定文件：{b}")
        reserved = ["_lib/**", ".venv/**"]
        if pkg is not None:
            reserved.append(f"{pkg}/_lib/**")
        for pattern in reserved:
            _require(not _overlap(a, pattern), f"路径命中保留区域：{pattern}")


def _inputs(items):
    result, seen, paths = [], set(), []
    for item in _sequence(items):
        if isinstance(item, Mapping):
            try:
                item = CustomPartInput(**item)
            except TypeError as exc:
                raise BlueprintValidationError("专用件字段非法") from exc
        _require(isinstance(item, CustomPartInput), "专用件须为对象")
        slot = _OUTSIDE if item.slot_id is None else _text(item.slot_id)
        patterns = tuple(_relative(p) for p in _sequence(item.paths))
        if slot == _OUTSIDE:
            _require(patterns, "蓝图外新增须指定路径")
        else:
            _require(slot != "wiring" and slot not in seen, "装配位不可占用或重复使用")
            seen.add(slot)
        paths.extend(patterns)
        result.append(CustomPartInput(_text(item.name), _text(item.spec), slot, patterns))
    _validate_paths(paths)
    return result


def _parts(m, inputs, pkg, locked):
    slots = {s.id: s for s in (m.wiring_slot, *m.slots)}
    items = [CustomPartInput("装配粘合", "挂载实体和组件", "wiring"), *inputs]
    result, paths = [], []
    for i, item in enumerate(items, 1):
        _require(item.slot_id in slots or item.slot_id == _OUTSIDE, f"未知预留位：{item.slot_id}")
        patterns = [_expand(p, pkg) for p in item.paths or slots[item.slot_id].default_paths]
        _require(patterns, "专用件缺少路径")
        paths.extend(patterns)
        result.append(dict(part_no=f"P{i:03}", name=item.name, spec=item.spec,
                           slot_id=item.slot_id, paths=patterns))
    _validate_paths(paths, locked, pkg)
    return result


def _scan(root, *, generated=False):
    files, links, pending = {}, set(), [root]
    count = 0
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for e in entries:
                count += 1
                if count > _LIMIT:
                    raise BlueprintLoadError("目录条目过多")
                path = Path(e.path)
                rel = path.relative_to(root).as_posix()
                if re.search(r"[\ud800-\udfff]", rel):
                    raise BlueprintLoadError("文件路径无法编码")
                if not generated and (rel == ".venv" or _is_tx_name(rel)):
                    continue
                if e.is_symlink():
                    links.add(rel)
                elif not generated and rel == ".git" and (
                        e.is_dir(follow_symlinks=False) or e.is_file(follow_symlinks=False)):
                    continue
                elif is_runtime_artifact_path(rel) if generated else e.name in _CHECK_IGNORED:
                    continue
                elif e.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif not e.is_file(follow_symlinks=False):
                    raise BlueprintLoadError(f"非常规文件：{rel}")
                elif generated or (rel not in _METADATA and not rel.endswith(_DB_SUFFIXES)):
                    files[rel] = path.read_bytes()
    return files, links


def _render(root, python, text):
    with tempfile.TemporaryDirectory() as tmp:
        model = Path(tmp) / "model.entity"
        out = Path(tmp) / "out"
        model.write_bytes(text.encode())
        # gen/tpl.py 的位置参数顺序是 set, entity_file。
        cmd = [python, "-m", "gen", "tpl", "render", "pybase", model, "--project", "--out", out]
        try:
            proc = subprocess.run(cmd, cwd=root, capture_output=True,
                                  env={**os.environ, "PYTHONDONTWRITEBYTECODE":"1"})
        except OSError as exc:
            raise BlueprintGeneratorError(str(exc)) from exc
        if proc.returncode or not out.is_dir() or out.is_symlink():
            raise BlueprintGeneratorError("生成失败：" + (proc.stderr or proc.stdout).decode(errors="replace")[-1500:])
        files, links = _scan(out, generated=True)
        packages = [p.split("/")[0] for p in files if p.count("/") == 1
                    and p.endswith("/install.py") and p != "tests/install.py"]
        if links or len(packages) != 1 or not packages[0].isidentifier():
            raise BlueprintGeneratorError(f"生成目录含链接或包不唯一：{packages}")
        files["model.entity"] = text.encode()
        return packages[0], files


def _shell(base, m, pkg, slots):
    files = {}
    for path in m.shell_files:
        rel = _expand(path, pkg)
        _require(rel not in files and rel not in (*_METADATA, "model.entity")
                 and not rel.startswith(f"{pkg}/_lib/") and not is_runtime_artifact_path(rel),
                 f"外壳路径冲突：{rel}")
        files[rel] = _read_plain_file(base, _checked_segments(path)).replace(b"__PKG__", pkg.encode())
    files[f"{pkg}/slots.py"] = slots
    return files


def _split_shell(m, pkg, files):
    """schema>=2 的 shell_files 含装配位初稿。初稿不属于锁定层，从外壳中取出。"""
    return files.pop(_expand(m.wiring_slot.default_paths[0], pkg)) if m.schema >= 2 else None


def _locked_patterns(m):
    """锁定外壳的清单路径（<pkg> 未展开）。"""
    wiring = m.wiring_slot.default_paths[0]
    files = tuple(p for p in m.shell_files if m.schema == 1 or p != wiring)
    return (*files, "<pkg>/slots.py", *((m.component_manifest_path,) if m.schema >= 2 else ()))


def _shas(files):
    return {k: _file_sha256(v) for k, v in files.items()}


def _generated_tables(generated, pkg, *fields):
    """从生成的 install.py 静态读出 TABLES，每表取 fields 各项。"""
    try:
        tree = ast.parse(generated[f"{pkg}/install.py"])
        tables = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "TABLES" for t in n.targets))
        return [tuple(t[field] for field in fields) for t in tables]
    except (StopIteration, KeyError, SyntaxError, ValueError, TypeError) as exc:
        raise BlueprintGeneratorError("生成的 TABLES 非法") from exc


def _table_names(generated, pkg):
    return [name for name, in _generated_tables(generated, pkg, "name")]


def _generated_app(generated, pkg, operations):
    """生成层按实体注册的应用级项，写法同声明的 app。与 install.py 的 _route、错误出口一致。

    实体表由生成层自己建，按实体表参与查重，不列入 schema_tables。
    """
    routes, endpoints, handlers = [], [], ["NotFoundError", "InvalidInputError"]
    for name, kinds, exists in _generated_tables(generated, pkg, "name", "kinds", "exists"):
        base = f"/api/{name}"
        item = base + "".join(f"/<pybase_bool_key:k{i}>" if kind == "bool" else f"/<k{i}>"
                              for i, kind in enumerate(kinds))
        rules = {"list": ["GET", base], "create": ["POST", base], "one": ["GET", item],
                 "update": ["PUT", item], "delete": ["DELETE", item]}
        for op in operations:
            _require(op in rules, f"生成层不支持的操作：{op}")
            routes.append(rules[op])
            endpoints.append(f"pybase_{name}_{op}")
        handlers.append(exists)
    return {"routes": routes, "endpoints": endpoints, "error_handlers": handlers}


def _architecture(m, names):
    modules = []
    for mod in m.initial_modules:
        template = json.dumps(mod, ensure_ascii=False)
        if "<entity>" in template:
            modules.extend(json.loads(template.replace("<entity>", name)) for name in names)
        else:
            modules.append(mod)
    return {"modules": modules}


_HOOKS = b'''

def plug_components(app):
    from . import slots
    from ._lib import login_required, owner_scope, stamp
    from importlib import import_module

    slots.plug(app, login_required.install)
    for mount_info in MOUNTS:
        name = mount_info["entity"]
        columns = import_module("." + name, __package__).COLUMNS
        if "user_id" in columns:
            slots.plug(app, owner_scope.install, entities=[name])
        if "created_at" in columns:
            slots.plug(app, stamp.install, entities=[name])


def after_install(app):
    pass
'''


def _write_new(root, rel, raw):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(raw)


# 只追加到临时副本的 conftest.py。python_files 可自定义，仅按文件名删测试不够。
_ONLY_SMOKE = '''

import os as _bp_os
import pytest as _bp_pytest


@_bp_pytest.hookimpl(specname="pytest_collection_modifyitems", tryfirst=True)
def pytest_bp_only_smoke(items):  # pytest 只登记 pytest_ 开头的函数
    smoke = _bp_os.path.realpath(_bp_os.path.join(_bp_os.path.dirname(__file__), {smoke!r}))
    items[:] = [i for i in items if _bp_os.path.realpath(i.path) == smoke]
'''


def _smoke(project, smoke):
    report = None
    try:
        report = runner.run_project_tests(project)
        if report.failed or report.errors or report.passed + report.skipped < 1:
            raise BlueprintSmokeTestError("项目测试失败：" + report.stdout, project, report)
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "project"
            def ignore(directory, names):
                return [n for n in names if is_runtime_artifact_path(n) or
                        ((n.startswith("test_") and n.endswith(".py") or n.endswith("_test.py"))
                         and (Path(directory)/n).relative_to(project).as_posix() != smoke)]
            shutil.copytree(project, copy, ignore=ignore, symlinks=True)
            with (copy / "conftest.py").open("a", encoding="utf-8") as f:
                f.write(_ONLY_SMOKE.format(smoke=smoke))
            report = runner.run_project_tests(copy)
            if report.failed or report.errors or report.passed < 1:
                raise BlueprintSmokeTestError("独立冒烟失败：" + report.stdout, project, report)
        return report
    except (runner.RunnerExecutionError, OSError) as exc:
        raise BlueprintSmokeTestError(str(exc), project, report) from exc


def _entity_text(paths):
    _require(_sequence(paths), "实体文件不能为空")
    chunks = []
    for path in paths:
        try:
            value = Path(path).read_bytes().decode("utf-8")
        except (TypeError, ValueError, OSError) as exc:
            raise BlueprintValidationError(f"实体输入错误：{exc}") from exc
        chunks.append(value if value.endswith("\n") else value + "\n")
    return "".join(chunks)


def _generator(root, python):
    root = Path(root) if root is not None else DEFAULT_GENERATOR_ROOT
    python = Path(python if python is not None else sys.executable).absolute()
    return root, python, compute_tree_sha(root / "gen/templates/pybase")


def instantiate(config: ComplibConfig, *, blueprint_rev_id: str, entity_files: Sequence[Path],
                target_dir: Path, extra_root_rev_ids: Sequence[str] = (),
                custom_parts: Sequence[CustomPartInput | Mapping[str, Any]] = (),
                entity_components: Mapping[str, Any] | None = None, reassemble: bool = False,
                blueprints_dir: Path | None = None, base_slots_path: Path | None = None,
                generator_root: Path | None = None, generator_python: Path | None = None,
                venv_source: Path | None = None) -> InstantiateResult:
    model, rev = _revision(config, blueprint_rev_id)
    extras = sorted({_text(r) for r in _sequence(extra_root_rev_ids)} - {blueprint_rev_id})
    for rid in extras:
        if rid not in model.revisions:
            raise PartNotFoundError(f"额外根修订不存在：{rid!r}")
    text = _entity_text(entity_files)
    inputs = _inputs(custom_parts)
    try:
        target = Path(os.path.abspath(target_dir))
        _text(str(target))
        lib = config.complib_dir
        protected = (lib, lib.parent if lib.name == "components" else lib,
                     blueprints_dir or lib.parent / "blueprints", generator_root or DEFAULT_GENERATOR_ROOT)
        _require(not any(target.resolve().is_relative_to(Path(d).resolve()) for d in protected),
                 "目标在受保护目录内")
    except (ValueError, TypeError, RuntimeError, OSError) as exc:
        raise BlueprintValidationError(f"目标路径非法：{exc}") from exc

    # 任一来源缺失时，另一来源能证实的发布摘要错误仍优先。
    try:
        base, m = _published(config, model, rev, blueprints_dir)
    except BlueprintLoadError:
        _, _, template_sha = _generator(generator_root, generator_python)
        _require(template_sha == rev.attrs["generator_template_sha"], "生成器模板摘要不符")
        raise
    root, python, template_sha = _generator(generator_root, generator_python)
    _require(template_sha == rev.attrs["generator_template_sha"], "生成器模板摘要不符")
    _require(m.schema >= 2 or (entity_components is None and not reassemble),
             "schema=1 的蓝图不支持 entity_components 和 reassemble")
    _parts(m, inputs, "<pkg>", _locked_patterns(m))
    slots = _base_bytes(base_slots_path, m.slots_api)
    venv = Path(venv_source if venv_source is not None else sys.prefix).absolute()
    if not venv.is_dir() or (venv_source is None and sys.prefix == sys.base_prefix):
        raise BlueprintLoadError(f"虚拟环境不存在：{venv}")
    if not python.is_file() or not (root / "gen/__main__.py").is_file():
        raise BlueprintLoadError("生成器或解释器缺失")
    job = _Job(config, rev, base, m, text, inputs, target, extras, entity_components, slots,
               root, python, template_sha, venv, blueprints_dir, base_slots_path)
    if m.schema >= 2:
        return _instantiate_v2(job, reassemble)
    if os.path.lexists(target):
        raise BlueprintTargetExistsError(f"目标已存在：{target}")
    with _publish_lock(target):
        _clean_stages(target)
        return _instantiate_v1(job, model)


@dataclass(frozen=True)
class _Job:
    """instantiate 前置检查通过后的全部输入。"""

    config: ComplibConfig
    rev: PartRevision
    base: Path
    m: BlueprintManifest
    text: str
    inputs: list[CustomPartInput]
    target: Path
    extras: list[str]
    entity_components: Mapping[str, Any] | None
    slots: bytes
    root: Path
    python: Path
    template_sha: str
    venv: Path
    blueprints_dir: Path | None
    base_slots_path: Path | None

    def require_unchanged(self):
        if (compute_shell_sha(self.base) != self.rev.attrs["shell_sha"]
                or compute_tree_sha(self.root / "gen/templates/pybase") != self.template_sha):
            raise BlueprintValidationError("构建期间模板已改变")


def _instantiate_v1(job, model):
    config, rev, m, target, extras = job.config, job.rev, job.m, job.target, job.extras
    try:
        os.mkdir(target)
    except FileExistsError as exc:
        raise BlueprintTargetExistsError(f"目标已存在：{target}") from exc
    except OSError as exc:
        raise BlueprintIOError(str(exc), target) from exc

    try:
        pkg, generated = _render(job.root, job.python, job.text)
        shell = _shell(job.base, m, pkg, job.slots)
        job.require_unchanged()
        wiring = _expand(m.wiring_slot.default_paths[0], pkg)
        draft = generated.pop(f"{pkg}/wiring.py", None)
        if draft is None:
            raise BlueprintGeneratorError("缺少 wiring.py 初稿")
        for path in shell:
            generated.pop(path, None)
        parts = _parts(m, job.inputs, pkg, (*generated, *shell))
        for path, raw in (generated | shell).items():
            _write_new(target, path, raw)
        (target / pkg / "_lib").mkdir(exist_ok=True)
        contract = dict(lib=[], architecture=_architecture(m, _table_names(generated, pkg)),
                        blueprint=dict(blueprint_rev_id=rev.rev_id, parts=parts))
        _write_new(target, "CONTRACT.json", _json_bytes(contract))
        assembly.assemble_project(config, target, [rev.rev_id, *extras])
        asm = assembly.load_project_assembly(target)
        standards = [dict(part_id=pid, rev_id=model.aliases[pid], files=part["files"])
                     for pid, part in asm.manifest["parts"].items()]
        draft += _HOOKS
        _write_new(target, wiring, draft)
        for i, part in enumerate(parts):
            part.update(rev=1, files={wiring: _file_sha256(draft)} if i == 0 else {})
        (target / ".venv").symlink_to(job.venv, target_is_directory=True)
        doc = _document(job, pkg, extras, generated, shell, standards, parts)
        _write_new(target, "BLUEPRINT.json", _json_bytes(doc))
    except BaseException as exc:
        cleanup = None
        try:
            shutil.rmtree(target)
        except BaseException as err:
            cleanup = str(err)
            if hasattr(exc, "add_note"):
                exc.add_note(f"清理失败：{err}")
        if isinstance(exc, OSError):
            raise BlueprintIOError(str(exc), Path(exc.filename or target), cleanup) from exc
        raise
    report = _smoke(target, _expand(m.smoke_test, pkg))
    return InstantiateResult(target, rev.rev_id, pkg, target / "BLUEPRINT.json",
                             target / "CONTRACT.json", report, tuple(asm.design_bom), tuple(parts))


def _record_schema(m):
    """项目记录的 schema：蓝图清单为 3 时仍写 2。"""
    return min(m.schema, 2)


def _document(job, pkg, extras, generated, shell, standards, parts):
    """BLUEPRINT.json 的内容（记录 schema=2 另补 inputs 字段）。"""
    rev, m, text = job.rev, job.m, job.text
    return dict(schema=_record_schema(m), blueprint_rev_id=rev.rev_id, blueprint_master_id=rev.master_id,
                blueprint_name=m.name, blueprint_version=m.version, slots_api=m.slots_api,
                generator_template_sha=job.template_sha, shell_template_sha=rev.attrs["shell_sha"],
                inputs=dict(entity_text=text, entity_sha=_file_sha256(text.encode()),
                            extra_root_rev_ids=extras, bindings_sha=canonical_sha256(extras),
                            base_slots_sha=_file_sha256(job.slots), package_name=pkg),
                locked_files=dict(generated=_shas(generated), shell=_shas(shell)),
                standard_parts=standards, custom_parts=parts)


# ---------------------------------------------------------------------------
# 组件声明与补列（schema=2、3）
# ---------------------------------------------------------------------------

_COLUMN_NAME = "[A-Za-z][A-Za-z0-9_]*"
# 枚举需要选项，文件类字段需要上传通道，组件声明无法表达。
_COLUMN_TYPES = ("文本", "长文本", "整数", "小数", "日期", "布尔")
_ENTITY_FLAGS = ("必填", "唯一", "索引", "系统", "级联删除")


@dataclass(frozen=True)
class _EntityBlock:
    """实体文本中的一个建表实体。columns 为 {列名: (类型, 必填, 有默认值)}。"""

    name: str
    end: int
    columns: Mapping[str, tuple[str, bool, bool]]


def _entity_blocks(lines):
    """按 tools/entity.py 的行规则找出建表实体；页面实体不建表，不返回。"""
    blocks, current = [], None
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        keyword, _, rest = line.partition(" ")
        words = rest.split()
        if keyword in ("实体", "页面"):
            _require(current is None, f"第 {index + 1} 行：实体不能嵌套")
            page = keyword == "页面"
            names = words[1:] if page else words
            _require(names, f"第 {index + 1} 行：实体缺少名字")
            current = (names[0], page, {})
        elif keyword == "结束":
            _require(current is not None, f"第 {index + 1} 行：多余的「结束」")
            name, page, columns = current
            if not page:
                _require(all(b.name != name for b in blocks), f"实体重复：{name}")
                blocks.append(_EntityBlock(name, index, columns))
            current = None
        elif keyword == "字段" and current is not None and len(words) >= 2:
            i = 3 if words[1] == "枚举" and len(words) > 2 and "," in words[2] else 2
            required = default = False
            while i < len(words):
                if words[i] in _ENTITY_FLAGS:
                    required = required or words[i] == "必填"
                    i += 1
                elif words[i] in ("默认", "关联"):
                    default = default or words[i] == "默认"
                    i += 2
                else:
                    break
            current[2].setdefault(words[0], (words[1], required, default))
    _require(current is None, "实体缺少「结束」")
    _require(blocks, "实体文本中没有实体")
    return blocks


@dataclass(frozen=True)
class _LoadedDeclaration(ComponentDeclaration):
    """从组件库读出的声明，另带组合协议部分。"""

    part: part_protocol.PartDeclaration


def _parse_part(part_id, attrs):
    try:
        return part_protocol.parse_declaration(part_id, attrs)
    except part_protocol.ProtocolDeclarationError as exc:
        raise BlueprintValidationError(f"组件声明非法：{exc}") from exc


def _part(declaration):
    """组合协议声明。调用方直接构造的 ComponentDeclaration 不带协议键，按 part_id 查兼容表。"""
    if isinstance(declaration, _LoadedDeclaration):
        return declaration.part
    return _parse_part(declaration.part_id, {})


def _accepts_operations(declaration):
    return _part(declaration).operations_param is not None


def _declaration(entry):
    """从 CATALOG 原始条目读装配声明。不取 STATE 合并值，同一修订的声明才不会随库状态变化。"""
    attrs = entry.raw.get("attrs") or {}
    columns = []
    for item in _sequence(attrs.get("requires_columns", ())):
        _require(isinstance(item, Mapping) and set(item) == {"name", "type", "required", "access"}
                 and type(item["required"]) is bool and item["access"] in ("read", "write"),
                 f"{entry.part_id} 的 requires_columns 非法")
        _require(re.fullmatch(_COLUMN_NAME, _text(item["name"])),
                 f"{entry.part_id} 的列名非法：{item['name']!r}")
        columns.append(ColumnRequirement(item["name"], _text(item["type"]), item["required"], item["access"]))
    _require(len({c.name for c in columns}) == len(columns), f"{entry.part_id} 重复声明列")
    # 旧条目把自有表写在条目顶层，元素是带 table 键的对象。
    owned = attrs.get("owned_tables", entry.raw.get("owned_tables") or ())
    tables = tuple(_text(t.get("table") if isinstance(t, Mapping) else t) for t in _sequence(owned))
    # requires_base 写在条目顶层，协议按 attrs 里的键读。
    base = {} if entry.requires_base is None else {"requires_base": entry.requires_base}
    return _LoadedDeclaration(
        entry.part_id, entry.name, entry.version, tuple(columns),
        tuple(_text(c) for c in _sequence(attrs.get("requires_context", ()))), tables,
        bool({"requires_columns", "requires_context", "owned_tables"} & attrs.keys()),
        _parse_part(entry.part_id, {**attrs, **base}))


def _column_params(m, declarations):
    """{组件: {声明列: install 参数}}。列映射只对 schema=3 开放，其余为 None。"""
    if m.schema < 3:
        return None
    return {name: _part(d).column_params for name, d in declarations.items()}


def _component_options(raw, entities, known, defaults, operations, declarations, accepts, column_params):
    """校验 entity_components，返回 {实体: (停用理由, {组件: (操作或 None, 列配置)})}。

    accepts(组件名) 为该组件是否接受指定操作。
    """
    def mapping(value, what, keys=None):
        _require(isinstance(value, Mapping), f"{what} 须为对象")
        _require(keys is None or set(value) <= keys, f"{what} 含未知键")
        return value

    result = {}
    for entity, config in mapping(raw, "entity_components").items():
        _require(entity in entities, f"未知实体：{entity!r}")
        mapping(config, entity, {"disabled", "components"})
        disabled = dict(mapping(config.get("disabled", {}), "disabled"))
        chosen = {}
        for name, reason in disabled.items():
            _require(name in known, f"未知组件：{name!r}")
            _require(name in defaults, f"disabled 只能写默认组件：{name}")
            _require(reason is None or isinstance(reason, str) and not re.search(r"[\ud800-\udfff]", reason),
                     f"停用 {name} 的理由须为可编码的字符串或 null")
        for name, item in mapping(config.get("components", {}), "components").items():
            _require(name in known, f"未知组件：{name!r}")
            _require(name not in disabled, f"组件同时停用和启用：{name}")
            mapping(item, name, {"operations", "columns"})
            ops = None
            if "operations" in item:
                _require(accepts(name), f"{name} 不支持指定操作")
                ops = _names(item["operations"])
                _require(set(ops) <= set(operations), f"未知操作：{ops}")
                ops = tuple(op for op in operations if op in ops)
            columns = {c: _text(v) for c, v in mapping(item.get("columns", {}), "columns").items()}
            declaration = declarations.get(name)
            if declaration is not None and not _part(declaration).unsupported_reason:
                unknown = set(columns) - {c.name for c in declaration.requires_columns}
                _require(not unknown, f"{name} 没有声明这些列：{sorted(map(repr, unknown))}")
            # 有映射的实际列名会写进实体文本，须是合法列名；没有映射的留给补列阶段报冲突。
            for column in (column_params or {}).get(name, {}).keys() & columns.keys():
                _require(re.fullmatch(_COLUMN_NAME, columns[column]),
                         f"{name} 的实际列名非法：{columns[column]!r}")
            chosen[name] = (ops, columns)
        result[entity] = (disabled, chosen)
    return result


def _enabled(defaults, disabled, chosen):
    return [*(d for d in defaults if d not in disabled), *sorted(set(chosen) - set(defaults))]


_STAGE_CODES = {
    "dependency": "COMPONENT_DEPENDENCY_MISSING",
    "column_merge": "COLUMN_CONFLICT",
    "table_conflict": "TABLE_CONFLICT",
    "component_init": "COMPONENT_INIT_FAILED",
    "check": "CHECK_FAILED",
}


def _raise_stage(stage, code, items, cause=None):
    raise AssemblyError(f"{stage} 未通过：" + "；".join(i.reason for i in items),
                        stage=stage, code=code, errors=items, cause=cause)


def _pass_stage(stage, problems, cause=None):
    """problems 为 (实体, 列, 组件, 原因)；非空即抛 AssemblyError。"""
    if problems:
        code = _STAGE_CODES[stage]
        _raise_stage(stage, code, [AssemblyErrorItem(code, stage, *p) for p in dict.fromkeys(problems)], cause)


def _pass_issues(issues, codes):
    """dependency 阶段的协议问题；同时有多种错误码时，整体取 codes 中靠前的一个。"""
    if issues:
        code = next(c for c in codes if any(i.code == c for i in issues))
        _raise_stage("dependency", code, [
            AssemblyErrorItem(i.code, "dependency", i.entity, i.column, i.component, i.reason)
            for i in dict.fromkeys(issues)])


def merge_entity_columns(entity_text: str, entity_components: Mapping[str, Any],
                         declarations: Mapping[str, ComponentDeclaration], *,
                         default_components: Sequence[str],
                         default_operations: Sequence[str],
                         column_params: Mapping[str, Mapping[str, str]] | None = None,
                         ) -> tuple[str, dict[str, Any]]:
    """按组件声明为各实体补缺列，返回 (补后实体文本, 组件清单)。纯函数。

    缺列插在实体的「结束」行之前，其余文本逐字节保留。column_params 为
    {组件名: {声明列: install 参数名}}，只有它覆盖的声明列可以换实际列名。
    """
    _require(isinstance(entity_text, str), "实体文本须为字符串")
    defaults, operations = _names(default_components), _names(default_operations)
    lines = entity_text.splitlines(keepends=True)
    blocks = _entity_blocks(lines)
    options = _component_options(entity_components, {b.name for b in blocks},
                                 {*defaults, *declarations}, defaults, operations, declarations,
                                 lambda name: name in declarations and _accepts_operations(declarations[name]),
                                 column_params)
    problems, entities, inserts = [], {}, {}
    for block in blocks:
        disabled, chosen = options.get(block.name, ({}, {}))
        present = {name.lower(): name for name in block.columns}
        wanted, rows = {}, []
        for name in _enabled(defaults, disabled, chosen):
            _require(name in declarations, f"缺少组件声明：{name}")
            declaration = declarations[name]
            ops, columns = chosen.get(name, (None, {}))
            mapped = (column_params or {}).get(name, {})
            for need in declaration.requires_columns:
                reasons = []
                actual = columns.get(need.name, need.name)
                if actual != need.name and need.name not in mapped:
                    reasons.append(f"实际列名 {actual!r} 与声明列名不同")
                    actual = need.name
                need = replace(need, name=actual)  # 以下一律按实际列名
                if need.type not in _COLUMN_TYPES:
                    reasons.append(f"不支持的列类型：{need.type}")
                existing = present.get(need.name.lower())
                if existing is not None:
                    kind, required, default = block.columns[existing]
                    if existing != need.name:
                        reasons.append(f"与已有列 {existing} 只有大小写不同")
                    if (kind, required) != (need.type, need.required):
                        reasons.append(f"已有列为 {kind}{' 必填' if required else ''}，"
                                       f"组件要求 {need.type}{' 必填' if need.required else ''}")
                    if default:
                        reasons.append("已有列带默认值")
                first = wanted.setdefault(need.name.lower(), (need, declaration.part_id))
                if first[0] is not need:
                    if (first[0].name, first[0].type, first[0].required) != (need.name, need.type, need.required):
                        reasons.append(f"与 {first[1]} 对同一列的要求不一致")
                    if first[0].access == need.access == "write":
                        reasons.append(f"与 {first[1]} 同时写入该列")
                    elif need.access == "write":
                        wanted[need.name.lower()] = (need, declaration.part_id)
                if reasons:
                    problems.append((block.name, need.name, declaration.part_id, "；".join(reasons)))
            rows.append({"name": name, "part_id": declaration.part_id,
                         "operations": list(ops or operations),
                         "columns": {c.name: columns.get(c.name, c.name) for c in declaration.requires_columns}})
        end = lines[block.end]
        newline = end[len(end.rstrip("\r\n")):] or "\n"
        inserts[block.end] = "".join(
            f"  字段 {need.name} {need.type}{' 必填' if need.required else ''}{newline}"
            for key, (need, _) in wanted.items() if key not in present)
        entities[block.name] = {"table": block.name, "operations": list(operations),
                                "components": rows, "disabled": disabled}
    _pass_stage("column_merge", problems)
    merged = "".join(inserts.get(i, "") + line for i, line in enumerate(lines))
    return merged, {"schema": 1, "entities": entities}


def _expand_groups(model, m, by_master):
    """把默认组件里的零件组展开为叶子件。by_master 为 {master_id: 闭包内修订}。

    返回 (默认组件改为叶子名的清单, {叶子名: (from_group, owner_path)}, 组记录)。
    不在闭包的默认名原样保留，留给依赖检查报告。
    """
    named = {model.masters[mid].name: rev for mid, rev in by_master.items()}
    leaves, provenance, groups, seen = [], {}, {}, set()

    def record(revision):
        """按链接顺序先序登记本组和子组；expand_components 已排除环。"""
        if revision.has_code or revision.rev_id in seen:
            return
        seen.add(revision.rev_id)
        name = model.masters[revision.master_id].name
        names = [model.masters[link.child_master].name for link in revision.links]
        public = revision.attrs.get("public_children", [])
        _require(isinstance(public, list) and all(isinstance(x, str) and x in names for x in public),
                 f"零件组 {name} 的 public_children 须为子件名的字符串列表")
        children = [by_master[link.child_master] for link in revision.links
                    if link.child_master in by_master]
        groups[revision.rev_id] = dict(
            name=name, rev_id=revision.rev_id, public_children=list(public),
            children=[dict(name=model.masters[c.master_id].name, rev_id=c.rev_id) for c in children])
        for child in children:
            record(child)

    for name in m.default_entity_components:
        revision = named.get(name)
        if revision is None or revision.has_code:
            found = [(name, None, [name])]
        else:
            try:
                expanded = part_protocol.expand_components(
                    [name], _subtree(revision, by_master), model.masters)
            except part_protocol.ProtocolDeclarationError as exc:
                raise BlueprintValidationError(f"零件组展开失败：{exc}") from exc
            record(revision)
            found = [(c.name, c.from_group, c.owner_path.split("/")) for c in expanded]
        for leaf, group, path in found:
            if leaf not in provenance:
                leaves.append(leaf)
                provenance[leaf] = (group, path)
    return replace(m, default_entity_components=tuple(leaves)), provenance, list(groups.values())


def _subtree(revision, by_master):
    """组修订在闭包内的全部后代（含自身），{rev_id: 修订}。"""
    found, pending = {}, [revision]
    while pending:
        current = pending.pop()
        if current.rev_id not in found:
            found[current.rev_id] = current
            pending.extend(by_master[link.child_master] for link in current.links
                           if link.child_master in by_master)
    return found


def _closure_by_master(model, root, resolved):
    """{master_id: 修订}。蓝图冻结的选版优先，其余闭包修订补齐。"""
    by_master = {}
    for _, rid in sorted(root.resolved_snapshot.items()):
        revision = model.revisions[rid]
        first = by_master.setdefault(revision.master_id, revision)
        _require(revision.has_code or first.rev_id == rid, f"蓝图快照里零件组有多个修订：{first.rev_id}、{rid}")
    for revision in resolved.values():
        if revision.master_id != root.master_id:
            by_master.setdefault(revision.master_id, revision)
    return by_master


def internal_packages(groups: Sequence[Mapping[str, Any]], directly_selected: Set[str]) -> set[str]:
    """专用件不得直接 import 的内部包名（不含 _lib 前缀）。

    各组展开到的带代码子件，去掉蓝图修订直接链接和额外根直接选中的件，再去掉各组 public_children。
    groups 为 inputs.groups 结构：[{name, rev_id, public_children, children: [{name, rev_id}]}]。
    零件组本身没有代码，不在结果里；组的子件若是另一个组，只在它自己的 children 里算。
    """
    group_names = {g["name"] for g in groups}
    coded = {c["name"] for g in groups for c in g["children"]} - group_names
    public = {name for g in groups for name in g["public_children"]}
    return coded - set(directly_selected) - public


def _directly_selected(model, blueprint_rev_id, extra_rev_ids):
    """蓝图修订直接链接的件，加上额外根修订本身所指的件（按名字）。"""
    names = {model.masters[link.child_master].name for link in model.revisions[blueprint_rev_id].links}
    names.update(model.masters[model.revisions[rid].master_id].name for rid in extra_rev_ids)
    return names


def _is_test_file(rel):
    name = rel.rsplit("/", 1)[-1]
    return name == "conftest.py" or name.endswith("_test.py") or (
        name.startswith("test_") and name.endswith(".py"))


def _forbidden_imports(files, internal):
    """专用件与 wiring.py 中的越级 import，返回 {路径: 原因}，测试文件不查。语法错误也算一条原因。"""
    found = {}
    for path, raw in sorted(files.items()):
        if _is_test_file(path):
            continue
        try:
            issues = part_protocol.find_forbidden_imports({path: raw}, internal)
        except part_protocol.ProtocolDeclarationError as exc:
            found[path] = f"无法检查越级 import：{exc}"
            continue
        if issues:
            found[path] = "；".join(f"{issue.code} {issue.reason}" for issue in issues)
    return found


def _recorded_groups(config, m, inputs, blueprint_rev_id):
    """只按记录的 rev_id 读出组和子件并重新展开，与记录不一致即报错。返回 (展开结果, 来源, 内部包名)。"""
    if "groups" not in inputs:
        raise BlueprintLoadError("BLUEPRINT.json 缺少零件组记录")
    _, model = registry.load_part_model(config)
    by_master = {}
    try:
        for group in inputs["groups"]:
            for item in (group, *group["children"]):
                revision = model.revisions.get(item["rev_id"])
                if revision is None or model.masters[revision.master_id].name != item["name"]:
                    raise BlueprintLoadError(f"读不到记录的修订：{item['name']} {item['rev_id']}")
                _require(by_master.setdefault(revision.master_id, revision) == revision,
                         f"零件 {item['name']} 记录了多个修订")
        expanded, provenance, groups = _expand_groups(model, m, by_master)
    except (BlueprintValidationError, KeyError, TypeError) as exc:
        raise BlueprintLoadError(f"记录的零件组无法重做展开：{exc}") from exc
    if groups != inputs["groups"]:
        raise BlueprintLoadError("展开结果与 BLUEPRINT.json 的零件组记录不一致")
    try:
        direct = _directly_selected(model, blueprint_rev_id, inputs["extra_root_rev_ids"])
    except KeyError as exc:
        raise BlueprintLoadError(f"记录的修订不存在：{exc}") from exc
    return expanded, provenance, internal_packages(inputs["groups"], direct)


def _component_manifest(manifest, declarations, m, base, provenance, generated, pkg):
    """写盘用的组件清单。schema=1、2 的蓝图原样返回；schema=3 在原键之外追加组合信息，输出 schema=2。

    declarations 为装配闭包内的全部声明 {零件名: 声明}；generated 为生成器对补列后实体的输出。
    """
    if m.schema < 3:
        return manifest
    parts = {name: _part(d) for name, d in declarations.items()}
    entities = {}
    for entity, spec in manifest["entities"].items():
        columns = {c["name"]: c["columns"] for c in spec["components"]}
        rows = []
        for row in spec["components"]:
            part, actual = parts[row["name"]], row["columns"]
            params = {param: actual[column] for column, param in part.column_params.items() if column in actual}
            if part.operations_param is not None:
                params[part.operations_param] = row["operations"]
            # writes 写实际列名，即门禁比较写冲突时用的值。
            hooks = [{**asdict(h), "writes": [actual.get(c, c) for c in h.writes]} for h in part.hooks]
            from_group, owner_path = provenance.get(row["name"], (None, [row["name"]]))
            rows.append({**row, "from_group": from_group, "owner_path": owner_path,
                         "params": params, "hooks": hooks})
        # order_hooks 对无先后关系的挂钩按传入次序排，故先按 (组件名, 挂钩名) 排好。
        enabled = [replace(parts[name], hooks=tuple(sorted(parts[name].hooks, key=lambda h: h.name)))
                   for name in sorted(columns)]
        hook_order = {}
        for slot, component, hook in part_protocol.order_hooks(entity, enabled, columns)[0]:
            hook_order.setdefault(slot, []).append([component, hook])
        entities[entity] = {**spec, "components": rows, "hook_order": hook_order}
    sources = _app_declarations(parts.values(), m, base, generated, pkg)
    app, _ = part_protocol.merge_app(sources)  # 判重问题已在 dependency 阶段拒绝
    return {"schema": 2, "entities": entities, "app": {**asdict(app), **_app_attribution(sources)}}


def _app_declarations(parts, m, base, generated, pkg):
    """传给 merge_app 的同一批输入：外壳与生成层自带项合成一份、归属名为蓝图名，在前；组件按零件号排序。

    外壳部分读蓝图原件 blueprint.json 的 app；generated 为 None（生成失败）时只有外壳部分。
    """
    part_id = f"{m.name}@{m.version}"
    shell = _parse_part(part_id, {"app": _load(_read_plain_file(base, (_BLUEPRINT_JSON,))).get("app", {})})
    if generated is not None:
        app = asdict(shell.app)
        # prefix 只作用于外壳自己写的路由。
        app["routes"] = [[method, app["prefix"] + path] for method, path in app["routes"]]
        app["prefix"] = ""
        for key, items in _generated_app(generated, pkg, m.default_operations).items():
            app[key] = [*app[key], *items]
        shell = _parse_part(part_id, {"app": app})
    return [shell, *sorted(parts, key=lambda p: p.part_id)]


def _app_attribution(declarations):
    """合并后各应用级项的归属与实际生效的覆盖；键与胜出规则同 merge_app。"""
    unique = []
    for part in declarations:
        if part not in unique:
            unique.append(part)
    found = {kind: {} for kind in
             ("routes", "templates", "error_handlers", "before_request", "schema_tables", "endpoints")}
    for part in unique:
        for method, path in part.app.routes:
            found["routes"].setdefault(f"{method.upper()} {part.app.prefix + path}", []).append(part)
        for kind in ("templates", "error_handlers", "before_request", "endpoints"):
            for key in getattr(part.app, kind):
                found[kind].setdefault(key, []).append(part)
        for table in part.app.schema_tables:
            found["schema_tables"].setdefault(table.lower(), []).append(part)

    owners, overrides = {kind: {} for kind in found}, []
    for kind, items in found.items():
        for key, sources in items.items():
            names = {p.name for p in sources}
            winners = {w.name for w in sources
                       if all(o is w or (o.name != w.name and (kind, key, o.name) in w.overrides
                                         and (kind, key, w.name) not in o.overrides) for o in sources)}
            if len(names) > 1 and len(winners) == 1:
                winner = winners.pop()
                overrides += [[kind, key, winner, loser] for loser in names - {winner}]
                names = {winner}
            owners[kind][key] = sorted(names)
    return {"owners": owners, "overrides": sorted(overrides)}


def _dependency_problems(blocks, options, declarations, m):
    def label(name):
        return declarations[name].part_id if name in declarations else name

    def bare(part):
        return replace(part, requires_components=(), requires_context=(), unsupported_reason=None)

    parts = {name: _part(d) for name, d in declarations.items()}
    # schema=3 中按实体挂载的组件只在启用它的实体上提供上下文；闭包内其余组件视为应用级，对所有实体有效。
    # schema=2 沿用原规则：提供方在闭包内即可。
    per_entity = set() if m.schema < 3 else {
        *m.default_entity_components, *(name for _, chosen in options.values() for name in chosen)}
    app_context = {c for name, part in parts.items() if name not in per_entity for c in part.provides_context}
    problems = []
    for block in blocks:
        disabled, chosen = options.get(block.name, ({}, {}))
        for name, reason in disabled.items():
            if reason is None or not reason.strip():
                problems.append((block.name, None, label(name), f"停用默认组件 {name} 必须写明理由"))
        enabled = _enabled(m.default_entity_components, disabled, chosen)
        found = [parts[name] for name in enabled if name in parts]
        operations = {name: chosen.get(name, (None, {}))[0] or m.default_operations for name in enabled}

        def unmet(part):
            others = [bare(p) for p in found if p.name != part.name]
            return part_protocol.check_requirements(block.name, m.default_operations, [part, *others],
                                                    operations, app_context)

        for name in enabled:
            if name not in parts:
                problems.append((block.name, None, name, f"组件 {name} 不在装配闭包内"))
                continue
            problems.extend((block.name, None, i.component, i.reason)
                            for i in unmet(replace(parts[name], requires_components=())))
        # 逐条依赖检查，原因写明是谁的哪条依赖。已启用但不在闭包的，上面已经报过。
        for part in found:
            for need in part.requires_components:
                if (need.name not in enabled or need.name in parts) and unmet(
                        replace(bare(part), requires_components=(need,))):
                    problems.append((block.name, None, label(need.name),
                                     f"启用 {part.name} 时 {need.name} 必须启用"
                                     + ("并覆盖全部操作" if need.cover_operations else "")))
    return problems


def _hook_issues(blocks, options, declarations, m):
    """各实体启用组件的钩子次序与写列冲突，列名取该实体配置的实际列名。"""
    issues = []
    for block in blocks:
        disabled, chosen = options.get(block.name, ({}, {}))
        enabled = [_part(declarations[n]) for n in _enabled(m.default_entity_components, disabled, chosen)]
        issues += part_protocol.order_hooks(
            block.name, enabled, {name: columns for name, (_, columns) in chosen.items()})[1]
    return issues


def _pass_dependency(plan, m):
    """dependency 阶段，应用级判重（_pass_app）除外。前一类有错就不再检查后一类。"""
    if m.schema >= 3:
        _pass_issues(part_protocol.check_interfaces(
            m.base_interfaces, [_part(d) for d in plan.declarations.values()]), ("INTERFACE_MISMATCH",))
    _pass_stage("dependency", _dependency_problems(plan.blocks, plan.options, plan.declarations, m))
    if m.schema >= 3:
        _pass_issues(_hook_issues(plan.blocks, plan.options, plan.declarations, m),
                     ("HOOK_ORDER_CONFLICT", "WRITE_CONFLICT"))


def _merge_and_render(job, plan):
    """补列并生成，返回 (补后实体文本, 组件清单, 包名, 生成文件, 应用级同表异主问题)。

    schema=3 的应用级判重属于 dependency 阶段，却要用到生成结果，所以补列、生成的错误先留着，
    判重通过后再抛，阶段次序不变。补列失败时按原实体生成，只供判重。
    """
    m, error, component_manifest, pkg, generated, conflicts = plan.m, None, None, None, None, []
    merged = job.text
    try:
        merged, component_manifest = merge_entity_columns(
            job.text, plan.raw_options, plan.declarations, default_components=m.default_entity_components,
            default_operations=m.default_operations, column_params=_column_params(m, plan.declarations))
    except ComplibError as exc:
        if m.schema < 3:
            raise
        error = exc
    try:
        pkg, generated = _render(job.root, job.python, merged)
        if m.schema >= 3:
            _generated_app(generated, pkg, m.default_operations)
    except ComplibError as exc:
        if m.schema < 3:
            raise
        error, generated = error or exc, None
    if m.schema >= 3:
        issues = part_protocol.merge_app(_app_declarations(
            [_part(d) for d in plan.declarations.values()], m, job.base, generated, pkg))[1]
        _pass_issues([i for i in issues if i.code == "APP_DECL_DUPLICATE"], ("APP_DECL_DUPLICATE",))
        conflicts = [(i.entity, i.column, i.component, i.reason) for i in issues if i.code == "TABLE_CONFLICT"]
    if error is not None:
        raise error
    return merged, component_manifest, pkg, generated, conflicts


def _app_table_problems(declarations, tables, conflicts):
    """应用级 schema_tables 的冲突：与实体表同名，以及 merge_app 报的同表异主。"""
    entities = {t.lower(): t for t in tables}
    return [(entities[table.lower()], None, part.part_id, f"实体与组件自有表 {table.lower()} 同名")
            for part in sorted(map(_part, declarations.values()), key=lambda p: p.part_id)
            for table in part.app.schema_tables if table.lower() in entities] + conflicts


def _table_problems(declarations, tables):
    problems = []
    entities = {t.lower(): t for t in tables}
    owners = {}
    for declaration in sorted(declarations.values(), key=lambda d: d.part_id):
        for table in dict.fromkeys(t.lower() for t in declaration.owned_tables):
            if table in entities:
                problems.append((entities[table], None, declaration.part_id, f"实体与组件自有表 {table} 同名"))
            other = owners.setdefault(table, declaration.part_id)
            if other != declaration.part_id:
                problems.append((None, None, declaration.part_id, f"与 {other} 都声明了表 {table}"))
    return problems


# 在暂存项目上运行的子进程脚本。只有组件自己的导入、install 和建表语句出错才归到该组件。
_PROBE = r'''
import functools, importlib, inspect, json, os, sqlite3, sys

job_path, result_path, database = sys.argv[1:]
with open(job_path, encoding="utf-8") as f:
    job = json.load(f)
pkg, errors, seen, received = job["package"], [], [], {}


def report(component, exc):
    errors.append({"component": component, "type": type(exc).__name__, "message": str(exc)})


def structure(conn):
    return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY 1, 2").fetchall()


def inspect_component(part):
    module = importlib.import_module(pkg + "._lib." + part["name"])
    install = module.install
    if not callable(install):
        raise TypeError("install 不可调用")
    statements = getattr(module, "SCHEMA_STATEMENTS", ())
    if not isinstance(statements, (list, tuple)) or not all(isinstance(s, str) for s in statements):
        raise TypeError("SCHEMA_STATEMENTS 须为字符串的列表或元组")
    if not all(s.strip() for s in statements):
        raise ValueError("SCHEMA_STATEMENTS 含空语句")
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        states = []
        for _ in range(2):
            for statement in statements:
                conn.execute(statement)
            states.append(structure(conn))
        if states[0] != states[1]:
            raise RuntimeError("SCHEMA_STATEMENTS 第二遍执行改变了表结构")
        extra = sorted(name for kind, name, _, _ in states[0] if kind == "table"
                       and not name.lower().startswith("sqlite_") and name.lower() not in part["owned_tables"])
        if extra:
            raise RuntimeError("建了 owned_tables 未声明的表：" + ", ".join(extra))
    finally:
        conn.close()

    @functools.wraps(install)
    def traced(*args, **kwargs):
        try:
            result = install(*args, **kwargs)
        except BaseException as exc:
            seen.append((exc, part["part_id"]))
            raise
        if part["column_params"]:
            bound = inspect.signature(install).bind(*args, **kwargs)
            bound.apply_defaults()
            received.setdefault(part["part_id"], []).append({**bound.arguments, **kwargs})
        return result
    module.install = traced


def check_column_params(part):
    for wanted in part["column_params"]:
        if not any(wanted.items() <= {k: v for k, v in got.items() if isinstance(v, str)}.items()
                   for got in received.get(part["part_id"], ())):
            raise RuntimeError("install 没有收到列参数：" + json.dumps(wanted, ensure_ascii=False, sort_keys=True))


try:
    app_module = importlib.import_module(pkg + ".app")
except BaseException as exc:
    report(None, exc)
else:
    for part in job["components"]:
        try:
            inspect_component(part)
        except BaseException as exc:
            report(part["part_id"], exc)
    if not errors:
        try:
            app_module.create_app(database)
            for part in job["components"]:
                try:
                    check_column_params(part)
                except RuntimeError as exc:
                    report(part["part_id"], exc)
            db = importlib.import_module(pkg + ".db")
            store = importlib.import_module(pkg + "._lib.sqlite_store")
            conn = store.connect(database)
            try:
                before = structure(conn)
                db.init_db(conn)
                db.init_db(conn)
                if structure(conn) != before:
                    raise RuntimeError("重复执行 init_db 改变了表结构")
            finally:
                conn.close()
        except BaseException as exc:
            # 外壳可能把 install 抛出的异常包成 ConfigError，原异常在 __cause__。
            report(next((part for e, part in seen if e is exc or e is exc.__cause__), None), exc)
with open(result_path, "w", encoding="utf-8") as f:
    json.dump(errors, f)
'''
_PROBE_TIMEOUT = 60.0


def _rebuilt_exception(name, message):
    """按子进程报告的类型名和消息还原异常；非内建类型用同名类代替。"""
    base = getattr(builtins, name, None)
    if isinstance(base, type) and issubclass(base, BaseException):
        try:
            exc = base(message)
            if str(exc) == message:
                return exc
        except TypeError:
            pass
    return type(name, (Exception,), {})(message)


def _init_problems(project, pkg, declarations, column_params, *, app_tables=False):
    """在子进程里用临时库试建表、试启动。返回 (问题, 首个原异常)。

    column_params 为 {part_id: [每次挂载 install 应收到的 {参数名: 实际列名}]}。
    app_tables 为真时，app.schema_tables 声明的表也算组件自己声明过的表。
    """
    def tables(d):
        return sorted({t.lower() for t in (*d.owned_tables, *(_part(d).app.schema_tables if app_tables else ()))})

    with tempfile.TemporaryDirectory(prefix="complib_init_") as tmp:
        tmp = Path(tmp)
        job, result = tmp / "job.json", tmp / "result.json"
        job.write_text(json.dumps({"package": pkg, "components": [
            {"name": d.name, "part_id": d.part_id, "owned_tables": tables(d),
             "column_params": column_params.get(d.part_id, [])}
            for d in declarations]}), encoding="utf-8")
        cwd = tmp / "cwd"
        cwd.mkdir()
        try:
            proc = subprocess.run([sys.executable, "-B", "-c", _PROBE, job, result, tmp / "probe.db"], cwd=cwd,
                                  capture_output=True, timeout=_PROBE_TIMEOUT,
                                  env={**os.environ, "PYTHONPATH": str(project), "PYTHONDONTWRITEBYTECODE": "1"})
        except subprocess.TimeoutExpired as exc:
            return [(None, None, None, f"初始化检查超时（{_PROBE_TIMEOUT} 秒）")], exc
        if proc.returncode or not result.is_file():
            tail = proc.stderr.decode(errors="replace")[-1500:]
            exc = RuntimeError(f"初始化检查进程异常退出（{proc.returncode}）：{tail}")
            return [(None, None, None, str(exc))], exc
        errors = sorted(json.loads(result.read_bytes()), key=lambda e: e["component"] or "")
    problems = [(None, None, e["component"], f"{e['type']}: {e['message']}") for e in errors]
    return problems, _rebuilt_exception(errors[0]["type"], errors[0]["message"]) if errors else None


# ---------------------------------------------------------------------------
# 发布锁、日志与恢复
# ---------------------------------------------------------------------------

_TX = ".complib_publish_tx"
_TX_DONE = _TX + ".done-"
_JOURNAL = "journal.json"


def _hook(event: str, **info: Any) -> None:
    """测试注入点（故障注入 / 暂停）；生产中无操作。"""


def _is_tx_name(name):
    return name == _TX or name.startswith(_TX_DONE)


def _tx_names(project):
    return [n for n in os.listdir(project) if _is_tx_name(n)]


@contextmanager
def _publish_lock(project, *, shared=False, required=True):
    """持发布锁。拿不到锁文件时，required=False 则不加锁继续并产出 False。锁文件从不删除。"""
    path = publish_lock_path(project)
    fd = None
    try:
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
        except PermissionError:
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno != errno.EROFS:
                raise
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as exc:
        if required:
            raise BlueprintIOError(f"无法打开发布锁：{exc}", project) from exc
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield fd is not None
    finally:
        if fd is not None:
            os.close(fd)


def _stage_prefix(target):
    return ".complib-stage-" + hashlib.sha256(str(target.resolve()).encode()).hexdigest()[:16] + "-"


def _clean_stages(target):
    """持锁时清理本目标上次中断留下的暂存目录。"""
    prefix = _stage_prefix(target)
    try:
        for name in os.listdir(target.parent):
            if name.startswith(prefix):
                shutil.rmtree(target.parent / name)
    except OSError as exc:
        raise BlueprintIOError(f"无法清理暂存目录：{exc}", target.parent) from exc


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_durable(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())


def _replace_file(tx, target, raw, mode_from):
    """经事务目录内的临时文件原子替换 target，权限位取自 mode_from（不存在则用默认）。"""
    temp = tx / "incoming"
    _write_durable(temp, raw)
    if mode_from.is_file():
        shutil.copymode(mode_from, temp)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temp, target)
    _fsync_dir(target.parent)


def _delete_file(project, rel):
    """删文件，并收掉因此变空的父目录。"""
    path = project / rel
    path.unlink()
    parent = path.parent
    while parent != project and not os.listdir(parent):
        parent.rmdir()
        parent = parent.parent
    _fsync_dir(parent)


def _disk_sha(root, rel):
    """文件摘要；不存在为 None；路径上有链接或不是普通文件时返回不等于任何摘要的标记。"""
    path = root
    for segment in rel.split("/"):
        path = path / segment
        if path.is_symlink():
            return "链接"
    if not os.path.lexists(path):
        return None
    return _file_sha256(path.read_bytes()) if path.is_file() else "非普通文件"


def _always_verified(rel):
    """元数据与装配清单：未变化也记入日志，committed 恢复时必须核对。"""
    return rel in ("BLUEPRINT.json", "CONTRACT.json") or rel.split("/")[1:] == ["_lib", "MANIFEST.json"]


def _changed(files):
    return {rel: s for rel, s in files.items() if s["old_sha"] != s["new_sha"]}


def _save_journal(tx, journal, state):
    journal["state"] = state
    temp = tx / "journal.tmp"
    _write_durable(temp, _json_bytes(journal))
    os.replace(temp, tx / _JOURNAL)
    _fsync_dir(tx)


def _read_journal(tx):
    """返回日志；None 表示事务在写日志之前就中断。"""
    if tx.is_symlink() or not tx.is_dir():
        raise BlueprintIOError(f"事务目录异常：{tx}", tx)
    path = tx / _JOURNAL
    if not os.path.lexists(path):
        return None
    try:
        journal = _load(_read_plain_file(tx, (_JOURNAL,)))
        _require(set(journal) == {"tx_id", "mode", "state", "files", "archives_dir", "root_rev_ids", "instance_id"}
                 and journal["mode"] in ("first", "reassemble")
                 and journal["state"] in ("preparing", "applying", "committed"), "日志字段非法")
        _segment(_text(journal["tx_id"]))
        _text(journal["archives_dir"])
        _names(journal["root_rev_ids"])
        _require(journal["instance_id"] is None or isinstance(journal["instance_id"], str), "实例号非法")
        _require(isinstance(journal["files"], dict), "文件表非法")
        for rel, shas in journal["files"].items():
            _relative(rel)
            _require(isinstance(shas, dict) and set(shas) == {"old_sha", "new_sha"}
                     and all(s is None or _digest(s) for s in shas.values())
                     and (shas["old_sha"] != shas["new_sha"]
                          or shas["new_sha"] is not None and _always_verified(rel)), f"文件记录非法：{rel}")
        return journal
    except (BlueprintLoadError, BlueprintValidationError, TypeError) as exc:
        raise BlueprintIOError(f"发布日志损坏：{exc}", path) from exc


def _finish_tx(project, tx_id):
    """先原子改名再删除，中断后剩下的目录不会再被当作未完成事务。"""
    done = project / (_TX_DONE + tx_id)
    os.rename(project / _TX, done)
    _fsync_dir(project)
    _hook("cleaning")
    shutil.rmtree(done)


def _rollback(project, journal):
    """把 applying 阶段涉及的文件还原到旧状态。状态异常时零写入并保留日志。"""
    tx, files = project / _TX, _changed(journal["files"])
    odd = [rel for rel, s in files.items()
           if _disk_sha(project, rel) not in s.values()
           or s["old_sha"] is not None and _disk_sha(tx / "backup", rel) != s["old_sha"]]
    if odd:
        raise BlueprintIOError(f"文件或备份状态异常，无法回滚：{sorted(odd)}", project)
    # 先删新增再还原，避免新旧路径一边是文件、一边是目录。
    order = sorted(files, key=lambda rel: (files[rel]["old_sha"] is not None, rel))
    for index, rel in enumerate(r for r in order if _disk_sha(project, r) != files[r]["old_sha"]):
        if files[rel]["old_sha"] is None:
            _delete_file(project, rel)
        else:
            backup = tx / "backup" / rel
            _replace_file(tx, project / rel, backup.read_bytes(), backup)
        _hook("restored", index=index, path=rel)
    if any(_disk_sha(project, rel) != s["old_sha"] for rel, s in files.items()):
        raise BlueprintIOError("回滚后文件与旧状态不符", project)
    _finish_tx(project, journal["tx_id"])


def _undo_publish(project):
    """本进程内发布失败后的撤销。"""
    tx = project / _TX
    if not os.path.lexists(tx):
        return
    journal = _read_journal(tx)
    if journal is None or journal["state"] == "preparing":
        _finish_tx(project, journal["tx_id"] if journal else uuid.uuid4().hex)
        return
    if journal["state"] == "committed":
        _save_journal(tx, journal, "applying")
    _rollback(project, journal)


def _verify_published(project, journal):
    """committed 状态下核对锁定层、_lib 与两份元数据。专用件允许已被修改。"""
    record = _record(_read_plain_file(project, ("BLUEPRINT.json",)))
    prefix = record["inputs"]["package_name"] + "/_lib/"
    custom = {p for part in record["custom_parts"] for p in part["files"]}
    expected = {rel: s["new_sha"] for rel, s in journal["files"].items()
                if _always_verified(rel)
                or rel not in custom and (s["new_sha"] is not None or rel.startswith(prefix))}
    expected |= record["locked_files"]["generated"] | record["locked_files"]["shell"]
    for part in record["standard_parts"]:
        expected |= {prefix + rel: sha for rel, sha in part["files"].items()}
    odd = sorted(rel for rel, sha in expected.items() if _disk_sha(project, rel) != sha)
    if odd:
        raise BlueprintIOError(f"已发布文件与日志不符：{odd}", project)


def recover_publish_tx(project_dir: Path, *, config: ComplibConfig) -> bool:
    """处理中断的发布事务，返回是否处理过。调用方须持发布排他锁。"""
    project = Path(os.path.abspath(project_dir))
    tx = project / _TX
    try:
        found = os.path.lexists(tx)
        if found:
            journal = _read_journal(tx)
            if journal is not None and journal["archives_dir"] != os.path.abspath(config.archives_dir):
                raise BlueprintValidationError(
                    f"发布日志属于另一个库（归档目录 {journal['archives_dir']}），须用原来的库配置恢复")
            if journal is None or journal["state"] == "preparing":
                _finish_tx(project, journal["tx_id"] if journal else uuid.uuid4().hex)
            elif journal["state"] == "applying":
                _rollback(project, journal)
            else:
                try:
                    _verify_published(project, journal)
                except BlueprintLoadError as exc:
                    raise BlueprintIOError(f"已发布文件异常：{exc}", project) from exc
                key = dict(instance_id=journal["instance_id"])
                if assembly.find_assembly_archive(config, project, journal["tx_id"], **key) is None:
                    assembly.record_assembly_archive(config, project, journal["root_rev_ids"],
                                                     tx_id=journal["tx_id"], **key)
                    if assembly.find_assembly_archive(config, project, journal["tx_id"], **key) is None:
                        raise BlueprintIOError("补写归档后仍查不到记录", project)
                _finish_tx(project, journal["tx_id"])
        for name in _tx_names(project):
            shutil.rmtree(project / name)
        return found
    except OSError as exc:
        raise BlueprintIOError(f"恢复发布事务失败：{exc}", Path(exc.filename or project)) from exc


def _note(exc, text):
    if hasattr(exc, "add_note"):
        exc.add_note(text)


def _record_or_undo(config, project, journal, undo: Callable[[], None]):
    """写归档并确认。是否撤销只看按 tx_id 查到的结果，不看写归档时抛了什么。"""
    key = dict(tx_id=journal["tx_id"], instance_id=journal["instance_id"])
    error = None
    try:
        assembly.record_assembly_archive(config, project, journal["root_rev_ids"], **key)
    except BaseException as exc:
        error = exc
    try:
        found = assembly.find_assembly_archive(config, project, key["tx_id"], instance_id=key["instance_id"])
    except BaseException as exc:
        error = error or exc
        _note(error, f"无法确认归档是否写入，已保留新版项目和发布日志：{exc}")
        raise error
    if found is None:
        error = error or BlueprintIOError("归档未写入", project)
        try:
            undo()
        except BaseException as exc:
            _note(error, f"撤销失败，保留发布日志待恢复：{exc}")
        raise error


def _publish_over(config, project, journal, contents, recheck):
    """重装：日志、备份、替换、BLUEPRINT.json 最后写，再归档。contents 为 {路径: 新字节}。"""
    tx = project / _TX
    files = _changed(journal["files"])
    try:
        tx.mkdir()
        _save_journal(tx, journal, "preparing")
        for rel, shas in files.items():
            if shas["old_sha"] is not None:
                source, backup = project / rel, tx / "backup" / rel
                _write_durable(backup, source.read_bytes())
                shutil.copymode(source, backup)
        _hook("prepared")
        recheck()
        if any(s["old_sha"] is not None and _disk_sha(tx / "backup", rel) != s["old_sha"]
               for rel, s in files.items()):
            raise BlueprintConflictError("备份期间项目文件被修改")
        _save_journal(tx, journal, "applying")
        order = sorted(files, key=lambda rel: (rel == "BLUEPRINT.json", files[rel]["new_sha"] is not None, rel))
        for index, rel in enumerate(order):
            _hook("applying", index=index, path=rel)
            if files[rel]["new_sha"] is None:
                _delete_file(project, rel)
            else:
                _replace_file(tx, project / rel, contents[rel], project / rel)
        _save_journal(tx, journal, "committed")
        _hook("committed")
    except BaseException as exc:
        cleanup = None
        try:
            _undo_publish(project)
        except BaseException as err:
            cleanup = str(err)
            _note(exc, f"回滚失败，保留发布日志待恢复：{err}")
        if isinstance(exc, OSError):
            raise BlueprintIOError(str(exc), Path(exc.filename or project), cleanup) from exc
        raise
    _record_or_undo(config, project, journal, lambda: _undo_publish(project))


_RENAME_NOREPLACE = 1


def _rename_new(source, target):
    """把目录改名为尚不存在的 target。普通 rename 会覆盖空目录，故用 renameat2。"""
    libc = ctypes.CDLL(None, use_errno=True)
    code = errno.ENOSYS
    if hasattr(libc, "renameat2"):
        at_fdcwd = -100
        if libc.renameat2(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), _RENAME_NOREPLACE) == 0:
            return
        code = ctypes.get_errno()
    if code in (errno.ENOSYS, errno.EINVAL):
        # 系统或文件系统不支持时，先独占建空目录，再由 rename 原子替换它。
        try:
            os.mkdir(target)
            try:
                os.rename(source, target)
            except OSError:
                os.rmdir(target)
                raise
            return
        except FileExistsError:
            code = errno.EEXIST
    if code in (errno.EEXIST, errno.ENOTEMPTY):
        raise BlueprintTargetExistsError(f"目标已存在：{target}")
    raise OSError(code, os.strerror(code), str(target))


def _publish_new(config, project, journal, contents, venv, work, recheck):
    """首次装配：连同 committed 日志在暂存目录建好，再一次改名成为目标目录。"""
    final = work / "final"
    for rel, raw in contents.items():
        _write_durable(final / rel, raw)
    (final / ".venv").symlink_to(venv, target_is_directory=True)
    (final / _TX).mkdir()
    _save_journal(final / _TX, journal, "committed")
    for directory, _, _ in os.walk(final):
        _fsync_dir(directory)
    _hook("prepared")
    recheck()
    _rename_new(final, project)
    try:
        _fsync_dir(project.parent)
    except OSError:
        os.rename(project, final)  # 尚未归档，撤回即与装配前一致
        raise
    _hook("committed")
    _record_or_undo(config, project, journal, lambda: os.rename(project, final))


# ---------------------------------------------------------------------------
# schema=2、3 的首次装配与重装
# ---------------------------------------------------------------------------

_SAMPLE_ENTITY = "实体 sample 样例\n  字段 name 文本 名称\n结束\n"


def _project_state(project):
    """返回 (文件字节, 链接, 状态表)。状态表覆盖全部业务文件、链接目标和两份元数据。"""
    files, links = _scan(project)
    for name in _METADATA:
        if name not in links and (project / name).is_file():
            files[name] = (project / name).read_bytes()
    return files, links, _shas(files) | {rel: "链接:" + os.readlink(project / rel) for rel in links}


@dataclass(frozen=True)
class _Old:
    """重装前的项目。managed 为旧锁定层与旧 _lib 清单登记的全部路径。"""

    record: dict[str, Any]
    contract: dict[str, Any]
    manifest: bytes
    files: Mapping[str, bytes]
    links: set[str]
    state: Mapping[str, str]
    managed: set[str]


def _read_old(job):
    project = job.target
    _require_plain_dir(project)
    files, links, state = _project_state(project)
    if "BLUEPRINT.json" not in files:
        raise BlueprintLoadError(f"没有可读的 BLUEPRINT.json：{project}")
    record = _record(files["BLUEPRINT.json"])
    pkg = record["inputs"]["package_name"]
    _require(record["blueprint_master_id"] == job.rev.master_id, "项目由另一个蓝图装配")
    _require(pkg == _render(job.root, job.python, _SAMPLE_ENTITY)[0], "项目包名与蓝图生成的包名不同")

    prefix = f"{pkg}/_lib/"
    actual = {path: sha for path, sha in state.items() if path not in links and path not in _METADATA}
    locked = record["locked_files"]["generated"] | record["locked_files"]["shell"]
    damaged = [path for path, sha in locked.items() if actual.get(path) != sha]
    asm = _assembly_snapshot(project, pkg, files, links)
    rows = _standard_rows(job.config, asm, prefix, actual, set(locked))
    damaged += [e.path for row in rows for e in row.files if e.status != "一致"]
    _require(not damaged, f"锁定层或 _lib 被手改或缺失：{sorted(damaged)}")
    if (asm.contract_bytes, asm.manifest_bytes) != (files.get("CONTRACT.json"), files.get(prefix + "MANIFEST.json")):
        raise BlueprintConflictError("读取期间项目被修改")
    return _Old(record, _load(asm.contract_bytes), asm.manifest_bytes, files, links, state,
                set(locked) | {e.path for row in rows for e in row.files})


def _inherited_components(old, entities, m, declarations, accepts):
    """把旧记录换成 entity_components 的输入形式。删除的实体丢弃，新版不再声明的列配置不带过来。"""
    result = {}
    for entity, row in old.record["inputs"].get("entity_components", {}).items():
        if entity not in entities:
            continue
        components = {}
        for item in row["components"]:
            declared = declarations.get(item["name"])
            known = {c.name for c in declared.requires_columns} if declared else ()
            components[item["name"]] = {"columns": {k: v for k, v in item["columns"].items() if k in known}}
            if accepts(item["name"]):
                components[item["name"]]["operations"] = item["operations"]
        result[entity] = {"components": components, "disabled": {
            name: reason for name, reason in row["disabled"].items() if name in m.default_entity_components}}
    return result


@dataclass(frozen=True)
class _Plan:
    """五阶段之前就能确定的内容。"""

    old: _Old | None
    extras: list[str]
    staged: assembly.StagedAssembly
    revisions: Mapping[str, str]
    declarations: Mapping[str, ComponentDeclaration]
    blocks: list[_EntityBlock]
    options: Mapping[str, Any]
    raw_options: Mapping[str, Any]
    m: BlueprintManifest  # 默认组件已展开为叶子件
    provenance: Mapping[str, tuple[str | None, list[str]]]
    groups: list[dict[str, Any]]
    internal: frozenset[str] = frozenset()


def _prepare(job, exists):
    """只读：读旧项目、解析装配闭包、校验全部输入。"""
    m = job.m
    reg, model = registry.load_part_model(job.config)
    blocks = _entity_blocks(job.text.splitlines(keepends=True))
    entities = {b.name for b in blocks}
    old = _read_old(job) if exists else None
    extras = job.extras
    if old is not None and not extras:
        extras = [r for r in old.record["inputs"]["extra_root_rev_ids"] if r != job.rev.rev_id]
        for rid in extras:
            if rid not in model.revisions:
                raise PartNotFoundError(f"额外根修订不存在：{rid!r}")
    staged = assembly.stage_assembly_files(job.config, [job.rev.rev_id, *extras],
                                           previous_manifest=old.manifest if old else None)
    declarations = {e.name: _declaration(e) for e in staged.resolved_entries.values()}
    provenance, groups, internal = {}, [], frozenset()
    if m.schema >= 3:
        m, provenance, groups = _expand_groups(
            model, m, _closure_by_master(model, job.rev, staged.resolved_revisions))
        internal = frozenset(internal_packages(groups, _directly_selected(model, job.rev.rev_id, extras)))

    def accepts(name):
        # 不在闭包的组件看库中同名各版本，让它走到依赖检查，报「不在装配闭包内」。
        found = [declarations[name]] if name in declarations else [
            _declaration(b) for b in reg.catalog.blocks if b.name == name]
        return any(map(_accepts_operations, found))

    raw = job.entity_components
    if raw is None:
        raw = _inherited_components(old, entities, m, declarations, accepts) if old else {}
    options = _component_options(raw, entities, {b.name for b in reg.catalog.blocks},
                                 m.default_entity_components, m.default_operations, declarations, accepts,
                                 _column_params(m, declarations))
    if old is not None:
        pkg = old.record["inputs"]["package_name"]
        _reassembled_parts(job, old, pkg, [_expand(p, pkg) for p in _locked_patterns(m)])
        if old.record["schema"] == 1:
            wiring = old.record["custom_parts"][0]
            path = _expand(m.wiring_slot.default_paths[0], pkg)
            _require(wiring["paths"] == [path] and wiring["rev"] == 1
                     and wiring["files"] == {path: old.state.get(path)},
                     f"{path} 已被修改，不能自动换成新稿；请先还原或手工迁移")
    return _Plan(old, extras, staged, {p["part_id"]: p["rev_id"] for p in staged.standard_parts},
                 declarations, blocks, options, raw, m, provenance, groups, internal)


def _reassembled_parts(job, old, pkg, locked):
    """旧专用件原样保留，新传入的接在后面。"""
    parts = [dict(p) for p in old.record["custom_parts"]]
    for item in job.inputs:
        _require(all(p["name"] != item.name for p in parts), f"专用件名称已存在：{item.name}")
        _require(item.slot_id == _OUTSIDE or all(p["slot_id"] != item.slot_id for p in parts),
                 f"预留位已有专用件：{item.slot_id}")
    added = _parts(job.m, job.inputs, pkg, locked)[1:]
    for number, part in enumerate(added, len(parts) + 1):
        part.update(part_no=f"P{number:03}", rev=1, files={})
    parts += added
    _validate_paths([_expand(p, pkg) for part in parts for p in part["paths"]], locked, pkg)
    return parts


def _require_free(project, old, paths):
    """新增的受管路径不得压在专用件或无归属文件上。"""
    for rel in sorted(set(paths) - old.managed):
        segments = rel.split("/")
        for i in range(1, len(segments) + 1):
            head = "/".join(segments[:i])
            path = project / head
            if head in old.managed or not os.path.lexists(path):
                break
            _require(i < len(segments) and path.is_dir() and not path.is_symlink(),
                     f"新锁定路径 {rel} 被已有文件占用：{head}")


def _require_idle(config, project, contract):
    """库侧令牌（项目及其声明实例）只要不是空闲就放弃发布。"""
    instances = assembly.load_project_instances(project) if contract.get("instances") else ()
    paths = [archive.lock_file_path(config, project, instance_id=i)
             for i in (None, *(item.instance_id for item in instances))]
    tokens = store_tx.read_consistent(paths)
    busy = [path.name for path in paths if archive.lock_status(tokens[path], path) != "free"]
    if busy:
        raise BlueprintConflictError(f"项目有在途的库侧操作：{busy}")
    if instances:
        raise assembly.ProjectLoadError("声明了部署实例的项目须按实例装配，不能整体重装")


def _merged_architecture(m, old, tables):
    """换掉蓝图初始模块，保留设计者在 architecture 中追加的模块和其他键。"""
    architecture = _architecture(m, tables)
    previous = old.contract.get("architecture") if old else None
    if not isinstance(previous, dict) or not isinstance(previous.get("modules"), list):
        return architecture
    names = [b.name for b in _entity_blocks(old.record["inputs"]["entity_text"].splitlines(keepends=True))]
    generated = {mod["name"] for mod in (*architecture["modules"], *_architecture(m, names)["modules"])}
    kept = [mod for mod in previous["modules"] if not (isinstance(mod, dict) and mod.get("name") in generated)]
    return {**previous, "modules": architecture["modules"] + kept}


def _instantiate_v2(job, reassemble):
    target = job.target
    try:
        exists = os.path.lexists(target)
        if exists and not reassemble:
            raise BlueprintTargetExistsError(f"目标已存在：{target}")
        # 被拒的请求不留下锁文件：锁文件还不存在时，先不加锁检查一遍。
        # 锁文件已存在则可能有别人在发布，不加锁读到的中间状态不可信，直接到锁内检查。
        if not publish_lock_path(target).exists() and not (target.is_dir() and _tx_names(target)):
            _prepare(job, exists)
        with _publish_lock(target):
            _clean_stages(target)
            exists = os.path.lexists(target)
            if exists:
                if not reassemble:
                    raise BlueprintTargetExistsError(f"目标已存在：{target}")
                _require_plain_dir(target)
                recover_publish_tx(target, config=job.config)
            plan = _prepare(job, exists)
            tx_id = uuid.uuid4().hex
            work = target.parent / (_stage_prefix(target) + tx_id)
            work.mkdir()
            try:
                return _assemble_v2(job, plan, work, tx_id)
            finally:
                shutil.rmtree(work, ignore_errors=True)  # 删不掉的由下次持锁时清理
    except OSError as exc:
        raise BlueprintIOError(str(exc), Path(exc.filename or target)) from exc


def _assemble_v2(job, plan, work, tx_id):
    m, target, old, staged = plan.m, job.target, plan.old, plan.staged
    _pass_dependency(plan, m)
    column_params = _column_params(m, plan.declarations)
    merged, component_manifest, pkg, generated, table_conflicts = _merge_and_render(job, plan)
    wiring = _expand(m.wiring_slot.default_paths[0], pkg)
    shell = _shell(job.base, m, pkg, job.slots)
    draft = _split_shell(m, pkg, shell)
    for path in (wiring, *shell):
        generated.pop(path, None)
    manifest_path = _expand(m.component_manifest_path, pkg)
    _require(manifest_path not in generated, f"组件清单路径与生成文件冲突：{manifest_path}")
    generated[manifest_path] = _json_bytes(
        _component_manifest(component_manifest, plan.declarations, m, job.base, plan.provenance, generated, pkg))
    prefix = f"{pkg}/_lib/"
    lib = {prefix + rel: raw for rel, raw in staged.lib_files.items()}
    lib[prefix + "MANIFEST.json"] = staged.manifest_bytes
    locked = generated | shell
    managed = locked | lib
    if old is None:
        parts = _parts(m, job.inputs, pkg, locked)
        for part in parts:
            part.update(rev=1, files={})
    else:
        parts = _reassembled_parts(job, old, pkg, locked)
        _require_free(target, old, managed)
    new_wiring = old is None or old.record["schema"] == 1
    if new_wiring:
        parts[0].update(rev=1 if old is None else 2, files={wiring: _file_sha256(draft)})

    tables = _table_names(generated, pkg)
    problems = _table_problems(plan.declarations, tables)
    if m.schema >= 3:
        problems += _app_table_problems(plan.declarations, tables, table_conflicts)
    _pass_stage("table_conflict", problems)

    contract = dict(old.contract if old else {}, lib=list(staged.contract_lib),
                    architecture=_merged_architecture(m, old, tables),
                    blueprint=dict(blueprint_rev_id=job.rev.rev_id, parts=[
                        {k: p[k] for k in ("part_no", "name", "spec", "slot_id", "paths")} for p in parts]))
    document = _document(job, pkg, plan.extras, generated, shell, list(staged.standard_parts), parts)
    recorded = {entity: {"disabled": spec["disabled"], "components": [
        {**c, "rev_id": plan.revisions[c["part_id"]]} for c in spec["components"]]}
        for entity, spec in component_manifest["entities"].items()}
    document["inputs"].update(merged_entity_text=merged, merged_entity_sha=_file_sha256(merged.encode()),
                              entity_components=recorded, entity_components_sha=canonical_sha256(recorded))
    if m.schema >= 3:
        document["inputs"].update(groups=plan.groups, groups_sha=canonical_sha256(plan.groups))
    managed["CONTRACT.json"] = _json_bytes(contract)
    managed["BLUEPRINT.json"] = _json_bytes(document)
    if new_wiring:
        managed[wiring] = draft

    # 暂存项目只含受管文件与专用件。无归属文件和业务库留在原项目，不参与检查。
    custom = {}
    if old is not None:
        actual = {p: sha for p, sha in old.state.items() if p not in old.links and p not in _METADATA}
        _, grouped, _ = _custom_rows(parts, actual, old.links, set(old.managed), prefix, pkg)
        custom = {path: old.files[path] for group in grouped for path in group}
    stage = work / "project"
    for rel, raw in (custom | managed).items():
        _write_new(stage, rel, raw)
    # 越级 import 只查专用件与 wiring.py；schema 1/2 不做这项检查。
    forbidden = {}
    if m.schema >= 3:
        checked = {rel: raw for rel, raw in (custom | managed).items() if rel in custom or rel == wiring}
        forbidden = _forbidden_imports(checked, plan.internal)

    used = {}
    for spec in component_manifest["entities"].values():
        for c in spec["components"]:
            wanted = {param: c["columns"][column] for column, param in (column_params or {}).get(c["name"], {}).items()
                      if column in c["columns"]}
            used.setdefault(c["part_id"], []).extend([wanted] if wanted else [])
    _pass_stage("component_init", *_init_problems(
        stage, pkg, [d for d in plan.declarations.values() if d.part_id in used], used,
        app_tables=m.schema >= 3))
    report = _final_check(job, stage, _expand(m.smoke_test, pkg), forbidden.values())
    job.require_unchanged()

    # 发布。旧摘要取自持锁后的快照，发布前再整体核对一次。
    before = old.state if old else {}
    removed = (old.managed if old else set()) - managed.keys()
    changes = {rel: {"old_sha": before.get(rel), "new_sha": _file_sha256(managed[rel]) if rel in managed else None}
               for rel in sorted(managed.keys() | removed)}
    changes = {rel: s for rel, s in changes.items() if s["old_sha"] != s["new_sha"] or _always_verified(rel)}
    journal = dict(tx_id=tx_id, mode="reassemble" if old else "first", state="preparing", files=changes,
                   archives_dir=os.path.abspath(job.config.archives_dir),
                   root_rev_ids=[job.rev.rev_id, *plan.extras], instance_id=None)

    def recheck():
        if old is not None and _project_state(target)[2] != old.state:
            raise BlueprintConflictError("装配期间项目文件被修改，已放弃发布")
        _require_idle(job.config, target, old.contract if old else {})

    if old is None:
        _publish_new(job.config, target, journal, managed, job.venv, work, recheck)
    else:
        recheck()
        _publish_over(job.config, target, journal, managed, recheck)
    _hook("archived")
    try:
        _finish_tx(target, tx_id)
    except OSError:
        pass  # 发布和归档均已完成，剩下的事务目录由下次 check 或重装清理
    return InstantiateResult(target, job.rev.rev_id, pkg, target / "BLUEPRINT.json", target / "CONTRACT.json",
                             report, tuple(staged.contract_lib), tuple(parts))


def _final_check(job, stage, smoke, forbidden=()):
    """第五阶段：对账、越级 import 与冒烟都跑完再一起报错。"""
    problems, cause, report = [], None, None
    problems.extend((None, None, None, reason) for reason in forbidden)
    try:
        result = _reconcile(stage, job.config, job.blueprints_dir, job.base_slots_path, job.root, job.python, False)
        if not result.ok:
            bad = [f"{e.path}（{e.status}）" for row in result.bom for e in row.files
                   if e.status not in ("一致", "新修订")]
            if bad:  # 只有越级 import 时原因已在上面，不再报一条空的
                problems.append((None, None, None, "对账不通过：" + "、".join(bad)))
    except BlueprintGeneratorError:
        raise
    except ComplibError as exc:
        cause = exc
        problems.append((None, None, None, f"对账失败：{exc}"))
    try:
        report = _smoke(stage, smoke)
    except BlueprintSmokeTestError as exc:
        cause = cause or exc
        problems.append((None, None, None, str(exc)))
    _pass_stage("check", problems, cause)
    return report


def _file_map(mapping):
    _require(isinstance(mapping, dict), "文件记录须为对象")
    for path, sha in mapping.items():
        _relative(path)
        _require(_digest(sha), "文件摘要非法")


def _record(raw):
    d = _load(raw)
    try:
        _require(_positive(d["schema"]) and d["schema"] in (1, 2) and _positive(d["slots_api"])
                 and _positive(d["blueprint_version"]), "蓝图版本非法")
        _segment(d["blueprint_name"])
        _require(re.fullmatch(r"M[0-9]{6}", _text(d["blueprint_master_id"])), "主件标识非法")
        _require(_text(d["blueprint_rev_id"]) ==
                 f"{_text(d['blueprint_master_id'])}-{d['blueprint_version']}", "修订标识不符")
        inputs = d["inputs"]
        pkg = _segment(inputs["package_name"])
        _require(pkg.isidentifier() and _digest(inputs["base_slots_sha"])
                 and _digest(d["shell_template_sha"]) and _digest(d["generator_template_sha"]),
                 "包名或模板摘要非法")
        extras = _sequence(inputs["extra_root_rev_ids"])
        _require(extras == sorted({_text(r) for r in extras})
                 and inputs["bindings_sha"] == canonical_sha256(extras)
                 and inputs["entity_sha"] == _file_sha256(inputs["entity_text"].encode()),
                 "输入摘要不符")
        if d["schema"] == 2:
            _require(inputs["merged_entity_sha"] == _file_sha256(inputs["merged_entity_text"].encode())
                     and inputs["entity_components_sha"] == canonical_sha256(inputs["entity_components"]),
                     "补列记录摘要不符")
            if "groups" in inputs or "groups_sha" in inputs:
                _require(inputs["groups_sha"] == canonical_sha256(_sequence(inputs["groups"])),
                         "零件组记录摘要不符")
            for spec in inputs["entity_components"].values():
                _require(set(spec) == {"components", "disabled"} and isinstance(spec["disabled"], dict),
                         "组件配置记录非法")
                for item in _sequence(spec["components"]):
                    _require(set(item) == {"name", "rev_id", "part_id", "operations", "columns"}
                             and isinstance(item["columns"], dict), "组件配置记录非法")
                    for key in ("name", "rev_id", "part_id"):
                        _text(item[key])
                    _names(item["operations"])
        _require(set(d["locked_files"]) == {"generated", "shell"}, "锁定层字段非法")
        generated, shell = d["locked_files"]["generated"], d["locked_files"]["shell"]
        _file_map(generated)
        _file_map(shell)
        _require("model.entity" in generated and f"{pkg}/slots.py" in shell
                 and not generated.keys() & shell.keys(), "锁定层记录非法")
        for path in (*generated, *shell):
            _require(path not in _METADATA and not path.startswith(f"{pkg}/_lib/"), "锁定路径非法")
        for s in _sequence(d["standard_parts"]):
            _text(s["part_id"])
            _text(s["rev_id"])
            _file_map(s["files"])
        parts = _sequence(d["custom_parts"])
        _require(parts, "缺少装配位")
        for i, part in enumerate(parts, 1):
            _require(part["part_no"] == f"P{i:03}" and _positive(part["rev"]), "专用件编号非法")
            _require((_text(part["slot_id"]) == "wiring") == (i == 1), "装配位非法")
            _text(part["name"])
            _text(part["spec"])
            _require(_sequence(part["paths"]), "路径为空")
            for path in part["paths"]:
                _relative(path)
            _file_map(part["files"])
        return d
    except (BlueprintValidationError, KeyError, AttributeError, ValueError, TypeError) as exc:
        raise BlueprintLoadError(f"BLUEPRINT.json 字段非法：{exc}") from exc


_PRIORITY = ("一致", "新修订", "生成器更新", "无归属", "被手改")


def _row(category, name, entries, part_id=None, slot_id=None, rev=None):
    status = max((e.status for e in entries), key=_PRIORITY.index, default="一致")
    return BomRow(part_id, category, name, slot_id, rev, status, tuple(entries))


def _locked_row(name, recorded, actual, rebuilt, changed, slot=None, slot_changed=False):
    entries = []
    for path in sorted(recorded.keys() | rebuilt.keys()):
        old, now = recorded.get(path), actual.get(path)
        updated = slot_changed if path == slot else changed
        detail = None
        if old is not None and old != now:
            status = "被手改"
            detail = "文件缺失或为链接" if now is None else "与记录不符"
            if updated:
                detail += "，模板也已更新"
        elif updated:
            status = "生成器更新"
        elif old is None or old != rebuilt.get(path):
            status, detail = "被手改", "记录被改或渲染器变化"
        else:
            status = "一致"
        entries.append(BomFileEntry(path, status, old, now, detail))
    return _row(name, name, entries)


def _assembly_snapshot(project, pkg, files, links):
    # store_tx 拒读含链接的树。此时只在隔离目录解析普通文件，链接另由 BOM 报告。
    lib = f"{pkg}/_lib"
    if "CONTRACT.json" in links:
        raise assembly.ProjectLoadError("CONTRACT.json 不得为链接")
    if not links and (project / lib).is_dir():
        return assembly.load_project_assembly(project)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp)
        (copy / lib).mkdir(parents=True)
        if (project / "CONTRACT.json").is_file():
            _write_new(copy, "CONTRACT.json", _read_plain_file(project, ("CONTRACT.json",)))
        for path, raw in files.items():
            if path.startswith(lib + "/"):
                _write_new(copy, path, raw)
        return assembly.load_project_assembly(copy)


def _standard_rows(config, asm, prefix, actual, used):
    reg, model = registry.load_part_model(config)
    closure = rules.resolve_dependency_closure(asm.design_bom, reg)
    manifest = asm.manifest or {}
    parts = manifest.get("parts", {})
    invalid = bool(not manifest or closure.unknown or closure.conflicts or set(parts) != set(closure.parts))
    rows, expected = [], {}
    for pid in closure.parts:
        entry = reg.by_part[pid]
        artifacts = registry.read_block_files(config, pid, reg).artifact_files
        hashes = _shas({p: v for p, v in artifacts.items() if not is_runtime_artifact_path(p)})
        part = parts.get(pid, {})
        if part.get("files") != hashes or part.get("entry_sha") != entry.entry_sha:
            invalid = True
        expected.update(hashes)
        entries = []
        for rel, sha in sorted(hashes.items()):
            path = prefix + rel
            if path in used:
                continue
            used.add(path)
            now = actual.get(path)
            entries.append(BomFileEntry(path, "一致" if sha == now else "被手改", sha, now, None))
        rows.append(_row("标准件", entry.name, entries, pid, rev=entry.version))
    if ("assembled_roots" not in manifest
            or assembly.verify_assembled_roots(model, reg, manifest, expected)):
        invalid = True
    path = prefix + "MANIFEST.json"
    used.add(path)
    status = "被手改" if invalid else "一致"
    rows.append(_row("标准件", "装配清单", [BomFileEntry(path, status, None, actual.get(path),
                       "清单缺失、损坏或与当前装配不符" if invalid else None)]))
    return rows


def _custom_rows(parts, actual, links, used, prefix, pkg):
    grouped = [{} for _ in parts]
    unowned = []
    previous = {p for part in parts for p in part["files"]}
    for path in sorted((actual.keys() | links | previous) - used):
        owners = []
        if path not in links and not path.startswith(prefix):
            for i, part in enumerate(parts):
                for pattern in part["paths"]:
                    if _overlap(_expand(pattern, pkg), path, literal=True):
                        owners.append(i)
        if len(owners) > 1:
            raise BlueprintLoadError(f"专用件重复命中：{path}")
        if owners and path in actual:
            grouped[owners[0]][path] = actual[path]
        elif path in actual or path in links:
            unowned.append(_row("无归属", path, [BomFileEntry(path, "无归属", None, actual.get(path),
                                                               "符号链接" if path in links else None)]))
            used.add(path)
    rows = []
    for part, current in zip(parts, grouped):
        old = part["files"]
        entries = []
        for path in sorted((old.keys() | current.keys()) - used):
            status = "一致" if old.get(path) == current.get(path) else "新修订"
            entries.append(BomFileEntry(path, status, old.get(path), current.get(path), None))
            used.add(path)
        rows.append(_row("专用件", part["name"], entries, part["part_no"], part["slot_id"], part["rev"]))
    return rows, grouped, unowned


def _recorded_closure(config, standard_parts):
    """按记录的装配闭包读出全部组件声明 {零件名: 声明}。"""
    reg, _ = registry.load_part_model(config)
    declarations = {}
    for item in standard_parts:
        entry = reg.by_part.get(item["part_id"])
        if entry is None:
            raise BlueprintLoadError(f"读不到记录的标准件：{item['part_id']}")
        declarations[entry.name] = _declaration(entry)
    return declarations


def _recorded_merge(config, m, inputs):
    """按记录的组件修订和配置重做补列，返回 (补后实体文本, 组件清单)；与记录不一致即报错。"""
    reg, model = registry.load_part_model(config)
    recorded, revisions, declarations, options = inputs["entity_components"], {}, {}, {}
    try:
        for entity, spec in recorded.items():
            components = {}
            for item in spec["components"]:
                name, rid = item["name"], item["rev_id"]
                revision = model.revisions.get(rid)
                entry = reg.by_part.get(revision.legacy_part_id) if revision else None
                if entry is None or (entry.name, entry.part_id) != (name, item["part_id"]):
                    raise BlueprintLoadError(f"读不到记录的组件修订：{name} {rid}")
                _require(revisions.setdefault(name, rid) == rid, f"组件 {name} 记录了多个修订")
                declarations[name] = _declaration(entry)
                components[name] = {"columns": item["columns"]}
                if _accepts_operations(declarations[name]):
                    components[name]["operations"] = item["operations"]
            options[entity] = {"disabled": spec["disabled"], "components": components}
        text, manifest = merge_entity_columns(
            inputs["entity_text"], options, declarations, default_components=m.default_entity_components,
            default_operations=m.default_operations, column_params=_column_params(m, declarations))
    except (BlueprintValidationError, AssemblyError) as exc:
        raise BlueprintLoadError(f"记录的组件配置无法重做补列：{exc}") from exc
    rebuilt = {entity: {"disabled": spec["disabled"], "components": [
        {**c, "rev_id": revisions[c["name"]]} for c in spec["components"]]}
        for entity, spec in manifest["entities"].items()}
    if text != inputs["merged_entity_text"] or rebuilt != recorded:
        raise BlueprintLoadError("补列结果与 BLUEPRINT.json 记录不一致")
    return text, manifest


def check(project_dir: Path, *, config: ComplibConfig | None = None, blueprints_dir: Path | None = None,
          base_slots_path: Path | None = None, generator_root: Path | None = None,
          generator_python: Path | None = None, update_parts: bool = False) -> BlueprintCheckReport:
    config = config or ComplibConfig()
    project = Path(os.path.abspath(project_dir))
    _require_plain_dir(project)

    def reconcile():
        return _reconcile(project, config, blueprints_dir, base_slots_path, generator_root,
                          generator_python, update_parts)

    try:
        if not _tx_names(project):
            _read_plain_file(project, ("BLUEPRINT.json",))  # 不是蓝图项目则不留下锁文件
        with _publish_lock(project, shared=not update_parts, required=update_parts) as locked:
            pending = _tx_names(project)
            if pending and update_parts:
                recover_publish_tx(project, config=config)
            elif not locked and _TX in pending:
                raise BlueprintIOError("项目有未完成的发布事务，但无法加锁恢复", project)
            if update_parts or not locked or not pending:
                return reconcile()
        # 共享锁不能升级。换成排他锁后重新判断，另一个 check 可能已经恢复过。
        with _publish_lock(project):
            recover_publish_tx(project, config=config)
            return reconcile()
    except OSError as exc:
        raise BlueprintIOError(str(exc), Path(exc.filename or project)) from exc


def _reconcile(project, config, blueprints_dir, base_slots_path, generator_root, generator_python, update_parts):
    """逐文件对账。不取发布锁，由调用方保证。"""
    raw = _read_plain_file(project, ("BLUEPRINT.json",))
    d = _record(raw)
    inputs, locked = d["inputs"], d["locked_files"]
    pkg = inputs["package_name"]
    base = _directory(config, blueprints_dir, d["blueprint_name"], d["blueprint_version"])
    slots = _base_bytes(base_slots_path)
    try:
        m = _manifest(base)
        _require(_record_schema(m) == d["schema"], "蓝图原件与项目记录的 schema 不同")
        originals = _shell(base, m, pkg, slots)
        _split_shell(m, pkg, originals)
        shell = _shas(originals)
        shell_changed = compute_shell_sha(base) != d["shell_template_sha"]
        files, links = _scan(project)
    except (BlueprintValidationError, OSError) as exc:
        raise BlueprintLoadError(str(exc)) from exc
    root, python, sha = _generator(generator_root, generator_python)
    text, component_manifest, provenance = inputs["entity_text"], None, {}
    internal = None
    if m.schema >= 3:
        m, provenance, internal = _recorded_groups(config, m, inputs, d["blueprint_rev_id"])
    if m.schema >= 2:
        text, component_manifest = _recorded_merge(config, m, inputs)
    new_pkg, generated = _render(root, python, text)
    generated.pop(f"{new_pkg}/wiring.py", None)
    if component_manifest is not None:
        if m.schema >= 3:
            try:
                component_manifest = _component_manifest(
                    component_manifest, _recorded_closure(config, d["standard_parts"]), m, base, provenance,
                    generated, new_pkg)
            except (BlueprintValidationError, KeyError) as exc:
                raise BlueprintLoadError(f"记录的组件清单无法重做：{exc}") from exc
        generated[_expand(m.component_manifest_path, pkg)] = _json_bytes(component_manifest)
    for path in (*locked["shell"], *shell):
        if path not in locked["generated"]:
            generated.pop(path, None)
    for path in locked["generated"]:
        shell.pop(path, None)
    actual = _shas(files)
    rows = [_locked_row("生成基座", locked["generated"], actual, _shas(generated),
                        sha != d["generator_template_sha"]),
            _locked_row("外壳", locked["shell"], actual, shell, shell_changed,
                        f"{pkg}/slots.py", inputs["base_slots_sha"] != _file_sha256(slots))]
    used = {e.path for row in rows for e in row.files}
    asm = _assembly_snapshot(project, pkg, files, links)
    prefix = f"{pkg}/_lib/"
    # 标准件与清单使用装配模块同一事务快照，避免与目录枚举间的重新装配交错。
    # 装配模块不读运行产物（如 .pyc、.git），这类多出文件仍取自目录枚举，报无归属。
    actual = {path: sha for path, sha in actual.items()
              if not path.startswith(prefix) or is_runtime_artifact_path(path)}
    actual.update({prefix + p: sha for p, sha in asm.disk_file_shas.items() if not p.endswith(_DB_SUFFIXES)})
    if asm.manifest_bytes is not None:
        actual[prefix + "MANIFEST.json"] = _file_sha256(asm.manifest_bytes)
    rows.extend(_standard_rows(config, asm, prefix, actual, used))
    parts = d["custom_parts"]
    custom, grouped, unowned = _custom_rows(parts, actual, links, used, prefix, pkg)
    rows.extend(custom)
    rows.extend(unowned)
    summary = dict.fromkeys(_PRIORITY, 0)
    for row in rows:
        for entry in row.files:
            summary[entry.status] += 1
    forbidden = {}
    if internal is not None:  # 仅 schema=3；专用件与 wiring.py 位于 grouped 中
        forbidden = _forbidden_imports(
            {path: files[path] for group in grouped for path in group if path in files}, internal)
        # 原因写进该文件的 detail；文件状态和计数不变，只把 ok 置为 False。
        rows = [replace(row, files=tuple(replace(e, detail=forbidden.get(e.path, e.detail)) for e in row.files))
                for row in rows]
    clean = not (summary["被手改"] or summary["无归属"] or forbidden)
    updated = []
    if update_parts and clean:
        for part, row, current in zip(parts, custom, grouped):
            if row.status == "新修订":
                part.update(files=current, rev=part["rev"] + 1)
                updated.append(row.part_id)
        if updated:
            store_tx.commit_strict([(project / "BLUEPRINT.json", _file_sha256(raw), _json_bytes(d))])
    return BlueprintCheckReport(clean and not summary["生成器更新"], d["blueprint_rev_id"], project,
                                tuple(updated), tuple(rows), summary)


def _strict_object(raw):
    """解析 JSON 对象，任一层有重复键即拒绝。"""
    def pairs(items):
        _require(len({k for k, _ in items}) == len(items), "组件配置 JSON 含重复键")
        return dict(items)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
    except (ValueError, RecursionError) as exc:
        raise BlueprintValidationError(f"组件配置 JSON 非法：{exc}") from exc
    _require(isinstance(data, dict), "组件配置 JSON 须为对象")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m complib_mgr.blueprint")
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("instantiate")
    inspect = sub.add_parser("check")
    for cmd in (create, inspect):
        for opt in ("complib", "catalog", "state", "blueprints-dir", "generator-root",
                    "generator-python", "base-slots"):
            cmd.add_argument("--" + opt, type=Path)
    create.add_argument("--blueprint-rev", required=True)
    create.add_argument("--entity", action="append", required=True, type=Path)
    create.add_argument("--target", type=Path, required=True)
    create.add_argument("--extra-root", action="append", default=[])
    create.add_argument("--parts", type=Path)
    create.add_argument("--entity-components", type=Path)
    create.add_argument("--reassemble", action="store_true")
    create.add_argument("--venv", type=Path)
    inspect.add_argument("--project", required=True, type=Path)
    inspect.add_argument("--update-parts", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = ComplibConfig(complib_dir=args.complib or ComplibConfig().complib_dir,
                               catalog_path=args.catalog, state_path=args.state)
        opts = dict(config=config, blueprints_dir=args.blueprints_dir, generator_root=args.generator_root,
                    generator_python=args.generator_python, base_slots_path=args.base_slots)
        if args.action == "instantiate":
            parts = []
            if args.parts:
                _revision(config, args.blueprint_rev)
                try:
                    parts = json.loads(args.parts.read_text(encoding="utf-8"))
                except ValueError as exc:
                    raise BlueprintValidationError("专用件 JSON 非法") from exc
            components = None
            if args.entity_components:
                _revision(config, args.blueprint_rev)
                components = _strict_object(args.entity_components.read_bytes())
            result = instantiate(**opts, blueprint_rev_id=args.blueprint_rev, entity_files=args.entity,
                                 target_dir=args.target, extra_root_rev_ids=args.extra_root,
                                 custom_parts=parts, entity_components=components,
                                 reassemble=args.reassemble, venv_source=args.venv)
            code = 0
        else:
            result = check(args.project, **opts, update_parts=args.update_parts)
            code = 0 if result.ok else 1
        print(json.dumps(asdict(result), default=str, ensure_ascii=False, sort_keys=True))
        return code
    except AssemblyError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return exc.exit_code
    except ComplibError as exc:
        print(f"{type(exc).__name__}：{exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
