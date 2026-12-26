"""M6 ECR/ECO 变更工程（第1项：登记门槛与请求指纹；第2项：提交与签发）。

门槛评估只进内存 CATALOG/STATE 副本；落盘仅发生在 submit_ecr/approve_ecr 的 store_tx.commit。
FatalError（基座/注册表/runner 的退出码 2 错误）原样上抛。
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from complib_mgr import archive, assembly, conformance, pdm_model, registry, rules, runner, store_tx, structure
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import ComplibError, ValidationProblemError
from complib_mgr.models import (
    ProjectAssembly, BlockEntry, BlockExports, ECORecord, ECRInput, ECROutcome, GateResult, Problem,
    ECRItemInput, EffectivitySpec, EffectivityVerdict, PropagationDecision, PropagationBranch, PropagationReport,
    RegistrySnapshot, StateEntry, TestRunReport, UnreadableProject, WhereUsedHit,
    WhereUsedReport, canonical_sha256, is_runtime_artifact_path,
)

GATE_ORDER = ("static_rules", "self_test", "base_conformance", "fff")

# 声明类别
_FIRST = "first_registration"
_COMPAT = "compatible_upgrade"
_INCOMPAT = "incompatible_upgrade"

ROUTE_PASSED = "gate_passed"
ROUTE_INCOMPATIBLE = "incompatible_route"
ROUTE_REJECTED = "rejected"


# ---------------------------------------------------------------------------
# 指纹
# ---------------------------------------------------------------------------


def _abs_path(p: Any) -> str:
    return os.path.abspath(os.fspath(p))


def _byte_shas(files: Mapping[str, bytes]) -> dict[str, str]:
    return {p: canonical_sha256(bytes(b)) for p, b in files.items()}


def _registration_fingerprint(request: ECRInput, project_roots: Sequence[Path]) -> str:
    """canonical_sha256({request_type, entry_sha, artifact_shas, test_shas, effectivity,
    project_roots})；字节取实际摘要，项目路径逐一绝对化并保序。"""
    if request.request_type != "register_block" or not isinstance(request.candidate_block, dict):
        raise ValueError("只有带 candidate_block 的 register_block 请求才有登记指纹")
    eff = request.effectivity
    if isinstance(eff, dict):
        eff_norm: Any = dict(eff)
        projects = eff.get("projects")
        if isinstance(projects, (list, tuple)):
            eff_norm["projects"] = [_abs_path(p) for p in projects]
    else:
        eff_norm = eff
    return canonical_sha256({
        "request_type": request.request_type,
        "entry_sha": canonical_sha256(request.candidate_block),
        "artifact_shas": _byte_shas(request.artifact_files),
        "test_shas": _byte_shas(request.test_files),
        "effectivity": eff_norm,
        "project_roots": [_abs_path(p) for p in project_roots],
    })


# ---------------------------------------------------------------------------
# 门槛
# ---------------------------------------------------------------------------


def _gate(name: str, problems: Sequence[Problem], detail: dict | None = None) -> GateResult:
    passed = not any(p.severity == "error" for p in problems)
    return GateResult(name=name, passed=passed, problems=tuple(problems), detail=detail or {})


def _parse_candidate(raw: Any) -> tuple[BlockEntry | None, list[Problem]]:
    if not isinstance(raw, dict):
        return None, [Problem("candidate_invalid", "candidate_block 必须是对象")]
    raw = copy.deepcopy(raw)
    try:
        entry = registry._parse_entry(Path("<candidate>"), 0, raw)
    except ComplibError as exc:
        return None, [Problem("candidate_invalid", f"candidate_block 无法解析：{exc}")]
    return entry, []


def _classify(cand: BlockEntry, reg: RegistrySnapshot) -> tuple[str | None, BlockEntry | None, str | None]:
    """返回 (声明类别, 上一版条目, 拒绝原因)。仅三类声明合法。"""
    same_name = [b for b in reg.catalog.blocks if b.name == cand.name]
    prev = cand.version - 1
    prev_entry = reg.by_part.get(f"{cand.name}@{prev}") if prev >= 1 else None
    if not same_name:
        if cand.compat == () and cand.replaces is None:
            return _FIRST, None, None
        return None, None, "名称首次出现时 compat 必须为 [] 且 replaces 为空"
    if prev_entry is None:
        return None, None, f"同名升版要求现有上一版 {cand.name}@{prev}"
    if prev in cand.compat:
        return _COMPAT, prev_entry, None
    if cand.compat == () and cand.replaces == prev_entry.part_id:
        return _INCOMPAT, prev_entry, None
    return None, prev_entry, (
        f"声明组合不合法：compat={list(cand.compat)} replaces={cand.replaces!r}，"
        f"仅允许 compat 含 {prev}，或 compat=[] 且 replaces={prev_entry.part_id!r}"
    )


def _memory_registry(reg: RegistrySnapshot, cand: BlockEntry) -> RegistrySnapshot:
    catalog = dataclasses.replace(reg.catalog, blocks=reg.catalog.blocks + (cand,))
    state = reg.state
    if state is not None:
        entries = dict(state.entries)
        entries[cand.part_id] = StateEntry(cand.part_id, "active", state.rev + 1)
        state = dataclasses.replace(state, entries=entries)
    by_part = dict(reg.by_part)
    by_part[cand.part_id] = cand
    return RegistrySnapshot(config=reg.config, catalog=catalog, state=state, by_part=by_part)


def _dep_files(
    config: ComplibConfig, cand: BlockEntry, mem: RegistrySnapshot, reg: RegistrySnapshot,
) -> tuple[dict[str, bytes], list[Problem]]:
    closure = rules.resolve_dependency_closure([cand.part_id], mem)
    problems: list[Problem] = []
    for u in closure.unknown:
        problems.append(Problem("dependency_unknown", f"候选依赖未知零件 {u}", subject=u))
    for name, ids in closure.conflicts:
        problems.append(Problem("dependency_version",
                                f"候选依赖闭包内同名 {name} 有多个版本：{list(ids)}", subject=name))
    deps: dict[str, bytes] = {}
    if problems:
        return deps, problems
    for pid in closure.parts:
        if pid == cand.part_id:
            continue
        bf = registry.read_block_files(config, pid, reg)
        for rel, data in bf.artifact_files.items():
            if rel in deps and deps[rel] != data:
                problems.append(Problem("dependency_file_conflict",
                                        f"依赖文件 {rel} 在闭包内字节不一致", subject=pid))
            deps[rel] = data
    return deps, problems


def _static_gate(
    request: ECRInput, cand: BlockEntry, mem: RegistrySnapshot, reg: RegistrySnapshot,
    deps_out: dict[str, bytes], config: ComplibConfig,
) -> GateResult:
    problems: list[Problem] = []
    sub = cand.part_id
    if cand.raw.get("schema") != 2:
        problems.append(Problem("schema_invalid", f"{sub} 的 schema 必须为 2", subject=sub))
    if set(request.artifact_files) != set(cand.files):
        problems.append(Problem(
            "staged_files_mismatch",
            f"暂存制品键 {sorted(request.artifact_files)} 与条目 files {sorted(cand.files)} 不一致",
            subject=sub))
    if set(request.test_files) != set(cand.tests):
        problems.append(Problem(
            "staged_tests_mismatch",
            f"暂存测试键 {sorted(request.test_files)} 与条目 tests {sorted(cand.tests)} 不一致",
            subject=sub))
    for rel in (*cand.files, *cand.tests):
        try:
            assembly.project_lib_path(rel)
        except ComplibError as exc:
            problems.append(Problem("unsafe_path", f"{sub} 文件路径非法：{exc}", subject=sub))
    if cand.part_id in reg.by_part:
        problems.append(Problem("duplicate_part", f"零件号已存在：{sub}", subject=sub))
    else:
        cls, _old, why = _classify(cand, reg)
        if cls is None:
            problems.append(Problem("declaration_invalid", f"{sub} {why}", subject=sub))
    exported_map: dict[str, BlockExports] = {}
    if not any(p.kind == "staged_files_mismatch" for p in problems):
        try:
            key = conformance._artifact_entry_key(cand, request.artifact_files)
            exported_map[cand.part_id] = conformance.extract_block_exports(
                request.artifact_files, key)
        except ComplibError as exc:
            problems.append(Problem("artifact_invalid", f"制品无法解析：{exc}", subject=sub))
    problems.extend(rules.run_catalog_rules(mem, exported_map=exported_map or None))
    deps, dprobs = _dep_files(config, cand, mem, reg)
    problems.extend(dprobs)
    deps_out.update(deps)
    return _gate("static_rules", problems)


def _self_test_gate(request: ECRInput, cand: BlockEntry, deps: Mapping[str, bytes]) -> GateResult:
    sub = cand.part_id
    if not request.test_files:
        return _gate("self_test", [Problem("self_test_no_tests", f"{sub} 没有契约测试", subject=sub)],
                     {"passed": 0})
    rep = runner.run_artifact_tests(request.artifact_files, request.test_files,
                                    extra_dep_files=dict(deps))
    problems: list[Problem] = []
    if rep.failed or rep.errors or rep.passed < 1 or rep.returncode != 0:
        problems.append(Problem(
            "self_test_failed",
            f"{sub} 自测未通过：passed={rep.passed} failed={rep.failed} errors={rep.errors} "
            f"skipped={rep.skipped} returncode={rep.returncode}", subject=sub))
    detail = {"passed": rep.passed, "failed": rep.failed, "errors": rep.errors,
              "skipped": rep.skipped}
    return _gate("self_test", problems, detail)


def _conformance_gate(
    config: ComplibConfig, request: ECRInput, cand: BlockEntry, deps: Mapping[str, bytes],
) -> GateResult:
    rep = conformance.verify_component_conformance(
        cand, request.artifact_files, config.base_slots_path, dep_files=dict(deps))
    return _gate("base_conformance", list(rep.problems))


def _fff_gate(
    config: ComplibConfig, request: ECRInput, cand: BlockEntry, reg: RegistrySnapshot,
    deps: Mapping[str, bytes],
) -> GateResult:
    cls, old, _why = _classify(cand, reg)
    cand_shas = _byte_shas(request.artifact_files)
    cand_key = conformance._artifact_entry_key(cand, request.artifact_files)
    cand_symbols = conformance.extract_block_exports(request.artifact_files, cand_key).symbols
    old_symbols: frozenset[str] = frozenset()
    cross: TestRunReport | None = None
    if cls == _COMPAT and old is not None and old.tests:
        bf = registry.read_block_files(config, old.part_id, reg)
        try:
            old_key = conformance._artifact_entry_key(old, bf.artifact_files)
            old_symbols = conformance.extract_block_exports(bf.artifact_files, old_key).symbols
        except ComplibError as exc:
            return _gate("fff", [Problem("fff_old_unparseable", f"旧件制品无法解析：{exc}",
                                         subject=old.part_id)],
                         {"verdict_status": "no_evidence", "route": ROUTE_REJECTED,
                          "reasons": [str(exc)]})
        cross = runner.run_artifact_tests(request.artifact_files, bf.test_files,
                                          extra_dep_files=dict(deps))
    verdict = rules.evaluate_fff(
        old, cand, old_symbols=old_symbols, candidate_symbols=cand_symbols,
        candidate_artifact_shas=cand_shas, cross_test_report=cross)
    st = verdict.status
    if cls == _FIRST and st == "not_applicable":
        route = ROUTE_PASSED
    elif cls == _COMPAT and st == "compatible":
        route = ROUTE_PASSED
    elif cls == _INCOMPAT and st == "not_applicable":
        route = ROUTE_INCOMPATIBLE
    else:
        route = ROUTE_REJECTED
    reasons = list(verdict.reasons)
    problems: list[Problem] = []
    if route == ROUTE_REJECTED:
        for r in reasons or [f"声明 {cls} 与 FFF 判定 {st} 不匹配"]:
            problems.append(Problem("fff_rejected", f"{cand.part_id}: {r}", subject=cand.part_id))
    return _gate("fff", problems,
                 {"verdict_status": st, "route": route, "reasons": reasons})


def _registration_gates(
    config: ComplibConfig, request: ECRInput, reg: RegistrySnapshot,
    *, structure_problems: Sequence[Problem] = (), path_problems: Sequence[Problem] = (),
) -> dict[str, GateResult]:
    """按 static_rules、self_test、base_conformance、fff 顺序短路；返回已评门槛。

    path_problems（schema:2 写盘路径）只在静态门槛的既有问题都没有时才报，且先于自测。"""
    gates: dict[str, GateResult] = {}
    cand, bad = _parse_candidate(request.candidate_block)
    if cand is None:
        gates["static_rules"] = _gate("static_rules", bad)
        return gates
    mem = _memory_registry(reg, cand)
    deps: dict[str, bytes] = {}
    static = _static_gate(request, cand, mem, reg, deps, config)
    gates["static_rules"] = _gate("static_rules", (*static.problems, *structure_problems),
                                  static.detail)
    if gates["static_rules"].passed and path_problems:
        gates["static_rules"] = _gate(
            "static_rules", (*gates["static_rules"].problems, *path_problems), static.detail)
    if not gates["static_rules"].passed:
        return gates
    gates["self_test"] = _self_test_gate(request, cand, deps)
    if not gates["self_test"].passed:
        return gates
    gates["base_conformance"] = _conformance_gate(config, request, cand, deps)
    if not gates["base_conformance"].passed:
        return gates
    gates["fff"] = _fff_gate(config, request, cand, reg, deps)
    return gates


def _prepare_issue(
    reg: RegistrySnapshot, model: pdm_model.PartModel, cand: BlockEntry,
) -> pdm_model.PartModel:
    """构造签发后的候选模型，并以同轮 STATE 校验发布闭包。"""
    candidate_model = pdm_model.register_entries(model, [cand], released_at=_now())
    cycle = structure.find_cycle(candidate_model)
    if cycle is not None:
        path = " -> ".join(f"{mid}({candidate_model.masters[mid].name})" for mid in cycle)
        raise structure.StructureCycleError(f"零件结构成环：{path}", cycle)
    assert reg.state is not None
    active = {pid for pid, entry in reg.state.entries.items() if entry.status == "active"}
    active.add(cand.part_id)
    root = candidate_model.aliases[cand.part_id]
    violations = structure.check_release_closure(
        candidate_model, [root], active_legacy_part_ids=active)

    # 模型把无法建立 UsageLink 的旧 depends 保存在 revision.attrs 中。
    # 补齐这些缺失边的轨迹，避免它们被结构展开静默略过。
    if any(r.attrs.get("legacy_unresolved_depends")
           for r in candidate_model.revisions.values()):
        entries = {**reg.by_part, cand.part_id: cand}
        for row in structure.expand_structure(candidate_model, root):
            if row.rev_id is None:
                continue
            revision = candidate_model.revisions[row.rev_id]
            unresolved = revision.attrs.get("legacy_unresolved_depends", [])
            entry = entries.get(revision.legacy_part_id)
            if entry is None:
                continue
            for index, dep in enumerate(entry.depends, start=1):
                if dep in unresolved:
                    violations.append(structure.ReleaseViolation(
                        (*row.trail, f"L{index}[{index * 10}]=-"),
                        revision.master_id, None, "unreleased_child",
                        f"依赖 {dep} 无法解析"))
    if violations:
        raise structure.ReleaseDependencyError(tuple(violations))
    return candidate_model


def _structure_candidate(
    request: ECRInput, reg: RegistrySnapshot, model: pdm_model.PartModel,
) -> tuple[pdm_model.PartModel | None, list[Problem]]:
    cand, _bad = _parse_candidate(request.candidate_block)
    if cand is None or cand.part_id in reg.by_part or _classify(cand, reg)[0] is None:
        # 原静态门槛负责解析、判重及声明错误。
        return None, []
    try:
        candidate_model = _prepare_issue(reg, model, cand)
    except pdm_model.PartInputError as exc:
        return None, [Problem("master_id_exhausted", str(exc), subject=cand.part_id)]
    except structure.StructureCycleError as exc:
        return None, [Problem("structure_cycle", str(exc), subject=cand.part_id)]
    except structure.ReleaseDependencyError as exc:
        return None, [Problem("release_closure", str(exc), subject=cand.part_id)]
    return candidate_model, []


# ---------------------------------------------------------------------------
# 第2项：提交与签发
# ---------------------------------------------------------------------------


class DuplicatePartError(ValidationProblemError):
    """name@version 已存在且无可验证的同指纹签发记录。"""


class InvalidEffectivityError(ValidationProblemError):
    """effectivity 格式错误、项目列表为空或含非绝对路径。"""


class InvalidStateTransitionError(ValidationProblemError):
    """目标不存在、状态未改变或逆向/非法流转，或 preferred 变更后违反规则。"""


class ECRStateError(ValidationProblemError):
    """ECR 不存在、已 rejected 或已生成 ECO（或门槛未通过）。"""

    def __init__(self, message, exit_code=None, *, required_action=None):
        super().__init__(message, exit_code)
        self.required_action = required_action


MAX_ROUNDS = 200
_STATUS_ORDER = {"active": 0, "停止新用": 1, "禁用": 2}
_key = store_tx._checked_business_path


def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _sha(b: bytes | None) -> str | None:
    return None if b is None else canonical_sha256(b)


def _now() -> str:
    return archive.utc_now_iso()


def _check_effectivity(eff: Any) -> Any:
    if isinstance(eff, str) and eff == "new_only":
        return "new_only"
    bad = InvalidEffectivityError(
        f"effectivity 必须是 'new_only' 或 {{'projects': [绝对路径…]}}：{eff!r}")
    if not isinstance(eff, dict) or set(eff) != {"projects"}:
        raise bad
    projects = eff["projects"]
    if not isinstance(projects, (list, tuple)) or not projects:
        raise bad
    out = []
    for p in projects:
        if not isinstance(p, (str, os.PathLike)):
            raise bad
        text = os.fspath(p)
        if not isinstance(text, str) or not text or not os.path.isabs(text):
            raise bad
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise bad
        out.append(text)
    return {"projects": out}


def _changes_dir(config: ComplibConfig) -> Path:
    return Path(os.path.abspath(config.changes_dir))


def _seq_path(config: ComplibConfig, prefix: str, n: int) -> Path:
    return _changes_dir(config) / f"{prefix}-{n}.json"


def _read_one(path: Path) -> bytes | None:
    return next(iter(store_tx.read_consistent([path]).values()))


def _probe(config: ComplibConfig, prefix: str) -> tuple[dict[int, tuple[bytes, dict | None]], int]:
    """从 1 起读到首个缺号（同时触发前滚）；返回 ({n: (字节, 文档)}, 首缺号)。"""
    found: dict[int, tuple[bytes, dict | None]] = {}
    n = 1
    while True:
        data = _read_one(_seq_path(config, prefix, n))
        if data is None:
            return found, n
        try:
            doc = json.loads(data.decode("utf-8"))
            doc = doc if isinstance(doc, dict) else None
        except (UnicodeDecodeError, ValueError):
            doc = None
        found[n] = (data, doc)
        n += 1


def _gate_to_json(g: GateResult) -> dict:
    return {"passed": g.passed, "problems": [dataclasses.asdict(p) for p in g.problems],
            "detail": g.detail}


def _where_to_json(w: WhereUsedReport | None) -> dict | None:
    if w is None:
        return None
    return {"trusted": w.trusted,
            "hits": [{"project_dir": str(h.project_dir), "part_id": h.part_id,
                      "added_rev": h.added_rev} for h in w.hits],
            "unreadable": [{"project_dir": str(u.project_dir), "reason": u.reason}
                           for u in w.unreadable]}


def _outcome_from_doc(doc: dict) -> ECROutcome:
    gates = {
        k: GateResult(name=k, passed=bool(v["passed"]),  # type: ignore[arg-type]
                      problems=tuple(Problem(**p) for p in v["problems"]), detail=v["detail"])
        for k, v in sorted(doc["gates"].items(), key=lambda kv: GATE_ORDER.index(kv[0]))
    }
    w = doc.get("where_used")
    wu = None if w is None else WhereUsedReport(
        trusted=w["trusted"],
        hits=tuple(WhereUsedHit(Path(h["project_dir"]), h["part_id"], h["added_rev"])
                   for h in w["hits"]),
        unreadable=tuple(UnreadableProject(Path(u["project_dir"]), u["reason"])
                         for u in w["unreadable"]))
    return ECROutcome(
        ecr_id=doc["ecr_id"], status=doc["status"], gates=gates, where_used=wu,
        review_card=doc.get("review_card"), eco_id=doc.get("eco_id"),
        problems=tuple(Problem(**p) for p in doc.get("problems", [])))


def _eco_record(doc: dict) -> ECORecord:
    return ECORecord(
        eco_id=doc["eco_id"], ecr_id=doc["ecr_id"], eco_type=doc["eco_type"],
        produced_part_ids=tuple(doc["produced_part_ids"]),
        state_changes=tuple(doc["state_changes"]), rev_before=doc["rev_before"],
        rev_after=doc["rev_after"], effectivity=doc["effectivity"],
        catalog_len_before=doc["catalog_len_before"], catalog_len_after=doc["catalog_len_after"],
        approved_by=doc.get("approved_by"), created_at=doc["created_at"],
        items=tuple(doc.get("items", [])), released_rev_ids=tuple(doc.get("released_rev_ids", [])),
        superseded_masters=doc.get("superseded_masters", {}),
        propagation_summary=tuple(doc.get("propagation_summary", [])),
        effectivity_conditions=doc.get("effectivity_conditions"))


def _b64(files: Mapping[str, bytes]) -> dict[str, str]:
    return {p: base64.b64encode(bytes(b)).decode("ascii") for p, b in files.items()}


def _unb64(files: Mapping[str, str]) -> dict[str, bytes]:
    return {p: base64.b64decode(b) for p, b in files.items()}


def _ecr_doc(
    ecr_id: str, request: ECRInput, fp: str | None, eff: Any, gates: Mapping[str, GateResult],
    where_used: WhereUsedReport | None, status: str, review_card: dict | None,
    eco_id: str | None, problems: Sequence[Problem],
) -> dict:
    return {
        "ecr_id": ecr_id,
        "request_type": request.request_type,
        "request_fingerprint": fp,
        "candidate_block": copy.deepcopy(request.candidate_block),
        "staged_artifacts": _b64(request.artifact_files),
        "staged_tests": _b64(request.test_files),
        "target_state_change": copy.deepcopy(request.target_state_change),
        "effectivity": eff,
        "gates": {k: _gate_to_json(g) for k, g in gates.items()},
        "where_used": _where_to_json(where_used),
        "status": status,
        "review_card": review_card,
        "eco_id": eco_id,
        "problems": [dataclasses.asdict(p) for p in problems],
        "approved_by": None,
        "created_at": _now(),
    }


def _candidate_part_id(request: ECRInput) -> str | None:
    cb = request.candidate_block
    if (isinstance(cb, dict) and isinstance(cb.get("name"), str)
            and isinstance(cb.get("version"), int) and not isinstance(cb.get("version"), bool)):
        return f"{cb['name']}@{cb['version']}"
    return None


def _fingerprint_of(request: ECRInput, roots: Sequence[Path]) -> str:
    if not isinstance(request.candidate_block, dict):
        request = dataclasses.replace(
            request, candidate_block={"__invalid__": repr(request.candidate_block)})
    return _registration_fingerprint(request, roots)


def _replay(
    fp: str, request: ECRInput, reg: RegistrySnapshot,
    ecrs: Mapping[int, tuple[bytes, dict | None]], ecos: Mapping[int, tuple[bytes, dict | None]],
) -> ECROutcome | None:
    """同指纹判定：已登记仅在可验证时重建原回执，否则 DuplicatePartError。"""
    pid = _candidate_part_id(request)
    matches = [d for _b, d in (ecrs[k] for k in sorted(ecrs))
               if d is not None and d.get("request_fingerprint") == fp]
    if pid is not None and pid in reg.by_part:
        eco_docs = {d.get("eco_id"): d for _b, d in ecos.values() if d is not None}
        want = canonical_sha256(request.candidate_block)
        for d in matches:
            if d.get("status") != "approved" or not d.get("eco_id"):
                continue
            eco = eco_docs.get(d["eco_id"])
            if (eco is not None and eco.get("ecr_id") == d.get("ecr_id")
                    and pid in eco.get("produced_part_ids", [])
                    and canonical_sha256(d.get("candidate_block")) == want
                    and reg.by_part[pid].entry_sha == want):
                return _outcome_from_doc(d)
        raise DuplicatePartError(f"零件号已存在且无可验证的同指纹签发记录：{pid}")
    for d in matches:
        if d.get("status") in ("pending_review", "rejected"):
            return _outcome_from_doc(d)
    return None


def _consistent_bytes(
    reg: RegistrySnapshot, extra: Sequence[Path],
) -> dict[Path, bytes | None] | None:
    """读 CATALOG/STATE 及额外目标；与注册表快照不一致返回 None（调用方重试本轮）。"""
    assert reg.state is not None
    got = store_tx.read_consistent([reg.catalog.path, reg.state.path, *extra])
    if (_sha(got[_key(reg.catalog.path)]) != reg.catalog.catalog_sha
            or _sha(got[_key(reg.state.path)]) != reg.state.state_sha):
        return None
    return got


def _plan_state(reg: RegistrySnapshot, tsc: Any) -> tuple[str, str | None, list[str], list[dict]]:
    """校验状态请求；返回 (part_id, 新状态, 新 preferred, state_changes)。"""
    if not isinstance(tsc, dict) or not isinstance(tsc.get("part_id"), str):
        raise InvalidStateTransitionError("target_state_change 必须含 part_id")
    state = reg.state
    assert state is not None
    pid = tsc["part_id"]
    cur = state.entries.get(pid)
    if cur is None or pid not in reg.by_part:
        raise InvalidStateTransitionError(f"目标零件不存在：{pid}")
    new_status = tsc.get("new_status")
    if new_status is not None and new_status not in ("停止新用", "禁用"):
        raise InvalidStateTransitionError(f"非法目标状态：{new_status!r}")
    if new_status is not None and _STATUS_ORDER[new_status] <= _STATUS_ORDER[cur.status]:
        raise InvalidStateTransitionError(
            f"{pid} 状态 {cur.status} -> {new_status} 未改变或为逆向流转")
    add = tsc.get("preferred_add") or []
    rem = tsc.get("preferred_remove") or []
    for lst in (add, rem):
        if not isinstance(lst, (list, tuple)) or not all(isinstance(x, str) for x in lst):
            raise InvalidStateTransitionError("preferred_add/preferred_remove 必须是字符串列表")
    statuses = {k: v.status for k, v in state.entries.items()}
    if new_status is not None:
        statuses[pid] = new_status
    pref = [p for p in state.preferred if p not in set(rem)]
    if new_status is not None:
        pref = [p for p in pref if p != pid]
    for a in add:
        if a not in reg.by_part or a not in statuses:
            raise InvalidStateTransitionError(f"preferred_add 零件不存在：{a}")
        if statuses[a] != "active":
            raise InvalidStateTransitionError(f"preferred_add 零件非 active：{a}")
        if a not in pref:
            pref.append(a)
    names = [p.rsplit("@", 1)[0] for p in pref]
    if len(set(names)) != len(names):
        raise InvalidStateTransitionError(f"preferred 同名出现多个版本：{pref}")
    if new_status is None and pref == list(state.preferred):
        raise InvalidStateTransitionError("状态与 preferred 均未改变")
    changes = [] if new_status is None else [
        {"part_id": pid, "from_status": cur.status, "to_status": new_status}]
    return pid, new_status, pref, changes


def _state_bytes(
    state_bytes: bytes, new_rev: int, *, add_active: str | None = None,
    set_status: tuple[str, str] | None = None, preferred: list[str] | None = None,
) -> bytes:
    doc = json.loads(state_bytes.decode("utf-8"))
    doc["rev"] = new_rev
    if add_active is not None:
        doc["entries"][add_active] = {"status": "active", "since_rev": new_rev}
    if set_status is not None:
        doc["entries"][set_status[0]] = {"status": set_status[1], "since_rev": new_rev}
    if preferred is not None:
        doc["preferred"] = preferred
    return _dump(doc)


def _catalog_bytes(cat_bytes: bytes, raw: dict) -> bytes:
    doc = json.loads(cat_bytes.decode("utf-8"))
    doc["blocks"].append(copy.deepcopy(raw))
    return _dump(doc)


def _mkdirs(paths: Sequence[Path]) -> None:
    for p in paths:
        os.makedirs(p.parent, exist_ok=True)


def _review_card(wu: WhereUsedReport, *, incompatible: bool, disable: bool) -> dict | None:
    reasons: list[str] = []
    if incompatible and wu.hits:
        reasons.append("incompatible_route_with_hits")
    if disable:
        reasons.append("disable")
    if not wu.trusted:
        reasons.append("untrusted_where_used")
    if not reasons:
        return None
    w = _where_to_json(wu) or {}
    return {"reasons": reasons, "hits": w["hits"], "unreadable": w["unreadable"],
            "trusted": wu.trusted}


def _eco_doc(
    eco_id: str, ecr_id: str, eco_type: str, produced: list[str], changes: list[dict],
    rev_before: int, eff: Any, len_before: int, len_after: int, approved_by: str | None,
) -> dict:
    return {"eco_id": eco_id, "ecr_id": ecr_id, "eco_type": eco_type,
            "produced_part_ids": produced, "state_changes": changes,
            "rev_before": rev_before, "rev_after": rev_before + 1, "effectivity": eff,
            "catalog_len_before": len_before, "catalog_len_after": len_after,
            "approved_by": approved_by, "created_at": _now()}


def _block_base(config: ComplibConfig, raw: Mapping[str, Any]) -> Path:
    """条目制品/测试的写盘基准：schema:2 为 <组件库根>/<名>/<版本>，旧条目为组件库根。

    schema:2 的名称、版本或根目录不合规时抛 ECRValidationError。"""
    base = Path(os.path.abspath(config.complib_dir))
    if raw.get("schema") == 2:
        try:
            return registry.block_root_dir(base, raw["name"], raw["version"])
        except ValueError as exc:
            raise ECRValidationError(f"制品路径非法：{exc}") from exc
    return base


# (候选条目, {rel: 制品字节}, {rel: 测试字节})
_PathCandidate = tuple[BlockEntry, Mapping[str, bytes], Mapping[str, bytes]]


def _check_block_paths(config: ComplibConfig, candidates: Sequence[_PathCandidate]) -> None:
    """只读校验 schema:2 候选的全部写盘位置并查重；任一不合规抛 ECRValidationError。

    拒绝：路径不合规/越界/链接循环；files 与 tests 同一路径内容不同；解析后指向同一位置，
    或互为上下级（同条目内及同一单跨条目）。同一字符串且内容相同视为同一文件。
    resolve 只用于查重。旧条目不走 registry 路径函数，只作为 schema:2 条目的查重对象。
    """
    if not any(entry.schema == 2 for entry, _a, _t in candidates):
        return
    base = Path(os.path.abspath(config.complib_dir))
    owners: dict[Path, list[tuple[str, bool]]] = {}
    for entry, artifacts, tests in candidates:
        strict = entry.schema == 2
        if strict:
            _block_base(config, entry.raw)
        for rel in dict.fromkeys((*entry.files, *entry.tests, *artifacts, *tests)):
            label = repr(f"{entry.part_id}:{rel}")
            if strict and rel in artifacts and rel in tests and bytes(artifacts[rel]) != bytes(tests[rel]):
                raise ECRValidationError(f"制品与测试同一路径内容不同：{label}")
            try:
                if strict:
                    assembly.project_lib_path(rel)
                    target = registry.resolve_block_file_path(base, entry.name, entry.version, rel)
                else:
                    target = base / rel
                real = target.resolve(strict=False)
            except (ComplibError, ValueError, OSError, RuntimeError) as exc:
                if not strict:
                    continue
                raise ECRValidationError(f"制品路径非法：{label}（{exc}）") from exc
            owners.setdefault(real, []).append((label, strict))
    for real, same in owners.items():
        if len(same) > 1 and any(strict for _l, strict in same):
            raise ECRValidationError(f"制品路径指向同一位置：{'、'.join(label for label, _s in same)}")
        for parent in real.parents:
            above = owners.get(parent, [])
            if above and any(strict for _l, strict in (*above, *same)):
                raise ECRValidationError(f"制品路径互为上下级：{above[0][0]} 与 {same[0][0]}")


def _check_recorded_paths(config: ComplibConfig, candidates: Sequence[_PathCandidate]) -> None:
    """审批时按 ECR 记录重新校验：声明与暂存键须一致，再做登记时的同一套路径检查。"""
    for entry, artifacts, tests in candidates:
        if entry.schema == 2 and (set(artifacts) != set(entry.files) or set(tests) != set(entry.tests)):
            raise ECRValidationError("制品或测试路径与候选不符")
    _check_block_paths(config, candidates)


def _mkdirs_checked(config: ComplibConfig, candidates: Sequence[_PathCandidate],
                    paths: Sequence[Path]) -> None:
    """写组件库的提交前复核：建目录前防止经链接建到库外，建目录后（紧邻提交）再查一次。"""
    _check_block_paths(config, candidates)
    _mkdirs(paths)
    _check_block_paths(config, candidates)


def _unsaved_rejection(gates: Mapping[str, GateResult]) -> ECROutcome:
    """submit_ecr 因写盘路径非法被拒：沿用 rejected 结果但不落盘，故 ecr_id 为空串。"""
    return ECROutcome(ecr_id="", status="rejected", gates=dict(gates), where_used=None,
                      review_card=None, eco_id=None,
                      problems=tuple(p for g in gates.values() if not g.passed for p in g.problems))


def _approve_batch(
    config: ComplibConfig, reg: RegistrySnapshot, got: Mapping[Path, bytes | None],
    ecr_path: Path, ecr_old: str | None, ecr_doc: dict, eco_path: Path, eco_doc: dict,
    request_type: str, cand_raw: dict | None, artifacts: Mapping[str, bytes],
    tests: Mapping[str, bytes], plan: tuple | None,
) -> list[tuple[Path, str | None, bytes | None]]:
    state = reg.state
    assert state is not None
    batch: list[tuple[Path, str | None, bytes | None]] = [
        (ecr_path, ecr_old, _dump(ecr_doc)), (eco_path, None, _dump(eco_doc))]
    state_old = got[_key(state.path)]
    assert state_old is not None
    if request_type == "register_block":
        assert cand_raw is not None
        pid = f"{cand_raw['name']}@{cand_raw['version']}"
        cat_old = got[_key(reg.catalog.path)]
        assert cat_old is not None
        batch.append((reg.catalog.path, reg.catalog.catalog_sha, _catalog_bytes(cat_old, cand_raw)))
        batch.append((state.path, state.state_sha,
                      _state_bytes(state_old, state.rev + 1, add_active=pid)))
        base = _block_base(config, cand_raw)
        for rel, data in {**artifacts, **tests}.items():
            target = base / rel
            batch.append((target, _sha(got.get(_key(target))), bytes(data)))
    else:
        pid, new_status, pref, _chg = plan  # type: ignore[misc]
        batch.append((state.path, _sha(state_old), _state_bytes(
            state_old, state.rev + 1,
            set_status=(pid, new_status) if new_status else None, preferred=pref)))
    return batch


def _extra_targets(config: ComplibConfig, request_type: str, cand_raw: dict | None,
                   artifacts: Mapping[str, bytes], tests: Mapping[str, bytes]) -> list[Path]:
    if request_type != "register_block":
        return []
    assert cand_raw is not None
    base = _block_base(config, cand_raw)
    return [base / rel for rel in {**artifacts, **tests}]


def _submit_path_problems(config: ComplibConfig, request: ECRInput) -> list[Problem]:
    cand, _bad = _parse_candidate(request.candidate_block)
    if cand is None:
        return []  # 由静态门槛报 candidate_invalid
    try:
        _check_block_paths(config, [(cand, request.artifact_files, request.test_files)])
    except ECRValidationError as exc:
        return [Problem("unsafe_path", str(exc), subject=cand.part_id)]
    return []


def submit_ecr(
    config: ComplibConfig, request: ECRInput, *, project_roots: Sequence[Path],
) -> ECROutcome:
    is_reg = request.request_type == "register_block"
    if not is_reg and request.request_type != "change_state":
        raise ValueError(f"未知 request_type：{request.request_type!r}")
    changes = _changes_dir(config)

    for _ in range(MAX_ROUNDS):
        if is_reg:
            reg, model = registry.load_part_model(config, require_state=True)
        else:
            reg = registry.load_registry(config, require_state=True)
        eff = _check_effectivity(request.effectivity)
        roots = [Path(os.path.abspath(p)) for p in project_roots]
        if is_reg:
            try:
                fp = _fingerprint_of(request, roots)
            except UnicodeEncodeError as exc:
                raise pdm_model.PartInputError("登记请求必须能用 UTF-8 编码") from exc
        else:
            fp = None
            try:
                _dump(request.target_state_change)
                for root in roots:
                    str(root).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise InvalidStateTransitionError("状态请求必须是可用 UTF-8 编码的 JSON 数据") from exc
        ecrs, next_ecr = _probe(config, "ECR")
        ecos, next_eco = _probe(config, "ECO")
        assert reg.state is not None
        ecr_id, eco_id = f"ECR-{next_ecr}", f"ECO-{next_eco}"
        ecr_path, eco_path = _seq_path(config, "ECR", next_ecr), _seq_path(config, "ECO", next_eco)
        wu: WhereUsedReport | None = None
        card = None
        plan = None
        if is_reg:
            replayed = _replay(fp, request, reg, ecrs, ecos)  # type: ignore[arg-type]
            if replayed is not None:
                return replayed
            candidate_model, structure_problems = _structure_candidate(request, reg, model)
            path_problems = _submit_path_problems(config, request)
            gates = _registration_gates(config, request, reg, structure_problems=structure_problems,
                                        path_problems=path_problems)
            if path_problems:  # 路径非法：零写入，连 rejected ECR 也不落盘
                return _unsaved_rejection(gates)
            ok = len(gates) == len(GATE_ORDER) and all(g.passed for g in gates.values())
            problems = [p for g in gates.values() if not g.passed for p in g.problems]
            if ok:
                cand, _bad = _parse_candidate(request.candidate_block)
                assert cand is not None
                _cls, old, _why = _classify(cand, reg)
                wu = assembly.where_used(old.part_id if old else cand.part_id, roots)
                card = _review_card(
                    wu, incompatible=gates["fff"].detail.get("route") == ROUTE_INCOMPATIBLE,
                    disable=False)
            status = "rejected" if not ok else ("pending_review" if card else "approved")
        else:
            gates = {}
            problems = []
            plan = _plan_state(reg, request.target_state_change)
            wu = assembly.where_used(plan[0], roots)
            card = _review_card(wu, incompatible=False, disable=plan[1] == "禁用")
            status = "pending_review" if card else "approved"
        doc = _ecr_doc(ecr_id, request, fp, eff, gates, wu, status, card,
                       eco_id if status == "approved" else None, problems)
        outcome = _outcome_from_doc(json.loads(_dump(doc)))
        try:
            os.makedirs(changes, exist_ok=True)
            if status != "approved":
                model_paths = [model.path] if is_reg and model.persisted else []
                got = _consistent_bytes(reg, model_paths)
                if got is None:
                    continue
                if model_paths and _sha(got[_key(model.path)]) != model.doc_sha:
                    continue
                store_tx.commit([(ecr_path, None, _dump(doc))])
                return outcome
            extra = _extra_targets(config, request.request_type, request.candidate_block,
                                   request.artifact_files, request.test_files)
            got = _consistent_bytes(reg, extra)
            if got is None:
                continue
            n_cat = len(reg.catalog.blocks)
            eco = _eco_doc(
                eco_id, ecr_id, request.request_type,
                [_candidate_part_id(request)] if is_reg else [],  # type: ignore[list-item]
                [] if is_reg else plan[3],  # type: ignore[index]
                reg.state.rev, eff, n_cat, n_cat + (1 if is_reg else 0), None)
            batch = _approve_batch(
                config, reg, got, ecr_path, None, doc, eco_path, eco, request.request_type,
                request.candidate_block, request.artifact_files, request.test_files, plan)
            if is_reg and model.persisted:
                assert candidate_model is not None
                batch.append((model.path, model.doc_sha, pdm_model.dump_model(candidate_model)))
            _mkdirs_checked(
                config, [(cand, request.artifact_files, request.test_files)] if is_reg else [], extra)
            store_tx.commit(batch)
            return outcome
        except store_tx.ConflictError:
            continue
        except ECRValidationError as exc:  # 提交前复核：首次校验后写盘位置变得不合规
            return _unsaved_rejection({"static_rules": _gate("static_rules", [
                Problem("unsafe_path", str(exc), subject=_candidate_part_id(request))])})
    raise store_tx.ConflictError("提交冲突重试次数用尽")


class ECRValidationError(ValidationProblemError):
    """变更候选或参数非法。"""


class ReviewRequiredError(ValidationProblemError):
    """缺少有效人工评审。"""


def _ecr_text(value, name, error=ECRValidationError):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise error(f"{name} 必须是非空字符串")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise error(f"{name} 无法编码") from exc
    return value


def _effectivity_timestamp(value: str):
    try:
        return pdm_model.parse_timestamp(value)
    except pdm_model.PartInputError as exc:
        raise ECRValidationError(str(exc)) from exc


def normalize_effectivity_conditions(
    spec: EffectivitySpec | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Validate conditions and produce a deterministic JSON-compatible snapshot."""
    if spec is None:
        return None
    if isinstance(spec, EffectivitySpec):
        spec = {field.name: getattr(spec, field.name) for field in dataclasses.fields(EffectivitySpec)}
    if not isinstance(spec, Mapping) or set(spec) - {
        "effective_from", "effective_until", "release_batches", "instance_ids",
    }:
        raise ECRValidationError("effectivity_conditions 字段非法")
    start = spec.get("effective_from")
    end = spec.get("effective_until")
    start_time = _effectivity_timestamp(start) if start is not None else None
    end_time = _effectivity_timestamp(end) if end is not None else None
    if start_time is not None and end_time is not None and start_time > end_time:
        raise ECRValidationError("effective_from 晚于 effective_until")
    normalized = {"effective_from": start, "effective_until": end}
    for name in ("release_batches", "instance_ids"):
        values = spec.get(name, ())
        if not isinstance(values, (Sequence, set, frozenset)) or isinstance(values, (str, bytes, bytearray)):
            raise ECRValidationError(f"{name} 必须为字符串集合")
        unique = set()
        for value in values:
            if not isinstance(value, str) or not value:
                raise ECRValidationError(f"{name} 元素必须为非空字符串")
            try:
                value.encode("utf-8")
                if name == "instance_ids":
                    archive.validate_instance_id(value)
            except (UnicodeEncodeError, archive.ArchiveInputError) as exc:
                raise ECRValidationError(f"{name} 元素非法") from exc
            unique.add(value)
        normalized[name] = sorted(unique)
    return normalized if any(normalized.values()) else None


