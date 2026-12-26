"""零件模型的数据类、异常及 PARTS.json 的纯函数编解码。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from complib_mgr.config import ComplibConfig
from complib_mgr.errors import FatalError, ValidationProblemError
from complib_mgr.models import BlockEntry

CATEGORIES = ("零件", "零件组", "模块")
_MASTER_ID = re.compile(r"M[0-9]{6}")
_REV_ID = re.compile(r"M[0-9]{6}-[1-9][0-9]*")


# ---------------------------------------------------------------------------
# 数据类（全部 frozen；dict 默认值用 default_factory）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageLink:
    """父 Revision 到子 Master 的用法链接。"""

    link_id: str
    child_master: str
    position: str
    optional: bool = False
    alternates: tuple[str, ...] = ()
    required_interface: tuple[str, ...] = ()
    attrs: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PartMaster:
    """零件主（永久身份）。master_id 无含义、永久、不复用。"""

    master_id: str
    name: str
    category: str | None
    package_name: str | None
    target_dir: str | None
    attrs: dict
    superseded_by: str | None = None
    creation_search_trace: dict[str, Any] | None = None


@dataclass(frozen=True)
class PartRevision:
    """Master 下的一个修订。rev_id = f'{master_id}-{rev}'，rev 从 1 起。"""

    rev_id: str
    master_id: str
    rev: int
    state: str
    has_code: bool
    legacy_part_id: str | None
    entry_sha: str | None
    links: tuple[UsageLink, ...]
    attrs: dict
    released_at: str | None = None
    resolved_snapshot: dict[str, str] = field(default_factory=dict)
    author: str | None = None
    review_ecr_id: str | None = None
    reviewed_by: str | None = None
    return_reason: str | None = None


@dataclass(frozen=True)
class PartModel:
    """零件模型整体视图。persisted=True 表示来自 PARTS.json，否则由 CATALOG 现场推导。"""

    path: Path
    persisted: bool
    doc_sha: str | None
    next_master_seq: int
    masters: dict[str, PartMaster]
    revisions: dict[str, PartRevision]
    aliases: dict[str, str]
    pending_part_ids: tuple[str, ...] = ()
    migration_seq: int | None = None


@dataclass(frozen=True)
class ResolutionRule:
    mode: str = "latest_released"
    as_of: str | None = None
    baseline_seq: int | None = None
    baseline_revisions: dict[str, str] = field(default_factory=dict)
    baseline_legacy: bool = False


# ---------------------------------------------------------------------------
# 异常（基类与退出码沿用 errors.py）
# ---------------------------------------------------------------------------


class PartModelLoadError(FatalError):
    """模型读不出来（退出码 2）。

    source='document'：PARTS.json 不合法或与 CATALOG 对不上；
    source='derive'：从 CATALOG 推导或补出失败。
    """

    exit_code = 2

    def __init__(self, message: str, source: str = "document") -> None:
        super().__init__(message)
        self.source = source


class PartInputError(ValidationProblemError):
    """输入类型、取值、长度不合法，或字符串不能 UTF-8 编码（退出码 1）。"""

    exit_code = 1


class SearchTraceRequiredError(PartInputError):
    """建档缺少检索留痕（退出码 1）。"""

    exit_code = 1


class UnsuitableReasonRequiredError(PartInputError):
    """检索命中已有件但缺少不适用理由（退出码 1）。"""

    exit_code = 1


class PartNotFoundError(ValidationProblemError):
    """master_id、rev_id、别名不存在，或 id 格式非法（退出码 1）。"""

    exit_code = 1


class RevisionStateError(ValidationProblemError):
    """修订状态不允许该操作（退出码 1）。"""

    exit_code = 1


class AuthorizationError(ValidationProblemError):
    """角色权限不满足操作要求（退出码 1）。"""

    exit_code = 1


class SnapshotIntegrityError(ValidationProblemError):
    """冻结快照缺失应有的键，或快照与用法链接不符。"""

    exit_code = 1


def parse_timestamp(value: str) -> datetime:
    """解析含日期和时间的 ISO 时间戳，并统一转换为 UTC。"""
    if not isinstance(value, str) or not value:
        raise PartInputError("时间戳必须为非空字符串")
    try:
        value.encode("utf-8")
        # fromisoformat 也接受纯日期，需单独排除（包括纯日期加 Z）。
        try:
            date.fromisoformat(value.removesuffix("Z"))
        except ValueError:
            pass
        else:
            raise ValueError("时间戳必须包含时间")
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        result = datetime.fromisoformat(normalized)
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise PartInputError(f"时间戳不合法：{value!r}") from exc


def validate_resolution_rule(rule: ResolutionRule, model: PartModel | None = None) -> None:
    """校验解析模式、时间戳及基线修订映射。"""
    if rule.mode not in ("latest_released", "as_of", "baseline", "snapshot"):
        raise PartInputError(f"解析模式不合法：{rule.mode!r}")
    if rule.mode == "as_of":
        parse_timestamp(rule.as_of)
    if not isinstance(rule.baseline_revisions, dict):
        raise PartInputError("baseline_revisions 必须为字典")
    for master_id, rev_id in rule.baseline_revisions.items():
        if (not isinstance(master_id, str) or not _MASTER_ID.fullmatch(master_id)
                or not isinstance(rev_id, str) or not _REV_ID.fullmatch(rev_id)):
            raise PartInputError(f"基线修订映射格式不合法：{master_id!r} -> {rev_id!r}")
        if model is not None:
            revision = model.revisions.get(rev_id)
            if (master_id not in model.masters or revision is None
                    or revision.master_id != master_id or revision.state != "released"):
                raise PartInputError(f"基线修订不存在、归属不符或未发布：{master_id!r} -> {rev_id!r}")


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------


def model_path(config: ComplibConfig) -> Path:
    """返回 PARTS.json 的位置。纯计算，不访问磁盘。

    与 STATE.json 同目录：state_path 给出时取其父目录，否则取 complib_dir 的父目录。
    """
    if config.state_path is not None:
        return config.state_path.parent / "PARTS.json"
    return config.complib_dir.parent / "PARTS.json"


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _field(obj: dict, key: str, *types: type) -> Any:
    if key not in obj or type(obj[key]) not in types:
        raise ValueError(f"{key} 缺失或类型不合法")
    return obj[key]


def _optional_nonblank_string(obj: dict, key: str) -> str | None:
    value = obj.get(key)
    if value is not None and (type(value) is not str or not value.strip()):
        raise ValueError(f"{key} 必须为非空字符串或 null")
    return value


def _record(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} 必须是对象")
    return value


def _string_tuple(obj: dict, key: str) -> tuple[str, ...]:
    values = _field(obj, key, list)
    if any(not isinstance(value, str) for value in values):
        raise ValueError(f"{key} 必须是字符串数组")
    return tuple(values)


def _validate_utf8_strings(value: Any) -> None:
    # JSON 转义可以把孤立代理字符带入原本合法的 UTF-8 字节流。
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _validate_utf8_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _validate_utf8_strings(item)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} 不是合法的 JSON 值")


def _parse_creation_search_trace(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    trace = _record(value, "creation_search_trace")
    for key in ("trace_id", "preferred_status", "trace_sha"):
        if not _field(trace, key, str):
            raise ValueError(f"{key} 必须为非空字符串")
    parse_timestamp(_field(trace, "searched_at", str))
    hits = _field(trace, "hits", list)
    for hit in hits:
        _record(hit, "hits 项")
    for key in (
        "function_query", "interface_query", "category", "catalog_sha",
        "state_sha", "model_sha", "unsuitable_reason",
    ):
        if key in trace:
            _field(trace, key, str, type(None))
    if hits and not _optional_nonblank_string(trace, "unsuitable_reason"):
        raise ValueError("hits 非空时必须填写 unsuitable_reason")
    return trace


def _parse_masters(records: list) -> dict[str, PartMaster]:
    masters = {}
    for record in records:
        obj = _record(record, "Master")
        master_id = _field(obj, "master_id", str)
        if not _MASTER_ID.fullmatch(master_id) or master_id in masters:
            raise ValueError(f"master_id 格式不合法或重复：{master_id!r}")
        category = _field(obj, "category", str, type(None))
        if category is not None and category not in CATEGORIES:
            raise ValueError(f"{master_id} 的 category 不合法")
        masters[master_id] = PartMaster(
            master_id=master_id,
            name=_field(obj, "name", str),
            category=category,
            package_name=_field(obj, "package_name", str, type(None)),
            target_dir=_field(obj, "target_dir", str, type(None)),
            attrs=_field(obj, "attrs", dict),
            superseded_by=_field(obj, "superseded_by", str, type(None)),
            creation_search_trace=_parse_creation_search_trace(obj.get("creation_search_trace")),
        )

    for master in masters.values():
        successor = master.superseded_by
        if successor is not None and (successor not in masters or successor == master.master_id):
            raise ValueError(f"{master.master_id} 的 superseded_by 引用不合法")
    return masters


def _parse_links(records: list, masters: dict[str, PartMaster]) -> tuple[UsageLink, ...]:
    links = []
    link_ids = set()
    positions = set()
    for record in records:
        obj = _record(record, "用法链接")
        link_id = _field(obj, "link_id", str)
        if link_id in link_ids:
            raise ValueError(f"link_id 重复：{link_id!r}")
        position = _field(obj, "position", str)
        stripped_position = position.strip()
        if not 1 <= len(stripped_position) <= 64 or stripped_position in positions:
            raise ValueError(f"position 长度不合法或重复：{position!r}")

        child = _field(obj, "child_master", str)
        if child not in masters:
            raise ValueError(f"child_master 不存在：{child!r}")
        alternates = _string_tuple(obj, "alternates")
        if child in alternates or len(set(alternates)) != len(alternates):
            raise ValueError(f"{link_id!r} 的 alternates 包含 child_master 或重复项")
        if any(alternate not in masters for alternate in alternates):
            raise ValueError(f"{link_id!r} 的 alternates 引用了不存在的 Master")

        links.append(UsageLink(
            link_id=link_id,
            child_master=child,
            position=position,
            optional=_field(obj, "optional", bool),
            alternates=alternates,
            required_interface=_string_tuple(obj, "required_interface"),
            attrs=_field(obj, "attrs", dict),
        ))
        link_ids.add(link_id)
        positions.add(stripped_position)
    return tuple(links)


def _parse_revisions(records: list, masters: dict[str, PartMaster]) -> dict[str, PartRevision]:
    revisions = {}
    for record in records:
        obj = _record(record, "修订")
        master_id = _field(obj, "master_id", str)
        if master_id not in masters:
            raise ValueError(f"修订所属的 Master 不存在：{master_id!r}")
        rev = _field(obj, "rev", int)
        rev_id = _field(obj, "rev_id", str)
        if rev < 1 or rev_id != f"{master_id}-{rev}" or rev_id in revisions:
            raise ValueError(f"rev 或 rev_id 不合法，或 rev_id 重复：{rev_id!r}")

        state = _field(obj, "state", str)
        if state not in ("draft", "in_review", "released"):
            raise ValueError(f"{rev_id} 的 state 不合法")
        has_code = _field(obj, "has_code", bool)
        legacy_part_id = _field(obj, "legacy_part_id", str, type(None))
        entry_sha = _field(obj, "entry_sha", str, type(None))
        if has_code and (not legacy_part_id or not entry_sha):
            raise ValueError(f"{rev_id} 带代码，必须填写 legacy_part_id 和 entry_sha")
        if not has_code and (legacy_part_id is not None or entry_sha is not None):
            raise ValueError(f"{rev_id} 为纯装配修订，legacy_part_id 和 entry_sha 必须为 null")

        released_at = obj.get("released_at")
        if released_at is not None:
            if state != "released":
                raise ValueError(f"{rev_id} 的 released_at 必须为 null")
            parse_timestamp(released_at)
        snapshot = obj.get("resolved_snapshot")
        if snapshot is None:
            snapshot = {}
        if not isinstance(snapshot, dict) or any(
            not key or not isinstance(key, str) or not isinstance(value, str)
            for key, value in snapshot.items()
        ):
            raise ValueError(f"{rev_id} 的 resolved_snapshot 必须为非空字符串键到字符串的映射")
        if snapshot and (has_code or state != "released"):
            raise ValueError(f"{rev_id} 的 resolved_snapshot 必须为空")

        author = _optional_nonblank_string(obj, "author")
        review_ecr_id = _optional_nonblank_string(obj, "review_ecr_id")
        reviewed_by = _optional_nonblank_string(obj, "reviewed_by")
        return_reason = _optional_nonblank_string(obj, "return_reason")
        if state == "in_review" and (author is None or review_ecr_id is None):
            raise ValueError(f"{rev_id} 评审中修订必须填写 author 和 review_ecr_id")

        revisions[rev_id] = PartRevision(
            rev_id=rev_id,
            master_id=master_id,
            rev=rev,
            state=state,
            has_code=has_code,
            legacy_part_id=legacy_part_id,
            entry_sha=entry_sha,
            links=_parse_links(_field(obj, "links", list), masters),
            attrs=_field(obj, "attrs", dict),
            released_at=released_at,
            resolved_snapshot=snapshot,
            author=author,
            review_ecr_id=review_ecr_id,
            reviewed_by=reviewed_by,
            return_reason=return_reason,
        )
    return revisions


def _validate_snapshots(revisions: dict[str, PartRevision]) -> None:
    for root in revisions.values():
        snapshot = root.resolved_snapshot
        if not snapshot:
            continue
        selected = {"": root}
        # 排序确保父路径先于子路径校验，子路径使用根快照选定的父修订。
        for path_key, rev_id in sorted(snapshot.items()):
            parent_path, _, link_id = path_key.rpartition("/")
            parent = selected.get(parent_path)
            child = revisions.get(rev_id)
            if (not link_id or path_key.startswith("/") or parent is None
                    or child is None or child.state != "released"
                    or not any(link.link_id == link_id and link.child_master == child.master_id
                               for link in parent.links)):
                raise ValueError(f"{root.rev_id} 的快照路径 {path_key!r} 或修订 {rev_id!r} 不合法")
            selected[path_key] = child


def parse_model(data: bytes, path: Path) -> PartModel:
    """解析并校验 PARTS.json 字节，保留原始字节的摘要。"""
    try:
        if not isinstance(data, bytes):
            raise ValueError("PARTS.json 输入必须是字节")
        doc = _record(json.loads(data.decode("utf-8"), parse_constant=_reject_json_constant), "PARTS.json")
        _validate_utf8_strings(doc)
        if _field(doc, "schema", int) != 1:
            raise ValueError("schema 必须为 1")
        migration_seq = _field(doc, "migration_seq", int)
        if not _positive_int(migration_seq):
            raise ValueError("migration_seq 必须为正整数")

        masters = _parse_masters(_field(doc, "masters", list))
        next_master_seq = _field(doc, "next_master_seq", int)
        max_master_seq = max((int(master_id[1:]) for master_id in masters), default=0)
        if next_master_seq <= max_master_seq:
            raise ValueError("next_master_seq 必须大于已有最大序号")
        revisions = _parse_revisions(_field(doc, "revisions", list), masters)
        _validate_snapshots(revisions)

        aliases = _field(doc, "aliases", dict)
        expected_aliases = {}
        for revision in revisions.values():
            if revision.has_code:
                legacy_part_id = revision.legacy_part_id
                if legacy_part_id in expected_aliases:
                    raise ValueError(f"legacy_part_id 重复：{legacy_part_id!r}")
                expected_aliases[legacy_part_id] = revision.rev_id
        if aliases != expected_aliases:
            raise ValueError("aliases 必须与带代码的修订按 legacy_part_id 一一对应")
    except (ValueError, RecursionError, PartInputError) as exc:
        raise PartModelLoadError(f"{path}: {exc}", source="document") from exc

    return PartModel(
        path=path,
        persisted=True,
        doc_sha=sha256(data).hexdigest(),
        next_master_seq=next_master_seq,
        masters=masters,
        revisions=revisions,
        aliases=aliases,
        pending_part_ids=(),
        migration_seq=migration_seq,
    )


def _record_fields(record: PartMaster | PartRevision | UsageLink) -> dict:
    return {item.name: getattr(record, item.name) for item in fields(record)}


def dump_model(model: PartModel) -> bytes:
    """按固定顺序将模型的持久字段编为 UTF-8 JSON。"""
    if not _positive_int(model.migration_seq):
        raise PartInputError("migration_seq 必须为正整数")

    masters = sorted(model.masters.values(), key=lambda master: master.master_id)
    revisions = sorted(model.revisions.values(), key=lambda revision: (revision.master_id, revision.rev))
    master_records = []
    for master in masters:
        record = _record_fields(master)
        if master.creation_search_trace is None:
            del record["creation_search_trace"]
        master_records.append(record)
    doc = {
        "schema": 1,
        "migration_seq": model.migration_seq,
        "next_master_seq": model.next_master_seq,
        "masters": master_records,
        "revisions": [
            dict(_record_fields(revision), links=[_record_fields(link) for link in revision.links])
            for revision in revisions
        ],
        "aliases": model.aliases,
    }
    try:
        value = json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False)
        return (value + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise PartInputError(f"模型无法序列化为 UTF-8 JSON：{exc}") from exc


def _validate_registration_strings(part_id: str, values: Sequence[object]) -> None:
    if any(not isinstance(value, str) for value in values):
        raise PartInputError(f"{part_id!r} 的条目字段必须是字符串")
    try:
        for value in values:
            _validate_utf8_strings(value)
    except UnicodeEncodeError as exc:
        raise PartInputError(f"{part_id!r} 的条目字段不能用 UTF-8 编码") from exc


def register_entries(
    model: PartModel,
    entries: Sequence[BlockEntry],
    *,
    categories: Mapping[str, str | None] | None = None,
    released_at: str | None = None,
) -> PartModel:
    """按 CATALOG 顺序分配身份，再用完整别名表建立用法链接。"""
    if released_at is not None:
        released_at = parse_timestamp(released_at).isoformat()
    if not entries:
        return model
    categories = categories if categories is not None else {}
    entry_ids = {entry.part_id for entry in entries}
    for part_id, category in categories.items():
        if part_id not in entry_ids or (category is not None and category not in CATEGORIES):
            raise PartInputError(f"{part_id!r} 的分类不合法：{category!r}")

    masters = dict(model.masters)
    revisions = dict(model.revisions)
    aliases = dict(model.aliases)
    next_master_seq = model.next_master_seq
    max_revs: dict[str, int] = {}
    for revision in revisions.values():
        max_revs[revision.master_id] = max(max_revs.get(revision.master_id, 0), revision.rev)

    versions_by_name: dict[str, dict[int, str]] = {}
    for part_id in aliases:
        name, version = part_id.rsplit("@", 1)
        versions_by_name.setdefault(name, {})[int(version)] = part_id

    for entry in entries:
        part_id = entry.part_id
        values = (part_id, entry.name, entry.entry_sha, *entry.depends)
        if entry.replaces is not None:
            values += (entry.replaces,)
        _validate_registration_strings(part_id, values)
        if part_id in aliases:
            raise PartInputError(f"零件号重复：{part_id!r}")

        versions = versions_by_name.setdefault(entry.name, {})
        predecessor_id = entry.replaces
        if predecessor_id not in aliases:
            lower_version = max((version for version in versions if version < entry.version), default=None)
            predecessor_id = versions.get(lower_version) if lower_version is not None else None

        predecessor_master_id = None
        compatible = False
        if predecessor_id is not None:
            predecessor_master_id = revisions[aliases[predecessor_id]].master_id
            predecessor_name, predecessor_version = predecessor_id.rsplit("@", 1)
            compatible = predecessor_name == entry.name and int(predecessor_version) in entry.compat

        category = categories.get(part_id)
        if predecessor_master_id is not None and compatible:
            master_id = predecessor_master_id
            if category is not None and category != masters[master_id].category:
                raise PartInputError(f"{part_id!r} 的分类与 Master {master_id} 不一致")
        else:
            if next_master_seq > 999999:
                raise PartInputError("Master 永久号已耗尽")
            master_id = f"M{next_master_seq:06d}"
            next_master_seq += 1
            package_name = entry.raw.get("package_name", entry.attrs.get("package_name"))
            target_dir = entry.raw.get("target_dir", entry.attrs.get("target_dir"))
            _validate_registration_strings(part_id, tuple(
                value for value in (package_name, target_dir) if value is not None
            ))
            masters[master_id] = PartMaster(
                master_id=master_id,
                name=entry.name,
                category=category,
                package_name=package_name,
                target_dir=target_dir,
                attrs={},
            )
            if predecessor_master_id is not None:
                predecessor = masters[predecessor_master_id]
                if predecessor.superseded_by is None:
                    masters[predecessor_master_id] = replace(predecessor, superseded_by=master_id)

        rev = max_revs.get(master_id, 0) + 1
        rev_id = f"{master_id}-{rev}"
        max_revs[master_id] = rev
        revisions[rev_id] = PartRevision(
            rev_id=rev_id,
            master_id=master_id,
            rev=rev,
            state="released",
            has_code=True,
            legacy_part_id=part_id,
            entry_sha=entry.entry_sha,
            links=(),
            attrs={},
            released_at=released_at,
        )
        aliases[part_id] = rev_id
        versions[entry.version] = part_id

    for entry in entries:
        links = []
        unresolved = []
        for index, depends in enumerate(entry.depends, start=1):
            child_rev_id = aliases.get(depends)
            if child_rev_id is None:
                unresolved.append(depends)
            else:
                links.append(UsageLink(
                    link_id=f"L{index}",
                    child_master=revisions[child_rev_id].master_id,
                    position=str(index * 10),
                    attrs={"legacy_depends": depends},
                ))
        rev_id = aliases[entry.part_id]
        revisions[rev_id] = replace(
            revisions[rev_id],
            links=tuple(links),
            attrs={"legacy_unresolved_depends": unresolved} if unresolved else {},
        )

    return replace(
        model, next_master_seq=next_master_seq, masters=masters, revisions=revisions, aliases=aliases,
    )


def derive_model(
    blocks: Sequence[BlockEntry],
    path: Path,
    *,
    categories: Mapping[str, str | None] | None = None,
) -> PartModel:
    """从空模型推导 CATALOG 条目的身份及用法链接。"""
    model = PartModel(
        path=path,
        persisted=False,
        doc_sha=None,
        next_master_seq=1,
        masters={},
        revisions={},
        aliases={},
    )
    return register_entries(model, blocks, categories=categories)


def overlay_catalog(model: PartModel, blocks: Sequence[BlockEntry]) -> PartModel:
    """核对文档中的别名，并补出 CATALOG 中尚未落盘的条目。"""
    by_part_id = {entry.part_id: entry for entry in blocks}
    for part_id, rev_id in model.aliases.items():
        entry = by_part_id.get(part_id)
        if entry is None:
            raise PartModelLoadError(f"CATALOG 缺少文档中的零件 {part_id!r}", source="document")
        if model.revisions[rev_id].entry_sha != entry.entry_sha:
            raise PartModelLoadError(f"零件 {part_id!r} 的 entry_sha 与文档不符", source="document")

    pending = [entry for entry in blocks if entry.part_id not in model.aliases]
    try:
        updated = register_entries(model, pending)
    except PartInputError as exc:
        raise PartModelLoadError(f"无法补出 CATALOG 条目：{exc}", source="derive") from exc
    return replace(updated, pending_part_ids=tuple(entry.part_id for entry in pending))


# ---------------------------------------------------------------------------
# 别名与修订查询（纯函数）
# ---------------------------------------------------------------------------


def resolve_alias(model: PartModel, part_id: str) -> PartRevision:
    """按旧 name@version 查别名，返回对应修订。part_id 不在别名中则抛 PartNotFoundError。"""
    if not isinstance(part_id, str) or part_id not in model.aliases:
        raise PartNotFoundError(f"零件号不存在：{part_id!r}")
    return model.revisions[model.aliases[part_id]]


def latest_released(model: PartModel, master_id: str) -> PartRevision | None:
    """返回该 Master 下 state=='released' 且 rev 最大的修订；没有则返回 None。"""
    if not isinstance(master_id, str) or master_id not in model.masters:
        raise PartNotFoundError(f"Master 不存在：{master_id!r}")
    released = [
        revision for revision in model.revisions.values()
        if revision.master_id == master_id and revision.state == "released"
    ]
    return max(released, key=lambda revision: revision.rev, default=None)


def resolve_link_revision(
    model: PartModel,
    link: UsageLink,
    *,
    rule: ResolutionRule | None = None,
    snapshot_map: Mapping[str, str] | None = None,
    path_key: str | None = None,
) -> PartRevision | None:
    """按解析规则决定一条用法链接对应的修订。"""
    if not isinstance(link.child_master, str) or link.child_master not in model.masters:
        raise PartNotFoundError(f"链接 {link.link_id!r} 的子 Master 不存在：{link.child_master!r}")
    if rule is not None:
        validate_resolution_rule(rule, model)
        if rule.mode == "latest_released":
            return latest_released(model, link.child_master)
        if rule.mode == "as_of":
            cutoff = parse_timestamp(rule.as_of)
            released = (
                revision for revision in model.revisions.values()
                if revision.master_id == link.child_master
                and revision.state == "released"
                and (revision.released_at is None or parse_timestamp(revision.released_at) <= cutoff)
            )
            return max(released, key=lambda revision: revision.rev, default=None)
        if rule.mode == "baseline":
            rev_id = rule.baseline_revisions.get(link.child_master)
            return model.revisions[rev_id] if rev_id is not None else None
        if rule.mode == "snapshot" and snapshot_map is not None:
            if path_key not in snapshot_map:
                raise SnapshotIntegrityError(f"冻结快照缺少路径：{path_key!r}")
            revision = model.revisions.get(snapshot_map[path_key])
            if (revision is None or revision.master_id != link.child_master
                    or revision.state != "released"):
                raise SnapshotIntegrityError(f"冻结快照修订与链接不符：{path_key!r}")
            return revision

    # 默认规则和没有冻结证据的 snapshot 都沿用旧号钉版行为。
    legacy = link.attrs.get("legacy_depends")
    if isinstance(legacy, str) and legacy in model.aliases:
        revision = model.revisions[model.aliases[legacy]]
        return revision if revision.state == "released" else None
    return latest_released(model, link.child_master)


def explain_unresolved(model: PartModel, rule: ResolutionRule | None, master_id: str) -> str:
    """解释按规则解析不到修订的原因。"""
    if not isinstance(master_id, str) or master_id not in model.masters:
        raise PartNotFoundError(f"Master 不存在：{master_id!r}")
    if rule is not None:
        if rule.mode == "baseline":
            if rule.baseline_legacy and not any(
                revision.master_id == master_id and revision.has_code
                for revision in model.revisions.values()
            ):
                return "unknown"
            return "not_in_baseline"
        if rule.mode == "as_of":
            return "no_release_as_of"
    return "unreleased"


def legacy_part_ids(model: PartModel, id_kind: str, ident: str) -> tuple[str, ...]:
    """返回 Master 或修订对应的旧 name@version 号（纯函数）。

    id_kind 由调用方显式给出，不从 ident 的样子猜：
    'master'：该 Master 下全部带代码修订的 legacy_part_id，按 rev 升序；
    'revision'：该修订的 legacy_part_id 组成的一元组；纯装配修订返回 ()。
    先判 id_kind（非法抛 ValueError），再判 ident（不存在或格式非法抛 PartNotFoundError）。
    """
    if id_kind not in ("master", "revision"):
        raise ValueError(f"id_kind 必须是 'master' 或 'revision'：{id_kind!r}")
    if id_kind == "master":
        if not isinstance(ident, str) or not _MASTER_ID.fullmatch(ident) or ident not in model.masters:
            raise PartNotFoundError(f"Master 不存在或格式非法：{ident!r}")
        coded = sorted(
            (revision for revision in model.revisions.values()
             if revision.master_id == ident and revision.has_code),
            key=lambda revision: revision.rev,
        )
        return tuple(revision.legacy_part_id for revision in coded)
    if not isinstance(ident, str) or ident not in model.revisions:
        raise PartNotFoundError(f"修订不存在或格式非法：{ident!r}")
    revision = model.revisions[ident]
    return (revision.legacy_part_id,) if revision.has_code else ()


_DESCRIBE_KEYS = ("master_id", "rev_id", "rev", "category", "has_code", "superseded_by")


def describe_part(model: PartModel, part_id: str) -> dict[str, Any]:
    """给旧 name@version 附加新标识（纯函数，命令行与 HTTP 共用）。

    取自 aliases[part_id] 的修订及其 Master，附带建档检索留痕；
    part_id 不在别名中时六个值都为 None，不抛异常。
    """
    rev_id = model.aliases.get(part_id) if isinstance(part_id, str) else None
    if rev_id is None:
        return dict.fromkeys(_DESCRIBE_KEYS)
    revision = model.revisions[rev_id]
    master = model.masters[revision.master_id]
    return {
        "master_id": master.master_id,
        "rev_id": revision.rev_id,
        "rev": revision.rev,
        "category": master.category,
        "has_code": revision.has_code,
        "superseded_by": master.superseded_by,
        "creation_search_trace": master.creation_search_trace,
    }
