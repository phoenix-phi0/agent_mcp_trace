"""基础零件的通用指令。

子命令：plan_check、lookup、assemble、gate，由组件管理器自己的解释器执行。
设计的格式见 workflow_demo/formats/part_architecture.json、part_plan.json：modules 按依赖排好，模块、零件组、零件都是条目。
plan_check 通过后把定稿写成 work/{project}/PLAN.json（只读），别的指令从里面按件名取条目；基座还没有的东西写成 BASE_GAPS.json；
加零件时要改已有条目的请求追加进 CHANGE_REQUESTS.json，等人决定。
零件条目的 detail 是 planned 就是计划中的件：只定了层级、名字和职责，接口还没定，不进 make，以后加零件时写全。
只写 work/{project}/，组件库、组件管理器和基座只读。最后一行打印一个紧凑 JSON。
退出码：0 成功；1 设计或零件不合格（退回修改）；2 环境或参数有错（整批停，不算零件的缺陷）。
"""
import argparse
import ast
import base64
import copy
import difflib
import hashlib
import json
import math
import os
import re
import shutil
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

sys.dont_write_bytecode = True      # 不在组件管理器目录里留缓存
REPO = Path(os.environ.get("AGENT_MCP_ROOT") or Path(__file__).resolve().parents[2])
DEMO = REPO / "workflow_demo"
WORK = DEMO / "work"
MANAGER = WORK / "complib_mgr"
SENSITIVE = {".git", ".config", ".codex", ".claude"}
MATERIALS = WORK / "component_decomp3/findings/normalized"      # 从已有项目拆出来的零件，设计时的参考素材
OUTPUT_LIMIT = 18000          # 流程只留输出的最后 20000 字符，超了整行 JSON 就读不出来
MATERIAL_ROWS = 30            # 匹配的素材最多给几件，放不下还会再减
JUNK = {"__pycache__", ".pytest_cache"}
NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
TEST_FILE = re.compile(r"(test_.*|.*_test)\.py")
CREATE, SPLIT, REVISE = ACTIONS = ("create", "split", "revise")
MODULE, GROUP, PART = KINDS = ("module", "group", "part")
PLANNED = "planned"             # 条目的 detail：计划中的件；不写或写 full 就是写全的
PLAN, GAPS, CONTRACT, CHANGES = "PLAN.json", "BASE_GAPS.json", "CONTRACT.json", "CHANGE_REQUESTS.json"
TRACE, REQUEST = "search_trace.json", "ecr_request.json"
SLOTS = "slots"                 # 插槽接口的名字：零件的钩子都接在它上面
RESERVED = {"install", "setup", "schema"}       # 包和骨架自己要用的函数名
NOT_PROVIDED = "否"             # 规格里 provided 的取值：基座还没有提供
PASSED = "通过"                 # 单件 QA 的结论（workflow_demo/formats/part_qa.json 的 decide）


class PartError(Exception):
    """设计或零件不合格：退回修改。"""


class EnvError(Exception):
    """环境或参数有错：修改零件解决不了。"""


# ---------------------------------------------------------------------------
# 路径和文件
# ---------------------------------------------------------------------------

def checked_path(value, roots=(WORK,)):
    path = Path(value).resolve()
    if not any(path.is_relative_to(root) for root in roots) or SENSITIVE & set(path.parts):
        raise EnvError(f"路径不在允许范围：{value}")
    return path


def checked_project(project, protected):
    """项目目录和只读目录互不包含，避免把产出写进组件库、组件管理器或基座。"""
    if project == WORK:
        raise EnvError("project 不能是工作区本身")
    for other in protected:
        if project.is_relative_to(other) or other.is_relative_to(project):
            raise EnvError(f"project 和只读目录 {other} 重叠，不能写：{project}")


def read_json(path, error=EnvError):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise error(f"读不了 {path}：{exc}") from exc


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def write_json(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def parse_json(text, what):
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise EnvError(f"{what} 不是合法 JSON：{exc}") from exc
    if not isinstance(value, dict):
        raise EnvError(f"{what} 须为对象")
    return value


def tree_bytes(folder, prefix):
    """{prefix/相对路径: 字节}；拒绝符号链接（会把目录外的内容带进素材）。"""
    found = {}
    if folder.is_symlink():
        raise PartError(f"不能是符号链接：{folder}")
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if JUNK & set(rel.parts):
            continue
        if path.is_symlink():
            raise PartError(f"不能有符号链接：{path}")
        if path.is_file():
            found[f"{prefix}/{rel.as_posix()}"] = path.read_bytes()
    return found


def part_files(project, name):
    """返回（制品, 合同测试, 声明和前两者一起的摘要）。"""
    root = project / "parts" / name
    artifact, tests = tree_bytes(root / name, name), tree_bytes(root / "tests", "tests")
    digest = hashlib.sha256()
    declaration = root / "declaration.json"
    everything = {**artifact, **tests}
    if declaration.is_file():
        everything["declaration.json"] = declaration.read_bytes()
    for rel in sorted(everything):
        digest.update(f"{rel}\0{len(everything[rel])}\0".encode() + everything[rel])
    return artifact, tests, digest.hexdigest()


# ---------------------------------------------------------------------------
# 接口规格
# ---------------------------------------------------------------------------

def _named(value, what):
    """名字表的几种写法统一成 {名: 说明}：对象、字符串列表、带 name 的对象列表。"""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        result = {}
        for item in value:
            name = item.get("name") if isinstance(item, dict) else item
            if not isinstance(name, str) or not name:
                raise EnvError(f"规格的 {what} 有一项没有名字：{item!r}")
            result[name] = item if isinstance(item, dict) else {}
        return result
    raise EnvError(f"规格的 {what} 须为对象或列表")


def load_spec(path):
    """机读规格；.md 里取唯一一个含 interfaces 的 ```json 代码块。"""
    if path.suffix == ".md":
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise EnvError(f"读不了规格 {path}：{exc}") from exc
        blocks = []
        for block in re.findall(r"^```json\s*\n(.*?)^```", text, re.S | re.M):
            try:
                value = json.loads(block)
            except ValueError:
                continue
            if isinstance(value, dict) and "interfaces" in value:
                blocks.append(value)
        if len(blocks) != 1:
            raise EnvError(f"{path} 里须正好有一个含 interfaces 的 json 代码块，现在有 {len(blocks)} 个")
        raw = blocks[0]
    else:
        raw = read_json(path)
    if not isinstance(raw, dict):
        raise EnvError(f"规格须为对象：{path}")
    interfaces = {}
    for name, item in _named(raw.get("interfaces"), "interfaces").items():
        item = {"version": item} if type(item) is int else item
        if not isinstance(item, dict) or type(item.get("version")) is not int:
            raise EnvError(f"规格的接口 {name} 没有整数 version")
        points = {p for key in ("symbols", "slots", "methods") for p in _named(item.get(key), key)}
        interfaces[name] = {"version": item["version"], "points": sorted(points)}
        if item.get("provided") in (NOT_PROVIDED, "部分"):      # 基座还没给全：不挡零件，进缺口清单
            interfaces[name]["provided"] = item["provided"]
    contexts = {}
    for name, item in _named(raw.get("contexts"), "contexts").items():
        reads = item.get("reads", []) if isinstance(item, dict) else item
        contexts[name] = [reads] if isinstance(reads, str) else list(reads)
    spec = {"interfaces": interfaces, "contexts": contexts}
    for key in ("params", "errors", "tables", "entities"):
        spec[key] = sorted(_named(raw.get(key), key))
    for key in ("interfaces", "params", "errors"):
        if not spec[key]:
            raise EnvError(f"规格缺少 {key}：{path}")
    # 异常名 → (code, 状态码)；规格只列名字的没有这两项，核对不了临时异常
    errors = _named(raw["errors"], "errors")
    spec["error_codes"] = {name: (item.get("code"), item.get("http_status", item.get("status")))
                           for name, item in errors.items() if isinstance(item, dict)}
    # 基座还没有的异常，用它的件先自带临时类
    spec["temporary"] = {name for name, item in errors.items()
                         if isinstance(item, dict) and (item.get("temporary") or item.get("provided") == NOT_PROVIDED)}
    return spec, raw


def spec_view(raw):
    """给架构师看的规格：接口、参数、异常、上下文、表，每项只留设计要用的。"""
    faces = {}
    for name, item in _named(raw.get("interfaces"), "interfaces").items():
        item = item if isinstance(item, dict) else {"version": item}
        row = {k: item[k] for k in ("version", "provided", "signature") if item.get(k)}
        for key in ("slots", "methods", "symbols"):
            points = _named(item.get(key), key)
            if points:
                row[key] = {n: "；返回：".join(filter(None, (d.get("signature"), d.get("returns")))) if isinstance(d, dict) else ""
                            for n, d in points.items()}
        faces[name] = row
    params = {n: d if not isinstance(d, dict) else {"default": d["default"]} if "default" in d else {"required": True}
              for n, d in _named(raw.get("params"), "params").items()}
    errors = {n: {k: d[k] for k in ("code", "status", "http_status", "provided", "use") if d.get(k)} if isinstance(d, dict) else {}
              for n, d in _named(raw.get("errors"), "errors").items()}
    return {"interfaces": faces, "params": params, "errors": errors,
            "contexts": raw.get("contexts") or {}, "tables": sorted(_named(raw.get("tables"), "tables"))}


# ---------------------------------------------------------------------------
# 组件库（只读）
# ---------------------------------------------------------------------------

class Library:
    def __init__(self, complib):
        sys.path.insert(0, str(MANAGER))
        try:
            from complib_mgr import registry
            from complib_mgr.config import ComplibConfig
            self.registry = registry
            self.config = ComplibConfig(complib)
            self.reg, self.model = registry.load_part_model(self.config)
        except Exception as exc:
            raise EnvError(f"组件库读不了：{type(exc).__name__}：{exc}") from exc
        self.parts = self.reg.by_part
        self.latest = {}
        for entry in self.parts.values():
            self.latest[entry.name] = max(entry.version, self.latest.get(entry.name, 0))

    def files(self, part_id):
        """零件文件，路径从包目录开始（<件名>/…）。返回（制品, 测试）。"""
        got = self.registry.read_block_files(self.config, part_id, self.reg)
        name = self.parts[part_id].name
        artifact = {}
        for rel, data in got.artifact_files.items():
            folders = rel.split("/")
            start = len(folders) - 1 - folders[::-1].index(name) if name in folders else 0
            artifact["/".join(folders[start:])] = data
        return artifact, dict(got.test_files)

    def closure(self, roots):
        from complib_mgr import rules
        result = rules.resolve_dependency_closure(list(roots), self.reg)
        if result.unknown or result.conflicts:
            raise PartError(f"组件库依赖解不开：未知 {list(result.unknown)}，多版本 {list(result.conflicts)}")
        return list(result.parts)


# ---------------------------------------------------------------------------
# 设计：条目、层次、依赖
# ---------------------------------------------------------------------------

def by_name(plan):
    return {item["name"]: item for item in plan["modules"]}


def upstream(plan, name):
    items, found, stack = by_name(plan), set(), [name]
    while stack:
        for dep in items[stack.pop()]["depends_on"]:
            if dep in items and dep not in found:
                found.add(dep)
                stack.append(dep)
    return found


def owned(item):
    return [table["name"] for table in item["owned_tables"]]


ROWS = {"provides": ("name", "signature"), "uses": ("ref", "signature"), "implements": ("interface",),
        "hooks": ("slot", "name", "signature"), "columns": ("param", "type", "access"),
        "params": ("name",), "owned_tables": ("name",)}


def is_planned(item):
    return item.get("detail") == PLANNED


def filled(item):
    """计划中的件只留层级、名字、职责，接口补成空的：后面的检查和制作不用再区分。"""
    if not isinstance(item, dict) or not is_planned(item):
        return item
    empty = {key: [] for key in (*ROWS, "reads", "writes", "depends_on", "tests")}
    return {**empty, "action": CREATE,
            **{key: item[key] for key in ("name", "kind", "parent", "responsibility", "detail", "references") if key in item}}


def _shape(plan):
    """字段类型不对就直接退回，后面的检查不用再防。"""
    if not isinstance(plan.get("modules"), list) or not plan["modules"]:
        raise PartError("设计里没有 modules")
    for index, item in enumerate(plan["modules"]):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise PartError(f"modules[{index}] 没有 name")
        name = item["name"]
        for key in ("kind", "parent", "action", "responsibility"):
            if not isinstance(item.get(key), str):
                raise PartError(f"{name} 的 {key} 须为文字")
        for key in (*ROWS, "reads", "writes", "depends_on", "tests"):
            if not isinstance(item.get(key), list):
                raise PartError(f"{name} 的 {key} 须为列表")
        for key, fields in ROWS.items():
            for row in item[key]:
                if not isinstance(row, dict) or not all(isinstance(row.get(f), str) and row[f] for f in fields):
                    raise PartError(f"{name} 的 {key} 每项须写 {'、'.join(fields)}：{row!r}")
                errors = row.get("errors", [])
                if not isinstance(errors, list) or not all(isinstance(e, dict) and isinstance(e.get("name"), str) for e in errors):
                    raise PartError(f"{name} 的 {key} 的 errors 每项须写 name：{row!r}")
        for row in item["implements"]:
            if type(row.get("version")) is not int or not isinstance(row.get("symbols", []), list):
                raise PartError(f"{name} 的 implements 须为 接口、整数版本、symbols：{row!r}")
        if not all("default" in row for row in item["params"]):
            raise PartError(f"{name} 的 params 每项须写 name 和 default")
        for key in ("reads", "writes", "depends_on", "tests"):
            if not all(isinstance(v, str) and v for v in item[key]):
                raise PartError(f"{name} 的 {key} 须为非空文字的列表")
    needs = plan.get("base_needs", [])
    if not isinstance(needs, list) or not all(
            isinstance(n, dict) and isinstance(n.get("kind"), str) and isinstance(n.get("name"), str) for n in needs):
        raise PartError("base_needs 每项须写 kind 和 name")


def literal(text):
    """参数默认值写成 Python 字面量；普通文字按原样。"""
    if not isinstance(text, str):
        return text
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def signature_of(text):
    """签名文字 name(a, *, b=1) -> 类型 解析成语法树；类型只给人看，去掉。"""
    try:
        body = ast.parse(f"def {text.strip().removeprefix('def ').rstrip(':')}: pass").body
    except (SyntaxError, ValueError) as exc:
        raise PartError(f"签名要写成 name(a, b=1) -> 类型：{text!r}") from exc
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef) or body[0].args.vararg or body[0].args.kwarg:
        raise PartError(f"签名只能是一个函数，参数逐个写出，不用 *args、**kwargs：{text!r}")
    args = body[0].args
    for arg in args.posonlyargs + args.args + args.kwonlyargs:
        arg.annotation = None
    return body[0]


