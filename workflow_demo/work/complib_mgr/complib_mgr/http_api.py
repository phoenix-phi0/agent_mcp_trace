"""本机 HTTP/JSON 接口层（/api）。

只监听 127.0.0.1，无登录、无 CORS、不缓存（每个请求现读主数据）。
本模块不直接读写任何持久文件，只调用 registry、search 等公开函数。

原有路由错误顺序（多个错误同时成立时按此先后）：
  1 路径参数指向的记录不存在 -> 404
  2 参数/请求体格式、空串、UTF-8 编码问题 -> 400
  3 单个 project 参数目录不存在 -> 404
  4 业务冲突 -> 409
  5 系统错误 -> 5xx

新模型路由先校验查询参数，再检查 ID 是否存在、业务冲突和系统错误。

统一错误体：{"error": {"code": str, "message": str}}。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import dataclasses
import ipaddress
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

from complib_mgr import assembly, baseline, change, lib_check, partlib, pdm_model, records, registry, search, structure, store_tx
from complib_mgr.archive import (
    ArchiveInputError, ArchiveNotFoundError, ArchiveIntegrityError, ArchiveFormatError,
    DirectoryOwnershipError, ClockRegressionError, ProjectBusyError, list_archives, get_archive, query_as_built, validate_instance_id,
)
from complib_mgr.config import ComplibConfig, ConfigError
from complib_mgr.errors import ComplibError, FatalError
from complib_mgr.models import ECRInput, ECRItemInput, PropagationDecision, canonical_sha256, is_runtime_artifact_path

DEFAULT_PORT = 8765
STATUSES = ("active", "停止新用", "禁用")

_CONFLICT_NAMES = {"ConflictError"}  # 定义于持久层，按类名匹配以免依赖该模块
_CONFLICT_TYPES = (
    change.DuplicatePartError,
    change.ECRStateError,
    change.ReviewRequiredError,
    change.InvalidStateTransitionError,
    baseline.UntrustedProjectBaselineError,
    baseline.BaselineIntegrityError,
    pdm_model.RevisionStateError,
    pdm_model.SnapshotIntegrityError,
    structure.StructureCycleError,
    structure.TargetDirConflictError,
    structure.DeliveryConflictError,
    structure.ReleaseDependencyError,
    ArchiveIntegrityError,
    DirectoryOwnershipError,
    ProjectBusyError,
    ClockRegressionError,
    partlib.ModelNotMigratedError,
)
_NOT_FOUND_TYPES = (
    records.RecordNotFoundError, change.NotFoundError, pdm_model.PartNotFoundError,
    ArchiveNotFoundError,
)


class ApiError(Exception):
    """接口层自身的错误（带状态码与 code）。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def bad_request(message: str) -> ApiError:
    return ApiError(400, "BAD_REQUEST", message)


def not_found(message: str) -> ApiError:
    return ApiError(404, "NOT_FOUND", message)


# ---------------------------------------------------------------- 序列化


def to_jsonable(obj: Any) -> Any:
    """dataclass→dict，Path→str，tuple/set→list，递归。"""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k) if isinstance(k, Path) else k: to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in obj]
    return obj


# ---------------------------------------------------------------- 共用校验助手


def check_utf8(value: Any, what: str = "参数") -> None:
    """递归检查字符串（含 dict 键）可 UTF-8 编码，孤立代理字符 -> 400。"""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise bad_request(f"{what} 含无法 UTF-8 编码的字符") from None
    elif isinstance(value, dict):
        for k, v in value.items():
            check_utf8(k, what)
            check_utf8(v, what)
    elif isinstance(value, (list, tuple)):
        for v in value:
            check_utf8(v, what)


def check_nonblank_path(value: Any, what: str) -> str:
    """路径必须是非空非纯空白字符串且可 UTF-8 编码。"""
    if not isinstance(value, str):
        raise bad_request(f"{what} 必须是字符串")
    check_utf8(value, what)
    if value.strip() == "":
        raise bad_request(f"{what} 不能为空")
    return value


def check_abs_path(value: Any, what: str) -> Path:
    """要求绝对路径，否则 400。"""
    text = check_nonblank_path(value, what)
    if "\x00" in text:
        raise bad_request(f"{what} 含非法字符")
    p = Path(text)
    if not p.is_absolute():
        raise bad_request(f"{what} 必须是绝对路径：{text!r}")
    return p


def parse_bool_param(value: str | None, what: str, default: bool = False) -> bool:
    """布尔查询参数：只认 true/false/1/0（大小写不敏感）。"""
    if value is None:
        return default
    low = value.lower()
    if low in ("true", "1"):
        return True
    if low in ("false", "0"):
        return False
    raise bad_request(f"{what} 只接受 true/false/1/0，实际为 {value!r}")


def read_json_body(required: bool = True, *, review_identity: bool = False,
                   trusted_config: ComplibConfig | None = None) -> dict[str, Any]:
    """读请求体：必须是 JSON 对象。required=False 时允许空体（返回 {}）。"""
    if trusted_config is not None:
        trusted_identity(trusted_config)
    raw = request.get_data()
    if not raw.strip():
        if required:
            raise bad_request("请求体必须是 JSON 对象")
        return {}
    try:
        if trusted_config is not None:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        else:
            data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise bad_request("请求体不是合法 JSON") from None
    if not isinstance(data, dict):
        raise bad_request("请求体必须是 JSON 对象")
    if trusted_config is not None:
        trusted_identity(trusted_config, data)
        check_utf8(data, "请求体")
    elif review_identity:
        # 身份字段由可信头校验处理，非法或不一致的值统一返回 403。
        check_utf8({key: value for key, value in data.items() if key not in _IDENTITY_FIELDS}, "请求体")
    else:
        check_utf8(data, "请求体")
    return data


def read_json_body_optional() -> dict[str, Any]:
    return read_json_body(required=False)


def check_project_dir(value: Any, what: str = "project") -> Path:
    """单个 project 参数：绝对路径（400），再 is_dir（404）。"""
    p = check_abs_path(value, what)
    if not p.is_dir():
        raise not_found(f"{what} 目录不存在：{p}")
    return p


def query_arg(name: str) -> str | None:
    v = request.args.get(name)
    if v is not None:
        check_utf8(v, name)
    return v


def parse_category(value: str | None) -> str | None:
    if value is not None and value not in pdm_model.CATEGORIES:
        raise bad_request("category 必须是零件、零件组或模块")
    return value


