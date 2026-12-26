"""已迁移零件库的 Master 和装配修订登记。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import fields, replace
from pathlib import Path
from typing import Any, TypeVar

from complib_mgr import archive, pdm_model, registry, search, store_tx, structure
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ValidationProblemError
from complib_mgr.models import SearchTrace, canonical_sha256, compute_search_trace_sha
from complib_mgr.pdm_model import (
    AuthorizationError, PartInputError, PartMaster, PartModel, PartNotFoundError, PartRevision,
    RevisionStateError, SearchTraceRequiredError, UnsuitableReasonRequiredError, UsageLink,
)
from complib_mgr.structure import StructureCycleError


class ModelNotMigratedError(ValidationProblemError):
    """库尚未迁移，无法登记零件（退出码 1）。"""

    exit_code = 1


_Result = TypeVar("_Result")


def _commit_with_retry(
    config: ComplibConfig,
    mutate: Callable[[PartModel], tuple[PartModel, _Result]],
) -> _Result:
    """在每轮新快照上校验并修改模型，提交成功后返回该轮结果。"""
    for attempt in range(8):
        reg, model = registry.load_part_model(config)
        if not model.persisted:
            raise ModelNotMigratedError("零件库尚未迁移，请先迁移")
        updated, result = mutate(model)
        data = pdm_model.dump_model(updated)
        try:
            store_tx.commit_strict(
                batch=[(model.path, model.doc_sha, data)],
                guards=[(reg.catalog.path, reg.catalog.catalog_sha)],
            )
        except store_tx.ConflictError:
            if attempt == 7:
                raise
        else:
            return result


def _checked_string(value: object, field: str, *, max_length: int, strip: bool = False) -> str:
    if not isinstance(value, str):
        raise PartInputError(f"{field} 必须是字符串")
    if strip:
        value = value.strip()
    if not 1 <= len(value) <= max_length:
        raise PartInputError(f"{field} 长度必须在 1–{max_length} 字符之间")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PartInputError(f"{field} 必须能用 UTF-8 编码") from exc
    return value


def _check_json_keys(value: Any) -> None:
    """JSON 对象的键必须是字符串，包括嵌套对象。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise PartInputError("attrs 的对象键必须是字符串")
            _check_json_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_json_keys(item)


def _checked_attrs(attrs: Mapping[str, Any] | None) -> dict:
    if attrs is None:
        return {}
    if not isinstance(attrs, Mapping):
        raise PartInputError("attrs 必须是 JSON 对象")
    result = dict(attrs)
    try:
        _check_json_keys(result)
    except RecursionError as exc:
        raise PartInputError("attrs 无法序列化为 JSON 对象") from exc
    # 其余 JSON 序列化及 UTF-8 校验由 dump_model 统一处理。
    return result


def _checked_search_trace(value: SearchTrace | Mapping[str, Any]) -> dict[str, Any]:
    required = {field.name for field in fields(SearchTrace)}
    if isinstance(value, SearchTrace):
        trace = {key: getattr(value, key) for key in required}
    elif isinstance(value, Mapping) and required == value.keys():
        trace = dict(value)
    else:
        raise PartInputError("建档检索留痕字段不完整或非法")

    for key in ("trace_id", "searched_at", "preferred_status", "trace_sha"):
        if not isinstance(trace[key], str) or not trace[key].strip():
            raise PartInputError(f"留痕 {key} 必须为非空字符串")
    for key in ("function_query", "interface_query", "category", "catalog_sha",
                "state_sha", "model_sha", "unsuitable_reason"):
        if trace[key] is not None and not isinstance(trace[key], str):
            raise PartInputError(f"留痕 {key} 必须为字符串或 None")
    pdm_model.parse_timestamp(trace["searched_at"])
    if trace["preferred_status"] not in search.PREFERRED_STATUSES:
        raise PartInputError("留痕 preferred_status 非法")
    if not isinstance(trace["hits"], (list, tuple)) or any(
        not isinstance(hit, dict) for hit in trace["hits"]
    ):
        raise PartInputError("留痕 hits 必须为对象列表")
    trace["hits"] = list(trace["hits"])
    try:
        # 统一为持久化 JSON 结构，检查所有字符串、键和数值可编码。
        _check_json_keys(trace)
        json.dumps(trace, ensure_ascii=False, allow_nan=False).encode("utf-8")
        payload = {key: val for key, val in trace.items()
                   if key not in ("trace_id", "trace_sha", "unsuitable_reason")}
        calculated = compute_search_trace_sha(**payload)
    except (TypeError, ValueError, RecursionError) as exc:
        raise PartInputError("建档检索留痕无法编码") from exc
    if calculated != trace["trace_sha"]:
        raise PartInputError("建档检索留痕摘要不符")
    return deepcopy(trace)