def effective_spec(spec, plan):
    """规格加上设计里用到、基座还没有的东西：先做零件后做基座，零件照这份核对，缺的列进基座缺口清单。"""
    full = copy.deepcopy(spec)
    for need in plan.get("base_needs", []):
        kind, name = need["kind"], need["name"]
        if kind == "param" and name not in full["params"]:
            full["params"].append(name)
        elif kind == "error" and name not in full["errors"]:
            full["errors"].append(name)
            full["error_codes"][name] = (need.get("code"), need.get("http_status"))
            full["temporary"].add(name)
        elif kind == "context" and name not in full["contexts"]:
            full["contexts"][name] = list(need.get("reads") or [])
    for item in plan["modules"]:
        for ref in item["implements"]:
            face = full["interfaces"].setdefault(ref["interface"], {"version": ref["version"], "points": []})
            face["version"] = ref["version"]
            face["points"] = sorted({*face["points"], *points_of(item, ref)} - {ref["interface"]})
    return full


def points_of(item, ref):
    """这个条目用到一个接口的哪些点；钩子接的插槽也算。"""
    return {*ref.get("symbols", []), *(h["slot"] for h in item["hooks"] if ref["interface"] == SLOTS)}


def attrs_of(item, base_errors=(), contexts=()):
    """条目照组件管理器的声明协议写成 attrs；用到的基座异常和上下文从代码里来，设计时还没有。"""
    params = {p["name"]: literal(p["default"]) for p in item["params"]}
    # slots 的 symbols 组件管理器拿去和基座 slots 模块的导出核对：写用到的异常；接哪个插槽写在 hooks 里
    attrs = {"implements": [{"interface": r["interface"], "version": r["version"],
                             "symbols": list(base_errors) if r["interface"] == SLOTS else r.get("symbols", [])}
                            for r in item["implements"]],
             "hooks": [{"slot": h["slot"], "name": h["name"], **{k: h[k] for k in ("before", "after", "writes") if h.get(k)}}
                       for h in item["hooks"]],
             "owned_tables": owned(item), "requires_context": list(contexts),
             "provides_context": item.get("provides_context", []),
             "requires_columns": [{"name": params.get(c["param"], ""), "type": c["type"], "required": c.get("required", True),
                                   "access": c["access"]} for c in item["columns"]],
             "column_params": {c["param"]: params.get(c["param"], "") for c in item["columns"]},
             "app": {**item.get("app", {}), **({"schema_tables": owned(item)} if owned(item) else {})}}
    return {key: value for key, value in attrs.items() if value or key == "implements"}


def errors_of(item):
    """条目里写到的异常名：自己会抛的，和要调用的函数会抛的。"""
    return {e["name"] for key in ("provides", "hooks", "uses") for row in item[key] for e in row.get("errors", [])}


def base_gaps(plan, spec):
    """基座缺口清单：零件要用、基座还没有的，[{kind, name, detail, parts}]。"""
    rows = {}

    def gap(kind, name, detail, part=None):
        row = rows.setdefault((kind, name, detail), {"kind": kind, "name": name, "detail": detail, "parts": []})
        if part and part not in row["parts"]:
            row["parts"].append(part)
    for item in plan["modules"]:
        if item["kind"] != PART:
            continue
        for ref in item["implements"]:
            name, points, face = ref["interface"], points_of(item, ref), spec["interfaces"].get(ref["interface"])
            if face is None:
                gap("interface", name, f"规格里没有这个接口，要版本 {ref['version']}", item["name"])
                points, face = points - {name}, {"version": ref["version"], "points": []}
            elif face["version"] != ref["version"]:
                gap("interface", name, f"要版本 {ref['version']}，规格是 {face['version']}", item["name"])
            elif face.get("provided"):
                gap("interface", name, f"规格写了，基座提供情况：{face['provided']}", item["name"])
            for point in sorted(points - set(face["points"]) - {name} - set(spec["errors"])):
                gap("interface", f"{name}.{point}", "接口里没有这个点", item["name"])
        for error in sorted(errors_of(item) & spec["temporary"]):
            gap("error", error, "基座还没有这个异常，零件先自带临时类", item["name"])
    for need in plan.get("base_needs", []):
        gap(need["kind"], need["name"], need.get("detail", ""))
    return list(rows.values())