def evaluate_effectivity(
    spec: EffectivitySpec | Mapping[str, Any] | None, *, now: str,
    release_batch: str | None = None, instance_id: str | None = None,
) -> EffectivityVerdict:
    conditions = normalize_effectivity_conditions(spec)
    current = _effectivity_timestamp(now)
    if conditions is None:
        return EffectivityVerdict(True, ())
    reasons = []
    start = conditions["effective_from"]
    end = conditions["effective_until"]
    if start is not None and current < _effectivity_timestamp(start):
        reasons.append(f"before_effective_from: {now} < {start}")
    if end is not None and current > _effectivity_timestamp(end):
        reasons.append(f"after_effective_until: {now} > {end}")
    if conditions["release_batches"] and release_batch not in conditions["release_batches"]:
        reasons.append(f"release_batch_mismatch: {release_batch!r}")
    if conditions["instance_ids"] and instance_id not in conditions["instance_ids"]:
        reasons.append(f"instance_id_mismatch: {instance_id!r}")
    return EffectivityVerdict(not reasons, tuple(reasons))


def resolve_operator(config: ComplibConfig, operator: str | None = None) -> str:
    operator = _ecr_text(os.environ.get("COMPLIB_OPERATOR") if operator is None else operator,
                         "operator", pdm_model.AuthorizationError)
    if operator not in config.trusted_operators:
        raise pdm_model.AuthorizationError("operator 不在可信名单")
    return operator


