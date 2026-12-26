"""在内存中计算零件结构图。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence, Set
from dataclasses import dataclass

from complib_mgr.errors import ValidationProblemError
from complib_mgr.models import BlockEntry, Problem
from complib_mgr.pdm_model import (
    PartInputError, PartModel, PartNotFoundError, ResolutionRule, UsageLink,
    explain_unresolved, resolve_link_revision, validate_resolution_rule,
)


@dataclass(frozen=True)
class ExpandRow:
    level: int
    path: tuple[str, ...]
    link_id: str | None
    position: str | None
    optional: bool
    master_id: str
    rev_id: str | None
    name: str
    category: str | None
    has_code: bool | None
    legacy_part_id: str | None
    alternates: tuple[str, ...]
    required_interface: tuple[str, ...]
    llc: int
    trail: tuple[str, ...] = ()
    selection: str = "rule"


@dataclass(frozen=True)
class WhereUsedStep:
    rev_id: str
    master_id: str
    name: str
    state: str
    link_id: str
    position: str
    via_alternate: bool
    edge_type: str = "usage_link"
    optional: bool = False
    alternates: tuple[str, ...] = ()
    required_interface: tuple[str, ...] = ()


@dataclass(frozen=True)
class WhereUsedPath:
    steps: tuple[WhereUsedStep, ...]


@dataclass(frozen=True)
class TargetDirConflict:
    target_dir: str
    rev_ids: tuple[str, ...]
    paths: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class ReleaseViolation:
    path: tuple[str, ...]
    master_id: str
    rev_id: str | None
    reason: str
    detail: str


@dataclass(frozen=True)
class DeliveryConflict:
    master_id: str
    design_rev_id: str
    depends_rev_id: str
    design_path: tuple[str, ...]
    depends_path: tuple[str, ...]
    edge_types: tuple[str, ...] = ("usage_link", "depends")


class TargetDirConflictError(ValidationProblemError):
    exit_code = 1

    def __init__(self, conflicts: tuple[TargetDirConflict, ...]) -> None:
        self.conflicts = tuple(conflicts)
        super().__init__("；".join(
            f"target_dir={conflict.target_dir} 修订冲突：{', '.join(conflict.rev_ids)}；"
            + "；".join(" -> ".join(path) for path in conflict.paths)
            for conflict in self.conflicts
        ))


class ReleaseDependencyError(ValidationProblemError):
    exit_code = 1

    def __init__(self, violations: tuple[ReleaseViolation, ...]) -> None:
        self.violations = tuple(violations)
        super().__init__("；".join(
            f"Master {violation.master_id} 修订 {violation.rev_id or '-'} "
            f"{violation.reason}：{violation.detail}；"
            + " -> ".join(violation.path)
            for violation in self.violations
        ))


class DeliveryConflictError(ValidationProblemError):
    exit_code = 1

    def __init__(self, conflicts: tuple[DeliveryConflict, ...]) -> None:
        self.conflicts = tuple(conflicts)
        super().__init__("；".join(
            f"Master {conflict.master_id} 修订冲突："
            f"usage_link(设计选版) {conflict.design_rev_id} "
            f"({' -> '.join(conflict.design_path)})；"
            f"depends(交付闭包) {conflict.depends_rev_id} "
            f"({' -> '.join(conflict.depends_path)})"
            for conflict in self.conflicts
        ))


class StructureCycleError(ValidationProblemError):
    """Master 结构图成环（退出码 1）。"""

    exit_code = 1

    def __init__(self, message: str, cycle: tuple[str, ...]) -> None:
        super().__init__(message)
        self.cycle = cycle


def _format_cycle(model: PartModel, cycle: tuple[str, ...]) -> str:
    return " -> ".join(f"{master_id}({model.masters[master_id].name})" for master_id in cycle)


def _raise_if_cycle(model: PartModel) -> None:
    cycle = find_cycle(model)
    if cycle is not None:
        raise StructureCycleError(_format_cycle(model, cycle), cycle)


def _master_edges(model: PartModel) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {master_id: set() for master_id in model.masters}
    for revision in model.revisions.values():
        targets = edges[revision.master_id]
        for link in revision.links:
            targets.add(link.child_master)
            targets.update(link.alternates)
    return edges


def _depth_first_order(
    edges: dict[str, set[str]],
) -> tuple[tuple[str, ...] | None, list[str]]:
    """返回首个环或完整的 DFS 完成顺序。"""
    finished: list[str] = []
    visited: set[str] = set()
    active: dict[str, int] = {}
    for root in sorted(edges):
        if root in visited:
            continue

        stack: list[tuple[str, Iterator[str]]] = [(root, iter(sorted(edges[root])))]
        active[root] = 0
        visited.add(root)
        while stack:
            parent, children = stack[-1]
            child = next(children, None)
            if child is None:
                stack.pop()
                del active[parent]
                finished.append(parent)
                continue

            if child in active:
                path = tuple(master_id for master_id, _ in stack[active[child] :])
                return (*path, child), []
            if child not in visited:
                active[child] = len(stack)
                visited.add(child)
                stack.append((child, iter(sorted(edges[child]))))

    return None, finished


def find_cycle(model: PartModel) -> tuple[str, ...] | None:
    """按 Master ID 升序深度优先搜索，返回首个闭合环路径。"""
    cycle, _ = _depth_first_order(_master_edges(model))
    return cycle


def low_level_codes(model: PartModel) -> dict[str, int]:
    """计算从任一无入边 Master 到每个 Master 的最长路径长度。"""
    return _low_level_codes(model, _master_edges(model))


def _low_level_codes(model: PartModel, edges: dict[str, set[str]]) -> dict[str, int]:
    cycle, finished = _depth_first_order(edges)
    if cycle is not None:
        raise StructureCycleError(_format_cycle(model, cycle), cycle)

    codes = dict.fromkeys(edges, 0)
    # 反转 DFS 完成顺序后，每个父节点都先于子节点。
    for parent in reversed(finished):
        depth = codes[parent] + 1
        for child in edges[parent]:
            codes[child] = max(codes[child], depth)
    return codes


def expand_structure(
    model: PartModel, root_rev_id: str, *, max_depth: int | None = None,
    rule: ResolutionRule | None = None,
) -> tuple[ExpandRow, ...]:
    """从指定修订开始，按链接存放顺序深度优先展开。"""
    if not isinstance(root_rev_id, str) or root_rev_id not in model.revisions:
        raise PartNotFoundError(f"修订不存在或格式非法：{root_rev_id!r}")
    if max_depth is not None and (type(max_depth) is not int or max_depth < 0):
        raise ValueError("max_depth 必须是非负整数或 None")

    if rule is not None:
        if not isinstance(rule, ResolutionRule):
            raise PartInputError("rule 必须是 ResolutionRule 或 None")
        validate_resolution_rule(rule, model)

    root = model.revisions[root_rev_id]
    snapshot_mode = rule is not None and rule.mode == "snapshot"
    snapshot_map = None
    if snapshot_mode and not root.has_code and root.state == "released" and root.released_at is not None:
        snapshot_map = root.resolved_snapshot
    edges = _master_edges(model)
    # 缺失的目标没有出边。遍历遇到该链接时，由解析器报告缺失。
    missing = {child for children in edges.values() for child in children if child not in edges}
    edges.update((child, set()) for child in missing)
    codes = _low_level_codes(model, edges)
    rows: list[ExpandRow] = []
    pending: list[tuple[tuple[str, ...], UsageLink | None, str, tuple[str, ...]]] = [
        ((root.master_id,), None, "", (root_rev_id,))
    ]
    while pending:
        path, link, path_key, trail = pending.pop()
        if link is None:
            revision = root
            rev_id = root_rev_id
            selection = "root"
            if rule is not None and rule.mode == "baseline":
                baseline_rev_id = rule.baseline_revisions.get(root.master_id)
                if baseline_rev_id is None or root.rev > model.revisions[baseline_rev_id].rev:
                    selection = "not_in_baseline"
        else:
            revision = resolve_link_revision(
                model, link, rule=rule, snapshot_map=snapshot_map, path_key=path_key,
            )
            rev_id = revision.rev_id if revision is not None else None
            trail = (*trail, f"{link.link_id}[{link.position}]={rev_id or '-'}")
            legacy = link.attrs.get("legacy_depends")
            if revision is None:
                selection = explain_unresolved(model, rule, link.child_master)
            elif snapshot_map is not None:
                selection = "snapshot"
            elif (rule is None or snapshot_mode) and isinstance(legacy, str) and legacy in model.aliases:
                selection = "pinned"
            elif snapshot_mode:
                selection = "unfrozen_fallback"
            else:
                selection = "rule"
        master_id = path[-1]
        master = model.masters[master_id]
        level = len(path) - 1
        rows.append(ExpandRow(
            level=level,
            path=path,
            link_id=link.link_id if link is not None else None,
            position=link.position if link is not None else None,
            optional=link.optional if link is not None else False,
            master_id=master_id,
            rev_id=rev_id,
            name=master.name,
            category=master.category,
            has_code=revision.has_code if revision is not None else None,
            legacy_part_id=revision.legacy_part_id if revision is not None else None,
            alternates=link.alternates if link is not None else (),
            required_interface=link.required_interface if link is not None else (),
            llc=codes[master_id],
            trail=trail,
            selection=selection,
        ))
        if revision is not None and (max_depth is None or level < max_depth):
            pending.extend(
                ((*path, child.child_master), child,
                 f"{path_key}/{child.link_id}" if path_key else child.link_id, trail)
                for child in reversed(revision.links)
            )

    return tuple(rows)


def build_resolved_snapshot(
    model: PartModel, root_rev_id: str, *, rule: ResolutionRule | None = None,
) -> dict[str, str]:
    """构造完整的逐链接冻结映射。"""
    if not isinstance(root_rev_id, str) or root_rev_id not in model.revisions:
        raise PartNotFoundError(f"修订不存在或格式非法：{root_rev_id!r}")
    if isinstance(rule, ResolutionRule) and rule.mode == "snapshot":
        raise PartInputError("构造快照时不能使用 snapshot 规则")

    snapshot: dict[str, str] = {}
    link_ids: list[str] = []
    for row in expand_structure(model, root_rev_id, rule=rule)[1:]:
        if row.rev_id is None:
            raise PartInputError(f"链接未解析：{' -> '.join(row.trail)}")
        del link_ids[row.level - 1:]
        link_ids.append(row.link_id)
        snapshot["/".join(link_ids)] = row.rev_id
    return dict(sorted(snapshot.items()))


def _where_used_sort_key(path: WhereUsedPath) -> tuple:
    return tuple((s.rev_id, s.link_id, s.via_alternate, s.edge_type) for s in path.steps)


def where_used_paths(
    model: PartModel, master_id: str, *, rule: ResolutionRule | None = None,
    target_rev_id: str | None = None,
) -> tuple[WhereUsedPath, ...]:
    """查找各顶层父修订到目标直接父修订的全部使用路径。"""
    if not isinstance(master_id, str) or master_id not in model.masters:
        raise PartNotFoundError(f"Master 不存在或格式非法：{master_id!r}")
    if target_rev_id is not None:
        if (not isinstance(target_rev_id, str) or target_rev_id not in model.revisions
                or model.revisions[target_rev_id].master_id != master_id):
            raise PartNotFoundError(f"修订不存在、格式非法或归属不符：{target_rev_id!r}")
    if rule is not None:
        if not isinstance(rule, ResolutionRule):
            raise PartInputError("rule 必须是 ResolutionRule 或 None")
        validate_resolution_rule(rule, model)
    _raise_if_cycle(model)

    snapshot_mode = rule is not None and rule.mode == "snapshot"
    filter_links = not snapshot_mode and (rule is not None or target_rev_id is not None)
    parents: dict[str, list[tuple[WhereUsedStep, str | None]]] = defaultdict(list)
    for revision in model.revisions.values():
        parent = model.masters[revision.master_id]
        for link in revision.links:
            selected = resolve_link_revision(model, link, rule=rule) if filter_links else None
            selected_id = selected.rev_id if selected is not None else None
            for target in (link.child_master, *link.alternates):
                parents[target].append((WhereUsedStep(
                    rev_id=revision.rev_id,
                    master_id=revision.master_id,
                    name=parent.name,
                    state=revision.state,
                    link_id=link.link_id,
                    position=link.position,
                    via_alternate=target != link.child_master,
                    optional=link.optional,
                    alternates=tuple(link.alternates),
                    required_interface=tuple(link.required_interface),
                ), selected_id))

    paths: list[WhereUsedPath] = []
    steps: list[WhereUsedStep] = []
    stack = [iter(parents.get(master_id, ()))]
    while stack:
        candidate = next(stack[-1], None)
        if candidate is None:
            stack.pop()
            if steps:
                steps.pop()
            continue

        step, selected_id = candidate
        expected = steps[-1].rev_id if steps else target_rev_id
        if filter_links and (selected_id is None or (expected is not None and selected_id != expected)):
            continue

        next_parents = parents.get(step.master_id)
        if next_parents:
            steps.append(step)
            stack.append(iter(next_parents))
        else:
            path = WhereUsedPath((step, *reversed(steps)))
            if not snapshot_mode or _snapshot_matches_path(model, path, master_id, target_rev_id):
                paths.append(path)

    return tuple(sorted(paths, key=_where_used_sort_key))


def _snapshot_matches_path(
    model: PartModel, path: WhereUsedPath, master_id: str, target_rev_id: str | None,
) -> bool:
    root = model.revisions[path.steps[0].rev_id]
    if root.has_code or root.state != "released" or root.released_at is None or not root.resolved_snapshot:
        return False

    link_ids = []
    for parent, child in zip(path.steps, path.steps[1:]):
        link_ids.append(parent.link_id)
        if root.resolved_snapshot.get("/".join(link_ids)) != child.rev_id:
            return False
    link_ids.append(path.steps[-1].link_id)
    selected = model.revisions.get(root.resolved_snapshot.get("/".join(link_ids)))
    return (selected is not None and selected.master_id == master_id
            and (target_rev_id is None or selected.rev_id == target_rev_id))


def depends_where_used_paths(
    model: PartModel, target_part_id: str, blocks: Sequence[BlockEntry],
) -> tuple[WhereUsedPath, ...]:
    """沿 CATALOG 精确依赖反查全部顶层路径，按当前路径截断环。"""
    if not isinstance(target_part_id, str) or target_part_id not in model.aliases:
        return ()

    parents: dict[str, list[tuple[str, WhereUsedStep]]] = defaultdict(list)
    for block in blocks:
        revision = model.revisions.get(model.aliases.get(block.part_id))
        if revision is None:
            continue
        master = model.masters[revision.master_id]
        for index, dependency in enumerate(block.depends, start=1):
            if dependency not in model.aliases:
                continue
            parents[dependency].append((block.part_id, WhereUsedStep(
                revision.rev_id, revision.master_id, master.name, revision.state,
                f"DEP:{index}", "", False, "depends",
            )))

    paths: list[WhereUsedPath] = []
    pending = [(target_part_id, (), frozenset((target_part_id,)))]
    while pending:
        child_id, steps, visited = pending.pop()
        candidates = [(parent_id, step) for parent_id, step in parents.get(child_id, ())
                      if parent_id not in visited]
        if not candidates and steps:
            paths.append(WhereUsedPath(tuple(reversed(steps))))
        for parent_id, step in candidates:
            pending.append((parent_id, (*steps, step), visited | {parent_id}))

    return tuple(sorted(paths, key=_where_used_sort_key))


_CATEGORY_RANK = {"零件": 0, "零件组": 1, "模块": 2}


def _known_master_edges(model: PartModel) -> dict[str, set[str]]:
    """与 _master_edges 相同，但忽略指向不存在 Master 的边，任何模型都不会因此抛异常。"""
    edges: dict[str, set[str]] = {master_id: set() for master_id in model.masters}
    for revision in model.revisions.values():
        if revision.master_id not in edges:
            continue
        for link in revision.links:
            for target in (link.child_master, *link.alternates):
                if target in edges:
                    edges[revision.master_id].add(target)
    return edges


def check_structure(model: PartModel) -> list[Problem]:
    """结构校验：成环为 error，类别倒挂为 warning。不抛异常；环在最前，其余按 rev_id、链接顺序。"""
    problems: list[Problem] = []
    cycle, _ = _depth_first_order(_known_master_edges(model))
    if cycle is not None:
        problems.append(Problem(
            kind="structure_cycle",
            severity="error",
            subject=cycle[0],
            message=f"Master 结构成环：{_format_cycle(model, cycle)}",
        ))

    for rev_id in sorted(model.revisions):
        revision = model.revisions[rev_id]
        parent = model.masters.get(revision.master_id)
        if parent is None:
            continue
        parent_rank = _CATEGORY_RANK.get(parent.category)
        if parent_rank is None:
            continue
        for link in revision.links:
            child = model.masters.get(link.child_master)
            if child is None:
                continue
            child_rank = _CATEGORY_RANK.get(child.category)
            if child_rank is None or parent_rank >= child_rank:
                continue
            problems.append(Problem(
                kind="category_inversion",
                severity="warning",
                subject=rev_id,
                message=(
                    f"类别倒挂：父 {revision.master_id}（{parent.name}，{parent.category}）"
                    f"用到子 {link.child_master}（{child.name}，{child.category}），"
                    f"link_id={link.link_id}"
                ),
            ))
    return problems


def check_target_dir_conflicts(
    model: PartModel, rows: Sequence[ExpandRow],
) -> list[TargetDirConflict]:
    """检查安装目录中是否存在不同修订，并保留各安装位置的轨迹。"""
    groups: dict[str, list[ExpandRow]] = defaultdict(list)
    for row in rows:
        if row.rev_id is None:
            continue
        target_dir = model.masters[row.master_id].target_dir
        if target_dir is None or not target_dir.strip():
            continue
        normalized = "/".join(segment for segment in target_dir.split("/") if segment)
        groups[normalized].append(row)

    conflicts = []
    for target_dir, group in sorted(groups.items()):
        rev_ids = tuple(sorted({row.rev_id for row in group}))
        if len(rev_ids) > 1:
            paths = tuple(sorted({row.trail for row in group}))
            conflicts.append(TargetDirConflict(target_dir, rev_ids, paths))
    return conflicts


def check_release_closure(
    model: PartModel, root_rev_ids: Sequence[str], *,
    active_legacy_part_ids: Set[str] | None = None,
) -> list[ReleaseViolation]:
    """发布时检查默认解析闭包中的未发布和非 active 子件。"""
    _raise_if_cycle(model)
    for root_rev_id in root_rev_ids:
        if not isinstance(root_rev_id, str) or root_rev_id not in model.revisions:
            raise PartNotFoundError(f"修订不存在或格式非法：{root_rev_id!r}")

    violations: set[ReleaseViolation] = set()
    for root_rev_id in set(root_rev_ids):
        for row in expand_structure(model, root_rev_id)[1:]:
            if row.rev_id is None:
                violations.add(ReleaseViolation(
                    row.trail, row.master_id, None, "unreleased_child",
                    f"子件 {row.name}（{row.master_id}）没有可解析的已发布修订",
                ))
            elif (row.has_code and active_legacy_part_ids is not None
                  and row.legacy_part_id not in active_legacy_part_ids):
                violations.add(ReleaseViolation(
                    row.trail, row.master_id, row.rev_id, "inactive_child",
                    f"子件 {row.name}（{row.legacy_part_id}）不在 active 集合中",
                ))
    return sorted(violations, key=lambda v: (v.path, v.master_id, v.reason))


def check_delivery_conflicts(
    model: PartModel, rows: Sequence[ExpandRow], blocks: Sequence[BlockEntry],
) -> list[DeliveryConflict]:
    """比较设计选版与精确 depends 交付闭包。"""
    design_rows: dict[str, list[ExpandRow]] = defaultdict(list)
    start_rev_ids: set[str] = set()
    for row in sorted(rows, key=lambda row: row.trail):
        if row.rev_id is None:
            continue
        design_rows[row.master_id].append(row)
        revision = model.revisions.get(row.rev_id)
        if revision is not None and revision.has_code:
            start_rev_ids.add(revision.rev_id)

    by_name_version = {f"{block.name}@{block.version}": block for block in blocks}
    by_part_id = {block.part_id: block for block in blocks}
    conflicts: dict[tuple[str, str, str], DeliveryConflict] = {}
    for start_rev_id in sorted(start_rev_ids):
        start_block = by_part_id.get(model.revisions[start_rev_id].legacy_part_id)
        if start_block is None:
            continue

        visited = {start_rev_id}
        pending = [(start_block, (start_rev_id,))]
        while pending:
            block, path = pending.pop()
            for index, dependency in enumerate(block.depends, start=1):
                child = by_name_version.get(dependency)
                if child is None:
                    continue
                revision = model.revisions.get(model.aliases.get(child.part_id))
                if revision is None or revision.rev_id in visited:
                    continue
                visited.add(revision.rev_id)
                child_path = (*path, f"DEP:{index}={child.part_id}")
                for row in design_rows.get(revision.master_id, ()):
                    if row.rev_id != revision.rev_id:
                        key = (revision.master_id, row.rev_id, revision.rev_id)
                        conflicts.setdefault(key, DeliveryConflict(
                            *key, row.trail, child_path,
                        ))
                pending.append((child, child_path))

    return [conflicts[key] for key in sorted(conflicts)]


def find_dangling_references(model: PartModel) -> list[Problem]:
    """检查内存候选模型的悬空引用，按修订、链接、Master 顺序报告。"""
    problems: list[Problem] = []
    for rev_id in sorted(model.revisions):
        revision = model.revisions[rev_id]
        if revision.master_id not in model.masters:
            problems.append(Problem(
                kind="dangling_reference", severity="error", subject=rev_id,
                message=f"修订 {rev_id} 的 master_id 引用不存在的 Master {revision.master_id}",
            ))
        for link in revision.links:
            if link.child_master not in model.masters:
                problems.append(Problem(
                    kind="dangling_reference", severity="error", subject=rev_id,
                    message=(f"修订 {rev_id} 的链接 {link.link_id} 的 child_master "
                             f"引用不存在的 Master {link.child_master}"),
                ))
            for alternate in link.alternates:
                if alternate not in model.masters:
                    problems.append(Problem(
                        kind="dangling_reference", severity="error", subject=rev_id,
                        message=(f"修订 {rev_id} 的链接 {link.link_id} 的 alternates "
                                 f"引用不存在的 Master {alternate}"),
                    ))

    for master_id in sorted(model.masters):
        successor = model.masters[master_id].superseded_by
        if successor is not None and (successor not in model.masters or successor == master_id):
            problems.append(Problem(
                kind="dangling_reference", severity="error", subject=master_id,
                message=(f"Master {master_id} 的 superseded_by 引用 {successor} 不合法"
                         "（不存在或指向自身）"),
            ))
    return problems