def plan_problems(plan, spec, library):
    """返回（问题, 基座缺口）。有问题就是设计本身写错；plan 有 added 时只查这些条目（加零件）。"""
    _shape(plan)
    problems, seen, owners = [], {}, {}
    for item in plan["modules"]:
        name = item["name"]
        if not NAME.fullmatch(name) or name == "tests":
            problems.append(f"件名非法（小写字母开头，小写字母数字下划线）：{name!r}")
        if name.casefold() in seen:
            problems.append(f"同名冲突：{name} 出现多次")
        seen[name.casefold()] = name
        for table in owned(item):
            owner = owners.setdefault(table.casefold(), name)
            if owner != name:
                problems.append(f"同名冲突：表 {table} 同时归 {owner} 和 {name}")
    if problems:
        return problems, []
    full, items, versions = effective_spec(spec, plan), by_name(plan), {}
    place = {name: i for i, name in enumerate(items)}
    for item in items.values():
        for ref in item["implements"]:
            if versions.setdefault(ref["interface"], ref["version"]) != ref["version"]:
                problems.append(f"接口 {ref['interface']} 写了两个版本：{versions[ref['interface']]} 和 {ref['version']}（{item['name']}）")
    for item in items.values():
        if item["name"] in plan.get("added", items):
            problems += _level_problems(item, items, place)
            if item["kind"] == PART and not is_planned(item):
                problems += _part_problems(plan, item, place, owners, full, library)
    return problems, base_gaps(plan, spec)


def _level_problems(item, items, place):
    """层次：模块 → 零件组 → 零件，上层条目排在前面，每一层都展开到零件（计划中的也算）。"""
    name, kind, parent = item["name"], item["kind"], item["parent"]
    if kind not in KINDS:
        return [f"{name} 的 kind 须为 {'、'.join(KINDS)}：{kind!r}"]
    problems, above = [], items.get(parent)
    allowed = (MODULE,) if kind == MODULE else (MODULE, GROUP)
    if parent or kind != MODULE:
        if above is None or above["kind"] not in allowed:
            problems.append(f"{name} 的 parent 须是清单里的 {'、'.join(allowed)}：{parent!r}")
        elif place[parent] >= place[name]:
            problems.append(f"顺序错：{name} 的上层 {parent} 须排在前面")
    if kind != PART and not any(other["parent"] == name for other in items.values()):
        problems.append(f"{name} 没有往下展开到零件")
    if kind != PART and is_planned(item):
        problems.append(f"{name} 不是零件，detail 不能写 {PLANNED}")
    return problems


def _part_problems(plan, item, place, owners, full, library):
    items, name, problems, base = by_name(plan), item["name"], [], item.get("base_part", "")
    if item["action"] not in ACTIONS:
        problems.append(f"{name} 的 action 须为 {'、'.join(ACTIONS)}：{item['action']!r}")
    for key, text in (("tests", "合同测试要点"), ("implements", "实现的接口")):
        if not item[key]:
            problems.append(f"{name} 没有写{text}")
    if not (item["provides"] or item["hooks"] or item["owned_tables"] or item.get("app")):
        problems.append(f"{name} 没有对外的东西：provides、hooks、owned_tables、app 都是空的")
    if item["action"] == CREATE and base:
        problems.append(f"{name} 是 create，base_part 须为空")
    elif item["action"] in (SPLIT, REVISE):
        entry = library.parts.get(base)
        if entry is None:
            problems.append(f"{name} 要 {item['action']} 的 {base!r} 不在组件库")
        elif item["action"] == REVISE and (entry.name != name or entry.version != library.latest[name]):
            problems.append(f"{name} 是 revise，须基于同名最新版，不能是 {base}")
        elif item["action"] == SPLIT and entry.name == name:
            problems.append(f"{name} 是 split，件名不能和原件一样")
        fff = item.get("fff")
        if not isinstance(fff, dict) or type(fff.get("compatible")) is not bool or not fff.get("reason"):
            problems.append(f"{name} 是 {item['action']}，要写 fff：能不能直接替换原件、依据")

    from complib_mgr import part_protocol
    try:        # 声明由指令照条目生成，写错了要在定稿前退回设计，工程师改不了
        part_protocol.parse_declaration(f"{name}@1", attrs_of(item))
    except part_protocol.ProtocolDeclarationError as exc:
        problems.append(f"生成不出合协议的声明：{exc}")

    # 参数、列、表：代码里不许写死名字，都要能从参数的默认值来
    params = {p["name"]: literal(p["default"]) for p in item["params"]}
    if len(params) != len(item["params"]):
        problems.append(f"{name} 的参数名重复")
    for param in params:
        if param not in full["params"]:
            problems.append(f"{name} 的参数 {param} 不在规格的公共参数词典里，确实要新加就写进 base_needs（kind=param）")
    for column in item["columns"]:
        value = params.get(column["param"])
        if not isinstance(value, str) or not re.fullmatch("[A-Za-z][A-Za-z0-9_]*", value):
            problems.append(f"{name} 的 columns 用到参数 {column['param']}：params 里要有它，默认值是列名")
        if column["access"] not in ("read", "write"):
            problems.append(f"{name} 的 columns 的 access 须为 read 或 write：{column['access']!r}")
    for table in dict.fromkeys(owned(item) + item["reads"] + item["writes"]):
        if table not in params.values():
            problems.append(f"{name} 用到表 {table}：代码里不能写死表名，params 里要有一个默认值是它的参数")

    # 函数、钩子、异常
    names = []
    for row in [*item["provides"], *item["hooks"]]:
        hook = "slot" in row
        try:
            node = signature_of(row["signature"])
        except PartError as exc:
            problems.append(f"{name} 的 {row['name']}：{exc}")
            continue
        if not row["name"].isidentifier() or not hook and node.name != row["name"]:
            problems.append(f"{name} 的 {row['name']} 和签名里的函数名对不上，或不是函数名")
        names.append(f"make_{row['name']}" if hook else row["name"])
    if len(set(names)) != len(names) or RESERVED & set(names):
        problems.append(f"{name} 的函数和钩子有重名，或用了 {'、'.join(sorted(RESERVED))}")
    if item["hooks"] and SLOTS not in {r["interface"] for r in item["implements"]}:
        problems.append(f"{name} 接了插槽，implements 里要写 {SLOTS}")
    for error in sorted(errors_of(item)):
        code, status = full["error_codes"].get(error, (None, None))
        if error not in full["errors"]:
            problems.append(f"{name} 的异常 {error} 不在规格的 errors 里，确实要新加就写进 base_needs（kind=error）")
        elif error in full["temporary"] and (not isinstance(code, str) or type(status) is not int):
            problems.append(f"异常 {error} 基座还没有，要写清 code 和 http_status")

    # 依赖
    deps = {dep.rsplit("@", 1)[0] for dep in item["depends_on"]}
    for dep in item["depends_on"]:
        if dep in items:
            if items[dep]["kind"] != PART:
                problems.append(f"{name} 的依赖 {dep} 不是零件，要写到具体的零件")
            elif is_planned(items[dep]):
                problems.append(f"{name} 的依赖 {dep} 是计划中的件，接口还没定：这次一起写全，或不依赖它")
            elif place[dep] >= place[name]:
                problems.append(f"依赖顺序错：{name} 依赖 {dep}，{dep} 须排在前面")
        elif dep not in library.parts:
            problems.append(f"{name} 的依赖 {dep} 既不在清单里也不在组件库（组件库里的写 件名@版本）")
    called = [row["ref"].partition(".")[2] for row in item["uses"]]
    if len(set(called)) != len(called):
        problems.append(f"{name} 的 uses 里有同名的函数")
    for row in item["uses"]:
        owner, _, symbol = row["ref"].partition(".")
        if owner not in items:      # 组件库的件（如 flask_app）写进 depends_on 也不行：那是依赖具体应用
            problems.append(f"{name} 的 uses 指向本套以外的 {row['ref']}：只能调用本套（含已有约定）的零件；"
                            "连接等由外面传入，规格里的接口写进 implements、hooks")
        elif is_planned(items[owner]):
            problems.append(f"{name} 的 uses 指向计划中的件 {row['ref']}，它的接口还没定：这次一起写全，或不用它")
        elif owner not in deps:
            problems.append(f"缺显式依赖：{name} 用到 {row['ref']}，depends_on 里没有 {owner}")
        else:
            given = {p["name"]: p["signature"].strip() for p in items[owner]["provides"]}
            if given.get(symbol) != row["signature"].strip():
                problems.append(f"{name} 用到 {row['ref']}：{owner} 的 provides 里没有，或签名不一致")
    ups = upstream(plan, name)
    for table in dict.fromkeys(item["reads"] + item["writes"]):
        owner = owners.get(table.casefold())
        if owner and owner != name and owner not in ups:
            problems.append(f"缺显式依赖：{name} 用到 {owner} 的表 {table}，depends_on 里没有 {owner}")
    return problems


# ---------------------------------------------------------------------------
# 定稿 PLAN.json：{modules（全部条目，写全的零件带 version）, make（这一次写全、要做的零件名）, base_needs}
# ---------------------------------------------------------------------------

def load_state(project):
    return read_json(project / PLAN)


def entry_of(state, name):
    item = by_name(state).get(name)
    if item is None or item["kind"] != PART:
        raise EnvError(f"定稿里没有这个零件：{name!r}")
    if is_planned(item):
        raise EnvError(f"{name} 是计划中的件，接口还没定，先用加零件设计把它写全")
    return item


def part_ref(state, name):
    """本批件对外的零件号。"""
    return f"{name}@{by_name(state)[name]['version']}"


def depend_ids(state, part):
    items = by_name(state)
    return [part_ref(state, d) if d in items else d for d in part["depends_on"]]


# ---------------------------------------------------------------------------
# 声明
# ---------------------------------------------------------------------------

ATTRS = {"implements", "requires_components", "requires_columns", "column_params", "requires_context",
         "provides_context", "operations_param", "hooks", "owned_tables", "app", "overrides"}
EXT = "ext"      # declaration.json 的顶层键：规格 7.3 的扩展字段放这里，不进 attrs，入库时原样带上
# ext 里标临时自定义异常的位置：[{name: 异常类名, note: TEMPORARY_NOTE}]
TEMPORARY, TEMPORARY_NOTE = "temporary_errors", "临时，G2 落地后替换"