def _impact_paths(record, model, reg):
    paths = []
    items = record.get("items") or ()
    if not items:
        candidate = record.get("candidate_block") or {}
        state = record.get("target_state_change") or {}
        pid = state.get("part_id") or candidate.get("replaces")
        if not pid and isinstance(candidate.get("version"), int) and candidate.get("version") > 1:
            pid = f"{candidate.get('name')}@{candidate['version'] - 1}"
        items = ({"old_part_id": pid},) if pid else ()
    if model is None:
        if reg is not None:
            for item in items:
                pid = item.get("old_part_id")
                if pid:
                    paths.extend({"part_id": block.part_id, "depends": pid}
                                 for block in reg.catalog.blocks if pid in block.depends)
        return paths
    for item in items:
        mid = item.get("old_master_id")
        pid = item.get("old_part_id")
        rid = item.get("rev_id") or model.aliases.get(pid)
        if not mid and rid in model.revisions:
            mid = model.revisions[rid].master_id
        if mid in model.masters:
            paths.extend(_jsonable(structure.where_used_paths(model, mid)))
            if reg is not None:
                for revision in model.revisions.values():
                    if revision.master_id == mid and revision.legacy_part_id:
                        paths.extend(_jsonable(structure.depends_where_used_paths(
                            model, revision.legacy_part_id, reg.catalog.blocks)))
        elif pid and reg is not None:
            paths.extend(_jsonable(structure.depends_where_used_paths(model, pid, reg.catalog.blocks)))
    return paths


def requires_manual_review(
    ecr_record: Mapping[str, Any], model: pdm_model.PartModel | None = None,
    reg: RegistrySnapshot | None = None,
) -> tuple[bool, tuple[str, ...]]:
    items = ecr_record.get("items") or ()
    legacy = ecr_record.get("gates", {}).get("fff", {}).get("detail", {}) or {}
    state = ecr_record.get("target_state_change") or {}
    reasons = []
    candidate = ecr_record.get("candidate_block") or {}
    if (legacy.get("route") == ROUTE_INCOMPATIBLE
            or (candidate.get("replaces") and not candidate.get("compat"))
            or any(i.get("upgrade_mode") == "new_master" or i.get("fff_compatible") is False for i in items)):
        reasons.append("incompatible")
    if state.get("new_status") in ("停止新用", "禁用", "废弃") or any(i.get("kind") == "state_change" for i in items):
        reasons.append("state_change")
    if (ecr_record.get("impact_paths") or ecr_record.get("affected_projects")
            or ecr_record.get("propagation_report")
            or (ecr_record.get("where_used") or {}).get("hits")
            or _impact_paths(ecr_record, model, reg)):
        reasons.append("upstream_affected")
    if ecr_record.get("bound_rev_ids") or any(i.get("kind") == "assembly_change" for i in items):
        reasons.append("revision_lifecycle")
    return bool(reasons), tuple(reasons)


def _reviewers(values, author, *, nonempty=False):
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        raise ECRValidationError("评审名单必须是序列")
    result = list(dict.fromkeys(_ecr_text(v, "reviewer") for v in values))
    if author in result or (nonempty and not result):
        raise ECRValidationError("评审名单不得含作者且须满足非空要求")
    return result


def _read_ecr(config, ecr_id):
    from complib_mgr.records import RecordNotFoundError, RecordFormatError
    import re
    if not isinstance(ecr_id, str) or not re.fullmatch(r"ECR-[1-9][0-9]*", ecr_id):
        raise RecordNotFoundError("ECR 编号非法")
    path = _changes_dir(config) / (ecr_id + ".json")
    raw = _read_one(path)
    if raw is None:
        raise RecordNotFoundError(f"ECR 不存在：{ecr_id}")
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("记录必须为对象")
    except (ValueError, UnicodeError) as exc:
        raise RecordFormatError("ECR 格式非法") from exc
    return path, _sha(raw), doc


def _check_state(doc, *states):
    if doc.get("status") not in states:
        raise ECRStateError(f"ECR 状态不允许操作：{doc.get('status')}")


def _check_reviewer(doc, reviewer):
    _ecr_text(reviewer, "reviewer", pdm_model.AuthorizationError)
    if reviewer == doc.get("author") or reviewer not in (doc.get("authorized_reviewers") or ()):
        raise pdm_model.AuthorizationError("评审人无权操作")


def _review_card_append(doc, reviewer, decision, comment):
    doc.setdefault("review_cards", []).append(dict(
        reviewer=reviewer, decision=decision, comment=comment,
        reviewed_at=archive.utc_now_iso(), candidate_sha=doc.get("candidate_sha")))


def _invalidate_cards(doc):
    doc.setdefault("review_audit", []).extend(
        dict(card, authorized_reviewers=list(doc.get("authorized_reviewers") or ()))
        for card in doc.get("review_cards", []))
    doc["review_cards"] = []


def _bind_model(model, doc, *, to_state, reason=None):
    from complib_mgr import partlib
    ids = doc.get("bound_rev_ids", [])
    if not ids:
        return []
    for rid in ids:
        rev = model.revisions.get(rid)
        if rev is None:
            raise ECRValidationError(f"绑定修订不存在：{rid}")
        if to_state == "in_review":
            if rev.state != "draft":
                raise pdm_model.RevisionStateError(f"修订非 draft：{rid}")
            if rev.author != doc["author"]:
                raise pdm_model.AuthorizationError("草稿作者不符")
        elif rev.review_ecr_id != doc["ecr_id"]:
            raise pdm_model.RevisionStateError("修订未绑定当前 ECR")
    candidate = partlib._transition_model(model, ids, to_state=to_state, author=doc.get("author"),
                                         ecr_id=doc["ecr_id"], reason=reason)
    return [(model.path, model.doc_sha, pdm_model.dump_model(candidate))]


def _model_guards(reg, model, batch):
    guards = [(reg.catalog.path, reg.catalog.catalog_sha), (reg.state.path, reg.state.state_sha)]
    if registry.is_default_catalog(reg.config) and all(p != model.path for p, _, _ in batch):
        guards.append((model.path, model.doc_sha))
    return guards


def _candidate_digest(doc, model, reg):
    doc["impact_paths"] = _impact_paths(doc, model, reg)
    # The bound revisions transition as part of create/resubmit; normalize that
    # expected lifecycle change in the evidence recorded for review.
    for path in doc["impact_paths"]:
        for step in path.get("steps", []):
            if step.get("rev_id") in doc["bound_rev_ids"] and step.get("state") == "in_review":
                step["state"] = "draft"
    effectivity = doc.get("effectivity")
    roots = [Path(p) for p in effectivity.get("projects", [])] if isinstance(effectivity, dict) else []
    hits = []
    for item in doc["items"]:
        pid = item.get("old_part_id")
        if pid:
            hits.extend(_where_to_json(assembly.where_used(pid, roots))["hits"])
    doc["affected_projects"] = hits
    required, reasons = requires_manual_review(doc, model, reg)
    doc.update(requires_manual_review=required, manual_review_reasons=list(reasons))
    evidence = {k: doc.get(k) for k in ("items", "propagation_decisions", "impact_paths", "affected_projects")}
    if doc.get("effectivity_conditions") is not None:
        evidence["effectivity_conditions"] = doc["effectivity_conditions"]
    evidence["bound_revisions"] = [
        {k: v for k, v in dataclasses.asdict(model.revisions[rid]).items()
         if k not in ("state", "review_ecr_id", "return_reason", "reviewed_by")}
        for rid in doc["bound_rev_ids"]]
    try:
        doc["candidate_sha"] = canonical_sha256(_dump(evidence))
    except (ValueError, TypeError) as exc:
        raise ECRValidationError("候选无法序列化") from exc


def _prepare_items(config, doc, items, decisions, reg, model):
    if not isinstance(items, Sequence) or not items or isinstance(items, (str, bytes)):
        raise ECRValidationError("items 必须非空")
    rows, batch, bound = [], [], []
    code_rows = []
    candidate_items = {}
    new_parts = {}
    for item in items:
        if isinstance(item, ECRItemInput) and isinstance(item.candidate_entry, BlockEntry):
            if item.candidate_entry.part_id in candidate_items:
                raise ECRValidationError("重复代码候选")
            candidate_items[item.candidate_entry.part_id] = item
            old_master = item.old_master_id
            legacy = item.old_part_id or item.candidate_entry.replaces
            if old_master is None and legacy in model.aliases:
                old_master = model.revisions[model.aliases[legacy]].master_id
            if old_master and item.upgrade_mode == "new_master":
                new_parts[old_master] = item.candidate_entry.part_id
    mem = reg
    for candidate_item in candidate_items.values():
        entry = candidate_item.candidate_entry
        deps = tuple(new_parts.get(dep.removeprefix("@new_part:"), dep)
                     if dep.startswith("@new_part:") else dep for dep in entry.depends)
        mem = _memory_registry(mem, dataclasses.replace(entry, depends=deps))
    for index, item in enumerate(items):
        if not isinstance(item, ECRItemInput) or item.kind not in ("code_change", "assembly_change", "state_change"):
            raise ECRValidationError("非法变更项")
        if item.upgrade_mode not in ("new_revision", "new_master"):
            raise ECRValidationError("非法升级模式")
        for name in ("old_part_id", "old_master_id", "rev_id", "target_state", "fff_rationale"):
            value = getattr(item, name)
            if value is not None and value != "":
                _ecr_text(value, name)
        if item.fff_compatible is not None and type(item.fff_compatible) is not bool:
            raise ECRValidationError("fff_compatible 必须为布尔值")
        if item.links is not None and (not isinstance(item.links, Sequence)
                or isinstance(item.links, (str, bytes)) or not all(isinstance(link, Mapping) for link in item.links)):
            raise ECRValidationError("links 必须是对象序列")
        if item.attrs is not None and not isinstance(item.attrs, Mapping):
            raise ECRValidationError("attrs 必须是对象")
        row = {f.name: _jsonable(getattr(item, f.name)) for f in dataclasses.fields(item)
               if f.name not in ("artifact_files", "test_files", "candidate_entry")}
        if item.rev_id is not None:
            _ecr_text(item.rev_id, "rev_id")
            if item.rev_id not in model.revisions or item.rev_id in bound:
                raise ECRValidationError("绑定修订不存在或重复")
            bound.append(item.rev_id)
            if row["old_master_id"] is None:
                row["old_master_id"] = model.revisions[item.rev_id].master_id
        if item.old_part_id is not None and item.old_part_id not in reg.by_part:
            raise ECRValidationError("旧零件不存在")
        if item.old_master_id is not None and item.old_master_id not in model.masters:
            raise ECRValidationError("旧 Master 不存在")
        if item.kind == "assembly_change":
            if item.fff_compatible is False and item.upgrade_mode == "new_revision":
                raise ECRValidationError("装配 FFF 与升级模式冲突")
            if item.rev_id is None and item.links is None:
                raise ECRValidationError("缺少装配候选")
            row["fff_gate"] = {"compatible": item.fff_compatible, "rationale": item.fff_rationale}
        elif item.kind == "state_change":
            if item.target_state not in ("active", "停止新用", "禁用", "废弃") or not (item.old_part_id or item.old_master_id):
                raise ECRValidationError("非法状态项")
        else:
            cand = item.candidate_entry
            if not isinstance(cand, BlockEntry):
                raise ECRValidationError("缺少代码候选")
            artifacts, tests = item.artifact_files or {}, item.test_files or {}
            if not isinstance(artifacts, Mapping) or not isinstance(tests, Mapping):
                raise ECRValidationError("制品及测试必须为映射")
            if set(artifacts) != set(cand.files) or set(tests) != set(cand.tests):
                raise ECRValidationError("制品或测试路径与候选不符")
            for files in (artifacts, tests):
                for rel, content in files.items():
                    _ecr_text(rel, "文件路径")
                    if not isinstance(content, bytes):
                        raise ECRValidationError("制品及测试须为字节")
                    try:
                        assembly.project_lib_path(rel)
                    except ComplibError as exc:
                        raise ECRValidationError("非法暂存路径") from exc
            parsed, problems = _parse_candidate(cand.raw)
            if parsed is None or problems or cand.part_id in reg.by_part or parsed != cand:
                raise ECRValidationError("候选条目非法或零件号已存在")
            cls, _, why = _classify(cand, reg)
            if cls is None:
                raise ECRValidationError(why or "候选声明非法")
            request = ECRInput("register_block", cand.raw, dict(artifacts), dict(tests), None, doc["effectivity"])
            closure = rules.resolve_dependency_closure([cand.part_id], mem)
            if closure.unknown or closure.conflicts:
                raise ECRValidationError("候选依赖非法")
            deps = {}
            for pid in closure.parts:
                if pid == cand.part_id:
                    continue
                files = (candidate_items[pid].artifact_files or {} if pid in candidate_items
                         else registry.read_block_files(config, pid, reg).artifact_files)
                for rel, data in files.items():
                    if rel in deps and deps[rel] != data:
                        raise ECRValidationError("候选依赖制品冲突")
                    deps[rel] = data
            code_rows.append((index, item, row, cand, request, deps))
        rows.append(row)
    # 全部项的输入校验之后、任何自测和写盘之前：校验 schema:2 写盘路径并跨条目查重。
    _check_block_paths(config, [(cand, request.artifact_files, request.test_files)
                                for _i, _item, _row, cand, request, _deps in code_rows])
    for index, item, row, cand, request, deps in code_rows:
        self_gate = _self_test_gate(request, cand, deps)
        conf_gate = _conformance_gate(config, request, cand, deps)
        fff = _fff_gate(config, request, cand, reg, deps)
        if not self_gate.passed or not conf_gate.passed:
            raise ECRValidationError("候选测试或基座门禁失败")
        old = item.old_part_id or (f"{cand.name}@{cand.version-1}" if cand.version > 1 else None)
        if (old in reg.by_part or item.old_master_id) and item.upgrade_mode == "new_revision" and (
                not fff.passed or fff.detail.get("verdict_status") != "compatible" or item.fff_compatible is False):
            raise ECRValidationError("FFF 与兼容升级声明冲突")
        if item.fff_compatible is True and fff.detail.get("verdict_status") != "compatible":
            raise ECRValidationError("FFF 与兼容声明冲突")
        row["old_part_id"] = old if old in reg.by_part else item.old_part_id
        if row["old_master_id"] is None and row["old_part_id"] in model.aliases:
            row["old_master_id"] = model.revisions[model.aliases[row["old_part_id"]]].master_id
        row["candidate_entry"] = _jsonable(cand)
        row["fff_gate"] = _gate_to_json(fff)
        staged = {}
        for label, files in (("artifacts", request.artifact_files), ("tests", request.test_files)):
            staged[label] = {}
            for rel, content in files.items():
                path = _changes_dir(config) / (doc["ecr_id"] + ".d") / str(index) / label / rel
                staged[label][rel] = {"path": str(path.relative_to(_changes_dir(config))), "sha": _sha(content)}
                batch.append((path, _sha(_read_one(path)), content))
        row["staged"] = staged
    if not isinstance(decisions, Sequence) or isinstance(decisions, (str, bytes)):
        raise ECRValidationError("传播决策必须是序列")
    for decision in decisions:
        if not isinstance(decision, PropagationDecision) or decision.action not in ("adopt_new", "keep_old"):
            raise ECRValidationError("非法传播决策")
        _ecr_text(decision.parent_master_id, "parent_master_id")
        if decision.parent_master_id not in model.masters:
            raise ECRValidationError("传播父 Master 不存在")
        if decision.parent_rev_id is not None:
            revision = model.revisions.get(decision.parent_rev_id)
            if revision is None or revision.master_id != decision.parent_master_id:
                raise ECRValidationError("传播父修订不存在或归属不符")
        if not isinstance(decision.path_hint, Sequence) or isinstance(decision.path_hint, (str, bytes)):
            raise ECRValidationError("path_hint 必须为字符串序列")
        for step in decision.path_hint:
            _ecr_text(step, "path_hint")
        if decision.action == "keep_old":
            _ecr_text(decision.stop_reason, "stop_reason")
        else:
            candidates = [r for r in rows if r.get("old_master_id") == decision.parent_master_id and r.get("fff_gate")]
            if decision.fff_compatible is True:
                _ecr_text(decision.stop_reason, "stop_reason")
            if type(decision.fff_compatible) is not bool or not candidates:
                raise ECRValidationError("adopt_new 缺少真实候选或 FFF 声明")
            if any((r["upgrade_mode"] == "new_revision") != decision.fff_compatible for r in candidates):
                raise ECRValidationError("传播决策与候选冲突")
    reports = []
    seen = {}
    for row in rows:
        if row.get("old_master_id") and row["upgrade_mode"] == "new_master":
            report = _propagation(model, reg, row["old_master_id"], decisions, None, seen=seen)
            reports.extend(_jsonable(report.branches))
    doc.update(items=rows, bound_rev_ids=bound, propagation_decisions=_jsonable(decisions),
               propagation_report=reports)
    try:
        _dump(rows)
        _dump(doc["propagation_decisions"])
    except (TypeError, ValueError) as exc:
        raise ECRValidationError("非法候选字段") from exc
    return batch


