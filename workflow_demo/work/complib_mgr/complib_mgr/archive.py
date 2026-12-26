"""库侧归档、项目令牌与一致快照查询。"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from complib_mgr import store_tx
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import FatalError, ValidationProblemError
from complib_mgr.models import (
    ProjectAssembly, RegistrySnapshot, canonical_sha256, is_runtime_artifact_path,
)
from complib_mgr.pdm_model import PartInputError, PartModel, parse_timestamp


class ArchiveInputError(ValidationProblemError):
    """归档参数非法。"""


class ArchiveNotFoundError(ValidationProblemError):
    """归档不存在。"""


class ArchiveIntegrityError(ValidationProblemError):
    """归档与冻结的来源证据不符。"""


class ProjectBusyError(ValidationProblemError):
    """项目令牌被占用或需要人工处理。"""


class DirectoryOwnershipError(ValidationProblemError):
    """实例目录已被尚未释放的其他所有者占用。"""


class ArchiveFormatError(FatalError):
    """磁盘归档或令牌结构损坏。"""


class ClockRegressionError(ValidationProblemError):
    """当前时间早于项目已有记录的时间下界。"""


_SOURCE_PATTERNS = {
    "baseline": (r"baseline:([0-9]+)", "BL"),
    "apply": (r"APPLY-(ECO-[0-9]+-[0-9]+)", "AP"),
    "assemble": (r"assemble:([0-9a-f]{12})", "AS"),
}
_OUTCOMES = ("baselined", "assembled", "applied", "rolled_back")
_LOCK_STATES = ("held", "released", "needs_manual")


def _utf8(value: str) -> bytes:
    if not isinstance(value, str):
        raise ArchiveInputError("参数必须为字符串")
    try:
        return value.encode("utf-8")
    except UnicodeError as exc:
        raise ArchiveInputError("字符串必须可编码为 UTF-8") from exc


def _project_dir(project_dir: Path) -> str:
    try:
        path = Path(project_dir)
        if not path.is_absolute():
            raise ArchiveInputError("project_dir 必须是绝对路径")
        _utf8(str(path))
        if "\x00" in str(path):
            raise ArchiveInputError("project_dir 含 NUL 字符")
        resolved = str(path.resolve())
        _utf8(resolved)
        return resolved
    except (TypeError, ValueError, OSError, RuntimeError) as exc:
        raise ArchiveInputError("project_dir 非法") from exc


def _project_hash(project_dir: Path) -> str:
    return canonical_sha256(_utf8(_project_dir(project_dir)))[:12]


def validate_instance_id(instance_id: str | None) -> str | None:
    if instance_id is not None and (
        not isinstance(instance_id, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", instance_id) is None
    ):
        raise ArchiveInputError("instance_id 格式非法")
    return instance_id


def make_archive_id(base_id: str, instance_id: str | None) -> str:
    _utf8(base_id)
    instance = validate_instance_id(instance_id)
    return base_id if instance is None else base_id + "~i" + instance


def split_archive_id(archive_id: str) -> tuple[str, str | None]:
    _utf8(archive_id)
    base, separator, instance = archive_id.rpartition("~i")
    if not separator:
        return archive_id, None
    return base, validate_instance_id(instance)


def _archive_base_id(source_type: str, source_id: str, project_dir: Path) -> str:
    _utf8(source_type)
    _utf8(source_id)
    pattern = _SOURCE_PATTERNS.get(source_type)
    if pattern is None:
        raise ArchiveInputError("source_type 非法")
    match = re.fullmatch(pattern[0], source_id)
    if match is None:
        raise ArchiveInputError("source_id 格式非法")
    return f"ARC-{pattern[1]}-{match[1]}-{_project_hash(project_dir)}"


def archive_path(config: ComplibConfig, archive_id: str) -> Path:
    base, _ = split_archive_id(archive_id)
    if (not base.startswith("ARC-") or ".." in base
            or not re.fullmatch(r"[A-Za-z0-9._-]+", base)):
        raise ArchiveInputError("archive_id 格式非法")
    return config.archives_dir / f"{archive_id}.json"


def lock_path(config: ComplibConfig, project_dir: Path) -> Path:
    return lock_file_path(config, project_dir)


def lock_file_path(
    config: ComplibConfig, project_dir: Path, *, instance_id: str | None = None,
) -> Path:
    instance = validate_instance_id(instance_id)
    project = _project_dir(project_dir)
    identity = project if instance is None else f"{project}::{instance}"
    digest = canonical_sha256(_utf8(identity))[:12]
    return config.archives_dir / f"LOCK-{digest}.json"


def dir_lock_path(config: ComplibConfig, deploy_dir: Path) -> Path:
    return config.archives_dir / f"DIRLOCK-{_project_hash(deploy_dir)}.json"


def build_dirlock_record(
    *, deploy_dir: Path, project_dir: Path, instance_id: str, acquired_at: str,
) -> dict[str, Any]:
    instance = validate_instance_id(instance_id)
    if instance is None:
        raise ArchiveInputError("DIRLOCK instance_id 必须为字符串")
    _utf8(acquired_at)
    return {"deploy_dir": _project_dir(deploy_dir), "project_dir": _project_dir(project_dir),
            "instance_id": instance, "acquired_at": acquired_at}


def check_dir_claim(
    dirlock_files: Mapping[Path, bytes | None], deploy_dir: Path,
    project_dir: Path, instance_id: str, *, owner_released: Callable[[Path, str], bool],
) -> str:
    deploy = Path(_project_dir(deploy_dir))
    project = Path(_project_dir(project_dir))
    instance = validate_instance_id(instance_id)
    if instance is None:
        raise ArchiveInputError("DIRLOCK instance_id 必须为字符串")
    owned = False
    reassign = False
    for path, data in dirlock_files.items():
        if data is None or not path.match("DIRLOCK-*.json"):
            continue
        record = _json_object(data, path)
        try:
            if not all(isinstance(record[key], str) for key in
                       ("deploy_dir", "project_dir", "instance_id", "acquired_at")):
                raise ArchiveInputError("DIRLOCK 字段必须为字符串")
            old_deploy = Path(_project_dir(Path(record["deploy_dir"])))
            old_project = Path(_project_dir(Path(record["project_dir"])))
            old_instance = validate_instance_id(record["instance_id"])
        except (KeyError, ArchiveInputError) as exc:
            raise ArchiveFormatError(f"{path}：DIRLOCK 结构非法（{exc}）") from exc
        if not (deploy == old_deploy or deploy in old_deploy.parents
                or old_deploy in deploy.parents):
            continue
        if (old_project, old_instance) == (project, instance):
            owned = owned or deploy == old_deploy
        elif owner_released(old_project, old_instance):
            reassign = True
        else:
            raise DirectoryOwnershipError(f"{deploy} 与 {old_deploy} 目录归属冲突")
    if owned:
        return "owned"
    return "reassign" if reassign else "new"


def _timestamp(value: str) -> str:
    try:
        return parse_timestamp(value).isoformat()
    except PartInputError as exc:
        raise ArchiveInputError(str(exc)) from exc


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check_clock_floor(now: str, floor_times: Iterable[str | None]) -> None:
    current = parse_timestamp(now)
    floor = max((parse_timestamp(value) for value in floor_times if value is not None),
                default=None)
    if floor is not None and current < floor:
        raise ClockRegressionError(f"当前时间 {now} 早于项目时间下界 {floor.isoformat()}")


def build_lock_record(
    *, project_dir: Path, owner: str, acquired_at: str, intent_ref: str | None,
    old_fingerprint: str | None, state: str, archive_seq: int = 0,
    instance_id: str | None = None,
) -> dict[str, Any]:
    if state not in _LOCK_STATES:
        raise ArchiveInputError("令牌 state 非法")
    if type(archive_seq) is not int or archive_seq < 0:
        raise ArchiveInputError("archive_seq 必须为非负整数")
    _utf8(owner)
    for value in (intent_ref, old_fingerprint):
        if value is not None:
            _utf8(value)
    instance = validate_instance_id(instance_id)
    record = {
        "schema": 1, "project_dir": _project_dir(project_dir), "owner": owner,
        "acquired_at": _timestamp(acquired_at), "intent_ref": intent_ref,
        "old_fingerprint": old_fingerprint, "state": state, "archive_seq": archive_seq,
    }
    if instance is not None:
        record["instance_id"] = instance
    return record


def dump_archive(record: Mapping[str, Any]) -> bytes:
    try:
        return (json.dumps(dict(record), sort_keys=True, indent=2, ensure_ascii=False,
                           allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ArchiveInputError(f"记录无法序列化：{exc}") from exc


def dump_lock(record: Mapping[str, Any]) -> bytes:
    return dump_archive(record)


def _json_object(data: bytes, path: Path) -> dict[str, Any]:
    try:
        record = json.loads(data.decode("utf-8"))
        if not isinstance(record, dict):
            raise ValueError("顶层必须是 JSON 对象")
        # 检查 JSON 转义后出现的孤立代理字符和非有限数字。
        dump_archive(record)
        return record
    except (AttributeError, ValueError, TypeError, ArchiveInputError, RecursionError) as exc:
        raise ArchiveFormatError(f"{path}：JSON 记录损坏（{exc}）") from exc


def lock_status(data: bytes | None, path: Path) -> str:
    if data is None:
        return "free"
    record = _json_object(data, path)
    state = record.get("state")
    if state not in _LOCK_STATES:
        raise ArchiveFormatError(f"{path}：令牌 state 非法")
    return "free" if state == "released" else state


def lock_archive_seq(data: bytes | None, path: Path) -> int:
    if data is None:
        return 0
    record = _json_object(data, path)
    if record.get("state") not in _LOCK_STATES:
        raise ArchiveFormatError(f"{path}：令牌 state 非法")
    seq = record.get("archive_seq", 0)
    if type(seq) is not int or seq < 0:
        raise ArchiveFormatError(f"{path}：archive_seq 必须为非负整数")
    return seq


def _business_files(shas: Mapping[str, str]) -> dict[str, str]:
    return {path: sha for path, sha in shas.items() if not is_runtime_artifact_path(path)}


def compute_project_fingerprint(
    lib_shas: Mapping[str, str], manifest_bytes: bytes | None, contract_bytes: bytes | None,
) -> str:
    return canonical_sha256({
        "lib": _business_files(lib_shas),
        "manifest": canonical_sha256(manifest_bytes) if manifest_bytes is not None else None,
        "contract": canonical_sha256(contract_bytes) if contract_bytes is not None else None,
    })


def _installed_revisions(
    parts: Mapping[str, Any], roots: list[dict[str, Any]], model: PartModel | None,
) -> list[dict[str, Any]]:
    installed: dict[tuple[str, str], dict[str, Any]] = {}
    revisions = model.revisions if model is not None else {}
    aliases = model.aliases if model is not None else {}

    for pid, part in sorted(parts.items()):
        revision = revisions.get(aliases.get(pid))
        rev_id = revision.rev_id if revision is not None else None
        key = ("revision", rev_id) if rev_id is not None else ("legacy", pid)
        installed[key] = {
            "master_id": revision.master_id if revision else None,
            "rev_id": rev_id, "legacy_part_id": pid,
            "has_code": revision.has_code if revision else True,
            "entry_sha": part.get("entry_sha"), "added_rev": part.get("added_rev"),
        }

    for root in roots:
        nodes = [{"rev_id": root["root_rev_id"], "master_id": None}, *root["snapshot"]]
        for node in nodes:
            rev_id = node["rev_id"]
            revision = revisions.get(rev_id)
            key = ("revision", rev_id)
            if key in installed:
                continue
            pid = revision.legacy_part_id if revision else None
            part = parts.get(pid, {})
            installed[key] = {
                "master_id": revision.master_id if revision else node["master_id"],
                "rev_id": rev_id, "legacy_part_id": pid,
                "has_code": revision.has_code if revision else None,
                "entry_sha": part.get("entry_sha", revision.entry_sha if revision else None),
                "added_rev": part.get("added_rev"),
            }

    return sorted(installed.values(), key=lambda item: (
        item["master_id"] or "", item["rev_id"] or "", item["legacy_part_id"] or "",
    ))


def build_archive_record(
    *, archive_id: str, source_type: str, source_id: str, source_order: int,
    recorded_at: str, effective_from: str, outcome: str, project_dir: Path,
    asm: ProjectAssembly, reg: RegistrySnapshot, model: PartModel | None = None,
    base_slots_sha: str | None = None, instance_id: str | None = None,
    roots_trusted: bool = False, project_seq: int | None = None,
    deploy_dir: Path | None = None,
) -> dict[str, Any]:
    instance_id = validate_instance_id(instance_id)
    project = _project_dir(project_dir)
    _archive_base_id(source_type, source_id, project_dir)
    _, suffix = split_archive_id(archive_id)
    if suffix != instance_id:
        raise ArchiveInputError("archive_id 与 instance_id 不符")
    if instance_id is None and _project_dir(asm.project_dir) != project:
        raise ArchiveInputError("project_dir 与 asm.project_dir 不符")
    if instance_id is not None and deploy_dir is None:
        raise ArchiveInputError("实例归档缺少 deploy_dir")
    deploy = _project_dir(deploy_dir) if instance_id is not None else None
    if outcome not in _OUTCOMES or type(source_order) is not int:
        raise ArchiveInputError("outcome 或 source_order 非法")
    if project_seq is not None and (type(project_seq) is not int or project_seq < 1):
        raise ArchiveInputError("project_seq 必须为正整数")
    recorded_at = _timestamp(recorded_at)
    effective_from = _timestamp(effective_from)
    # 当前共享快照保存原始 MANIFEST 字节，可直接计算其摘要。
    manifest_sha = getattr(asm, "manifest_sha", None)
    if not hasattr(asm, "manifest_sha") and asm.manifest_bytes is not None:
        manifest_sha = canonical_sha256(asm.manifest_bytes)
    if asm.manifest is None or not manifest_sha:
        raise ArchiveInputError("缺少 MANIFEST 或其摘要")

    manifest = asm.manifest
    parts = copy.deepcopy(manifest["parts"])
    for part in parts.values():
        part["files"] = _business_files(part["files"])
    root_record = manifest.get("assembled_roots")
    trusted = bool(roots_trusted and isinstance(root_record, dict)
                   and root_record.get("status") == "valid")
    roots = copy.deepcopy(root_record["roots"]) if trusted else []
    prefix_len = manifest.get("catalog_prefix_len")
    catalog = reg.catalog
    prefix_sha = None
    if prefix_len is not None and catalog is not None:
        prefix_sha = canonical_sha256([entry.entry_sha for entry in catalog.blocks[:prefix_len]])
    record = {
        "schema": 1, "archive_id": archive_id, "source_type": source_type,
        "source_id": source_id, "source_order": source_order, "recorded_at": recorded_at,
        "effective_from": effective_from, "outcome": outcome,
        "project_dir": project, "instance_id": instance_id,
        "package_name": asm.pkg_lib_dir.parent.name if asm.pkg_lib_dir is not None else None,
        "manifest_sha": manifest_sha, "catalog_sha": catalog.catalog_sha if catalog else None,
        "catalog_prefix_len": prefix_len, "catalog_prefix_sha": prefix_sha,
        "state_sha": reg.state.state_sha if reg.state else None,
        "state_rev": reg.state.rev if reg.state else None, "base_slots_sha": base_slots_sha,
        "design_bom": list(asm.design_bom),
        "installed_revisions": _installed_revisions(parts, roots, model),
        "expansion": {"source": "assembled_roots" if trusted else "manifest_only", "roots": roots},
        "partial_unknown": not trusted, "parts": parts,
        "file_shas": _business_files(asm.disk_file_shas),
    }
    if deploy is not None:
        record["deploy_dir"] = deploy
    if project_seq is not None:
        record["project_seq"] = project_seq
    dump_archive(record)
    return record


def parse_archive(data: bytes, path: Path) -> dict[str, Any]:
    record = _json_object(data, path)
    try:
        if type(record["schema"]) is not int or record["schema"] != 1:
            raise ValueError("schema 必须为 1")
        if "project_seq" in record:
            seq = record["project_seq"]
            if type(seq) is not int or seq < 1:
                raise ValueError("project_seq 必须为正整数")
        for field in ("archive_id", "source_type", "source_id", "recorded_at",
                      "effective_from", "outcome", "project_dir", "manifest_sha"):
            if not isinstance(record[field], str) or not record[field]:
                raise ValueError(f"{field} 必须为非空字符串")
        if type(record["source_order"]) is not int or record["outcome"] not in _OUTCOMES:
            raise ValueError("source_order 或 outcome 非法")
        for field in ("expansion", "parts", "file_shas"):
            if not isinstance(record[field], dict):
                raise ValueError(f"{field} 必须为对象")
        if not isinstance(record["installed_revisions"], list) or not all(
            isinstance(item, dict) for item in record["installed_revisions"]
        ):
            raise ValueError("installed_revisions 必须为对象数组")
        if type(record["partial_unknown"]) is not bool:
            raise ValueError("partial_unknown 必须为布尔值")
        parse_timestamp(record["recorded_at"])
        parse_timestamp(record["effective_from"])
        instance = validate_instance_id(record.get("instance_id"))
        base, suffix = split_archive_id(record["archive_id"])
        expected_base = _archive_base_id(
            record["source_type"], record["source_id"], Path(record["project_dir"]),
        )
        if suffix != instance or base != expected_base:
            raise ValueError("archive_id 与记录内容不符")
        if "deploy_dir" in record and (
            instance is None or not isinstance(record["deploy_dir"], str)
            or not record["deploy_dir"].strip()
        ):
            raise ValueError("deploy_dir 非法")
        if (record["source_type"] == "assemble"
                and record["source_id"] != "assemble:" + record["manifest_sha"][:12]):
            raise ValueError("assemble 来源与 manifest_sha 不符")
    except (KeyError, ValueError, TypeError, PartInputError, ArchiveInputError) as exc:
        raise ArchiveFormatError(f"{path}：归档结构非法（{exc}）") from exc
    return record


def scan_project_archives(
    archive_files: Mapping[Path, bytes | None], project_dir: Path, *,
    instance_id: str | None = None,
) -> tuple[int, str | None]:
    instance = validate_instance_id(instance_id)
    project = _project_dir(project_dir)
    max_seq = 0
    latest = None
    for path, data in archive_files.items():
        if not path.match("ARC-*.json"):
            continue
        if data is None:
            raise ArchiveFormatError(f"{path}：归档缺少数据")
        record = parse_archive(data, path)
        if record["project_dir"] != project or record.get("instance_id") != instance:
            continue
        max_seq = max(max_seq, record.get("project_seq", 0))
        effective = parse_timestamp(record["effective_from"])
        if latest is None or effective > latest:
            latest = effective
    return max_seq, latest.isoformat() if latest is not None else None


def next_project_seq(
    lock_data: bytes | None, lock_file: Path,
    archive_files: Mapping[Path, bytes | None], project_dir: Path, *,
    instance_id: str | None = None,
) -> int:
    validate_instance_id(instance_id)
    return max(lock_archive_seq(lock_data, lock_file),
               scan_project_archives(archive_files, project_dir, instance_id=instance_id)[0]) + 1


def archive_seq_floor(
    lock_data: bytes | None, lock_file: Path,
    archive_files: Mapping[Path, bytes | None], project_dir: Path, *,
    instance_id: str | None = None,
) -> int:
    return next_project_seq(lock_data, lock_file, archive_files, project_dir, instance_id=instance_id) - 1


def archive_sort_key(record: Mapping[str, Any]) -> tuple:
    seq = record.get("project_seq")
    return (parse_timestamp(record["effective_from"]), int(seq is not None),
            seq if seq is not None else 0, record["source_order"], record["archive_id"])


_archive_sort_key = archive_sort_key


def _read_archive(data: bytes, path: Path) -> dict[str, Any]:
    record = parse_archive(data, path)
    if path.name != record["archive_id"] + ".json":
        raise ArchiveFormatError(f"{path}：文件名与 archive_id 不符")
    record["archive_sha"] = canonical_sha256(data)
    return record


def _archive_records(snapshot: Mapping[Path, bytes | None], directory: Path) -> list[dict[str, Any]]:
    return [
        _read_archive(data, path)
        for path, data in snapshot.items()
        if data is not None and directory in path.parents and path.match("ARC-*.json")
    ]


def list_archives(
    config: ComplibConfig, *, project_dir: Path | None = None,
    source_type: str | None = None, instance_id: str | None = None,
) -> list[dict[str, Any]]:
    project = _project_dir(project_dir) if project_dir is not None else None
    if source_type is not None:
        _utf8(source_type)
        if source_type not in _SOURCE_PATTERNS:
            raise ArchiveInputError("source_type 非法")
    validate_instance_id(instance_id)
    snapshot = store_tx.read_consistent(paths=[], data_trees=[config.archives_dir])
    records = _archive_records(snapshot, config.archives_dir)
    fields = ("archive_id", "archive_sha", "source_type", "source_id", "outcome",
              "recorded_at", "effective_from", "project_dir",
              "manifest_sha", "partial_unknown")
    return [
        dict({field: rec[field] for field in fields},
             revision_count=len(rec["installed_revisions"]), project_seq=rec.get("project_seq"),
             instance_id=rec.get("instance_id"), deploy_dir=rec.get("deploy_dir"))
        for rec in sorted(records, key=archive_sort_key)
        if (project is None or rec["project_dir"] == project)
        and (source_type is None or rec["source_type"] == source_type)
        and (instance_id is None or rec.get("instance_id") == instance_id)
    ]


def _source_path(config: ComplibConfig, archive_id: str) -> Path | None:
    archive_id, _ = split_archive_id(archive_id)
    suffix = r"-[0-9a-f]{12}"
    baseline = re.fullmatch(r"ARC-BL-([0-9]+)" + suffix, archive_id)
    if baseline:
        return config.baselines_dir / f"{baseline[1]}.json"
    apply = re.fullmatch(r"ARC-AP-(ECO-[0-9]+-[0-9]+)" + suffix, archive_id)
    if apply:
        return config.changes_dir / f"APPLY-{apply[1]}.json"
    return None


def _source_items(doc: dict[str, Any], path: Path, source_type: str) -> list[dict[str, Any]]:
    if source_type == "baseline":
        projects = doc.get("projects")
        if isinstance(projects, dict) and all(isinstance(item, dict) for item in projects.values()):
            return [dict(item, project_dir=item.get("project_dir", project))
                    for project, item in projects.items()]
    else:
        results = doc.get("results")
        if isinstance(results, list) and all(isinstance(item, dict) for item in results):
            return results
    raise ArchiveFormatError(f"{path}：来源记录结构非法")


def _check_integrity(config: ComplibConfig, record: dict[str, Any],
                     snapshot: Mapping[Path, bytes | None]) -> None:
    path = _source_path(config, record["archive_id"])
    data = snapshot.get(path)
    if data is None:
        return
    doc = _json_object(data, path)
    source_type = record["source_type"]
    items = _source_items(doc, path, source_type)
    matches = [item for item in items
               if item.get("project_dir") == record["project_dir"]
               and item.get("instance_id") == record.get("instance_id")]
    # 旧记录没有归档冻结字段。
    legacy = record.get("instance_id") is None and (source_type == "baseline" or doc.get("schema") != 2)
    if legacy and len(matches) == 1 and "archive_id" not in matches[0] and "archive_sha" not in matches[0]:
        return
    if legacy and not matches and all("archive_id" not in item and "archive_sha" not in item for item in items):
        return
    if len(matches) != 1:
        raise ArchiveIntegrityError(f"{path}：归档项目身份不符")
    item = matches[0]
    if (item.get("archive_id") != record["archive_id"]
            or item.get("archive_sha") != record["archive_sha"]
            or (source_type == "baseline" and item.get("manifest_sha") != record["manifest_sha"])):
        raise ArchiveIntegrityError(f"{path}：归档冻结证据不符")


def get_archive(config: ComplibConfig, archive_id: str) -> dict[str, Any]:
    path = archive_path(config, archive_id)
    source = _source_path(config, archive_id)
    paths = [path] if source is None else [path, source]
    snapshot = store_tx.read_consistent(paths=paths)
    data = snapshot[path]
    if data is None:
        raise ArchiveNotFoundError(f"归档不存在：{archive_id}")
    record = _read_archive(data, path)
    _check_integrity(config, record, snapshot)
    record.setdefault("instance_id", None)
    record["project_seq"] = record.get("project_seq")
    return record


def _unknown(reason: str, instance_id: str | None) -> dict[str, Any]:
    return dict(status="unknown", reason=reason, archive_id=None, archive_sha=None,
                source_type=None, source_id=None, outcome=None, recorded_at=None,
                effective_from=None, manifest_sha=None, partial_unknown=None,
                revisions=[], expansion=None, file_shas={}, project_seq=None,
                instance_id=instance_id, deploy_dir=None)


def query_as_built(
    config: ComplibConfig, project_dir: Path, at: str, *, instance_id: str | None = None,
) -> dict[str, Any]:
    project = _project_dir(project_dir)
    timestamp = parse_timestamp(_timestamp(at))
    validate_instance_id(instance_id)
    snapshot = store_tx.read_consistent(
        paths=[], data_trees=[config.archives_dir, config.changes_dir, config.baselines_dir])
    records = [rec for rec in _archive_records(snapshot, config.archives_dir)
               if rec["project_dir"] == project and rec.get("instance_id") == instance_id]
    by_source = {rec["source_id"]: rec for rec in records if rec["source_type"] == "apply"}
    lock_path = lock_file_path(config, project_dir, instance_id=instance_id)
    lock_data = snapshot.get(lock_path)
    lock = None
    if lock_status(lock_data, lock_path) in ("held", "needs_manual"):
        lock = _json_object(lock_data, lock_path)
    for path, data in snapshot.items():
        if data is None or config.changes_dir not in path.parents or not path.match("APPLY-*.json"):
            continue
        doc = _json_object(data, path)
        for item in _source_items(doc, path, "apply"):
            if item.get("project_dir") != project or item.get("instance_id") != instance_id:
                continue
            active_lock = lock is not None and lock.get("owner") == path.stem
            started = item.get("applying_at")
            if started is None and active_lock:
                started = lock.get("acquired_at")
            if started is None:
                continue
            try:
                applying_at = parse_timestamp(started)
            except PartInputError as exc:
                raise ArchiveFormatError(f"{path}：applying_at 非法") from exc
            if timestamp < applying_at:
                continue
            if item.get("status") in ("applying", "written", "tested", "rolling_back"):
                return _unknown("in_flight_apply", instance_id)
            if item.get("archive_id"):
                terminal = by_source.get(path.stem)
                if terminal is None or timestamp < parse_timestamp(terminal["effective_from"]):
                    return _unknown("in_flight_apply", instance_id)
    eligible = [rec for rec in records if parse_timestamp(rec["effective_from"]) <= timestamp]
    if not eligible:
        return _unknown("no_archive_evidence_at_time", instance_id)
    record = max(eligible, key=archive_sort_key)
    _check_integrity(config, record, snapshot)
    fields = ("archive_id", "archive_sha", "source_type", "source_id", "outcome",
              "recorded_at", "effective_from", "manifest_sha", "partial_unknown",
              "expansion", "file_shas")
    return dict({field: record[field] for field in fields}, status="known", reason=None,
                revisions=record["installed_revisions"], project_seq=record.get("project_seq"),
                instance_id=instance_id, deploy_dir=record.get("deploy_dir"))