def load_declaration(project, state, name, spec):
    """返回（声明原文, PartDeclaration, 基座缺口）。不合格抛 PartError。"""
    from complib_mgr import part_protocol
    part = entry_of(state, name)
    path = project / "parts" / name / "declaration.json"
    if not path.is_file():
        raise PartError(f"没有 parts/{name}/declaration.json")
    raw = read_json(path, PartError)
    if not isinstance(raw, dict) or not isinstance(raw.get("attrs"), dict):
        raise PartError("declaration.json 须为对象，attrs 须为对象")
    problems, gaps = [], []
    part_id = f"{name}@{part['version']}"
    if raw.get("part_id") != part_id:
        problems.append(f"part_id 须为 {part_id}：{raw.get('part_id')!r}")
    unknown = sorted(set(raw["attrs"]) - ATTRS)
    if unknown:
        problems.append(f"attrs 有 PartDeclaration 不认的键：{unknown}（扩展字段放顶层 {EXT}）")
    if not isinstance(raw.get(EXT, {}), dict):
        problems.append(f"{EXT} 须为对象")
    try:
        declared = part_protocol.parse_declaration(part_id, raw["attrs"])
    except part_protocol.ProtocolDeclarationError as exc:
        raise PartError("；".join([*problems, f"声明不合协议：{exc}"])) from exc
    wanted = {(r["interface"], r["version"]) for r in part["implements"]}
    got = {(r.interface, r.version) for r in declared.implements}
    versions = {k: v["version"] for k, v in spec["interfaces"].items()}
    gaps += [issue.reason for issue in part_protocol.check_interfaces(versions, [declared])]
    if got != wanted and not gaps:
        problems.append(f"implements 和设计不一致：声明 {sorted(got)}，设计 {sorted(wanted)}")
    points = {p for i, _ in got for p in (i, *spec["interfaces"].get(i, {"points": []})["points"])}
    # 异常按规格的 errors 核对（门禁），不算接口点
    used = ({h.slot for h in declared.hooks} | {s for r in declared.implements for s in r.symbols}) - set(spec["errors"])
    if used - points and not gaps:
        gaps.append(f"接口里没有 {'、'.join(sorted(used - points))}")
    planned = {s for r in part["implements"] for s in points_of(part, r)}
    if planned and used - planned and not gaps:
        problems.append(f"用到设计没列的接口点：{'、'.join(sorted(used - planned))}")
    if set(declared.owned_tables) != set(owned(part)):
        problems.append(f"owned_tables 和设计不一致：{list(declared.owned_tables)}")
    if set(declared.app.schema_tables) - set(declared.owned_tables):
        problems.append("app.schema_tables 里有不归本件的表")
    needs = set(depend_ids(state, part))
    if not isinstance(raw.get("depends"), list) or set(map(str, raw["depends"])) != needs:
        problems.append(f"depends 须为 {sorted(needs)}：{raw.get('depends')!r}")
    missing = {r.name for r in declared.requires_components} - {n.rsplit("@", 1)[0] for n in needs}
    if missing:
        problems.append(f"缺显式依赖：requires_components 里的 {'、'.join(sorted(missing))} 不在 depends")
    symbols = raw.get("interface")
    if not isinstance(symbols, list) or not symbols or not all(isinstance(s, str) and s for s in symbols):
        problems.append("interface 须列出对外导出的符号")
    allowed = {p["name"] for p in part["params"]}
    if set(declared.column_params) - allowed:
        problems.append(f"column_params 用了设计没列的参数：{sorted(set(declared.column_params) - allowed)}")
    if part["action"] != CREATE:
        fff = raw.get("fff")
        if not isinstance(fff, dict) or type(fff.get("compatible")) is not bool or not fff.get("reason"):
            problems.append("split 和 revise 须写 fff：{compatible: 布尔, reason: 依据}")
    if problems:
        raise PartError("；".join(problems))
    return raw, declared, gaps


def candidate(state, name, raw, artifact, tests):
    part = entry_of(state, name)
    upgrade = part["action"] == REVISE
    compatible = upgrade and raw["fff"]["compatible"]
    block = {"name": name, "version": part["version"], "kind": "component", "schema": 2,
             "files": sorted(artifact), "tests": sorted(tests), "depends": raw["depends"],
             "interface": raw["interface"], "attrs": raw["attrs"],
             "compat": [part["version"] - 1] if compatible else [],
             "replaces": part["base_part"] if upgrade and not compatible else None}
    if EXT in raw:
        block[EXT] = raw[EXT]
    for ref in raw["attrs"].get("implements", []):
        if ref["interface"] == SLOTS:
            block["requires_base"] = {"slots_api": ref["version"], "symbols": ref.get("symbols", [])}
    return block


def ecr_request(state, name, raw, artifact, tests, review):
    """ECR 素材：组件管理器 submit-ecr 认的请求，另附单件 QA 的结论。只写文件，不提交、不登记。"""
    def packed(files):
        return {rel: base64.b64encode(data).decode() for rel, data in files.items()}
    return {"request": {"request_type": "register_block", "candidate_block": candidate(state, name, raw, artifact, tests),
                        "artifact_files": packed(artifact), "test_files": packed(tests),
                        "target_state_change": None, "effectivity": "new_only"},
            "review": review}


# ---------------------------------------------------------------------------
# 查重
# ---------------------------------------------------------------------------

def similar(name, other):
    """为什么算近似；不近似返回空串。"""
    if name == other:
        return "同名"
    ratio = difflib.SequenceMatcher(None, name, other).ratio()
    if ratio >= 0.75:
        return f"名字相似 {ratio:.2f}"
    if name in other or other in name:
        return "名字互相包含"
    a, b = set(name.split("_")), set(other.split("_"))
    return "名字用词相同" if len(a & b) / len(a | b) >= 0.5 else ""


def run_lookup(args):
    """给件名：查这个件的近似件。给 query（这次设计的范围）：设计之前查参考，连同组件库现有的件、规格、
    素材（按族的概览 overview、匹配的件 materials、约定已经参考过多少 coverage）和文件位置 sources 一起给架构师。
    都不给：列出定稿里这一次要做的零件，packaged 表示已经过了 QA、留了零件包。"""
    if not args.part and not args.query:
        return {"make": to_make(args.project)}
    library = Library(args.complib)
    if args.part:
        return lookup_part(args, library)
    if not args.query.strip():
        raise EnvError("lookup 要给 part 或 query")
    words = re.findall(r"[a-z][a-z0-9_]{2,}|[\u4e00-\u9fff]{2,8}", args.query.casefold())
    traces, near = searched(library, list(dict.fromkeys(words))[:12], lambda query, hit: f"检索「{query}」命中")
    rows = [{"part_id": pid, **row} for pid, row in sorted(near.items())]
    parts, titles = load_materials(args.materials)
    overview, matched = material_overview(parts, titles), material_matches(parts, titles, args.query)
    latest = [e for e in library.parts.values() if e.version == library.latest[e.name]]
    result = {"near": list(rows), "catalog": [{"part_id": f"{e.name}@{e.version}", "interface": list(e.interface)} for e in latest],
              "overview": overview, "coverage": material_coverage(parts, args.project), "materials": matched[:MATERIAL_ROWS],
              "sources": {"families_dir": str(args.materials / "families") if parts else "", "spec_file": str(args.spec or "")},
              "spec": spec_view(load_spec(args.spec)[1]) if args.spec else {}, "trace": TRACE}
    if len(matched) > MATERIAL_ROWS:
        result["omitted"] = len(matched) - MATERIAL_ROWS

    def shrink(*lists):
        for rows in lists:
            while rows and size_of(result) > OUTPUT_LIMIT - 1000:
                rows.pop()
                result["omitted"] = result.get("omitted", 0) + 1
    # 放不下时先减参考件，再减接口的签名（sources 的规格文件里有），再减匹配的素材，最后才减素材的统计和概览；规格的名字总在
    shrink(result["near"])
    if size_of(result) > OUTPUT_LIMIT - 1000:
        for face in result["spec"].get("interfaces", {}).values():
            face.pop("signature", None)
    shrink(result["materials"], result["catalog"])
    shrink(result["coverage"], result["overview"])
    # 近似件留全部；素材留实际交给架构师的，matched 是一共匹配到几件
    write_json(args.project / TRACE, {"near": rows, "searches": traces, "materials_dir": str(args.materials or ""),
                                      "overview": result["overview"], "materials": result["materials"],
                                      "matched": len(matched), "omitted": result.get("omitted", 0)})
    return result


def load_materials(folder):
    """从已有项目拆出来的素材：（parts.json 里的全部件, {族名: 中文名}）；没有这个目录就都是空的。"""
    if folder is None or not (folder / "parts.json").is_file():
        return [], {}
    index, titles = folder / "families/index.json", {}
    try:
        parts = [p for p in read_json(folder / "parts.json")["parts"] if p.get("name")]
        if index.is_file():
            titles = {row["family"]: row.get("title", "") for row in read_json(index)["items"]}
    except (KeyError, TypeError, AttributeError) as exc:
        raise EnvError(f"素材的格式不对：{folder}：{exc!r}") from exc
    return parts, titles


def by_family(parts):
    """[(族名, 这一族的件)]：件多的族在前；族里被别的件依赖最多的在前，代表件取前几个。"""
    families, wanted = {}, Counter(dep.rsplit("@", 1)[0] for p in parts for dep in p.get("depends") or [])
    for part in parts:
        families.setdefault(part.get("family") or "", []).append(part)
    return [(family, sorted(members, key=lambda p: -wanted[p["name"]]))
            for family, members in sorted(families.items(), key=lambda pair: -len(pair[1]))]