def create_master(
    config: ComplibConfig,
    *,
    name: str,
    category: str | None = None,
    package_name: str | None = None,
    target_dir: str | None = None,
    attrs: Mapping[str, Any] | None = None,
    search_trace: SearchTrace | Mapping[str, Any] | None = None,
    unsuitable_reason: str | None = None,
) -> PartMaster:
    """在当前库快照复核防重检索后，登记尚无修订的 Master。"""
    reg, model = registry.load_part_model(config)
    if not model.persisted:
        raise ModelNotMigratedError("零件库尚未迁移，请先迁移")

    checked_name = _checked_string(name, "name", max_length=200, strip=True)
    if category is not None and (
        not isinstance(category, str) or category not in pdm_model.CATEGORIES
    ):
        raise PartInputError("category 必须是零件、零件组、模块或 None")
    if package_name is not None:
        _checked_string(package_name, "package_name", max_length=200)
    if target_dir is not None:
        _checked_string(target_dir, "target_dir", max_length=200)
    checked_attrs = _revision_attrs(attrs)
    if unsuitable_reason is not None:
        _link_string(unsuitable_reason, "unsuitable_reason")
    if model.next_master_seq > 999999:
        raise PartInputError("Master 永久号已耗尽")
    if search_trace is None:
        raise SearchTraceRequiredError("首次建档必须提供检索留痕")
    trace = _checked_search_trace(search_trace)
    hits = search.compute_create_hits(
        reg, model, function_query=trace["function_query"],
        interface_query=trace["interface_query"],
        preferred_status=trace["preferred_status"], category=trace["category"],
    )
    if (hits != trace["hits"] or trace["catalog_sha"] != reg.catalog.catalog_sha
            or trace["state_sha"] != reg.state.state_sha
            or trace["model_sha"] != model.doc_sha):
        raise PartInputError("建档检索留痕已过期或与当前库不符")

    reason = unsuitable_reason if unsuitable_reason is not None else trace["unsuitable_reason"]
    if hits and (reason is None or not reason.strip()):
        raise UnsuitableReasonRequiredError("命中已有件时必须说明不适用理由")
    trace["unsuitable_reason"] = reason
    if any(master.name == checked_name for master in model.masters.values()):
        raise store_tx.ConflictError(f"Master 名称已存在：{checked_name}")
    master = PartMaster(
        master_id=f"M{model.next_master_seq:06d}",
        name=checked_name,
        category=category,
        package_name=package_name,
        target_dir=target_dir,
        attrs=checked_attrs,
        creation_search_trace=trace,
    )
    masters = dict(model.masters)
    masters[master.master_id] = master
    updated = replace(model, masters=masters, next_master_seq=model.next_master_seq + 1)
    store_tx.commit_strict(
        batch=[(model.path, model.doc_sha, pdm_model.dump_model(updated))],
        guards=[(reg.catalog.path, reg.catalog.catalog_sha), (reg.state.path, reg.state.state_sha)],
    )
    return master


