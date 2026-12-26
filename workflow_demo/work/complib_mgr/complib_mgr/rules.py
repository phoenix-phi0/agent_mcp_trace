"""M2 纯函数规则引擎（目录规则部分）。

无文件或子进程 IO；只读 RegistrySnapshot / BlockExports 等内存对象。
"""

from __future__ import annotations

import re
from typing import AbstractSet as Set
from typing import Callable, Mapping, Sequence

from complib_mgr.models import (
    AppendOnlyVerdict, BlockEntry, BlockExports, CatalogSnapshot, ClosureResult,
    FFFVerdict, Problem, ProjectAssembly, RegistrySnapshot, TestRunReport,
    is_runtime_artifact_path,
)

CatalogRule = Callable[[RegistrySnapshot, "Mapping[str, BlockExports] | None"], "list[Problem]"]
ProjectRule = Callable[[RegistrySnapshot, ProjectAssembly], "list[Problem]"]

SCHEMA2_REQUIRED = (
    "name", "version", "schema", "kind", "files", "interface",
    "attrs", "replaces", "compat",
)
SCHEMA2_OPTIONAL = ("tests", "depends")
_RESTRICTED = ("停止新用", "禁用")


def _schema2_entries(reg: RegistrySnapshot) -> list[BlockEntry]:
    return [b for b in reg.catalog.blocks if isinstance(b.raw, dict) and "schema" in b.raw]


def rule_legacy(reg: RegistrySnapshot, exported_map=None) -> list[Problem]:
    """旧版兼容：零件号全局唯一、part_id 与 name@version 一致。"""
    out: list[Problem] = []
    seen: set[str] = set()
    for b in reg.catalog.blocks:
        if b.part_id in seen:
            out.append(Problem("duplicate_part", f"零件号重复：{b.part_id}", subject=b.part_id))
        seen.add(b.part_id)
        if b.part_id != f"{b.name}@{b.version}":
            out.append(Problem("part_id_mismatch",
                               f"零件号 {b.part_id} 与 name@version 不一致", subject=b.part_id))
    return out


def rule_schema2(reg: RegistrySnapshot, exported_map=None) -> list[Problem]:
    out: list[Problem] = []
    for b in _schema2_entries(reg):
        raw = b.raw
        if raw.get("schema") != 2:
            out.append(Problem("schema_invalid", f"{b.part_id} 的 schema 必须为 2", subject=b.part_id))
            continue
        required = list(SCHEMA2_REQUIRED)
        allowed = set(SCHEMA2_REQUIRED) | set(SCHEMA2_OPTIONAL)
        if raw.get("kind") == "component":
            allowed.add("requires_base")
            # 有非空 implements 即算有声明；声明内容由 conformance 门禁核对
            implements = b.attrs.get("implements")
            if not (isinstance(implements, list) and implements):
                required.append("requires_base")
        for f in required:
            if f not in raw:
                out.append(Problem("schema_missing_field",
                                   f"{b.part_id} 缺少必填字段 {f}", subject=b.part_id))
        for f in sorted(k for k in raw if k not in allowed):
            out.append(Problem("schema_unknown_field",
                               f"{b.part_id} 含未知顶层字段 {f}", subject=b.part_id))
    return out


def rule_interface_one_symbol(reg: RegistrySnapshot, exported_map=None) -> list[Problem]:
    out: list[Problem] = []
    for b in _schema2_entries(reg):
        v = b.raw.get("interface")
        if isinstance(v, str):
            items = v.split("\n") if "\n" in v.strip() else [v]
            if "\n" in v.strip():
                out.append(Problem("interface_multi_symbol",
                                   f"{b.part_id} interface 字符串须是单个符号", subject=b.part_id))
                continue
        elif isinstance(v, (list, tuple)):
            items = list(v)
        else:
            continue
        for it in items:
            s = it.strip() if isinstance(it, str) else None
            if not s or re.search(r"[\s,;]", s):
                out.append(Problem("interface_multi_symbol",
                                   f"{b.part_id} interface 条目须为单个符号：{it!r}",
                                   subject=b.part_id))
    return out


def rule_new_depends_restricted(reg: RegistrySnapshot, exported_map=None) -> list[Problem]:
    if reg.state is None:
        return []
    out: list[Problem] = []
    for b in _schema2_entries(reg):
        for dep in b.depends:
            st = reg.state.entries.get(dep)
            if st is not None and st.status in _RESTRICTED:
                kind = "dependency_disabled" if st.status == "禁用" else "dependency_stopped_new_use"
                out.append(Problem(kind, f"新条目 {b.part_id} 依赖{st.status}件 {dep}",
                                   subject=dep))
    return out