def material_coverage(parts, project):
    """约定的条目（计划中的也算）在 references 里参考过哪些素材，按族统计。只提示下一步往哪里长，不要求覆盖。"""
    path = project / CONTRACT
    arch = read_json(path).get("architecture") or {} if path.is_file() else {}
    used = {ref.partition("@")[0] for item in arch.get("modules") or [] for ref in item.get("references") or []}
    rows = []
    for family, members in by_family(parts):
        rest = [p["name"] for p in members if p["name"] not in used]
        rows.append({"family": family, "count": len(members), "referenced": len(members) - len(rest), "unreferenced": rest[:3]})
    return rows


def material_overview(parts, titles):
    """全部素材按族的概览。"""
    rows = []
    for family, members in by_family(parts):
        faces = Counter(face for p in members for face in p.get("interfaces") or [])
        samples = members[:3]
        rows.append({"family": family, "summary": titles.get(family) or samples[0].get("summary") or "", "count": len(members),
                     "interfaces": [face for face, _ in faces.most_common(3)], "samples": [p["name"] for p in samples]})
    return rows


def material_matches(parts, titles, query):
    """名字、概要、族名里有 query 的词的素材，每件压成一行，最相关的在前。
    中文没有空格，按相邻两个字切词；越少见的词分量越重，免得「数据」这类词排到前面。"""
    # 每次都会写的套话不拿来匹配；「没有写范围」是加零件入口没给 content 时填的
    text = re.sub("没有写范围|通用|基础|零件|一批|[的和与或及等这先做]", " ", query.casefold())
    words = {*re.findall(r"[a-z][a-z0-9_]{2,}", text),
             *(run[i:i + 2] for run in re.findall(r"[\u4e00-\u9fff]{2,}", text) for i in range(len(run) - 1))}
    texts = [" ".join(filter(None, (p["name"], p.get("summary"), p.get("family"), titles.get(p.get("family"))))).casefold()
             for p in parts]
    scores = [0] * len(parts)
    for word in sorted(words):
        hits = [i for i, content in enumerate(texts) if word in content]
        for i in hits:
            scores[i] += math.log(1 + len(parts) / len(hits))
    best = sorted((i for i, score in enumerate(scores) if score), key=lambda i: -scores[i])
    return [material_row(parts[i]) for i in best]


def material_row(part):
    """素材件的一行；没有参数、没有表的不写这两项。"""
    ext, attrs = part.get("ext") or {}, part.get("attrs") or {}
    tables = [*(attrs.get("owned_tables") or []),
              *(row["table"] for key in ("reads", "writes", "adds_columns") for row in ext.get(key) or [])]
    row = {"name": part["name"], "family": part.get("family", ""), "summary": part.get("summary", ""),
           "interfaces": part.get("interfaces") or [], "params": [p["name"] for p in ext.get("params") or []],
           "tables": list(dict.fromkeys(tables))}
    return {key: value for key, value in row.items() if value or key not in ("params", "tables")}


def to_make(project):
    """只列名字：条目写全了一行放不下，每一件的条目由 lookup 给 part 时带出。"""
    state = load_state(project)
    items = by_name(state)
    return [{"name": name, "kind": items[name]["kind"], "packaged": (project / "parts" / name / REQUEST).is_file()}
            for name in state["make"]]


def size_of(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def searched(library, queries, judge):
    """逐个词检索组件库。返回（检索留痕, {零件号: {source, why, summary}}）；judge 给出算近似的理由，空串不算。"""
    from complib_mgr import search
    traces, near = [], {}
    for query in queries:
        traces.append(asdict(search.search_for_create(library.config, function_query=query, preferred_status="all")))
        for hit in traces[-1]["hits"]:
            why = judge(query, hit)
            if why:
                near[hit["part_id"] or hit["name"]] = {"source": "library", "why": why, "summary": hit["interface_summary"]}
    return traces, near


def lookup_part(args, library):
    state = load_state(args.project)
    part = entry_of(state, args.part)
    name = part["name"]
    # 整名和各个词都查：检索是子串匹配，整名查不到换了说法的件
    queries = dict.fromkeys([name, *(w for w in name.split("_") if len(w) >= 4)])
    traces, near = searched(library, queries, lambda query, hit: similar(name, hit["name"]))
    for part_id, entry in library.parts.items():
        why = similar(name, entry.name)
        if why:
            near.setdefault(part_id, {"source": "library", "why": why, "summary": list(entry.interface)})
    for other, item in by_name(state).items():
        why = similar(name, other) if other != name and item["kind"] == PART else ""
        if why and gate_passed(args.project, other):
            near[part_ref(state, other)] = {"source": "project", "why": why, "summary": [item["responsibility"]]}
    # revise、split 的原件（和它的旧版）本来就知道，不算新发现的近似件
    known = part.get("base_part", "").rsplit("@", 1)[0]
    rows = [{"part_id": pid, **row} for pid, row in sorted(near.items())
            if not known or pid.rsplit("@", 1)[0] != known]
    write_json(args.project / "parts" / name / TRACE, {"near": rows, "searches": traces})
    return {"part": part, "near": rows, "trace": f"parts/{name}/{TRACE}"}


def gate_passed(project, name):
    path = project / "parts" / name / "gate.json"
    return path.is_file() and read_json(path).get("ok") is True


# ---------------------------------------------------------------------------
# 装配实跑
# ---------------------------------------------------------------------------

def base_package(base):
    found = sorted(base.glob("*/slots.py"))
    if len(found) != 1:
        raise EnvError(f"基座 {base} 里须正好有一个 <包>/slots.py，现在有 {len(found)} 个")
    return found[0].parent.name, found[0]


def dependency_files(project, state, library, name):
    """本件的全部上游（本批的和组件库的）：{件名: 制品}。"""
    items, result, roots = by_name(state), {}, set()
    for owner in (name, *upstream(state, name)):
        for dep in items[owner]["depends_on"]:
            if dep in items:
                result[dep] = part_files(project, dep)[0]
            else:
                roots.add(dep)
    for part_id in library.closure(sorted(roots)):
        owner = library.parts[part_id].name
        if owner != name and owner not in result:
            result[owner] = library.files(part_id)[0]
    return result


def write_files(folder, files):
    for rel, data in files.items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def run_assemble(args):
    library, (spec, _) = Library(args.complib), load_spec(args.spec)
    from complib_mgr import conformance, rules, runner
    project, name = args.project, args.part
    state = load_state(project)
    part = entry_of(state, name)
    package, slots = base_package(args.base)
    raw, _, gaps = load_declaration(project, state, name, spec)
    if gaps:
        raise PartError("声明用了规格没有的接口：" + "；".join(gaps))
    artifact, tests, digest = part_files(project, name)
    if f"{name}/__init__.py" not in artifact:
        raise PartError(f"没有 parts/{name}/{name}/__init__.py")
    if not any(TEST_FILE.fullmatch(Path(rel).name) for rel in tests):
        raise PartError(f"parts/{name}/tests/ 里没有合同测试")
    deps = dependency_files(project, state, library, name)
    flat = {rel: data for files in deps.values() for rel, data in files.items()}

    copied = project / "_tmp" / name
    if copied.exists():
        shutil.rmtree(copied)

    def skip(folder, names):
        return [n for n in names if n in JUNK or n in SENSITIVE or n == ".venv" or (Path(folder) / n).is_symlink()]
    shutil.copytree(args.base, copied, ignore=skip)
    # 基座自己的测试和零件无关，只留公共夹具；这里只跑本件的合同测试
    fixture = copied / "tests/conftest.py"
    keep = fixture.read_bytes() if fixture.is_file() else None
    shutil.rmtree(copied / "tests", ignore_errors=True)
    # 散在包里的测试和根目录的冒烟测试也去掉：混进通过数会让没有断言的合同测试看起来过了
    for path in copied.rglob("*.py"):
        if path.name != "conftest.py" and (TEST_FILE.fullmatch(path.name) or path.parent == copied and re.search(
                r"^def test_", path.read_text(encoding="utf-8"), re.M)):
            path.unlink()
    lib =copied / package / "_lib"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "__init__.py").touch()
    for owner in (*deps, name):
        shutil.rmtree(lib / owner, ignore_errors=True)
    write_files(lib, {**flat, **artifact})
    write_files(copied, {**({"tests/conftest.py": keep} if keep is not None else {}), **tests})

    problems = []
    try:
        block = library.registry._parse_entry(Path("<candidate>"), 0, candidate(state, name, raw, artifact, tests))
    except Exception as exc:
        raise PartError(f"声明不能作为组件库条目：{exc}") from exc
    try:
        checked = conformance.verify_component_conformance(
            block, artifact, copied / package / "slots.py", dep_files=flat)
    except conformance.BaseLoadError as exc:
        raise EnvError(f"基座有问题：{exc}") from exc
    problems += [f"接基座核对（{p.kind}）：{p.message}" for p in checked.problems]
    counts, tail = {}, ""
    try:
        result = runner.run_project_tests(copied, timeout_sec=args.test_timeout)
        counts = {k: getattr(result, k) for k in ("passed", "failed", "errors", "skipped")}
        tail = (result.stdout + result.stderr)[-3000:]
        if result.returncode or result.failed or result.errors or result.skipped or not result.passed:
            problems.append(f"合同测试没有全部通过（跳过也算没通过）：{counts}\n{tail}")
        if part["action"] == REVISE and raw["fff"]["compatible"]:
            old = library.parts[part["base_part"]]
            old_tests = library.files(part["base_part"])[1]
            cross = runner.run_artifact_tests(artifact, old_tests, extra_dep_files=flat,
                                              timeout_sec=args.test_timeout) if old_tests else None
            verdict = rules.evaluate_fff(
                old, block, old_symbols=set(old.interface),
                candidate_symbols=conformance.extract_block_exports(artifact, f"{name}/__init__.py").symbols,
                candidate_artifact_shas={k: hashlib.sha256(v).hexdigest() for k, v in artifact.items()},
                cross_test_report=cross)
            if verdict.status != "compatible":
                problems.append("声明写了可互换，但组件管理器判不兼容：" + "；".join(verdict.reasons))
    except runner.RunnerExecutionError as exc:
        # 超时、把 pytest 弄崩是零件的错；沙箱写不了、pytest 起不来是环境的错，不能算进零件的缺陷
        if str(exc).startswith(("写入沙箱失败", "回读沙箱失败", "无法启动")):
            raise EnvError(f"合同测试跑不起来：{exc}") from exc
        problems.append(f"合同测试跑不完：{exc}")
    if part_files(project, name)[2] != digest:
        problems.append("合同测试改动了零件目录")
    write_json(project / "parts" / name / "assemble.json",
               {"ok": not problems, "sha": digest, "tests": counts, "problems": problems, "output": tail})
    return outcome(problems, tests=counts, assembled_dir=f"_tmp/{name}", base_package=package)


