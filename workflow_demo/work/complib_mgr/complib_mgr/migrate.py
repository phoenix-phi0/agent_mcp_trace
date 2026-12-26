"""旧组件库和项目装配的迁移计划、写入及退回。"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from datetime import datetime, timezone
from dataclasses import replace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from complib_mgr import assembly, pdm_model, registry, store_tx, structure
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ComplibError, ValidationProblemError
from complib_mgr.models import RegistrySnapshot, canonical_sha256, is_runtime_artifact_path


class MigrationVerifyError(ValidationProblemError):
    """迁移对照不一致，携带报告及写入、撤销结果。"""

    exit_code = 1

    def __init__(
        self, message: str, report: dict[str, Any], snapshot_seq: int | None = None,
        rollback_status: Literal["not_written", "reverted", "kept", "unknown"] = "not_written",
    ) -> None:
        super().__init__(message)
        self.report = report
        self.snapshot_seq = snapshot_seq
        self.rollback_status = rollback_status


class MigrationStateError(ValidationProblemError):
    """当前库状态无法进行迁移操作，消息包含后续操作指引。"""

    exit_code = 1


def _validate_projects(project_dirs: Sequence[Path], library_only: bool) -> tuple[Path, ...]:
    projects = tuple(project_dirs)
    if library_only and projects:
        raise pdm_model.PartInputError("library_only 与项目目录不能同时指定")
    for path in projects:
        if not isinstance(path, Path) or not path.is_absolute():
            raise pdm_model.PartInputError("项目目录必须是绝对路径")
        try:
            str(path).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise pdm_model.PartInputError("项目目录必须能用 UTF-8 编码") from exc
        if "\x00" in str(path):
            raise pdm_model.PartInputError("项目目录含非法字符")
    return projects


def _check_pending(config: ComplibConfig, projects: Sequence[Path]) -> None:
    dirs = {
        registry._locate_catalog(config, None).parent,
        Path(config.state_path).parent,
        pdm_model.model_path(config).parent,
        config.complib_dir,
    }
    for project in projects:
        dirs.update(assembly._project_transaction_dirs(project))
    if store_tx.has_pending_tx(sorted(dirs)):
        raise MigrationStateError("存在待恢复事务，请在可写环境跑一次 lib_check 完成恢复后重试")


def _file_evidence(files: Mapping[str, str]) -> dict[str, str]:
    return {path: sha for path, sha in files.items() if not is_runtime_artifact_path(path)}


def _project_plan(project_dir: Path, model: pdm_model.PartModel,
                  warnings: list[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
    """返回项目报告及是否存在可用的声明来源。"""
    result = {
        "project_dir": str(project_dir), "manifest_present": False,
        "manifest_sha": None, "contract_sha": None, "lib_file_shas": {},
        "parts": {}, "unknown_parts": [], "error": None,
    }
    try:
        project = assembly.load_project_assembly(project_dir, require_lib=False)
    except assembly.ProjectLoadError as exc:
        result["error"] = str(exc)
        return result, False

    result["contract_sha"] = canonical_sha256(project.contract_bytes)
    result["lib_file_shas"] = _file_evidence(project.disk_file_shas)
    has_design_bom = "lib" in json.loads(project.contract_bytes)
    if project.manifest_bytes is None:
        if not has_design_bom:
            warnings.append({
                "kind": "project_no_declared_parts", "subject": str(project_dir),
                "message": "既无 MANIFEST 也无 lib，零件映射未核对，只冻结文件证据",
            })
            return result, False
        part_ids = project.design_bom
    else:
        result["manifest_present"] = True
        result["manifest_sha"] = canonical_sha256(project.manifest_bytes)
        if (project.manifest_error is not None or project.manifest is None
                or not isinstance(project.manifest.get("parts"), dict)):
            result["error"] = project.manifest_error or "MANIFEST parts 必须为对象"
            return result, has_design_bom
        part_ids = project.manifest["parts"]
        if not has_design_bom:
            warnings.append({
                "kind": "project_no_design_bom", "subject": str(project_dir),
                "message": "CONTRACT.json 无 lib、仅按 MANIFEST 核对",
            })

    for part_id in part_ids:
        try:
            result["parts"][part_id] = pdm_model.resolve_alias(model, part_id).rev_id
        except pdm_model.PartNotFoundError:
            result["unknown_parts"].append(part_id)
    return result, True


def plan_migration(
    config: ComplibConfig,
    project_dirs: Sequence[Path] = (),
    *,
    categories: Mapping[str, str | None] | None = None,
    library_only: bool = False,
) -> dict[str, Any]:
    """推导目标模型及八项对照，返回可 JSON 序列化的报告。"""
    report, _, _ = _build_plan(config, project_dirs, categories=categories, library_only=library_only)
    return report


def _build_plan(
    config: ComplibConfig,
    project_dirs: Sequence[Path],
    *,
    categories: Mapping[str, str | None] | None,
    library_only: bool,
) -> tuple[dict[str, Any], RegistrySnapshot, pdm_model.PartModel]:
    """保留生成报告时所用的 registry 快照和目标模型。"""
    projects = _validate_projects(project_dirs, library_only)
    _check_pending(config, projects)
    reg, existing = registry.load_part_model(config)
    # raw 保留同一次快照中的 CATALOG 原条目；重用 registry 的纯解析，
    # 避免 STATE.legacy_attrs 进入目标模型或第二次读取造成快照混用。
    blocks = tuple(registry._parse_entry(reg.catalog.path, i, block.raw)
                   for i, block in enumerate(reg.catalog.blocks))
    # 仅过滤用于读取制品证据的路径，原始 CATALOG 和模型仍使用完整条目。
    evidence_reg = replace(reg, by_part={
        pid: replace(entry,
                     files=tuple(p for p in entry.files if not is_runtime_artifact_path(p)),
                     tests=tuple(p for p in entry.tests if not is_runtime_artifact_path(p)))
        for pid, entry in reg.by_part.items()
    })
    if categories and not blocks:
        raise pdm_model.PartInputError("空 CATALOG 不允许指定零件分类")
    model = pdm_model.derive_model(blocks, pdm_model.model_path(config), categories=categories)
    cycle = structure.find_cycle(model)
    codes = {} if cycle is not None else structure.low_level_codes(model)
    masters = [
        {"master_id": m.master_id, "name": m.name, "category": m.category,
         "package_name": m.package_name, "target_dir": m.target_dir,
         "superseded_by": m.superseded_by, "llc": codes.get(m.master_id)}
        for m in model.masters.values()
    ]
    items = []
    links_ok = True
    previous_by_name: dict[str, dict[int, str]] = {}
    prior_parts: dict[str, str] = {}
    for index, block in enumerate(blocks):
        rev_id = model.aliases.get(block.part_id)
        revision = model.revisions.get(rev_id)
        if revision is None:
            links_ok = False
            continue
        master = model.masters[revision.master_id]
        supersedes = None
        if revision.rev > 1:
            decision = "new_revision"
        else:
            # 记录已由 pdm_model 分配的前驱 Master；replaces 优先，
            # 否则取已登记的最近低版本（包括同一前驱的多个后继）。
            prior = prior_parts.get(block.replaces)
            if prior is None:
                versions = previous_by_name.get(block.name, {})
                lower = max((v for v in versions if v < block.version), default=None)
                prior = versions.get(lower)
            supersedes = prior
            decision = "new_master_supersedes" if supersedes is not None else "new_master"
        previous_by_name.setdefault(block.name, {})[block.version] = master.master_id
        prior_parts[block.part_id] = master.master_id

        files = {}
        file_error = None
        try:
            contents = registry.read_block_files(config, block.part_id, evidence_reg)
            files = {path: canonical_sha256(data) for path, data in contents.artifact_files.items()
                     if not is_runtime_artifact_path(path)}
        except registry.CatalogLoadError as exc:
            file_error = str(exc)
        state = reg.state.entries.get(block.part_id)
        links = [
            {"link_id": link.link_id, "position": link.position,
             "child_master": link.child_master, "legacy_depends": link.attrs.get("legacy_depends")}
            for link in revision.links
        ]
        unresolved = list(revision.attrs.get("legacy_unresolved_depends", []))
        expected_links = [(dep, model.revisions[model.aliases[dep]].master_id)
                          for dep in block.depends if dep in model.aliases
                          and model.aliases[dep] in model.revisions]
        links_ok &= (not unresolved and len(expected_links) == len(block.depends)
                     and [(link["legacy_depends"], link["child_master"]) for link in links] == expected_links)
        items.append({
            "part_id": block.part_id, "legacy_index": index,
            "master_id": master.master_id, "rev_id": revision.rev_id, "rev": revision.rev,
            "name": master.name, "category": master.category, "package_name": master.package_name,
            "target_dir": master.target_dir, "status": state.status if state else None,
            "since_rev": state.since_rev if state else None, "decision": decision,
            "supersedes_master": supersedes, "files": files, "file_error": file_error,
            "links": links, "unresolved_depends": unresolved,
        })

    warnings = [{"kind": p.kind, "message": p.message, "subject": p.subject}
                for p in structure.check_structure(model) if p.severity == "warning"]
    project_results = [_project_plan(project, model, warnings) for project in projects]
    project_reports = [report for report, _ in project_results]
    projects_verified = any(has_declaration for _, has_declaration in project_results)
    checks = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    count = len(blocks)
    check("count", count == len(items) == len(model.revisions) == len(model.aliases),
          f"CATALOG={count}, items={len(items)}, revisions={len(model.revisions)}, aliases={len(model.aliases)}")
    alias_ok = (
        set(model.aliases) == {b.part_id for b in blocks}
        and len(set(model.aliases.values())) == len(model.aliases)
        and set(model.aliases.values()) == set(model.revisions)
        and all(model.revisions[rid].has_code and model.revisions[rid].legacy_part_id == pid
                for pid, rid in model.aliases.items() if rid in model.revisions)
    )
    check("alias_bijection", alias_ok, "CATALOG 零件号与带代码修订一一对应" if alias_ok else "别名与修订不一致")
    location_ok = len(items) == count and all(
        item["legacy_index"] == i and item["part_id"] == block.part_id
        and set(item["files"]) == {p for p in block.files if not is_runtime_artifact_path(p)}
        for i, (item, block) in enumerate(zip(items, blocks))
    )
    check("location", location_ok, "核对 CATALOG 顺序与制品路径集合")
    check("file_hash", all(item["file_error"] is None for item in items),
          "核对各件制品文件读取和 SHA-256")
    check("state", all(block.part_id in reg.state.entries for block in blocks),
          "核对每条 CATALOG 记录的 STATE 状态")
    check("links", links_ok, "核对依赖顺序、子 Master 及未解析依赖")
    project_detail = "核对项目零件映射" if projects_verified else "项目未核对"
    undeclared = [w["subject"] for w in warnings if w["kind"] == "project_no_declared_parts"]
    if undeclared:
        project_detail += "；无声明,映射未核对：" + "、".join(undeclared)
    check("projects", all(p["error"] is None and not p["unknown_parts"]
                          and len(set(p["parts"].values())) == len(p["parts"]) for p in project_reports),
          project_detail)
    check("structure_acyclic", cycle is None,
          "结构无环" if cycle is None else "结构成环：" + " -> ".join(cycle))

    report = {
        "already_migrated": existing.persisted, "catalog_default": registry.is_default_catalog(config),
        "model_path": str(model.path), "projects_verified": projects_verified,
        "counts": {"catalog_entries": count, "masters": len(model.masters),
                   "revisions": len(model.revisions), "links": sum(len(r.links) for r in model.revisions.values()),
                   "aliases": len(model.aliases)},
        "items": items, "masters": masters, "projects": project_reports,
        "verification": {"ok": all(c["ok"] for c in checks), "checks": checks},
        "cycle": list(cycle) if cycle is not None else None,
        "warnings": warnings,
    }
    return report, reg, model


def _sha(data: bytes | None) -> str | None:
    return canonical_sha256(data) if data is not None else None


def _next_snapshot(model_path: Path) -> tuple[int, Path]:
    seq = 1
    while True:
        path = model_path.with_name(f"MIGRATION-{seq}.json")
        if store_tx.read_consistent([path])[path] is None:
            return seq, path
        seq += 1


def _project_evidence(report: dict[str, Any]) -> list[dict[str, Any]]:
    fields = ("project_dir", "manifest_present", "manifest_sha", "contract_sha",
              "lib_file_shas", "parts")
    return [
        {**{key: project[key] for key in fields},
         "lib_file_shas": _file_evidence(project["lib_file_shas"])}
        for project in report["projects"]
    ]


def _artifact_evidence(report: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {item["part_id"]: _file_evidence(item["files"]) for item in report["items"]}


def _main_guards(config: ComplibConfig, snapshot: dict[str, Any]) -> list[tuple[Path, str]]:
    return [(registry._locate_catalog(config, None), snapshot["catalog_sha"]),
            (registry._abs(Path(config.state_path)), snapshot["state_sha"])]


def _main_unchanged(config: ComplibConfig, snapshot: dict[str, Any]) -> bool:
    guards = _main_guards(config, snapshot)
    if [str(path) for path, _ in guards] != [snapshot["catalog_path"], snapshot["state_path"]]:
        return False
    got = store_tx.read_consistent([path for path, _ in guards])
    return all(_sha(got[path]) == expected for path, expected in guards)


def _verify_written(config: ComplibConfig, projects: Sequence[Path],
                    categories: Mapping[str, str | None] | None, library_only: bool,
                    snapshot: dict[str, Any]) -> bool:
    """重算八项并逐项核对本次写入的模型、制品和项目证据。"""
    path = Path(snapshot["model_path"])
    if _sha(store_tx.read_consistent([path])[path]) != snapshot["model_sha"]:
        return False
    try:
        report, reg, _ = _build_plan(config, projects, categories=categories,
                                     library_only=library_only)
    except (registry.CatalogLoadError, registry.StateLoadError, pdm_model.PartModelLoadError,
            pdm_model.PartInputError, store_tx.StoreIOError, store_tx.ReadOnlyRecoveryError,
            MigrationStateError):
        return False
    return (
        report["already_migrated"] and report["verification"]["ok"]
        and reg.catalog.catalog_sha == snapshot["catalog_sha"]
        and reg.state.state_sha == snapshot["state_sha"]
        and report["counts"] == snapshot["counts"]
        and report["verification"] == snapshot["verification"]
        and report["projects_verified"] == snapshot["projects_verified"]
        and _artifact_evidence(report) == {
            pid: _file_evidence(files) for pid, files in snapshot["file_shas"].items()
        }
        and _project_evidence(report) == _project_evidence(snapshot)
        and _sha(store_tx.read_consistent([path])[path]) == snapshot["model_sha"]
    )


def apply_migration(
    config: ComplibConfig,
    project_dirs: Sequence[Path] = (),
    *,
    categories: Mapping[str, str | None] | None = None,
    library_only: bool = False,
) -> dict[str, Any]:
    """原子创建迁移快照与 PARTS.json，并复核冻结的证据。"""
    projects = tuple(project_dirs)
    if not projects and not library_only:
        raise pdm_model.PartInputError("必须显式指定项目目录或声明 library_only")
    if not registry.is_default_catalog(config):
        raise MigrationStateError("PARTS.json 只绑定默认位置的 CATALOG，请使用默认 CATALOG")
    report, reg, model = _build_plan(config, projects, categories=categories, library_only=library_only)
    if report["already_migrated"]:
        raise MigrationStateError("库已迁移，请先核对现有 PARTS.json")
    if not report["verification"]["ok"]:
        raise MigrationVerifyError("迁移对照失败", report=report)

    catalog_path, state_path = reg.catalog.path, reg.state.path
    catalog_sha, state_sha = reg.catalog.catalog_sha, reg.state.state_sha
    # registry 快照只保存摘要。再次读取原字节，必须与生成计划时的摘要匹配。
    raw = store_tx.read_consistent([catalog_path, state_path])
    if _sha(raw[catalog_path]) != catalog_sha or _sha(raw[state_path]) != state_sha:
        raise MigrationStateError("CATALOG 或 STATE 已变更，请重新运行迁移计划")
    model_path = registry._abs(model.path)
    seq, snapshot_path = _next_snapshot(model_path)
    model_bytes = pdm_model.dump_model(replace(model, migration_seq=seq))
    model_sha = canonical_sha256(model_bytes)
    snapshot = {
        "seq": seq, "created_at": datetime.now(timezone.utc).isoformat(),
        "catalog_path": str(catalog_path), "catalog_sha": catalog_sha,
        "catalog_b64": base64.b64encode(raw[catalog_path]).decode("ascii"),
        "state_path": str(state_path), "state_sha": state_sha,
        "state_b64": base64.b64encode(raw[state_path]).decode("ascii"),
        "model_path": str(model_path), "model_sha": model_sha,
        "file_shas": _artifact_evidence(report),
        "projects_verified": report["projects_verified"],
        "projects": _project_evidence(report), "counts": report["counts"],
        "verification": report["verification"],
    }
    try:
        snapshot_bytes = (json.dumps(snapshot, indent=2, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, TypeError) as exc:
        raise pdm_model.PartInputError("迁移证据不能序列化为 UTF-8 JSON") from exc
    try:
        store_tx.commit_strict(
            [(snapshot_path, None, snapshot_bytes), (model_path, None, model_bytes)],
            guards=[(catalog_path, catalog_sha), (state_path, state_sha)],
        )
    except store_tx.ConflictError as exc:
        raise MigrationStateError("迁移提交冲突，请重新运行迁移计划") from exc

    # 主数据变动优先于其它复核问题；此时保留模型供后续人工核对。
    def check_main() -> None:
        if not _main_unchanged(config, snapshot):
            raise MigrationStateError(
                f"迁移快照 {seq} 写入后 CATALOG 或 STATE 已变更，"
                "请运行不带 --write 的计划和 lib_check 核对，此时不能退回"
            )

    check_main()
    try:
        verified = _verify_written(config, projects, categories, library_only, snapshot)
    except (store_tx.StoreIOError, store_tx.ReadOnlyRecoveryError):
        verified = False
    check_main()
    if not verified:
        try:
            store_tx.commit_strict([(model_path, model_sha, None)])
        except store_tx.ConflictError:
            status = "kept"
        except Exception:
            status = "unknown"
        else:
            status = "reverted"
        raise MigrationVerifyError("迁移写后复核失败", report=report,
                                   snapshot_seq=seq, rollback_status=status)
    return {**report, "written": True, "snapshot_seq": seq,
            "snapshot_path": str(snapshot_path), "model_sha": model_sha}


def _load_snapshot(path: Path, seq: int) -> dict[str, Any]:
    data = store_tx.read_consistent([path])[path]
    if data is None:
        raise MigrationStateError(f"迁移快照 {seq} 不存在，请核对迁移记录")
    try:
        doc = json.loads(data.decode("utf-8"))
        if not isinstance(doc, dict) or type(doc.get("seq")) is not int or doc["seq"] != seq:
            raise ValueError("快照序号无效")
        for key in ("catalog", "state", "model"):
            value = doc[key + "_sha"]
            if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
                raise ValueError(f"{key}_sha 无效")
            if not isinstance(doc[key + "_path"], str) or not doc[key + "_path"]:
                raise ValueError(f"{key}_path 无效")
            doc[key + "_path"].encode("utf-8")
        for key in ("catalog", "state"):
            if canonical_sha256(base64.b64decode(doc[key + "_b64"], validate=True)) != doc[key + "_sha"]:
                raise ValueError(f"{key}_b64 与摘要不符")
        for key, kind in (("created_at", str), ("file_shas", dict), ("projects_verified", bool),
                          ("projects", list), ("counts", dict), ("verification", dict)):
            if not isinstance(doc[key], kind):
                raise ValueError(f"{key} 无效")
        return doc
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise store_tx.StoreIOError(f"迁移快照损坏：{path}（{exc}）") from exc


def _rollback_precheck(config: ComplibConfig, model_path: Path,
                       snapshot: dict[str, Any], model_bytes: bytes) -> None:
    if str(model_path) != snapshot["model_path"] or _sha(model_bytes) != snapshot["model_sha"]:
        raise MigrationStateError("PARTS.json 与迁移快照不符，请核对现有模型")
    if not _main_unchanged(config, snapshot):
        raise MigrationStateError("CATALOG 或 STATE 与迁移快照不符，请运行 lib_check 核对")


def rollback_migration(config: ComplibConfig, *, seq: int | None = None) -> dict[str, Any]:
    """只退回当前模型所属且内容未变化的迁移，保留快照。"""
    model_path = registry._abs(pdm_model.model_path(config))
    data = store_tx.read_consistent([model_path])[model_path]
    if data is None:
        raise MigrationStateError("PARTS.json 不存在，没有可退回的迁移")
    model = pdm_model.parse_model(data, model_path)
    if seq is None:
        seq = model.migration_seq
    if type(seq) is not int or seq <= 0 or seq != model.migration_seq:
        raise MigrationStateError("只能退回 PARTS.json 当前的正整数迁移序号")
    snapshot = _load_snapshot(model_path.with_name(f"MIGRATION-{seq}.json"), seq)
    _rollback_precheck(config, model_path, snapshot, data)
    try:
        store_tx.commit_strict([(model_path, snapshot["model_sha"], None)],
                               guards=_main_guards(config, snapshot))
    except store_tx.ConflictError as exc:
        raise MigrationStateError("退回提交冲突，请核对当前库和迁移快照") from exc
    return {"rolled_back": True, "snapshot_seq": seq,
            "catalog_sha": snapshot["catalog_sha"], "state_sha": snapshot["state_sha"]}


# ---------------------------------------------------------------------------
# 命令行壳：参数解析、JSON 输出与退出码映射（不含迁移逻辑）
# ---------------------------------------------------------------------------


class _UsageError(Exception):
    """命令行参数错误，输出 BAD_REQUEST 并退出码 2。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _Parser(argparse.ArgumentParser):
    """参数错误抛出 _UsageError，不让 argparse 直接写 stderr 并退出。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise _UsageError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m complib_mgr.migrate",
        description="迁移计划、写入与退回：stdout 输出单段 JSON。",
        allow_abbrev=False,
        add_help=False,  # 保证 stdout 只有 JSON，不输出帮助文本
    )
    parser.add_argument("--complib", metavar="DIR", default=None, help="组件库目录（默认沿用配置）")
    parser.add_argument("--catalog", metavar="FILE", default=None, help="CATALOG 文件（覆盖默认位置）")
    parser.add_argument("--state", metavar="FILE", default=None, help="STATE 文件（默认 组件库父目录/STATE.json）")
    parser.add_argument("--project", metavar="DIR", action="append", default=None,
                        help="项目目录（绝对路径，可重复）")
    parser.add_argument("--library-only", action="store_true", help="只迁移组件库，不核对项目")
    parser.add_argument("--categories", metavar="FILE", default=None,
                        help="零件分类 JSON 对象文件（键 part_id，值分类或 null）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="写入 PARTS.json 与迁移快照")
    mode.add_argument("--rollback", action="store_true", help="退回当前迁移")
    parser.add_argument("--seq", metavar="N", type=int, default=None, help="与 --rollback 同用，须为正整数")
    return parser


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _error_payload(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _cli_path(value: str, flag: str) -> Path:
    if value.strip() == "":
        raise _UsageError(f"{flag} 不能为空字符串")
    return Path(value)


def _read_categories(value: str) -> dict[str, Any]:
    """读取 --categories 文件；只检查是否为 JSON 对象，内容合法性由 derive_model 判定。"""
    path = _cli_path(value, "--categories")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _UsageError(f"--categories 文件不可读：{path}（{exc}）") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _UsageError("--categories 必须是 UTF-8 JSON 对象") from exc
    if not isinstance(doc, dict):
        raise _UsageError("--categories 必须是 JSON 对象")
    return doc


def _check_args(args: argparse.Namespace) -> tuple[tuple[Path, ...], bool]:
    """互斥与依赖关系在调用函数前检查，错误一律退出码 2。"""
    projects = tuple(_cli_path(value, "--project") for value in (args.project or ()))
    for path in projects:
        if not path.is_absolute():
            raise _UsageError("--project 必须是绝对路径")
    if projects and args.library_only:
        raise _UsageError("--project 与 --library-only 互斥")
    if args.seq is not None:
        if not args.rollback:
            raise _UsageError("--seq 只能与 --rollback 同用")
        if args.seq <= 0:
            raise _UsageError("--seq 必须是正整数")
    if args.rollback and (projects or args.library_only or args.categories is not None):
        raise _UsageError("--rollback 不接受 --project、--library-only、--categories")
    if args.write and not (projects or args.library_only):
        raise _UsageError("--write 必须给出 --project 或 --library-only")
    return projects, args.library_only


def _config_from_args(args: argparse.Namespace) -> ComplibConfig:
    kwargs: dict[str, Any] = {}
    if args.complib is not None:
        kwargs["complib_dir"] = _cli_path(args.complib, "--complib")
    if args.state is not None:
        kwargs["state_path"] = _cli_path(args.state, "--state")
    if args.catalog is not None:
        kwargs["catalog_path"] = _cli_path(args.catalog, "--catalog")
    return ComplibConfig(**kwargs)


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码：0 成功，1 对照不一致或迁移状态不允许，2 参数或致命错误。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
        projects, library_only = _check_args(args)
        categories = _read_categories(args.categories) if args.categories is not None else None
        config = _config_from_args(args)
    except _UsageError as exc:
        _emit(_error_payload("BAD_REQUEST", exc.message))
        return 2
    except ComplibError as exc:
        _emit(_error_payload(type(exc).__name__, exc.message))
        return exc.exit_code

    try:
        if args.rollback:
            _emit(rollback_migration(config, seq=args.seq))
            return 0
        if args.write:
            _emit(apply_migration(config, projects, categories=categories, library_only=library_only))
            return 0
        plan = plan_migration(config, projects, categories=categories, library_only=library_only)
        _emit(plan)
        return 0 if plan["verification"]["ok"] and plan["catalog_default"] else 1
    except MigrationVerifyError as exc:
        _emit({"report": exc.report, "rollback_status": exc.rollback_status,
               "snapshot_seq": exc.snapshot_seq})
        return 1
    except ComplibError as exc:
        _emit(_error_payload(type(exc).__name__, exc.message))
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
