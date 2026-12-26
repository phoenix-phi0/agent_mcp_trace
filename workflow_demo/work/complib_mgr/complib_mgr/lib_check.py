"""lib_check 兼容校验：只读转接（第 2 项：追加性与项目校验分支）。

本模块只做两组转接，不读取 CATALOG 或项目文件的字节，也不写任何持久文件：
- _check_append_only：经 registry.load_catalog_only 读取旧 CATALOG，交给 rules.verify_catalog_append_only 核对，原样返回 verdict。
- _check_project：经 assembly.load_project_assembly 读取项目，交给 rules.run_project_rules，保留规则输出的顺序与 severity。

读取失败的异常（CatalogLoadError、ProjectLoadError、ReadOnlyRecoveryError，均退出码 2）原样上抛。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from complib_mgr.assembly import load_project_assembly
from complib_mgr.config import ComplibConfig
from complib_mgr.conformance import (
    ConformanceError, _declared_requires_base, extract_block_exports, inspect_base_slots,
)
from complib_mgr.errors import ComplibError, FatalError
from complib_mgr.models import AppendOnlyVerdict, BaseSlotsSpec, BlockExports, Problem, RegistrySnapshot
from complib_mgr.part_protocol import ProtocolDeclarationError
from complib_mgr.pdm_model import PartInputError, PartModelLoadError, derive_model, model_path
from complib_mgr.registry import load_catalog_only, load_part_model, load_registry, read_block_files
from complib_mgr.rules import run_catalog_rules, run_project_rules, verify_catalog_append_only
from complib_mgr.structure import check_structure


def _check_append_only(reg: RegistrySnapshot, against_catalog: Path) -> AppendOnlyVerdict:
    """把当前 CATALOG 快照与 against_catalog 指定的旧快照比对，原样返回 verdict。"""
    old = load_catalog_only(Path(against_catalog), reg.catalog.complib_dir)
    return verify_catalog_append_only(reg.catalog, old)


def _check_project(reg: RegistrySnapshot, project_dir: Path) -> list[Problem]:
    """读取项目装配并交给项目规则；reg 须带 STATE（reg.state 非 None），由调用方保证。"""
    asm = load_project_assembly(Path(project_dir))
    return run_project_rules(reg, asm)


def _build_exported_map(config: ComplibConfig, reg: RegistrySnapshot) -> tuple[dict[str, BlockExports], list[Problem]]:
    """对 schema==2 条目读制品并静态提取导出；仅提取时的 ConformanceError 转 artifact_unparseable。"""
    exported: dict[str, BlockExports] = {}
    problems: list[Problem] = []
    for entry in reg.catalog.blocks:
        if entry.schema != 2:
            continue
        files = read_block_files(config, entry.part_id, reg)  # 读取失败原样上抛
        try:
            exported[entry.part_id] = extract_block_exports(files.artifact_files)
        except ConformanceError as exc:
            problems.append(Problem("artifact_unparseable", f"制品无法静态解析: {exc}", "error", entry.part_id))
    return exported, problems


def _check_base_requirements(config: ComplibConfig, reg: RegistrySnapshot) -> list[Problem]:
    """静态核对各条目 requires_base 与基座的 slots_api、symbols；无条目声明时不读基座。

    attrs 里有 implements 的条目以声明里的 slots 项为准（与 conformance 相同）；声明非法记
    declaration_invalid 并跳过该条目。
    """
    out: list[Problem] = []
    declared: list[tuple[str, Any]] = []
    for e in reg.catalog.blocks:
        rb = e.requires_base
        if "implements" in e.attrs:
            try:
                rb = _declared_requires_base(e)
            except ProtocolDeclarationError as exc:
                out.append(Problem("declaration_invalid", str(exc), "error", e.part_id))
                continue
        if rb is not None:
            declared.append((e.part_id, rb))
    if not declared:
        return out
    spec: BaseSlotsSpec = inspect_base_slots(config.base_slots_path)
    for pid, rb in declared:
        if not isinstance(rb, dict):
            out.append(Problem("requires_base_invalid", "requires_base 必须是对象", "error", pid))
            continue
        api, symbols = rb.get("slots_api"), rb.get("symbols")
        valid = True
        if isinstance(api, bool) or not isinstance(api, int):
            out.append(Problem("requires_base_invalid", f"requires_base.slots_api 必须是整数: {api!r}", "error", pid))
            valid = False
        if not isinstance(symbols, list) or not all(isinstance(x, str) for x in symbols):
            out.append(Problem("requires_base_invalid", f"requires_base.symbols 必须是字符串数组: {symbols!r}", "error", pid))
            valid = False
        if not valid:
            continue
        if api != spec.slots_api:
            out.append(Problem("slots_api_mismatch", f"requires_base.slots_api={api} 与基座 SLOTS_API={spec.slots_api} 不符", "error", pid))
        for sym in sorted(set(symbols) - spec.symbols):
            out.append(Problem("base_symbol_missing", f"基座 {spec.path} 未导出所需符号: {sym}", "error", pid))
    return out


def _sorted(problems: list[Problem]) -> list[Problem]:
    return sorted(problems, key=lambda p: (p.kind, p.subject or ""))  # sorted 稳定，同键保留产出顺序


def _to_dict(p: Problem) -> dict[str, Any]:
    return {"kind": p.kind, "part_id": p.subject or "", "message": p.message, "severity": p.severity}


def check_library_and_project(
    config: ComplibConfig,
    *,
    project_dir: Path | None = None,
    catalog_only: bool = False,
    against_catalog: Path | None = None,
) -> dict[str, Any]:
    """只读组合校验，返回 {ok, blocks, problems, warnings}（有 against_catalog 时另加 append_only）。"""
    require_state = not (catalog_only and against_catalog is not None)
    model = None
    if require_state:
        try:
            reg, model = load_part_model(config, require_state=True)
        except PartModelLoadError as exc:
            if exc.source != "derive":
                raise
            reg = load_registry(config, require_state=True)
    else:
        reg = load_registry(config, require_state=False)
        try:
            model = derive_model(reg.catalog.blocks, model_path(config))
        except PartInputError:
            # 目录规则仍负责报告推导失败的根因。
            pass

    exported_map, extra = _build_exported_map(config, reg)
    problems: list[Problem] = list(extra)
    problems += run_catalog_rules(reg, exported_map=exported_map)
    problems += _check_base_requirements(config, reg)
    if model is not None:
        problems += check_structure(model)

    verdict: AppendOnlyVerdict | None = None
    if against_catalog is not None:
        verdict = _check_append_only(reg, against_catalog)
        problems += verdict.problems
        if not verdict.ok and not any(p.severity == "error" for p in verdict.problems):
            problems.append(Problem("catalog_not_append_only", "CATALOG 不满足只追加", "error", None))

    if project_dir is not None and not catalog_only:
        problems += _check_project(reg, project_dir)

    errors = _sorted([p for p in problems if p.severity == "error"])
    warnings = _sorted([p for p in problems if p.severity == "warning"])
    result: dict[str, Any] = {
        "ok": not errors,
        "blocks": len(reg.catalog.blocks),
        "problems": [_to_dict(p) for p in errors],
        "warnings": [_to_dict(p) for p in warnings],
    }
    if verdict is not None:
        result["append_only"] = verdict.ok
    return result


# ---------------------------------------------------------------------------
# 命令行壳：参数解析、报告输出与退出码映射（不含校验逻辑）
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m complib_mgr.lib_check",
        description="兼容校验：stdout 输出单段 JSON 报告。",
        allow_abbrev=False,
    )
    # 路径先以字符串接收，统一由 _to_path 转换，以便拒绝空字符串。
    parser.add_argument("--complib", metavar="DIR", default=None, help="组件库根目录（默认沿用配置）")
    parser.add_argument("--catalog", metavar="FILE", default=None, help="CATALOG 文件（覆盖默认位置）")
    parser.add_argument("--state", metavar="FILE", default=None, help="STATE 文件（默认 组件库父目录/STATE.json）")
    parser.add_argument("--base-slots", metavar="FILE", default=None, help="基座 slots.py（默认沿用配置）")
    parser.add_argument("--project", metavar="DIR", default=None, help="项目目录，检查项目规则")
    parser.add_argument("--catalog-only", action="store_true", help="只检查组件库，不读项目")
    parser.add_argument("--against", metavar="OLD_CATALOG", default=None, help="旧 CATALOG，核对只追加性")
    return parser


def _to_path(value: str, flag: str) -> Path:
    """命令行路径转 Path；空白或不能编码的路径按参数错误处理（退出码 2）。"""
    if value.strip() == "":
        raise FatalError(f"{flag} 不能为空字符串")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise FatalError(f"{flag} 路径不能编码为 UTF-8") from exc
    return Path(value)


def _config_from_args(args: argparse.Namespace) -> ComplibConfig:
    """只把显式给出的参数写入配置，省略者沿用 ComplibConfig 的默认值。"""
    kwargs: dict[str, Any] = {}
    if args.complib is not None:
        kwargs["complib_dir"] = _to_path(args.complib, "--complib")
    if args.state is not None:
        kwargs["state_path"] = _to_path(args.state, "--state")
    if args.catalog is not None:
        kwargs["catalog_path"] = _to_path(args.catalog, "--catalog")
    if args.base_slots is not None:
        kwargs["base_slots_path"] = _to_path(args.base_slots, "--base-slots")
    return ComplibConfig(**kwargs)


def main(argv: list[str] | None = None) -> int:
    """命令行入口，返回退出码：0 通过（仅警告也是 0），1 规则问题或非追加，2 致命错误或参数错误。

    致命错误优先：异常一律映射为其 exit_code，且此时不输出报告。
    """
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse 对参数错误退出码为 2；--help 为 0
        return exc.code if isinstance(exc.code, int) else 2

    if args.project is None and not args.catalog_only:
        print("参数错误：未传 --catalog-only 时必须给出 --project", file=sys.stderr)
        return 2

    try:
        config = _config_from_args(args)
        project_dir = _to_path(args.project, "--project") if args.project is not None else None
        against = _to_path(args.against, "--against") if args.against is not None else None
        result = check_library_and_project(
            config,
            project_dir=project_dir,
            catalog_only=args.catalog_only,
            against_catalog=against,
        )
    except ComplibError as exc:
        print(f"{type(exc).__name__}: {exc.message}", file=sys.stderr)
        return exc.exit_code

    print(json.dumps(result, ensure_ascii=False, indent=2))
    failed = bool(result["problems"]) or result.get("append_only") is False
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