def outcome(problems, **extra):
    """问题太多时截到放得下，并写明少列了几条。"""
    shown = []
    for problem in problems:
        if len(json.dumps(shown + [problem], ensure_ascii=False)) > OUTPUT_LIMIT - 3000:
            break
        shown.append(problem)
    if len(shown) < len(problems):
        extra["omitted"] = len(problems) - len(shown)
    return {"problems": shown, **extra, "code": 1 if problems else 0}


# ---------------------------------------------------------------------------
# 门禁
# ---------------------------------------------------------------------------

R_INTERFACE, R_TX, R_TABLE, R_HARD = "只实现声明的接口", "不自开事务", "不建别人的表", "不硬编码实体表列名"
R_CONTEXT, R_ERROR, R_IMPORT, R_PARAM = "读全局状态须声明", "只抛基座异常", "不绕过大件导入子件", "参数名在公共词典"
RULES = (R_INTERFACE, R_TX, R_TABLE, R_HARD, R_CONTEXT, R_ERROR, R_IMPORT, R_PARAM)
GLOBAL_READS = ("flask.g", "flask.session", "flask.request", "flask.current_app", "os.environ", "os.getenv")
ROUTING = {"route", "add_url_rule", "register_blueprint", "before_request", "after_request",
           "teardown_request", "errorhandler", "register_error_handler"}
RESPONSES = {"jsonify", "make_response", "abort", "Response"}
TX_CALLS = {"write_tx", "commit", "rollback", "executescript"}
# 认语句的开头几个词，免得把「update the row …」这类说明文字当 SQL
SQL_START = re.compile(r"\s*(SELECT|INSERT(\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(\s+OR\s+\w+)?\s+\S+\s+SET|"
                       r"DELETE\s+FROM|CREATE|ALTER|DROP|WITH)\b", re.I)
TX_SQL = re.compile(r"\s*(BEGIN(\s+(DEFERRED|IMMEDIATE|EXCLUSIVE|TRANSACTION)\b.*)?|COMMIT(\s+TRANSACTION)?|"
                    r"END\s+TRANSACTION|ROLLBACK\b.*|SAVEPOINT\b.*|RELEASE\s+SAVEPOINT\b.*)\s*;?\s*", re.I | re.S)
TABLE = r"\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?[\"`\[']?(⟦[^⟧]*⟧|(?!IF\b)\w+)"
CREATE_TABLE = re.compile(r"\bCREATE\s+(?:TEMP(?:ORARY)?\s+|VIRTUAL\s+)?TABLE" + TABLE, re.I)
TABLE_USES = re.compile(r"\b(?:FROM|JOIN|INTO|TABLE|UPDATE(?:\s+OR\s+\w+)?(?=\s+\S+\s+SET\b))" + TABLE, re.I)


def dotted(node):
    names = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(names)]) if isinstance(node, ast.Name) else ""


def last(node):
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