def rule_exports(reg: RegistrySnapshot, exported_map: Mapping[str, BlockExports] | None) -> list[Problem]:
    if not exported_map:
        return []
    out: list[Problem] = []
    for part_id in sorted(exported_map):
        exp = exported_map[part_id]
        b = reg.by_part.get(part_id)
        if b is None:
            out.append(Problem("export_unknown_part", f"导出信息对应未知零件 {part_id}",
                               subject=part_id))
            continue
        if exp.block_name != b.name:
            out.append(Problem("export_name_mismatch",
                               f"{part_id} BLOCK_NAME={exp.block_name!r} 与条目名称 {b.name!r} 不一致",
                               subject=part_id))
        if exp.block_version != b.version:
            out.append(Problem("export_version_mismatch",
                               f"{part_id} BLOCK_VERSION={exp.block_version!r} 与条目版本 {b.version!r} 不一致",
                               subject=part_id))
        for sym in b.interface:
            if sym.strip() not in exp.symbols:
                out.append(Problem("export_symbol_missing",
                                   f"{part_id} 未导出 interface 符号 {sym}", subject=part_id))
    return out


def rule_state(reg: RegistrySnapshot, exported_map=None) -> list[Problem]:
    st = reg.state
    if st is None:
        return []
    out: list[Problem] = []
    cat = {b.part_id for b in reg.catalog.blocks}
    for pid in sorted(cat - set(st.entries)):
        out.append(Problem("state_missing_part", f"STATE 缺少零件 {pid}", subject=pid))
    for pid in sorted(set(st.entries) - cat):
        out.append(Problem("state_unknown_part", f"STATE 含 CATALOG 没有的零件 {pid}", subject=pid))
    names: dict[str, set[str]] = {}
    for pid in st.preferred:
        e = st.entries.get(pid)
        if e is None or e.status != "active":
            out.append(Problem("state_preferred_invalid", f"preferred 零件 {pid} 不是 active",
                               subject=pid))
        names.setdefault(pid.rsplit("@", 1)[0], set()).add(pid)
    for name, pids in sorted(names.items()):
        if len(pids) > 1:
            out.append(Problem("state_preferred_conflict",
                               f"preferred 中同名 {name} 有多个版本：{sorted(pids)}",
                               subject=name))
    for pid in sorted(st.legacy_attrs):
        b = reg.by_part.get(pid)
        if b is None:
            out.append(Problem("state_legacy_attrs_invalid",
                               f"legacy_attrs 指向不存在的零件 {pid}", subject=pid))
        elif isinstance(b.raw, dict) and "schema" in b.raw:
            out.append(Problem("state_legacy_attrs_invalid",
                               f"legacy_attrs 只能给无 schema 的旧条目：{pid}", subject=pid))
    return out


CATALOG_RULES: tuple[CatalogRule, ...] = (
    rule_legacy,
    rule_schema2,
    rule_interface_one_symbol,
    rule_new_depends_restricted,
    rule_exports,
    rule_state,
)


def run_catalog_rules(
    reg: RegistrySnapshot,
    *,
    exported_map: Mapping[str, BlockExports] | None = None,
    rules: Sequence[CatalogRule] | None = None,
) -> list[Problem]:
    selected = CATALOG_RULES if rules is None else tuple(rules)
    out: list[Problem] = []
    for rule in selected:
        out.extend(rule(reg, exported_map))
    return out


# ---------------------------------------------------------------------------
# 闭包、追加性、FFF
# ---------------------------------------------------------------------------


def _name_of(part_id: str) -> str:
    return part_id.rsplit("@", 1)[0]


def resolve_dependency_closure(
    root_part_ids: Sequence[str], reg: RegistrySnapshot
) -> ClosureResult:
    """展开根及传递依赖：parts 为拓扑序（依赖在前），未知件与同名多版本冲突全部收集。"""
    parts: list[str] = []
    unknown: list[str] = []
    done: set[str] = set()
    visiting: set[str] = set()
    seen_unknown: set[str] = set()
    for root in root_part_ids:
        # 迭代式后序 DFS，避免深依赖链触发递归上限
        stack: list[tuple[str, int]] = [(root, 0)]
        while stack:
            pid, idx = stack.pop()
            if idx == 0:
                if pid in done or pid in visiting:
                    continue
                if pid not in reg.by_part:
                    if pid not in seen_unknown:
                        seen_unknown.add(pid)
                        unknown.append(pid)
                    continue
                visiting.add(pid)
            deps = reg.by_part[pid].depends
            if idx < len(deps):
                stack.append((pid, idx + 1))
                stack.append((deps[idx], 0))
            else:
                visiting.discard(pid)
                done.add(pid)
                parts.append(pid)
    by_name: dict[str, list[str]] = {}
    for pid in parts:
        by_name.setdefault(_name_of(pid), []).append(pid)
    conflicts = tuple(
        (n, tuple(ids)) for n, ids in by_name.items() if len(set(ids)) > 1
    )
    return ClosureResult(parts=tuple(parts), unknown=tuple(unknown), conflicts=conflicts)


