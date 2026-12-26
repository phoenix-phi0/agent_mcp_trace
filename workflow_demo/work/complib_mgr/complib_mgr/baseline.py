"""M7 基线冻结：唯一对 baselines/ 调 commit_strict（只追加）。"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Sequence

from complib_mgr import archive, assembly, pdm_model, registry, store_tx
from complib_mgr.assembly import load_project_assembly
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ComplibError, FatalError, ValidationProblemError
from complib_mgr.models import (
    BaselineProjectRef,
    BaselineRecord,
    ProjectAssembly,
    RegistrySnapshot,
    canonical_sha256,
    is_runtime_artifact_path,
)
from complib_mgr.registry import load_registry
from complib_mgr.pdm_model import ResolutionRule

_MAX_SNAPSHOT_TRIES = 8


class UntrustedProjectBaselineError(ValidationProblemError):
    """项目 MANIFEST 缺失、非法，与磁盘不符或含未知零件（退出码 1）。"""

    exit_code = 1


def _abs(p: Path) -> Path:
    return Path(os.path.abspath(os.fspath(p)))


def _sha(data: bytes | None) -> str | None:
    return canonical_sha256(data) if data is not None else None


def _check_base(data: bytes | None, path: Path) -> None:
    if data is None or not data.strip():
        raise FatalError(f"基座缺失或为空：{path}")
    try:
        ast.parse(data.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
        raise FatalError(f"基座语法损坏：{path}（{exc}）") from exc


def _check_project(asm: ProjectAssembly, reg: RegistrySnapshot) -> BaselineProjectRef:
    where = str(asm.project_dir)
    if asm.manifest_bytes is None:
        raise UntrustedProjectBaselineError(f"项目缺少 MANIFEST：{where}")
    if asm.manifest is None:
        raise UntrustedProjectBaselineError(f"项目 MANIFEST 非法：{where}（{asm.manifest_error}）")
    parts = asm.manifest["parts"]
    union: dict[str, str] = {}
    for pid, part in parts.items():
        entry = reg.by_part.get(pid)
        if entry is None:
            raise UntrustedProjectBaselineError(f"项目 {where} 含 CATALOG 未知零件：{pid}")
        if part["entry_sha"] != entry.entry_sha:
            raise UntrustedProjectBaselineError(f"项目 {where} 零件 {pid} entry_sha 与 CATALOG 不符")
        for fp, fsha in part["files"].items():
            if is_runtime_artifact_path(fp):
                continue
            if union.setdefault(fp, fsha) != fsha:
                raise UntrustedProjectBaselineError(f"项目 {where} 文件 {fp} 在零件间摘要冲突")
    if union != asm.disk_file_shas:
        raise UntrustedProjectBaselineError(f"项目 {where} MANIFEST 与 _lib 磁盘文件不符")
    return BaselineProjectRef(
        project_dir=where,
        manifest_sha=canonical_sha256(asm.manifest_bytes),
        part_ids=tuple(parts.keys()),
    )


def _next_seq(bdir: Path, snapshot: dict[Path, bytes | None]) -> int:
    seqs = [
        int(p.stem) for p in snapshot
        if p.parent == bdir and p.suffix == ".json"
        and p.stem.isascii() and p.stem.isdigit()
    ]
    return max(seqs, default=0) + 1


def _check_pending_applies(
    snapshot: dict[Path, bytes | None], changes: Path,
    projects: set[tuple[Path, str | None]],
) -> None:
    terminal = {"applied", "rolled_back", "skipped", "failed"}
    for path, data in snapshot.items():
        if (path.parent != changes or not path.name.startswith("APPLY-")
                or path.suffix != ".json" or data is None):
            continue
        try:
            doc = json.loads(data)
            if not isinstance(doc, dict):
                raise ValueError("APPLY 记录必须为对象")
            if (doc.get("schema") != 2 or "status" not in doc
                    or doc["status"] == "completed"):
                continue
            for row in doc["results"]:
                project = Path(row["project_dir"]).resolve()
                if (project, row.get("instance_id")) in projects and row.get("status") not in terminal:
                    raise UntrustedProjectBaselineError(f"项目 {project} 存在未完成 APPLY：{path}")
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise FatalError(f"APPLY 记录非法：{path}（{exc}）") from exc


def _check_project_token(
    data: bytes | None, path: Path, project: Path, instance_id: str | None,
) -> None:
    # 实例在途状态包含旧版 archive.lock_status 尚不支持的两个中间态。
    if instance_id is not None and data is not None:
        state = archive._json_object(data, path).get("state")
        if state in ("applying", "rolling_back"):
            raise UntrustedProjectBaselineError(f"项目 {project} 实例 {instance_id} 令牌状态为 {state}")
    status = archive.lock_status(data, path)
    if status != "free":
        raise UntrustedProjectBaselineError(f"项目 {project} 令牌状态为 {status}")


def _check_dirlock(
    data: bytes | None, path: Path, project: Path, instance_id: str, deploy: Path,
) -> None:
    if data is None:
        return
    try:
        record = archive._json_object(data, path)
    except archive.ArchiveFormatError as exc:
        raise assembly.ProjectLoadError(f"目录归属记录非法：{path}") from exc
    if (record.get("project_dir"), record.get("instance_id"), record.get("deploy_dir")) != (
            str(project), instance_id, str(deploy)):
        raise assembly.ProjectLoadError(f"实例声明与目录归属不符：{path}")


def _project_guards(asm: ProjectAssembly) -> dict[Path, str | None]:
    return {
        asm.project_dir / assembly.CONTRACT_NAME: _sha(asm.contract_bytes),
        asm.pkg_lib_dir / assembly.MANIFEST_NAME: _sha(asm.manifest_bytes),
        **{asm.pkg_lib_dir / rel: sha for rel, sha in asm.disk_file_shas.items()},
    }


def _model_matches_snapshot(config, reg, model, snapshot, parts_path):
    """保留损坏 PARTS 时的旧基线行为，并确认该失败属于本轮冻结的字节。"""
    if model is not None:
        return parts_path is None or model.doc_sha == _sha(snapshot.get(parts_path))
    _, pure = registry._parse_registry(
        config, _abs(reg.catalog.path), _abs(reg.state.path), snapshot)
    raw = snapshot.get(parts_path)
    try:
        if raw is None:
            pdm_model.derive_model(pure.blocks, pdm_model.model_path(config))
        else:
            parsed = pdm_model.parse_model(raw, pdm_model.model_path(config))
            pdm_model.overlay_catalog(parsed, pure.blocks)
    except (pdm_model.PartModelLoadError, pdm_model.PartInputError):
        return True
    return len(reg.by_part) != len(reg.catalog.blocks)


def create_baseline(
    config: ComplibConfig, project_dirs: Sequence[Path], *, note: str = ""
) -> BaselineRecord:
    project_dirs = list(dict.fromkeys(Path(p).resolve() for p in project_dirs))
    try:
        note.encode("utf-8")
    except (AttributeError, UnicodeEncodeError) as exc:
        raise FatalError("基线备注须为合法 UTF-8 字符串") from exc
    base_path = _abs(config.base_slots_path)
    bdir = _abs(config.baselines_dir)
    changes = _abs(config.changes_dir)
    archives_dir = _abs(config.archives_dir)
    parts_path = _abs(pdm_model.model_path(config)) if registry.is_default_catalog(config) else None

    for attempt in range(_MAX_SNAPSHOT_TRIES):
        try:
            reg = load_registry(config)
            assert reg.state is not None
            cat_path, state_path = _abs(reg.catalog.path), _abs(reg.state.path)
            master_paths = [cat_path, state_path, base_path]
            if parts_path is not None:
                master_paths.append(parts_path)

            declarations = {p: assembly.load_project_instances(p) for p in project_dirs}
            targets = [
                (p, instance.instance_id, instance.deploy_dir)
                for p, instances in declarations.items() for instance in instances
            ]
            targets.extend((p, None, p) for p, instances in declarations.items() if not instances)
            libs = {deploy: assembly._locate_package(deploy) for _, _, deploy in targets}
            tokens = {
                (p, instance_id): _abs(archive.lock_file_path(config, p, instance_id=instance_id))
                for p, instance_id, _ in targets
            }
            dirlocks = {
                (p, instance_id, deploy): _abs(archive.dir_lock_path(config, deploy))
                for p, instance_id, deploy in targets if instance_id is not None
            }
            paths = [
                *master_paths, *tokens.values(), *dirlocks.values(),
                *(p / assembly.CONTRACT_NAME for p in project_dirs),
                *(deploy / assembly.CONTRACT_NAME for deploy in libs),
                *(lib / assembly.MANIFEST_NAME for lib in libs.values()),
            ]
            snapshot = store_tx.read_consistent(
                list(dict.fromkeys(paths)), lib_trees=list(libs.values()),
                data_trees=[changes, bdir, archives_dir],
            )
            archive_files = {
                path: data for path, data in snapshot.items()
                if archives_dir in path.parents
            }
            for p, instances in declarations.items():
                contract_bytes = snapshot.get(p / assembly.CONTRACT_NAME)
                if contract_bytes is None:
                    raise store_tx.ConflictError(f"项目声明已改变：{p}")
                contract, _ = assembly._parse_contract(contract_bytes, require_lib=False)
                current = assembly._parse_instances(
                    p, contract, assembly._release_batch(contract.get("release_batch")))
                if current != instances:
                    raise store_tx.ConflictError(f"项目声明已改变：{p}")
            for (p, instance_id, deploy), dirlock_path in dirlocks.items():
                _check_dirlock(snapshot.get(dirlock_path), dirlock_path, p, instance_id, deploy)
            assemblies = [
                (p, instance_id, assembly._assembly_from_snapshot(deploy, libs[deploy], snapshot))
                for p, instance_id, deploy in targets
            ]
            for (p, instance_id), token_path in tokens.items():
                _check_project_token(snapshot.get(token_path), token_path, p, instance_id)
            _check_pending_applies(snapshot, changes, set(tokens))
            project_seqs = {
                (p, instance_id): archive.next_project_seq(
                    snapshot.get(token_path), token_path, archive_files, p,
                    instance_id=instance_id)
                for (p, instance_id), token_path in tokens.items()
            }
            base_b = snapshot.get(base_path)
            _check_base(base_b, base_path)
            if (_sha(snapshot.get(cat_path)) != reg.catalog.catalog_sha
                    or _sha(snapshot.get(state_path)) != reg.state.state_sha):
                raise store_tx.ConflictError("CATALOG/STATE 快照已改变")

            try:
                model_reg, model = registry.load_part_model(config, require_state=True)
            except pdm_model.PartModelLoadError:
                model = None
            else:
                assert model_reg.state is not None
                if (model_reg.catalog.catalog_sha != reg.catalog.catalog_sha
                        or model_reg.state.state_sha != reg.state.state_sha):
                    raise store_tx.ConflictError("零件模型主数据快照已改变")
            if not _model_matches_snapshot(config, reg, model, snapshot, parts_path):
                raise store_tx.ConflictError("PARTS 快照已改变")

            projects = {
                str(asm.project_dir): dataclasses.replace(_check_project(asm, reg), project_dir=str(p))
                for p, _, asm in assemblies
            }

            blocks = reg.catalog.blocks
            frozen = dict(
                state_sha=reg.state.state_sha, state_rev=reg.state.rev,
                base_sha=canonical_sha256(base_b), catalog_sha=reg.catalog.catalog_sha,
                catalog_prefix_len=len(blocks),
                catalog_prefix_sha=canonical_sha256([e.entry_sha for e in blocks]),
            )
            seq = _next_seq(bdir, snapshot)
            path = bdir / f"{seq}.json"
            source_id = f"baseline:{seq}"
            created_at = archive.utc_now_iso()
            for p, instance_id in tokens:
                _, max_effective_from = archive.scan_project_archives(
                    archive_files, p, instance_id=instance_id)
                archive.check_clock_floor(created_at, [max_effective_from])
            doc = dict(frozen, seq=seq, created_at=created_at, note=note, projects={})
            if model is not None:
                doc["released_revisions"] = {
                    master_id: revision.rev_id for master_id in model.masters
                    if (revision := pdm_model.latest_released(model, master_id)) is not None
                }

            batch = []
            guards = {p: _sha(snapshot.get(p)) for p in master_paths}
            guards.update({path: _sha(snapshot.get(path)) for path in dirlocks.values()})
            for p, instance_id, asm in assemblies:
                key = str(asm.project_dir)
                ref = projects[key]
                arc_id = archive.make_archive_id(
                    archive._archive_base_id("baseline", source_id, p), instance_id)
                record = archive.build_archive_record(
                    archive_id=arc_id, source_type="baseline", source_id=source_id,
                    source_order=seq, recorded_at=created_at, effective_from=created_at,
                    outcome="baselined", project_dir=p, asm=asm, reg=reg, model=model,
                    base_slots_sha=frozen["base_sha"], instance_id=instance_id,
                    deploy_dir=asm.project_dir if instance_id is not None else None,
                    roots_trusted=(model is not None and
                                   assembly.verify_assembled_roots(
                                       model, reg, asm.manifest, asm.disk_file_shas) == []),
                    project_seq=project_seqs[p, instance_id],
                )
                arc_bytes = archive.dump_archive(record)
                batch.append((_abs(archive.archive_path(config, arc_id)), None, arc_bytes))
                doc["projects"][key] = dict(
                    project_dir=ref.project_dir, manifest_sha=ref.manifest_sha,
                    part_ids=list(ref.part_ids), archive_id=arc_id,
                    archive_sha=canonical_sha256(arc_bytes), instance_id=instance_id,
                )
                token_path = tokens[p, instance_id]
                token = archive.build_lock_record(
                    project_dir=p, owner=source_id, acquired_at=created_at,
                    intent_ref=source_id, old_fingerprint=None, state="released",
                    archive_seq=project_seqs[p, instance_id], instance_id=instance_id,
                )
                batch.append((token_path, _sha(snapshot.get(token_path)), archive.dump_lock(token)))
                guards.update(_project_guards(asm))
            for p in project_dirs:
                contract_path = p / assembly.CONTRACT_NAME
                guards[contract_path] = _sha(snapshot.get(contract_path))

            data = json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
            batch.insert(0, (path, None, data))
            # strict guards 核对已知文件；预提交复读另核对文件集合，含新增文件。
            for _, instance_id, asm in assemblies:
                current = (load_project_assembly(asm.project_dir) if instance_id is None
                           else assembly.load_project_assembly(asm.project_dir))
                if _project_guards(current) != _project_guards(asm):
                    raise store_tx.ConflictError(f"项目文件快照已改变：{asm.project_dir}")

            for p, instances in declarations.items():
                if instances and assembly.load_project_instances(p) != instances:
                    raise store_tx.ConflictError(f"项目声明已改变：{p}")

            bdir.mkdir(parents=True, exist_ok=True)
            if assemblies:
                _abs(config.archives_dir).mkdir(parents=True, exist_ok=True)
            store_tx.commit_strict(batch, guards=list(guards.items()))
        except store_tx.ConflictError:
            if attempt == _MAX_SNAPSHOT_TRIES - 1:
                raise
            continue
        return BaselineRecord(seq=seq, path=path, created_at=created_at, note=note,
                              projects=projects, **frozen)
    raise store_tx.ConflictError("基线快照冲突重试次数用尽")


# ---------------------------------------------------------------- 追溯（第2项）

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_ECR_RE = re.compile(r"^ECR-[1-9][0-9]*$")


class BaselineIntegrityError(ValidationProblemError):
    """基线记录、前缀证据、归档或旧 MANIFEST 完整性失败（退出码 1）。"""

    exit_code = 1


def _is_sha(v: Any) -> bool:
    return isinstance(v, str) and _SHA_RE.match(v) is not None


def _load_baseline(config: ComplibConfig, seq: int) -> dict:
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise BaselineIntegrityError(f"基线序号非法：{seq!r}")
    path = _abs(config.baselines_dir) / f"{seq}.json"
    raw = store_tx.read_consistent([path]).get(path)
    if raw is None:
        raise BaselineIntegrityError(f"基线不存在：{path}")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BaselineIntegrityError(f"基线记录不可解析：{path}（{exc}）") from exc
    if not isinstance(doc, dict):
        raise BaselineIntegrityError(f"基线记录结构非法：{path}")
    n = doc.get("catalog_prefix_len")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise BaselineIntegrityError(f"基线前缀长度缺失或非法：{path}")
    if not _is_sha(doc.get("catalog_prefix_sha")):
        raise BaselineIntegrityError(f"基线前缀摘要缺失或非法：{path}")
    if not isinstance(doc.get("projects"), dict):
        raise BaselineIntegrityError(f"基线 projects 缺失或非法：{path}")
    return doc


def _read_json_doc(path: Path, what: str) -> dict | None:
    raw = store_tx.read_consistent([path]).get(path)
    if raw is None:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FatalError(f"{what} 不可解析：{path}（{exc}）") from exc
    if not isinstance(doc, dict):
        raise FatalError(f"{what} 结构非法：{path}")
    return doc


def _discover_eco(config: ComplibConfig) -> dict[str, tuple[str, str]]:
    """part_id -> (eco_id, ecr_id)；ECO-1.. 顺序探测至首个缺失；重复取最大序号。"""
    cdir = _abs(config.changes_dir)
    found: dict[str, tuple[str, str]] = {}
    n = 1
    while True:
        path = cdir / f"ECO-{n}.json"
        doc = _read_json_doc(path, "ECO")
        if doc is None:
            break
        ids = doc.get("produced_part_ids")
        ecr_id = doc.get("ecr_id")
        if (
            not isinstance(ids, list)
            or not all(isinstance(i, str) for i in ids)
            or not isinstance(ecr_id, str)
            or _ECR_RE.match(ecr_id) is None
        ):
            raise FatalError(f"ECO 记录非法：{path}")
        for pid in ids:
            found[pid] = (f"ECO-{n}", ecr_id)
        n += 1
    return found


def _check_catalog_prefix(doc: dict, reg: RegistrySnapshot) -> None:
    n = doc["catalog_prefix_len"]
    blocks = reg.catalog.blocks
    if len(blocks) < n:
        raise BaselineIntegrityError(f"CATALOG 条目数 {len(blocks)} 少于冻结前缀 {n}")
    if canonical_sha256([e.entry_sha for e in blocks[:n]]) != doc["catalog_prefix_sha"]:
        raise BaselineIntegrityError("CATALOG 前缀摘要与基线冻结值不符")


def resolve_baseline_rule(config: ComplibConfig, baseline_seq: int) -> ResolutionRule:
    """读取基线冻结的修订，旧基线从当前模型的 CATALOG 别名恢复。"""
    doc = _load_baseline(config, baseline_seq)
    _check_catalog_prefix(doc, load_registry(config, require_state=False))
    reg, model = registry.load_part_model(config, require_state=True)
    _check_catalog_prefix(doc, reg)

    if "released_revisions" in doc:
        rule = ResolutionRule(mode="baseline", baseline_seq=baseline_seq,
                              baseline_revisions=doc["released_revisions"])
        try:
            pdm_model.validate_resolution_rule(rule, model)
        except pdm_model.PartInputError as exc:
            raise BaselineIntegrityError(f"基线修订映射非法：{exc}") from exc
        return rule

    revisions: dict[str, str] = {}
    for entry in reg.catalog.blocks[:doc["catalog_prefix_len"]]:
        rev_id = model.aliases.get(entry.part_id)
        if rev_id is None:
            continue
        revision = model.revisions[rev_id]
        previous = revisions.get(revision.master_id)
        if previous is None or revision.rev > model.revisions[previous].rev:
            revisions[revision.master_id] = rev_id
    return ResolutionRule(mode="baseline", baseline_seq=baseline_seq,
                          baseline_revisions=revisions, baseline_legacy=True)


def trace_baseline(
    config: ComplibConfig, baseline_seq: int, *, project_dir: Path | None = None
) -> dict[str, Any]:
    doc = _load_baseline(config, baseline_seq)
    reg = load_registry(config, require_state=False)
    _check_catalog_prefix(doc, reg)

    projects: dict = doc["projects"]
    if project_dir is None:
        keys = list(projects)
    else:
        want = str(_abs(Path(project_dir)))
        keys = [k for k in projects if str(_abs(Path(k))) == want]
        if not keys:
            raise BaselineIntegrityError(f"基线 {baseline_seq} 不含所选项目：{want}")

    eco_map = _discover_eco(config)
    archive_paths: dict[str, Path] = {}
    for key in keys:
        ref = projects[key]
        if (
            not isinstance(ref, dict)
            or not _is_sha(ref.get("manifest_sha"))
            or not isinstance(ref.get("part_ids"), list)
            or not all(isinstance(p, str) for p in ref["part_ids"])
        ):
            raise BaselineIntegrityError(f"基线项目记录非法：{key}")
    try:
        for key in keys:
            ref = projects[key]
            if "archive_id" in ref:
                archive_paths[key] = _abs(archive.archive_path(config, ref["archive_id"]))
        snapshot = (store_tx.read_consistent(list(dict.fromkeys(archive_paths.values())))
                    if archive_paths else {})
        archive_evidence: dict[str, dict[str, Any]] = {}
        for key, path in archive_paths.items():
            ref = projects[key]
            raw = snapshot.get(path)
            if raw is None:
                raise BaselineIntegrityError(f"基线归档缺失：{path}")
            if canonical_sha256(raw) != ref.get("archive_sha"):
                raise BaselineIntegrityError(f"基线归档摘要不符：{path}")
            record = archive.parse_archive(raw, path)
            if record["archive_id"] != ref["archive_id"]:
                raise BaselineIntegrityError(f"基线归档 ID 不符：{path}")
            if record["manifest_sha"] != ref["manifest_sha"]:
                raise BaselineIntegrityError(f"归档 MANIFEST 与冻结摘要不符：{path}")
            archive_evidence[key] = {
                "archive_id": ref["archive_id"],
                "archive_sha": ref["archive_sha"],
                "expansion": record["expansion"],
                "installed_revisions": record["installed_revisions"],
                "file_shas": record["file_shas"],
                "evidence_source": "archive",
            }
    except (archive.ArchiveInputError, archive.ArchiveFormatError,
            archive.ArchiveNotFoundError, archive.ArchiveIntegrityError) as exc:
        raise BaselineIntegrityError(f"基线归档非法：{exc}") from exc

    ecr_ok: set[str] = set()
    out: dict[str, Any] = {}
    for key in keys:
        ref = projects[key]
        if key in archive_evidence:
            evidence = archive_evidence[key]
        else:
            asm = load_project_assembly(Path(key))
            if asm.manifest_bytes is None:
                raise BaselineIntegrityError(f"项目 MANIFEST 缺失：{key}")
            if canonical_sha256(asm.manifest_bytes) != ref["manifest_sha"]:
                raise BaselineIntegrityError(f"项目 MANIFEST 与冻结摘要不符：{key}")
            if asm.manifest is None:
                raise BaselineIntegrityError(f"项目 MANIFEST 非法：{key}")
            file_shas: dict[str, str] = {}
            for part in asm.manifest["parts"].values():
                for fp, sha in part["files"].items():
                    if is_runtime_artifact_path(fp):
                        continue
                    if file_shas.setdefault(fp, sha) != sha:
                        raise BaselineIntegrityError(f"项目 {key} 文件 {fp} 摘要冲突")
            if file_shas != asm.disk_file_shas:
                raise BaselineIntegrityError(f"项目 {key} MANIFEST 与 _lib 磁盘文件不符")
            evidence = {"evidence_source": "disk_manifest_legacy"}
        parts: dict[str, Any] = {}
        for pid in ref["part_ids"]:
            entry = reg.by_part.get(pid)
            if entry is None:
                raise BaselineIntegrityError(f"项目 {key} 零件 {pid} 不在 CATALOG")
            item: dict[str, Any] = {"entry_sha": entry.entry_sha, "eco_id": None, "ecr_id": None}
            hit = eco_map.get(pid)
            if hit is None:
                item["origin"] = "legacy_pre_eco"
            else:
                eco_id, ecr_id = hit
                if ecr_id not in ecr_ok:
                    ecr = _read_json_doc(_abs(config.changes_dir) / f"{ecr_id}.json", "ECR")
                    if ecr is None:
                        raise FatalError(f"{eco_id} 引用的 {ecr_id} 缺失")
                    if ecr.get("ecr_id") != ecr_id:
                        raise FatalError(f"ECR 记录非法：{ecr_id}")
                    ecr_ok.add(ecr_id)
                item["eco_id"], item["ecr_id"] = eco_id, ecr_id
            parts[pid] = item
        out[key] = {"manifest_sha": ref["manifest_sha"], "parts": parts, **evidence}
    return {"projects": out}


# ---------------------------------------------------------------- CLI

def _jsonable(o: Any) -> Any:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return {f.name: _jsonable(getattr(o, f.name)) for f in dataclasses.fields(o)}
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, Path):
        return str(o)
    return o


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # 参数错误统一退出码 2
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _pos_int(v: str) -> int:
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--seq 须为正整数：{v!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"--seq 须为正整数：{v!r}")
    return n


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m complib_mgr.baseline", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--complib", metavar="DIR", default=None)
        p.add_argument("--catalog", metavar="FILE", default=None)
        p.add_argument("--state", metavar="FILE", default=None)
        p.add_argument("--base-slots", metavar="FILE", default=None)
        p.add_argument("--projects", nargs="*", default=[], metavar="DIR")

    c = sub.add_parser("create", allow_abbrev=False)
    common(c)
    c.add_argument("--note", default="")
    t = sub.add_parser("trace", allow_abbrev=False)
    common(t)
    t.add_argument("--seq", type=_pos_int, required=True)
    return parser


def _cli_config(args: argparse.Namespace) -> ComplibConfig:
    kw: dict[str, Any] = {}
    for attr, key in (("complib", "complib_dir"), ("state", "state_path"),
                      ("catalog", "catalog_path"), ("base_slots", "base_slots_path")):
        v = getattr(args, attr)
        if v is not None:
            if v.strip() == "":
                raise FatalError(f"--{attr.replace('_', '-')} 不能为空字符串")
            kw[key] = Path(v)
    return ComplibConfig(**kw)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        config = _cli_config(args)
        if args.cmd == "create":
            out: Any = create_baseline(config, [Path(d) for d in args.projects], note=args.note)
        else:
            if len(args.projects) > 1:
                raise FatalError("trace 的 --projects 至多给一个目录")
            pd = Path(args.projects[0]) if args.projects else None
            out = trace_baseline(config, args.seq, project_dir=pd)
        print(json.dumps(_jsonable(out), ensure_ascii=False, indent=2))
        return 0
    except ComplibError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(f"IO 失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
