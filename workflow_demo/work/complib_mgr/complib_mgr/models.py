"""全部跨模块共享的不可变数据类，以及 canonical_sha256。

字段、类型、默认值以 data_model『共享数据类（models.py）』为准。
模块间只通过这些数据对象和函数返回值通信，不解析子进程 stdout。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

from complib_mgr.config import ComplibConfig


def canonical_sha256(obj: Any) -> str:
    """返回对象的规范化 sha256（64 位小写十六进制）。

    - bytes：直接对原始字节取 sha256。
    - 其他 JSON 兼容对象：按 sort_keys=True, separators=(',', ':'), ensure_ascii=False
      序列化为 UTF-8 字节后取 sha256。
    含不可序列化且非 bytes 的对象（包括嵌套在容器里的 bytes、Path 等）时抛出 TypeError。
    """
    if isinstance(obj, bytes):
        return hashlib.sha256(obj).hexdigest()
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_runtime_artifact_path(path: str | Path) -> bool:
    """按路径段识别运行环境及运行产物，纯内存判断。"""
    parts = str(path).replace("\\", "/").split("/")
    excluded = {".venv", "venv", "__pycache__", ".pytest_cache", "node_modules", ".git"}
    return bool(excluded.intersection(parts)) or parts[-1].lower().endswith((".pyc", ".pyo"))


# ---------------------------------------------------------------------------
# 组件主数据与状态
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    kind: str
    message: str
    severity: Literal["error", "warning"] = "error"
    subject: str | None = None


@dataclass(frozen=True)
class BlockEntry:
    # raw / entry_sha 必填但排在带默认值的字段之后，故用 field(kw_only=True)。
    part_id: str
    name: str
    version: int
    kind: str
    schema: int | None
    files: tuple[str, ...]
    tests: tuple[str, ...]
    depends: tuple[str, ...]
    interface: tuple[str, ...]
    attrs: dict
    replaces: str | None = None
    compat: tuple[int, ...] = ()
    requires_base: dict | None = None
    raw: dict = field(kw_only=True)
    entry_sha: str = field(kw_only=True)


@dataclass(frozen=True)
class CatalogSnapshot:
    path: Path
    complib_dir: Path | None
    blocks: tuple[BlockEntry, ...]
    catalog_sha: str


@dataclass(frozen=True)
class StateEntry:
    part_id: str
    status: Literal["active", "停止新用", "禁用"]
    since_rev: int


@dataclass(frozen=True)
class StateSnapshot:
    path: Path
    rev: int
    entries: dict[str, StateEntry]
    preferred: tuple[str, ...]
    legacy_attrs: dict[str, dict]
    state_sha: str


@dataclass(frozen=True)
class RegistrySnapshot:
    config: ComplibConfig
    catalog: CatalogSnapshot
    state: StateSnapshot | None
    by_part: dict[str, BlockEntry]


@dataclass(frozen=True)
class BlockFiles:
    part_id: str
    artifact_files: dict[str, bytes]
    test_files: dict[str, bytes]


# ---------------------------------------------------------------------------
# 测试与项目装配
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProjectAssembly:
    project_dir: Path
    pkg_lib_dir: Path | None
    design_bom: tuple[str, ...]
    manifest: dict | None
    manifest_error: str | None
    disk_file_shas: dict[str, str]
    contract_bytes: bytes
    manifest_bytes: bytes | None
    lib_files: dict[str, bytes]


@dataclass(frozen=True)
class TestRunReport:
    passed: int
    failed: int
    errors: int
    skipped: int
    returncode: int
    artifact_shas: dict[str, str]
    test_shas: dict[str, str]
    stdout: str  # 仅供人读，不得被解析
    stderr: str  # 仅供人读，不得被解析


@dataclass(frozen=True)
class CommitResult:
    applied: bool
    already_current: bool
    shas: dict[Path, str | None]  # 批内每条目标的最终 sha；删除为 None


# ---------------------------------------------------------------------------
# 反查
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WhereUsedHit:
    project_dir: Path
    part_id: str
    added_rev: int | None


@dataclass(frozen=True)
class UnreadableProject:
    project_dir: Path
    reason: str


@dataclass(frozen=True)
class WhereUsedReport:
    trusted: bool
    hits: tuple[WhereUsedHit, ...]
    unreadable: tuple[UnreadableProject, ...]


@dataclass(frozen=True)
class ClosureResult:
    parts: tuple[str, ...]  # 拓扑序
    unknown: tuple[str, ...]
    conflicts: tuple[tuple[str, tuple[str, ...]], ...]  # (name, 出现的多个 part_id)


# ---------------------------------------------------------------------------
# 兼容性与基座一致性
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FFFVerdict:
    compatible: bool
    status: Literal["compatible", "no_evidence", "incompatible", "not_applicable"]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class AppendOnlyVerdict:
    ok: bool
    old_count: int
    new_count: int
    problems: list[Problem]


@dataclass(frozen=True)
class BaseSlotsSpec:
    path: Path
    sha256: str
    slots_api: int
    symbols: frozenset[str]


@dataclass(frozen=True)
class BlockExports:
    symbols: frozenset[str]
    block_name: str | None
    block_version: int | None


@dataclass(frozen=True)
class ConformanceReport:
    ok: bool
    base_spec: BaseSlotsSpec
    problems: list[Problem]


@dataclass(frozen=True)
class GateResult:
    name: Literal["static_rules", "self_test", "base_conformance", "fff"]
    passed: bool
    problems: tuple[Problem, ...]
    detail: dict


# ---------------------------------------------------------------------------
# ECR / ECO / 批量升级 / 基线
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ECRItemInput:
    kind: str
    old_part_id: str | None = None
    old_master_id: str | None = None
    rev_id: str | None = None
    candidate_entry: BlockEntry | None = None
    artifact_files: dict[str, bytes] | None = None
    test_files: dict[str, bytes] | None = None
    links: tuple[dict[str, Any], ...] | None = None
    attrs: dict[str, Any] | None = None
    upgrade_mode: str = "new_revision"
    target_state: str | None = None
    fff_compatible: bool | None = None
    fff_rationale: str = ""


@dataclass(frozen=True)
class PropagationDecision:
    parent_master_id: str
    parent_rev_id: str | None = None
    action: str = "adopt_new"
    fff_compatible: bool | None = None
    stop_reason: str = ""
    path_hint: tuple[str, ...] = ()


@dataclass(frozen=True)
class PropagationBranch:
    path: tuple[str, ...]
    edge_types: tuple[str, ...]
    stopped: bool
    stop_point: str | None
    stop_action: str | None
    stop_reason: str
    new_master_chain: tuple[str, ...]
    unresolved_parents: tuple[str, ...] = ()


@dataclass(frozen=True)
class PropagationReport:
    source_master_id: str
    new_master_id: str | None
    branches: tuple[PropagationBranch, ...]
    stop_points: tuple[dict[str, Any], ...]
    continued_paths: tuple[tuple[str, ...], ...]
    unresolved_parents: tuple[str, ...]


@dataclass(frozen=True)
class ReviewDecision:
    reviewer: str
    decision: str
    comment: str = ""
    reviewed_at: str | None = None
    candidate_sha: str | None = None


@dataclass(frozen=True)
class ECRInput:
    request_type: Literal["register_block", "change_state"]
    candidate_block: dict | None
    artifact_files: dict[str, bytes]
    test_files: dict[str, bytes]
    target_state_change: dict | None
    effectivity: Literal["new_only"] | dict
    items: tuple[ECRItemInput, ...] = ()
    author: str | None = None
    authorized_reviewers: tuple[str, ...] = ()
    propagation_decisions: tuple[PropagationDecision, ...] = ()
    effectivity_conditions: EffectivitySpec | Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ECROutcome:
    ecr_id: str
    status: Literal["rejected", "pending_review", "approved"]
    gates: dict[str, GateResult]
    where_used: WhereUsedReport | None
    review_card: dict | None
    eco_id: str | None
    problems: tuple[Problem, ...]


@dataclass(frozen=True)
class ECORecord:
    eco_id: str
    ecr_id: str
    eco_type: Literal["register_block", "change_state"]
    produced_part_ids: tuple[str, ...]
    state_changes: tuple[dict, ...]
    rev_before: int
    rev_after: int
    effectivity: Literal["new_only"] | dict
    catalog_len_before: int
    catalog_len_after: int
    approved_by: str | None
    created_at: str
    items: tuple[dict[str, Any], ...] = ()
    released_rev_ids: tuple[str, ...] = ()
    superseded_masters: dict[str, str] = field(default_factory=dict)
    propagation_summary: tuple[dict[str, Any], ...] = ()
    effectivity_conditions: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProjectApplyResult:
    project_dir: str
    status: Literal["upgraded", "unchanged", "rolled_back"]
    rolled_back: bool
    needs_code_change: bool
    reason: str | None
    before_shas: dict[str, str]
    after_shas: dict[str, str] | None
    instance_id: str | None = None
    release_batch: str | None = None
    effectivity_status: str = "effective"
    not_effective_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplyRecord:
    apply_id: str
    eco_id: str
    seq: int
    state_rev: int
    results: tuple[ProjectApplyResult, ...]
    path: Path
    created_at: str
    not_effective: tuple[dict[str, Any], ...] = ()
    not_effective_history: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class BaselineProjectRef:
    project_dir: str
    manifest_sha: str
    part_ids: tuple[str, ...]


@dataclass(frozen=True)
class BaselineRecord:
    seq: int
    path: Path
    created_at: str
    note: str
    state_sha: str
    state_rev: int
    base_sha: str
    catalog_sha: str
    catalog_prefix_len: int
    catalog_prefix_sha: str
    projects: dict[str, BaselineProjectRef]


@dataclass(frozen=True)
class SearchTrace:
    trace_id: str
    searched_at: str
    function_query: str | None = None
    interface_query: str | None = None
    preferred_status: str = "active"
    category: str | None = None
    hits: tuple[dict[str, Any], ...] = ()
    catalog_sha: str | None = None
    state_sha: str | None = None
    model_sha: str | None = None
    trace_sha: str = ""
    unsuitable_reason: str | None = None


@dataclass(frozen=True)
class EffectivitySpec:
    effective_from: str | None = None
    effective_until: str | None = None
    release_batches: tuple[str, ...] = ()
    instance_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectInstance:
    project_dir: Path
    instance_id: str
    deploy_dir: Path
    release_batch: str | None = None


@dataclass(frozen=True)
class EffectivityVerdict:
    effective: bool
    reasons: tuple[str, ...] = ()


def compute_search_trace_sha(
    *,
    searched_at: str,
    function_query: str | None,
    interface_query: str | None,
    preferred_status: str,
    category: str | None,
    hits: Sequence[Mapping[str, Any]],
    catalog_sha: str | None,
    state_sha: str | None,
    model_sha: str | None,
) -> str:
    """对检索参数、命中及快照摘要计算规范化 SHA-256。"""
    payload = {
        "searched_at": searched_at,
        "function_query": function_query,
        "interface_query": interface_query,
        "preferred_status": preferred_status,
        "category": category,
        "hits": list(hits),
        "catalog_sha": catalog_sha,
        "state_sha": state_sha,
        "model_sha": model_sha,
    }
    try:
        return canonical_sha256(payload)
    except UnicodeEncodeError as exc:
        raise TypeError("search trace payload cannot be encoded as UTF-8") from exc