def get_master_search_trace(config: ComplibConfig, master_id: str) -> dict[str, Any] | None:
    """只读查询 Master 的建档检索留痕。"""
    _, model = registry.load_part_model(config)
    if not isinstance(master_id, str) or master_id not in model.masters:
        raise PartNotFoundError(f"Master 不存在：{master_id!r}")
    return deepcopy(model.masters[master_id].creation_search_trace)


def _link_string(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise PartInputError(f"{field} 必须是字符串")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PartInputError(f"{field} 必须能用 UTF-8 编码") from exc
    return value


def _link_strings(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise PartInputError(f"{field} 必须是字符串列表")
    return tuple(_link_string(item, field) for item in value)


def _revision_attrs(attrs: Mapping[str, Any] | None) -> dict:
    result = _checked_attrs(attrs)
    # 在检查引用及修订状态前完成 JSON 和 UTF-8 校验。
    try:
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise PartInputError("attrs 必须是可编码的 JSON 对象") from exc
    return result


def _checked_links(links: Sequence[Mapping[str, Any]]) -> tuple[UsageLink, ...]:
    if not isinstance(links, Sequence) or isinstance(links, (str, bytes, bytearray)):
        raise PartInputError("links 必须是对象序列")
    allowed = {"child_master", "position", "optional", "alternates", "required_interface", "attrs"}
    positions = set()
    result = []
    for index, link in enumerate(links, 1):
        if not isinstance(link, Mapping):
            raise PartInputError("links 每项必须是对象")
        if not {"child_master", "position"} <= link.keys() or link.keys() - allowed:
            raise PartInputError("用法链接缺少必填键或含未知键")
        child = _link_string(link["child_master"], "child_master")
        position = _checked_string(link["position"], "position", max_length=64, strip=True)
        if position in positions:
            raise PartInputError("position 重复")
        positions.add(position)
        optional = link.get("optional", False)
        if not isinstance(optional, bool):
            raise PartInputError("optional 必须是布尔值")
        alternates = _link_strings(link.get("alternates", []), "alternates")
        if child in alternates or len(set(alternates)) != len(alternates):
            raise PartInputError("alternates 包含 child_master 或重复项")
        required = _link_strings(link.get("required_interface", []), "required_interface")
        if any(not item for item in required):
            raise PartInputError("required_interface 每项必须非空")
        attrs = link.get("attrs", {})
        if not isinstance(attrs, Mapping):
            raise PartInputError("链接 attrs 必须是对象")
        result.append(UsageLink(
            f"L{index}", child, position, optional, alternates, required, _revision_attrs(attrs)
        ))
    return tuple(result)


def _check_cycle(model: PartModel) -> None:
    cycle = structure.find_cycle(model)
    if cycle is not None:
        raise StructureCycleError(" -> ".join(cycle), cycle)


def _required_lifecycle_string(value: object, field: str) -> str:
    checked = _link_string(value, field)
    if not checked.strip():
        raise PartInputError(f"{field} 必须为非空字符串")
    return checked


def save_revision(
    config: ComplibConfig,
    master_id: str,
    *,
    links: Sequence[Mapping[str, Any]],
    attrs: Mapping[str, Any] | None = None,
    rev: int | None = None,
    author: str | None = None,
) -> PartRevision:
    """新建或整体覆盖无自有代码的草稿修订。"""
    def mutate(model: PartModel) -> tuple[PartModel, PartRevision]:
        if rev is not None and (type(rev) is not int or rev <= 0):
            raise PartInputError("rev 必须是正整数")
        if (not isinstance(master_id, str)
                or not re.fullmatch(r"M[0-9]{6}", master_id)
                or master_id not in model.masters):
            raise PartNotFoundError(f"Master 不存在或格式非法：{master_id!r}")

        existing = [item for item in model.revisions.values() if item.master_id == master_id]
        target = None
        if rev is None:
            number = max((item.rev for item in existing), default=0) + 1
        else:
            target = next((item for item in existing if item.rev == rev), None)
            if target is None:
                raise PartNotFoundError("指定修订不存在")
            number = rev

        checked_links = _checked_links(links)
        checked_attrs = _revision_attrs(attrs)
        for link in checked_links:
            for child in (link.child_master, *link.alternates):
                if child not in model.masters:
                    raise PartNotFoundError(f"引用的 Master 不存在：{child!r}")
        if target is not None and (target.state != "draft" or target.has_code):
            raise RevisionStateError("只能覆盖无自有代码的草稿修订")
        if target is not None and target.author is not None and target.author != author:
            raise pdm_model.AuthorizationError("只有草稿作者才能覆盖修订")
        if author is not None:
            _required_lifecycle_string(author, "author")

        try:
            rev_id = f"{master_id}-{number}"
        except ValueError as exc:
            raise PartInputError("rev 无法序列化") from exc
        revision = PartRevision(
            rev_id, master_id, number, "draft", False, None, None,
            checked_links, checked_attrs, author=author,
            return_reason=target.return_reason if target is not None else None,
        )
        revisions = dict(model.revisions)
        revisions[revision.rev_id] = revision
        updated = replace(model, revisions=revisions)
        _check_cycle(updated)
        return updated, revision

    return _commit_with_retry(config, mutate)


def _checked_rev_ids(rev_ids: object) -> tuple[str, ...]:
    if (not isinstance(rev_ids, Sequence)
            or isinstance(rev_ids, (str, bytes, bytearray))):
        raise PartInputError("rev_ids 必须是字符串序列")
    result = tuple(rev_ids)
    if not result:
        raise PartInputError("rev_ids 不能为空")
    if any(not isinstance(item, str) for item in result):
        raise PartInputError("rev_ids 每项必须是字符串")
    if len(set(result)) != len(result):
        raise PartInputError("rev_ids 含重复项")
    return result


def _transition_model(
    model: PartModel,
    rev_ids: Sequence[str],
    *,
    to_state: str,
    author: str | None = None,
    ecr_id: str | None = None,
    reviewer: str | None = None,
    reason: str | None = None,
    released_at: str | None = None,
) -> PartModel:
    """构造生命周期迁移的候选模型，授权及变更单校验由调用方负责。"""
    checked = _checked_rev_ids(rev_ids)
    for rev_id in checked:
        _link_string(rev_id, "rev_id")
        if rev_id not in model.revisions:
            raise PartNotFoundError(f"修订不存在：{rev_id!r}")

    if to_state == "in_review":
        source_state = "draft"
    elif to_state in ("draft", "released"):
        source_state = "in_review"
    else:
        raise RevisionStateError(f"未知目标状态：{to_state!r}")
    for rev_id in checked:
        if model.revisions[rev_id].state != source_state:
            raise RevisionStateError(f"修订不能迁移到 {to_state}：{rev_id}")

    if to_state == "in_review":
        fields = dict(author=_required_lifecycle_string(author, "author"),
                      review_ecr_id=_required_lifecycle_string(ecr_id, "ecr_id"),
                      return_reason=None)
    elif to_state == "draft":
        fields = dict(review_ecr_id=None,
                      return_reason=_required_lifecycle_string(reason, "reason"))
    else:
        fields = dict(reviewed_by=_required_lifecycle_string(reviewer, "reviewer"),
                      released_at=_required_lifecycle_string(released_at, "released_at"))
        pdm_model.parse_timestamp(fields["released_at"])

    revisions = dict(model.revisions)
    for rev_id in checked:
        revisions[rev_id] = replace(revisions[rev_id], state=to_state, **fields)
    candidate = replace(model, revisions=revisions)
    if to_state == "released":
        # 整批设为 released 后再解析，支持同批装配件和子件。
        snapshots = {
            rev_id: structure.build_resolved_snapshot(candidate, rev_id)
            for rev_id in checked if revisions[rev_id].links
        }
        for rev_id, snapshot in snapshots.items():
            revisions[rev_id] = replace(revisions[rev_id], resolved_snapshot=snapshot)
    return candidate


def _lifecycle_rev_ids(rev_ids: object) -> tuple[str, ...]:
    checked = _checked_rev_ids(rev_ids)
    for rev_id in checked:
        _required_lifecycle_string(rev_id, "rev_id")
    return checked


def _reviewer_set(reviewers: object) -> set[str]:
    if not isinstance(reviewers, Sequence) or isinstance(reviewers, (str, bytes, bytearray)):
        raise PartInputError("authorized_reviewers 必须是字符串序列")
    return {_required_lifecycle_string(item, "authorized_reviewers") for item in reviewers}


def _ecr_filename(ecr_id: str) -> str:
    # 现有变更单编号自带 ECR- 前缀，也接受单独的编号。
    return f"{ecr_id if ecr_id.startswith('ECR-') else 'ECR-' + ecr_id}.json"


def _read_lifecycle_ecr(
    config: ComplibConfig, ecr_id: str, rev_ids: tuple[str, ...],
) -> tuple[Path, str, dict[str, Any]]:
    if any(char in ecr_id for char in ("/", "\\", "\x00")):
        raise RevisionStateError("ECR 编号非法或不存在")
    directory = config.changes_dir if config.changes_dir is not None else config.complib_dir.parent / "changes"
    path = Path(directory).absolute() / _ecr_filename(ecr_id)
    data = store_tx.read_consistent([path])[path]
    if data is None:
        raise RevisionStateError(f"ECR 不存在：{ecr_id}")
    try:
        doc = json.loads(data.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("status") != "in_review":
            raise RevisionStateError("ECR 必须处于 in_review 状态")
        bound = doc.get("bound_rev_ids")
        if not isinstance(bound, list) or sorted(_lifecycle_rev_ids(bound)) != sorted(rev_ids):
            raise RevisionStateError("rev_ids 必须与 ECR 绑定的全部修订一致")
        _required_lifecycle_string(doc.get("author"), "ECR author")
    except (ValueError, RecursionError, PartInputError) as exc:
        raise RevisionStateError("ECR 文件内容非法") from exc
    return path, canonical_sha256(data), doc


def _read_guarded_lifecycle_ecr(
    config: ComplibConfig, ecr_id: str, rev_ids: tuple[str, ...],
    ecr_guard: tuple[Path, str | None] | None,
) -> tuple[Path, str, dict[str, Any], list[tuple[Path, str | None]]]:
    try:
        path, sha, doc = _read_lifecycle_ecr(config, ecr_id, rev_ids)
    except RevisionStateError:
        if ecr_guard is not None:
            guard_path, expected = ecr_guard
            data = store_tx.read_consistent([guard_path])[guard_path]
            current = canonical_sha256(data) if data is not None else None
            if current != expected:
                raise store_tx.ConflictError(f"ECR 旧 sha 不符：{guard_path}")
        raise
    if ecr_guard is None:
        return path, sha, doc, []
    if ecr_guard[0] == path:
        # ECR 已在 batch 中，其旧 sha 将由 commit_strict 持锁核对。
        if ecr_guard[1] != sha:
            raise store_tx.ConflictError(f"ECR 旧 sha 不符：{path}")
        return path, sha, doc, []
    return path, sha, doc, [ecr_guard]


def submit_for_review(
    config: ComplibConfig, rev_ids: Sequence[str], *, author: str, ecr_id: str,
) -> tuple[PartRevision, ...]:
    """修复 ECR 已送审但绑定修订仍为 draft 的状态分裂。"""
    reg, model = registry.load_part_model(config)
    if not model.persisted:
        raise ModelNotMigratedError("零件库尚未迁移，请先迁移")
    checked = _lifecycle_rev_ids(rev_ids)
    _required_lifecycle_string(author, "author")
    _required_lifecycle_string(ecr_id, "ecr_id")
    path, sha, doc = _read_lifecycle_ecr(config, ecr_id, checked)
    if doc["author"] != author:
        raise AuthorizationError("只有 ECR 作者才能送审")
    for rid in checked:
        if rid not in model.revisions or model.revisions[rid].state != "draft":
            raise RevisionStateError(f"绑定修订必须处于 draft 状态：{rid}")
    updated = _transition_model(model, checked, to_state="in_review", author=author, ecr_id=ecr_id)
    _check_cycle(updated)
    store_tx.commit_strict(
        batch=[(model.path, model.doc_sha, pdm_model.dump_model(updated))],
        guards=[(reg.catalog.path, reg.catalog.catalog_sha), (reg.state.path, reg.state.state_sha),
                (path, sha)],
    )
    return tuple(updated.revisions[rid] for rid in checked)


def return_to_draft(
    config: ComplibConfig, rev_ids: Sequence[str], *, reviewer: str,
    authorized_reviewers: Sequence[str], ecr_id: str, reason: str,
    ecr_guard: tuple[Path, str | None] | None = None,
) -> tuple[PartRevision, ...]:
    """原子退回纯生命周期变更单及其全部绑定修订。"""
    reg, model = registry.load_part_model(config)
    if not model.persisted:
        raise ModelNotMigratedError("零件库尚未迁移，请先迁移")
    checked = _lifecycle_rev_ids(rev_ids)
    _required_lifecycle_string(reviewer, "reviewer")
    _required_lifecycle_string(ecr_id, "ecr_id")
    _required_lifecycle_string(reason, "reason")
    supplied = _reviewer_set(authorized_reviewers)
    path, sha, doc, extra_guards = _read_guarded_lifecycle_ecr(config, ecr_id, checked, ecr_guard)
    try:
        if not isinstance(doc.get("authorized_reviewers"), list):
            raise PartInputError("ECR authorized_reviewers 必须是列表")
        authorized = _reviewer_set(doc["authorized_reviewers"])
    except PartInputError as exc:
        raise RevisionStateError("ECR 授权名单非法") from exc
    if supplied != authorized or reviewer not in authorized or reviewer == doc["author"]:
        raise AuthorizationError("评审人或授权名单与 ECR 授权不符")
    items = doc.get("items")
    if not isinstance(items, list):
        raise RevisionStateError("ECR items 必须是列表")
    if items:
        raise RevisionStateError("整单退回请使用 change.return_ecr")
    for rid in checked:
        revision = model.revisions.get(rid)
        if (revision is None or revision.state != "in_review"
                or revision.review_ecr_id is None
                or _ecr_filename(revision.review_ecr_id) != path.name):
            raise RevisionStateError(f"修订未处于该 ECR 的评审状态：{rid}")
    updated = _transition_model(model, checked, to_state="draft", reason=reason)
    doc.update(status="returned", return_reason=reason, returned_by=reviewer)
    try:
        ecr_data = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2,
                               allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise RevisionStateError("ECR 文件内容非法") from exc
    store_tx.commit_strict(
        batch=[(model.path, model.doc_sha, pdm_model.dump_model(updated)),
               (path, sha, ecr_data)],
        guards=[(reg.catalog.path, reg.catalog.catalog_sha), (reg.state.path, reg.state.state_sha),
                *extra_guards],
    )
    return tuple(updated.revisions[rid] for rid in checked)


_submit_for_review = submit_for_review
_return_to_draft = return_to_draft


def release_revisions(
    config: ComplibConfig, rev_ids: Sequence[str], *, reviewer: str,
    authorized_reviewers: Sequence[str], ecr_id: str,
    ecr_guard: tuple[Path, str | None] | None = None,
) -> tuple[PartRevision, ...]:
    """原子批准纯生命周期 ECR 并发布其全部绑定修订。"""
    for attempt in range(8):
        reg, model = registry.load_part_model(config, require_state=True)
        if not model.persisted:
            raise ModelNotMigratedError("零件库尚未迁移，请先迁移")
        checked = _lifecycle_rev_ids(rev_ids)
        _required_lifecycle_string(reviewer, "reviewer")
        _required_lifecycle_string(ecr_id, "ecr_id")
        supplied = _reviewer_set(authorized_reviewers)
        path, sha, doc, extra_guards = _read_guarded_lifecycle_ecr(config, ecr_id, checked, ecr_guard)
        items = doc.get("items")
        if not isinstance(items, list):
            raise RevisionStateError("ECR items 必须是列表")
        if items:
            raise RevisionStateError("整单发布请使用 change.approve_ecr")

        try:
            if not isinstance(doc.get("authorized_reviewers"), list):
                raise PartInputError("ECR authorized_reviewers 必须是列表")
            authorized = _reviewer_set(doc["authorized_reviewers"])
        except PartInputError as exc:
            raise RevisionStateError("ECR 授权名单非法") from exc

        for rid in checked:
            if rid not in model.revisions:
                raise PartNotFoundError(f"修订不存在：{rid!r}")
        for rid in checked:
            revision = model.revisions[rid]
            if (revision.state != "in_review" or revision.review_ecr_id is None
                    or _ecr_filename(revision.review_ecr_id) != path.name):
                raise RevisionStateError(f"修订未处于该 ECR 的评审状态：{rid}")
        if (supplied != authorized or reviewer not in authorized or reviewer == doc["author"]
                or any(model.revisions[rid].author == reviewer for rid in checked)):
            raise AuthorizationError("评审人或授权名单与 ECR 授权不符")

        dangling = structure.find_dangling_references(model)
        if dangling:
            raise PartInputError("; ".join(problem.message for problem in dangling))
        _check_cycle(model)

        # 闭包解析时整批视为已发布，冻结快照留给生命周期迁移原语。
        revisions = dict(model.revisions)
        for rid in checked:
            revisions[rid] = replace(revisions[rid], state="released")
        candidate = replace(model, revisions=revisions)
        active = {part_id for part_id, entry in reg.state.entries.items()
                  if entry.status == "active"}
        violations = structure.check_release_closure(
            candidate, checked, active_legacy_part_ids=active,
        )
        if violations:
            raise structure.ReleaseDependencyError(tuple(violations))

        released_at = archive.utc_now_iso()
        updated = _transition_model(model, checked, to_state="released",
                                    reviewer=reviewer, released_at=released_at)
        cards = doc.get("review_cards", [])
        if not isinstance(cards, list):
            raise RevisionStateError("ECR review_cards 必须是列表")
        try:
            candidate_sha = _required_lifecycle_string(doc.get("candidate_sha"), "candidate_sha")
            doc.update(status="approved", approved_by=reviewer, review_cards=[
                *cards, dict(reviewer=reviewer, decision="approve", comment="",
                             reviewed_at=released_at, candidate_sha=candidate_sha),
            ])
            ecr_data = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2,
                                   allow_nan=False) + "\n").encode("utf-8")
        except (PartInputError, TypeError, ValueError, RecursionError) as exc:
            raise RevisionStateError("ECR 文件内容非法") from exc
        try:
            store_tx.commit_strict(
                batch=[(model.path, model.doc_sha, pdm_model.dump_model(updated)),
                       (path, sha, ecr_data)],
                guards=[(reg.catalog.path, reg.catalog.catalog_sha),
                        (reg.state.path, reg.state.state_sha), *extra_guards],
            )
        except store_tx.ConflictError:
            if ecr_guard is not None or attempt == 7:
                raise
        else:
            return tuple(updated.revisions[rid] for rid in checked)


def release_revision(
    config: ComplibConfig, rev_id: str, *, reviewer: str,
    authorized_reviewers: Sequence[str], ecr_id: str,
) -> PartRevision:
    """发布只绑定单个修订的纯生命周期 ECR。"""
    return release_revisions(config, [rev_id], reviewer=reviewer,
                             authorized_reviewers=authorized_reviewers, ecr_id=ecr_id)[0]


_release_revision = release_revision
_release_revisions = release_revisions
