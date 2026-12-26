"""组合协议：零件声明解析与兼容检查（纯函数）。不读写文件、不起子进程、不读组件库。"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, field
from typing import Any

from complib_mgr.errors import ValidationProblemError
from complib_mgr.pdm_model import PartMaster, PartRevision


class ProtocolDeclarationError(ValidationProblemError):
    """零件声明非法。"""

    exit_code = 1


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class InterfaceRef:
    interface: str
    version: int
    symbols: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComponentRequirement:
    name: str
    cover_operations: bool = False


@dataclass(frozen=True)
class HookDecl:
    """before/after 写组件名；writes 写声明列名。"""

    slot: str
    name: str
    before: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppContribution:
    routes: tuple[tuple[str, str], ...] = ()
    templates: tuple[str, ...] = ()
    error_handlers: tuple[str, ...] = ()
    before_request: tuple[str, ...] = ()
    schema_tables: tuple[str, ...] = ()
    prefix: str = ""
    endpoints: tuple[str, ...] = ()


@dataclass(frozen=True)
class PartDeclaration:
    """overrides 项为 (kind, key, 被覆盖归属名)。"""

    part_id: str
    name: str
    implements: tuple[InterfaceRef, ...] = ()
    requires_components: tuple[ComponentRequirement, ...] = ()
    requires_columns: tuple[Mapping, ...] = ()
    column_params: Mapping[str, str] = field(default_factory=dict)
    requires_context: tuple[str, ...] = ()
    provides_context: tuple[str, ...] = ()
    operations_param: str | None = None
    hooks: tuple[HookDecl, ...] = ()
    owned_tables: tuple[str, ...] = ()
    app: AppContribution = AppContribution()
    overrides: tuple[tuple[str, str, str], ...] = ()
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class ProtocolIssue:
    code: str
    entity: str | None
    column: str | None
    component: str | None
    reason: str


@dataclass(frozen=True)
class ExpandedComponent:
    name: str
    part_id: str
    rev_id: str
    from_group: str | None
    owner_path: str


# ---------------------------------------------------------------------------
# 旧修订兼容表：只按精确 part_id，逐条对应 blueprint.py 里按零件名写死的判断。
# ---------------------------------------------------------------------------

_PROTOCOL_KEYS = frozenset({"implements", "requires_components", "column_params", "provides_context",
                            "operations_param", "hooks", "app", "overrides"})
_OVERRIDE_KINDS = ("routes", "templates", "error_handlers", "before_request")

# blueprint.py：启用 owner_scope 时 login_required 必须启用并覆盖全部操作。
_OWNER_NEEDS_LOGIN = {"requires_components": ({"name": "login_required", "cover_operations": True},)}
# blueprint.py：_CONTEXT_PROVIDERS = {"user.id": "flask_accounts"}。
_ACCOUNTS_CONTEXT = {"provides_context": ("user.id",)}

LEGACY_DECLARATIONS: dict[str, Mapping[str, Any]] = {
    # blueprint.py：只有 login_required 接受指定操作（install 的参数名为 ops）。
    "login_required@1": {"operations_param": "ops"},
    "flask_accounts@1": _ACCOUNTS_CONTEXT,
    "flask_accounts@2": _ACCOUNTS_CONTEXT,
    "owner_scope@1": _OWNER_NEEDS_LOGIN,
    "owner_scope@2": _OWNER_NEEDS_LOGIN,
}
# blueprint.py：_MUST_DECLARE / _undeclared，owner_scope、stamp 的无声明旧版不能装配。
LEGACY_UNSUPPORTED = frozenset({"owner_scope@1", "stamp@1"})
_UNSUPPORTED_REASON = "该版本没有装配声明，须换用新版"


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def parse_declaration(part_id: str, attrs: Mapping[str, Any]) -> PartDeclaration:
    """把修订/条目的 attrs 解析为 PartDeclaration。非法输入抛 ProtocolDeclarationError。"""
    if not isinstance(part_id, str) or not part_id:
        raise ProtocolDeclarationError(f"part_id 须为非空字符串：{part_id!r}")
    if not isinstance(attrs, Mapping):
        raise ProtocolDeclarationError(f"{part_id}：attrs 须为对象")

    unsupported = None
    if not _PROTOCOL_KEYS & attrs.keys():
        attrs = {**LEGACY_DECLARATIONS.get(part_id, {}), **attrs}
        if part_id in LEGACY_UNSUPPORTED:
            unsupported = _UNSUPPORTED_REASON

    where = part_id
    operations_param = attrs.get("operations_param")
    if operations_param is not None:
        _string(operations_param, f"{where} 的 operations_param")
    return PartDeclaration(
        part_id=part_id,
        name=part_id.rsplit("@", 1)[0],
        implements=_implements(attrs, where),
        requires_components=_requirements(attrs, where),
        requires_columns=_columns(attrs, where),
        column_params=_column_params(attrs, where),
        requires_context=_strings(attrs.get("requires_context", ()), f"{where} 的 requires_context"),
        provides_context=_strings(attrs.get("provides_context", ()), f"{where} 的 provides_context"),
        operations_param=operations_param,
        hooks=_hooks(attrs, where),
        owned_tables=_owned_tables(attrs, where),
        app=_app(attrs, where),
        overrides=_overrides(attrs, where),
        unsupported_reason=unsupported,
    )


def _string(value, what):
    if not isinstance(value, str) or not value:
        raise ProtocolDeclarationError(f"{what} 须为非空字符串：{value!r}")
    return value


def _list(value, what):
    if not isinstance(value, (list, tuple)):
        raise ProtocolDeclarationError(f"{what} 须为数组")
    return value


def _unique(items, what):
    if len(set(items)) != len(items):
        raise ProtocolDeclarationError(f"{what} 有重复项")
    return tuple(items)


def _strings(value, what):
    return _unique([_string(v, what) for v in _list(value, what)], what)


def _object(value, what, required=(), optional=None):
    """校验对象及必填键；optional 为 None 时不限制其他键。"""
    if not isinstance(value, Mapping):
        raise ProtocolDeclarationError(f"{what} 须为对象")
    missing = [k for k in required if k not in value]
    if missing:
        raise ProtocolDeclarationError(f"{what} 缺少键：{missing}")
    if optional is not None:
        unknown = [k for k in value if k not in required and k not in optional]
        if unknown:
            raise ProtocolDeclarationError(f"{what} 含未知键：{unknown!r}")
    return value


def _version(value, what):
    if type(value) is not int or value <= 0:
        raise ProtocolDeclarationError(f"{what} 须为正整数：{value!r}")
    return value


def _implements(attrs, where):
    what = f"{where} 的 implements"
    refs = []
    for item in _list(attrs.get("implements", ()), what):
        _object(item, what, ("interface", "version"), ("symbols",))
        refs.append(InterfaceRef(_string(item["interface"], what), _version(item["version"], what),
                                 _strings(item.get("symbols", ()), what)))
    _unique([r.interface for r in refs], what)

    if "requires_base" not in attrs:
        return tuple(refs)
    what = f"{where} 的 requires_base"
    base = _object(attrs["requires_base"], what, ("slots_api",))
    old = InterfaceRef("slots", _version(base["slots_api"], what), _strings(base.get("symbols", ()), what))
    if "implements" not in attrs:
        return (old,)
    for index, ref in enumerate(refs):
        if ref.interface != "slots":
            continue
        if ref.version != old.version or (ref.symbols and old.symbols and set(ref.symbols) != set(old.symbols)):
            break
        refs[index] = InterfaceRef("slots", ref.version, ref.symbols or old.symbols)
        return tuple(refs)
    raise ProtocolDeclarationError(f"{where} 的 requires_base 与 implements 矛盾")


def _requirements(attrs, where):
    what = f"{where} 的 requires_components"
    result = []
    for item in _list(attrs.get("requires_components", ()), what):
        _object(item, what, ("name",), ("cover_operations",))
        cover = item.get("cover_operations", False)
        if type(cover) is not bool:
            raise ProtocolDeclarationError(f"{what} 的 cover_operations 须为布尔")
        result.append(ComponentRequirement(_string(item["name"], what), cover))
    _unique([r.name for r in result], what)
    return tuple(result)


def _columns(attrs, where):
    what = f"{where} 的 requires_columns"
    keys = ("name", "type", "required", "access")
    result = []
    for item in _list(attrs.get("requires_columns", ()), what):
        _object(item, what, keys, ())
        if type(item["required"]) is not bool or item["access"] not in ("read", "write"):
            raise ProtocolDeclarationError(f"{what} 非法：{dict(item)!r}")
        if not re.fullmatch("[A-Za-z][A-Za-z0-9_]*", _string(item["name"], what)):
            raise ProtocolDeclarationError(f"{what} 列名非法：{item['name']!r}")
        _string(item["type"], what)
        result.append({k: item[k] for k in keys})
    _unique([c["name"] for c in result], what)
    return tuple(result)


def _column_params(attrs, where):
    what = f"{where} 的 column_params"
    value = _object(attrs.get("column_params", {}), what)
    result = {_string(k, what): _string(v, what) for k, v in value.items()}
    _unique(list(result.values()), what)
    return result


def _hooks(attrs, where):
    what = f"{where} 的 hooks"
    result = []
    for item in _list(attrs.get("hooks", ()), what):
        _object(item, what, ("slot", "name"), ("before", "after", "writes"))
        result.append(HookDecl(
            _string(item["slot"], what), _string(item["name"], what),
            *(_strings(item.get(k, ()), f"{what}.{k}") for k in ("before", "after", "writes"))))
    _unique([(h.slot, h.name) for h in result], what)
    return tuple(result)


def _owned_tables(attrs, where):
    # 旧条目的元素是带 table 键的对象。
    what = f"{where} 的 owned_tables"
    return _strings([_object(t, what, ("table",))["table"] if isinstance(t, Mapping) else t
                     for t in _list(attrs.get("owned_tables", ()), what)], what)


def _app(attrs, where):
    what = f"{where} 的 app"
    names = ("templates", "error_handlers", "before_request", "schema_tables")
    value = _object(attrs.get("app", {}), what, (), ("routes", "prefix", "endpoints", *names))
    prefix = value.get("prefix", "")
    if not isinstance(prefix, str) or (prefix and (not prefix.startswith("/") or prefix.endswith("/"))):
        raise ProtocolDeclarationError(f"{what}.prefix 须为空串，或以 / 开头且不以 / 结尾：{prefix!r}")
    routes = []
    for item in _list(value.get("routes", ()), f"{what}.routes"):
        if len(_list(item, f"{what}.routes 项")) != 2:
            raise ProtocolDeclarationError(f"{what}.routes 项须为 [METHOD, path]")
        routes.append(tuple(_string(v, f"{what}.routes") for v in item))
    return AppContribution(_unique(routes, f"{what}.routes"),
                           *(_strings(value.get(k, ()), f"{what}.{k}") for k in names),
                           prefix, _strings(value.get("endpoints", ()), f"{what}.endpoints"))


def _overrides(attrs, where):
    what = f"{where} 的 overrides"
    result = []
    for item in _list(attrs.get("overrides", ()), what):
        if len(_list(item, f"{what} 项")) != 3:
            raise ProtocolDeclarationError(f"{what} 项须为 [kind, key, 归属名]")
        kind, key, owner = (_string(v, what) for v in item)
        if kind not in _OVERRIDE_KINDS:
            raise ProtocolDeclarationError(f"{what} 的 kind 非法：{kind!r}")
        result.append((kind, key, owner))
    return _unique(result, what)


# ---------------------------------------------------------------------------
# 兼容检查：只返回 ProtocolIssue，不抛异常。component 填法同 blueprint.py：声明方或被依赖件的 名@版本。
# ---------------------------------------------------------------------------

def check_interfaces(base_interfaces: Mapping[str, int],
                     declarations: Sequence[PartDeclaration]) -> list[ProtocolIssue]:
    """implements 的每一项要求基座有同名接口且版本相等。"""
    issues = []
    for part in declarations:
        for ref in part.implements:
            provided = base_interfaces.get(ref.interface)
            if provided != ref.version:
                issues.append(ProtocolIssue(
                    "INTERFACE_MISMATCH", None, None, part.part_id,
                    f"接口 {ref.interface} 要求版本 {ref.version}，"
                    f"基座版本 {'未提供' if provided is None else provided}"))
    return sorted(issues, key=lambda i: (i.component, i.reason))


def check_requirements(entity: str, operations: Sequence[str], enabled: Sequence[PartDeclaration],
                       component_operations: Mapping[str, Sequence[str]],
                       app_context: Set[str]) -> list[ProtocolIssue]:
    """检查一个实体的启用件：组件依赖、操作覆盖、上下文、是否可装配。"""
    by_name = {part.name: part for part in enabled}
    context = set(app_context).union(*(part.provides_context for part in enabled))
    issues = []

    def report(component, reason):
        issues.append(ProtocolIssue("COMPONENT_DEPENDENCY_MISSING", entity, None, component, reason))

    for part in enabled:
        if part.unsupported_reason:
            report(part.part_id, part.unsupported_reason)
        for need in part.requires_components:
            other = by_name.get(need.name)
            if other is None:
                report(need.name, f"{part.part_id} 依赖的组件 {need.name} 未启用")
            elif need.cover_operations and not set(operations) <= set(component_operations.get(need.name, ())):
                report(other.part_id, f"{part.part_id} 要求 {need.name} 覆盖实体全部挂载操作")
        for need in part.requires_context:
            if need not in context:
                report(part.part_id, f"缺少上下文 {need} 的提供者")
    return issues


def order_hooks(entity: str, enabled: Sequence[PartDeclaration],
                columns: Mapping[str, Mapping[str, str]] | None = None,
                ) -> tuple[list[tuple[str, str, str]], list[ProtocolIssue]]:
    """按 slot（首次出现顺序）排钩子，返回 ((slot, 组件名, 钩子名) 列表, 问题列表)。

    成环时仍返回全部钩子（排不出时取剩余中最靠前的），调用方须以问题列表为准。
    """
    slots: dict[str, list[tuple[PartDeclaration, HookDecl]]] = {}
    for part in enabled:
        for hook in part.hooks:
            slots.setdefault(hook.slot, []).append((part, hook))

    ordered, issues = [], []
    for slot, nodes in slots.items():
        indices = range(len(nodes))
        successors = [set() for _ in indices]  # successors[i]：声明为排在 i 之后的节点
        for i, (_, hook) in enumerate(nodes):
            for j, (other, _) in enumerate(nodes):
                if i == j:
                    continue
                if other.name in hook.before:
                    successors[i].add(j)
                if other.name in hook.after:
                    successors[j].add(i)

        pending = list(indices)
        while pending:
            # 取最靠前的无前驱节点；成环时可能没有，取最靠前的剩余节点。
            node = next((i for i in pending if not any(i in successors[j] for j in pending)), pending[0])
            pending.remove(node)
            ordered.append((slot, nodes[node][0].name, nodes[node][1].name))

        reach = [_reachable(successors, i) for i in indices]
        reported = set()
        for i in indices:
            if i in reach[i] and i not in reported:
                cycle = [j for j in indices if j in reach[i] and i in reach[j]]
                reported.update(cycle)
                members = "、".join(f"{nodes[j][0].name}.{nodes[j][1].name}" for j in cycle)
                issues.append(ProtocolIssue("HOOK_ORDER_CONFLICT", entity, None, nodes[i][0].part_id,
                                            f"{slot} 的钩子顺序成环：{members}"))

        written = [_actual_columns(part, hook, columns) for part, hook in nodes]
        for i in indices:
            for j in range(i + 1, len(nodes)):
                if j in reach[i] or i in reach[j]:
                    continue
                (first, a), (second, b) = nodes[i], nodes[j]
                for key in sorted(written[i].keys() & written[j].keys()):
                    column = written[i][key]
                    issues.append(ProtocolIssue(
                        "WRITE_CONFLICT", entity, column, second.part_id,
                        f"{slot} 中 {first.name}.{a.name} 与 {second.name}.{b.name} 都写列 {column}，且未声明先后"))
    return ordered, issues


def _reachable(successors, start):
    seen, stack = set(), list(successors[start])
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(successors[node])
    return seen


def _actual_columns(part, hook, columns):
    """{小写实际列名: 实际列名}；列名不分大小写，同 blueprint.py 的并列规则。"""
    mapping = (columns or {}).get(part.name, {})
    return {actual.lower(): actual for actual in (mapping.get(c, c) for c in hook.writes)}


# ---------------------------------------------------------------------------
# 应用级合并
# ---------------------------------------------------------------------------

def merge_app(declarations: Sequence[PartDeclaration]) -> tuple[AppContribution, list[ProtocolIssue]]:
    """合并应用级贡献；基座/生成层自带项也作为一份声明传入。

    归属按组件名；完全相同的声明只计一次。路由按 (METHOD 大写, prefix+path) 判重，
    overrides 的路由 key 写作 'METHOD 完整路径'。返回的 routes 已带前缀。
    """
    parts = []
    for part in declarations:
        if part not in parts:
            parts.append(part)

    owners: dict[tuple[str, str], list[PartDeclaration]] = {}  # {(kind, key): 贡献方}，按首次出现顺序
    routes, endpoints, tables = {}, {}, {}
    issues = []

    def report(code, part, reason):
        issues.append(ProtocolIssue(code, None, None, part.part_id, reason))

    for part in parts:
        app = part.app
        for method, path in app.routes:
            route = (method.upper(), app.prefix + path)
            key = " ".join(route)
            routes[key] = route
            owners.setdefault(("routes", key), []).append(part)
        for kind in _OVERRIDE_KINDS[1:]:
            for key in getattr(app, kind):
                owners.setdefault((kind, key), []).append(part)
        for name in app.endpoints:  # 端点不可覆盖
            other = endpoints.setdefault(name, part)
            if other is not part:
                report("APP_DECL_DUPLICATE", part, f"端点 {name} 重复：{other.name} 与 {part.name}")
        for table in app.schema_tables:
            owner, _ = tables.setdefault(table.lower(), (part, table))
            if owner.name != part.name:
                report("TABLE_CONFLICT", part, f"{owner.name} 与 {part.name} 都声明了表 {table}")

    for part in parts:
        for kind, key, target in part.overrides:
            names = [p.name for p in owners.get((kind, key), ())]
            if target == part.name or target not in names or part.name not in names:
                report("APP_DECL_DUPLICATE", part,
                       f"覆盖目标不存在：{part.name} 声明覆盖 {target} 的 {kind} {key}")

    for (kind, key), found in owners.items():
        # 胜出方须点名其余全部归属，且对方没有反过来点名它。
        winners = [w for w in found
                   if all(o is w or (o.name != w.name and (kind, key, o.name) in w.overrides
                                     and (kind, key, w.name) not in o.overrides) for o in found)]
        if len(winners) != 1:
            names = "、".join(p.name for p in found)
            report("APP_DECL_DUPLICATE", found[1], f"{kind} {key} 重复：{names}")

    def keys(kind):
        return tuple(key for k, key in owners if k == kind)

    merged = AppContribution(
        tuple(routes[key] for key in keys("routes")), keys("templates"), keys("error_handlers"),
        keys("before_request"), tuple(table for _, table in tables.values()), "", tuple(endpoints))
    return merged, sorted(issues, key=lambda i: (i.component, i.reason))


# ---------------------------------------------------------------------------
# 零件组展开
# ---------------------------------------------------------------------------

def expand_components(names: Sequence[str], resolved: Mapping[str, PartRevision],
                      masters: Mapping[str, PartMaster]) -> tuple[ExpandedComponent, ...]:
    """按名展开零件组（无代码修订）为带代码件；同一组件只保留首次。"""
    by_master: dict[str, PartRevision] = {}
    by_name: dict[str, str] = {}
    for revision in resolved.values():
        mid = revision.master_id
        if mid not in masters:
            raise ProtocolDeclarationError(f"修订 {revision.rev_id} 的零件主不存在：{mid}")
        if by_master.setdefault(mid, revision) != revision:
            raise ProtocolDeclarationError(f"闭包内零件 {masters[mid].name} 有多个修订")
        if by_name.setdefault(masters[mid].name, mid) != mid:
            raise ProtocolDeclarationError(f"闭包内零件名重复：{masters[mid].name}")

    result: dict[str, ExpandedComponent] = {}
    done: set[str] = set()  # 已展开过的组；重复子组只展开一次

    def walk(mid, group, path, trail):
        revision, name = by_master[mid], masters[mid].name
        if revision.has_code:
            result.setdefault(mid, ExpandedComponent(name, revision.legacy_part_id, revision.rev_id,
                                                     group, path))
            return
        if mid in trail:
            raise ProtocolDeclarationError(f"零件组成环：{path}")
        if mid in done:
            return
        children = []
        for link in revision.links:
            if link.child_master in by_master:
                children.append(link.child_master)
            elif not link.optional:
                raise ProtocolDeclarationError(f"零件组 {path} 的必选子件不在闭包：{link.child_master}")
        if not children:
            raise ProtocolDeclarationError(f"零件组为空：{path}")
        for child in children:
            walk(child, group or name, f"{path}/{masters[child].name}", trail | {mid})
        done.add(mid)

    for name in names:
        if name not in by_name:
            raise ProtocolDeclarationError(f"组件不在闭包：{name}")
        walk(by_name[name], None, name, frozenset())
    return tuple(result.values())


# ---------------------------------------------------------------------------
# 越级 import
# ---------------------------------------------------------------------------

def find_forbidden_imports(files: Mapping[str, bytes], internal_packages: Set[str]) -> list[ProtocolIssue]:
    """静态查找对内部包（含子模块，带或不带 _lib 前缀）的导入；非 .py 忽略。"""
    internal = {name.removeprefix("_lib.") for name in internal_packages}
    issues = []
    for path in sorted(files):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(files[path])
        except (SyntaxError, ValueError) as exc:
            raise ProtocolDeclarationError(f"{path} 无法解析：{exc}") from exc
        found = []
        for node, targets in _imports(tree):
            hit = next((t for t in targets if _is_internal(t, internal)), None)
            if hit is not None:
                found.append((node.lineno, node.col_offset, hit))
        issues.extend(ProtocolIssue("FORBIDDEN_IMPORT", None, None, None, f"{path}:{line} 导入内部包 {target}")
                      for line, _, target in sorted(found))
    return issues


def _is_internal(target, internal):
    """target 为点分模块名，前导点表示相对导入。从首段和每个 _lib 段之后开始匹配。"""
    parts = target.lstrip(".").split(".")
    starts = [0] + [i + 1 for i, part in enumerate(parts) if part == "_lib"]
    tails = [".".join(parts[i:]) for i in starts]
    return any(tail == name or tail.startswith(name + ".") for tail in tails for name in internal)


def _imports(tree):
    """产出 (节点, 该节点导入的模块名列表)。"""
    modules, functions = {"importlib"}, {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname for a in node.names if a.name == "importlib" and a.asname)
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib" and not node.level:
            functions.update(a.asname or a.name for a in node.names if a.name == "import_module")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield node, [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            targets = [base] if node.module else []
            # from 包 import 名：仅当包是 _lib 或当前/上级包时，名才可能是内部子包。
            if not node.module or node.module.split(".")[-1] == "_lib":
                joint = "." if node.module else ""
                targets += [base + joint + a.name for a in node.names]
            yield node, targets
        elif isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id in functions) or (
                    isinstance(func, ast.Attribute) and func.attr == "import_module"
                    and isinstance(func.value, ast.Name) and func.value.id in modules):
                yield node, _call_targets(node)


def _call_targets(node):
    """字面量模块名；__import__ 导入 _lib 时连同字面量 fromlist。"""
    keywords = {k.arg: k.value for k in node.keywords}
    name = node.args[0] if node.args else keywords.get("name")
    if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
        return []
    targets = [name.value]
    fromlist = node.args[3] if len(node.args) > 3 else keywords.get("fromlist")
    if name.value.split(".")[-1] == "_lib" and isinstance(fromlist, (ast.List, ast.Tuple)):
        targets += [f"{name.value}.{item.value}" for item in fromlist.elts
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)]
    return targets
