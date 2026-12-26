"""M4 基座一致性：静态提取部分（基座规格与制品导出）。

只用 ast 静态解析，不执行任何被解析的源码：
  - inspect_base_slots：经 store_tx.read_consistent 读基座桩字节，算 sha256，
    解析导出符号与顶层 SLOTS_API 字面量（缺省 1）；
  - extract_block_exports：解析制品某个模块的导出符号与顶层 BLOCK_NAME / BLOCK_VERSION。

导出符号规则（基座与制品相同）：有顶层 __all__ 字面量则取之，否则取非下划线开头的
顶层 def / class / 赋值目标。导入语句不算导出。

verify_component_conformance 组合上述静态核对，并对 component 条目在 tempfile 沙箱里
起子进程，把制品的 install 接到基座副本的 plug 上实跑（见文件末尾）。

本模块不写任何持久文件，不修改基座或组件库；唯一的写入是 tempfile 临时目录内的
沙箱副本、子进程脚本与结构化结果文件，退出时整体删除。
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import tokenize
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from complib_mgr import part_protocol, store_tx
from complib_mgr.errors import ComplibError, FatalError, ValidationProblemError
from complib_mgr.models import (
    BaseSlotsSpec,
    BlockEntry,
    BlockExports,
    ConformanceReport,
    Problem,
)
from complib_mgr.store_tx import ReadOnlyRecoveryError, StoreIOError

__all__ = [
    "BaseLoadError",
    "ConformanceError",
    "extract_block_exports",
    "inspect_base_slots",
    "verify_component_conformance",
]


class BaseLoadError(FatalError):
    """基座缺失、不可读或语法错误：退出码 2。"""

    exit_code = 2


class ConformanceError(ValidationProblemError):
    """制品存在语法错误或无可解析模块：退出码 1。"""

    exit_code = 1


# ---------------------------------------------------------------------------
# 基座
# ---------------------------------------------------------------------------


def inspect_base_slots(base_slots_path: Path) -> BaseSlotsSpec:
    """读取基座桩并返回其规格（路径、原字节 sha256、SLOTS_API、导出符号）。"""
    spec, _raw = _load_base_snapshot(base_slots_path, require_integer_literal=True)
    return spec


def _load_base_snapshot(
    base_slots_path: Path, *, require_integer_literal: bool = False,
) -> tuple[BaseSlotsSpec, bytes]:
    """经 read_consistent 一次读取基座，返回同一次读取的规格与原始字节。"""
    try:
        result = store_tx.read_consistent([base_slots_path])
    except (StoreIOError, ReadOnlyRecoveryError) as exc:
        raise BaseLoadError(f"基座不可读: {base_slots_path}: {exc}") from exc
    raw = result.get(base_slots_path)
    if raw is None:
        raise BaseLoadError(f"基座缺失: {base_slots_path}")

    return _parse_base_snapshot(base_slots_path, raw, require_integer_literal=require_integer_literal), raw


def _parse_base_snapshot(
    base_slots_path: Path, raw: bytes, *, require_integer_literal: bool = False,
) -> BaseSlotsSpec:
    label = str(base_slots_path)
    tree = _parse(raw, label, BaseLoadError)
    symbols = _export_symbols(tree.body, BaseLoadError, label)
    value = _last_top_level_value(tree.body, "SLOTS_API")
    if require_integer_literal:
        slots_api = 1 if value is None else _int_literal(value)
        if slots_api is None:
            raise BaseLoadError(f"{label}: SLOTS_API 必须是整数字面量")
    else:
        slots_api = _slots_api(value, raw)
    return BaseSlotsSpec(
        path=base_slots_path,
        sha256=hashlib.sha256(raw).hexdigest(),
        slots_api=slots_api,
        symbols=frozenset(symbols),
    )


class _NonLiteralSlotsAPI:
    """不可用于 API 分流的表达式，保留源码用于诊断。"""

    def __init__(self, source: str):
        self.source = source

    def __repr__(self) -> str:
        return self.source


def _slots_api(value: ast.expr | None, raw: bytes) -> object:
    if value is None:
        return 1
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError, TypeError):
        # 非字面量不能用于分流，保留表达式供错误消息使用。
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        source = ast.get_source_segment(raw.decode(encoding), value)
        return _NonLiteralSlotsAPI(source if source is not None else ast.unparse(value))


# ---------------------------------------------------------------------------
# 制品
# ---------------------------------------------------------------------------


def extract_block_exports(
    artifact_files: Mapping[str, bytes],
    entry_module: str | None = None,
) -> BlockExports:
    """静态解析制品入口模块的导出符号与顶层 BLOCK_NAME / BLOCK_VERSION。

    entry_module 为空时取映射中第一个 .py（按映射迭代顺序）；给定时按映射键精确定位。
    """
    key = _select_entry(artifact_files, entry_module)
    source = artifact_files[key]
    tree = _parse(source, key, ConformanceError)
    symbols = _export_symbols(tree.body, ConformanceError, key)
    block_name = _str_literal(_last_top_level_value(tree.body, "BLOCK_NAME"))
    block_version = _int_literal(_last_top_level_value(tree.body, "BLOCK_VERSION"))
    return BlockExports(
        symbols=frozenset(symbols),
        block_name=block_name,
        block_version=block_version,
    )


def _select_entry(artifact_files: Mapping[str, bytes], entry_module: str | None) -> str:
    if entry_module:
        if entry_module not in artifact_files:
            raise ConformanceError(f"制品中不存在入口模块: {entry_module}")
        return entry_module
    for key in artifact_files:
        if key.endswith(".py"):
            return key
    raise ConformanceError("制品中没有可解析的 .py 模块")


# ---------------------------------------------------------------------------
# 共用的静态解析工具（只读 AST，不执行）
# ---------------------------------------------------------------------------


def _parse(source: bytes, label: str, exc_type: type[ComplibError]) -> ast.Module:
    try:
        return ast.parse(source, filename=label)
    except (SyntaxError, ValueError) as exc:  # ValueError 覆盖 NUL 字节与解码失败
        raise exc_type(f"{label}: 语法错误: {exc}") from exc


def _export_symbols(
    body: Sequence[ast.stmt], exc_type: type[ComplibError], label: str
) -> set[str]:
    declared = _dunder_all(body, exc_type, label)
    if declared is not None:
        return set(declared)
    return {name for name in _top_level_names(body) if not name.startswith("_")}


def _top_level_names(body: Sequence[ast.stmt]) -> list[str]:
    names: list[str] = []
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.extend(_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            names.extend(_target_names(node.target))
    return names


def _target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in target.elts:
            out.extend(_target_names(elt))
        return out
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return []


def _dunder_all(
    body: Sequence[ast.stmt], exc_type: type[ComplibError], label: str
) -> list[str] | None:
    """顶层 __all__ 的字面量字符串列表；无 __all__ 返回 None；非字面量抛错。"""
    value = _last_top_level_value(body, "__all__")
    if value is None:
        return None
    if not isinstance(value, (ast.List, ast.Tuple)) or not all(
        isinstance(elt, ast.Constant) and isinstance(elt.value, str) for elt in value.elts
    ):
        raise exc_type(f"{label}: __all__ 必须是字符串字面量的列表或元组")
    return [elt.value for elt in value.elts]  # type: ignore[attr-defined]


def _last_top_level_value(body: Sequence[ast.stmt], name: str) -> ast.expr | None:
    """最后一个对 name 的顶层赋值的右侧表达式；无赋值返回 None。"""
    found: ast.expr | None = None
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            found = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            found = node.value
    return found


def _int_literal(node: ast.expr | None) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _str_literal(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


# ---------------------------------------------------------------------------
# verify_component_conformance：静态核对 + 沙箱子进程 install/plug 实跑
# ---------------------------------------------------------------------------

# 沙箱内基座副本所在的保留目录；制品与依赖路径不得落在其中（防覆盖）。
_BASE_DIR = "__complib_base__"
_BASE_MODULE = "complib_conformance_base"

# 子进程脚本：从沙箱副本导入基座与制品，按 SLOTS_API 调用 base.plug；
# 只在调用返回后才写成功结果。结果以 JSON 文件交换，父进程不解析 stdout。
_CHILD_SCRIPT = r'''
import hashlib, importlib, importlib.util, json, os, sys, traceback


def _write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def main():
    cfg_path, result_path = sys.argv[1], sys.argv[2]
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    stage = "load_base"
    try:
        with open(cfg["base_file"], "rb") as f:
            base_sha = hashlib.sha256(f.read()).hexdigest()
        for p in reversed(cfg["sys_path"]):
            sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location(cfg["base_module"], cfg["base_file"])
        base = importlib.util.module_from_spec(spec)
        sys.modules[cfg["base_module"]] = base
        spec.loader.exec_module(base)
        plug = getattr(base, "plug")
        stage = "import_artifact"
        mod = importlib.import_module(cfg["import_name"])
        install = getattr(mod, "install")
        stage = "plug"
        if cfg["slots_api"] == 2:
            import flask
            app = flask.Flask(__name__)
            plug(app, install)
        else:
            plug(install)
    except BaseException as exc:
        _write(result_path, {
            "ok": False,
            "stage": stage,
            "error_type": type(exc).__name__,
            "error": str(exc)[:2000],
            "traceback": traceback.format_exc()[-4000:],
        })
        raise SystemExit(1)
    _write(result_path, {"ok": True, "stage": "returned", "base_sha256": base_sha})


main()
'''


class _SandboxPathError(Exception):
    """沙箱路径非法、越界或覆盖（转为 Problem，不外抛）。"""


def verify_component_conformance(
    entry: BlockEntry,
    artifact_files: Mapping[str, bytes],
    base_slots_path: Path,
    *,
    dep_files: Mapping[str, bytes] | None = None,
    timeout_sec: float = 30.0,
) -> ConformanceReport:
    """核对条目与基座/制品一致；component 通过静态核对后按 SLOTS_API 在沙箱子进程实跑 plug。

    attrs 里有 implements 的条目按声明分流：要求 slots 的与 requires_base 等价处理，
    不要求的只核对导出与 BLOCK_NAME / BLOCK_VERSION。

    基座缺失、不可读或语法错误抛 BaseLoadError（退出码 2），且先于任何制品检查；
    其余不合规一律以 ok=False 与 Problem 返回。
    """
    spec, base_raw = _load_base_snapshot(base_slots_path)
    subject = entry.part_id
    problems: list[Problem] = []

    def bad(kind: str, message: str) -> None:
        problems.append(Problem(kind=kind, message=message, subject=subject))

    # 1. 制品完整与可解析
    for rel in entry.files:
        if rel not in artifact_files:
            bad("artifact_missing", f"制品缺少条目声明的文件: {rel}")
    entry_key = _artifact_entry_key(entry, artifact_files)
    try:
        exports = extract_block_exports(artifact_files, entry_key)
    except ConformanceError as exc:
        bad("artifact_invalid", f"制品无法解析: {exc}")
        return ConformanceReport(ok=False, base_spec=spec, problems=problems)

    # 2. interface 导出
    for sym in entry.interface:
        if sym not in exports.symbols:
            bad("interface_missing", f"制品 {entry_key} 未导出 interface 符号: {sym}")

    # 3. BLOCK_NAME / BLOCK_VERSION（schema:2 必须有；旧条目存在才校对）
    strict = entry.schema == 2
    for const, got, want in (
        ("BLOCK_NAME", exports.block_name, entry.name),
        ("BLOCK_VERSION", exports.block_version, entry.version),
    ):
        if got is None:
            if strict:
                bad(f"{const.lower()}_missing", f"schema:2 制品缺少字面量常量 {const}")
        elif got != want:
            bad(f"{const.lower()}_mismatch", f"{const}={got!r} 与条目 {want!r} 不符")

    # 4. requires_base 对基座的静态核对；有 implements 的条目改由声明换算出等价的 requires_base
    is_component = entry.kind == "component"
    declared = "implements" in entry.attrs
    rb = entry.requires_base
    if declared:
        try:
            rb = _declared_requires_base(entry)
        except part_protocol.ProtocolDeclarationError as exc:
            rb = None
            bad("requires_base_invalid", f"组合声明非法: {exc}")
    if rb is not None:
        _check_requires_base(rb, spec, bad)
    elif is_component and strict and not declared:
        bad("requires_base_missing", "schema:2 component 条目缺少 requires_base 声明")

    # 声明了 implements 但不要求 slots 的条目与基座插槽无关：不看 SLOTS_API，也不实跑
    uses_slots = rb is not None or (is_component and not declared)

    # 5. 前面全部通过后，检查参与基座核对的条目的 API。
    if not problems and uses_slots:
        v = spec.slots_api
        if type(v) is not int or v not in (1, 2):
            bad("unsupported_slots_api", f"不支持的 SLOTS_API: {v!r}")
    if is_component and uses_slots and not problems:
        problems.extend(
            _run_plug_in_sandbox(
                subject=subject,
                spec=spec,
                base_raw=base_raw,
                base_name=Path(base_slots_path).name or "slots.py",
                artifact_files=artifact_files,
                dep_files=dep_files or {},
                entry_key=entry_key,
                timeout_sec=timeout_sec,
            )
        )
    return ConformanceReport(ok=not problems, base_spec=spec, problems=problems)


def _declared_requires_base(entry: BlockEntry) -> dict | None:
    """有 implements 的条目：把声明里的 slots 项换算成 requires_base；没有 slots 项返回 None。

    条目顶层 requires_base 并入声明一起解析，两种写法矛盾或声明非法时抛 ProtocolDeclarationError。
    """
    attrs = entry.attrs
    if entry.requires_base is not None:
        attrs = {**attrs, "requires_base": entry.requires_base}
    declaration = part_protocol.parse_declaration(entry.part_id, attrs)
    for ref in declaration.implements:
        if ref.interface == "slots":
            return {"slots_api": ref.version, "symbols": list(ref.symbols)}
    return None


def _check_requires_base(rb: object, spec: BaseSlotsSpec, bad) -> None:
    if not isinstance(rb, Mapping):
        bad("requires_base_invalid", "requires_base 必须是对象")
        return
    api = rb.get("slots_api")
    symbols = rb.get("symbols")
    valid = True
    if isinstance(api, bool) or not isinstance(api, int):
        bad("requires_base_invalid", f"requires_base.slots_api 必须是整数: {api!r}")
        valid = False
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        bad("requires_base_invalid", f"requires_base.symbols 必须是字符串数组: {symbols!r}")
        valid = False
    if not valid:
        return
    if api != spec.slots_api:
        bad(
            "slots_api_mismatch",
            f"requires_base.slots_api={api} 与基座 SLOTS_API={spec.slots_api} 不符",
        )
    for sym in sorted(set(symbols) - spec.symbols):
        bad("base_symbol_missing", f"基座 {spec.path} 未导出所需符号: {sym}")


def _artifact_entry_key(entry: BlockEntry, artifact_files: Mapping[str, bytes]) -> str | None:
    """入口模块：最浅的 __init__.py（同深度按条目声明顺序），否则第一个 .py；没有则 None。"""
    ordered = [p for p in entry.files if p in artifact_files]
    ordered += [p for p in artifact_files if p not in ordered]
    pys = [p for p in ordered if p.endswith(".py")]
    inits = [p for p in pys if PurePosixPath(p).name == "__init__.py"]
    if inits:
        return min(inits, key=lambda p: len(PurePosixPath(p).parts))
    return pys[0] if pys else None


def _safe_rel(rel: object) -> PurePosixPath:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        raise _SandboxPathError(f"非法相对路径: {rel!r}")
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or any(x in ("..", ".", "") for x in rel.split("/")):
        raise _SandboxPathError(f"路径越界或非法: {rel!r}")
    if p.parts[0] == _BASE_DIR:
        raise _SandboxPathError(f"路径占用基座保留目录: {rel!r}")
    return p


def _module_location(rel: PurePosixPath, keys: set[PurePosixPath]) -> tuple[str, str]:
    """返回 (导入根目录相对路径, 点分模块名)：沿 __init__.py 向上找到最外层包。"""
    if rel.name == "__init__.py":
        mod_parts = list(rel.parent.parts)
    else:
        mod_parts = list(rel.parent.parts) + [rel.stem]
    # mod_parts[-1] 是模块或包本身；向上只要上级目录有 __init__.py 就并入包路径
    start = len(mod_parts) - 1
    while start > 0 and PurePosixPath(*mod_parts[:start], "__init__.py") in keys:
        start -= 1
    return "/".join(mod_parts[:start]), ".".join(mod_parts[start:])


def _materialize_sandbox(
    root: Path, groups: Sequence[tuple[str, Mapping[str, bytes]]]
) -> list[PurePosixPath]:
    """逐个独占创建文件（O_EXCL），拒绝越界、重复与覆盖；返回已写入的相对路径。"""
    written: list[PurePosixPath] = []
    seen: dict[PurePosixPath, str] = {}
    root_res = root.resolve()
    for label, files in groups:
        for rel, data in files.items():
            p = _safe_rel(rel)
            if p in seen:
                raise _SandboxPathError(f"路径重复，拒绝覆盖: {rel}（{seen[p]} 与 {label}）")
            if not isinstance(data, (bytes, bytearray)):
                raise _SandboxPathError(f"{label} 内容必须是 bytes: {rel}")
            target = root.joinpath(*p.parts)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                parent_res = target.parent.resolve()
                if parent_res != root_res and root_res not in parent_res.parents:
                    raise _SandboxPathError(f"路径越界: {rel!r}")
                with open(target, "xb") as f:
                    f.write(bytes(data))
            except FileExistsError as exc:
                raise _SandboxPathError(f"拒绝覆盖已存在的沙箱文件: {rel}") from exc
            except OSError as exc:
                raise _SandboxPathError(f"沙箱写入失败 {rel}: {exc}") from exc
            seen[p] = label
            written.append(p)
    return written


def _abs_root(root: Path, rel_root: str) -> str:
    return str(root.joinpath(*PurePosixPath(rel_root).parts)) if rel_root else str(root)


def _run_plug_in_sandbox(
    *,
    subject: str,
    spec: BaseSlotsSpec,
    base_raw: bytes,
    base_name: str,
    artifact_files: Mapping[str, bytes],
    dep_files: Mapping[str, bytes],
    entry_key: str | None,
    timeout_sec: float,
) -> list[Problem]:
    def prob(kind: str, message: str) -> list[Problem]:
        return [Problem(kind=kind, message=message, subject=subject)]

    if entry_key is None:  # extract_block_exports 已保证存在 .py，此处防御
        return prob("artifact_invalid", "制品没有可导入的 .py 模块")

    with tempfile.TemporaryDirectory(prefix="complib_conformance_") as tmp:
        work = Path(tmp)
        root = work / "sandbox"
        root.mkdir()
        try:
            # 同一次调用内两组共用 seen，跨组重复路径同样拒绝
            written = _materialize_sandbox(root, [("制品", artifact_files), ("依赖", dep_files)])
        except _SandboxPathError as exc:
            return prob("sandbox_path", str(exc))

        base_file = root / _BASE_DIR / base_name
        base_file.parent.mkdir()
        with open(base_file, "xb") as f:
            f.write(base_raw)
        if hashlib.sha256(base_file.read_bytes()).hexdigest() != spec.sha256:
            return prob("base_sha_mismatch", "沙箱基座副本字节与基座快照摘要不一致")

        keys = set(written)
        rel_root, import_name = _module_location(PurePosixPath(entry_key), keys)
        if not import_name:  # 制品根目录的 __init__.py 没有可导入的包名
            return prob("artifact_invalid", f"入口模块 {entry_key} 不在任何包目录内，无法导入")
        sys_path = [_abs_root(root, rel_root)]
        for p in written:
            if p.suffix == ".py":
                r = _abs_root(root, _module_location(p, keys)[0])
                if r not in sys_path:
                    sys_path.append(r)

        cfg_path = work / "config.json"
        result_path = work / "result.json"
        script_path = work / "child.py"
        cfg = {
            "base_file": str(base_file),
            "base_module": _BASE_MODULE,
            "sys_path": sys_path,
            "import_name": import_name,
            "slots_api": spec.slots_api,
        }
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        script_path.write_text(_CHILD_SCRIPT, encoding="utf-8")
        return _launch_child(
            subject=subject,
            spec=spec,
            work=work,
            root=root,
            cmd=[sys.executable, "-I", "-B", str(script_path), str(cfg_path), str(result_path)],
            result_path=result_path,
            import_name=import_name,
            timeout_sec=timeout_sec,
        )


def _launch_child(
    *,
    subject: str,
    spec: BaseSlotsSpec,
    work: Path,
    root: Path,
    cmd: list[str],
    result_path: Path,
    import_name: str,
    timeout_sec: float,
) -> list[Problem]:
    def prob(kind: str, message: str) -> list[Problem]:
        return [Problem(kind=kind, message=message, subject=subject)]

    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # stdout/stderr 落到临时文件，避免孙进程持管道导致挂起；内容不被解析。
    with open(work / "stdout.txt", "wb") as out_f, open(work / "stderr.txt", "wb") as err_f:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
            )
        except OSError as exc:
            return prob("plug_exit_failed", f"无法启动实跑子进程: {exc}")
        timed_out = False
        returncode: int | None = None
        try:
            returncode = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            _kill_group(proc)
    if timed_out:
        return prob("plug_timeout", f"install/plug 实跑超时（{timeout_sec}s）: {import_name}")

    result = _read_result(result_path)
    if result is not None and result.get("ok") is False:
        stage = result.get("stage")
        kind = "plug_call_error" if stage == "plug" else "plug_import_error"
        return prob(
            kind,
            f"{import_name} 阶段 {stage} 抛出 {result.get('error_type')}: {result.get('error')}",
        )
    if returncode != 0:
        return prob("plug_exit_failed", f"实跑子进程退出码 {returncode}: {import_name}")
    if result is None or result.get("ok") is not True or result.get("stage") != "returned":
        return prob(
            "plug_exit_failed", f"实跑子进程退出 0 但没有调用返回后的成功结果: {import_name}"
        )
    if result.get("base_sha256") != spec.sha256:
        return prob("base_sha_mismatch", "子进程实跑的基座字节摘要与基座快照不一致")
    return []


def _kill_group(proc: subprocess.Popen) -> None:
    """结束子进程会话内残留的进程并回收子进程。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL 后不应发生
        pass


def _read_result(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