def create_ecr(config: ComplibConfig, ecr_input: ECRInput) -> ECROutcome:
    if not isinstance(ecr_input, ECRInput):
        raise ECRValidationError("ECRInput 非法")
    conditions = normalize_effectivity_conditions(ecr_input.effectivity_conditions)
    if not isinstance(ecr_input.items, Sequence) or isinstance(ecr_input.items, (str, bytes)):
        raise ECRValidationError("items 必须为序列")
    author = _ecr_text(ecr_input.author, "author") if ecr_input.items or ecr_input.author is not None else None
    reviewers = _reviewers(ecr_input.authorized_reviewers, author)
    reg, model = registry.load_part_model(config)
    _, seq = _probe(config, "ECR")
    eid = f"ECR-{seq}"
    eff = _check_effectivity(ecr_input.effectivity)
    doc = _ecr_doc(eid, dataclasses.replace(ecr_input, artifact_files={}, test_files={}),
                   None, eff, {}, None, "in_review", None, None, [])
    doc.pop("staged_artifacts", None)
    doc.pop("staged_tests", None)
    doc.update(schema="ecr.v2", author=author, authorized_reviewers=reviewers,
               review_cards=[], review_audit=[], audit_log=[])
    if conditions is not None:
        doc["effectivity_conditions"] = conditions
    items = ecr_input.items
    if not items:
        if ecr_input.request_type == "register_block":
            cand, problems = _parse_candidate(ecr_input.candidate_block)
            if cand is None or problems:
                raise ECRValidationError("非法旧格式候选")
            cls, old, _ = _classify(cand, reg)
            items = (ECRItemInput("code_change", old_part_id=old.part_id if old else None,
                                  candidate_entry=cand, artifact_files=ecr_input.artifact_files,
                                  test_files=ecr_input.test_files,
                                  upgrade_mode="new_master" if cls == _INCOMPAT else "new_revision"),)
        elif ecr_input.request_type == "change_state" and ecr_input.target_state_change:
            try:
                pid, status, _, _ = _plan_state(reg, ecr_input.target_state_change)
            except InvalidStateTransitionError as exc:
                raise ECRValidationError(str(exc)) from exc
            items = (ECRItemInput("state_change", old_part_id=pid, target_state=status or "active"),)
        else:
            raise ECRValidationError("缺少变更项")
    batch = _prepare_items(config, doc, items, ecr_input.propagation_decisions, reg, model)
    batch.extend(_bind_model(model, doc, to_state="in_review"))
    _candidate_digest(doc, model, reg)
    path = _seq_path(config, "ECR", seq)
    try:
        batch.append((path, None, _dump(doc)))
    except (ValueError, TypeError) as exc:
        raise ECRValidationError("ECR 无法序列化") from exc
    _mkdirs([p for p, _, _ in batch])
    store_tx.commit_strict(batch, guards=_model_guards(reg, model, batch))
    return _outcome_from_doc(doc)


def record_review(config: ComplibConfig, ecr_id: str, *, reviewer: str,
                  decision: str, comment: str = "") -> dict[str, Any]:
    if decision == "return":
        return return_ecr(config, ecr_id, reviewer=reviewer, reason=comment)
    if decision == "reject":
        path, sha, doc = _read_ecr(config, ecr_id)
        _check_state(doc, "in_review")
        _check_reviewer(doc, reviewer)
        _ecr_text(comment, "reason")
        return _return_or_reject(config, path, sha, doc, reviewer, comment, "reject")
    path, sha, doc = _read_ecr(config, ecr_id)
    _check_state(doc, "in_review")
    _check_reviewer(doc, reviewer)
    if decision != "approve":
        raise ECRValidationError("非法评审决策")
    if not isinstance(comment, str):
        raise ECRValidationError("comment 必须为字符串")
    try:
        comment.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ECRValidationError("comment 无法编码") from exc
    _review_card_append(doc, reviewer, decision, comment)
    store_tx.commit_strict([(path, sha, _dump(doc))])
    return doc


def _return_or_reject(config, path, sha, doc, reviewer, reason, decision):
    batch = []
    guards = []
    if doc.get("bound_rev_ids"):
        reg, model = registry.load_part_model(config)
        if doc["status"] == "in_review":
            batch = _bind_model(model, doc, to_state="draft", reason=reason)
        else:
            revisions = dict(model.revisions)
            for rid in doc["bound_rev_ids"]:
                revision = revisions.get(rid)
                if revision is None or revision.state != "draft":
                    raise pdm_model.RevisionStateError("修订非 draft")
                revisions[rid] = dataclasses.replace(revision, review_ecr_id=None,
                                                      return_reason=reason)
            candidate = dataclasses.replace(model, revisions=revisions)
            batch = [(model.path, model.doc_sha, pdm_model.dump_model(candidate))]
        guards = _model_guards(reg, model, batch)
    doc.update(status="returned" if decision == "return" else "rejected", return_reason=reason)
    if decision == "return":
        doc["returned_by"] = reviewer
    else:
        doc.update(rejected_by=reviewer, reject_reason=reason)
    _review_card_append(doc, reviewer, decision, reason)
    batch.append((path, sha, _dump(doc)))
    store_tx.commit_strict(batch, guards=guards)
    return doc


def return_ecr(config: ComplibConfig, ecr_id: str, *, reviewer: str, reason: str) -> dict[str, Any]:
    path, sha, doc = _read_ecr(config, ecr_id)
    _check_state(doc, "in_review")
    _check_reviewer(doc, reviewer)
    _ecr_text(reason, "reason")
    return _return_or_reject(config, path, sha, doc, reviewer, reason, "return")


def reject_ecr_atomic(config: ComplibConfig, ecr_id: str, *, rejector: str, reason: str) -> dict[str, Any]:
    _ecr_text(rejector, "rejector", ValueError)
    _ecr_text(reason, "reason", ValueError)
    path, sha, doc = _read_ecr(config, ecr_id)
    _check_state(doc, "in_review", "returned")
    if doc.get("authorized_reviewers"):
        _check_reviewer(doc, rejector)
    elif rejector != doc.get("author"):
        raise pdm_model.AuthorizationError("空名单仅作者可撤回")
    return _return_or_reject(config, path, sha, doc, rejector, reason, "reject")