def parse_max_depth(value: str | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        try:
            value = int(value)
        except ValueError:
            raise bad_request("max_depth 必须是非负整数") from None
    if type(value) is not int or value < 0:
        raise bad_request("max_depth 必须是非负整数")
    return value


def parse_resolution_rule(*, default_mode: str | None = None) -> pdm_model.ResolutionRule | None:
    mode = query_arg("mode")
    legacy_mode = query_arg("rule")
    if mode is not None and legacy_mode is not None and mode != legacy_mode:
        raise bad_request("mode 与 rule 不一致")
    if mode is None:
        mode = legacy_mode if legacy_mode is not None else default_mode
    as_of = query_arg("as_of")
    baseline_seq = query_arg("baseline_seq")
    if mode not in (None, "latest_released", "snapshot", "as_of", "baseline"):
        raise bad_request("rule 必须是 latest_released、as_of、snapshot 或 baseline")
    if (mode == "as_of") != (as_of is not None):
        raise bad_request("仅 rule=as_of 时必须提供 as_of")
    if (mode == "baseline") != (baseline_seq is not None):
        raise bad_request("仅 rule=baseline 时必须提供 baseline_seq")
    if as_of is not None:
        pdm_model.parse_timestamp(as_of)
    seq = None
    if baseline_seq is not None:
        if not baseline_seq.isascii() or not baseline_seq.isdigit():
            raise bad_request("baseline_seq 必须是正整数")
        try:
            seq = int(baseline_seq)
        except ValueError:
            raise bad_request("baseline_seq 必须是正整数") from None
        if seq <= 0:
            raise bad_request("baseline_seq 必须是正整数")
    if mode is None:
        return None
    return pdm_model.ResolutionRule(mode=mode, as_of=as_of, baseline_seq=seq)


def rule_summary(rule: pdm_model.ResolutionRule | None) -> dict[str, Any] | None:
    if rule is None:
        return None
    return {"mode": rule.mode, "as_of": rule.as_of, "baseline_seq": rule.baseline_seq}


def authorized_project_dirs(project_roots: Sequence[Path]) -> Sequence[Path]:
    values = request.args.getlist("project_dir")
    if not values:
        return project_roots
    roots = []
    for value in values:
        path = check_abs_path(value, "project_dir")
        try:
            path = path.resolve()
        except (OSError, RuntimeError, ValueError):
            raise bad_request("project_dir 无法解析") from None
        if not any(path.is_relative_to(root) for root in project_roots):
            raise bad_request(f"project_dir 超出授权根目录：{path}")
        roots.append(path)
    return roots



def _check_enumeration_directory(path: Path) -> None:
    """逐级检查原始路径，避免 resolve 隐藏符号链接。"""
    path = path.absolute()
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if not stat.S_ISDIR(current.lstat().st_mode):
            raise assembly.ProjectLoadError(f"不是常规目录或含符号链接：{current}")


def _enumeration_contract(project: Path) -> bool:
    try:
        return stat.S_ISREG((project / "CONTRACT.json").lstat().st_mode)
    except FileNotFoundError:
        return False


def _enumeration_has_lib(project: Path) -> bool:
    # assembly 的交付布局是 PROJECT/PACKAGE/_lib。
    for child in project.iterdir():
        if child.name.startswith(".") or is_runtime_artifact_path(child):
            continue
        lib = child / "_lib"
        try:
            _check_enumeration_directory(lib)
        except (OSError, assembly.ProjectLoadError):
            continue
        if os.access(lib, os.R_OK | os.X_OK):
            return True
    return False


def enumerate_authorized_projects(
    roots: Sequence[Path], *, max_total: int = 500, max_scan_per_root: int = 2000,
) -> tuple[list[Path], list[tuple[Path, str]]]:
    """枚举授权根及其直接子项目，并检查实例声明中的原始目录。"""
    projects: set[Path] = set()
    failures: list[tuple[Path, str]] = []

    def over_limit() -> None:
        raise pdm_model.PartInputError("授权项目枚举超过上限，请显式指定 project_dirs (project_dir)")

    def add(path: Path, root: Path) -> None:
        _check_enumeration_directory(path)
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise assembly.ProjectLoadError(f"项目目录超出授权根：{path}")
        projects.add(resolved)
        if len(projects) > max_total:
            over_limit()

    def inspect(project: Path, root: Path) -> None:
        try:
            _check_enumeration_directory(project)
            if not _enumeration_contract(project):
                return
            contract_bytes = (project / "CONTRACT.json").read_bytes()
            declaration, _ = assembly._parse_contract(contract_bytes, require_lib=False)
            raw = declaration.get("instances", [])
            if not isinstance(raw, list):
                raise assembly.ProjectLoadError("instances 须为数组")
            if len(raw) > max_total:
                over_limit()
            instance_paths = []
            safe_items = []
            instance_ids = set()
            release_batch = assembly._release_batch(declaration.get("release_batch"))
            for item in raw:
                if not isinstance(item, dict):
                    raise assembly.ProjectLoadError("instances 元素须为对象")
                try:
                    instance_id = validate_instance_id(item.get("instance_id"))
                except ArchiveInputError as exc:
                    raise assembly.ProjectLoadError(str(exc)) from exc
                if instance_id is None or instance_id in instance_ids:
                    raise assembly.ProjectLoadError(f"instance_id 缺失或重复：{instance_id!r}")
                instance_ids.add(instance_id)
                assembly._release_batch(item.get("release_batch", release_batch))
                deploy = item.get("deploy_dir")
                if not isinstance(deploy, str) or not deploy:
                    raise assembly.ProjectLoadError("deploy_dir 须为非空字符串")
                deploy.encode("utf-8")
                instance = project / deploy
                try:
                    if not instance.is_relative_to(project):
                        raise assembly.ProjectLoadError(f"实例目录超出项目范围：{instance}")
                    depth = 0
                    for part in instance.relative_to(project).parts:
                        depth += -1 if part == ".." else 1
                        if depth < 0:
                            raise assembly.ProjectLoadError(f"实例目录超出项目范围：{instance}")
                    _check_enumeration_directory(instance)
                    resolved = instance.resolve(strict=True)
                    if project.resolve() not in resolved.parents or not resolved.is_relative_to(root):
                        raise assembly.ProjectLoadError(f"实例目录超出项目范围：{instance}")
                    instance_paths.append(instance)
                    safe_items.append(item)
                except (OSError, ValueError, RuntimeError, assembly.ProjectLoadError) as exc:
                    failures.append((instance, str(exc)))
            if not raw:
                add(project, root)
                return
            # 加载前再次检查项目与声明的原始目录，加载后复核实际路径。
            _check_enumeration_directory(project)
            if not _enumeration_contract(project) or (project / "CONTRACT.json").read_bytes() != contract_bytes:
                raise assembly.ProjectLoadError("CONTRACT.json 已变化")
            for instance in instance_paths:
                _check_enumeration_directory(instance)
            if len(safe_items) == len(raw):
                instances = assembly.load_project_instances(project)
            else:
                # 公开加载器会重读全部声明，含已确认不安全的实例。
                # 对安全子集沿用同一实例解析器，避免丢弃其他实例。
                instances = assembly._parse_instances(
                    project, {**declaration, "instances": safe_items}, release_batch)
            _check_enumeration_directory(project)
            if not _enumeration_contract(project) or (project / "CONTRACT.json").read_bytes() != contract_bytes:
                raise assembly.ProjectLoadError("CONTRACT.json 已变化")
            if _enumeration_has_lib(project):
                add(project, root)
            for original, instance in zip(instance_paths, instances):
                try:
                    _check_enumeration_directory(original)
                    if original.resolve(strict=True) != instance.deploy_dir:
                        raise assembly.ProjectLoadError("实例目录已变化")
                    contract = instance.deploy_dir / "CONTRACT.json"
                    try:
                        contract_mode = contract.lstat().st_mode
                    except FileNotFoundError:
                        contract_mode = None
                    if contract_mode is not None and stat.S_ISLNK(contract_mode):
                        raise assembly.ProjectLoadError(f"实例 CONTRACT.json 是符号链接：{contract}")
                    add(instance.deploy_dir, root)
                except (OSError, ValueError, RuntimeError, assembly.ProjectLoadError) as exc:
                    failures.append((original, str(exc)))
        except (OSError, ValueError, RuntimeError, assembly.ProjectLoadError) as exc:
            failures.append((project, str(exc)))

    for raw_root in roots:
        root = raw_root.absolute()
        try:
            _check_enumeration_directory(root)
            resolved_root = root.resolve(strict=True)
        except (OSError, ValueError, RuntimeError, assembly.ProjectLoadError) as exc:
            failures.append((root, str(exc)))
            continue
        candidates = [root]
        try:
            with os.scandir(root) as entries:
                for count, entry in enumerate(entries, 1):
                    if count > max_scan_per_root:
                        over_limit()
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        if entry.name.startswith(".") or is_runtime_artifact_path(Path(entry.path)):
                            continue
                        candidates.append(Path(entry.path))
                    except OSError as exc:
                        failures.append((Path(entry.path), str(exc)))
        except OSError as exc:
            raise assembly.ProjectLoadError(f"无法扫描授权根 {root}：{exc}") from exc
        for project in sorted(candidates):
            if not project.name.startswith(".") and not is_runtime_artifact_path(project):
                inspect(project, resolved_root)

    # 各根可能重叠，且扫描期间目录可能变化。
    safe_projects = []
    for project in sorted(projects):
        try:
            _check_enumeration_directory(project)
            safe_projects.append(project)
        except (OSError, assembly.ProjectLoadError) as exc:
            failures.append((project, str(exc)))
    return safe_projects, sorted(set(failures))


def resolve_archive_project(value: Any) -> Path:
    path = check_abs_path(value, "project_dir")
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        raise bad_request("project_dir 无法解析") from None


def archive_project_allowed(path: Path, project_roots: Sequence[Path]) -> bool:
    return not project_roots or any(path.is_relative_to(root) for root in project_roots)


def check_archive_project(value: Any, project_roots: Sequence[Path]) -> Path:
    path = resolve_archive_project(value)
    if not archive_project_allowed(path, project_roots):
        raise bad_request(f"project_dir 超出授权根目录：{path}")
    return path


def parse_part_kind(value: str | None) -> str:
    if value is None:
        return "legacy"
    if value not in ("legacy", "master", "revision"):
        raise bad_request("part_kind 必须是 legacy、master 或 revision")
    return value


def parse_query_kind(value: str | None) -> str:
    if value is None:
        return "text"
    if value not in ("text", "master", "revision"):
        raise bad_request("query_kind 必须是 text、master 或 revision")
    return value


# ---------------------------------------------------------------- 序列化条目


def _block_summary(entry: Any, preferred: set[str]) -> dict[str, Any]:
    return {
        "part_id": entry.part_id,
        "name": entry.name,
        "version": entry.version,
        "kind": entry.kind,
        "status": None,
        "since_rev": None,
        "preferred": entry.part_id in preferred,
        "attrs": to_jsonable(entry.attrs),
    }


def _summary(reg: Any, entry: Any) -> dict[str, Any]:
    st = reg.state
    row = _block_summary(entry, set(st.preferred))
    se = st.entries[entry.part_id]
    row["status"] = se.status
    row["since_rev"] = se.since_rev
    return row


def _detail(reg: Any, entry: Any) -> dict[str, Any]:
    row = _summary(reg, entry)
    row.update(
        entry_sha=entry.entry_sha,
        depends=list(entry.depends),
        interface=list(entry.interface),
        files=list(entry.files),
        tests=list(entry.tests),
        replaces=entry.replaces,
        compat=list(entry.compat),
        requires_base=to_jsonable(entry.requires_base),
        raw=entry.raw,
    )
    return row


def _structure_codes(model: pdm_model.PartModel):
    try:
        return structure.low_level_codes(model), None
    except structure.StructureCycleError as exc:
        return {}, list(exc.cycle)


def _revision_summary(reg, revision: pdm_model.PartRevision) -> dict[str, Any]:
    return {
        "rev_id": revision.rev_id,
        "rev": revision.rev,
        "state": revision.state,
        "has_code": revision.has_code,
        "legacy_part_id": revision.legacy_part_id,
        "status": reg.state.entries[revision.legacy_part_id].status if revision.has_code else None,
    }


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量：{value}")


def _parse_attr(text: str) -> tuple[str, Any]:
    key, sep, raw = text.partition("=")
    if not sep or not key:
        raise bad_request(f"attr 需为 KEY=JSON_VAL 且键非空：{text!r}")
    try:
        value = json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError:
        raise bad_request(f"attr {key} 的值不是合法 JSON：{raw!r}") from None
    check_utf8(value, "attr")
    return key, value


# ---------------------------------------------------------------- ECR 请求解析


def _nonblank_str(body: dict[str, Any], key: str) -> str:
    v = body.get(key)
    if not isinstance(v, str):
        raise bad_request(f"{key} 必须是字符串")
    check_utf8(v, key)
    if v.strip() == "":
        raise bad_request(f"{key} 不能为空")
    return v


_IDENTITY_FIELDS = ("approver", "reviewer", "rejector", "operator", "author")


def trusted_identity(config: ComplibConfig, body: dict[str, Any] | None = None) -> str:
    identity = request.headers.get(config.trusted_identity_header) if config.trusted_identity_header else None
    if not identity or not identity.strip() or (body is not None and any(
            key in body for key in _IDENTITY_FIELDS)):
        raise pdm_model.AuthorizationError("需要可信身份头，禁止请求体自报身份")
    try:
        identity.encode("utf-8")
    except UnicodeEncodeError:
        raise pdm_model.AuthorizationError("可信身份头无法编码") from None
    return identity


def read_trusted_body(config: ComplibConfig) -> tuple[str, dict[str, Any]]:
    body = read_json_body(trusted_config=config)
    return trusted_identity(config, body), body


def read_trusted_record_body(config, lookup, record_id, *, required=True):
    """既有记录路由保留 404 优先于 400，身份拒绝始终优先。"""
    identity = trusted_identity(config)
    try:
        body = read_json_body(required=required, trusted_config=config)
    except ApiError:
        lookup(config, record_id)
        raise
    record = lookup(config, record_id)
    return identity, body, record


def optional_field(body: dict[str, Any], key: str, expected: type, *, nullable: bool = False) -> Any:
    if key not in body or (nullable and body[key] is None):
        return None
    if type(body[key]) is not expected:
        raise bad_request(f"{key} 必须是 {expected.__name__}")
    return body[key]



def _parse_roots(value: Any) -> list[Path]:
    if not isinstance(value, list):
        raise bad_request("project_roots 必须是绝对路径字符串数组")
    return [check_abs_path(x, "project_roots") for x in value]


def _decode_files(value: Any, what: str) -> dict[str, bytes]:
    if not isinstance(value, dict):
        raise bad_request(f"{what} 必须是 {{路径: base64}} 对象")
    out: dict[str, bytes] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise bad_request(f"{what} 的键和值都必须是字符串")
        check_utf8(k, what)
        check_utf8(v, what)
        try:
            out[k] = base64.b64decode(v, validate=True)
        except (ValueError, binascii.Error):
            raise bad_request(f"{what}[{k!r}] 不是合法 base64") from None
    return out


def _parse_ecr_body(body: dict[str, Any]) -> ECRInput:
    if "effectivity" not in body:
        raise bad_request("缺少 effectivity")
    rtype = body.get("request_type")
    if rtype not in ("register_block", "change_state"):
        raise bad_request("request_type 必须是 register_block 或 change_state")
    cand = body.get("candidate_block")
    if cand is not None and not isinstance(cand, dict):
        raise bad_request("candidate_block 必须是对象或 null")
    tsc = body.get("target_state_change")
    if tsc is not None and not isinstance(tsc, dict):
        raise bad_request("target_state_change 必须是对象或 null")
    if rtype == "register_block" and cand is None:
        raise bad_request("register_block 需要 candidate_block")
    if rtype == "change_state" and tsc is None:
        raise bad_request("change_state 需要 target_state_change")
    artifacts = _decode_files(body.get("artifact_files", {}), "artifact_files")
    tests = _decode_files(body.get("test_files", {}), "test_files")
    return ECRInput(rtype, cand, artifacts, tests, tsc, body["effectivity"])


def string_array(body, key, *, required=False, nullable=False, nonempty=False):
    values = optional_field(body, key, list, nullable=nullable)
    if values is None:
        if required:
            raise bad_request(f"缺少 {key}")
        return None
    if (nonempty and not values) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise bad_request(f"{key} 必须是非空字符串数组")
    return tuple(values)


def parse_decisions(body, key="propagation_decisions", *, nullable=False):
    rows = optional_field(body, key, list, nullable=nullable)
    if rows is None:
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {f.name for f in dataclasses.fields(PropagationDecision)}:
            raise bad_request("传播决策字段非法")
        _nonblank_str(row, "parent_master_id")
        optional_field(row, "parent_rev_id", str, nullable=True)
        action = optional_field(row, "action", str)
        if action is not None and action not in ("adopt_new", "keep_old"):
            raise bad_request("action 非法")
        optional_field(row, "fff_compatible", bool, nullable=True)
        optional_field(row, "stop_reason", str)
        hint = string_array(row, "path_hint")
        result.append(PropagationDecision(**{**row, **({"path_hint": hint} if hint is not None else {})}))
    return tuple(result)


def parse_items(body, *, nullable=False):
    rows = optional_field(body, "items", list, nullable=nullable)
    if rows is None:
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {f.name for f in dataclasses.fields(ECRItemInput)}:
            raise bad_request("变更项字段非法")
        _nonblank_str(row, "kind")
        values = dict(row)
        for key in ("old_part_id", "old_master_id", "rev_id", "target_state"):
            optional_field(row, key, str, nullable=True)
        for key in ("upgrade_mode", "fff_rationale"):
            optional_field(row, key, str)
        optional_field(row, "fff_compatible", bool, nullable=True)
        optional_field(row, "attrs", dict, nullable=True)
        links = optional_field(row, "links", list, nullable=True)
        if links is not None:
            if any(not isinstance(link, dict) for link in links):
                raise bad_request("links 必须是对象数组")
            values["links"] = tuple(links)
        candidate = optional_field(row, "candidate_entry", dict, nullable=True)
        if candidate is not None:
            entry, problems = change._parse_candidate(candidate)
            if entry is None or problems:
                raise bad_request("candidate_entry 非法")
            values["candidate_entry"] = entry
        for key in ("artifact_files", "test_files"):
            if row.get(key) is not None:
                values[key] = _decode_files(row[key], key)
        result.append(ECRItemInput(**values))
    return tuple(result)


def authorized_body_project(value, roots):
    path = resolve_archive_project(value)
    if not roots or not archive_project_allowed(path, roots):
        raise bad_request(f"project_dir 超出授权根目录：{path}")
    return path


def review_parameters(config, body, reviewer):
    rev_ids = string_array(body, "rev_ids", required=True, nonempty=True)
    ecr_id = _nonblank_str(body, "ecr_id")
    supplied = string_array(body, "authorized_reviewers")
    record = records.get_ecr(config, ecr_id)
    path = config.changes_dir.absolute() / f"{ecr_id}.json"
    raw = store_tx.read_consistent([path])[path]
    # Compare the record and the guard snapshot before using any authorization.
    if raw is None:
        raise store_tx.ConflictError("ECR 在读取授权名单期间发生变化")
    try:
        snapshot = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise records.RecordFormatError("ECR 文件损坏") from exc
    if not isinstance(snapshot, dict):
        raise records.RecordFormatError("ECR 文件必须是对象")
    if records._public_ecr(snapshot) != record:
        raise store_tx.ConflictError("ECR 在读取授权名单期间发生变化")
    reviewers = record.get("authorized_reviewers")
    if not isinstance(reviewers, list) or not reviewers or any(
            not isinstance(item, str) or not item.strip() for item in reviewers) or (supplied is not None and not set(supplied).issubset(reviewers)):
        raise pdm_model.AuthorizationError("ECR 评审名单未登记或请求名单越权")
    if reviewer not in reviewers:
        raise pdm_model.AuthorizationError("请求人不在 ECR 评审名单内")
    _, model = registry.load_part_model(config)
    revisions = []
    for rid in rev_ids:
        if rid not in model.revisions:
            raise pdm_model.PartNotFoundError(f"修订不存在：{rid}")
        revisions.append(model.revisions[rid])
    if reviewer == record.get("author") or any(rev.author == reviewer for rev in revisions):
        raise pdm_model.AuthorizationError("作者不得评审")
    if any(rev.state != "in_review" or rev.review_ecr_id != ecr_id for rev in revisions):
        raise pdm_model.RevisionStateError("修订未处于该 ECR 的评审状态")
    return rev_ids, dict(reviewer=reviewer, authorized_reviewers=reviewers, ecr_id=ecr_id,
                         ecr_guard=(path, canonical_sha256(raw)))


# ---------------------------------------------------------------- 应用


def _error_response(status: int, code: str, message: str):
    resp = jsonify({"error": {"code": code, "message": message}})
    resp.status_code = status
    return resp


def _map_complib_error(exc: ComplibError) -> tuple[int, str]:
    if isinstance(exc, FatalError):
        return 500, type(exc).__name__
    if isinstance(exc, pdm_model.SearchTraceRequiredError):
        return 400, "search_trace_required"
    if isinstance(exc, pdm_model.UnsuitableReasonRequiredError):
        return 400, "unsuitable_reason_required"
    if isinstance(exc, pdm_model.AuthorizationError):
        return 403, type(exc).__name__
    if isinstance(exc, change.ECRValidationError):
        return 400, type(exc).__name__
    if isinstance(exc, _NOT_FOUND_TYPES):
        return 404, type(exc).__name__
    if isinstance(exc, _CONFLICT_TYPES) or any(c.__name__ in _CONFLICT_NAMES for c in type(exc).__mro__):
        return 409, type(exc).__name__
    if isinstance(exc, ArchiveInputError):
        return 400, type(exc).__name__
    if isinstance(exc, ArchiveFormatError):
        return 500, type(exc).__name__
    if exc.exit_code == 1:
        return 400, type(exc).__name__
    return 500, type(exc).__name__


def create_app(config: ComplibConfig, *, project_roots: Sequence[Path] = ()) -> Flask:
    app = Flask(__name__)
    raw_project_roots = tuple(project_roots)
    app.config["PROJECT_ROOTS"] = tuple(path.resolve() for path in raw_project_roots)
    app.json.ensure_ascii = False  # type: ignore[attr-defined]
    app.url_map.strict_slashes = False

    @app.errorhandler(ApiError)
    def _api_error(exc: ApiError):
        return _error_response(exc.status, exc.code, exc.message)

    @app.errorhandler(ComplibError)
    def _complib_error(exc: ComplibError):
        status, code = _map_complib_error(exc)
        return _error_response(status, code, str(exc))

    @app.errorhandler(ValueError)
    def _value_error(exc: ValueError):
        return _error_response(400, "BAD_REQUEST", str(exc))

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException):
        code = {
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            400: "BAD_REQUEST",
        }.get(exc.code or 500, "BAD_REQUEST" if (exc.code or 500) < 500 else "INTERNAL_ERROR")
        return _error_response(exc.code or 500, code, exc.description or exc.name)

    @app.errorhandler(Exception)
    def _unhandled(exc: Exception):
        return _error_response(500, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")

    def _reg():
        return registry.load_registry(config, require_state=True)

    @app.get("/api/components")
    def list_components():
        status = query_arg("status")
        kind = query_arg("kind")
        if status is not None and status not in STATUSES:
            raise bad_request(f"status 必须是 {'/'.join(STATUSES)}")
        reg, model = registry.load_part_model(config, require_state=True)
        items = []
        for entry in reg.catalog.blocks:
            row = _summary(reg, entry)
            if status is not None and row["status"] != status:
                continue
            if kind is not None and entry.kind != kind:
                continue
            row.update(pdm_model.describe_part(model, entry.part_id))
            items.append(row)
        return jsonify({"items": items, "model_persisted": model.persisted})

    @app.get("/api/components/<path:part_id>")
    def get_component(part_id: str):
        check_utf8(part_id, "part_id")
        reg, model = registry.load_part_model(config, require_state=True)
        entry = reg.by_part.get(part_id)
        if entry is None:
            raise not_found(f"零件不存在：{part_id}")
        row = _detail(reg, entry)
        row.update(pdm_model.describe_part(model, part_id))
        revision = pdm_model.resolve_alias(model, part_id)
        master = model.masters[revision.master_id]
        try:
            llc = structure.low_level_codes(model)[master.master_id]
        except structure.StructureCycleError:
            llc = None
        row["master"] = {**to_jsonable(master), "llc": llc}
        revision_row = to_jsonable(revision)
        del revision_row["master_id"]
        for link in revision_row["links"]:
            link["child_name"] = model.masters[link["child_master"]].name
        row["revision"] = revision_row
        return jsonify(row)

    # ------------------------------------------------------------ 零件结构

    @app.get("/api/masters")
    def list_masters():
        category = parse_category(query_arg("category"))
        name = query_arg("name")
        reg, model = registry.load_part_model(config, require_state=True)
        codes, cycle = _structure_codes(model)
        revisions = {master_id: [] for master_id in model.masters}
        for revision in sorted(model.revisions.values(), key=lambda rev: rev.rev):
            revisions[revision.master_id].append(_revision_summary(reg, revision))
        items = []
        for master_id, master in sorted(model.masters.items()):
            if category is not None and master.category != category:
                continue
            if name is not None and name not in master.name:
                continue
            items.append({
                **to_jsonable(master), "llc": codes.get(master_id),
                "revisions": revisions[master_id],
            })
        return jsonify({
            "items": items, "model_persisted": model.persisted,
            "migration_seq": model.migration_seq, "pending_part_ids": list(model.pending_part_ids),
            "structure_cycle": cycle,
        })

    @app.get("/api/masters/<master_id>")
    def get_master(master_id: str):
        check_utf8(master_id, "master_id")
        reg, model = registry.load_part_model(config, require_state=True)
        master = model.masters.get(master_id)
        if master is None:
            raise pdm_model.PartNotFoundError(f"Master 不存在：{master_id!r}")
        codes, cycle = _structure_codes(model)
        revisions = []
        for revision in sorted(model.revisions.values(), key=lambda rev: rev.rev):
            if revision.master_id != master_id:
                continue
            row = to_jsonable(revision)
            del row["master_id"]
            row["status"] = _revision_summary(reg, revision)["status"]
            for link in row["links"]:
                link["child_name"] = model.masters[link["child_master"]].name
            revisions.append(row)
        return jsonify({
            **to_jsonable(master), "llc": codes.get(master_id), "structure_cycle": cycle,
            "revisions": revisions,
        })

    @app.get("/api/search/for-create")
    def search_for_create_route():
        trace = search.search_for_create(
            config, function_query=query_arg("function_query"),
            interface_query=query_arg("interface_query"),
            preferred_status=query_arg("preferred_status") if "preferred_status" in request.args else "active",
            category=query_arg("category"),
        )
        return jsonify(to_jsonable(trace))

    @app.post("/api/parts")
    def create_master_route():
        _, body = read_trusted_body(config)
        name = _nonblank_str(body, "name")
        fields = {key: optional_field(body, key, str, nullable=True) for key in
                  ("category", "package_name", "target_dir", "unsuitable_reason")}
        attrs = optional_field(body, "attrs", dict)
        trace = optional_field(body, "search_trace", dict, nullable=True)
        if trace is None:
            raise pdm_model.SearchTraceRequiredError("首次建档必须提供检索留痕")
        master = partlib.create_master(config, name=name, attrs=attrs, search_trace=trace, **fields)
        return jsonify(to_jsonable(master)), 201

    @app.post("/api/parts/<master_id>/revisions")
    def save_revision_route(master_id: str):
        author, body = read_trusted_body(config)
        check_utf8(master_id, "master_id")
        links = body.get("links")
        if not isinstance(links, list) or any(not isinstance(link, dict) for link in links):
            raise bad_request("links 必须是对象数组")
        attrs = optional_field(body, "attrs", dict)
        rev = optional_field(body, "rev", int)
        if rev is not None and rev <= 0:
            raise bad_request("rev 必须是正整数")
        revision = partlib.save_revision(config, master_id, links=links, attrs=attrs, rev=rev, author=author)
        return jsonify(to_jsonable(revision)), 201

    @app.get("/api/parts/<rev_id>/structure")
    def expand_structure_route(rev_id: str):
        _, rule, rows = resolved_structure(rev_id, default_mode="latest_released")
        return jsonify({"root_rev_id": rev_id, "rule": rule_summary(rule), "rows": to_jsonable(rows)})

    def parts_where_used_params():
        target_rev_id = query_arg("target_rev_id")
        include_depends = request.args.get("include_depends", "true")
        if include_depends not in ("true", "false"):
            raise bad_request("include_depends 只接受 true 或 false")
        return target_rev_id, include_depends == "true"

    def target_legacy_ids(model, master_id, target_rev_id):
        part_ids = pdm_model.legacy_part_ids(model, "master", master_id)
        if target_rev_id is None:
            return part_ids
        target = model.revisions.get(target_rev_id)
        if target is None or target.master_id != master_id:
            raise pdm_model.PartNotFoundError(f"修订不存在或归属不符：{target_rev_id!r}")
        return () if target.legacy_part_id is None else (target.legacy_part_id,)

    def depends_paths_for(reg, model, part_ids):
        depends_paths = []
        seen = set()
        for part_id in sorted(part_ids):
            for path in structure.depends_where_used_paths(model, part_id, reg.catalog.blocks):
                key = tuple((step.rev_id, step.link_id, step.edge_type) for step in path.steps)
                if key not in seen:
                    seen.add(key)
                    depends_paths.append(path)
        return depends_paths

    @app.get("/api/parts/<master_id>/where-used")
    def where_used_parts_route(master_id: str):
        rule = parse_resolution_rule(default_mode="latest_released")
        target_rev_id, include_depends = parts_where_used_params()
        check_utf8(master_id, "master_id")
        reg, model = registry.load_part_model(config)
        part_ids = target_legacy_ids(model, master_id, target_rev_id)
        if rule.baseline_seq is not None:
            rule = baseline.resolve_baseline_rule(config, rule.baseline_seq)
        paths = structure.where_used_paths(model, master_id, rule=rule, target_rev_id=target_rev_id)
        depends_paths = depends_paths_for(reg, model, part_ids) if include_depends else []
        return jsonify(to_jsonable({"master_id": master_id, "paths": paths,
                                    "depends_paths": depends_paths}))

    @app.get("/api/parts/<master_id>/search-trace")
    def get_master_search_trace_route(master_id: str):
        check_utf8(master_id, "master_id")
        trace = partlib.get_master_search_trace(config, master_id)
        return jsonify({"master_id": master_id, "creation_search_trace": trace})

    def resolved_structure(rev_id: str, *, default_mode: str | None = None):
        max_depth = parse_max_depth(query_arg("max_depth"))
        rule = parse_resolution_rule(default_mode=default_mode)
        check_utf8(rev_id, "rev_id")
        _, model = registry.load_part_model(config, require_state=True)
        if rev_id not in model.revisions:
            raise pdm_model.PartNotFoundError(f"修订不存在或格式非法：{rev_id!r}")
        if rule is not None and rule.baseline_seq is not None:
            rule = baseline.resolve_baseline_rule(config, rule.baseline_seq)
        rows = structure.expand_structure(model, rev_id, max_depth=max_depth, rule=rule)
        return model, rule, rows

    @app.get("/api/revisions/<rev_id>/structure")
    def revision_structure(rev_id: str):
        model, rule, rows = resolved_structure(rev_id)
        result = {
            "root": rev_id, "rows": to_jsonable(rows), "rule": rule_summary(rule),
            "target_dir_conflicts": to_jsonable(structure.check_target_dir_conflicts(model, rows)),
        }
        if "mode" in request.args:
            result["root_rev_id"] = rev_id
        return jsonify(result)

    @app.get("/api/masters/<master_id>/where-used")
    def master_where_used(master_id: str):
        return get_where_used("master", master_id)

    @app.get("/api/revisions/<rev_id>/where-used")
    def revision_where_used(rev_id: str):
        return get_where_used("revision", rev_id)

    def get_where_used(id_kind: str, ident: str):
        extended = id_kind == "master" and any(
            key in request.args for key in ("mode", "target_rev_id", "include_depends"))
        rule = parse_resolution_rule(default_mode="latest_released" if extended else None)
        target_rev_id = None
        if extended:
            target_rev_id, include_depends = parts_where_used_params()
        # 显式目录参数保留原有校验优先级；缺省目录在目标校验后获取。
        roots = None
        if "project_dir" in request.args:
            roots = authorized_project_dirs(app.config["PROJECT_ROOTS"])
        check_utf8(ident, f"{id_kind}_id")
        # Master 的兼容 paths 需要原模型；基线解析前也须先确认目标存在。
        is_baseline = rule is not None and rule.baseline_seq is not None
        if id_kind == "master" or is_baseline or (roots is None and raw_project_roots):
            reg, model = registry.load_part_model(config, require_state=True)
            if extended:
                part_ids = target_legacy_ids(model, ident, target_rev_id)
            else:
                pdm_model.legacy_part_ids(model, id_kind, ident)
        if is_baseline:
            rule = baseline.resolve_baseline_rule(config, rule.baseline_seq)
        enumeration_failures = []
        if roots is None:
            if raw_project_roots:
                roots, enumeration_failures = enumerate_authorized_projects(raw_project_roots)
            else:
                roots = authorized_project_dirs(app.config["PROJECT_ROOTS"])
        report = assembly.where_used_full(
            config, id_kind, ident, roots, rule=rule, target_rev_id=target_rev_id)
        if enumeration_failures:
            report["unreadable"].extend(
                {"project_dir": str(path), "reason": reason} for path, reason in enumeration_failures)
            report["trusted"] = not report["unreadable"]
        if id_kind == "master":
            report["master_id"] = ident
            if extended:
                report["paths"] = structure.where_used_paths(
                    model, ident, rule=rule, target_rev_id=target_rev_id)
                report["depends_paths"] = depends_paths_for(reg, model, part_ids) if include_depends else []
            else:
                report["paths"] = structure.where_used_paths(model, ident)
        return jsonify(to_jsonable(report))

    @app.get("/api/aliases/<path:part_id>")
    def get_alias(part_id: str):
        check_utf8(part_id, "part_id")
        _, model = registry.load_part_model(config, require_state=True)
        revision = pdm_model.resolve_alias(model, part_id)
        return jsonify({"part_id": part_id, "rev_id": revision.rev_id, "master_id": revision.master_id})

    @app.get("/api/search")
    def search_route():
        query = query_arg("query")
        query_kind = parse_query_kind(query_arg("query_kind"))
        if query_kind != "text" and not query:
            raise bad_request("query_kind 为 master 或 revision 时需要非空 query")
        kind = query_arg("kind")
        attrs: dict[str, Any] = {}
        for text in request.args.getlist("attr"):
            check_utf8(text, "attr")
            k, v = _parse_attr(text)
            attrs[k] = v
        reg, model = registry.load_part_model(config, require_state=True)
        rows = search.search_blocks(reg, query=query, kind=kind, attrs_filter=attrs or None,
                                    model=model, query_kind=query_kind)
        return jsonify({"items": to_jsonable(rows)})

    # ------------------------------------------------------------ 检查/项目

    @app.get("/api/lib-check")
    def lib_check_route():
        catalog_only = parse_bool_param(query_arg("catalog_only"), "catalog_only")
        against_raw = query_arg("against")
        against = None
        if against_raw is not None:
            against = check_abs_path(against_raw, "against")
            if not catalog_only:
                raise bad_request("against 只能与 catalog_only=true 同用")
        result = lib_check.check_library_and_project(
            config, catalog_only=catalog_only, against_catalog=against)
        return jsonify(to_jsonable(result))

    @app.get("/api/projects/check")
    def projects_check():
        project = check_project_dir(query_arg("project"), "project")
        result = lib_check.check_library_and_project(config, project_dir=project)
        return jsonify(to_jsonable(result))

    @app.get("/api/projects/manifest")
    def projects_manifest():
        project = check_project_dir(query_arg("project"), "project")
        asm = assembly.load_project_assembly(project)
        mb = asm.manifest_bytes
        return jsonify({
            "project_dir": str(asm.project_dir),
            "design_bom": list(asm.design_bom),
            "manifest": to_jsonable(asm.manifest),
            "manifest_error": asm.manifest_error,
            "manifest_present": mb is not None,
            "manifest_sha": canonical_sha256(mb) if mb is not None else None,
        })

    @app.post("/api/projects/backfill")
    def projects_backfill():
        _, body = read_trusted_body(config)
        if "project" not in body:
            raise bad_request("缺少 project")
        project = check_project_dir(body["project"], "project")
        path = assembly.backfill_manifest(project, _reg())
        return jsonify({"manifest_path": str(path)})

    @app.post("/api/projects/assemble")
    def projects_assemble():
        _, body = read_trusted_body(config)
        project = authorized_body_project(body.get("project_dir"), app.config["PROJECT_ROOTS"])
        rev_ids = string_array(body, "root_rev_ids", required=True, nonempty=True)
        instance_id = validate_instance_id(body.get("instance_id"))
        rule_body = optional_field(body, "rule", dict)
        rule = None
        if rule_body is not None:
            if set(rule_body) - {"mode", "as_of", "baseline_seq"}:
                raise bad_request("rule 含未知字段")
            mode = _nonblank_str(rule_body, "mode")
            as_of = optional_field(rule_body, "as_of", str)
            seq = optional_field(rule_body, "baseline_seq", int)
            if (mode == "as_of") != (as_of is not None):
                raise bad_request("仅 mode=as_of 时必须提供 as_of")
            if (mode == "baseline") != (seq is not None) or (seq is not None and seq < 1):
                raise bad_request("仅 mode=baseline 时必须提供正整数 baseline_seq")
            rule = pdm_model.ResolutionRule(mode=mode, as_of=as_of, baseline_seq=seq)
            pdm_model.validate_resolution_rule(rule)
            if mode == "baseline":
                rule = baseline.resolve_baseline_rule(config, seq)
        return jsonify(to_jsonable(assembly.assemble_project(
            config, project, rev_ids, rule=rule, instance_id=instance_id)))

    @app.get("/api/where-used")
    def where_used_route():
        part = query_arg("part")
        if part is None or part.strip() == "":
            raise bad_request("part 不能为空")
        part_kind = parse_part_kind(query_arg("part_kind"))
        roots_raw = request.args.getlist("root")
        if not roots_raw:
            raise bad_request("至少需要一个 root")
        roots = [check_abs_path(r, "root") for r in roots_raw]
        _, model = registry.load_part_model(config, require_state=False)
        ids = None
        target = part
        if part_kind != "legacy":
            ids = set(pdm_model.legacy_part_ids(model, part_kind, part))
            if not ids:
                master_id = part if part_kind == "master" else model.revisions[part].master_id
                raise bad_request(f"无自有代码，请使用 /api/masters/{master_id}/where-used")
            if part_kind == "master":
                target = model.masters[part].name
            else:
                target = model.revisions[part].legacy_part_id
        report = assembly.where_used(target, roots)
        result = to_jsonable(report)
        hits = []
        for hit in result["hits"]:
            if ids is not None and hit["part_id"] not in ids:
                continue
            description = pdm_model.describe_part(model, hit["part_id"])
            hit.update(master_id=description["master_id"], rev_id=description["rev_id"])
            hits.append(hit)
        result["hits"] = hits
        return jsonify(result)

    # ------------------------------------------------------------ ECR / ECO / APPLY

    @app.post("/api/revisions/submit-review")
    def revisions_submit_review():
        author, body = read_trusted_body(config)
        rev_ids = string_array(body, "rev_ids", required=True, nonempty=True)
        ecr_id = _nonblank_str(body, "ecr_id")
        records.get_ecr(config, ecr_id)
        _, model = registry.load_part_model(config)
        for rid in rev_ids:
            if rid not in model.revisions:
                raise pdm_model.PartNotFoundError(f"修订不存在：{rid}")
        revisions = partlib.submit_for_review(config, rev_ids, author=author, ecr_id=ecr_id)
        return jsonify({"revisions": to_jsonable(revisions)})

    @app.post("/api/revisions/return-to-draft")
    def revisions_return():
        reviewer, body = read_trusted_body(config)
        reason = _nonblank_str(body, "reason")
        rev_ids, kwargs = review_parameters(config, body, reviewer)
        revisions = partlib.return_to_draft(config, rev_ids, reason=reason, **kwargs)
        return jsonify({"revisions": to_jsonable(revisions)})

    @app.post("/api/revisions/release")
    def revisions_release():
        reviewer, body = read_trusted_body(config)
        rev_ids, kwargs = review_parameters(config, body, reviewer)
        revisions = partlib.release_revisions(config, rev_ids, **kwargs)
        return jsonify({"revisions": to_jsonable(revisions)})

    @app.post("/api/propagation/analyze")
    def propagation_analyze():
        body = read_json_body()
        source = _nonblank_str(body, "source_master_id")
        decisions = parse_decisions(body, "decisions") or ()
        new_master = optional_field(body, "new_master_id", str, nullable=True)
        return jsonify(to_jsonable(change.analyze_propagation(
            config, source, decisions=decisions, new_master_id=new_master)))

    @app.post("/api/ecrs")
    def ecrs_submit():
        author, body = read_trusted_body(config)
        roots = app.config["PROJECT_ROOTS"]
        items = parse_items(body)
        decisions = parse_decisions(body)
        reviewers = string_array(body, "authorized_reviewers")
        conditions = optional_field(body, "effectivity_conditions", dict, nullable=True)
        change.normalize_effectivity_conditions(conditions)
        targets = string_array(body, "target_projects")
        for target in targets or ():
            authorized_body_project(target, roots)
        effectivity = body.get("effectivity", "new_only")
        if targets:
            if effectivity != "new_only" and effectivity != {"projects": list(targets)}:
                raise bad_request("target_projects 与 effectivity 不一致")
            effectivity = {"projects": list(targets)}
        if isinstance(effectivity, dict) and isinstance(effectivity.get("projects"), list):
            for target in effectivity["projects"]:
                if isinstance(target, str) and Path(target).is_absolute():
                    authorized_body_project(target, roots)
        if any(key in body for key in ("items", "propagation_decisions", "authorized_reviewers",
                                       "effectivity_conditions", "target_projects")):
            rtype = body.get("request_type", "change_state")
            if rtype not in ("register_block", "change_state"):
                raise bad_request("request_type 非法")
            req = ECRInput(rtype, optional_field(body, "candidate_block", dict, nullable=True),
                           _decode_files(body.get("artifact_files", {}), "artifact_files"),
                           _decode_files(body.get("test_files", {}), "test_files"),
                           optional_field(body, "target_state_change", dict, nullable=True),
                           effectivity, items or (), author, reviewers or (), decisions or (), conditions)
        else:
            req = dataclasses.replace(_parse_ecr_body(body), author=author)
            _parse_roots(body.get("project_roots", []))
        outcome = change.create_ecr(config, req)
        return jsonify(to_jsonable(outcome))

    @app.post("/api/ecrs/<ecr_id>/reviewers")
    def ecrs_reviewers(ecr_id):
        operator, body = read_trusted_body(config)
        reviewers = string_array(body, "authorized_reviewers", required=True, nonempty=True)
        return jsonify(to_jsonable(change.assign_reviewers(
            config, ecr_id, operator=operator, authorized_reviewers=reviewers)))

    @app.post("/api/ecrs/<ecr_id>/reviews")
    def ecrs_reviews(ecr_id):
        reviewer, body = read_trusted_body(config)
        decision = _nonblank_str(body, "decision")
        if decision not in ("approve", "return", "reject"):
            raise bad_request("decision 非法")
        comment = optional_field(body, "comment", str) or ""
        return jsonify(to_jsonable(change.record_review(
            config, ecr_id, reviewer=reviewer, decision=decision, comment=comment)))

    @app.post("/api/ecrs/<ecr_id>/return")
    def ecrs_return(ecr_id):
        reviewer, body = read_trusted_body(config)
        return jsonify(to_jsonable(change.return_ecr(
            config, ecr_id, reviewer=reviewer, reason=_nonblank_str(body, "reason"))))

    @app.post("/api/ecrs/<ecr_id>/resubmit")
    def ecrs_resubmit(ecr_id):
        author, body = read_trusted_body(config)
        conditions = optional_field(body, "effectivity_conditions", dict, nullable=True)
        change.normalize_effectivity_conditions(conditions)
        return jsonify(to_jsonable(change.resubmit_ecr(
            config, ecr_id, author=author, items=parse_items(body, nullable=True),
            propagation_decisions=parse_decisions(body, nullable=True),
            authorized_reviewers=string_array(body, "authorized_reviewers", nullable=True),
            effectivity_conditions=conditions)))

    @app.get("/api/ecrs")
    def ecrs_list():
        return jsonify({"items": to_jsonable(records.list_ecrs(config))})

    @app.get("/api/ecrs/<ecr_id>")
    def ecrs_get(ecr_id: str):
        check_utf8(ecr_id, "ecr_id")
        return jsonify(to_jsonable(records.get_ecr(config, ecr_id)))

    @app.get("/api/ecrs/<ecr_id>/review-card")
    def ecrs_review_card(ecr_id: str):
        check_utf8(ecr_id, "ecr_id")
        rec = records.get_ecr(config, ecr_id)
        card = rec.get("review_card")
        if card is None:
            raise not_found(f"{ecr_id} 没有评审卡")
        return jsonify({"ecr_id": rec.get("ecr_id", ecr_id), "status": rec.get("status"),
                        "review_card": to_jsonable(card)})

    @app.post("/api/ecrs/<ecr_id>/approve")
    def ecrs_approve(ecr_id: str):
        check_utf8(ecr_id, "ecr_id")
        approver, body, _ = read_trusted_record_body(config, records.get_ecr, ecr_id)
        comment = optional_field(body, "review_comment", str) or ""
        eco = change.approve_ecr(config, ecr_id, approver=approver, review_comment=comment)
        return jsonify(to_jsonable(eco))

    @app.post("/api/ecrs/<ecr_id>/reject")
    def ecrs_reject(ecr_id: str):
        check_utf8(ecr_id, "ecr_id")
        rejector, body, _ = read_trusted_record_body(config, records.get_ecr, ecr_id)
        reason = _nonblank_str(body, "reason")
        rec = records.reject_ecr(config, ecr_id, rejector=rejector, reason=reason)
        return jsonify(to_jsonable(rec))

    @app.get("/api/ecos")
    def ecos_list():
        return jsonify({"items": to_jsonable(records.list_ecos(config))})

    @app.get("/api/ecos/<eco_id>")
    def ecos_get(eco_id: str):
        check_utf8(eco_id, "eco_id")
        return jsonify(to_jsonable(records.get_eco(config, eco_id)))

    @app.post("/api/ecos/<eco_id>/apply")
    def ecos_apply(eco_id: str):
        check_utf8(eco_id, "eco_id")
        _, body, eco = read_trusted_record_body(config, records.get_eco, eco_id, required=False)
        if body:
            raise bad_request("apply 请求体必须为空对象")
        roots = app.config["PROJECT_ROOTS"]
        targets = list(eco.get("target_projects") or ())
        effectivity = eco.get("effectivity")
        if isinstance(effectivity, dict):
            targets.extend(effectivity.get("projects", ()))
        for target in targets:
            authorized_body_project(target, roots)
        return jsonify(to_jsonable(change.apply_eco(config, eco_id, authorized_roots=roots)))

    @app.get("/api/applies")
    def applies_list():
        flt = query_arg("needs_code_change")
        want = None if flt is None else parse_bool_param(flt, "needs_code_change")
        eco_id = query_arg("eco_id")
        items = records.list_applies(config, eco_id)
        for item in items:
            if item.get("schema") == 2:
                item.setdefault("not_effective", [])
                item.setdefault("not_effective_history", [])
        if want is not None:
            items = [a for a in items
                     if any(bool(r.get("needs_code_change")) for r in a.get("results", [])) == want]
        return jsonify({"items": to_jsonable(items)})

    # ------------------------------------------------------------ 基线

    @app.post("/api/baselines")
    def baselines_create():
        _, body = read_trusted_body(config)
        key = "project_dirs" if "project_dirs" in body else "projects"
        projects = string_array(body, key, required=True, nonempty=True)
        if key == "project_dirs" and "projects" in body and body["projects"] != body[key]:
            raise bad_request("project_dirs 与 projects 不一致")
        paths = [authorized_body_project(project, app.config["PROJECT_ROOTS"]) for project in projects]
        note = optional_field(body, "note", str, nullable=True)
        rec = baseline.create_baseline(config, paths, note=note or "")
        return jsonify(to_jsonable(rec))

    @app.get("/api/baselines")
    def baselines_list():
        return jsonify({"items": to_jsonable(records.list_baselines(config))})

    def baseline_seq(seq: str) -> int:
        if not (seq.isascii() and seq.isdigit()) or int(seq) < 1:
            raise bad_request(f"seq 必须是正整数：{seq!r}")
        return int(seq)

    @app.get("/api/baselines/<seq>")
    def baselines_get(seq: str):
        return jsonify(to_jsonable(records.get_baseline(config, baseline_seq(seq))))

    @app.get("/api/baselines/<seq>/trace")
    def baselines_trace(seq: str):
        n = baseline_seq(seq)
        records.get_baseline(config, n)
        roots = app.config["PROJECT_ROOTS"]
        raw = query_arg("project_dir")
        legacy = query_arg("project")
        if raw is not None:
            project = authorized_body_project(raw, roots)
            if legacy is not None and project != authorized_body_project(legacy, roots):
                raise bad_request("project_dir 与 project 不一致")
        elif legacy is not None:
            project = authorized_body_project(legacy, roots)
            if not project.is_dir():
                raise not_found(f"project 目录不存在：{project}")
        else:
            project = None
        return jsonify(to_jsonable(baseline.trace_baseline(config, n, project_dir=project)))

    # ------------------------------------------------------------ 归档与状态记实

    @app.get("/api/archives")
    def list_archives_route():
        roots = app.config["PROJECT_ROOTS"]
        raw = query_arg("project_dir")
        project = check_archive_project(raw, roots) if raw is not None else None
        source_type = query_arg("source_type")
        instance_id = query_arg("instance_id")
        items = list_archives(config, project_dir=project, source_type=source_type,
                              instance_id=instance_id)
        if project is None and roots:
            items = [item for item in items if archive_project_allowed(
                resolve_archive_project(item["project_dir"]), roots)]
        summaries = [{k: v for k, v in item.items() if k not in ("expansion", "file_shas")}
                     for item in items]
        return jsonify({"archives": to_jsonable(summaries)})

    @app.get("/api/archives/<archive_id>")
    def get_archive_route(archive_id: str):
        check_utf8(archive_id, "archive_id")
        record = get_archive(config, archive_id)
        roots = app.config["PROJECT_ROOTS"]
        if roots:
            check_archive_project(record["project_dir"], roots)
        return jsonify(to_jsonable(record))

    @app.get("/api/as-built")
    def get_as_built_route():
        project = check_archive_project(query_arg("project_dir"), app.config["PROJECT_ROOTS"])
        at = query_arg("at")
        if at is None:
            raise bad_request("at 为必填参数")
        pdm_model.parse_timestamp(at)
        instance_id = query_arg("instance_id")
        return jsonify(to_jsonable(query_as_built(config, project, at, instance_id=instance_id)))

    return app


# ---------------------------------------------------------------- 命令行


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # 参数错误统一退出码 2
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _port(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--port 必须是整数：{text!r}") from None
    if not 1 <= n <= 65535:
        raise argparse.ArgumentTypeError(f"--port 必须在 1..65535：{n}")
    return n


TRUSTED_HEADER_ENV = "COMPLIB_TRUSTED_IDENTITY_HEADER"
_TRUSTED_HEADER_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


def _checked_trusted_header(value: str, source: str) -> str:
    if not value.strip():
        raise ConfigError(f"{source} 不能为空或纯空白", exit_code=2)
    if _TRUSTED_HEADER_RE.fullmatch(value) is None:
        raise ConfigError(f"{source} 必须是 1..64 位字母、数字或连字符：{value!r}", exit_code=2)
    return value


def resolve_trusted_header(cli_value: str | None, environ: Mapping[str, str]) -> str | None:
    """取可信身份头名：命令行优先，其次环境变量；都未给出（或环境变量为空串）时返回 None。"""
    if cli_value is not None:
        return _checked_trusted_header(cli_value, "--trusted-identity-header")
    env_value = environ.get(TRUSTED_HEADER_ENV)
    if env_value is None or env_value == "":
        return None
    return _checked_trusted_header(env_value, f"环境变量 {TRUSTED_HEADER_ENV}")


def _is_loopback_literal(host: str) -> bool:
    """只认 127.0.0.0/8 与 ::1；IPv4 映射地址等其他形式一律不算回环。"""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.version == 4:
        return addr in ipaddress.ip_network("127.0.0.0/8")
    return addr == ipaddress.IPv6Address("::1")


def check_bind_host(host: str, trusted_header: str | None) -> None:
    """启用可信身份头时只允许回环地址；未启用时不检查。无放行开关。"""
    if trusted_header is None:
        return
    if host == "localhost" or _is_loopback_literal(host):
        return
    raise ConfigError(
        f"启用可信身份头时 --host 只允许回环地址（127.0.0.0/8、::1、localhost）：{host!r}",
        exit_code=2,
    )


def _build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="python -m complib_mgr.http_api")
    p.add_argument("--complib-dir", "--complib", dest="complib_dir", type=Path, required=True)
    p.add_argument("--base-stub", "--base-slots", dest="base_slots", type=Path, required=True)
    p.add_argument("--catalog", type=Path, default=None)
    p.add_argument("--state", type=Path, default=None)
    p.add_argument("--port", type=_port, default=DEFAULT_PORT)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--project-root", action="append", default=[])
    p.add_argument("--trusted-identity-header", dest="trusted_identity_header", default=None, metavar="NAME")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        trusted_header = resolve_trusted_header(args.trusted_identity_header, os.environ)
        if trusted_header is None and args.host != "127.0.0.1":
            parser.error("--host 只允许 127.0.0.1")
        check_bind_host(args.host, trusted_header)
    except ConfigError as exc:
        print(f"错误：{exc.message}", file=sys.stderr)
        return 2
    try:
        project_roots = tuple(check_abs_path(root, "--project-root") for root in args.project_root)
    except ApiError as exc:
        parser.error(exc.message)
    try:
        config = ComplibConfig(
            complib_dir=args.complib_dir,
            base_slots_path=args.base_slots,
            catalog_path=args.catalog,
            state_path=args.state,
            trusted_identity_header=trusted_header,
        )
    except ComplibError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if trusted_header is not None:
        print(
            f"提示：已启用可信身份头 {trusted_header}；该头只能由本机反向代理设置，"
            "代理必须清除客户端自带的同名头。",
            file=sys.stderr,
        )
    app = create_app(config, project_roots=project_roots)
    app.run(host="127.0.0.1", port=args.port, threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