class Source:
    """一个源文件的语法树，和规则共用的名字信息。"""

    def __init__(self, path, data):
        self.path = path
        try:
            self.tree = ast.parse(data)
        except (SyntaxError, ValueError) as exc:
            raise PartError(f"{path} 无法解析：{exc}") from exc
        self.nodes = list(ast.walk(self.tree))
        self.functions = [n for n in self.nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]
        self.arguments = set()
        self.defaults = {}      # 参数名 → 出现过的文字默认值
        self.exempt = set()     # 不当硬编码看的节点：文档字符串、参数默认值、__all__、BLOCK_NAME
        self.aliases = {}
        self.constants = {}
        for node in self.nodes:
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    self.exempt.add(id(first.value))
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    self.aliases[a.asname or a.name] = f"{node.module or ''}.{a.name}".strip(".")
        for function in self.functions:
            a = function.args
            positional = a.posonlyargs + a.args
            pairs = list(zip(positional[len(positional) - len(a.defaults):], a.defaults))
            pairs += [(x, d) for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            self.arguments |= {x.arg for x in positional + a.kwonlyargs}
            for arg, default in pairs:
                self.exempt |= {id(n) for n in ast.walk(default)}
                if isinstance(default, ast.Constant) and isinstance(default.value, str):
                    self.defaults.setdefault(arg.arg, set()).add(default.value)
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                target = node.targets[0].id
                if target in ("__all__", "BLOCK_NAME"):
                    self.exempt |= {id(n) for n in ast.walk(node.value)}
                elif isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    self.constants[target] = node.value.value

    def canonical(self, node):
        name = dotted(node)
        head, dot, rest = name.partition(".")
        return self.aliases.get(head, head) + dot + rest if name else ""

    def value(self, node):
        """拼进字符串的一个值：来自参数的写成 ⟦默认值⟧，看不出来的写成 ⟦?⟧，写死的原样。"""
        if isinstance(node, ast.FormattedValue):
            node = node.value
        if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords:
            node = node.args[0]     # 引号、校验之类的小函数包一层
        if isinstance(node, ast.Name):
            if node.id in self.defaults:
                return "⟦" + "|".join(sorted(self.defaults[node.id])) + "⟧"
            if node.id in self.constants and node.id not in self.arguments:
                return self.constants[node.id]
        text = self.render(node)
        return "⟦?⟧" if text is None else text

    def render(self, node):
        """静态拼出字符串；不是字符串返回 None。"""
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.JoinedStr):
            return "".join(self.value(v) if isinstance(v, ast.FormattedValue) else v.value for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.render(node.left), self.render(node.right)
            if left is None and right is None:
                return None
            return (self.value(node.left) if left is None else left) + (self.value(node.right) if right is None else right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            text = self.render(node.left)
            if text is None:
                return None
            values = iter(node.right.elts if isinstance(node.right, ast.Tuple) else [node.right])
            return re.sub(r"%[srd]", lambda m: self.value(next(values, None)), text)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format"):
            text = self.render(node.func.value)
            if text is None:
                return None
            named, count = {k.arg: k.value for k in node.keywords}, iter(range(len(node.args)))

            def fill(match):
                key = match[1]
                index = next(count, None) if key == "" else int(key) if key.isdigit() else None
                if index is not None:
                    return self.value(node.args[index]) if index < len(node.args) else "⟦?⟧"
                return self.value(named.get(key))
            return re.sub(r"\{(\w*)[^{}]*\}", fill, text)
        return None

    def strings(self):
        """（节点, 拼好的文字）；拼接里的零件不再单独给出。"""
        inner = set()
        for node in self.nodes:
            if id(node) in inner or id(node) in self.exempt:
                continue
            text = self.render(node)
            if text is not None:
                if not isinstance(node, ast.Constant):
                    inner |= {id(n) for n in ast.walk(node)}
                    # 拼接里直接写死的整段文字仍要比对名字
                    for part in ast.walk(node):
                        if isinstance(part, ast.Constant) and isinstance(part.value, str) and id(part) not in self.exempt:
                            yield part, part.value, False
                yield node, text, True


def class_fields(node):
    """类体里直接赋值的（名字, 值节点, 语句）；a, b = 1, 2 拆成两项，拆不开的值为 None。"""
    for child in node.body:
        value = getattr(child, "value", None)
        for target in getattr(child, "targets", None) or [getattr(child, "target", None)]:
            pairs = [(target, value)]
            if isinstance(target, (ast.Tuple, ast.List)):
                same = isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts)
                pairs = zip(target.elts, value.elts if same else [None] * len(target.elts))
            for name, item in pairs:
                if isinstance(name, ast.Name):
                    yield name.id, item, child


def registered_errors(sources):
    """经 errors 登记的异常类名：钩子.errors = (类,)、组件类里的 errors = [类]、reg.errors(类)。"""
    names = set()
    for source in sources:
        for node in source.nodes:
            values = []
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = getattr(node, "targets", None) or [node.target]
                if any(isinstance(t, ast.Attribute) and t.attr == "errors" for t in targets):
                    values = [node.value]
            elif isinstance(node, ast.ClassDef):
                values = [value for name, value, _ in class_fields(node) if name == "errors"]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "errors":
                values = node.args
            names |= {source.canonical(n).split(".")[-1] for value in values if value is not None
                      for n in ast.walk(value) if isinstance(n, (ast.Name, ast.Attribute))}
    return names


def temporary_issue(source, node, spec, registered):
    """标了临时的异常类为什么不能放行；可以放行返回空串。"""
    keys, inside = ("code", "http_status"), {id(n) for n in ast.walk(node)}
    found = [(name, value.value if isinstance(value, ast.Constant) else None)
             for name, value, _ in class_fields(node) if name in keys]
    changed = any(isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and n.attr in keys
                  and (id(n) in inside or last(n.value) == node.name) for n in source.nodes)
    got = dict(found)
    if changed or len(found) != 2 or type(got.get("code")) is not str or type(got.get("http_status")) is not int:
        return "的 code、http_status 须在类里直接写成字面量，各写一次，别处不改"
    codes, pair = spec["error_codes"], (got["code"], got["http_status"])
    # 规格里有这个名字就只认它自己那条，不能借别的异常的码
    if pair not in ([codes.get(node.name)] if node.name in spec["errors"] else codes.values()):
        return f"和规格 errors 对不上：code {pair[0]}、http_status {pair[1]}"
    return "" if node.name in registered else "没有经 errors 登记（写 钩子.errors = (类名,)）"


def gate_problems(artifact, part, declared, spec, internal, ext=None):
    """逐条规则检查，返回 [{rule, where, detail}]。规则的依据只来自规格、设计条目和声明（ext 是声明的扩展键）。"""
    from complib_mgr import part_protocol
    problems, seen = [], set()

    def bad(rule, source, node, text):
        row = {"rule": rule, "where": f"{source.path}:{getattr(node, 'lineno', 1)}", "detail": text}
        key = tuple(row.values())
        if key not in seen:
            seen.add(key)
            problems.append(row)

    sources = [Source(path, data) for path, data in sorted(artifact.items()) if path.endswith(".py")]
    interfaces = {r.interface for r in declared.implements}
    slots = {h.slot for h in declared.hooks} | {s for r in declared.implements for s in r.symbols}
    every_point = {p for i in spec["interfaces"].values() for p in i["points"]}
    points = {p for i in interfaces for p in spec["interfaces"].get(i, {"points": []})["points"]}
    app = declared.app
    has_app = bool(app.routes or app.endpoints or app.error_handlers or app.before_request)
    own_tables = {t.casefold() for t in declared.owned_tables}
    tables = {*owned(part), *part["reads"], *part["writes"], *spec["tables"], *spec["entities"]}
    columns = {c["name"] for c in declared.requires_columns} | set(declared.column_params.values())
    params = {p["name"]: p for p in part["params"]}

    for issue in part_protocol.find_forbidden_imports(artifact, internal):
        place, _, text = issue.reason.partition(" ")
        problems.append({"rule": R_IMPORT, "where": place, "detail": f"{text}，它不在 depends_on 里"})

    rows = (ext or {}).get(TEMPORARY)
    marked = {r["name"] for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)
              and isinstance(r.get("name"), str) and r.get("note") == TEMPORARY_NOTE}
    registered = registered_errors(sources)
    temporary = {id(n): (n.name, temporary_issue(s, n, spec, registered))      # 类节点 → （类名, 不放行的原因）
                 for s in sources for n in s.nodes if isinstance(n, ast.ClassDef) and n.name in marked}
    raisable = {*spec["errors"], *(name for name, issue in temporary.values() if not issue)}
    for name in sorted(marked - {name for name, _ in temporary.values()}):
        problems.append({"rule": R_ERROR, "where": "declaration.json", "detail": f"标了临时异常 {name}，代码里没有这个类"})

    for source in sources:
        install = next((n for n in source.tree.body if isinstance(n, ast.FunctionDef) and n.name == "install"), None)
        first = [a.arg for a in install.args.posonlyargs + install.args.args][:1] if install else []
        handlers = {n.name for n in source.nodes if isinstance(n, ast.ExceptHandler) and n.name}

        for node in source.nodes:
            if isinstance(node, ast.Call):
                name = last(node.func)
                if name in TX_CALLS or source.canonical(node.func) == "sqlite3.connect":
                    bad(R_TX, source, node, f"调用了 {name}，写入只用基座传进来的连接")
                if name in RESPONSES:
                    bad(R_ERROR, source, node, f"自己拼响应：{name}")
                if name in ROUTING and not has_app:
                    bad(R_INTERFACE, source, node, f"{name} 没有在声明的 app 里")
                if isinstance(node.func, ast.Attribute) and node.func.attr == "add":
                    receiver = last(node.func.value)
                    slot = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
                    if receiver in first and not isinstance(slot, str):
                        bad(R_INTERFACE, source, node, "插槽名须直接写出来，才能和声明核对")
                    elif isinstance(slot, str) and slot not in slots and (receiver in first or slot in every_point):
                        bad(R_INTERFACE, source, node, f"接了声明里没有的 {slot}")
                if name == "dict":
                    for key in node.keywords:
                        if key.arg in tables | columns:
                            bad(R_HARD, source, node, f"写死了名字 {key.arg}")
            if isinstance(node, (ast.Name, ast.Attribute)) and last(node) == "write_tx":
                bad(R_TX, source, node, "用了 write_tx")
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name.split(".")[-1] == "write_tx":
                        bad(R_TX, source, node, "导入了 write_tx")
                    if isinstance(node, ast.ImportFrom) and alias.name in RESPONSES:
                        bad(R_ERROR, source, node, f"自己拼响应：{alias.name}")
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if last(item.context_expr) in ("conn", "connection", "db"):
                        bad(R_TX, source, node, "with 连接 会自己提交事务")
            if isinstance(node, ast.Attribute) and node.attr == "isolation_level":
                bad(R_TX, source, node, "改了连接的事务方式")
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in first:
                if node.attr != "add" and node.attr not in points:
                    bad(R_INTERFACE, source, node, f"用了声明的接口里没有的 {node.attr}")
            if isinstance(node, ast.ClassDef):
                bases, fields = [last(b) for b in node.bases], ("code", "http_status", "status_code")
                if id(node) in temporary:
                    fields, issue = ("status_code",), temporary[id(node)][1]
                    if issue:
                        bad(R_ERROR, source, node, f"临时异常 {node.name} {issue}")
                elif any(b in spec["errors"] or b.endswith(("Error", "Exception")) for b in bases):
                    bad(R_ERROR, source, node, f"自造异常 {node.name}，临时用的要在声明的 {EXT}.{TEMPORARY} 里标")
                for field, _, child in class_fields(node):
                    if field in fields:
                        bad(R_ERROR, source, child, f"{node.name} 自造错误码")
            if isinstance(node, ast.Raise) and node.exc is not None:
                target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                rethrow = isinstance(target, ast.Name) and target.id in handlers and not isinstance(node.exc, ast.Call)
                name = source.canonical(target).split(".")[-1] or last(target)
                if not rethrow and name not in raisable:
                    bad(R_ERROR, source, node, f"抛了规格没有的异常 {name or '（看不出类型）'}")
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple) and node.value.elts:
                status = node.value.elts[-1]
                if isinstance(status, ast.Constant) and type(status.value) is int and 400 <= status.value <= 599:
                    bad(R_ERROR, source, node, f"自己返回错误状态 {status.value}")
            if isinstance(node, ast.Dict):
                for key in node.keys:
                    if isinstance(key, ast.Constant) and key.value in ("error", "errors"):
                        bad(R_ERROR, source, node, "自己拼错误响应")
            _check_context(source, node, declared, spec, bad)

        for node, text, whole in source.strings():
            if text in tables | columns:
                bad(R_HARD, source, node, f"写死了名字 {text}，要从参数取")
            if not whole:
                continue
            if TX_SQL.fullmatch(text):
                bad(R_TX, source, node, f"自己开关事务：{text.strip()}")
            if not SQL_START.match(text):
                continue
            for name in CREATE_TABLE.findall(text):
                plain = name.strip("⟦⟧")
                if plain == "?" or not {n.casefold() for n in plain.split("|")} <= own_tables:
                    bad(R_TABLE, source, node, "建的表看不出是哪张，表名要直接来自有默认值的参数" if plain == "?"
                        else f"建了不归本件的表 {plain}")
            for name in TABLE_USES.findall(text):
                if not name.startswith("⟦") and not name.lower().startswith("sqlite_"):
                    bad(R_HARD, source, node, f"SQL 里写死了表名 {name}，要从参数取")
            literal_words = set(re.findall(r"\w+", re.sub(r"⟦[^⟧]*⟧", " ", text)))
            for name in sorted(columns & literal_words):
                bad(R_HARD, source, node, f"SQL 里写死了列名 {name}，要从参数取")

    _check_params(sources, part, params, spec, bad)
    return problems


def _check_context(source, node, declared, spec, bad):
    if isinstance(node, ast.Call) and last(node.func) == "getattr" and len(node.args) >= 2 \
            and isinstance(node.args[1], ast.Constant) and dotted(node.args[0]):
        name = f"{source.canonical(node.args[0])}.{node.args[1].value}"
        head = dotted(node.args[0])
    elif isinstance(node, (ast.Attribute, ast.Name)) and isinstance(node.ctx, ast.Load):
        name, head = source.canonical(node), dotted(node).partition(".")[0]
    else:
        return
    if not name:
        return
    known = {read: [c for c, reads in spec["contexts"].items() if read in reads]
             for reads in spec["contexts"].values() for read in reads}
    for read in {*known, *GLOBAL_READS}:
        root, _, tail = read.partition(".")
        # 钩子的上下文参数叫什么都行：ctx.user 也认 c.user
        same = name == read or (root == "ctx" and head in source.arguments
                                and name.partition(".")[2] == tail)
        if not same:
            continue
        if not known.get(read):
            bad(R_CONTEXT, source, node, f"读了 {read}，规格没有对应的上下文")
        elif not set(known[read]) & set(declared.requires_context):
            bad(R_CONTEXT, source, node, f"读了 {read}，requires_context 要写 {'、'.join(known[read])}")