def verify_catalog_append_only(
    current: CatalogSnapshot, against_old: CatalogSnapshot
) -> AppendOnlyVerdict:
    old_n = len(against_old.blocks)
    new_n = len(current.blocks)
    problems: list[Problem] = []
    if new_n < old_n:
        problems.append(Problem(
            "catalog_shrunk", f"CATALOG 条目数由 {old_n} 减少为 {new_n}，违反只追加"))
    for i in range(min(old_n, new_n)):
        o, c = against_old.blocks[i], current.blocks[i]
        if o.entry_sha != c.entry_sha:
            problems.append(Problem(
                "catalog_entry_changed",
                f"第 {i} 位条目与旧版不一致：旧 {o.part_id}，现 {c.part_id}（sha 不同）",
                subject=o.part_id))
    return AppendOnlyVerdict(ok=not problems, old_count=old_n, new_count=new_n, problems=problems)


def evaluate_fff(
    old_entry: BlockEntry | None,
    candidate_entry: BlockEntry,
    *,
    old_symbols: Set[str],
    candidate_symbols: Set[str],
    candidate_artifact_shas: Mapping[str, str],
    cross_test_report: TestRunReport | None,
) -> FFFVerdict:
    prev = candidate_entry.version - 1
    if (
        prev < 1
        or prev not in candidate_entry.compat
        or (old_entry is not None and (old_entry.name != candidate_entry.name
                                       or old_entry.version != prev))
    ):
        return FFFVerdict(False, "not_applicable", ("候选不是同名升一版或 compat 不含上一版",))
    if old_entry is None:
        return FFFVerdict(False, "no_evidence", (f"旧件 {candidate_entry.name}@{prev} 缺失",))
    if not old_entry.tests:
        return FFFVerdict(False, "no_evidence", (f"旧件 {old_entry.part_id} 无契约 tests",))
    reasons: list[str] = []
    r = cross_test_report
    if r is None:
        reasons.append("缺少跨版本测试报告")
    else:
        files = set(candidate_entry.files)
        if set(candidate_artifact_shas) != files:
            reasons.append("候选制品摘要键集合与候选 files 不一致")
        else:
            bad = sorted(p for p in files
                         if r.artifact_shas.get(p) != candidate_artifact_shas[p])
            if bad:
                reasons.append(f"跨版本测试报告的制品 sha 与候选实际制品不符：{bad}")
        if r.skipped > 0:
            reasons.append(f"skipped={r.skipped} > 0")
        if r.passed < 1:
            reasons.append(f"passed={r.passed} < 1")
        if r.failed > 0:
            reasons.append(f"failed={r.failed} > 0")
        if r.errors > 0:
            reasons.append(f"errors={r.errors} > 0")
    missing = sorted(set(old_symbols) - set(candidate_symbols))
    if missing:
        reasons.append(f"候选未覆盖旧符号：{missing}")
    if reasons:
        return FFFVerdict(False, "incompatible", tuple(reasons))
    return FFFVerdict(True, "compatible", ())


# ---------------------------------------------------------------------------
# 项目规则：闭包、三方相等、生命周期
# ---------------------------------------------------------------------------


def rule_project_closure(reg: RegistrySnapshot, asm: ProjectAssembly) -> list[Problem]:
    res = resolve_dependency_closure(asm.design_bom, reg)
    out: list[Problem] = []
    for name, ids in res.conflicts:
        out.append(Problem("dependency_version",
                           f"依赖闭包内 {name} 有多个版本：{list(ids)}", subject=name))
    for pid in res.unknown:
        out.append(Problem("dependency_unknown", f"依赖未知零件 {pid}", subject=pid))
    return out


def _is_nonneg_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _read_manifest(asm: ProjectAssembly):
    """返回 (problems, parts_dict|None)；parts_dict 为 None 表示整份不可读。"""
    probs: list[Problem] = []
    if asm.manifest_error is not None:
        probs.append(Problem("manifest_mismatch", f"MANIFEST 不可读：{asm.manifest_error}"))
        return probs, None
    m = asm.manifest
    if m is None:
        return probs, None
    parts = m.get("parts") if isinstance(m, dict) else None
    if not isinstance(parts, dict):
        probs.append(Problem("manifest_mismatch", "MANIFEST.parts 不是对象"))
        return probs, None
    return probs, parts


def _declared_files(rec) -> dict[str, str] | None:
    if not isinstance(rec, dict):
        return None
    f = rec.get("files")
    if not isinstance(f, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in f.items()):
        return None
    return f