def resubmit_ecr(
    config: ComplibConfig, ecr_id: str, *, author: str,
    items: Sequence[ECRItemInput] | None = None,
    propagation_decisions: Sequence[PropagationDecision] | None = None,
    authorized_reviewers: Sequence[str] | None = None,
    effectivity_conditions: EffectivitySpec | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    path, sha, doc = _read_ecr(config, ecr_id)
    _check_state(doc, "returned")
    _ecr_text(author, "author", pdm_model.AuthorizationError)
    if author != doc.get("author"):
        raise pdm_model.AuthorizationError("仅原作者可重提")
    if effectivity_conditions is not None:
        conditions = normalize_effectivity_conditions(effectivity_conditions)
        if conditions is None:
            doc.pop("effectivity_conditions", None)
        else:
            doc["effectivity_conditions"] = conditions
    new_reviewers = (_reviewers(authorized_reviewers, author) if authorized_reviewers is not None
                     else doc.get("authorized_reviewers", []))
    reg, model = registry.load_part_model(config)
    staged_shas = {}
    if items is None:
        items = []
        for row in doc["items"]:
            fields = {f.name: row[f.name] for f in dataclasses.fields(ECRItemInput) if f.name in row}
            if row.get("candidate_entry"):
                fields["candidate_entry"], _ = _parse_candidate(row["candidate_entry"]["raw"])
            for label, metadata in row.get("staged", {}).items():
                files = {}
                for rel, info in metadata.items():
                    staged_path = _changes_dir(config) / info["path"]
                    data = _read_one(staged_path)
                    staged_shas[staged_path] = _sha(data)
                    if data is None:
                        raise ECRValidationError("缺少暂存制品")
                    files[rel] = data
                fields["artifact_files" if label == "artifacts" else "test_files"] = files
            items.append(ECRItemInput(**fields))
    if propagation_decisions is None:
        propagation_decisions = [PropagationDecision(**d) for d in doc.get("propagation_decisions", [])]
    batch = _prepare_items(config, doc, items, propagation_decisions, reg, model)
    batch = [(p, staged_shas.get(p, old), new) for p, old, new in batch]
    batch.extend(_bind_model(model, doc, to_state="in_review"))
    _candidate_digest(doc, model, reg)
    _invalidate_cards(doc)
    doc.update(status="in_review", return_reason=None, returned_by=None, authorized_reviewers=new_reviewers)
    batch.append((path, sha, _dump(doc)))
    _mkdirs([p for p, _, _ in batch])
    store_tx.commit_strict(batch, guards=_model_guards(reg, model, batch))
    return doc


def assign_reviewers(config: ComplibConfig, ecr_id: str, *, operator: str,
                     authorized_reviewers: Sequence[str]) -> dict[str, Any]:
    path, sha, doc = _read_ecr(config, ecr_id)
    _check_state(doc, "pending", "open", "pending_review", "in_review")
    if doc.get("authorized_reviewers"):
        raise ECRStateError("已有评审名单")
    if doc.get("author") is None:
        resolve_operator(config, operator)
    elif operator != doc["author"]:
        raise pdm_model.AuthorizationError("仅作者可补名单")
    new = _reviewers(authorized_reviewers, doc.get("author"), nonempty=True)
    old = doc.get("authorized_reviewers", [])
    _invalidate_cards(doc)
    doc["authorized_reviewers"] = new
    doc.setdefault("audit_log", []).append(dict(operator=operator, time=archive.utc_now_iso(),
                                                old_reviewers=old, new_reviewers=new))
    store_tx.commit_strict([(path, sha, _dump(doc))])
    return doc


def analyze_propagation(config: ComplibConfig, source_master_id: str, *,
                        decisions: Sequence[PropagationDecision] = (),
                        new_master_id: str | None = None) -> PropagationReport:
    reg, model = registry.load_part_model(config)
    return _propagation(model, reg, source_master_id, decisions, new_master_id)


def _propagation_choice(decision: PropagationDecision) -> tuple[str, bool | None]:
    return (decision.action, bool(decision.fff_compatible) if decision.action == "adopt_new" else None)


def _propagation(model, reg, source, decisions, new_master, *, seen=None):
    if not isinstance(source, str) or source not in model.masters:
        raise pdm_model.PartNotFoundError(f"Master 不存在：{source!r}")
    structure._raise_if_cycle(model)
    if not isinstance(decisions, Sequence) or isinstance(decisions, (str, bytes)):
        raise ECRValidationError("传播决策必须是序列")
    if new_master is not None:
        _ecr_text(new_master, "new_master_id")
    definitions = {}
    for d in decisions:
        if not isinstance(d, PropagationDecision) or d.action not in ("keep_old", "adopt_new"):
            raise ECRValidationError("非法传播决策")
        _ecr_text(d.parent_master_id, "parent_master_id")
        if d.parent_rev_id is not None:
            _ecr_text(d.parent_rev_id, "parent_rev_id")
        if not isinstance(d.path_hint, Sequence) or isinstance(d.path_hint, (str, bytes)):
            raise ECRValidationError("path_hint 非法")
        for edge in d.path_hint:
            _ecr_text(edge, "path_hint")
        if d.action == "adopt_new" and type(d.fff_compatible) is not bool:
            raise ECRValidationError("缺少 FFF 决策")
        if d.action == "keep_old" or d.fff_compatible is True:
            _ecr_text(d.stop_reason, "stop_reason")
        key = (d.parent_master_id, d.parent_rev_id, tuple(d.path_hint))
        choice = _propagation_choice(d)
        if key in definitions and definitions[key] != choice:
            raise ECRValidationError("传播决策重复定义冲突")
        definitions[key] = choice
    parents = {}
    for rev in model.revisions.values():
        for link in rev.links:
            for child in (link.child_master, *link.alternates):
                parents.setdefault(child, {}).setdefault(rev.rev_id, []).append((link.link_id, "usage_link"))
    for block in reg.catalog.blocks:
        rid = model.aliases.get(block.part_id)
        if rid is None:
            continue
        for n, dep in enumerate(block.depends, 1):
            if dep in model.aliases:
                child = model.revisions[model.aliases[dep]].master_id
                parents.setdefault(child, {}).setdefault(rid, []).append((f"DEP:{n}", "depends"))
    graph = {mid: set() for mid in model.masters}
    for child, incoming in parents.items():
        graph[child].update(model.revisions[rid].master_id for rid in incoming)
    cycle, _ = structure._depth_first_order(graph)
    if cycle is not None:
        raise structure.StructureCycleError("传播路径成环", cycle)
    branches, stops, continued, unresolved = [], [], [], set()
    if seen is None:
        seen = {}
    pending = [(source, (), (), (source,))]
    while pending:
        child, path, types, chain = pending.pop()
        for rid, edges in sorted(parents.get(child, {}).items()):
            mid = model.revisions[rid].master_id
            if mid in chain:
                raise structure.StructureCycleError("传播路径成环", (*chain, mid))
            usage = [edge for edge in edges if edge[1] == "usage_link"]
            dep = [edge for edge in edges if edge[1] == "depends"]
            groups = [[edge, *dep] for edge in usage] if usage else [[edge] for edge in dep]
            for group in groups:
                next_path = (mid, rid, *path[2:], *(edge[0] for edge in group))
                next_types = tuple(dict.fromkeys((*types, *(edge[1] for edge in group))))
                matches = [d for d in decisions if d.parent_master_id == mid
                           and d.parent_rev_id in (None, rid)
                           and (not d.path_hint or tuple(d.path_hint) == next_path)]
                exact = [d for d in matches if d.path_hint]
                matches = exact or matches
                choices = {_propagation_choice(d) for d in matches}
                if len(choices) > 1:
                    raise ECRValidationError("传播决策冲突")
                if not matches:
                    unresolved.add(mid)
                    branches.append(PropagationBranch(next_path, next_types, False, None, None, "", chain, (mid,)))
                    continue
                d = matches[0]
                parent_key = (mid, rid)
                choice = _propagation_choice(d)
                if parent_key in seen and seen[parent_key] != choice:
                    raise ECRValidationError("同一父修订传播决策冲突")
                seen[parent_key] = choice
                stopped = d.action == "keep_old" or d.fff_compatible is True
                action = "keep_old" if d.action == "keep_old" else "new_revision" if stopped else "new_master"
                next_chain = chain if stopped else (*chain, mid)
                branches.append(PropagationBranch(next_path, next_types, stopped, mid if stopped else None,
                                                  action if stopped else None, d.stop_reason, next_chain))
                if stopped:
                    stops.append(dict(path=next_path, stop_point=mid, stop_action=action, stop_reason=d.stop_reason))
                else:
                    continued.append(next_path)
                    pending.append((mid, next_path, next_types, next_chain))
    return PropagationReport(source, new_master, tuple(branches), tuple(stops), tuple(continued),
                             tuple(sorted(unresolved)))


def _approval_reviewer(doc, model, reg, approver, comment):
    cards = {}
    for card in doc.get("review_cards", []):
        if card.get("candidate_sha") == doc.get("candidate_sha"):
            cards[card["reviewer"]] = card
    if any(c["decision"] in ("return", "reject") for c in cards.values()):
        raise ECRStateError("已有退回或驳回评审", required_action="return_ecr")
    authors = {doc.get("author")}
    authors.update(model.revisions[rid].author for rid in doc.get("bound_rev_ids", [])
                   if model is not None and rid in model.revisions)
    reviewers = doc.get("authorized_reviewers") or []
    valid = [r for r, c in cards.items() if r in reviewers and r not in authors and c["decision"] == "approve"]
    if (requires_manual_review(doc, model, reg)[0] and not reviewers
            or reviewers and approver is None and not valid):
        raise ReviewRequiredError("需要授权人工评审")
    if approver is not None:
        _ecr_text(approver, "approver", pdm_model.AuthorizationError)
        if approver not in reviewers or approver in authors:
            raise pdm_model.AuthorizationError("评审人无权批准")
    if not isinstance(comment, str):
        raise ECRValidationError("评审意见必须为字符串")
    try:
        comment.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ECRValidationError("评审意见无法编码") from exc
    if approver is not None:
        _review_card_append(doc, approver, "approve", comment)
    return approver if approver is not None else (valid[-1] if valid else None)


def _replace_reference(value, prefix, mapping):
    if not isinstance(value, str):
        raise ECRValidationError("引用必须是字符串")
    if value.startswith(prefix):
        value = mapping.get(value[len(prefix):], value)
    if value.startswith("@"):
        raise ECRValidationError("未替换或类型错误的占位符")
    return value


def _approve_v2(config, ecr_path, ecr_bytes, doc, approver, comment):
    from complib_mgr import partlib
    reg, model = registry.load_part_model(config)
    original_sha = doc["candidate_sha"]
    staged = []
    finals = {}
    for index, item in enumerate(doc["items"]):
        for label, metadata in item.get("staged", {}).items():
            for rel, info in metadata.items():
                staged.append((index, label, rel, _changes_dir(config) / info["path"], info["sha"]))
    paths = list(dict.fromkeys(path for _i, _l, _r, path, _s in staged))
    data = store_tx.read_consistent(paths) if paths else {}
    for _index, _label, _rel, path, expected in staged:
        content = data[_key(path)]
        if content is None or _sha(content) != expected:
            raise ECRStateError("暂存证据变化", required_action="return_ecr")
    guards = [(path, _sha(data[_key(path)])) for path in paths]
    if any(rid not in model.revisions for rid in doc.get("bound_rev_ids", [])):
        raise ECRStateError("绑定修订证据变化", required_action="return_ecr")
    _candidate_digest(doc, model, reg)
    if doc["candidate_sha"] != original_sha:
        raise ECRStateError("候选证据变化", required_action="return_ecr")
    reviewer = _approval_reviewer(doc, model, reg, approver, comment)
    # 候选证据核对后才计算写盘位置，避免被篡改的 name/version 抢先于证据错误。
    recorded = {}
    for index, label, rel, path, _expected in staged:
        content = data[_key(path)]
        if not doc["items"][index].get("candidate_entry"):
            raise ECRValidationError("暂存制品缺少代码候选")
        target = _block_base(config, doc["items"][index]["candidate_entry"]["raw"]) / rel
        if target in finals and finals[target] != content:
            raise ECRValidationError("制品路径冲突")
        finals[target] = content
        recorded.setdefault(index, {"artifacts": {}, "tests": {}}).setdefault(label, {})[rel] = content
    now = archive.utc_now_iso()
    items = doc["items"]
    decisions = [PropagationDecision(**d) for d in doc.get("propagation_decisions", [])]
    part_map = {}
    for item in items:
        entry = item.get("candidate_entry")
        if entry and item.get("old_master_id"):
            part_map[item["old_master_id"]] = entry["part_id"] if "part_id" in entry else f"{entry['name']}@{entry['version']}"
    entries = []
    row_entries = {}
    for index, item in enumerate(items):
        old = item.get("old_master_id")
        if old and model.masters[old].superseded_by:
            raise ECRValidationError("旧 Master 已被替代")
        if item["kind"] == "state_change":
            continue
        gate = item.get("fff_gate") or {}
        if item["upgrade_mode"] == "new_revision" and (item.get("fff_compatible") is False
                or gate.get("compatible") is False or gate.get("passed") is False
                or (old and item["kind"] == "code_change"
                    and (gate.get("detail") or {}).get("verdict_status") != "compatible")):
            raise ECRValidationError("机械 FFF 不允许兼容发布")
        if item.get("candidate_entry"):
            raw = copy.deepcopy(item["candidate_entry"]["raw"])
            raw["depends"] = [_replace_reference(x, "@new_part:", part_map) for x in raw.get("depends", [])]
            entry, bad = _parse_candidate(raw)
            if entry is None or entry.part_id in reg.by_part or entry.part_id in [e.part_id for e in entries]:
                raise ECRValidationError("代码候选非法或重复")
            entries.append(entry)
            row_entries[index] = entry
    known = set(reg.by_part) | {e.part_id for e in entries}
    if any(dep not in known for e in entries for dep in e.depends):
        raise ECRValidationError("候选依赖不存在")
    candidate = pdm_model.register_entries(model, entries, released_at=now)
    masters, revisions = candidate.masters.copy(), candidate.revisions.copy()
    candidate = dataclasses.replace(candidate, aliases=candidate.aliases.copy())
    next_seq = candidate.next_master_seq
    master_map, row_revs, released = {}, {}, []
    for index, item in enumerate(items):
        if item["kind"] == "state_change":
            continue
        old = item.get("old_master_id")
        rid = candidate.aliases[row_entries[index].part_id] if index in row_entries else item.get("rev_id")
        if rid is None and old is None:
            raise ECRValidationError("装配候选缺少 Master")
        if rid is None:
            n = max((r.rev for r in revisions.values() if r.master_id == old), default=0) + 1
            rid = f"{old}-{n}"
            revisions[rid] = pdm_model.PartRevision(rid, old, n, "in_review", False, None, None, (), {},
                                                    author=doc.get("author"), review_ecr_id=doc["ecr_id"])
        rev = revisions[rid]
        if item["upgrade_mode"] == "new_master" and old and rev.master_id == old:
            if next_seq > 999999:
                raise ECRValidationError("Master 永久号耗尽")
            mid = f"M{next_seq:06d}"
            next_seq += 1
            masters[mid] = dataclasses.replace(masters[old], master_id=mid, superseded_by=None)
            new_rid = f"{mid}-1"
            if rev.has_code:
                candidate.aliases[rev.legacy_part_id] = new_rid
            revisions.pop(rid)
            revisions[new_rid] = dataclasses.replace(rev, master_id=mid, rev_id=new_rid, rev=1)
            rid = new_rid
        mid = revisions[rid].master_id
        if old and item["upgrade_mode"] == "new_master":
            master_map[old] = mid
            masters[old] = dataclasses.replace(masters[old], superseded_by=mid)
        elif old and old != mid:
            raise ECRValidationError("兼容候选 Master 不一致")
        row_revs[index] = rid
        released.append(rid)
    summaries = []
    seen = {}
    for old, mid in master_map.items():
        report = _propagation(model, reg, old, decisions, mid, seen=seen)
        if report.unresolved_parents:
            raise ECRValidationError("未评估上游父件")
        summaries.extend(_jsonable(report.branches))
    for d in decisions:
        if d.action == "adopt_new":
            matching = [i for i in items if i.get("old_master_id") == d.parent_master_id and i.get("fff_gate")]
            if not matching or any((i["upgrade_mode"] == "new_revision") != d.fff_compatible for i in matching):
                raise ECRValidationError("传播候选与 FFF 决策冲突")
    for index, rid in row_revs.items():
        item = items[index]
        rev = revisions[rid]
        if item.get("rev_id"):
            original = model.revisions[item["rev_id"]]
            if original.state != "in_review" or original.review_ecr_id != doc["ecr_id"]:
                raise ECRValidationError("修订未绑定本单")
        links = rev.links
        if index in row_entries:
            links = tuple(dataclasses.replace(link, child_master=revisions[candidate.aliases[dep]].master_id)
                          for link, dep in zip(links, row_entries[index].depends))
        if item.get("links") is not None:
            raw_links = copy.deepcopy(item["links"])
            for link in raw_links:
                link.pop("link_id", None)
                link["child_master"] = _replace_reference(link.get("child_master"), "@new_master:", master_map)
                alternates = link.get("alternates", [])
                if not isinstance(alternates, Sequence) or isinstance(alternates, (str, bytes)):
                    raise ECRValidationError("alternates 必须为字符串序列")
                link["alternates"] = [_replace_reference(x, "@new_master:", master_map) for x in alternates]
            try:
                links = partlib._checked_links(raw_links)
            except pdm_model.PartInputError as exc:
                raise ECRValidationError(str(exc)) from exc
        revisions[rid] = dataclasses.replace(rev, links=links, attrs=item["attrs"] if item.get("attrs") is not None else rev.attrs,
            state="released", released_at=now, reviewed_by=reviewer, review_ecr_id=doc["ecr_id"])
    candidate = dataclasses.replace(candidate, masters=masters, revisions=revisions, next_master_seq=next_seq)
    if structure.find_dangling_references(candidate):
        raise ECRValidationError("候选包含悬空引用")
    structure._raise_if_cycle(candidate)
    if set(recorded) - set(row_entries):
        raise ECRValidationError("暂存制品缺少代码候选")
    no_files = {"artifacts": {}, "tests": {}}
    path_candidates = [(entry, recorded.get(index, no_files)["artifacts"], recorded.get(index, no_files)["tests"])
                       for index, entry in row_entries.items()]
    _check_recorded_paths(config, path_candidates)
    got = _consistent_bytes(reg, list(finals))
    if got is None:
        raise store_tx.ConflictError("注册表变化")
    cat_raw = got[_key(reg.catalog.path)]
    state_raw = got[_key(reg.state.path)]
    state_changes = []
    for entry in entries:
        cat_raw = _catalog_bytes(cat_raw, entry.raw)
        state_raw = _state_bytes(state_raw, reg.state.rev + 1, add_active=entry.part_id)
    mem = reg
    for item in items:
        if item["kind"] == "state_change":
            pid = item.get("old_part_id")
            status = item["target_state"]
            try:
                pid, status, pref, changes = _plan_state(mem, {"part_id": pid, "new_status": status})
            except InvalidStateTransitionError as exc:
                raise ECRValidationError(str(exc)) from exc
            state_changes.extend(changes)
            state_raw = _state_bytes(state_raw, reg.state.rev + 1, set_status=(pid, status), preferred=pref)
            state_entries = dict(mem.state.entries)
            state_entries[pid] = dataclasses.replace(state_entries[pid], status=status)
            mem = dataclasses.replace(mem, state=dataclasses.replace(mem.state, entries=state_entries, preferred=tuple(pref)))
    state_raw = _state_bytes(state_raw, reg.state.rev + 1)
    active = {pid for pid, row in json.loads(state_raw)["entries"].items() if row["status"] == "active"}
    violations = structure.check_release_closure(candidate, released, active_legacy_part_ids=active)
    if violations:
        raise structure.ReleaseDependencyError(tuple(violations))
    for rid in released:
        rows = structure.expand_structure(candidate, rid)
        conflicts = structure.check_target_dir_conflicts(candidate, rows)
        if conflicts:
            raise structure.TargetDirConflictError(tuple(conflicts))
        conflicts = structure.check_delivery_conflicts(candidate, rows, (*reg.catalog.blocks, *entries))
        if conflicts:
            raise structure.DeliveryConflictError(tuple(conflicts))
        if not revisions[rid].has_code and revisions[rid].links:
            revisions[rid] = dataclasses.replace(revisions[rid], resolved_snapshot=structure.build_resolved_snapshot(candidate, rid))
    _, seq = _probe(config, "ECO")
    eco_id = f"ECO-{seq}"
    eco = _eco_doc(eco_id, doc["ecr_id"], doc["request_type"], [e.part_id for e in entries],
                   state_changes, reg.state.rev, doc["effectivity"], len(reg.catalog.blocks),
                   len(reg.catalog.blocks) + len(entries), reviewer)
    if "effectivity_conditions" in doc:
        eco["effectivity_conditions"] = doc["effectivity_conditions"]
    eco_items = copy.deepcopy(items)
    for index, rid in row_revs.items():
        row = eco_items[index]
        row["rev_id"] = rid
        row["links"] = _jsonable(revisions[rid].links)
        if index in row_entries:
            row["candidate_entry"] = _jsonable(row_entries[index])
    eco.update(schema="eco.v2", items=eco_items, released_rev_ids=released, superseded_masters=master_map,
               propagation_summary=summaries, released_at=now)
    doc.update(status="approved", approved_by=reviewer, eco_id=eco_id, approval_reason=comment,
               propagation_report=summaries)
    batch = [(ecr_path, _sha(ecr_bytes), _dump(doc)), (_seq_path(config, "ECO", seq), None, _dump(eco)),
             (reg.catalog.path, reg.catalog.catalog_sha, cat_raw), (reg.state.path, reg.state.state_sha, state_raw)]
    if model.persisted:
        try:
            model_data = pdm_model.dump_model(candidate)
            pdm_model.parse_model(model_data, model.path)
        except (pdm_model.PartInputError, pdm_model.PartModelLoadError) as exc:
            raise ECRValidationError(str(exc)) from exc
        batch.append((model.path, model.doc_sha, model_data))
    elif registry.is_default_catalog(config):
        guards.append((model.path, model.doc_sha))
    batch.extend((p, _sha(got[_key(p)]), content) for p, content in finals.items())
    _mkdirs_checked(config, path_candidates, [p for p, _, _ in batch])
    store_tx.commit_strict(batch, guards=guards)
    return _eco_record(eco)


def approve_ecr(config: ComplibConfig, eco_or_ecr_id: str, *, approver: str | None = None,
                review_comment: str = "", reason: str | None = None) -> ECORecord:
    ecr_id = eco_or_ecr_id
    reason = review_comment if reason is None else reason
    parts = ecr_id.split("-", 1) if isinstance(ecr_id, str) else []
    if (len(parts) != 2 or parts[0] != "ECR" or not parts[1].isascii()
            or not parts[1].isdecimal() or int(parts[1]) < 1 or str(int(parts[1])) != parts[1]):
        raise ECRStateError(f"ECR 不存在：{ecr_id!r}")
    ecr_path = _seq_path(config, "ECR", int(parts[1]))
    for _ in range(MAX_ROUNDS):
        ecr_bytes = _read_one(ecr_path)
        if ecr_bytes is None:
            raise ECRStateError(f"ECR 不存在：{ecr_id}")
        doc = json.loads(ecr_bytes.decode("utf-8"))
        if doc.get("schema") == "ecr.v2":
            if doc.get("status") not in ("in_review", "pending", "open") or doc.get("eco_id"):
                raise ECRStateError("ECR 状态不允许批准",
                                    required_action="return_ecr" if doc.get("status") == "returned" else None)
            try:
                return _approve_v2(config, ecr_path, ecr_bytes, doc, approver, reason)
            except store_tx.ConflictError:
                continue
        if doc.get("status") == "rejected":
            raise ECRStateError(f"{ecr_id} 已被拒绝")
        if doc.get("status") not in ("pending_review", "pending", "open", "in_review") or doc.get("eco_id"):
            raise ECRStateError(f"{ecr_id} 不是待批准状态（{doc.get('status')}）")
        gates = doc.get("gates", {})
        if doc["request_type"] == "register_block":
            if set(gates) != set(GATE_ORDER) or not all(g["passed"] for g in gates.values()):
                raise ECRStateError(f"{ecr_id} 的登记门槛未全部通过")
        elif gates != {}:
            raise ECRStateError(f"{ecr_id} 状态请求不应有门槛")
        _ecos, next_eco = _probe(config, "ECO")
        is_reg = doc["request_type"] == "register_block"
        if is_reg:
            reg, model = registry.load_part_model(config, require_state=True)
        else:
            reg = registry.load_registry(config, require_state=True)
        assert reg.state is not None
        # Legacy records use the same persisted authorization policy.
        effectivity = doc.get("effectivity")
        if isinstance(effectivity, dict):
            roots = [Path(p) for p in effectivity.get("projects", [])]
            old_pid = (doc.get("target_state_change") or {}).get("part_id")
            if is_reg:
                raw = doc.get("candidate_block") or {}
                old_pid = raw.get("replaces") or (f"{raw['name']}@{raw['version'] - 1}" if raw.get("version", 0) > 1 else None)
            if old_pid:
                doc["affected_projects"] = _where_to_json(assembly.where_used(old_pid, roots))["hits"]
        legacy_evidence = {
            key: doc.get(key) for key in ("candidate_block", "target_state_change", "gates",
                                         "staged_artifacts", "staged_tests", "affected_projects")
        }
        legacy_evidence["impact_paths"] = _impact_paths(doc, model if is_reg else None, reg)
        if doc.get("effectivity_conditions") is not None:
            legacy_evidence["effectivity_conditions"] = doc["effectivity_conditions"]
        digest = canonical_sha256(_dump(legacy_evidence))
        if doc.get("candidate_sha") is not None and doc["candidate_sha"] != digest:
            raise ECRStateError("候选证据变化", required_action="return_ecr")
        doc["candidate_sha"] = digest
        reviewer = _approval_reviewer(doc, model if is_reg else None, reg, approver, reason)
        artifacts = _unb64(doc.get("staged_artifacts", {}))
        tests = _unb64(doc.get("staged_tests", {}))
        plan = None
        if is_reg:
            cand = doc["candidate_block"]
            pid = f"{cand['name']}@{cand['version']}"
            if pid in reg.by_part:
                raise DuplicatePartError(f"零件号已被并发 ECO 登记：{pid}")
            try:
                if approver is not None:
                    approver.encode("utf-8")
                reason.encode("utf-8")
                entry, bad = _parse_candidate(cand)
            except UnicodeEncodeError as exc:
                raise pdm_model.PartInputError("登记批准必须能用 UTF-8 编码") from exc
            if entry is None:
                raise ECRStateError(f"{ecr_id} 的登记条目无效：{bad[0].message}")
            conformance.inspect_base_slots(config.base_slots_path)
            candidate_model = _prepare_issue(reg, model, entry)
            produced: list[str] = [pid]
            chg: list[dict] = []
            path_candidates = [(entry, artifacts, tests)]
            _check_recorded_paths(config, path_candidates)
        else:
            plan = _plan_state(reg, doc["target_state_change"])
            produced, chg = [], plan[3]
            path_candidates = []
        eco_id = f"ECO-{next_eco}"
        eco_path = _seq_path(config, "ECO", next_eco)
        extra = _extra_targets(config, doc["request_type"], doc.get("candidate_block"), artifacts, tests)
        try:
            got = _consistent_bytes(reg, extra)
            if got is None:
                continue
            new_doc = dict(doc)
            new_doc.update(status="approved", approved_by=reviewer, eco_id=eco_id,
                           approval_reason=reason)
            n_cat = len(reg.catalog.blocks)
            eco = _eco_doc(eco_id, doc["ecr_id"], doc["request_type"], produced, chg,
                           reg.state.rev, doc["effectivity"], n_cat, n_cat + len(produced),
                           reviewer)
            if "effectivity_conditions" in doc:
                eco["effectivity_conditions"] = doc["effectivity_conditions"]
            batch = _approve_batch(
                config, reg, got, ecr_path, _sha(ecr_bytes), new_doc, eco_path, eco,
                doc["request_type"], doc.get("candidate_block"), artifacts, tests, plan)
            if is_reg and model.persisted:
                batch.append((model.path, model.doc_sha, pdm_model.dump_model(candidate_model)))
            guards = []
            if is_reg and not any(p == model.path for p, _, _ in batch) and registry.is_default_catalog(config):
                guards.append((model.path, model.doc_sha))
            if not any(p == reg.catalog.path for p, _, _ in batch):
                guards.append((reg.catalog.path, reg.catalog.catalog_sha))
            _mkdirs_checked(config, path_candidates, extra)
            store_tx.commit_strict(batch, guards=guards)
            return _eco_record(eco)
        except store_tx.ConflictError:
            continue
    raise store_tx.ConflictError("审批冲突重试次数用尽")


# ---------------------------------------------------------------------------
# 第3项：批量升级与 CLI
# ---------------------------------------------------------------------------

import argparse
import re
import sys

from complib_mgr.errors import FatalError
from complib_mgr.models import ApplyRecord, ProjectApplyResult


class NotFoundError(ValidationProblemError):
    """eco_id 不存在。"""


_ECO_RE = re.compile(r"ECO-([1-9][0-9]*)")


def _file_shas(project: Path, files: Mapping[Path, bytes | None]) -> dict[str, str]:
    return {p.relative_to(project).as_posix(): canonical_sha256(b)
            for p, b in files.items() if b is not None}


def _prefix_clash(rels: Sequence[str]) -> str | None:
    s = set(rels)
    for r in s:
        parts = r.split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in s:
                return r
    return None


def _result(project: Path, status: str, reason: str | None, before: dict[str, str],
            after: dict[str, str] | None) -> ProjectApplyResult:
    rb = status == "rolled_back"
    return ProjectApplyResult(
        project_dir=str(project), status=status, rolled_back=rb,  # type: ignore[arg-type]
        needs_code_change=rb, reason=reason, before_shas=before, after_shas=after)


def _new_bom(bom: Sequence[str], produced: Sequence[BlockEntry]) -> list[str]:
    out = list(bom)
    for e in produced:
        idx = [i for i, item in enumerate(out)
               if item != e.part_id and (item.rsplit("@", 1)[0] == e.name or item == e.replaces)]
        if not idx:
            continue
        out[idx[0]] = e.part_id
        out = [x for i, x in enumerate(out) if i not in idx[1:]]
        dedup: list[str] = []
        for x in out:
            if x == e.part_id and x in dedup:
                continue
            dedup.append(x)
        out = dedup
    return out


def _multi_upgrade_selection(reg, model, asm, eco):
    """按精确旧号和实装路径选择本单发布的修订。"""
    part_map = {}
    revision_map = {}
    keep_edges = {(branch["path"][1], branch["new_master_chain"][-1])
                  for branch in eco.get("propagation_summary", [])
                  if branch.get("stop_action") == "keep_old"}
    for item in eco["items"]:
        if item["kind"] == "state_change":
            continue
        new = model.revisions[item["rev_id"]]
        old_pid = item.get("old_part_id")
        if old_pid:
            part_map[old_pid] = new.legacy_part_id
            revision_map[model.aliases[old_pid]] = new.rev_id
        elif item.get("old_master_id"):
            for rev in model.revisions.values():
                if (rev.master_id == item["old_master_id"] and rev.state == "released"
                        and not rev.has_code and rev.rev_id != new.rev_id
                        and (rev.released_at or "") <= eco["released_at"]
                        and (rev.master_id != new.master_id or rev.rev < new.rev)):
                    revision_map[rev.rev_id] = new.rev_id

    def mapped(rid):
        return revision_map.get(rid, rid)

    manifest_problem = assembly._project_manifest_problem(asm)
    if manifest_problem:
        raise ECRValidationError(manifest_problem)
    old_roots = asm.manifest.get("assembled_roots")
    if old_roots is None:
        old_closure = rules.resolve_dependency_closure(asm.design_bom, reg)
        if old_closure.unknown or old_closure.conflicts or set(old_closure.parts) != set(asm.manifest["parts"]):
            raise ECRValidationError("旧 MANIFEST 与 depends 闭包不一致")
        bom = [part_map.get(pid, pid) for pid in asm.design_bom]
        rows = tuple(row for pid in bom for row in
                     structure.expand_structure(model, model.aliases[pid]))
        return bom, None, rows
    if old_roots.get("status") != "valid":
        raise ECRValidationError("项目实装根证据无效")
    problems = assembly.verify_assembled_roots(model, reg, asm.manifest, asm.disk_file_shas)
    if problems:
        raise ECRValidationError("；".join(problems))

    root_plans = []
    all_rows = []
    for root in old_roots["roots"]:
        old_id = root["root_rev_id"]
        old_paths = {assembly._snapshot_path(item): item["rev_id"] for item in root["snapshot"]}
        root_id = mapped(old_id)
        rows = []
        pending = [(root_id, None, (), (), (), {}, "")]
        while pending:
            rid, link, path, trail, key, frozen, prefix = pending.pop()
            rev = model.revisions[rid]
            mid = rev.master_id
            previous_parent = old_paths.get(key) if key else old_id
            if rid in eco.get("released_rev_ids", []) and rev.resolved_snapshot:
                frozen, prefix = rev.resolved_snapshot, ""
            row = structure.expand_structure(model, rid, max_depth=0)[0]
            path = (*path, mid)
            trail = (*trail, f"{link.link_id}[{link.position}]={rid}" if link else rid)
            if link:
                row = dataclasses.replace(row, level=len(path)-1, path=path, trail=trail,
                    link_id=link.link_id, position=link.position, optional=link.optional,
                    alternates=link.alternates, required_interface=link.required_interface)
            rows.append(row)
            for child in reversed(rev.links):
                child_key = (*key, (child.link_id, child.position))
                previous = old_paths.get(child_key)
                child_prefix = f"{prefix}/{child.link_id}" if prefix else child.link_id
                pinned = child.attrs.get("legacy_depends")
                selected = model.aliases.get(pinned) if isinstance(pinned, str) else frozen.get(child_prefix)
                if previous is not None:
                    preserve = (previous_parent, model.revisions[previous].master_id) in keep_edges
                    if preserve:
                        if (model.revisions[previous].master_id != child.child_master
                                or (selected is not None and selected != previous)):
                            raise ECRValidationError(f"keep_old 与新链接冲突：{rid}/{child.link_id}")
                        selected = previous
                    elif selected is None:
                        proposed = mapped(previous)
                        if model.revisions[proposed].master_id == child.child_master:
                            selected = proposed
                        elif model.revisions[previous].master_id == child.child_master:
                            selected = previous
                if selected is None:
                    rule = pdm_model.ResolutionRule("as_of", as_of=eco["released_at"])
                    resolved = pdm_model.resolve_link_revision(model, child, rule=rule)
                    if resolved is not None:
                        selected = resolved.rev_id
                if selected is None:
                    if child.optional:
                        continue
                    raise ECRValidationError(f"链接未解析：{rid}/{child.link_id}")
                if model.revisions[selected].master_id != child.child_master:
                    raise ECRValidationError(f"链接与选择修订不一致：{rid}/{child.link_id}")
                pending.append((selected, child, path, trail, child_key, frozen, child_prefix))
        closure = rules.resolve_dependency_closure(assembly._installed_parts(rows), reg)
        if closure.unknown or closure.conflicts:
            raise ECRValidationError(f"交付闭包冲突：{closure.unknown} {closure.conflicts}")
        root_plans.append(dict(root_rev_id=root_id, rows=rows, rule=None,
                               delivered_part_ids=closure.parts))
        all_rows.extend(rows)
    assembled = assembly.make_assembled_roots(model, root_plans)
    for new_root, old_root in zip(assembled["roots"], old_roots["roots"]):
        if (new_root["root_rev_id"] == old_root["root_rev_id"]
                and new_root["snapshot"] == old_root["snapshot"]
                and new_root["delivered_part_ids"] == old_root["delivered_part_ids"]):
            new_root["rule"] = old_root["rule"]
    return list(assembly._installed_parts(all_rows)), assembled, all_rows


def _plan_upgrade(
    reg: RegistrySnapshot, config: ComplibConfig, asm: ProjectAssembly,
    produced: Sequence[BlockEntry],
) -> dict[Path, bytes | None] | ProjectApplyResult:
    root = asm.project_dir
    lib_dir = asm.pkg_lib_dir
    assert lib_dir is not None and reg.state is not None
    contract_path = root / "CONTRACT.json"
    manifest_path = lib_dir / "MANIFEST.json"
    old_files = _project_files(asm)
    before = _file_shas(root, old_files)

    def fail(reason):
        return _result(root, "rolled_back", reason, before, None)

    multi = isinstance(produced, Mapping)
    assembled_roots = None
    if multi:
        try:
            model_reg, model = registry.load_part_model(config)
            if (model_reg.catalog.catalog_sha != reg.catalog.catalog_sha
                    or model_reg.state.state_sha != reg.state.state_sha):
                raise store_tx.ConflictError("升级规划期间主数据变化")
            bom, assembled_roots, rows = _multi_upgrade_selection(reg, model, asm, produced)
            conflicts = structure.check_target_dir_conflicts(model, rows)
            if conflicts:
                raise structure.TargetDirConflictError(tuple(conflicts))
            delivery = structure.check_delivery_conflicts(model, rows, reg.catalog.blocks)
            if delivery:
                raise structure.DeliveryConflictError(tuple(delivery))
        except store_tx.ConflictError:
            raise
        except (ValidationProblemError, KeyError, ValueError) as exc:
            return fail(f"升级前校验失败：{exc}")
    else:
        bom = _new_bom(asm.design_bom, produced)
    if bom == list(asm.design_bom) and (not multi or assembled_roots == asm.manifest.get("assembled_roots")):
        return _result(root, "unchanged", None, before, dict(before))
    closure = rules.resolve_dependency_closure(bom, reg)
    if closure.unknown:
        return fail(f"新闭包含未知依赖：{list(closure.unknown)}")
    if closure.conflicts:
        return fail("新闭包同名多版本冲突：" + "; ".join(
            f"{n}: {list(ids)}" for n, ids in closure.conflicts))
    arts: dict[str, Mapping[str, bytes]] = {}
    new_lib: dict[str, bytes] = {}
    try:
        for pid in closure.parts:
            bf = registry.read_block_files(config, pid, reg)
            arts[pid] = bf.artifact_files
            for cat in reg.by_part[pid].files:
                if is_runtime_artifact_path(cat):
                    continue
                rel = assembly.project_lib_path(cat)
                data = bf.artifact_files[cat]
                if rel in new_lib and new_lib[rel] != data:
                    return fail(f"路径 {rel} 被多个零件以不同字节占用")
                new_lib[rel] = data
        old_added = {pid: p["added_rev"] for pid, p in (asm.manifest or {}).get("parts", {}).items()
                     if isinstance(p, dict) and "added_rev" in p}
        if not multi and asm.manifest is not None and "assembled_roots" in asm.manifest:
            try:
                model_reg, model = registry.load_part_model(config)
            except pdm_model.PartModelLoadError:
                assembled_roots = {"status": "invalidated", "reason": "model_unreadable", "roots": []}
            else:
                assembled_roots = assembly.rebuild_assembled_roots(
                    model, model_reg, asm.manifest["assembled_roots"], bom)
        mdata = assembly.build_manifest_data(
            closure.parts, reg, new_lib, added_rev_map=old_added,
            default_added_rev=reg.state.rev, artifact_files_by_part=arts,
            assembled_roots=assembled_roots)
        if multi and assembled_roots is not None:
            problems = assembly.verify_assembled_roots(model, reg, mdata,
                {rel: _sha(content) for rel, content in new_lib.items()})
            if problems:
                return fail("；".join(problems))
        new_contract = assembly.rewrite_contract_lib(asm.contract_bytes, bom)
    except ValidationProblemError as exc:
        return fail(f"升级前校验失败：{exc}")
    new_manifest = (json.dumps(mdata, ensure_ascii=False, indent=2, sort_keys=True)
                    .encode("utf-8") + b"\n")
    removed = sorted(set(asm.lib_files) - set(new_lib))
    clash = _prefix_clash([*new_lib, *removed])
    if clash is not None:
        return fail(f"升级文件路径前缀冲突：{clash}")

    new_files: dict[Path, bytes | None] = {contract_path: new_contract, manifest_path: new_manifest}
    for rel, d in new_lib.items():
        new_files[lib_dir / rel] = d
    for rel in removed:
        new_files[lib_dir / rel] = None
    return new_files


def _project_files(asm):
    return {
        asm.project_dir / "CONTRACT.json": asm.contract_bytes,
        asm.pkg_lib_dir / "MANIFEST.json": asm.manifest_bytes,
        **{asm.pkg_lib_dir / rel: data for rel, data in asm.lib_files.items()},
    }


def _fingerprint(project, lib_dir, files):
    return archive.compute_project_fingerprint(
        {p.relative_to(lib_dir).as_posix(): _sha(data)
         for p, data in files.items() if data is not None
         and lib_dir in p.parents and p != lib_dir / "MANIFEST.json"},
        files.get(lib_dir / "MANIFEST.json"), files.get(project / "CONTRACT.json"))


def _snapshot_project(project, lib_dir, lock_path, changes, extra_paths=()):
    snap = store_tx.read_consistent(
        [project / "CONTRACT.json", lib_dir / "MANIFEST.json", lock_path, *extra_paths],
        lib_trees=[lib_dir], data_trees=[changes, lock_path.parent])
    files = {p: data for p, data in snap.items()
             if p == project / "CONTRACT.json" or
             (lib_dir in p.parents and not is_runtime_artifact_path(p.relative_to(lib_dir)))}
    return files, snap


def _archive_files(snap, lock_path, *, missing_archive=None):
    return {p: data for p, data in snap.items()
            if lock_path.parent in p.parents and p != missing_archive}


def _recovery_snapshot(asm):
    return {
        "old_files_b64": _b64(asm.lib_files),
        "old_manifest_b64": (base64.b64encode(asm.manifest_bytes).decode()
                             if asm.manifest_bytes is not None else None),
        "old_contract_b64": base64.b64encode(asm.contract_bytes).decode(),
    }


def _frozen_child(directory, relative):
    path = directory / relative
    if Path(relative).is_absolute() or ".." in Path(relative).parts or directory not in path.resolve().parents:
        raise store_tx.ConflictError(f"冻结快照路径越界：{relative}")
    return path


def _restore_snapshot(project, lib_dir, recovery):
    saved = {_frozen_child(lib_dir, rel): data
             for rel, data in _unb64(recovery["old_files_b64"]).items()}
    manifest = recovery["old_manifest_b64"]
    saved[lib_dir / "MANIFEST.json"] = base64.b64decode(manifest) if manifest is not None else None
    saved[project / "CONTRACT.json"] = base64.b64decode(recovery["old_contract_b64"])
    return assembly._assembly_from_snapshot(project, lib_dir, saved)


def _open_apply(config, eco_id, reg, projects, *, check_clock=False, rows=None, history=(), ineffective=()):
    changes = _changes_dir(config)
    lock_path = changes / f"APPLYLOCK-{eco_id}.json"
    for _ in range(MAX_ROUNDS):
        snap = store_tx.read_consistent([lock_path], data_trees=[changes, config.archives_dir])
        lock_bytes = snap[lock_path]
        if lock_bytes is not None:
            ref = json.loads(lock_bytes)["apply_ref"]
            path = changes / ref
            data = snap.get(path)
            if data is None:
                raise store_tx.ConflictError("APPLYLOCK 指向不存在的单据")
            doc = json.loads(data)
            if doc.get("status") in ("pending", "in_progress"):
                if check_clock or any(row.get("instance_id") is not None for row in doc["results"]):
                    archive_files = {p: b for p, b in snap.items() if config.archives_dir in p.parents}
                    now = _now()
                    for row in doc["results"]:
                        if not check_clock and row.get("instance_id") is None:
                            continue
                        if row["status"] not in ("pending", "applying", "written", "tested", "rolling_back"):
                            continue
                        if row.get("archive_id") and snap.get(archive.archive_path(config, row["archive_id"])) is not None:
                            continue
                        _, latest = archive.scan_project_archives(archive_files, Path(row["project_dir"]),
                            instance_id=row.get("instance_id"))
                        archive.check_clock_floor(now, (latest, doc.get("created_at"),
                            row.get("applying_at"), row.get("written_at"), row.get("rolling_back_at")))
                return path, doc, data
            # 旧单或已完成单没有待执行意图。
            store_tx.commit_strict([(lock_path, _sha(lock_bytes), None)],
                                   guards=[(path, _sha(data))])
            continue
        prefix = f"APPLY-{eco_id}-"
        seq = max((int(p.stem[len(prefix):]) for p in snap
                   if p.parent == changes and p.name.startswith(prefix)
                   and p.suffix == ".json" and p.stem[len(prefix):].isdigit()), default=0) + 1
        apply_id = f"{prefix}{seq}"
        path = changes / f"{apply_id}.json"
        created = _now()
        if rows is not None:
            archive_files = {p: b for p, b in snap.items() if config.archives_dir in p.parents}
            for row in rows:
                if row["status"] == "pending" and row.get("instance_id") is not None:
                    _, latest = archive.scan_project_archives(
                        archive_files, Path(row["project_dir"]), instance_id=row["instance_id"])
                    archive.check_clock_floor(created, (latest,))
        if check_clock:
            archive_files = {p: b for p, b in snap.items() if config.archives_dir in p.parents}
            for project in projects:
                try:
                    _, latest = archive.scan_project_archives(archive_files, project)
                except archive.ArchiveFormatError:
                    # 归档损坏仍由 pending 阶段报告并保留待恢复单据。
                    break
                archive.check_clock_floor(created, (latest,))
        doc = dict(schema=2, apply_id=apply_id, eco_id=eco_id, seq=seq,
                   state_rev=reg.state.rev, status="pending", created_at=created,
                   finished_at=None, applied_at=created,
                   results=[dict(project_dir=str(p), applied=False, rolled_back=False,
                                 needs_code_change=False, reason="pending", status="pending",
                                 instance_id=None, before_shas={}, after_shas=None)
                            for p in projects] if rows is None else rows)
        if history or ineffective:
            doc.update(not_effective=list(ineffective),
                       not_effective_history=[*history, *ineffective])
        data = _dump(doc)
        try:
            store_tx.commit_strict([
                (path, None, data),
                (lock_path, None, _dump(dict(eco_id=eco_id, apply_ref=path.name,
                                             created_at=created)))])
        except store_tx.ConflictError:
            continue
        return path, doc, data
    raise store_tx.ConflictError("APPLY 序号冲突重试次数用尽")


def _save_apply(path, data, doc, batch=(), guards=()):
    new_data = _dump(doc)
    store_tx.commit_strict([*batch, (path, _sha(data), new_data)], guards=guards)
    return new_data


def _may_acquire(lock_data, lock_path, doc, snap, changes, fingerprint):
    status = archive.lock_status(lock_data, lock_path)
    if status == "free":
        return True
    if status == "needs_manual":
        return False
    lock = json.loads(lock_data)
    if lock.get("owner") == doc["apply_id"]:
        return True
    match = re.fullmatch(r"APPLY-(ECO-[0-9]+)-[0-9]+", lock.get("owner", ""))
    return bool(match and lock.get("old_fingerprint") == fingerprint
                and snap.get(changes / f"APPLYLOCK-{match.group(1)}.json") is None
                and snap.get(changes / f"{lock['owner']}.json") is None
                and snap.get(changes / (lock.get("intent_ref") or f"{lock['owner']}.json")) is None)


def _pending_project(config, reg, produced, path, doc, row, data, *, roots=None):
    project = Path(row.get("deploy_dir", row["project_dir"]))
    parent = Path(row["project_dir"])
    instance_id = row.get("instance_id")
    lock_path = archive.lock_file_path(config, parent, instance_id=instance_id)
    claim_guards = {}
    try:
        lib_dir = assembly._locate_package(project)
        files, snap = _snapshot_project(project, lib_dir, lock_path, path.parent)
        if instance_id is not None:
            owner_paths = {parent / "CONTRACT.json"}
            def discover(owner, _instance):
                owner_paths.add(owner / "CONTRACT.json")
                return True
            archive.check_dir_claim(assembly._dirlock_files(_archive_files(snap, lock_path)),
                                    project, parent, instance_id, owner_released=discover)
            files, snap = _snapshot_project(project, lib_dir, lock_path, path.parent,
                                            sorted(owner_paths))
            _, claim_guards = assembly._instance_claim_guards(
                config, parent, project, instance_id, _archive_files(snap, lock_path), snap)
            claim_guards[parent / "CONTRACT.json"] = _sha(snap[parent / "CONTRACT.json"])
        asm = assembly._assembly_from_snapshot(project, lib_dir, files)
    except archive.DirectoryOwnershipError as exc:
        row.update(status="failed", reason=f"DirectoryOwnershipError: {exc}")
        return _save_apply(path, data, doc)
    except assembly.ProjectLoadError as exc:
        row.update(status="failed", reason=f"项目无法装配：{exc}")
        return _save_apply(path, data, doc)
    if asm.manifest_bytes is None:
        row.update(status="failed", reason="manifest_missing: MANIFEST.json 缺失")
        return _save_apply(path, data, doc)
    if asm.manifest_error:
        row.update(status="failed", reason=f"manifest_corrupt: {asm.manifest_error}")
        return _save_apply(path, data, doc)
    plan = _plan_upgrade(reg, config, asm, produced)
    if isinstance(plan, ProjectApplyResult):
        row.update(status="skipped" if plan.status == "unchanged" else "rolled_back",
                   rolled_back=plan.rolled_back, needs_code_change=plan.needs_code_change,
                   reason=plan.reason, before_shas=plan.before_shas, after_shas=plan.after_shas)
        return _save_apply(path, data, doc)
    old_fingerprint = _fingerprint(project, lib_dir, files)
    lock_data = snap[lock_path]
    seq_floor = archive.archive_seq_floor(
        lock_data, lock_path, _archive_files(snap, lock_path), parent, instance_id=instance_id)
    if not _may_acquire(lock_data, lock_path, doc, snap, path.parent, old_fingerprint):
        row.update(status="failed", reason="project_busy")
        return _save_apply(path, data, doc, guards=[(lock_path, _sha(lock_data))])
    # ③ 取令牌、写 DIRLOCK 之前再校验授权根。
    _check_roots(row, roots)
    now = _now()
    if isinstance(produced, Mapping) or instance_id is not None:
        _, latest = archive.scan_project_archives(_archive_files(snap, lock_path), parent, instance_id=instance_id)
        archive.check_clock_floor(now, (latest, doc.get("created_at")))
    try:
        config.archives_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise store_tx.StoreIOError(f"无法创建归档目录：{exc}") from exc
    row.update(status="applying", applying_at=now, old_fingerprint=old_fingerprint,
               target_fingerprint=_fingerprint(project, lib_dir, plan),
               old_manifest_sha=_sha(asm.manifest_bytes),
               target_manifest_sha=_sha(plan[lib_dir / "MANIFEST.json"]),
               archive_id=archive.make_archive_id(archive._archive_base_id("apply", doc["apply_id"], parent), instance_id),
               lock_ref=lock_path.name, recovery_snapshot=_recovery_snapshot(asm),
               before_shas=_file_shas(project, files))
    row["recovery_snapshot"]["target_files"] = {
        p.relative_to(project).as_posix(): (
            base64.b64encode(content).decode("ascii") if content is not None else None)
        for p, content in plan.items()}
    if isinstance(produced, Mapping):
        target_manifest = json.loads(plan[lib_dir / "MANIFEST.json"])
        old_parts = set(asm.manifest["parts"])
        new_parts = set(target_manifest["parts"])
        mapping = {}
        for item in produced["items"]:
            old_pid = item.get("old_part_id")
            entry = item.get("candidate_entry") or {}
            new_pid = entry.get("part_id")
            if old_pid in old_parts and new_pid in new_parts:
                mapping[old_pid] = new_pid
        row["recovery_snapshot"]["upgrade_target"] = {
            "part_mapping": mapping, "retained_old_parts": sorted(old_parts & new_parts),
            "assembled_roots": target_manifest.get("assembled_roots")}
    doc["status"] = "in_progress"
    record = archive.build_lock_record(project_dir=parent, owner=doc["apply_id"],
                                      acquired_at=now, intent_ref=path.name,
                                      old_fingerprint=old_fingerprint, state="held",
                                      archive_seq=seq_floor, instance_id=instance_id)
    guards = [(p, _sha(b)) for p, b in files.items()]
    # 新目标路径也须仍不存在。
    guards.extend((p, None) for p in plan if p not in files)
    if lock_data is not None and archive.lock_status(lock_data, lock_path) == "held":
        previous = json.loads(lock_data)
        match = re.fullmatch(r"APPLY-(ECO-[0-9]+)-[0-9]+", previous["owner"])
        if match and previous["owner"] != doc["apply_id"]:
            refs = {path.parent / f"APPLYLOCK-{match.group(1)}.json",
                    path.parent / f"{previous['owner']}.json",
                    path.parent / (previous.get("intent_ref") or f"{previous['owner']}.json")}
            guards.extend((p, None) for p in refs)
    batch = [(lock_path, _sha(lock_data), archive.dump_lock(record))]
    if instance_id is not None:
        claim_path = archive.dir_lock_path(config, project)
        index_path = config.archives_dir / "DIRLOCK-INDEX.json"
        index_raw = snap.get(index_path)
        index_seq = archive._json_object(index_raw, index_path).get("seq") if index_raw is not None else 0
        if type(index_seq) is not int or index_seq < 0:
            raise archive.ArchiveFormatError(f"{index_path}：seq 须为非负整数")
        claim_record = archive.build_dirlock_record(
            deploy_dir=project, project_dir=parent, instance_id=instance_id, acquired_at=now)
        batch.extend([
            (claim_path, _sha(snap.get(claim_path)), archive.dump_archive(claim_record)),
            (index_path, _sha(index_raw), archive.dump_archive({"seq": index_seq + 1})),
        ])
        guards.extend(claim_guards.items())
    written = {p for p, _, _ in batch}
    guards = [(p, sha) for p, sha in dict(guards).items() if p not in written]
    return _save_apply(path, data, doc, batch, guards)


def _apply_instances(project, contract):
    """展开 APPLY 声明，允许不可用的部署目录留待各目标读取阶段报错。"""
    batch = assembly._release_batch(contract.get("release_batch"))
    try:
        return assembly._parse_instances(project, contract, batch)
    except assembly.ProjectLoadError:
        # 仅放宽部署目录存在性；其余声明约束仍由装配解析器及下列检查保证。
        raw = contract.get("instances")
        if not isinstance(raw, list):
            raise
        root = project.resolve(strict=True)
        available = []
        unavailable = {}
        protected = assembly._root_delivery_dirs(root)
        for item in raw:
            if not isinstance(item, dict):
                raise
            deploy = item.get("deploy_dir")
            if not isinstance(deploy, str) or not deploy:
                raise
            try:
                deploy.encode("utf-8")
                directory = (root / deploy).resolve()
                instance_id = archive.validate_instance_id(item.get("instance_id"))
            except (archive.ArchiveInputError, OSError, ValueError, RuntimeError) as exc:
                raise assembly.ProjectLoadError(f"实例声明非法：{exc}") from exc
            if directory.is_dir():
                available.append(item)
                continue
            if (instance_id is None or instance_id in unavailable
                    or root not in directory.parents
                    or any(assembly._overlapping_dirs(directory, path) for path in protected)):
                raise
            unavailable[instance_id] = assembly.ProjectInstance(
                root, instance_id, directory,
                assembly._release_batch(item.get("release_batch", batch)))
        if not unavailable:
            raise
        instances = {item.instance_id: item for item in assembly._parse_instances(
            project, dict(contract, instances=available), batch)}
        for instance_id, item in unavailable.items():
            if instance_id in instances or any(
                    assembly._overlapping_dirs(item.deploy_dir, other.deploy_dir)
                    for other in instances.values()):
                raise
            instances[instance_id] = item
        return tuple(instances[item["instance_id"]] for item in raw)


def _apply_declaration_fingerprint(project, contract=None):
    """与装配使用相同的规范化指纹，包含暂不可用的实例目录。"""
    if contract is None:
        try:
            return assembly.declaration_fingerprint(project)
        except assembly.ProjectLoadError:
            contract = assembly._read_declaration(project)
    instances = _apply_instances(project, contract)
    return canonical_sha256({
        "release_batch": assembly._release_batch(contract.get("release_batch")),
        "instances": [
            {"instance_id": item.instance_id, "deploy_dir": str(item.deploy_dir),
             "release_batch": item.release_batch}
            for item in sorted(instances, key=lambda item: item.instance_id)
        ],
    })


def _applying_project(config, reg, produced, path, doc, row, data, *, fresh=False):
    project = Path(row.get("deploy_dir", row["project_dir"]))
    lock_path = _frozen_lock_path(config, row)
    lib_dir = assembly._locate_package(project)
    files, snap = _snapshot_project(project, lib_dir, lock_path, path.parent)
    lock_data = snap[lock_path]
    if archive.lock_status(lock_data, lock_path) != "held" or json.loads(lock_data)["owner"] != doc["apply_id"]:
        raise store_tx.ConflictError("项目令牌已变更")
    guards = [(lock_path, _sha(lock_data))]
    claim = _recovery_guard(config, row, require_claim=False)
    if claim is not None:
        guards.append(claim)
    contract = None
    if fresh and row.get("instance_id") is not None:
        parent = Path(row["project_dir"])
        contract = parent / "CONTRACT.json"
        parent_bytes = _read_one(contract)
        try:
            matches = _apply_declaration_fingerprint(parent) == row["declaration_fingerprint"]
            if parent_bytes is not None:
                parsed, _ = assembly._parse_contract(parent_bytes, require_lib=False)
                matches = matches and _apply_declaration_fingerprint(parent, parsed) == row["declaration_fingerprint"]
                instances = _apply_instances(parent, parsed)
                matches = matches and any(
                    item.instance_id == row["instance_id"] and item.deploy_dir == project
                    and item.release_batch == row["release_batch"] for item in instances)
            else:
                matches = False
        except assembly.ProjectLoadError:
            matches = False
        if not matches:
            lock = json.loads(lock_data)
            lock["state"] = "released"
            row.update(status="failed", reason="实例声明指纹已改变", recovery_snapshot=None)
            return _save_apply(path, data, doc,
                               [(lock_path, _sha(lock_data), archive.dump_lock(lock))])
        guards.append((contract, _sha(parent_bytes)))
    cur = _fingerprint(project, lib_dir, files)
    if cur not in (row["old_fingerprint"], row["target_fingerprint"]):
        lock = json.loads(lock_data)
        record = dict(lock, state="needs_manual", archive_seq=archive.archive_seq_floor(
            lock_data, lock_path, _archive_files(snap, lock_path),
            Path(lock["project_dir"]), instance_id=lock.get("instance_id")))
        store_tx.commit_strict([(lock_path, _sha(lock_data), archive.dump_lock(record))],
                               guards=[(path, _sha(data)), *[(p, _sha(b)) for p, b in files.items()]])
        raise store_tx.ConflictError("项目指纹既非旧状态也非目标状态")
    recovery = row["recovery_snapshot"]
    if "target_files" in recovery:
        plan = {_frozen_child(project, rel): base64.b64decode(content) if content is not None else None
                for rel, content in recovery["target_files"].items()}
    else:
        # 兼容此前已持久化的旧格式 APPLY。
        asm = _restore_snapshot(project, lib_dir, recovery)
        plan = _plan_upgrade(reg, config, asm, produced)
    if (isinstance(plan, ProjectApplyResult)
            or _sha(plan[lib_dir / "MANIFEST.json"]) != row["target_manifest_sha"]
            or _fingerprint(project, lib_dir, plan) != row["target_fingerprint"]):
        raise store_tx.ConflictError("重规划目标与已记录目标不一致")
    row.update(status="written", written_at=_now(), after_shas=_file_shas(project, plan))
    if cur == row["old_fingerprint"]:
        batch = [(p, _sha(files.get(p)), b) for p, b in plan.items()]
        try:
            return _save_apply(path, data, doc, batch, guards)
        except store_tx.ConflictError:
            if contract is None or _read_one(contract) == parent_bytes:
                raise
            # The declaration changed between the fingerprint check and strict commit.
            row.pop("written_at", None)
            row.update(status="failed", reason="实例声明指纹已改变",
                       recovery_snapshot=None, after_shas=None)
            lock = json.loads(lock_data)
            lock["state"] = "released"
            return _save_apply(path, data, doc,
                               [(lock_path, _sha(lock_data), archive.dump_lock(lock))])
    return _save_apply(path, data, doc, guards=[*guards, *[(p, _sha(b)) for p, b in files.items()]])


def _test_written_project(path, doc, row, data):
    reason = None
    try:
        rep = runner.run_project_tests(Path(row.get("deploy_dir", row["project_dir"])))
        if rep.failed or rep.errors or rep.returncode not in (0, 5):
            reason = (f"项目测试失败：passed={rep.passed} failed={rep.failed} "
                      f"errors={rep.errors} returncode={rep.returncode}")
    except runner.RunnerExecutionError as exc:
        reason = f"项目测试执行异常：{exc}"
    if reason is None:
        row.update(status="tested", reason=None)
    else:
        row.update(status="rolling_back", reason=reason, rolling_back_at=_now())
    return _save_apply(path, data, doc)


def _terminal_snapshot(config, path, doc, row, data):
    project = Path(row.get("deploy_dir", row["project_dir"]))
    lib_dir = assembly._locate_package(project)
    lock_path = _frozen_lock_path(config, row)
    arc_path = archive.archive_path(config, row["archive_id"])
    reg = registry.load_registry(config, require_state=True)
    master_paths = [reg.catalog.path, reg.state.path]
    if registry.is_default_catalog(config):
        master_paths.append(pdm_model.model_path(config))
    snap = store_tx.read_consistent(
        [*master_paths, path, lock_path, arc_path,
         project / "CONTRACT.json", lib_dir / "MANIFEST.json"],
        lib_trees=[lib_dir], data_trees=[config.archives_dir])
    if (snap[path] != data or _sha(snap[reg.catalog.path]) != reg.catalog.catalog_sha
            or _sha(snap[reg.state.path]) != reg.state.state_sha):
        raise store_tx.ConflictError("APPLY 或主数据已变更")
    lock_data = snap[lock_path]
    archive.lock_archive_seq(lock_data, lock_path)
    if (archive.lock_status(lock_data, lock_path) != "held"
            or json.loads(lock_data)["owner"] != doc["apply_id"]):
        raise store_tx.ConflictError("项目令牌已变更")
    files = {p: b for p, b in snap.items() if p == project / "CONTRACT.json"
             or (lib_dir in p.parents and not is_runtime_artifact_path(p.relative_to(lib_dir)))}
    guards = [(p, _sha(snap[p])) for p in master_paths]
    claim = _recovery_guard(config, row, require_claim=False)
    if claim is not None:
        guards.append(claim)
    return project, lib_dir, lock_path, arc_path, reg, snap, files, guards


def _commit_terminal(config, path, doc, row, data, snapshot, asm, outcome, restored=()):
    project, lib_dir, lock_path, arc_path, reg, snap, files, guards = snapshot
    _, instance_id = archive.split_archive_id(row["archive_id"])
    identity_project = Path(row["project_dir"]) if instance_id is not None else project
    model = None
    roots_trusted = False
    roots = (asm.manifest or {}).get("assembled_roots")
    if isinstance(roots, Mapping) and roots.get("status") == "valid":
        try:
            model_reg, model = registry.load_part_model(config)
        except pdm_model.PartModelLoadError:
            pass
        else:
            if (model_reg.catalog.catalog_sha != reg.catalog.catalog_sha
                    or model_reg.state.state_sha != reg.state.state_sha):
                raise store_tx.ConflictError("归档验真时主数据已变更")
            roots_trusted = not assembly.verify_assembled_roots(
                model, reg, asm.manifest, asm.disk_file_shas)
    batch = list(restored)
    existing = snap[arc_path]
    if existing is None:
        archive_files = _archive_files(snap, lock_path, missing_archive=arc_path)
        now = _now()
        seq = archive.next_project_seq(
            snap[lock_path], lock_path, archive_files, identity_project, instance_id=instance_id)
        _, latest = archive.scan_project_archives(archive_files, identity_project, instance_id=instance_id)
        archive.check_clock_floor(now, (
            latest, row.get("applying_at"), row.get("written_at"), row.get("rolling_back_at")))
        record = archive.build_archive_record(
            archive_id=row["archive_id"], source_type="apply", source_id=doc["apply_id"],
            source_order=doc["seq"], recorded_at=now, effective_from=now,
            outcome=outcome, project_dir=identity_project, asm=asm, reg=reg, model=model,
            roots_trusted=roots_trusted, project_seq=seq, instance_id=instance_id,
            deploy_dir=project if instance_id is not None else None)
        arc_data = archive.dump_archive(record)
        batch.append((arc_path, None, arc_data))
    else:
        expected = dict(archive_id=row["archive_id"], source_type="apply",
                        source_id=doc["apply_id"], project_dir=str(identity_project.resolve()),
                        manifest_sha=_sha(asm.manifest_bytes), outcome=outcome)
        if instance_id is not None:
            expected.update(instance_id=instance_id, deploy_dir=str(project.resolve()))
        try:
            record = archive.parse_archive(existing, arc_path)
        except archive.ArchiveFormatError as exc:
            try:
                obj = json.loads(existing)
            except (UnicodeDecodeError, ValueError):
                raise exc from None
            if isinstance(obj, dict) and any(
                key in obj and obj[key] != value for key, value in expected.items()
            ):
                raise archive.ArchiveIntegrityError(f"归档来源不符：{arc_path}") from exc
            raise
        if any(record.get(key) != value for key, value in expected.items()):
            raise archive.ArchiveIntegrityError(f"归档来源不符：{arc_path}")
        seq = max(archive.archive_seq_floor(
            snap[lock_path], lock_path, _archive_files(snap, lock_path), identity_project, instance_id=instance_id),
            record.get("project_seq", 0))
        arc_data = existing
        now = record["recorded_at"]
        guards.append((arc_path, _sha(existing)))
    rolled_back = outcome == "rolled_back"
    row.update(status=outcome, applied=not rolled_back, rolled_back=rolled_back,
               needs_code_change=rolled_back, applied_at=now, archive_sha=_sha(arc_data),
               recovery_snapshot=None)
    if rolled_back:
        row["after_shas"] = None
    lock = json.loads(snap[lock_path])
    released = archive.build_lock_record(
        project_dir=identity_project, owner=doc["apply_id"], acquired_at=lock["acquired_at"],
        intent_ref=path.name, old_fingerprint=row["old_fingerprint"], state="released",
        archive_seq=seq, instance_id=instance_id)
    batch.append((lock_path, _sha(snap[lock_path]), archive.dump_lock(released)))
    written = {p for p, _, _ in batch}
    guards.extend((p, _sha(b)) for p, b in files.items() if p not in written)
    return _save_apply(path, data, doc, batch, guards)


def _finish_tested_project(config, path, doc, row, data):
    snapshot = _terminal_snapshot(config, path, doc, row, data)
    project, lib_dir, _, _, _, _, files, _ = snapshot
    if (_file_shas(project, files) != row["after_shas"]
            or _fingerprint(project, lib_dir, files) != row["target_fingerprint"]):
        raise store_tx.ConflictError("测试后项目与冻结目标不一致")
    asm = assembly.load_project_assembly(project)
    if _project_files(asm) != files:
        raise store_tx.ConflictError("归档前项目已变更")
    return _commit_terminal(config, path, doc, row, data, snapshot, asm, "applied")


def _rollback_project(config, path, doc, row, data):
    snapshot = _terminal_snapshot(config, path, doc, row, data)
    project, lib_dir, _, _, _, _, files, _ = snapshot
    asm = _restore_snapshot(project, lib_dir, row["recovery_snapshot"])
    old = _project_files(asm)
    if _fingerprint(project, lib_dir, old) != row["old_fingerprint"]:
        raise store_tx.ConflictError("恢复快照与旧项目指纹不符")
    batch = []
    if _fingerprint(project, lib_dir, files) != row["old_fingerprint"]:
        batch = [(p, _sha(files.get(p)), old.get(p))
                 for p in sorted(set(files) | set(old))]
    return _commit_terminal(config, path, doc, row, data, snapshot, asm, "rolled_back", batch)


def _frozen_lock_path(config, row):
    identity = archive.lock_file_path(config, Path(row["project_dir"]),
                                      instance_id=row.get("instance_id"))
    deploy_lock = archive.lock_path(config, Path(row.get("deploy_dir", row["project_dir"])))
    if row.get("lock_ref") == deploy_lock.name:
        return deploy_lock
    return identity


def _manual_recovery(config, path, doc, row, data, reason):
    lock_path = _frozen_lock_path(config, row)
    old = _read_one(lock_path)
    batch = []
    if old is not None:
        lock = json.loads(old)
        if lock.get("owner") == doc["apply_id"] or lock.get("intent_ref") == path.name:
            lock["state"] = "needs_manual"
            batch.append((lock_path, _sha(old), archive.dump_lock(lock)))
    row.update(status="failed", applied=False, rolled_back=False,
               needs_code_change=False, reason=reason)
    return _save_apply(path, data, doc, batch)


def _recovery_guard(config, row, *, require_claim=True):
    project = Path(row["project_dir"])
    deploy = Path(row.get("deploy_dir", row["project_dir"]))
    if not deploy.is_dir() or deploy.resolve() != deploy:
        raise assembly.ProjectLoadError(f"冻结目录丢失或变更：{deploy}")
    claim = archive.dir_lock_path(config, deploy)
    raw = _read_one(claim)
    if raw is None and (row.get("instance_id") is None or
                        (not require_claim and row.get("lock_ref") == archive.lock_path(config, deploy).name)):
        return None
    try:
        owner = archive._json_object(raw, claim) if raw else {}
    except archive.ArchiveFormatError as exc:
        raise archive.DirectoryOwnershipError(f"冻结目录归属记录无法核对：{claim}") from exc
    if (owner.get("project_dir"), owner.get("instance_id"), owner.get("deploy_dir")) != (
            str(project.resolve()), row.get("instance_id"), str(deploy)):
        raise archive.DirectoryOwnershipError(f"冻结目录归属不符：{deploy}")
    return claim, _sha(raw)


OUT_OF_AUTHORIZED_ROOTS = "out_of_authorized_roots"


class _OutOfRoots(Exception):
    """目标越出授权根：内部信号，只在 apply_eco 内转换为单目标失败，不对外抛出。"""


def _in_roots(path, roots) -> bool:
    """path 解析（含符号链接）后是否位于任一授权根（同样解析）之下。"""
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    for root in roots:
        try:
            resolved.relative_to(Path(root).resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        return True
    return False


def _row_outside(row, roots):
    """返回目标行中第一个越出授权根的目录；未传授权根或全在根内时返回 None。"""
    if roots is None:
        return None
    for key in ("project_dir", "deploy_dir"):
        value = row.get(key)
        if value is not None and not _in_roots(value, roots):
            return str(value)
    return None


def _check_roots(row, roots):
    outside = _row_outside(row, roots)
    if outside is not None:
        raise _OutOfRoots(outside)


def _out_of_roots_row(project, instance_id, release_batch, deploy_dir=None):
    row = dict(project_dir=str(project), instance_id=instance_id,
               release_batch=release_batch, effectivity_status="effective",
               not_effective_reasons=[], status="failed",
               reason=f"{OUT_OF_AUTHORIZED_ROOTS}: {deploy_dir or project}",
               applied=False, rolled_back=False, needs_code_change=False,
               before_shas={}, after_shas=None)
    if deploy_dir is not None:
        row["deploy_dir"] = str(deploy_dir)
    return row


def _lock_targets(snapshot, archives_dir, project_dir, instance_id):
    """令牌涉及的目录：项目目录；实例令牌另加同一快照里 DIRLOCK 记录的部署目录。"""
    targets = [project_dir]
    if instance_id is None:
        return targets
    try:
        owner = Path(project_dir).resolve()
    except (OSError, RuntimeError, ValueError):
        return targets
    for file, raw in snapshot.items():
        if (file.parent != archives_dir or not file.name.startswith("DIRLOCK-")
                or file.name == "DIRLOCK-INDEX.json" or not raw):
            continue
        try:
            record = json.loads(raw)
            if (isinstance(record, dict) and record.get("instance_id") == instance_id
                    and isinstance(record.get("deploy_dir"), str)
                    and Path(record["project_dir"]).resolve() == owner):
                targets.append(record["deploy_dir"])
        except (UnicodeDecodeError, ValueError, KeyError, TypeError, OSError, RuntimeError):
            continue
    return targets


def _fail_out_of_roots(path, data, doc, row, outside):
    # 只更新 APPLY 单；不碰令牌、DIRLOCK、归档与目标目录。
    row.update(status="failed", applied=False, rolled_back=False, needs_code_change=False,
               reason=f"{OUT_OF_AUTHORIZED_ROOTS}: {outside}")
    return _save_apply(path, data, doc)


def _advance_apply(config, reg, produced, path, doc, data, statuses, *, multi, produced_ids, missing_produced, safe_recovery=False, roots=None):
    for index, row in enumerate(doc["results"]):
        if row["status"] not in statuses:
            continue
        # ① 冻结在途目标 / ② 展开后的目标：越界即单目标失败，不恢复、不写。
        outside = _row_outside(row, roots)
        if outside is not None:
            data = _fail_out_of_roots(path, data, doc, row, outside)
            continue
        if row["status"] != "pending":
            try:
                claim = _recovery_guard(config, row)
                lock_path = _frozen_lock_path(config, row)
                raw_lock = _read_one(lock_path)
                if raw_lock:
                    lock = archive._json_object(raw_lock, lock_path)
                    if (lock.get("state") in ("applying", "rolling_back")
                            and lock.get("owner") == doc["apply_id"]
                            and lock.get("intent_ref") == path.name):
                        lock["state"] = "held"
                        store_tx.commit_strict(
                            [(lock_path, _sha(raw_lock), archive.dump_lock(lock))],
                            guards=[(path, _sha(data)), *([claim] if claim else [])])
            except (assembly.ProjectLoadError, archive.DirectoryOwnershipError) as exc:
                data = _manual_recovery(config, path, doc, row, data, str(exc))
                continue
        recovering = row["status"] != "pending"
        try:
            if row["status"] == "pending":
                if (not multi and not produced_ids) or missing_produced:
                    row.update(status="skipped" if not produced_ids else "failed",
                               reason=None if not produced_ids else "ECO 产出零件不在 CATALOG")
                    data = _save_apply(path, data, doc)
                else:
                    for attempt in range(MAX_ROUNDS):
                        try:
                            # 不传授权根时调用形式与改前一致。
                            data = _pending_project(config, reg, produced, path, doc, row, data,
                                                    **({} if roots is None else {"roots": roots}))
                        except store_tx.ConflictError:
                            if row.get("instance_id") is None or attempt == MAX_ROUNDS - 1:
                                raise
                            previous = json.loads(data)
                            row.clear()
                            row.update(previous["results"][index])
                            doc["status"] = previous["status"]
                        else:
                            break
            if row["status"] == "applying":
                _check_roots(row, roots)  # ③ 写目录前再校验
                data = _applying_project(config, reg, produced, path, doc, row, data, fresh=not recovering)
            if row["status"] == "written":
                _check_roots(row, roots)  # 在目标目录内跑测试前再校验
                data = _test_written_project(path, doc, row, data)
            if row["status"] in ("tested", "rolling_back"):
                _check_roots(row, roots)  # ③ 归档/还原前再校验
                for attempt in range(8):
                    try:
                        if row["status"] == "tested":
                            data = _finish_tested_project(config, path, doc, row, data)
                        else:
                            data = _rollback_project(config, path, doc, row, data)
                    except store_tx.ConflictError:
                        if attempt == 7:
                            raise
                        # 提交冲突前内存结果可能已被置为终态；从原单据恢复中间态。
                        row.clear()
                        row.update(json.loads(data)["results"][index])
                    else:
                        break
        except _OutOfRoots as exc:
            # 越界发生在提交之前：从已持久的单据恢复该行，再记单目标失败。
            persisted = json.loads(data)
            row.clear()
            row.update(persisted["results"][index])
            doc["status"] = persisted["status"]
            data = _fail_out_of_roots(path, data, doc, row, str(exc))
        except (store_tx.ConflictError, assembly.ProjectLoadError, archive.DirectoryOwnershipError,
                KeyError, ValueError) as exc:
            if not recovering or not (safe_recovery or row.get("instance_id") is not None):
                raise
            # Failed writes may have changed the in-memory row before commit.
            row.clear()
            row.update(json.loads(data)["results"][index])
            data = _manual_recovery(config, path, doc, row, data, str(exc))
    return data


def apply_eco(config: ComplibConfig, eco_id: str, *,
              authorized_roots: Sequence[Path] | None = None) -> ApplyRecord:
    """authorized_roots=None 时行为不变；传入后逐目标校验授权根，越界目标记单目标失败、零写入。"""
    if authorized_roots is None:
        roots = None
    else:
        if isinstance(authorized_roots, (str, bytes, os.PathLike)):
            raise TypeError("authorized_roots 须为路径序列")
        roots = tuple(Path(root) for root in authorized_roots)
    m = _ECO_RE.fullmatch(eco_id) if isinstance(eco_id, str) else None
    if m is None:
        raise NotFoundError(f"ECO 不存在：{eco_id!r}")
    reg = registry.load_registry(config, require_state=True)
    data = _read_one(_seq_path(config, "ECO", int(m.group(1))))
    if data is None:
        raise NotFoundError(f"ECO 不存在：{eco_id}")
    try:
        eco = json.loads(data.decode("utf-8"))
        eff = eco["effectivity"]
        produced_ids = list(eco["produced_part_ids"])
    except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise NotFoundError(f"ECO 记录损坏：{eco_id}：{exc}") from exc
    assert reg.state is not None
    produced = [reg.by_part[x] for x in produced_ids if x in reg.by_part]
    multi = eco.get("schema") == "eco.v2" and any(
        item["kind"] != "state_change" for item in eco.get("items", []))
    missing_produced = len(produced) != len(produced_ids)
    if multi:
        produced = eco
    conditions = eco.get("effectivity_conditions")
    changes = _changes_dir(config)
    apply_lock = changes / f"APPLYLOCK-{eco_id}.json"
    snapshot = store_tx.read_consistent([apply_lock], data_trees=[changes, config.archives_dir])
    previous = []
    for file, raw in snapshot.items():
        if file.parent == changes and file.name.startswith(f"APPLY-{eco_id}-") and raw:
            record = json.loads(raw)
            if record.get("eco_id") == eco_id:
                previous.append(record)
    previous.sort(key=lambda record: record["seq"])
    history = previous[-1].get("not_effective_history", []) if previous else []
    terminal = {}
    for record in previous:
        for row in record["results"]:
            if row["status"] in ("applied", "upgraded", "rolled_back") and (
                    conditions is not None or row.get("instance_id") is not None):
                terminal[(row["project_dir"], row.get("instance_id"))] = row
            elif row["status"] == "failed" and row.get("instance_id") is not None:
                # 冻结恢复失败且令牌等待人工处理，不得重新尝试取令牌。
                lock_path = _frozen_lock_path(config, row)
                raw_lock = snapshot.get(lock_path)
                if raw_lock and archive.lock_status(raw_lock, lock_path) == "needs_manual":
                    lock = json.loads(raw_lock)
                    if (lock.get("owner") == record["apply_id"]
                            or lock.get("intent_ref") == record["apply_id"] + ".json"):
                        terminal[(row["project_dir"], row["instance_id"])] = row

    active = snapshot[apply_lock] is not None
    active_ref = json.loads(snapshot[apply_lock])["apply_ref"] if active else None
    advance_options = dict(multi=multi, produced_ids=produced_ids, missing_produced=missing_produced,
                           safe_recovery=conditions is not None, roots=roots)
    inflight = {"applying", "written", "tested", "rolling_back"}
    for record in previous:
        ref = record["apply_id"] + ".json"
        if ref == active_ref:
            continue
        frozen = [row for row in record["results"]
                  if row["status"] in inflight or
                  (row["status"] != "failed" and row.get("recovery_snapshot"))]
        if not frozen:
            continue
        path = changes / ref
        data = snapshot[path]
        for row in frozen:
            if row["status"] not in inflight:
                row["status"] = "applying"
        data = _advance_apply(config, reg, produced, path, record, data, inflight, **advance_options)
        for row in frozen:
            terminal[(row["project_dir"], row.get("instance_id"))] = row
        if all(row["status"] not in inflight | {"pending"} for row in record["results"]):
            finished = _now()
            record.update(status="completed", finished_at=finished, applied_at=finished)
            _save_apply(path, data, record)
    if active:
        path, doc, data = _open_apply(config, eco_id, reg, [], check_clock=multi)
        # Frozen rows are resumed before reading any live instance declaration.
        for row in doc["results"]:
            if row["status"] == "pending" and row.get("recovery_snapshot"):
                row["status"] = "applying"
        data = _advance_apply(config, reg, produced, path, doc, data, inflight, **advance_options)
        existing = {(row["project_dir"], row.get("instance_id")): row
                    for row in doc["results"] if row["status"] != "pending"}
        terminal.update(existing)
    else:
        doc = None

    for lock_path, raw in snapshot.items():
        if not lock_path.name.startswith("LOCK-") or lock_path.parent != config.archives_dir or raw is None:
            continue
        # Only this ECO's active intent can be recovered here.
        try:
            lock = archive._json_object(raw, lock_path)
        except archive.ArchiveFormatError:
            continue
        ref = lock.get("intent_ref") or ""
        if lock.get("state") not in ("held", "applying", "rolling_back") or not (
                ref == eco_id or ref == eco_id + ".json" or ref.startswith(f"APPLY-{eco_id}-")):
            continue
        identity = (lock["project_dir"], lock.get("instance_id"))
        if identity in terminal:
            continue
        # A lock without a frozen snapshot cannot safely reconstruct the target.
        current = _read_one(lock_path)
        if current != raw:
            continue
        if roots is not None and not all(
                _in_roots(target, roots)
                for target in _lock_targets(snapshot, config.archives_dir, *identity)):
            # 越界的冻结意图不恢复、不改令牌，只记失败。
            terminal[identity] = _out_of_roots_row(identity[0], identity[1], None)
            continue
        lock["state"] = "needs_manual"
        store_tx.commit_strict([(lock_path, _sha(raw), archive.dump_lock(lock))])
        terminal[identity] = dict(project_dir=identity[0], instance_id=identity[1],
                                  status="failed", applied=False, rolled_back=False,
                                  needs_code_change=False, reason="冻结目标或恢复快照缺失",
                                  before_shas={}, after_shas=None, release_batch=None,
                                  effectivity_status="effective", not_effective_reasons=[])
    projects = [Path(p) for p in eff["projects"]] if isinstance(eff, dict) else []
    rows = list(terminal.values())
    ineffective = []
    now = archive.utc_now_iso()
    for project in dict.fromkeys(projects):
        if roots is not None and not _in_roots(project, roots):
            # ② 项目目录越界：不读取其声明，记单目标失败。
            if not any(parent == str(project) for parent, _ in terminal):
                rows.append(_out_of_roots_row(project, None, None))
            continue
        try:
            declaration = assembly._read_declaration(project)
            instances = _apply_instances(project, declaration)
            batch = assembly._release_batch(declaration.get("release_batch"))
            fingerprint = _apply_declaration_fingerprint(project, declaration) if instances else None
        except assembly.ProjectLoadError as exc:
            if any(parent == str(project) for parent, _ in terminal):
                continue
            rows.append(dict(project_dir=str(project), instance_id=None,
                             release_batch=None, effectivity_status="effective",
                             not_effective_reasons=[], status="failed", reason=str(exc),
                             applied=False, rolled_back=False, needs_code_change=False,
                             before_shas={}, after_shas=None))
            continue
        targets = [(item.instance_id, item.deploy_dir, item.release_batch) for item in instances]
        if not targets:
            if any(parent == str(project) and instance is not None
                   for parent, instance in terminal):
                # A removed declaration does not turn a recovered instance into a root target.
                continue
            targets = [(None, project, batch)]
        for instance_id, deploy_dir, release_batch in targets:
            identity = (str(project), instance_id)
            if identity in terminal:
                continue
            if roots is not None and instance_id is not None and not _in_roots(deploy_dir, roots):
                # ② 实例 deploy_dir 越界（含符号链接别名）：记单目标失败。
                rows.append(_out_of_roots_row(project, instance_id, release_batch, deploy_dir))
                continue
            verdict = evaluate_effectivity(conditions, now=now, release_batch=release_batch,
                                           instance_id=instance_id)
            if not verdict.effective:
                ineffective.append(dict(project_dir=str(project), instance_id=instance_id,
                                        release_batch=release_batch, effectivity_status="not_effective",
                                        not_effective_reasons=list(verdict.reasons), evaluated_at=now))
                continue
            row = dict(project_dir=str(project), instance_id=instance_id,
                       release_batch=release_batch, effectivity_status="effective",
                       not_effective_reasons=[], status="pending", reason="pending",
                       applied=False, rolled_back=False, needs_code_change=False,
                       before_shas={}, after_shas=None)
            if instance_id is not None:
                row["deploy_dir"] = str(deploy_dir)
                row["declaration_fingerprint"] = fingerprint
            rows.append(row)
    for row in rows:
        row.setdefault("instance_id", None)
        row.setdefault("release_batch", None)
        row.setdefault("effectivity_status", "effective")
        row.setdefault("not_effective_reasons", [])
    if doc is not None:
        order = {(row["project_dir"], row.get("instance_id")): index
                 for index, row in enumerate(doc["results"])}
        rows.sort(key=lambda row: order.get((row["project_dir"], row.get("instance_id")), len(order)))
    if doc is None:
        path, doc, data = _open_apply(config, eco_id, reg,
                                     [Path(row.get("deploy_dir", row["project_dir"]))
                                      for row in rows if row["status"] == "pending"],
                                     check_clock=multi, rows=rows, history=history,
                                     ineffective=ineffective)
    else:
        doc["results"] = rows
        if history or ineffective:
            doc.update(not_effective=ineffective, not_effective_history=[*history, *ineffective])
        if _dump(doc) != data:
            data = _save_apply(path, data, doc)
    data = _advance_apply(config, reg, produced, path, doc, data,
                          {"pending", *inflight}, **advance_options)
    apply_lock = path.parent / f"APPLYLOCK-{eco_id}.json"
    lock_data = _read_one(apply_lock)
    if lock_data is None or json.loads(lock_data)["apply_ref"] != path.name:
        raise store_tx.ConflictError("APPLYLOCK 已变更")
    finished = _now()
    doc.update(status="completed", finished_at=finished, applied_at=finished)
    _save_apply(path, data, doc, [(apply_lock, _sha(lock_data), None)])
    results = tuple(ProjectApplyResult(
        project_dir=row["project_dir"],
        status={"applied": "upgraded", "upgraded": "upgraded", "skipped": "unchanged", "failed": "unchanged",
                "rolled_back": "rolled_back"}[row["status"]],
        rolled_back=row["rolled_back"], needs_code_change=row["needs_code_change"],
        reason=("failed: " + row["reason"] if row["status"] == "failed" else row["reason"]),
        before_shas=row.get("before_shas", {}), after_shas=row.get("after_shas"),
        instance_id=row.get("instance_id"), release_batch=row.get("release_batch"),
        effectivity_status=row.get("effectivity_status", "effective"),
        not_effective_reasons=tuple(row.get("not_effective_reasons", ())))
        for row in doc["results"])
    return ApplyRecord(apply_id=doc["apply_id"], eco_id=eco_id, seq=doc["seq"], state_rev=doc["state_rev"],
                       results=results, path=path, created_at=doc["created_at"],
                       not_effective=tuple(doc.get("not_effective", ())),
                       not_effective_history=tuple(doc.get("not_effective_history", ())))


# ----------------------------- CLI -----------------------------------------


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


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m complib_mgr.change", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--complib", metavar="DIR", default=None)
        p.add_argument("--catalog", metavar="FILE", default=None)
        p.add_argument("--state", metavar="FILE", default=None)
        p.add_argument("--base-slots", metavar="FILE", default=None)

    s = sub.add_parser("submit-ecr", allow_abbrev=False)
    common(s)
    s.add_argument("--request", required=True, help="ECRInput 的 JSON 文件")
    s.add_argument("--roots", nargs="*", default=[], metavar="DIR")
    a = sub.add_parser("approve-ecr", allow_abbrev=False)
    common(a)
    a.add_argument("--ecr", required=True)
    a.add_argument("--approver", required=True)
    a.add_argument("--reason", required=True)
    p = sub.add_parser("apply-eco", allow_abbrev=False)
    common(p)
    p.add_argument("--eco", required=True)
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


def _decode_files(obj: Any, what: str) -> dict[str, bytes]:
    if not isinstance(obj, dict):
        raise FatalError(f"请求字段 {what} 必须是对象")
    out: dict[str, bytes] = {}
    for k, v in obj.items():
        try:
            if isinstance(v, str):
                out[k] = base64.b64decode(v, validate=True)
            elif isinstance(v, dict) and set(v) == {"text"} and isinstance(v["text"], str):
                out[k] = v["text"].encode("utf-8")
            else:
                raise ValueError("值须为 base64 字符串或 text 对象")
        except ValueError as exc:
            raise FatalError(f"请求字段 {what}[{k!r}] 非法：{exc}") from exc
    return out


def _load_request(path: str) -> ECRInput:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FatalError(f"无法读取请求文件 {path}：{exc}") from exc
    if not isinstance(doc, dict) or doc.get("request_type") not in ("register_block", "change_state"):
        raise FatalError("请求 JSON 必须是含合法 request_type 的对象")
    return ECRInput(
        request_type=doc["request_type"], candidate_block=doc.get("candidate_block"),
        artifact_files=_decode_files(doc.get("artifact_files", {}), "artifact_files"),
        test_files=_decode_files(doc.get("test_files", {}), "test_files"),
        target_state_change=doc.get("target_state_change"),
        effectivity=doc.get("effectivity", "new_only"))


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        config = _cli_config(args)
        code = 0
        if args.cmd == "submit-ecr":
            out: Any = submit_ecr(config, _load_request(args.request),
                                  project_roots=[Path(r) for r in args.roots])
            code = 1 if out.status == "rejected" else 0
        elif args.cmd == "approve-ecr":
            out = approve_ecr(config, args.ecr, approver=args.approver, reason=args.reason)
        else:
            out = apply_eco(config, args.eco)
        print(json.dumps(_jsonable(out), ensure_ascii=False, indent=2))
        return code
    except ComplibError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(f"IO 失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