def _check_params(sources, part, params, spec, bad):
    entry = next((s for s in sources if s.path == f"{part['name']}/__init__.py"), None)
    if entry is None:
        return
    functions = [n for n in entry.tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")]
    install = [n for n in functions if n.name == "install"]
    found = {}
    for function in install or functions:
        a = function.args
        positional = a.posonlyargs + a.args
        defaults = dict(zip([x.arg for x in positional][len(positional) - len(a.defaults):], a.defaults))
        defaults.update({x.arg: d for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
        if install:
            if a.vararg or a.kwarg:
                bad(R_PARAM, entry, function, "install 用了 *args 或 **kwargs，参数名看不出来")
            names = [x.arg for x in positional[1:] + a.kwonlyargs]
        else:       # 纯函数件：没有默认值的是要处理的数据，不是配置参数
            names = [x.arg for x in positional + a.kwonlyargs if x.arg in defaults or x.arg in params]
        for name in names:
            found[name] = defaults.get(name)
            if name not in spec["params"]:
                bad(R_PARAM, entry, function, f"参数 {name} 不在规格的公共参数词典里")
            elif name not in params:
                bad(R_PARAM, entry, function, f"参数 {name} 不在设计里")
    for name, param in params.items():
        if name not in found:
            bad(R_PARAM, entry, None, f"设计的参数 {name} 没有实现")
            continue
        try:
            same = found[name] is not None and ast.literal_eval(found[name]) == literal(param["default"])
        except ValueError:
            same = False
        if not same:
            bad(R_PARAM, entry, None, f"参数 {name} 的默认值须直接写成设计的 {param['default']}")


def run_gate(args):
    """给了 review（单件 QA 的结论）就是出零件包：再过一遍门禁，留下 ECR 素材。"""
    library, (spec, _) = Library(args.complib), load_spec(args.spec)
    project, name = args.project, args.part
    state = load_state(project)
    part, spec = entry_of(state, name), effective_spec(spec, state)
    folder = project / "parts" / name
    (folder / REQUEST).unlink(missing_ok=True)      # 零件又过一遍检查，以前的素材就作废
    review = parse_json(args.review, "review") if args.review else None
    if review is not None and review.get("decide") != PASSED:
        raise PartError(f"单件 QA 没有通过，不出零件包：{review.get('decide')!r}")
    raw, declared, gaps = load_declaration(project, state, name, spec)
    if gaps:
        raise PartError("声明用了规格没有的接口：" + "；".join(gaps))
    artifact, tests, digest = part_files(project, name)
    if f"{name}/__init__.py" not in artifact:
        raise PartError(f"没有 parts/{name}/{name}/__init__.py")
    allowed = {name, *(i.rsplit("@", 1)[0] for i in depend_ids(state, part))}
    items = {item["name"] for item in state["modules"] if item["kind"] == PART}
    internal = ({e.name for e in library.parts.values()} | items) - allowed
    problems = gate_problems(artifact, part, declared, spec, internal, raw.get(EXT))
    write_json(folder / "gate.json", {"ok": not problems, "sha": digest, "problems": problems})
    if problems or review is None:
        return outcome(problems, rules=list(RULES))
    write_json(folder / REQUEST, ecr_request(state, name, raw, artifact, tests, review))
    return outcome(problems, package=f"parts/{name}", ecr=f"parts/{name}/{REQUEST}",
                   files=sorted([*artifact, *tests, "declaration.json", TRACE]))


def read_plan(args):
    """要检查的设计：直接给的 plan，或流程记录里最近一次记成 plan 的结果（设计很长，命令行放不下）。"""
    if args.plan:
        return parse_json(args.plan, "plan")
    if args.trace is None:
        raise EnvError("没有给 plan，也没有流程记录")
    for event in reversed(read_json(args.trace).get("events") or []):
        if event.get("record") == "plan" and event.get("status") == "ok" and isinstance(event.get("result"), dict):
            return event["result"]
    raise EnvError(f"流程记录里没有 plan：{args.trace}")


def with_contract(project, plan):
    """加零件：新增条目接到已有约定后面，约定里计划中的件换成这次写全的。返回（合起来的设计, 和已有约定对不上的问题）。"""
    arch = read_json(project / CONTRACT).get("architecture") or {}
    if not isinstance(arch.get("modules"), list) or not all(
            isinstance(m, dict) and m.get("name") and m.get("kind") in KINDS for m in arch["modules"]):
        raise EnvError(f"{CONTRACT} 不是零件设计流程写的约定")
    old, new = by_name(arch), plan.get("modules")
    if not isinstance(new, list) or not new or not all(isinstance(m, dict) and isinstance(m.get("name"), str) for m in new):
        raise PartError("设计里没有 modules，或有条目没有 name")
    problems, added, order = [], {m["name"]: m for m in new}, plan["order"]
    for name, item in added.items():
        before = old.get(name)
        if before is not None and (not is_planned(before) or is_planned(item)):
            problems.append(f"只许新增：{name} 是已有的条目，只有计划中的件可以写全，别的要改就写进 change_requests 交人决定")
            continue
        status = "新增" if before is None else "修改"
        if item.get("status") != status:
            problems.append(f"{name} 的 status 须为 {status}")
        for key in ("kind", "parent", "responsibility") if before else ():
            if item.get(key) != before.get(key):
                problems.append(f"{name} 是约定里计划中的件，写全时 {key} 要照抄约定，一字不改：{before.get(key)!r}")
    kept = [name for name in old if name not in added]      # 这次写全的件可以挪位置：以前没有接口，没有件依赖它
    if len(added) != len(new) or not isinstance(order, list) or sorted(map(str, order)) != sorted([*kept, *added]):
        problems.append("order 要把已有的和新增的条目名各写一次")
    elif [name for name in order if name in kept] != kept:
        problems.append("order 里已有条目的先后不能变")
    elif [name for name in order if name in added] != list(added):      # 流程照 modules 的顺序一件一件做
        problems.append("modules 里的条目在 order 里的先后要和 modules 一致")
    if problems:
        return None, problems
    # 以前几次报过的基座需求接着算
    path = project / GAPS
    needs = [*(read_json(path).get("needs", []) if path.is_file() else arch.get("base_needs", [])), *plan.get("base_needs", [])]
    return {"modules": [added.get(name) or old[name] for name in order], "added": list(added),
            "base_needs": list({(n.get("kind"), n.get("name")): n for n in needs if isinstance(n, dict)}.values())}, []


def run_plan_check(args):
    """设计的静态检查；过了就写定稿 PLAN.json 和基座缺口清单 BASE_GAPS.json。"""
    (spec, _), plan, library, problems = load_spec(args.spec), read_plan(args), Library(args.complib), []
    requests = plan.get("change_requests") or []     # 加零件时要改已有条目的请求：这次不改，交人决定
    if "order" in plan:         # 加零件的格式才有 order
        plan, problems = with_contract(args.project, plan)
        if problems:
            return outcome(problems, gaps=[])
    if isinstance(plan.get("modules"), list):
        plan = {**plan, "modules": [filled(m) for m in plan["modules"]]}
    problems, gaps = plan_problems(plan, spec, library)
    ready = [m["name"] for m in plan["modules"] if m["kind"] == PART and not is_planned(m)]      # 写全的件
    make = [name for name in ready if name in plan.get("added", ready)]
    if not problems:
        def version(name):
            done = args.project / "parts" / name / "declaration.json"
            if name not in make and done.is_file():     # 已经做好的件，版本号照它的声明
                return int(str(read_json(done).get("part_id")).rsplit("@", 1)[-1])
            return library.latest.get(name, 0) + 1
        modules = [{**m, "version": version(m["name"])} if m["name"] in ready else m for m in plan["modules"]]
        needs = plan.get("base_needs", [])
        write_json(args.project / PLAN, {"modules": modules, "make": make, "base_needs": needs})
        (args.project / PLAN).chmod(0o444)
        write_json(args.project / GAPS, {"gaps": gaps, "needs": needs})
        if requests:            # 以前几次加零件留下的请求接着留着，人决定前不删
            path = args.project / CHANGES
            earlier = read_json(path).get("requests", []) if path.is_file() else []
            write_json(path, {"requests": [*earlier, *requests]})
    shown = list(gaps)
    while size_of(shown) > 6000:
        shown.pop()
    return outcome(problems, gaps=shown, gap_count=len(gaps), make=make, change_requests=len(requests))


# ---------------------------------------------------------------------------

COMMANDS = {"plan_check": run_plan_check, "lookup": run_lookup, "assemble": run_assemble, "gate": run_gate}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=list(COMMANDS))
    parser.add_argument("--project", required=True)
    parser.add_argument("--complib", default=str(WORK / "complib_v2/components"))
    parser.add_argument("--base", default=str(WORK / "bp_todo3"))
    parser.add_argument("--spec")
    parser.add_argument("--plan", default="")
    parser.add_argument("--trace", default="")
    parser.add_argument("--part", default="")
    parser.add_argument("--query", default="")
    parser.add_argument("--materials", default=str(MATERIALS))
    parser.add_argument("--review", default="")
    parser.add_argument("--test-timeout", type=float, default=100)
    args = parser.parse_args()
    return report(args, COMMANDS[args.command], spec_needed=args.command != "lookup")


def report(args, work, spec_needed=True):
    """核对路径、执行、打印一行 JSON，返回退出码。part_declare 也用它。"""
    code = 0
    try:
        for field in ("project", "complib", "base", "spec", "materials"):
            value = getattr(args, field, None)
            setattr(args, field, checked_path(value) if value else None)
        trace = getattr(args, "trace", "")
        args.trace = checked_path(trace, (DEMO,)) if trace else None
        checked_project(args.project, [p for p in (MANAGER, args.base, args.complib and args.complib.parent,
                                                   WORK / "complib_v2", args.materials) if p])
        if args.spec is None and spec_needed:
            raise EnvError("没有给 spec")
        result = work(args)
        code = result.pop("code", 0)
        error = "；".join(p if isinstance(p, str) else p["detail"] for p in result.get("problems", []))[:500]
    except PartError as exc:
        code, result, error = 1, {"problems": [str(exc)[:8000]]}, str(exc)[:500]
    except Exception as exc:
        code, result, error = 2, {}, f"{type(exc).__name__}：{exc}"[:4000]
    result = {"ok": not code, "error": error if code else "", "exit_code": code, **result}
    line = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(line) > OUTPUT_LIMIT + 1500:
        code = 2
        line = json.dumps({"ok": False, "exit_code": 2, "error": f"结果太长（{len(line)} 字），流程读不全"}, ensure_ascii=False)
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
