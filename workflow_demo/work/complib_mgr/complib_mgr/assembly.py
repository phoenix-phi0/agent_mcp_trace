"""M3 项目装配：唯一读取项目目录（CONTRACT.json、_lib 文件、MANIFEST）。

提供：load_project_assembly、project_lib_path、rewrite_contract_lib、build_manifest_data、
backfill_manifest、where_used 与 CLI（python -m complib_mgr.assembly）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from complib_mgr import archive, registry, store_tx, structure
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ComplibError, FatalError, ValidationProblemError
from complib_mgr.models import (
    BlockEntry,
    ProjectAssembly,
    ProjectInstance,
    RegistrySnapshot,
    UnreadableProject,
    WhereUsedHit,
    WhereUsedReport,
    canonical_sha256,
    is_runtime_artifact_path,
)
from complib_mgr.pdm_model import (
    PartInputError, PartModel, PartNotFoundError, PartRevision, ResolutionRule, RevisionStateError,
    describe_part, legacy_part_ids, resolve_link_revision, validate_resolution_rule,
)
from complib_mgr.registry import load_registry, read_block_files
from complib_mgr.rules import resolve_dependency_closure
from complib_mgr.store_tx import (
    commit,
    LIB_DIR_NAME,
    StoreIOError,
    is_reserved_name,
    read_consistent,
)

CONTRACT_NAME = "CONTRACT.json"
MANIFEST_NAME = "MANIFEST.json"

_SHA_RE = re.compile(r"[0-9a-f]{64}")


class ProjectLoadError(FatalError):
    """项目装配失败（退出码 2）。"""

    exit_code = 2


class ManifestBuildError(ValidationProblemError):
    """MANIFEST 构造或路径映射失败（退出码 1）。"""

    exit_code = 1


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def project_lib_path(catalog_file: str) -> str:
    """校验 CATALOG files 路径并映射为相对 _lib 的同一路径。"""
    if not isinstance(catalog_file, str) or not catalog_file:
        raise ManifestBuildError(f"路径非法（须为非空字符串）：{catalog_file!r}")
    if "\x00" in catalog_file:
        raise ManifestBuildError(f"路径含 NUL：{catalog_file!r}")
    if "\\" in catalog_file:
        raise ManifestBuildError(f"路径含反斜杠：{catalog_file!r}")
    if catalog_file.startswith("/"):
        raise ManifestBuildError(f"路径不得为绝对路径：{catalog_file!r}")
    segments = catalog_file.split("/")
    for seg in segments:
        if seg == "":
            raise ManifestBuildError(f"路径含空段：{catalog_file!r}")
        if seg in (".", ".."):
            raise ManifestBuildError(f"路径含 {seg!r} 段：{catalog_file!r}")
        if is_reserved_name(seg):
            raise ManifestBuildError(f"路径含事务保留名 {seg!r}：{catalog_file!r}")
    if segments == [MANIFEST_NAME]:
        raise ManifestBuildError(f"路径与保留文件 {MANIFEST_NAME} 冲突：{catalog_file!r}")
    return catalog_file


def _parse_contract(contract_bytes: bytes, *, require_lib: bool = True) -> tuple[dict, list[str]]:
    """解析 CONTRACT：返回 (对象, lib 列表)；无效抛 ProjectLoadError。"""
    try:
        obj = json.loads(contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProjectLoadError(f"CONTRACT.json 损坏：{exc}") from exc
    if not isinstance(obj, dict):
        raise ProjectLoadError("CONTRACT.json 顶层不是 JSON 对象")
    if not require_lib and "lib" not in obj:
        return obj, []
    lib = obj.get("lib")
    if not isinstance(lib, list) or not all(
        isinstance(x, str) and x and "@" in x for x in lib
    ):
        raise ProjectLoadError("CONTRACT.json 缺少有效的 lib（须为 name@version 字符串数组）")
    return obj, lib


def rewrite_contract_lib(contract_bytes: bytes, design_bom: Sequence[str]) -> bytes:
    """只替换顶层 lib；BOM 相同返回原字节。"""
    obj, lib = _parse_contract(contract_bytes)
    if isinstance(design_bom, str):
        raise ProjectLoadError("design_bom 须为字符串序列")
    new_lib = list(design_bom)
    if not all(isinstance(x, str) and x and "@" in x for x in new_lib):
        raise ProjectLoadError("design_bom 元素须为 name@version 字符串")
    if new_lib == lib:
        return contract_bytes
    obj["lib"] = new_lib
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


# ---------------------------------------------------------------------------
# MANIFEST 结构核对
# ---------------------------------------------------------------------------


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_manifest(obj: Any) -> str | None:
    """返回 None 表示结构合法，否则返回原因。"""
    if not isinstance(obj, dict):
        return "MANIFEST 顶层不是 JSON 对象"
    if obj.get("schema") != 1 or not _is_int(obj.get("schema")):
        return "MANIFEST schema 必须为 1"
    n = obj.get("catalog_prefix_len")
    if not _is_int(n) or n < 0:
        return "MANIFEST catalog_prefix_len 必须为非负整数"
    parts = obj.get("parts")
    if not isinstance(parts, dict):
        return "MANIFEST parts 必须为对象"
    for pid, part in parts.items():
        if not isinstance(part, dict):
            return f"MANIFEST parts[{pid}] 不是对象"
        sha = part.get("entry_sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            return f"MANIFEST parts[{pid}].entry_sha 非 64 位小写十六进制"
        files = part.get("files")
        if not isinstance(files, dict):
            return f"MANIFEST parts[{pid}].files 必须为对象"
        for fp, fsha in files.items():
            if not isinstance(fsha, str) or not _SHA_RE.fullmatch(fsha):
                return f"MANIFEST parts[{pid}].files[{fp}] 非 64 位小写十六进制"
        if not _is_int(part.get("added_rev")):
            return f"MANIFEST parts[{pid}].added_rev 必须为整数"
    return None


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def _parse_manifest(data: bytes | None) -> tuple[dict | None, str | None]:
    """返回 (MANIFEST, 错误)；缺失两者皆 None，损坏时 MANIFEST 为 None。"""
    if data is None:
        return None, None
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"MANIFEST.json 解析失败：{exc}"
    error = _check_manifest(parsed)
    return (parsed, None) if error is None else (None, error)


def _locate_package(project_dir: Path) -> Path:
    try:
        names = sorted(os.listdir(project_dir))
    except OSError as exc:
        raise ProjectLoadError(f"无法列举项目目录 {project_dir}：{exc}") from exc
    found = [
        n
        for n in names
        if not n.startswith(".")
        and (project_dir / n).is_dir()
        and (project_dir / n / LIB_DIR_NAME).is_dir()
    ]
    if len(found) != 1:
        raise ProjectLoadError(
            f"项目 {project_dir} 含 _lib 的包目录须恰为 1 个，实际 {len(found)} 个：{found}"
        )
    return project_dir / found[0] / LIB_DIR_NAME


def _project_transaction_dirs(project_dir: Path) -> set[Path]:
    """列出项目事务探测目录，兼容缺失项目，不读取项目文件。"""
    if project_dir.is_dir():
        try:
            return {project_dir, *(child / LIB_DIR_NAME for child in project_dir.iterdir() if child.is_dir())}
        except OSError as exc:
            raise StoreIOError(f"无法探测项目事务：{project_dir}（{exc}）") from exc
    if not project_dir.exists():
        return {project_dir}
    return set()


def _read_declaration(project_dir: Path) -> dict:
    contract_path = project_dir / CONTRACT_NAME
    try:
        data = contract_path.read_bytes()
    except (OSError, ValueError) as exc:
        raise ProjectLoadError(f"无法读取 CONTRACT.json：{contract_path}（{exc}）") from exc
    obj, _ = _parse_contract(data, require_lib=False)
    return obj


def _release_batch(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ProjectLoadError("release_batch 须为非空字符串或 None")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProjectLoadError("release_batch 无法编码为 UTF-8") from exc
    return value


def get_project_release_batch(project_dir: Path) -> str | None:
    """读取项目级 release_batch，兼容旧 CONTRACT。"""
    return _release_batch(_read_declaration(project_dir).get("release_batch"))


def _overlapping_dirs(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _root_delivery_dirs(project_dir: Path) -> set[Path]:
    """识别项目根自身的交付目录（包目录及解析后的交付路径）。"""
    protected = {project_dir / LIB_DIR_NAME, project_dir / MANIFEST_NAME}
    for child in project_dir.iterdir():
        if child.is_dir() and (
            (child / LIB_DIR_NAME).is_dir() or (child / MANIFEST_NAME).exists()
        ):
            protected.add(child)
            protected.add(child / LIB_DIR_NAME)
            protected.add(child / MANIFEST_NAME)
    return {path.resolve() for path in protected}


def _parse_instances(
    project_dir: Path, contract: dict, release_batch: str | None,
) -> tuple[ProjectInstance, ...]:
    raw = contract.get("instances", [])
    if not isinstance(raw, list):
        raise ProjectLoadError("instances 须为数组")
    if not raw:
        return ()

    instances: list[ProjectInstance] = []
    ids: set[str] = set()
    try:
        root = project_dir.resolve(strict=True)
        protected = _root_delivery_dirs(root)
        for item in raw:
            if not isinstance(item, dict):
                raise ProjectLoadError("instances 元素须为对象")
            instance_id = archive.validate_instance_id(item.get("instance_id"))
            if instance_id is None or instance_id in ids:
                raise ProjectLoadError(f"instance_id 缺失或重复：{instance_id!r}")
            deploy = item.get("deploy_dir")
            if not isinstance(deploy, str) or not deploy:
                raise ProjectLoadError("deploy_dir 须为非空字符串")
            deploy.encode("utf-8")
            directory = (root / deploy).resolve(strict=True)
            str(directory).encode("utf-8")
            if not directory.is_dir() or root not in directory.parents:
                raise ProjectLoadError(f"deploy_dir 须为项目根下的目录：{directory}")
            if any(_overlapping_dirs(directory, path) for path in protected):
                raise ProjectLoadError(f"deploy_dir 覆盖项目交付路径：{directory}")
            if any(_overlapping_dirs(directory, instance.deploy_dir) for instance in instances):
                raise ProjectLoadError(f"deploy_dir 与其他实例目录重叠：{directory}")
            batch = _release_batch(item.get("release_batch", release_batch))
            instances.append(ProjectInstance(root, instance_id, directory, batch))
            ids.add(instance_id)
    except (archive.ArchiveInputError, OSError, ValueError, RuntimeError) as exc:
        raise ProjectLoadError(f"实例声明非法：{exc}") from exc
    return tuple(instances)


def load_project_instances(project_dir: Path) -> tuple[ProjectInstance, ...]:
    """读取并校验实例声明，返回声明顺序的规范化实例。"""
    contract = _read_declaration(project_dir)
    return _parse_instances(project_dir, contract, _release_batch(contract.get("release_batch")))


def declaration_fingerprint(project_dir: Path) -> str:
    """按同一份 CONTRACT 的规范化声明计算确定性指纹。"""
    contract = _read_declaration(project_dir)
    return _declaration_fingerprint(project_dir, contract)


def _declaration_fingerprint(project_dir: Path, contract: dict) -> str:
    batch = _release_batch(contract.get("release_batch"))
    instances = _parse_instances(project_dir, contract, batch)
    return canonical_sha256({
        "release_batch": batch,
        "instances": [
            {
                "instance_id": instance.instance_id,
                "deploy_dir": str(instance.deploy_dir),
                "release_batch": instance.release_batch,
            }
            for instance in sorted(instances, key=lambda instance: instance.instance_id)
        ],
    })


def load_project_assembly(project_dir: Path, *, require_lib: bool = True) -> ProjectAssembly:
    return _read_project(project_dir, require_lib=require_lib)[0]


def _read_project(
    project_dir: Path, *, require_lib: bool = True, with_blueprint: bool = False,
) -> tuple[ProjectAssembly, bytes | None]:
    project_dir = Path(project_dir)
    if not project_dir.is_dir():
        raise ProjectLoadError(f"项目目录不存在：{project_dir}")
    pkg_lib_dir = _locate_package(project_dir)
    contract_path = project_dir / CONTRACT_NAME
    manifest_path = pkg_lib_dir / MANIFEST_NAME

    paths = [contract_path, manifest_path]
    blueprint_path = project_dir / "BLUEPRINT.json"
    if with_blueprint:
        paths.append(blueprint_path)
    snap = read_consistent(paths, lib_trees=[pkg_lib_dir])
    asm = _assembly_from_snapshot(project_dir, pkg_lib_dir, snap, require_lib=require_lib)
    return asm, snap.get(blueprint_path)


def _assembly_from_snapshot(
    project_dir: Path, pkg_lib_dir: Path, snap: Mapping[Path, bytes | None], *,
    require_lib: bool = True,
) -> ProjectAssembly:
    """由一次一致快照构造 ProjectAssembly；快照可含项目之外的路径（忽略）。"""
    contract_path = project_dir / CONTRACT_NAME
    manifest_path = pkg_lib_dir / MANIFEST_NAME
    contract_bytes = snap.get(contract_path)
    if contract_bytes is None:
        raise ProjectLoadError(f"CONTRACT.json 缺失：{contract_path}")
    _, lib = _parse_contract(contract_bytes, require_lib=require_lib)

    manifest_bytes = snap.get(manifest_path)
    manifest, manifest_error = _parse_manifest(manifest_bytes)

    lib_files: dict[str, bytes] = {}
    for path, data in snap.items():
        if path in (contract_path, manifest_path) or data is None:
            continue
        if pkg_lib_dir not in path.parents:
            continue
        rel = path.relative_to(pkg_lib_dir).as_posix()
        if rel == MANIFEST_NAME or is_runtime_artifact_path(rel):
            continue
        lib_files[rel] = data
    disk_file_shas = {rel: canonical_sha256(b) for rel, b in lib_files.items()}

    return ProjectAssembly(
        project_dir=project_dir,
        pkg_lib_dir=pkg_lib_dir,
        design_bom=tuple(lib),
        manifest=manifest,
        manifest_error=manifest_error,
        disk_file_shas=disk_file_shas,
        contract_bytes=contract_bytes,
        manifest_bytes=manifest_bytes,
        lib_files=lib_files,
    )


# ---------------------------------------------------------------------------
# MANIFEST 构造与补录
# ---------------------------------------------------------------------------


def build_manifest_data(
    installed_parts: Sequence[str],
    reg: RegistrySnapshot,
    disk_files: Mapping[str, bytes],
    *,
    added_rev_map: Mapping[str, int],
    default_added_rev: int,
    artifact_files_by_part: Mapping[str, Mapping[str, bytes]],
    assembled_roots: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """纯函数：由装入件、制品证据与磁盘字节构造 MANIFEST 数据。"""
    if isinstance(installed_parts, str):
        raise ManifestBuildError("installed_parts 须为零件号序列")
    if not _is_int(default_added_rev):
        raise ManifestBuildError("default_added_rev 须为整数")
    parts_order = list(dict.fromkeys(installed_parts))
    # 运行产物（__pycache__/.pyc/.pyo）不是装配内容：磁盘、制品证据与条目文件列表均不计入。
    disk_files = {k: v for k, v in disk_files.items() if not is_runtime_artifact_path(k)}

    expected: dict[str, bytes] = {}
    per_part_files: dict[str, dict[str, bytes]] = {}
    for pid in parts_order:
        entry = reg.by_part.get(pid)
        if entry is None:
            raise ManifestBuildError(f"零件未知：{pid}")
        evidence = artifact_files_by_part.get(pid)
        if evidence is None:
            raise ManifestBuildError(f"缺少零件 {pid} 的制品证据")
        mapped: dict[str, bytes] = {}
        for cat_path in entry.files:
            if is_runtime_artifact_path(cat_path):
                continue
            rel = project_lib_path(cat_path)
            data = evidence.get(cat_path)
            if not isinstance(data, (bytes, bytearray)):
                raise ManifestBuildError(f"零件 {pid} 缺少制品证据文件：{cat_path}")
            mapped[rel] = bytes(data)
        for rel, data in mapped.items():
            if rel in expected and expected[rel] != data:
                raise ManifestBuildError(f"路径 {rel} 被多个零件以不同字节占用（{pid}）")
            expected[rel] = data
        per_part_files[pid] = mapped

    paths = set(expected)
    for rel in paths:
        segs = rel.split("/")
        for i in range(1, len(segs)):
            if "/".join(segs[:i]) in paths:
                raise ManifestBuildError(
                    f"路径前缀冲突：{'/'.join(segs[:i])} 既是文件又是目录（{rel}）"
                )

    disk_paths = set(disk_files)
    extra = sorted(disk_paths - paths)
    if extra:
        raise ManifestBuildError(f"磁盘存在 CATALOG 未声明的多余文件：{', '.join(extra)}")
    missing = sorted(paths - disk_paths)
    if missing:
        raise ManifestBuildError(f"磁盘缺少 CATALOG 声明的文件：{', '.join(missing)}")
    for rel in sorted(paths):
        if bytes(disk_files[rel]) != expected[rel]:
            raise ManifestBuildError(f"文件字节与制品不一致：{rel}")

    parts: dict[str, Any] = {}
    for pid in parts_order:
        entry = reg.by_part[pid]
        if pid in added_rev_map:
            rev = added_rev_map[pid]
            if not _is_int(rev):
                raise ManifestBuildError(f"added_rev 非整数：{pid}")
        else:
            rev = default_added_rev
        parts[pid] = {
            "entry_sha": entry.entry_sha,
            "files": {rel: canonical_sha256(d) for rel, d in per_part_files[pid].items()},
            "added_rev": rev,
        }
    data = {
        "schema": 1,
        "catalog_prefix_len": len(reg.catalog.blocks),
        "parts": parts,
    }
    if assembled_roots is not None:
        data["assembled_roots"] = assembled_roots
    return data


def backfill_manifest(project_dir: Path, reg: RegistrySnapshot) -> Path:
    """按磁盘实际字节补录 MANIFEST（added_rev=0），经 store_tx.commit 写入。"""
    asm = load_project_assembly(project_dir)
    assert asm.pkg_lib_dir is not None
    # asm.lib_files 已排除运行产物，匹配与多余文件判断都不计它们。
    disk = asm.lib_files

    arts: dict[str, dict[str, bytes]] = {}
    for blk in reg.catalog.blocks:
        arts[blk.part_id] = dict(read_block_files(reg.config, blk.part_id, reg).artifact_files)

    def mapped(pid: str, strict: bool) -> dict[str, bytes] | None:
        out: dict[str, bytes] = {}
        for cat_path in reg.by_part[pid].files:
            if is_runtime_artifact_path(cat_path):
                continue
            try:
                rel = project_lib_path(cat_path)
            except ManifestBuildError:
                if strict:
                    raise
                return None
            out[rel] = arts[pid][cat_path]
        return out

    # CONTRACT lib 及其 depends 闭包为必需件
    required: list[str] = []
    stack = list(reversed(asm.design_bom))
    while stack:
        pid = stack.pop()
        if pid in required:
            continue
        if pid not in reg.by_part:
            raise ManifestBuildError(f"CONTRACT/依赖引用的零件未知：{pid}")
        required.append(pid)
        stack.extend(reversed(reg.by_part[pid].depends))

    covered: set[str] = set()
    for pid in required:
        m = mapped(pid, True)
        assert m is not None
        for rel, data in m.items():
            if rel not in disk:
                raise ManifestBuildError(f"零件 {pid} 的文件在磁盘缺失：{rel}")
            if disk[rel] != data:
                raise ManifestBuildError(f"零件 {pid} 的文件字节与制品不一致：{rel}")
            covered.add(rel)

    extras = set(disk) - covered
    selected: list[str] = []
    if extras:
        cover: dict[str, list[str]] = {}
        for blk in reg.catalog.blocks:
            pid = blk.part_id
            if pid in required:
                continue
            m = mapped(pid, False)
            if not m or any(rel not in disk or disk[rel] != d for rel, d in m.items()):
                continue
            hit = [rel for rel in m if rel in extras]
            if not hit:
                continue
            selected.append(pid)
            for rel in hit:
                cover.setdefault(rel, []).append(pid)
        for rel, pids in sorted(cover.items()):
            if len(pids) > 1:
                raise ManifestBuildError(
                    f"文件 {rel} 无法唯一匹配 CATALOG 条目：{', '.join(pids)}"
                )
        unknown = sorted(extras - set(cover))
        if unknown:
            raise ManifestBuildError(f"_lib 含无法匹配 CATALOG 的未知文件：{', '.join(unknown)}")

    installed = required + selected
    data = build_manifest_data(
        installed,
        reg,
        disk,
        added_rev_map={},
        default_added_rev=0,
        artifact_files_by_part={pid: arts[pid] for pid in installed},
    )
    # 即使旧 MANIFEST 的基础字段损坏，也保留可解析的实装记录。
    previous = asm.manifest
    if previous is None and asm.manifest_bytes is not None:
        try:
            previous = json.loads(asm.manifest_bytes)
        except (UnicodeError, ValueError):
            pass
    if isinstance(previous, dict) and "assembled_roots" in previous:
        record = previous["assembled_roots"]
        if isinstance(record, dict) and record.get("status") != "invalidated":
            try:
                delivered = {pid for root in record["roots"] for pid in root["delivered_part_ids"]}
            except (KeyError, TypeError):
                delivered = None
            if delivered != set(data["parts"]):
                record = {**record, "status": "invalidated", "reason": "parts_changed_by_backfill"}
        data["assembled_roots"] = record
    new_bytes = (
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    )
    target = Path(os.path.abspath(os.fspath(asm.pkg_lib_dir / MANIFEST_NAME)))
    old_sha = canonical_sha256(asm.manifest_bytes) if asm.manifest_bytes is not None else None
    commit([(target, old_sha, new_bytes)])
    return target


def make_assembled_roots(
    model: PartModel, plans: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """将展开行转为逐级路径的实装证据。"""
    roots = []
    for plan in plans:
        rule = plan["rule"]
        snapshot = []
        rows = plan["rows"]
        # trail 是完整路径标识，直接取各级行的字段，不解析位置字符串。
        by_trail = {row.trail: row for row in rows if row.trail}
        path_stack = []
        for row in rows:
            if row.level == 0:
                continue
            if row.rev_id is None:
                if not row.optional:
                    raise PartInputError(f"链接未解析：{' -> '.join(row.trail or row.path)} ({row.selection})")
                continue
            step = {"link_id": row.link_id, "position": row.position}
            if row.trail:
                ancestors = [by_trail[row.trail[:i]] for i in range(2, len(row.trail))]
                path = [{"link_id": a.link_id, "position": a.position} for a in ancestors] + [step]
            else:
                # 兼容旧 ExpandRow 的深度优先顺序。
                path_stack[row.level - 1:] = [step]
                path = list(path_stack)
            snapshot.append({"path": path, "master_id": row.master_id, "rev_id": row.rev_id})
        snapshot.sort(key=lambda item: _snapshot_path(item))
        roots.append({
            "root_rev_id": plan["root_rev_id"],
            "rule": {"mode": rule.mode if rule else "default",
                     "as_of": rule.as_of if rule else None,
                     "baseline_seq": rule.baseline_seq if rule else None},
            "delivered_part_ids": sorted(plan["delivered_part_ids"]),
            "snapshot": snapshot,
        })
    return {"status": "valid", "reason": None, "roots": roots}


def _snapshot_path(item: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple((step["link_id"], step["position"]) for step in item["path"])


def _root_revisions(model: PartModel, root: Mapping[str, Any]) -> list[PartRevision]:
    """校验快照身份及路径，返回根与所有快照修订。"""
    root_id = root["root_rev_id"]
    revision = model.revisions.get(root_id)
    if revision is None:
        raise ValueError(f"根修订不存在：{root_id}")
    revisions = [revision]
    entries = {}
    for item in root["snapshot"]:
        path = _snapshot_path(item)
        child = model.revisions.get(item["rev_id"])
        if child is None or child.master_id != item["master_id"]:
            raise ValueError(f"快照修订不存在或 Master 不符：{item['rev_id']} {item['master_id']}")
        if not path or path in entries:
            raise ValueError(f"快照路径为空或重复：{path!r}")
        entries[path] = child
        revisions.append(child)

    pending = [((), revision)]
    while pending:
        prefix, parent = pending.pop()
        for link in parent.links:
            path = (*prefix, (link.link_id, link.position))
            selected = entries.pop(path, None)
            if selected is None:
                if not link.optional:
                    raise ValueError(f"快照缺少链接位置：{root_id} {path!r}")
                continue
            if selected.master_id != link.child_master:
                raise ValueError(f"快照链接 Master 不符：{root_id} {path!r}")
            pending.append((path, selected))
    if entries:
        raise ValueError(f"快照含多余或不匹配的链接位置：{root_id} {list(entries)!r}")
    return revisions


def _delivered_parts(revisions: Sequence[PartRevision], reg: RegistrySnapshot) -> set[str]:
    code_parts = []
    for revision in revisions:
        if revision.has_code:
            if revision.legacy_part_id is None:
                raise ValueError(f"带代码修订缺少零件号：{revision.rev_id}")
            code_parts.append(revision.legacy_part_id)
    closure = resolve_dependency_closure(code_parts, reg)
    if closure.unknown:
        raise ValueError(f"depends 闭包含未知件：{', '.join(closure.unknown)}")
    return set(closure.parts)


def rebuild_assembled_roots(
    model: PartModel, reg: RegistrySnapshot, old: Mapping[str, Any] | None,
    new_design_bom: Sequence[str],
) -> dict[str, Any] | None:
    """使用新 BOM 的同 Master 修订重建实装记录。"""
    if old is None:
        return None
    if old.get("status") == "invalidated":
        return dict(old)

    candidates: dict[str, set[str]] = {}
    for pid in new_design_bom:
        revision = model.revisions.get(model.aliases.get(pid))
        if revision is not None and revision.has_code:
            candidates.setdefault(revision.master_id, set()).add(revision.rev_id)

    def mapped(rev_id: str, master_id: str | None = None) -> PartRevision:
        revision = model.revisions.get(rev_id)
        if revision is None or (master_id is not None and revision.master_id != master_id):
            raise ValueError(f"修订不存在或 Master 不符：{rev_id}")
        if not revision.has_code:
            return revision
        choices = candidates.get(revision.master_id, set())
        if len(choices) != 1:
            raise ValueError(f"无法唯一映射到同 Master 的新修订：{rev_id} ({revision.master_id})")
        return model.revisions[next(iter(choices))]

    roots = []
    try:
        for root in old["roots"]:
            new_root = mapped(root["root_rev_id"])
            snapshot = []
            for item in root["snapshot"]:
                revision = mapped(item["rev_id"], item["master_id"])
                snapshot.append({**item, "rev_id": revision.rev_id})
            updated = {**root, "root_rev_id": new_root.rev_id, "snapshot": snapshot}
            revisions = _root_revisions(model, updated)
            updated["delivered_part_ids"] = sorted(_delivered_parts(revisions, reg))
            roots.append(updated)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"status": "invalidated", "reason": str(exc), "roots": old.get("roots", [])}
    return {"status": "valid", "reason": None, "roots": roots}


def verify_assembled_roots(
    model: PartModel, reg: RegistrySnapshot, manifest: Mapping[str, Any],
    disk_file_shas: Mapping[str, str],
) -> list[str]:
    """核对记录身份、结构路径、交付闭包与磁盘摘要。"""
    if "assembled_roots" not in manifest:
        return []
    record = manifest["assembled_roots"]
    if not isinstance(record, Mapping):
        return ["assembled_roots 格式非法"]
    if record.get("status") == "invalidated":
        return ["invalidated: " + str(record.get("reason"))]
    if record.get("status") != "valid" or not isinstance(record.get("roots"), list):
        return ["assembled_roots 状态或 roots 格式非法"]

    problems = []
    parts = manifest.get("parts")
    if not isinstance(parts, Mapping):
        return ["MANIFEST.parts 格式非法"]
    delivered = set()
    for root in record["roots"]:
        try:
            declared = set(root["delivered_part_ids"])
            delivered.update(declared)
            revisions = _root_revisions(model, root)
            expected = _delivered_parts(revisions, reg)
            if declared != expected:
                problems.append(f"根 {root['root_rev_id']} 的 depends 交付闭包不符")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            problems.append(f"实装根校验失败：{exc}")
    if delivered != set(parts):
        problems.append("各根交付件并集与 MANIFEST.parts 不符")

    # 双方的运行产物键都忽略：旧 MANIFEST 可能含 .pyc 条目，磁盘也可能有 __pycache__。
    declared_files = set()
    for pid, part in parts.items():
        try:
            for path, sha in part["files"].items():
                if is_runtime_artifact_path(path):
                    continue
                declared_files.add(path)
                if path not in disk_file_shas or disk_file_shas[path] != sha:
                    problems.append(f"零件 {pid} 文件摘要不符：{path}")
        except (KeyError, TypeError, AttributeError) as exc:
            problems.append(f"零件 {pid} 文件声明非法：{exc}")
    for path in sorted(set(disk_file_shas) - declared_files):
        if is_runtime_artifact_path(path):
            continue
        problems.append(f"磁盘多出文件：{path}")
    return problems


# ---------------------------------------------------------------------------
# 保守反查
# ---------------------------------------------------------------------------


def _install_evidence(reg: RegistrySnapshot, model: PartModel) -> dict[str, Any]:
    assert reg.state is not None
    return {
        "catalog_path": reg.catalog.path,
        "catalog_sha": reg.catalog.catalog_sha,
        "state_path": reg.state.path,
        "state_sha": reg.state.state_sha,
        "parts_path": Path(os.path.abspath(model.path)),
        "parts_doc_sha": model.doc_sha,
        "persisted": model.persisted,
    }


def _installed_parts(rows: Sequence[structure.ExpandRow]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        row.legacy_part_id for row in rows if row.rev_id is not None and row.has_code
    ))


def _is_blueprint_root(root: PartRevision) -> bool:
    return (root.state == "released" and not root.has_code
            and {"shell_sha", "generator_template_sha", "slots_api"} <= root.attrs.keys())


def _root_install_rule(root: PartRevision, rule: ResolutionRule | None) -> ResolutionRule | None:
    # 蓝图修订有三项必填属性。普通无代码装配件沿用原有的默认选版规则。
    if rule is None and _is_blueprint_root(root):
        return ResolutionRule("snapshot")
    return rule


def plan_project_install(
    config: ComplibConfig, root_rev_ids: Sequence[str], *, rule: ResolutionRule | None = None,
) -> dict[str, Any]:
    """只读展开设计结构，并在规划阶段核对安装目录及精确交付闭包。"""
    reg, model = registry.load_part_model(config, require_state=True)
    if (not isinstance(root_rev_ids, Sequence) or isinstance(root_rev_ids, (str, bytes))
            or not root_rev_ids):
        raise PartInputError("root_rev_ids 必须为非空修订序列")
    if rule is not None:
        if not isinstance(rule, ResolutionRule):
            raise PartInputError("rule 必须是 ResolutionRule 或 None")
        validate_resolution_rule(rule, model)
        if rule.as_of is not None:
            if not isinstance(rule.as_of, str):
                raise PartInputError("as_of 必须为字符串或 None")
            try:
                rule.as_of.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise PartInputError("as_of 无法编码为 UTF-8") from exc

    roots = tuple(root_rev_ids)
    for rev_id in roots:
        if not isinstance(rev_id, str) or rev_id not in model.revisions:
            raise PartNotFoundError(f"修订不存在或格式非法：{rev_id!r}")

    rows = tuple(
        row for rev_id in roots
        for row in structure.expand_structure(
            model, rev_id, rule=_root_install_rule(model.revisions[rev_id], rule)
        )
    )
    for row in rows:
        if row.rev_id is None and not row.optional:
            raise PartInputError(f"链接未解析：{' -> '.join(row.trail)} ({row.selection})")

    target_conflicts = structure.check_target_dir_conflicts(model, rows)
    if target_conflicts:
        raise structure.TargetDirConflictError(tuple(target_conflicts))
    delivery_conflicts = structure.check_delivery_conflicts(model, rows, reg.catalog.blocks)
    if delivery_conflicts:
        raise structure.DeliveryConflictError(tuple(delivery_conflicts))

    installed = _installed_parts(rows)
    closure = resolve_dependency_closure(installed, reg)
    if closure.unknown or closure.conflicts:
        raise PartInputError(
            f"depends 闭包存在未知件或版本冲突：{closure.unknown!r}；{closure.conflicts!r}"
        )
    target_dirs = {}
    for row in rows:
        directory = model.masters[row.master_id].target_dir
        if row.rev_id is not None and directory and directory.strip():
            normalized = "/".join(segment for segment in directory.split("/") if segment)
            target_dirs[normalized] = row.rev_id

    return {
        "rule": rule,
        "root_rev_ids": roots,
        "rows": rows,
        "selected_revisions": tuple(dict.fromkeys(row.rev_id for row in rows if row.rev_id is not None)),
        "installed_part_ids": installed,
        "delivered_part_ids": closure.parts,
        "target_dirs": target_dirs,
        "evidence": _install_evidence(reg, model),
    }


def _manifest_root_plans(
    plan: Mapping[str, Any], reg: RegistrySnapshot, model: PartModel,
) -> list[dict[str, Any]]:
    root_plans = []
    rows = plan["rows"]
    starts = [index for index, row in enumerate(rows) if row.level == 0]
    for start, end in zip(starts, starts[1:] + [len(rows)]):
        root_rows = rows[start:end]
        closure = resolve_dependency_closure(_installed_parts(root_rows), reg)
        root_plans.append({
            "root_rev_id": root_rows[0].rev_id,
            "rule": _root_install_rule(model.revisions[root_rows[0].rev_id], plan["rule"]),
            "rows": root_rows,
            "delivered_part_ids": closure.parts,
        })
    return root_plans


def _dirlock_files(archive_files: Mapping[Path, bytes | None]) -> dict[Path, bytes | None]:
    return {path: data for path, data in archive_files.items()
            if path.match("DIRLOCK-*.json") and path.name != "DIRLOCK-INDEX.json"}


def _instance_claim_guards(
    config: ComplibConfig, project_dir: Path, deploy_dir: Path, instance_id: str,
    archive_files: Mapping[Path, bytes | None], snap: Mapping[Path, bytes | None],
) -> tuple[str, dict[Path, str | None]]:
    """核对目录归属，冻结已读取的归属及释放证据。"""
    index_path = config.archives_dir / "DIRLOCK-INDEX.json"
    dirlocks = _dirlock_files(archive_files)
    guards = {path: canonical_sha256(data) for path, data in dirlocks.items()
              if data is not None}
    index_bytes = archive_files.get(index_path)
    guards[index_path] = canonical_sha256(index_bytes) if index_bytes is not None else None

    def owner_released(owner: Path, owner_instance: str) -> bool:
        contract_path = owner / CONTRACT_NAME
        token_path = archive.lock_file_path(config, owner, instance_id=owner_instance)
        token = archive_files.get(token_path)
        if contract_path not in snap:
            raise store_tx.ConflictError("目录归属所有者已改变")
        try:
            if token is None or archive.lock_status(token, token_path) != "free":
                return False
            token_record = json.loads(token)
            if (token_record.get("project_dir"), token_record.get("instance_id")) != (
                str(owner), owner_instance
            ):
                return False
            contract_bytes = snap[contract_path]
            if contract_bytes is None:
                return False
            contract, _ = _parse_contract(contract_bytes, require_lib=False)
            instances = _parse_instances(owner, contract, _release_batch(contract.get("release_batch")))
            for path, data in dirlocks.items():
                if data is None:
                    continue
                claim = json.loads(data)
                if (claim.get("project_dir"), claim.get("instance_id")) != (
                    str(owner), owner_instance
                ):
                    continue
                claimed = Path(claim["deploy_dir"])
                if _overlapping_dirs(claimed, deploy_dir) and any(
                    _overlapping_dirs(claimed, item.deploy_dir) for item in instances
                ):
                    return False
        except (ComplibError, OSError, ValueError, TypeError, KeyError, AttributeError):
            return False
        guards[contract_path] = canonical_sha256(contract_bytes)
        guards[token_path] = canonical_sha256(token)
        return True

    claim = archive.check_dir_claim(dirlocks, deploy_dir, project_dir, instance_id,
                                    owner_released=owner_released)
    return claim, guards


def _released_plan(
    config: ComplibConfig, root_rev_ids: Sequence[str], rule: ResolutionRule | None,
) -> tuple[dict[str, Any], RegistrySnapshot, PartModel]:
    """规划安装并取回同一版本的注册表与模型；根及展开修订须均已发布。"""
    plan = plan_project_install(config, root_rev_ids, rule=rule)
    # 公开规划只返回证据及结果。重新取构造 MANIFEST 所需的模型与
    # 注册表时，确保它们与规划来自同一版本。
    reg, model = registry.load_part_model(config, require_state=True)
    if _install_evidence(reg, model) != plan["evidence"]:
        raise store_tx.ConflictError("规划后的主数据已改变")
    for rev_id in plan["root_rev_ids"]:
        if model.revisions[rev_id].state != "released":
            raise RevisionStateError(f"根修订尚未发布：{rev_id}")
    for row in plan["rows"]:
        if row.rev_id is not None and model.revisions[row.rev_id].state != "released":
            raise RevisionStateError(f"展开修订尚未发布：{row.rev_id}")
    return plan, reg, model


def _contract_lib(plan: Mapping[str, Any]) -> list[str]:
    """写入 CONTRACT.json 顶层 lib 的列表（展开顺序）。"""
    return list(plan["installed_part_ids"])


def _build_lib_content(
    config: ComplibConfig, plan: Mapping[str, Any], reg: RegistrySnapshot, model: PartModel,
    old_manifest: Mapping[str, Any] | None,
) -> tuple[dict[str, bytes], bytes]:
    """读交付子件字节，返回 _lib 文件（相对路径）与 MANIFEST.json 字节。"""
    artifacts = {}
    new_lib: dict[str, bytes] = {}
    for pid in plan["delivered_part_ids"]:
        files = registry.read_block_files(config, pid, reg).artifact_files
        artifacts[pid] = files
        for cat_path, data in files.items():
            rel = project_lib_path(cat_path)
            if rel.startswith(MANIFEST_NAME + "/"):
                raise ManifestBuildError(f"路径与保留文件 {MANIFEST_NAME} 冲突：{rel}")
            if rel in new_lib and new_lib[rel] != data:
                raise ManifestBuildError(f"路径 {rel} 被多个零件以不同字节占用")
            new_lib[rel] = data

    old_added = {
        pid: part["added_rev"]
        for pid, part in (old_manifest or {}).get("parts", {}).items()
    }
    assert reg.state is not None
    manifest = build_manifest_data(
        plan["delivered_part_ids"], reg, new_lib,
        added_rev_map=old_added, default_added_rev=reg.state.rev,
        artifact_files_by_part=artifacts,
        assembled_roots=make_assembled_roots(model, _manifest_root_plans(plan, reg, model)),
    )
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
                      + "\n").encode("utf-8")
    return new_lib, manifest_bytes


@dataclass(frozen=True)
class StagedAssembly:
    """只读暂存装配结果。

    lib_files 键为相对 _lib 根的 POSIX 路径（不含 MANIFEST.json）；contract_lib 与
    assemble_project 写入 CONTRACT.lib 的 name@version 元素和顺序相同；resolved_revisions 以 rev_id 为键（含蓝图根及交付依赖件），
    resolved_entries 以 name@version 为键（无代码根没有条目）。
    """

    lib_files: Mapping[str, bytes]
    manifest_bytes: bytes
    contract_lib: tuple[str, ...]
    resolved_revisions: Mapping[str, PartRevision]
    resolved_entries: Mapping[str, BlockEntry]
    standard_parts: tuple[dict[str, Any], ...]


def stage_assembly_files(
    config: ComplibConfig, root_rev_ids: Sequence[str], *, rule: ResolutionRule | None = None,
    previous_manifest: bytes | None = None,
) -> StagedAssembly:
    """只读计算装配内容，本函数不写项目、组件库与归档目录。

    读取经 store_tx.read_consistent：遇到先前遗留的未完成事务会照常前滚。
    previous_manifest 为项目现有 MANIFEST.json 原始字节（None 表示全新项目），继承规则
    同 assemble_project。主数据读取期间连续 8 轮改变时抛 store_tx.ConflictError。
    """
    for attempt in range(8):
        try:
            plan, reg, model = _released_plan(config, root_rev_ids, rule)
            break
        except store_tx.ConflictError:
            if attempt == 7:
                raise
    new_lib, manifest_bytes = _build_lib_content(
        config, plan, reg, model, _parse_manifest(previous_manifest)[0])
    delivered = plan["delivered_part_ids"]
    rev_ids = dict.fromkeys((*plan["selected_revisions"], *(model.aliases[p] for p in delivered)))
    return StagedAssembly(
        lib_files=new_lib,
        manifest_bytes=manifest_bytes,
        contract_lib=tuple(_contract_lib(plan)),
        resolved_revisions={rev_id: model.revisions[rev_id] for rev_id in rev_ids},
        resolved_entries={pid: reg.by_part[pid] for pid in delivered},
        standard_parts=tuple(
            {"part_id": pid, "rev_id": model.aliases[pid], "files": part["files"]}
            for pid, part in json.loads(manifest_bytes)["parts"].items()
        ),
    )


def _resolve_target(
    project_dir: Path, instance_id: str | None,
) -> tuple[Path, Path, Path, str | None]:
    """返回 (项目目录, 部署目录, 声明 CONTRACT 路径, 声明指纹)。"""
    project_dir = Path(os.path.abspath(project_dir))
    archive.validate_instance_id(instance_id)
    if instance_id is None:
        return project_dir, project_dir, project_dir / CONTRACT_NAME, None
    project_dir = project_dir.resolve()
    fingerprint = declaration_fingerprint(project_dir)
    instances = load_project_instances(project_dir)
    instance = next((item for item in instances if item.instance_id == instance_id), None)
    if instance is None:
        raise ProjectLoadError(f"未声明实例：{instance_id}")
    if declaration_fingerprint(project_dir) != fingerprint:
        raise ProjectLoadError("项目实例声明已改变")
    return project_dir, instance.deploy_dir, project_dir / CONTRACT_NAME, fingerprint


def _master_guards(evidence: Mapping[str, Any]) -> list[tuple[Path, str]]:
    guards = [
        (evidence["catalog_path"], evidence["catalog_sha"]),
        (evidence["state_path"], evidence["state_sha"]),
    ]
    if evidence["persisted"]:
        guards.append((evidence["parts_path"], evidence["parts_doc_sha"]))
    return guards


@dataclass(frozen=True)
class _TargetSnapshot:
    snap: Mapping[Path, bytes | None]
    archive_files: Mapping[Path, bytes | None]
    asm: ProjectAssembly
    token_path: Path
    token_bytes: bytes | None
    seq: int
    claim: str | None
    declaration_guards: dict[Path, str | None]


def _read_target(
    config: ComplibConfig, project_dir: Path, deploy_dir: Path, parent_contract: Path,
    instance_id: str | None, fingerprint: str | None,
    master_guards: Sequence[tuple[Path, str]],
) -> _TargetSnapshot:
    """一致读取项目、主数据、令牌与归档目录，并核对令牌、声明与目录归属。"""
    if fingerprint is not None and declaration_fingerprint(project_dir) != fingerprint:
        raise ProjectLoadError("项目实例声明已改变")
    if not deploy_dir.is_dir():
        raise ProjectLoadError(f"项目目录不存在：{deploy_dir}")
    pkg_lib_dir = _locate_package(deploy_dir)
    token_path = archive.lock_file_path(config, project_dir, instance_id=instance_id)
    declaration_paths = [parent_contract] if instance_id is not None else []
    snapshot_paths = [deploy_dir / CONTRACT_NAME, pkg_lib_dir / MANIFEST_NAME,
                      *(path for path, _sha in master_guards), token_path, *declaration_paths]
    snap = read_consistent(snapshot_paths, lib_trees=[pkg_lib_dir],
                           data_trees=[config.archives_dir])
    archive_files = {path: data for path, data in snap.items()
                     if config.archives_dir in path.parents}
    if instance_id is not None:
        # 先发现可能需要释放证据的所有者，再将其 CONTRACT 和归属记录
        # 放进同一次一致快照。若期间出现新的所有者，下一轮重新发现。
        owner_paths: set[Path] = set()

        def discover_owner(owner: Path, _owner_instance: str) -> bool:
            owner_paths.add(owner / CONTRACT_NAME)
            return True

        archive.check_dir_claim(_dirlock_files(archive_files), deploy_dir, project_dir,
                                instance_id, owner_released=discover_owner)
        missing_paths = owner_paths - snap.keys()
        if missing_paths:
            snap = read_consistent([*snapshot_paths, *sorted(missing_paths)],
                                   lib_trees=[pkg_lib_dir],
                                   data_trees=[config.archives_dir])
            archive_files = {path: data for path, data in snap.items()
                             if config.archives_dir in path.parents}
    token_bytes = snap.get(token_path)
    # 在读取阶段校验令牌及全部归档，持久数据损坏直接上抛。
    seq = archive.next_project_seq(token_bytes, token_path, archive_files, project_dir,
                                   instance_id=instance_id)
    token_state = archive.lock_status(token_bytes, token_path)
    if token_state != "free":
        raise archive.ProjectBusyError(
            f"项目 {project_dir} 令牌状态为 {token_state}，拒绝装配")
    for path, sha in master_guards:
        data = snap.get(path)
        if (canonical_sha256(data) if data is not None else None) != sha:
            raise store_tx.ConflictError(f"读取项目期间主数据已改变：{path}")
    declaration_guards = {}
    claim = None
    if instance_id is None:
        contract_data = snap.get(parent_contract)
        if contract_data is not None:
            contract, _ = _parse_contract(contract_data)
            if contract.get("instances", []):
                raise ProjectLoadError("父项目必须指定 instance_id")
    else:
        parent_data = snap.get(parent_contract)
        if parent_data is None:
            raise ProjectLoadError("项目实例声明已改变")
        parent_doc, _ = _parse_contract(parent_data, require_lib=False)
        if _declaration_fingerprint(project_dir, parent_doc) != fingerprint:
            raise ProjectLoadError("项目实例声明已改变")
        claim, declaration_guards = _instance_claim_guards(
            config, project_dir, deploy_dir, instance_id, archive_files, snap)
        declaration_guards[parent_contract] = canonical_sha256(parent_data)
    asm = _assembly_from_snapshot(deploy_dir, pkg_lib_dir, snap)
    assert asm.pkg_lib_dir is not None
    return _TargetSnapshot(snap, archive_files, asm, token_path, token_bytes, seq, claim,
                           declaration_guards)


def _archive_batch(
    config: ComplibConfig, target: _TargetSnapshot, *, project_dir: Path, deploy_dir: Path,
    instance_id: str | None, target_asm: ProjectAssembly, reg: RegistrySnapshot,
    model: PartModel, master_guards: Sequence[tuple[Path, str]],
    project_batch: Sequence[tuple[Path, str | None, bytes | None]],
) -> tuple[list, list, str, bool]:
    """在项目批次后追加归档、归属与令牌记录；返回 (batch, guards, archive_id, 是否复用归档)。"""
    snap, archive_files, asm = target.snap, target.archive_files, target.asm
    token_path, token_bytes, seq = target.token_path, target.token_bytes, target.seq
    claim, declaration_guards = target.claim, target.declaration_guards
    batch = list(project_batch)
    roots_trusted = verify_assembled_roots(
        model, reg, target_asm.manifest, target_asm.disk_file_shas) == []
    manifest_sha = canonical_sha256(target_asm.manifest_bytes)
    source_id = "assemble:" + manifest_sha[:12]
    archive_id = archive.make_archive_id(
        archive._archive_base_id("assemble", source_id, project_dir), instance_id)
    arc_path = archive.archive_path(config, archive_id)
    existing = archive_files.get(arc_path)
    # 提交时刻（UTC）：紧邻 commit_strict 取值，每轮重试重新取。
    now = archive.utc_now_iso()
    guards = list(master_guards)
    guards.extend(declaration_guards.items())
    if instance_id is not None:
        index_path = config.archives_dir / "DIRLOCK-INDEX.json"
        index_bytes = archive_files.get(index_path)
        index_seq = 0
        if index_bytes is not None:
            index_doc = archive._json_object(index_bytes, index_path)
            index_seq = index_doc.get("seq")
            if type(index_seq) is not int or index_seq < 0:
                raise archive.ArchiveFormatError(f"{index_path}：seq 须为非负整数")
    if instance_id is not None and (existing is None or claim != "owned"):
        dirlock_path = archive.dir_lock_path(config, deploy_dir)
        dirlock_bytes = archive_files.get(dirlock_path)
        dirlock = archive.build_dirlock_record(
            deploy_dir=deploy_dir, project_dir=project_dir, instance_id=instance_id,
            acquired_at=now)
        batch.append((dirlock_path,
                      canonical_sha256(dirlock_bytes) if dirlock_bytes is not None else None,
                      archive.dump_archive(dirlock)))
        batch.append((index_path, declaration_guards[index_path],
                      archive.dump_archive({"seq": index_seq + 1})))
    if existing is not None:
        _check_existing_assemble_archive(
            existing, arc_path, archive_id=archive_id, source_id=source_id,
            project_dir=project_dir, manifest_sha=manifest_sha,
        )
        # 重放：复用既有归档，只核对其字节在提交时未变。
        guards.append((arc_path, canonical_sha256(existing)))
        record = archive.parse_archive(existing, arc_path)
        if instance_id is not None:
            if record.get("deploy_dir") != str(deploy_dir):
                raise archive.ArchiveIntegrityError(f"既有归档 {arc_path} 的部署目录不符")
            _, max_eff = archive.scan_project_archives(
                archive_files, project_dir, instance_id=instance_id)
            archive.check_clock_floor(now, [max_eff])
        # next_project_seq - 1 即 archive_seq_floor，旧归档缺序号按 0 处理。
        seq = max(seq - 1, record.get("project_seq", 0))
    else:
        _, max_eff = archive.scan_project_archives(archive_files, project_dir, instance_id=instance_id)
        archive.check_clock_floor(now, [max_eff])
        record = archive.build_archive_record(
            archive_id=archive_id, source_type="assemble", source_id=source_id,
            source_order=0, recorded_at=now, effective_from=now, outcome="assembled",
            project_dir=project_dir, asm=target_asm, reg=reg, model=model,
            roots_trusted=roots_trusted, project_seq=seq, instance_id=instance_id,
            deploy_dir=deploy_dir if instance_id is not None else None,
        )
        batch.append((arc_path, None, archive.dump_archive(record)))
    token = archive.build_lock_record(
        project_dir=project_dir, owner="assemble", acquired_at=now,
        intent_ref=archive_id,
        old_fingerprint=archive.compute_project_fingerprint(
            asm.disk_file_shas, asm.manifest_bytes, asm.contract_bytes),
        state="released", archive_seq=seq, instance_id=instance_id,
    )
    token_sha = canonical_sha256(token_bytes) if token_bytes is not None else None
    if (instance_id is not None and existing is not None and claim == "owned"
            and token_bytes is not None
            and all(json.loads(token_bytes).get(key) == token[key] for key in (
                "project_dir", "instance_id", "owner", "intent_ref", "state", "archive_seq"))
            and all(snap.get(path) == data for path, _, data in batch)):
        # 完全相同的实例重放只核对旧证据。
        guards.extend((path, old_sha) for path, old_sha, _ in batch)
        guards.append((token_path, token_sha))
        batch = []
    else:
        batch.append((token_path, token_sha, archive.dump_lock(token)))
    return batch, guards, archive_id, existing is not None


def assemble_project(
    config: ComplibConfig, project_dir: Path, root_rev_ids: Sequence[str], *,
    rule: ResolutionRule | None = None, instance_id: str | None = None,
) -> dict[str, Any]:
    """规划、构造全部目标字节，严格核对旧证据后原子装配。

    每轮一致读取项目、主数据与项目令牌；令牌 held/needs_manual 时拒绝（零写入）。
    项目文件、assemble 归档与 state='released' 的令牌记录在同一次 commit_strict 中写入，
    不持久占锁：令牌 sha 变化使并发 apply 的获取（带旧 sha）冲突。
    """
    project_dir, deploy_dir, parent_contract, fingerprint = _resolve_target(project_dir, instance_id)
    for attempt in range(8):
        try:
            plan, reg, model = _released_plan(config, root_rev_ids, rule)
            master_guards = _master_guards(plan["evidence"])
            target = _read_target(config, project_dir, deploy_dir, parent_contract,
                                  instance_id, fingerprint, master_guards)
            asm = target.asm
            new_lib, manifest_bytes = _build_lib_content(config, plan, reg, model, asm.manifest)
            contract_bytes = rewrite_contract_lib(asm.contract_bytes, _contract_lib(plan))

            lib_paths = set(new_lib) | set(asm.lib_files)
            for rel in lib_paths:
                segments = rel.split("/")
                if any("/".join(segments[:i]) in lib_paths for i in range(1, len(segments))):
                    raise ManifestBuildError(f"旧文件与新文件路径前缀冲突：{rel}")
            batch = [
                (asm.pkg_lib_dir / rel, asm.disk_file_shas.get(rel), new_lib.get(rel))
                for rel in sorted(lib_paths)
            ]
            batch.extend([
                (asm.pkg_lib_dir / MANIFEST_NAME,
                 canonical_sha256(asm.manifest_bytes) if asm.manifest_bytes is not None else None,
                 manifest_bytes),
                (asm.project_dir / CONTRACT_NAME, canonical_sha256(asm.contract_bytes), contract_bytes),
            ])

            # 冻结目标态：项目文件集合（运行产物已排除）与内存中的目标 ProjectAssembly。
            target_shas = {rel: canonical_sha256(data) for rel, data in new_lib.items()}
            target_manifest = json.loads(manifest_bytes.decode("utf-8"))
            target_asm = ProjectAssembly(
                project_dir=asm.project_dir,
                pkg_lib_dir=asm.pkg_lib_dir,
                design_bom=tuple(_parse_contract(contract_bytes)[1]),
                manifest=target_manifest,
                manifest_error=None,
                disk_file_shas=target_shas,
                contract_bytes=contract_bytes,
                manifest_bytes=manifest_bytes,
                lib_files=dict(new_lib),
            )

            # 提交前再核对：批次落盘后的项目文件集合必须等于冻结的 target 集合。
            after = set(asm.lib_files)
            for rel in lib_paths:
                if new_lib.get(rel) is None:
                    after.discard(rel)
                else:
                    after.add(rel)
            if after != set(target_shas):
                raise ManifestBuildError(
                    f"装配批次与冻结目标文件集合不符：{sorted(after ^ set(target_shas))}")
            batch, guards, archive_id, reused = _archive_batch(
                config, target, project_dir=project_dir, deploy_dir=deploy_dir,
                instance_id=instance_id, target_asm=target_asm, reg=reg, model=model,
                master_guards=master_guards, project_batch=batch)
            # commit_strict 禁止同一路径同时出现在 batch 和 guards；
            # batch 的旧 sha 已在同一锁内核对，包括 INDEX 与改写的 DIRLOCK。
            batch_paths = {path for path, _, _ in batch}
            guards = [(path, sha) for path, sha in dict(guards).items()
                      if path not in batch_paths]
            if fingerprint is not None and declaration_fingerprint(project_dir) != fingerprint:
                raise ProjectLoadError("项目实例声明已改变")
            try:
                config.archives_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StoreIOError(f"无法创建归档目录 {config.archives_dir}：{exc}") from exc
            # 同一次严格提交在持锁后核对父 CONTRACT 的旧 sha。
            store_tx.commit_strict(batch, guards=guards)
        except store_tx.ConflictError:
            if fingerprint is not None and declaration_fingerprint(project_dir) != fingerprint:
                raise ProjectLoadError("项目实例声明已改变")
            if attempt == 7:
                raise
            continue
        return {
            "project_dir": asm.project_dir,
            "installed_part_ids": plan["installed_part_ids"],
            "delivered_part_ids": plan["delivered_part_ids"],
            "selected_revisions": plan["selected_revisions"],
            "target_dirs": plan["target_dirs"],
            "committed": True,
            "archive_id": archive_id,
            "archive_reused": reused,
        }


def _check_tx_id(tx_id: Any) -> None:
    if not isinstance(tx_id, str) or not tx_id:
        raise archive.ArchiveInputError("tx_id 必须为非空字符串")
    archive._utf8(tx_id)


def _txref_path(config: ComplibConfig, project: str, instance_id: str | None, tx_id: str) -> Path:
    key = json.dumps([project, instance_id, tx_id], ensure_ascii=False, separators=(",", ":"))
    return config.archives_dir / f"TXREF-{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


def find_assembly_archive(
    config: ComplibConfig, project_dir: Path, tx_id: str, *, instance_id: str | None = None,
) -> str | None:
    """按 tx_id 查装配归档；None 表示确认未记录，读取或校验失败一律抛错。"""
    _check_tx_id(tx_id)
    archive.validate_instance_id(instance_id)
    project = archive._project_dir(Path(os.path.abspath(project_dir)))
    snap = read_consistent([], data_trees=[config.archives_dir])
    path = _txref_path(config, project, instance_id, tx_id)
    data = snap.get(path)
    if data is None:
        return None
    ref = archive._json_object(data, path)
    expected = {"project_dir": project, "instance_id": instance_id, "tx_id": tx_id}
    if (set(ref) != {*expected, "archive_id"}
            or any(ref[key] != value for key, value in expected.items())):
        raise archive.ArchiveFormatError(f"{path}：TXREF 结构或身份非法")
    try:
        arc_path = archive.archive_path(config, ref["archive_id"])
    except archive.ArchiveInputError as exc:
        raise archive.ArchiveFormatError(f"{path}：archive_id 非法（{exc}）") from exc
    arc = snap.get(arc_path)
    if arc is None:
        raise archive.ArchiveFormatError(f"{path}：所指归档不存在：{arc_path}")
    record = archive.parse_archive(arc, arc_path)
    if (record["archive_id"], record["project_dir"], record.get("instance_id")) != (
            ref["archive_id"], project, instance_id):
        raise archive.ArchiveFormatError(f"{path}：所指归档身份不符：{arc_path}")
    return ref["archive_id"]


def record_assembly_archive(
    config: ComplibConfig, project_dir: Path, root_rev_ids: Sequence[str], *,
    instance_id: str | None = None, tx_id: str | None = None,
) -> dict[str, Any]:
    """项目文件已发布后，按磁盘现状写装配归档与项目令牌，不改项目目录。

    同一 (project_dir, instance_id, tx_id) 已记录时零写入返回原归档。归档内容只取自
    项目现有 MANIFEST/CONTRACT，不按 root_rev_ids 重新选版。
    """
    if tx_id is not None:
        _check_tx_id(tx_id)
    archive.validate_instance_id(instance_id)
    project = archive._project_dir(Path(os.path.abspath(project_dir)))

    def result(archive_id: str) -> dict[str, Any]:
        return {"project_dir": Path(project), "instance_id": instance_id,
                "archive_id": archive_id, "committed": True}

    def recorded() -> str | None:
        if tx_id is None:
            return None
        return find_assembly_archive(config, project_dir, tx_id, instance_id=instance_id)

    for attempt in range(8):
        found = recorded()
        if found is not None:
            return result(found)
        fingerprint = None
        try:
            target_dir, deploy_dir, parent_contract, fingerprint = _resolve_target(
                project_dir, instance_id)
            reg, model = registry.load_part_model(config, require_state=True)
            master_guards = _master_guards(_install_evidence(reg, model))
            target = _read_target(config, target_dir, deploy_dir, parent_contract,
                                  instance_id, fingerprint, master_guards)
            asm = target.asm
            if asm.manifest is None:
                raise ProjectLoadError(asm.manifest_error or "项目缺少 MANIFEST.json")
            batch, guards, archive_id, _ = _archive_batch(
                config, target, project_dir=target_dir, deploy_dir=deploy_dir,
                instance_id=instance_id, target_asm=asm, reg=reg, model=model,
                master_guards=master_guards, project_batch=[])
            if tx_id is not None:
                # batch 项的旧 sha 为 None，即提交时要求该 TXREF 尚不存在。
                batch.append((_txref_path(config, project, instance_id, tx_id), None,
                              archive.dump_archive({
                                  "project_dir": project, "instance_id": instance_id,
                                  "tx_id": tx_id, "archive_id": archive_id})))
            # 项目文件只核对不写：归档期间被改则重读。
            guards.extend((asm.pkg_lib_dir / rel, sha) for rel, sha in asm.disk_file_shas.items())
            guards.append((asm.pkg_lib_dir / MANIFEST_NAME, canonical_sha256(asm.manifest_bytes)))
            guards.append((asm.project_dir / CONTRACT_NAME, canonical_sha256(asm.contract_bytes)))
            batch_paths = {path for path, _, _ in batch}
            guards = [(path, sha) for path, sha in dict(guards).items() if path not in batch_paths]
            try:
                config.archives_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StoreIOError(f"无法创建归档目录 {config.archives_dir}：{exc}") from exc
            store_tx.commit_strict(batch, guards=guards)
        except store_tx.ConflictError:
            if fingerprint is not None and declaration_fingerprint(target_dir) != fingerprint:
                raise ProjectLoadError("项目实例声明已改变")
            if attempt < 7:
                continue
            found = recorded()
            if found is not None:
                return result(found)
            raise
        return result(archive_id)


def _check_existing_assemble_archive(
    data: bytes, path: Path, *, archive_id: str, source_id: str, project_dir: Path,
    manifest_sha: str,
) -> None:
    """重放时校验既有归档与目标态的身份/摘要一致；不符抛 ArchiveIntegrityError。"""
    expected = {
        "archive_id": archive_id,
        "source_type": "assemble",
        "source_id": source_id,
        "project_dir": str(Path(project_dir).resolve()),
        "manifest_sha": manifest_sha,
        "outcome": "assembled",
    }
    try:
        record = archive.parse_archive(data, path)
    except archive.ArchiveFormatError as exc:
        # 结构可读、只是身份与目标态不符（parse_archive 也会因 archive_id 与内容不符而拒绝）
        # 归为完整性冲突；真正无法解析的文件仍按格式损坏（退出码 2）上抛。
        try:
            obj = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise exc from None
        if isinstance(obj, dict) and any(
            key in obj and obj[key] != value for key, value in expected.items()
        ):
            raise archive.ArchiveIntegrityError(
                f"既有归档 {path} 与目标态身份不符：{exc}") from exc
        raise
    mismatched = sorted(key for key, value in expected.items() if record.get(key) != value)
    if mismatched:
        raise archive.ArchiveIntegrityError(
            f"既有归档 {path} 与目标态不符：{', '.join(mismatched)}")


def _matches(part_id: str, target: str) -> bool:
    if "@" in target:
        return part_id == target
    return part_id.rsplit("@", 1)[0] == target


def _check_project(project_dir: Path, target: str) -> tuple[list[WhereUsedHit], str | None]:
    """返回 (命中, 不可读原因)；原因非 None 时项目不可信。"""
    try:
        asm = load_project_assembly(project_dir)
    except (ComplibError, OSError, ValueError) as exc:
        return [], f"{type(exc).__name__}: {exc}"
    if asm.manifest_bytes is None:
        return [], "MANIFEST.json 缺失"
    if asm.manifest is None:
        return [], f"MANIFEST.json 损坏：{asm.manifest_error}"
    parts = asm.manifest["parts"]
    union: dict[str, str] = {}
    for pid, part in parts.items():
        for rel, sha in part["files"].items():
            if is_runtime_artifact_path(rel):
                continue
            if rel in union and union[rel] != sha:
                return [], f"MANIFEST 共享路径 {rel} 在不同零件中 sha256 冲突（{pid}）"
            union[rel] = sha
    disk = asm.disk_file_shas
    extra = sorted(set(disk) - set(union))
    missing = sorted(set(union) - set(disk))
    changed = sorted(r for r in set(union) & set(disk) if union[r] != disk[r])
    problems = []
    if extra:
        problems.append("磁盘多出文件：" + ", ".join(extra))
    if missing:
        problems.append("磁盘缺少文件：" + ", ".join(missing))
    if changed:
        problems.append("文件字节与 MANIFEST 不符：" + ", ".join(changed))
    if problems:
        return [], "；".join(problems)
    hits = [
        WhereUsedHit(project_dir=Path(project_dir), part_id=pid, added_rev=part["added_rev"])
        for pid, part in sorted(parts.items())
        if _matches(pid, target)
    ]
    return hits, None


def where_used(target_part: str, project_roots: Sequence[Path]) -> WhereUsedReport:
    """显式根目录保守反查；任一项目不可读则 trusted=False。"""
    if not isinstance(target_part, str) or target_part == "":
        raise ValueError("target_part 不能为空")
    if isinstance(project_roots, (str, os.PathLike)):
        raise ValueError("project_roots 须为路径序列")
    hits: list[WhereUsedHit] = []
    bad: list[UnreadableProject] = []
    for root in project_roots:
        root = Path(root)
        try:
            h, reason = _check_project(root, target_part)
        except Exception as exc:  # 保守：任何意外都视为不可读
            h, reason = [], f"{type(exc).__name__}: {exc}"
        if reason is not None:
            bad.append(UnreadableProject(project_dir=root, reason=reason))
        else:
            hits.extend(h)
    return WhereUsedReport(trusted=not bad, hits=tuple(hits), unreadable=tuple(bad))


def _path_node(rev_id: str | None, link_id: str | None = None,
               position: str | None = None) -> dict[str, Any]:
    return {"rev_id": rev_id, "link_id": link_id, "position": position}


def _design_path(model: PartModel, path: structure.WhereUsedPath, master_id: str,
                 target_rev_id: str | None, rule: ResolutionRule | None) -> dict[str, Any]:
    steps = path.steps
    last = steps[-1]
    if last.edge_type == "usage_link" and target_rev_id is None:
        root = model.revisions[steps[0].rev_id]
        parent = model.revisions[last.rev_id]
        link = next(link for link in parent.links if link.link_id == last.link_id)
        if last.via_alternate:
            link = replace(link, child_master=master_id, attrs={})
        if rule is not None and rule.mode == "snapshot":
            target_rev_id = root.resolved_snapshot.get("/".join(s.link_id for s in steps))
        else:
            selected = resolve_link_revision(model, link, rule=rule)
            target_rev_id = selected.rev_id if selected is not None else None
    nodes = [_path_node(steps[0].rev_id)]
    for step, child in zip(steps, [s.rev_id for s in steps[1:]] + [target_rev_id]):
        nodes.append(_path_node(child, step.link_id, step.position))
    return {
        "steps": [asdict(step) for step in steps],
        "path": nodes,
        "root_rev_id": steps[0].rev_id,
        "target_rev_id": target_rev_id,
        "edge_type": last.edge_type,
        "edge_types": [step.edge_type for step in steps],
        "alternate_candidate": any(step.via_alternate for step in steps),
    }


def _path_key(path: Sequence[Mapping[str, Any]], edges: Sequence[str]) -> tuple:
    return tuple((node["rev_id"], node["link_id"], node["position"]) for node in path), tuple(edges)


def _project_manifest_problem(asm: ProjectAssembly) -> str | None:
    if asm.manifest_bytes is None:
        return "MANIFEST.json 缺失"
    if asm.manifest is None:
        return f"MANIFEST.json 损坏：{asm.manifest_error}"
    union = {}
    for part in asm.manifest["parts"].values():
        for rel, sha in part["files"].items():
            if is_runtime_artifact_path(rel):
                continue
            if rel in union and union[rel] != sha:
                return f"MANIFEST 共享路径 {rel} 的摘要冲突"
            union[rel] = sha
    if union != asm.disk_file_shas:
        return "MANIFEST 声明文件与磁盘不符"
    return None


def _snapshot_installed_paths(model: PartModel, reg: RegistrySnapshot,
                              root: Mapping[str, Any]):
    """逐级还原快照路径，另行遍历仅通过 depends 交付的零件。"""
    root_id = root["root_rev_id"]
    snapshots = {(): root_id}
    snapshots.update((_snapshot_path(item), item["rev_id"]) for item in root["snapshot"])
    snapshot_ids = set(snapshots.values())
    blocks = {block.part_id: block for block in reg.catalog.blocks}
    for trail, revision_id in snapshots.items():
        nodes = [_path_node(root_id)]
        for i, (link_id, position) in enumerate(trail, 1):
            nodes.append(_path_node(snapshots[trail[:i]], link_id, position))
        edges = ["usage_link"] * len(trail)
        yield nodes, edges
        pid = model.revisions[revision_id].legacy_part_id
        if pid is None:
            continue
        pending = [(pid, nodes, edges, frozenset((pid,)))]
        while pending:
            current, path, edge_types, visited = pending.pop()
            for i, dep in enumerate(blocks[current].depends, 1):
                if dep in visited:
                    continue
                dep_id = model.aliases[dep]
                child_path = [*path, _path_node(dep_id, f"DEP:{i}", "")]
                child_edges = [*edge_types, "depends"]
                if dep_id not in snapshot_ids:
                    yield child_path, child_edges
                pending.append((dep, child_path, child_edges, visited | {dep}))


def _hit_matches_target(hit: Mapping[str, Any], model: PartModel, target_rev_id: str) -> bool:
    rev_id = hit.get("installed_rev_id")
    if rev_id is None:
        rev_id = describe_part(model, hit.get("installed_part_id"))["rev_id"]
    return rev_id == target_rev_id


def _project_blueprint(
    asm: ProjectAssembly, raw: bytes | None, model: PartModel,
) -> tuple[str | None, str | None]:
    """只由 CONTRACT 指定蓝图。普通装配根本身不构成蓝图记录。"""
    contract = json.loads(asm.contract_bytes)
    record = (asm.manifest or {}).get("assembled_roots")
    roots = record.get("roots") if isinstance(record, dict) else None
    if not isinstance(roots, list):
        roots = []
    root_ids = {
        r["root_rev_id"] for r in roots
        if isinstance(r, dict) and isinstance(r.get("root_rev_id"), str)
    }
    if "blueprint" not in contract and raw is None and not any(
        rid in model.revisions and _is_blueprint_root(model.revisions[rid]) for rid in root_ids
    ):
        return None, None
    declaration = contract.get("blueprint")
    rev_id = declaration.get("blueprint_rev_id") if isinstance(declaration, dict) else None
    try:
        document = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        document = None
    if (not isinstance(rev_id, str) or rev_id not in root_ids
            or not isinstance(document, dict) or document.get("blueprint_rev_id") != rev_id):
        return None, "蓝图记录不一致"
    return rev_id, None


def where_used_full(
    config: ComplibConfig, id_kind: str, ident: str, project_roots: Sequence[Path],
    *, rule: ResolutionRule | None = None, target_rev_id: str | None = None,
) -> dict[str, Any]:
    """同时反查库内设计路径、项目实装证据及未覆盖的设计路径。"""
    if id_kind not in ("master", "revision"):
        raise ValueError("id_kind 必须为 master 或 revision")
    reg, model = registry.load_part_model(config, require_state=True)
    part_ids = legacy_part_ids(model, id_kind, ident)
    master_id = model.revisions[ident].master_id if id_kind == "revision" else ident
    if target_rev_id is not None:
        part_ids = legacy_part_ids(model, "revision", target_rev_id)
        if model.revisions[target_rev_id].master_id != master_id:
            raise PartNotFoundError(f"修订不属于被查 Master：{target_rev_id!r}")
    elif id_kind == "revision":
        target_rev_id = ident
    if rule is not None:
        if not isinstance(rule, ResolutionRule):
            raise PartInputError("rule 必须是 ResolutionRule 或 None")
        validate_resolution_rule(rule, model)
        if rule.as_of is not None:
            if not isinstance(rule.as_of, str):
                raise PartInputError("as_of 必须为字符串或 None")
            try:
                rule.as_of.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise PartInputError("as_of 无法编码为 UTF-8") from exc

    design_paths = [
        _design_path(model, path, master_id, target_rev_id, rule)
        for path in structure.where_used_paths(model, master_id, rule=rule, target_rev_id=target_rev_id)
    ]
    for pid in part_ids:
        design_paths.extend(
            _design_path(model, path, master_id, model.aliases[pid], rule)
            for path in structure.depends_where_used_paths(model, pid, reg.catalog.blocks)
        )
    design_keys = {_path_key(p["path"], p["edge_types"]) for p in design_paths
                   if not p["alternate_candidate"]}
    # A legacy project can establish code-part membership, including descendants
    # of a pure assembly, but cannot establish its assembly root or link path.
    pure_targets = [revision for revision in model.revisions.values()
                    if revision.master_id == master_id and not revision.has_code
                    and (target_rev_id is None or revision.rev_id == target_rev_id)]
    blueprint_target = any(_is_blueprint_root(revision) for revision in pure_targets)
    pure_descendants: dict[str, set[str]] = {}
    actual, potential, unreadable = [], [], []
    for project in dict.fromkeys(Path(p) for p in project_roots):
        project_dir = str(project)
        try:
            blueprint_id = reason = None
            if pure_targets:
                asm, raw = _read_project(project, with_blueprint=True)
                blueprint_id, reason = _project_blueprint(asm, raw, model)
            else:
                asm = load_project_assembly(project)
            reason = reason or _project_manifest_problem(asm)
            if reason is None and "assembled_roots" in asm.manifest:
                reason = "；".join(verify_assembled_roots(model, reg, asm.manifest, asm.disk_file_shas))
        except (ComplibError, OSError, ValueError, RecursionError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
        if reason:
            unreadable.append({"project_dir": project_dir, "reason": reason})
            continue

        manifest = asm.manifest
        parts = manifest["parts"]
        recorded = "assembled_roots" in manifest
        installed = {model.aliases[pid] for pid in parts if pid in model.aliases}
        if recorded:
            paths = []
            for root in manifest["assembled_roots"]["roots"]:
                paths.extend(_snapshot_installed_paths(model, reg, root))
        else:
            paths = [([_path_node(rev_id)], []) for rev_id in sorted(installed)]
        covered = set()
        for path, edge_types in paths:
            rev_id = path[-1]["rev_id"]
            revision = model.revisions[rev_id]
            installed.add(rev_id)
            if revision.master_id != master_id:
                continue
            if blueprint_target and blueprint_id is not None and (rev_id != blueprint_id or edge_types):
                continue
            key = _path_key(path, edge_types)
            pid = revision.legacy_part_id
            hit = {
                "project_dir": project_dir, "root_rev_id": path[0]["rev_id"] if recorded else None,
                "installed_rev_id": rev_id, "installed_part_id": pid,
                "added_rev": parts[pid]["added_rev"] if pid in parts else None,
                "path": path, "edge_types": edge_types,
                "evidence": "assembled_roots" if recorded else "manifest",
                "drift": key not in design_keys,
            }
            if target_rev_id is not None and not _hit_matches_target(hit, model, target_rev_id):
                continue
            covered.add(key)
            # A depends-only design path can be contained in a mixed installed path.
            for i in range(1, len(path)):
                if edge_types[i:] and all(edge == "depends" for edge in edge_types[i:]):
                    covered.add(_path_key([_path_node(path[i]["rev_id"]), *path[i+1:]], edge_types[i:]))
            actual.append(hit)

        candidates = list(design_paths)
        if not recorded and pure_targets:
            if not pure_descendants:
                for revision in pure_targets:
                    pure_descendants[revision.rev_id] = {
                        row.master_id for row in structure.expand_structure(
                            model, revision.rev_id, rule=rule)
                        if row.level > 0
                    }
            represented = {p["target_rev_id"] for p in design_paths}
            candidates.extend({
                "path": [_path_node(revision.rev_id)], "edge_types": [],
                "root_rev_id": revision.rev_id,
            } for revision in pure_targets if revision.rev_id not in represented)

        for design in candidates:
            path = design["path"]
            path_masters = {model.revisions[n["rev_id"]].master_id for n in path
                            if n["rev_id"] is not None}
            path_masters.add(master_id)
            if not recorded:
                path_masters.update(pure_descendants.get(path[-1]["rev_id"], ()))
            associated = sorted(r for r in installed if model.revisions[r].master_id in path_masters)
            if not associated or _path_key(path, design["edge_types"]) in covered:
                continue
            potential.append({
                "project_dir": project_dir, "root_rev_id": design["root_rev_id"] if recorded else None,
                "path": path, "reason": "installed_other_revision" if recorded else "evidence_unknown",
                "installed_rev_ids": associated,
                "evidence": "assembled_roots" if recorded else "unknown",
            })

    return {
        "target": {"id_kind": id_kind, "ident": ident, "master_id": master_id, "rev_id": target_rev_id},
        "rule": {"mode": rule.mode, "as_of": rule.as_of, "baseline_seq": rule.baseline_seq} if rule else None,
        "trusted": not unreadable, "design_paths": design_paths, "actual_projects": actual,
        "potential_projects": potential, "unreadable": unreadable,
    }


def _report_json(report: WhereUsedReport) -> dict[str, Any]:
    return {
        "trusted": report.trusted,
        "hits": [
            {"project_dir": str(h.project_dir), "part_id": h.part_id, "added_rev": h.added_rev}
            for h in report.hits
        ],
        "unreadable": [
            {"project_dir": str(u.project_dir), "reason": u.reason} for u in report.unreadable
        ],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # 参数错误统一退出码 2
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m complib_mgr.assembly")
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--complib", type=Path, default=None)
        p.add_argument("--state", type=Path, default=None)
        p.add_argument("--catalog", type=Path, default=None)

    b = sub.add_parser("backfill")
    common(b)
    b.add_argument("--project", type=Path, required=True)
    w = sub.add_parser("where-used")
    common(w)
    w.add_argument("--part", required=True)
    w.add_argument("--roots", type=Path, nargs="+", required=True)
    full = sub.add_parser("where-used-full")
    common(full)
    full.add_argument("--id-kind", choices=("master", "revision"), required=True)
    full.add_argument("--ident", required=True)
    full.add_argument("--roots", type=Path, nargs="+", required=True)
    full.add_argument("--rule", choices=("latest_released", "as_of", "snapshot"))
    full.add_argument("--as-of")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (None, 0) else 2
    try:
        kwargs: dict[str, Any] = {}
        if args.complib is not None:
            kwargs["complib_dir"] = args.complib
        if args.state is not None:
            kwargs["state_path"] = args.state
        if args.catalog is not None:
            kwargs["catalog_path"] = args.catalog
        if args.cmd == "where-used-full":
            if args.as_of is not None and args.rule != "as_of":
                print("错误：--as-of 仅可与 --rule as_of 同用", file=sys.stderr)
                return 2
            rule = ResolutionRule(args.rule, as_of=args.as_of) if args.rule else None
            report = where_used_full(ComplibConfig(**kwargs), args.id_kind, args.ident,
                                     args.roots, rule=rule)
            print(json.dumps(report, ensure_ascii=True, indent=2))
            return 0
        reg = load_registry(ComplibConfig(**kwargs))
        if args.cmd == "backfill":
            print(str(backfill_manifest(args.project, reg)))
            return 0
        if not args.part:
            print("错误：--part 不能为空", file=sys.stderr)
            return 2
        report = where_used(args.part, args.roots)
        print(json.dumps(_report_json(report), ensure_ascii=False, indent=2))
        return 0
    except ComplibError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(f"错误：IO 失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
