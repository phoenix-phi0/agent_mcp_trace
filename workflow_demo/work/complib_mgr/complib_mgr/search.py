"""M5 组件检索：列 active 带代码零件及模型中已发布的纯装配修订。

search_blocks 为纯函数；lib_search 命令（python -m complib_mgr.search）只读 registry，不读项目、不写文件。
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from complib_mgr import archive, registry
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ComplibError
from complib_mgr.models import BlockEntry, RegistrySnapshot, SearchTrace, compute_search_trace_sha
from complib_mgr.pdm_model import PartInputError, PartModel, PartRevision, describe_part, legacy_part_ids
from complib_mgr.registry import load_part_model


def _matches_query(entry: BlockEntry, query: str | None) -> bool:
    if not query:  # None 或空串不筛选
        return True
    if query in entry.name:
        return True
    return any(query in line for line in entry.interface)


def _matches_attrs(attrs: Mapping[str, Any], attrs_filter: Mapping[str, Any] | None) -> bool:
    if attrs_filter:
        for key, want in attrs_filter.items():
            if key not in attrs or attrs[key] != want:
                return False
    return True


def _interface_symbols(entry: BlockEntry | None, revisions: Sequence[PartRevision]) -> list[str]:
    symbols = list(entry.interface) if entry is not None else []
    symbols.extend(
        symbol for revision in revisions
        for link in revision.links for symbol in link.required_interface
    )
    return symbols


def _matches_interface(symbols: Sequence[str], query: str) -> bool:
    return not query or any(query in symbol for symbol in symbols)


def search_blocks(
    reg: RegistrySnapshot,
    *,
    query: str | None = None,
    kind: str | None = None,
    attrs_filter: Mapping[str, Any] | None = None,
    model: PartModel | None = None,
    query_kind: str = "text",
    interface_query: str | None = None,
    preferred_status: str | None = None,
) -> list[dict[str, Any]]:
    """从已加载的快照筛选可用（status=='active'）零件，preferred 在前。

    - 要求 reg.state 非 None（须以 require_state=True 载入）；否则抛 ValueError。
    - query：对 name 或任一 interface 行做区分大小写的字面子串匹配；None 或空串不筛选。
    - kind、attrs_filter（BlockEntry.attrs 已含合并的 legacy_attrs）精确匹配；所有条件同时满足。
    - 排序：preferred 组在前，两组内按 (name 升序, version 降序) 稳定排序。
    - 返回可 JSON 序列化的 dict 列表；attrs 为深拷贝，不修改输入快照。
    - 提供 model 时追加身份字段，并在带代码结果之后列出符合条件的已发布纯装配修订。
    - query_kind 为 master 或 revision 时按对应 ID 精确筛选，须提供 model 和非空 query。
    - interface_query 匹配导出符号及修订的 required_interface。
    - preferred_status 指定状态时筛选该状态，all 匹配全部状态，None 保留原筛选。
    """
    if reg.state is None:
        raise ValueError("search_blocks 需要带 STATE 的快照（reg.state 为 None）")
    if query_kind not in ("text", "master", "revision"):
        raise ValueError(f"非法 query_kind：{query_kind!r}")
    if preferred_status is not None and preferred_status not in PREFERRED_STATUSES:
        raise ValueError(f"非法 preferred_status：{preferred_status!r}")
    if interface_query is not None:
        if not isinstance(interface_query, str):
            raise ValueError("interface_query 必须为字符串")
        try:
            interface_query.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("interface_query 必须能以 UTF-8 编码") from exc
    interface_text = (interface_query or "").strip()
    selected_parts: set[str] | None = None
    if query_kind != "text":
        if model is None or not query:
            raise ValueError("按 ID 检索需要 model 和非空 query")
        selected_parts = set(legacy_part_ids(model, query_kind, query))

    state = reg.state
    preferred_set = set(state.preferred)

    hits: list[tuple[BlockEntry, bool]] = []
    for entry in reg.catalog.blocks:
        st = state.entries.get(entry.part_id)
        if st is None:
            continue
        if preferred_status != "all" and st.status != (preferred_status or "active"):
            continue
        if interface_text:
            revision = model.revisions.get(model.aliases.get(entry.part_id)) if model is not None else None
            revisions = [revision] if revision is not None else []
            if not _matches_interface(_interface_symbols(entry, revisions), interface_text):
                continue
        if selected_parts is not None:
            if entry.part_id not in selected_parts:
                continue
        elif not _matches_query(entry, query):
            continue
        if kind is not None and entry.kind != kind:
            continue
        if not _matches_attrs(entry.attrs, attrs_filter):
            continue
        hits.append((entry, entry.part_id in preferred_set))

    # 先按 preferred 分组（False 在前需反转），组内 (name 升序, version 降序)，sorted 保证稳定
    hits.sort(key=lambda item: (not item[1], item[0].name, -item[0].version))

    rows = [
        {
            "part_id": entry.part_id,
            "name": entry.name,
            "version": int(entry.version),
            "kind": entry.kind,
            "attrs": copy.deepcopy(entry.attrs),
            "preferred": bool(is_pref),
        }
        for entry, is_pref in hits
    ]
    if model is None:
        return rows

    for row in rows:
        row.update(describe_part(model, row["part_id"]))
    if kind is not None:
        return rows

    assembly_rows = []
    for revision in model.revisions.values():
        if revision.has_code or revision.state != "released":
            continue
        master = model.masters[revision.master_id]
        if preferred_status not in (None, "all") and (master.attrs.get("preferred_status") or "active") != preferred_status:
            continue
        if interface_text and not _matches_interface(_interface_symbols(None, [revision]), interface_text):
            continue
        if query_kind == "master" and master.master_id != query:
            continue
        if query_kind == "revision" and revision.rev_id != query:
            continue
        if query_kind == "text" and query and query not in master.name:
            continue
        if not _matches_attrs(master.attrs, attrs_filter):
            continue
        assembly_rows.append({
            "part_id": None,
            "name": master.name,
            "version": None,
            "kind": None,
            "attrs": copy.deepcopy(master.attrs),
            "preferred": False,
            "master_id": master.master_id,
            "rev_id": revision.rev_id,
            "rev": revision.rev,
            "category": master.category,
            "has_code": False,
            "superseded_by": master.superseded_by,
        })
    assembly_rows.sort(key=lambda row: (row["name"], row["master_id"], -row["rev"]))
    rows.extend(assembly_rows)
    return rows


PREFERRED_STATUSES: tuple[str, ...] = (*registry._STATUSES, "all")


def _validate_create_filters(
    function_query: str | None,
    interface_query: str | None,
    preferred_status: str,
    category: str | None,
) -> None:
    for name, value in (
        ("function_query", function_query), ("interface_query", interface_query),
        ("preferred_status", preferred_status), ("category", category),
    ):
        if value is None and name != "preferred_status":
            continue
        if not isinstance(value, str):
            raise PartInputError(f"{name} 必须为字符串")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise PartInputError(f"{name} 必须能以 UTF-8 编码") from exc
    if not (function_query or "").strip() and not (interface_query or "").strip():
        raise PartInputError("功能与接口检索条件至少提供一项")
    if preferred_status not in PREFERRED_STATUSES:
        raise PartInputError(f"非法 preferred_status：{preferred_status!r}")


def compute_create_hits(
    reg: RegistrySnapshot,
    model: PartModel,
    *,
    function_query: str | None,
    interface_query: str | None,
    preferred_status: str,
    category: str | None,
) -> list[dict[str, Any]]:
    """按同一快照计算建档防重命中，包含尚无发布修订的 Master。"""
    _validate_create_filters(function_query, interface_query, preferred_status, category)
    function_text = (function_query or "").strip().casefold()
    interface_text = (interface_query or "").strip()

    by_master = {}
    for revision in model.revisions.values():
        by_master.setdefault(revision.master_id, []).append(revision)

    hits = []
    for master_id, master in sorted(model.masters.items()):
        if category and master.category != category:
            continue
        revisions = by_master.get(master_id, [])
        released = [revision for revision in revisions if revision.state == "released"]
        for revision in released or [None]:
            part_id = revision.legacy_part_id if revision and revision.has_code else None
            entry = reg.by_part.get(part_id) if part_id is not None else None
            status = master.attrs.get("preferred_status") or "active"
            if part_id is not None and reg.state is not None:
                state_entry = reg.state.entries.get(part_id)
                if state_entry is not None:
                    status = state_entry.status
            if preferred_status != "all" and status != preferred_status:
                continue

            function_values = [master.name, master.category or "",
                               json.dumps(master.attrs, ensure_ascii=False, sort_keys=True)]
            if entry is not None:
                function_values.append(json.dumps(entry.attrs, ensure_ascii=False, sort_keys=True))
            if function_text and not any(function_text in value.casefold() for value in function_values):
                continue

            source_revisions = [revision] if revision is not None else revisions
            symbols = _interface_symbols(entry, source_revisions)
            if not _matches_interface(symbols, interface_text):
                continue
            hits.append({
                "master_id": master_id,
                "part_id": part_id,
                "name": master.name,
                "category": master.category,
                "preferred_status": status,
                "interface_summary": symbols,
                "lifecycle": "released" if revision is not None else "registered_unreleased",
            })
    return hits


def search_for_create(
    config: ComplibConfig,
    *,
    function_query: str | None = None,
    interface_query: str | None = None,
    preferred_status: str = "active",
    category: str | None = None,
) -> SearchTrace:
    """只读一次一致快照，并生成可重算摘要的建档检索留痕。"""
    _validate_create_filters(function_query, interface_query, preferred_status, category)
    reg, model = registry.load_part_model(config)
    hits = compute_create_hits(
        reg, model, function_query=function_query, interface_query=interface_query,
        preferred_status=preferred_status, category=category,
    )
    payload = dict(
        searched_at=archive.utc_now_iso(),
        function_query=function_query,
        interface_query=interface_query,
        preferred_status=preferred_status,
        category=category,
        hits=tuple(hits),
        catalog_sha=reg.catalog.catalog_sha,
        state_sha=reg.state.state_sha if reg.state is not None else None,
        model_sha=model.doc_sha,
    )
    return SearchTrace(
        trace_id=uuid.uuid4().hex,
        trace_sha=compute_search_trace_sha(**payload),
        **payload,
    )


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # 参数错误统一退出码 2
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _attr_arg(text: str) -> tuple[str, Any]:
    key, sep, raw = text.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError(f"--attr 需为 KEY=JSON_VAL 且键非空：{text!r}")
    try:
        return key, json.loads(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--attr {key} 的值不是合法 JSON：{raw!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m complib_mgr.search")
    parser.add_argument("--complib", type=Path, default=None)
    parser.add_argument("--catalog", type=Path, default=None)
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--query", default=None)
    parser.add_argument("--query-kind", choices=("text", "master", "revision"), default="text")
    parser.add_argument("--kind", default=None)
    parser.add_argument("--attr", type=_attr_arg, action="append", default=[], metavar="KEY=JSON_VAL")
    parser.add_argument("--interface", default=None)
    parser.add_argument("--preferred-status", default=None)
    parser.add_argument("--for-create", action="store_true")
    parser.add_argument("--function", default=None)
    parser.add_argument("--category", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = _build_parser()
        args = parser.parse_args(argv)
        if args.for_create and args.attr:
            parser.error("--for-create 不支持 --attr")
        if not args.for_create and args.query_kind != "text" and not args.query:
            parser.error("--query-kind master/revision 需要非空 --query")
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
        config = ComplibConfig(**kwargs)
        if args.for_create:
            trace = search_for_create(
                config, function_query=args.function, interface_query=args.interface,
                preferred_status=args.preferred_status if args.preferred_status is not None else "active",
                category=args.category,
            )
            out = json.dumps(dataclasses.asdict(trace), ensure_ascii=False)
        else:
            reg, model = load_part_model(config, require_state=True)
            attrs = dict(args.attr) if args.attr else None
            rows = search_blocks(
                reg, query=args.query, kind=args.kind, attrs_filter=attrs,
                model=model, query_kind=args.query_kind,
                interface_query=args.interface, preferred_status=args.preferred_status,
            )
            out = json.dumps(rows, ensure_ascii=False)
    except ComplibError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.exit_code
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"错误：IO 失败：{exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