def rule_project_three_way(reg: RegistrySnapshot, asm: ProjectAssembly) -> list[Problem]:
    res = resolve_dependency_closure(asm.design_bom, reg)
    closure = list(res.parts)
    disk = {k: v for k, v in asm.disk_file_shas.items() if not is_runtime_artifact_path(k)}
    expected_files = {
        pid: tuple(k for k in reg.by_part[pid].files if not is_runtime_artifact_path(k))
        for pid in closure
    }
    out, parts = _read_manifest(asm)
    if asm.manifest is None and asm.manifest_error is None:
        out.append(Problem("manifest_missing", "MANIFEST 缺失"))
    # 闭包预期文件在磁盘缺失（不依赖清单内容）
    for pid in closure:
        for k in expected_files[pid]:
            if k not in disk:
                out.append(Problem("manifest_missing", f"{pid} 预期文件 {k} 在磁盘缺失", subject=pid))
    if parts is None:
        return out
    cset = set(closure)
    declared_union: set[str] = set()
    for pid in sorted(set(parts) - cset):
        out.append(Problem("manifest_extra", f"MANIFEST 含闭包之外的零件 {pid}", subject=pid))
    for pid in closure:
        if pid not in parts:
            out.append(Problem("manifest_missing", f"MANIFEST 缺少闭包零件 {pid}", subject=pid))
    for pid in sorted(parts):
        rec = parts[pid]
        if not isinstance(rec, dict):
            out.append(Problem("manifest_mismatch", f"MANIFEST 零件记录 {pid} 不是对象", subject=pid))
            continue
        files = _declared_files(rec)
        if files is None:
            out.append(Problem("manifest_mismatch",
                               f"MANIFEST 零件 {pid} 的 files 不是路径到摘要字符串的映射", subject=pid))
        entry = reg.by_part.get(pid) if pid in cset else None
        if entry is not None and rec.get("entry_sha") != entry.entry_sha:
            out.append(Problem("manifest_mismatch", f"{pid} entry_sha 与 CATALOG 不符", subject=pid))
        if files is None:
            continue
        files = {k: v for k, v in files.items() if not is_runtime_artifact_path(k)}
        declared_union |= set(files)
        expected = set(expected_files[pid]) if entry is not None else set()
        if entry is not None:
            for k in sorted(set(files) - expected):
                out.append(Problem("manifest_extra", f"{pid} 声明了超出条目的文件 {k}", subject=pid))
            for k in sorted(expected - set(files)):
                out.append(Problem("manifest_missing", f"{pid} 漏声明文件 {k}", subject=pid))
        for k in sorted(files):
            if k not in disk:
                out.append(Problem("manifest_extra", f"{pid} 声明的文件 {k} 不在磁盘", subject=pid))
                if k not in expected:  # 预期文件缺失已在上面报过
                    out.append(Problem("manifest_missing", f"{pid} 声明的文件 {k} 在磁盘缺失",
                                       subject=pid))
            elif files[k] != disk[k]:
                out.append(Problem("manifest_mismatch", f"{pid} 文件 {k} 摘要与磁盘不符", subject=pid))
    for k in sorted(set(disk) - declared_union):
        out.append(Problem("manifest_extra", f"磁盘文件 {k} 未被任何 MANIFEST 零件声明"))
    return out


def rule_project_lifecycle(reg: RegistrySnapshot, asm: ProjectAssembly) -> list[Problem]:
    st = reg.state
    if st is None:
        return []
    res = resolve_dependency_closure(asm.design_bom, reg)
    _, parts = _read_manifest(asm)
    out: list[Problem] = []
    for pid in res.parts:
        e = st.entries.get(pid)
        if e is None or e.status == "active":
            continue
        if e.status == "禁用":
            out.append(Problem("part_disabled", f"项目使用了禁用件 {pid}", subject=pid))
            continue
        rec = parts.get(pid) if parts is not None else None
        added = rec.get("added_rev") if isinstance(rec, dict) else None
        if _is_nonneg_int(added) and added < e.since_rev:
            out.append(Problem("part_stopped_new_use",
                               f"{pid} 为停止新用件（历史使用，added_rev={added}）",
                               severity="warning", subject=pid))
        else:
            out.append(Problem("part_stopped_new_use", f"{pid} 为停止新用件，不得新增使用",
                               subject=pid))
    return out


PROJECT_RULES: tuple[ProjectRule, ...] = (
    rule_project_closure,
    rule_project_three_way,
    rule_project_lifecycle,
)


def run_project_rules(
    reg: RegistrySnapshot,
    asm: ProjectAssembly,
    *,
    rules: Sequence[ProjectRule] | None = None,
) -> list[Problem]:
    if reg.state is None:
        raise ValueError("run_project_rules 要求 reg.state 非 None")
    selected = PROJECT_RULES if rules is None else tuple(rules)
    out: list[Problem] = []
    for rule in selected:
        out.extend(rule(reg, asm))
    return out
