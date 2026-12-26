"""基础零件通用指令的单测：设计检查、查重、装配实跑、门禁。

组件库用副本，基座只读（指令自己复制临时副本），所有产出都在临时目录。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
from concurrent.futures import ProcessPoolExecutor
from unittest.mock import patch

from tools import cmd

ROOT = Path(__file__).resolve().parents[2]
WORK = Path(__file__).resolve().parents[2] / "workflow_demo/work"
REAL_LIBRARY = WORK / "complib_v2"
BASE = WORK / "bp_todo3"

_loader = importlib.util.spec_from_file_location("part_design", ROOT / "scripts/cmd/part_design.py")
pd = importlib.util.module_from_spec(_loader)
_loader.loader.exec_module(pd)
sys.path.insert(0, str(WORK / "complib_mgr"))

SPEC = {
    "interfaces": {
        "slots": {"version": 2, "slots": ["guard", "accept", "scope", "before_write", "after_write", "present"],
                  "methods": ["add", "register_immutable"],
                  "symbols": ["NotFoundError", "InvalidInputError", "ConfigError"]},
        "pure_function": 1},
    "params": {"column": "列名", "table": "表名", "limit": "上限"},
    "errors": ["NotFoundError", "InvalidInputError", "ConfigError"],
    "contexts": {"user.id": {"reads": ["ctx.user"]}},
    "tables": ["todo"], "entities": ["todo"]}


# ---------------------------------------------------------------------------
# 造数据
# ---------------------------------------------------------------------------

def planned(name, **changes):
    return {"name": name, "kind": "part", "parent": "text_mod", "action": "create", "responsibility": f"{name} 的职责",
            "provides": [], "uses": [], "implements": [{"interface": "slots", "version": 2, "symbols": []}],
            "hooks": [{"slot": "accept", "name": "accept", "signature": "accept(op, ctx, payload)",
                       "returns": "改好的 payload", "errors": []}],
            "columns": [], "params": [param("column", "title")], "owned_tables": [], "reads": [], "writes": [],
            "depends_on": [], "tests": ["去掉首尾空白"], **changes}


def param(name, default):
    return {"name": name, "default": default, "meaning": name}


def level(name, kind="module", parent=""):
    """模块、零件组条目：只表示层次。"""
    return planned(name, kind=kind, parent=parent, implements=[], hooks=[], params=[], tests=[])


def revised(name, base_part, action="revise"):
    return planned(name, action=action, base_part=base_part, fff={"compatible": False, "reason": "换了行为"})


def plan_of(*parts):
    return {"summary": "一套", "modules": [level("text_mod"), *parts], "base_needs": []}


def code_of(name, version=1, body="value.strip()"):
    return f'''"""{name}：整理一列文字。"""
BLOCK_NAME = "{name}"
BLOCK_VERSION = {version}


def make_accept(column="title"):
    def accept(op, ctx, payload):
        out = dict(payload)
        value = out.get(column)
        if isinstance(value, str):
            out[column] = {body}
        return out
    return accept


def install(slots, column="title"):
    slots.add("accept", make_accept(column))
'''


def contract_of(name):
    return f'''import importlib

try:
    part = importlib.import_module("py._lib.{name}")
except ImportError:
    part = importlib.import_module("{name}")


def test_strip():
    assert part.make_accept("note")("create", None, {{"note": " a "}}) == {{"note": "a"}}


def test_other_value_untouched():
    assert part.make_accept("note")("create", None, {{"note": 3}}) == {{"note": 3}}
'''


def declaration_of(name, version=1, depends=(), attrs=None, **extra):
    return {"part_id": f"{name}@{version}", "summary": name, "depends": list(depends),
            "interface": ["make_accept", "install"],
            "attrs": {"implements": [{"interface": "slots", "version": 2, "symbols": []}],
                      "hooks": [{"slot": "accept", "name": "accept"}], **(attrs or {})}, **extra}


def write_part(project, name, declaration=None, code=None, tests=None):
    root = project / "parts" / name
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    (root / "declaration.json").write_text(json.dumps(declaration or declaration_of(name)))
    (root / name / "__init__.py").write_text(code or code_of(name))
    (root / "tests/test_contract.py").write_text(tests or contract_of(name))


def tree(folder):
    return {str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


class Bench:
    """临时目录里的组件库副本、规格和项目；run 直接跑指令脚本的 main。"""

    def __init__(self, base):
        self.base = base
        self.library = base / "library"
        self.library.mkdir()
        shutil.copytree(REAL_LIBRARY / "components", self.library / "components",
                        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        for name in ("STATE.json", "PARTS.json"):
            shutil.copy2(REAL_LIBRARY / name, self.library / name)
        self.complib = self.library / "components"
        self.spec = base / "interface_spec.json"
        self.spec.write_text(json.dumps(SPEC, ensure_ascii=False))
        self.project = base / "project"

    def run(self, command, code=0, **options):
        argv = ["part_design.py", command, "--project", str(options.pop("project", self.project)),
                "--spec", str(options.pop("spec", self.spec)), "--complib", str(self.complib),
                "--materials", str(options.pop("materials", self.base / "no_materials"))]
        for key, value in options.items():
            argv += [f"--{key}", value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)]
        out = io.StringIO()
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            got = pd.main()
        data = json.loads(out.getvalue().splitlines()[-1])
        assert got == code and data["exit_code"] == code, (command, options, data)
        assert all(key.isascii() for key in data), data
        return data

    def start(self, plan):
        """直接写下指令要读的定稿 PLAN.json：零件带版本号。"""
        latest = pd.Library(self.complib).latest
        modules = [{**m, "version": latest.get(m["name"], 0) + 1} if m["kind"] == "part" else m for m in plan["modules"]]
        pd.write_json(self.project / "PLAN.json", {"modules": modules, "make": [m["name"] for m in modules], "base_needs": []})

    def state(self):
        return json.loads((self.project / "PLAN.json").read_text())


@contextlib.contextmanager
def bench():
    with tempfile.TemporaryDirectory(prefix="part-design-", dir=ROOT / "workflow_demo/work") as folder:
        yield Bench(Path(folder))


# ---------------------------------------------------------------------------
# 命令表、规格、设计
# ---------------------------------------------------------------------------

def test_command_table():
    table = json.loads((ROOT / "tools/cmd_table.json").read_text())
    commands = {c["name"]: c for c in table["commands"]}
    names = {"part_plan_check", "part_lookup", "part_assemble", "part_gate", "part_declare"}
    assert names <= set(commands) and names <= set(table["callers"]["workflow"]["allow"])
    good = {"part_plan_check": {"spec": "work/s.json", "plan": "{}"}, "part_lookup": {"part": "a"},
            "part_assemble": {"spec": "work/s.json", "part": "a"}, "part_gate": {"spec": "work/s.json", "part": "a"},
            "part_declare": {"spec": "work/s.json", "part": "a"}}
    for name in sorted(names):
        command = commands[name]
        assert command["steps"][0].startswith("${AGENT_MCP_ROOT}/.venv/bin/python ")
        script = "part_declare.py" if name == "part_declare" else "part_design.py"
        assert f"scripts/cmd/{script}" in command["steps"][0]
        for project in ("/etc/x", str(WORK / ".git/x"), str(WORK / "a/.claude/x"), "work/../../x"):
            with tempfile.TemporaryDirectory(dir=ROOT / "workflow_demo/work") as home, \
                    patch.dict(os.environ, {"CMD_HOME": home, "CMD_TABLE": str(ROOT / "tools/cmd_table.json")}):
                result = cmd.run_as("workflow", name, {**good[name], "project": project})
            assert result["status"] == "rejected", (name, project, result)


def test_protected_directories():
    with bench() as b:
        for project in (REAL_LIBRARY, REAL_LIBRARY / "x", WORK / "complib_mgr/x", BASE, b.library / "x", WORK, b.base):
            data = b.run("plan_check", 2, project=project, plan=plan_of(planned("trim_text")))
            assert data["error"], project
        assert not (REAL_LIBRARY / "x").exists()


def test_spec_forms():
    with bench() as b:
        path = b.base / "INTERFACE_SPEC.md"
        block = "```json\n" + json.dumps(SPEC, ensure_ascii=False) + "\n```\n"
        path.write_text("# 规格\n```json\n{\"例子\": 1}\n```\n" + block)
        assert pd.load_spec(path)[0] == pd.load_spec(b.spec)[0]
        for text in ("# 没有机读部分", block + block):
            path.write_text(text)
            assert "正好有一个" in b.run("plan_check", 2, spec=path, plan=plan_of(planned("trim_text")))["error"]
        listed = {**SPEC, "interfaces": [{"name": "slots", "version": 2, "symbols": ["accept"]}],
                  "params": [{"name": "column"}, "table"]}
        path = b.base / "listed.json"
        path.write_text(json.dumps(listed))
        spec = pd.load_spec(path)[0]
        assert spec["params"] == ["column", "table"] and spec["interfaces"]["slots"]["points"] == ["accept"]
        path.write_text(json.dumps({**SPEC, "params": []}))
        assert "params" in b.run("plan_check", 2, spec=path, plan=plan_of(planned("trim_text")))["error"]


def test_plan_check():
    with bench() as b:
        final, table = b.project / "PLAN.json", [param("table", "job_runs")]
        a, c = planned("trim_text"), planned("cap_text", depends_on=["trim_text"])
        owner = planned("job_log", owned_tables=[{"name": "job_runs", "columns": ["id INTEGER"]}], writes=["job_runs"], params=table)
        strip = {"signature": "strip(value) -> str", "returns": "文字", "errors": []}
        giver = planned("trim_text", provides=[{"name": "strip", **strip}])

        def caller(**changes):
            return planned("cap_text", depends_on=["trim_text"], uses=[{"ref": "trim_text.strip", **strip, **changes}])
        for plan in (plan_of(a, c), plan_of(planned("trim_text", depends_on=["stamp@2"])), plan_of(revised("stamp", "stamp@2")),
                     plan_of(revised("half_stamp", "stamp@2", "split")), plan_of(giver, caller()),
                     plan_of(owner, planned("job_view", reads=["job_runs"], depends_on=["job_log"], params=table))):
            assert b.run("plan_check", plan=plan)["problems"] == []
            assert [m["name"] for m in b.state()["modules"]] == [m["name"] for m in plan["modules"]]
        assert not final.stat().st_mode & 0o222         # 定稿只读
        final.unlink()
        bad = [
            (plan_of(c, a), "依赖顺序错"),
            (plan_of(a, a), "同名冲突"),
            (plan_of(planned("trim_text", parent="ghost")), "parent 须是清单里的"),
            (plan_of(a, level("empty_group", "group", "text_mod")), "没有往下展开到零件"),
            (plan_of(giver, caller(signature="strip(text) -> str")), "签名不一致"),
            (plan_of(owner, planned("job_view", reads=["job_runs"], params=table)), "缺显式依赖"),
            (plan_of(owner, planned("job_copy", owned_tables=[{"name": "JOB_RUNS", "columns": ["id"]}])), "同名冲突"),
            (plan_of(planned("job_view", reads=["job_runs"])), "不能写死表名"),
            (plan_of(planned("trim_text", depends_on=["ghost"])), "既不在清单里也不在组件库"),
            (plan_of(planned("trim_text", depends_on=["trim_text"])), "依赖顺序错"),
            (plan_of(planned("trim_text", depends_on=["cap_text"]), c), "依赖顺序错"),
            (plan_of(planned("trim_text", params=[param("colour", "red")])), "公共参数词典"),
            (plan_of(planned("Trim")), "件名非法"),
            (plan_of(planned("trim_text", tests=[])), "合同测试要点"),
            (plan_of(planned("trim_text", implements=[])), "实现的接口"),
            (plan_of(planned("trim_text", base_part="stamp@2")), "base_part 须为空"),
            (plan_of(revised("stamp", "stamp@1")), "同名最新版"),
            (plan_of(revised("ghost", "ghost@1")), "不在组件库"),
            (plan_of(revised("stamp", "stamp@2", "split")), "件名不能和原件一样"),
            ({"summary": "", "modules": []}, "没有 modules"),
            (plan_of({**planned("trim_text"), "reads": "todo"}), "须为列表"),
        ]
        for plan, text in bad:
            data = b.run("plan_check", 1, plan=plan)
            assert text in "；".join(data["problems"]), (text, data)
        assert not final.exists()                       # 不合格不写定稿
        # 规格没有的接口是基座缺口，不是设计写错；清单留在项目目录
        gap = planned("trim_text", implements=[*a["implements"], {"interface": "scheduled_job", "version": 1, "symbols": []}])
        b.run("plan_check", plan=plan_of(gap))
        rows = json.loads((b.project / "BASE_GAPS.json").read_text())["gaps"]
        assert [(r["kind"], r["name"], r["parts"]) for r in rows] == [("interface", "scheduled_job", ["trim_text"])]


def outlined(name, **changes):
    """计划中的件：只有层级、名字和职责。"""
    return {"name": name, "kind": "part", "parent": "text_mod", "detail": "planned", "responsibility": f"{name} 的职责", **changes}


def test_planned_parts():
    """计划中的件过检查、不进 make；加零件时能写全，只是名字、层级、职责不能改；没写全就不能用它。"""
    with bench() as b:
        def check(code, *modules, order):
            plan = {"summary": "加", "modules": list(modules), "order": order, "base_needs": []}
            return "；".join(b.run("plan_check", code, plan=plan)["problems"])
        arch = plan_of(planned("trim_text"), outlined("cap_text"), level("later_group", "group", "text_mod"),
                       outlined("pad_text", parent="later_group"))
        assert b.run("plan_check", plan=arch)["make"] == ["trim_text"] == b.state()["make"]
        assert "计划中的件" in b.run("lookup", 2, part="cap_text")["error"]
        assert "不是零件" in b.run("plan_check", 1, plan=plan_of(planned("trim_text"), outlined("odd", kind="group"), outlined("x", parent="odd")))["error"]
        pd.write_json(b.project / "CONTRACT.json", {"architecture": arch})
        order = [m["name"] for m in arch["modules"]]
        full = planned("cap_text", status="修改")
        assert check(0, full, order=order) == "" and b.state()["make"] == ["cap_text"]
        assert [m.get("version") for m in b.state()["modules"]] == [None, 1, 1, None, None]
        # 用到后面计划中的件：一起写全，自己挪到它后面
        moved = ["text_mod", "trim_text", "later_group", "pad_text", "cap_text"]
        pad = planned("pad_text", status="修改", parent="later_group")
        assert check(0, pad, {**full, "depends_on": ["pad_text"]}, order=moved) == "" and b.state()["make"] == ["pad_text", "cap_text"]
        for changes, text in (({"parent": "later_group"}, "parent 要照抄约定"), ({"responsibility": "改了"}, "responsibility 要照抄约定"),
                              ({"name": "caps_text"}, "status 须为 新增"), ({"status": "新增"}, "status 须为 修改"), ({"detail": "planned"}, "只许新增")):
            assert text in check(1, {**full, **changes}, order=order), changes
        assert "只许新增" in check(1, planned("trim_text", status="修改"), order=order)
        uses = [{"ref": "pad_text.pad", "signature": "pad(value) -> str", "returns": "文字", "errors": []}]
        assert "uses 指向计划中的件 pad_text.pad" in check(1, {**full, "uses": uses}, order=order)
        assert "依赖 pad_text 是计划中的件" in check(1, {**full, "depends_on": ["pad_text"]}, order=order)


def test_plan_check_uses():
    """uses 只能指向本套的零件：组件库里真有这个件、也写了依赖，照样退回。"""
    with bench() as b:
        assert "get_conn" in pd.Library(b.complib).parts["flask_app@1"].interface
        for ref, depends in (("flask_app.get_conn", ["flask_app@1"]), ("flask_app.get_conn", []), ("ghost.strip", [])):
            name = ref.partition(".")[2]
            uses = [{"ref": ref, "signature": f"{name}() -> object", "returns": "见名字", "errors": []}]
            data = b.run("plan_check", 1, plan=plan_of(planned("trim_text", depends_on=depends, uses=uses)))
            assert len(data["problems"]) == 1 and f"本套以外的 {ref}" in data["problems"][0], data


# ---------------------------------------------------------------------------
# 查重、声明
# ---------------------------------------------------------------------------

def test_lookup():
    with bench() as b:
        b.start(plan_of(planned("trim_text"), planned("trim_text_v"), planned("owner_scopes"),
                        revised("stamp", "stamp@2")))
        data = b.run("lookup", part="trim_text")
        assert data["near"] == [] and data["part"] == pd.entry_of(b.state(), "trim_text")
        trace = json.loads((b.project / "parts/trim_text/search_trace.json").read_text())
        assert trace["searches"][0]["function_query"] == "trim_text" and trace["searches"][0]["trace_sha"]
        near = b.run("lookup", part="owner_scopes")["near"]
        assert {r["part_id"] for r in near} == {"owner_scope@1", "owner_scope@2"}
        assert b.run("lookup", part="stamp")["near"] == []          # revise 的原件不算新发现
        assert b.run("lookup", part="trim_text_v")["near"] == []    # 本项目的件过了门禁才算
        pd.write_json(b.project / "parts/trim_text/gate.json", {"ok": True})
        near = b.run("lookup", part="trim_text_v")["near"]
        assert [(r["part_id"], r["source"]) for r in near] == [("trim_text@1", "project")]
        b.run("lookup", 2, part="ghost")
        # 都不给：这一次要做的条目，留了零件包的标出来（只过门禁不算）
        pd.write_json(b.project / "parts/owner_scopes/ecr_request.json", {})
        rows = b.run("lookup")["make"]
        assert [(r["name"], r["kind"]) for r in rows] == [(m["name"], m["kind"]) for m in b.state()["modules"]]
        assert [r["name"] for r in rows if r["packaged"]] == ["owner_scopes"]
        # 设计之前按需求文字查：连同现有的件和规格一起给，也留痕
        data = b.run("lookup", query="给每行记上 stamp")
        assert "stamp@2" in {r["part_id"] for r in data["near"]} & {r["part_id"] for r in data["catalog"]}
        assert set(data["spec"]["interfaces"]) == set(SPEC["interfaces"]) and (b.project / "search_trace.json").is_file()
        assert data["overview"] == data["materials"] == []          # 没有素材目录不报错


def test_lookup_materials():
    def material(name, family, summary, **more):
        return {"name": name, "family": family, "summary": summary, "interfaces": ["compute@1"], "depends": [], "attrs": {}, "ext": None, **more}

    def ascii_keys(value):
        children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        return (not isinstance(value, dict) or all(k.isascii() for k in value)) and all(map(ascii_keys, children))
    with bench() as b:
        folder = b.base / "materials"
        history = material("order_history_log", "record_versioning", "订单改动记一条修订历史", interfaces=["slots@2"],
                           attrs={"owned_tables": ["order_log"]},
                           ext={"params": [{"name": "keep_days"}], "reads": [{"table": "orders"}, {"table": "order_log"}]})
        others = [material("tax_calc", "finance", "算税额"), material("rate_table", "finance", "存税率"),
                  material("bill_calc", "finance", "算账单", depends=["rate_table@1"])]
        pd.write_json(folder / "parts.json", {"parts": [history, *others]})
        pd.write_json(folder / "families/index.json", {"items": [{"family": "finance", "title": "财务结算"}]})
        data = b.run("lookup", query="通用的修订历史零件", materials=folder)
        assert ascii_keys(data) and "omitted" not in data
        assert data["overview"] == [
            {"family": "finance", "summary": "财务结算", "count": 3, "interfaces": ["compute@1"], "samples": ["rate_table", "tax_calc", "bill_calc"]},
            {"family": "record_versioning", "summary": history["summary"], "count": 1, "interfaces": ["slots@2"], "samples": ["order_history_log"]}]
        assert data["materials"] == [{"name": "order_history_log", "family": "record_versioning", "summary": history["summary"],
                                      "interfaces": ["slots@2"], "params": ["keep_days"], "tables": ["order_log", "orders"]}]
        assert data["sources"] == {"families_dir": str(folder / "families"), "spec_file": str(b.spec)}
        trace = json.loads((b.project / "search_trace.json").read_text())
        assert trace["overview"] == data["overview"] and trace["materials"] == data["materials"]
        # 约定的条目参考过哪些素材，按族统计；计划中的件写的也算，素材里没有的名字不算
        pd.write_json(b.project / "CONTRACT.json", {"architecture": plan_of(
            planned("trim_text", references=["rate_table", "ghost"]), outlined("cap_text", references=["tax_calc", "rate_table"]))})
        data = b.run("lookup", query="没有写范围", materials=folder)
        assert data["materials"] == [] and data["coverage"] == [
            {"family": "finance", "count": 3, "referenced": 2, "unreferenced": ["bill_calc"]},
            {"family": "record_versioning", "count": 1, "referenced": 0, "unreferenced": ["order_history_log"]}]
        # 太长就减匹配的件，概览留着；减了几件记在 omitted
        many = [material(f"history_{i}", "record_versioning", "修订历史" + "长" * 1000) for i in range(50)]
        pd.write_json(folder / "parts.json", {"parts": [*many, *others]})
        data = b.run("lookup", query="修订历史", materials=folder)
        assert pd.size_of(data) <= pd.OUTPUT_LIMIT and 0 < len(data["materials"]) < pd.MATERIAL_ROWS
        assert data["omitted"] >= 50 - len(data["materials"]) and len(data["overview"]) == 2
        trace = json.loads((b.project / "search_trace.json").read_text())
        assert trace["materials"] == data["materials"] and (trace["matched"], trace["omitted"]) == (50, data["omitted"])


def check(b, name, declaration, code=0):
    write_part(b.project, name, declaration)
    return b.run("gate", code, part=name)


def test_declaration_problems():
    with bench() as b:
        b.start(plan_of(planned("trim_text"), planned("cap_text", depends_on=["trim_text", "stamp@2"]),
                        revised("stamp", "stamp@2")))
        good = ["trim_text@1", "stamp@2"]
        assert check(b, "cap_text", declaration_of("cap_text", depends=good))["problems"] == []
        slots = {"interface": "slots", "version": 2}
        for name, declaration, text in (
                ("cap_text", declaration_of("cap_text", 2, good), "part_id"),
                ("cap_text", declaration_of("cap_text", depends=["trim_text@1"]), "depends"),
                ("cap_text", declaration_of("cap_text", depends=good, attrs={"notes": 1}), "不认的键"),
                ("cap_text", declaration_of("cap_text", depends=good, attrs={"hooks": [{"slot": "accept"}]}), "协议"),
                ("cap_text", declaration_of("cap_text", depends=good, attrs={"owned_tables": ["x"]}), "owned_tables"),
                ("cap_text", declaration_of("cap_text", depends=good, attrs={"column_params": {"colour": "x"}}), "colour"),
                ("cap_text", declaration_of("cap_text", depends=good,
                                            attrs={"requires_components": [{"name": "owner_scope"}]}), "缺显式依赖"),
                ("cap_text", declaration_of("cap_text", depends=good, attrs={
                    "hooks": [{"slot": "guard", "name": "g"}]}), "设计没列的接口点"),
                ("cap_text", declaration_of("cap_text", depends=good, attrs={
                    "implements": [slots, {"interface": "pure_function", "version": 1}]}), "和设计不一致"),
                ("stamp", declaration_of("stamp", 3), "fff")):
            data = check(b,name, declaration, 1)
            assert text in data["problems"][0], (text, data)
        missing = declaration_of("cap_text", depends=good)
        missing["interface"] = []
        assert "interface" in check(b,"cap_text", missing, 1)["problems"][0]
        # 规格里没有的接口、插槽：基座缺口，不算声明写错
        for attrs in ({"implements": [slots, {"interface": "scheduled_job", "version": 1}]},
                      {"implements": [{"interface": "slots", "version": 3}]},
                      {"hooks": [{"slot": "on_tick", "name": "tick"}]}):
            data = check(b, "cap_text", declaration_of("cap_text", depends=good, attrs=attrs), 1)
            assert "规格没有的接口" in data["problems"][0], data


EXT = {"params": [{"name": "column", "type": "str", "required": False, "default": "title"}], "form": "compute",
       "provides_interfaces": [{"interface": "job_handler", "version": 1, "signature": "handle(ctx)"}],
       "adds_columns": [{"table": "todo", "column": "note", "type": "TEXT", "default": None}]}


def test_ext_is_kept():
    """扩展字段在顶层 ext：过声明检查，入库条目原样带着；放进 attrs 仍不认。"""
    from complib_mgr import registry
    with bench() as b:
        b.start(plan_of(planned("owner_scopes")))
        assert check(b,"owner_scopes", declaration_of("owner_scopes", ext=EXT))["problems"] == []
        spec, state = pd.load_spec(b.spec)[0], b.state()
        raw = pd.load_declaration(b.project, state, "owner_scopes", spec)[0]
        assert raw["ext"] == EXT
        block = pd.candidate(state, "owner_scopes", raw, {}, {})
        assert block["ext"] == EXT and set(block["attrs"]) == {"implements", "hooks"}
        assert registry._parse_entry(Path("x"), 0, block).raw["ext"] == EXT
        # 没写 ext 的件，条目里也没有这个键
        assert "ext" not in pd.candidate(state, "owner_scopes", declaration_of("owner_scopes"), {}, {})
        for key, value in EXT.items():
            data = check(b,"owner_scopes", declaration_of("owner_scopes", attrs={key: value}), 1)
            assert "不认的键" in data["problems"][0] and key in data["problems"][0], data
        for wrong in ([], None, "x"):
            assert "ext 须为对象" in check(b,"owner_scopes", declaration_of("owner_scopes", ext=wrong), 1)["problems"][0]


# ---------------------------------------------------------------------------
# 装配实跑
# ---------------------------------------------------------------------------

def test_assemble():
    with bench() as b:
        before = tree(b.library)
        b.start(plan_of(planned("trim_text"), planned("cap_text", depends_on=["trim_text", "stamp@2"]),
                        revised("stamp", "stamp@2")))
        write_part(b.project, "trim_text")
        data = b.run("assemble", part="trim_text")
        assert data["tests"] == {"passed": 2, "failed": 0, "errors": 0, "skipped": 0}, (
            data, (b.project / "parts/trim_text/assemble.json").read_text())
        copied = b.project / "_tmp/trim_text"
        assert (copied / "py/_lib/trim_text/__init__.py").is_file() and not (copied / "tests/test_integration.py").exists()
        assert not (copied / ".venv").exists()
        # 依赖（本批的和组件库的）一起装进副本
        write_part(b.project, "cap_text", declaration_of("cap_text", depends=["trim_text@1", "stamp@2"]), tests=contract_of(
            "cap_text") + "\n\ndef test_deps():\n    import py._lib.trim_text, py._lib.stamp as s\n    assert s.BLOCK_VERSION == 2\n")
        assert b.run("assemble", part="cap_text")["tests"]["passed"] == 3

        def bad(text, name="trim_text", **files):
            write_part(b.project, name, **files)
            data = b.run("assemble", 1, part=name)
            assert text in "\n".join(data["problems"]), data
        bad("没有全部通过", code=code_of("trim_text", body="value"))
        bad("没有全部通过", tests="import pytest\n\n\ndef test_x():\n    pytest.skip('以后')\n")
        bad("没有全部通过", tests="X = 1\n")
        bad("BLOCK_VERSION", code=code_of("trim_text", 2))
        bad("未导出", declaration={**declaration_of("trim_text"), "interface": ["install", "ghost"]})
        bad("改动了零件目录", tests=contract_of("trim_text") + f'''

def test_touch():
    open({str(b.project / "parts/trim_text/trim_text/extra.py")!r}, "w").close()
''')
        (b.project / "parts/trim_text/trim_text/extra.py").unlink()
        # 用基座异常的件：函数里延迟导入，副本里能实跑
        write_part(b.project, "trim_text", code=code_of("trim_text").replace(
            "        return out\n", "        if value == 'bad':\n            from ...slots import InvalidInputError\n"
            "            raise InvalidInputError('bad')\n        return out\n"), tests=contract_of("trim_text") + '''

def test_error():
    import pytest
    from py.slots import InvalidInputError
    with pytest.raises(InvalidInputError):
        part.make_accept("note")("create", None, {"note": "bad"})
''')
        assert b.run("assemble", part="trim_text")["tests"]["passed"] == 3
        assert b.run("gate", part="trim_text")["problems"] == []
        # 升修订自称可互换：拿原件的合同测试实跑，行为变了就不成立
        bad("判不兼容", "stamp", declaration=declaration_of("stamp", 3, fff={"compatible": True, "reason": "一样"}),
            code=code_of("stamp", 3), tests=contract_of("stamp"))
        write_part(b.project, "stamp", declaration_of("stamp", 3, fff={"compatible": False, "reason": "换了行为"}),
                   code_of("stamp", 3), contract_of("stamp"))
        b.run("assemble", part="stamp")
        # 缺文件是零件的错，基座不对是环境的错
        shutil.rmtree(b.project / "parts/trim_text/tests")
        b.run("assemble", 1, part="trim_text")
        (b.base / "empty").mkdir()
        b.run("assemble", 2, part="trim_text", base=str(b.base / "empty"))
        from complib_mgr import runner
        write_part(b.project, "trim_text")
        for text, code in (("写入沙箱失败 x: 磁盘满", 2), ("无法启动 pytest: 权限", 2), ("pytest 超时（100s）", 1)):
            with patch.object(runner, "run_project_tests", side_effect=runner.RunnerExecutionError(text)):
                b.run("assemble", code, part="trim_text")
        assert tree(b.library) == before


# ---------------------------------------------------------------------------
# 门禁：每条规则都有通过和不通过的例子
# ---------------------------------------------------------------------------

HEAD = 'BLOCK_NAME = "log_rows"\nBLOCK_VERSION = 1\n'
TABLE = param("table", "log_rows_t")


def gate(code, attrs=None, extra=None, internal=("sqlite_store",), **part):
    """只跑静态规则，返回不过的规则名。"""
    from complib_mgr.part_protocol import parse_declaration
    declared = declaration_of("log_rows", attrs={
        "owned_tables": ["log_rows_t"], "requires_columns": [
            {"name": "owner_ref", "type": "整数", "required": True, "access": "read"}], **(attrs or {})})
    entry = planned("log_rows", **{"params": [TABLE], "owned_tables": [{"name": "log_rows_t", "columns": ["id INTEGER"]}],
                                   "reads": ["todo"], **part})
    files = {"log_rows/__init__.py": (HEAD + code).encode(), **(extra or {})}
    spec = {"interfaces": {"slots": {"version": 2, "points": sorted(
        {p for key in ("slots", "methods", "symbols") for p in SPEC["interfaces"]["slots"][key]})}},
        "params": sorted(SPEC["params"]), "errors": SPEC["errors"], "contexts": {"user.id": ["ctx.user"]},
        "tables": ["todo"], "entities": ["todo"]}
    problems = pd.gate_problems(files, entry, parse_declaration("log_rows@1", declared["attrs"]), spec, set(internal))
    return sorted({p["rule"] for p in problems}), problems


def expect(rule, code, **options):
    rules, problems = gate(code, **options)
    assert rule in rules, (rule, code, problems)


def allow(code, **options):
    rules, problems = gate(code, **options)
    assert rules == [], (code, problems)


INSTALL = 'def install(slots, table="log_rows_t"):\n    slots.add("accept", lambda op, ctx, p: p)\n'


def hook(body, args='table="log_rows_t"'):
    lines = "".join(f"        {line}\n" for line in body.splitlines())
    return f'def install(slots, {args}):\n    def accept(op, ctx, payload):\n{lines}    slots.add("accept", accept)\n'


def test_gate_interface():
    allow(INSTALL)
    allow('def install(slots, table="log_rows_t"):\n    slots.register_immutable(table)\n')
    expect(pd.R_INTERFACE, INSTALL.replace('"accept"', '"guard"'))
    expect(pd.R_INTERFACE, INSTALL + '\n\ndef helper(s, fn):\n    s.add("present", fn)\n')
    expect(pd.R_INTERFACE, INSTALL.replace('"accept"', "table"))
    expect(pd.R_INTERFACE, INSTALL + "    slots.freeze()\n")
    expect(pd.R_INTERFACE, INSTALL + "\n\ndef web(bp):\n    bp.add_url_rule('/x')\n")
    allow(INSTALL + "\n\ndef web(bp):\n    bp.add_url_rule('/x')\n", attrs={"app": {"routes": [["GET", "/x"]]}})


def test_gate_transaction():
    allow(hook('ctx.conn.execute(f"INSERT INTO {table} DEFAULT VALUES")\nreturn payload'))
    for body in ("ctx.conn.commit()", "ctx.conn.rollback()", 'ctx.conn.execute("BEGIN IMMEDIATE")',
                 'ctx.conn.execute("COMMIT")', 'ctx.conn.execute("SAVEPOINT a")', "with ctx.conn:\n    pass",
                 "from ...db import write_tx", "db.write_tx(1)", 'ctx.conn.executescript("SELECT 1")',
                 'import sqlite3\nsqlite3.connect("x")', "ctx.conn.isolation_level = None"):
        expect(pd.R_TX, hook(body))
    allow('"""不调用 commit()，也不写 BEGIN。"""\n' + INSTALL)     # 说明文字不算


def test_gate_tables():
    make = 'ctx.conn.execute({})\nreturn payload'
    allow(hook(make.format('f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER)"')))
    allow(hook(make.format('"CREATE TABLE %s (id INTEGER)" % table')))
    allow(hook(make.format('"CREATE TABLE {} (id INTEGER)".format(table)')))
    allow(hook(make.format('"CREATE TABLE " + table + " (id INTEGER)"')))
    other = 'table="other_t"'
    expect(pd.R_TABLE, hook(make.format('f"CREATE TABLE {table} (id INTEGER)"'), other))
    expect(pd.R_TABLE, hook(make.format('"CREATE TABLE IF NOT EXISTS %s (id INTEGER)" % (table,)'), other))
    expect(pd.R_TABLE, hook(make.format('"create temp table other_t (id INTEGER)"')))
    expect(pd.R_TABLE, hook(make.format('f"CREATE TABLE {payload} (id INTEGER)"')))     # 看不出是哪张表


def test_gate_hardcoded():
    allow(hook('ctx.conn.execute(f"SELECT {column} FROM {table} WHERE id = ?")\nreturn payload[column]',
               'table="log_rows_t", *, column="owner_ref"'), params=[TABLE, param("column", "owner_ref")])
    allow(INSTALL + '\n\nNOTE = "update the row, or select one from the list"\n')
    allow(hook('ctx.conn.execute("SELECT name FROM sqlite_master")'))
    for body in ('ctx.conn.execute("SELECT id FROM todo")', 'ctx.conn.execute("UPDATE todo SET a = 1")',
                 'ctx.conn.execute("DELETE FROM log_rows_t")', 'ctx.conn.execute(f"SELECT owner_ref FROM {table}")',
                 'return payload["owner_ref"]', "return dict(owner_ref=1)", 'return ctx.entity == "todo"',
                 'ctx.conn.execute("SELECT id FROM " + "todo")'):
        expect(pd.R_HARD, hook(body))
    expect(pd.R_HARD, 'NAME = "todo"\n' + hook('ctx.conn.execute(f"SELECT id FROM {NAME}")'))


def test_gate_context():
    declared = {"requires_context": ["user.id"]}
    allow(hook("return ctx.user.id"), attrs=declared)
    allow(hook("return ctx.now"))
    for body in ("return ctx.user.id", 'return getattr(ctx, "user")'):
        expect(pd.R_CONTEXT, hook(body))
    expect(pd.R_CONTEXT, hook("return c.user").replace("ctx", "c"))
    for body in ("from flask import g\nreturn g.x", "import flask\nreturn flask.session", "import os\nreturn os.environ"):
        expect(pd.R_CONTEXT, hook(body), attrs=declared)      # 规格没有对应的上下文，声明了别的也不行


def test_gate_errors():
    allow(hook('from ...slots import InvalidInputError\nraise InvalidInputError("x")'))
    allow(hook('from ...slots import NotFoundError as Missing\nraise Missing("x")'))
    allow(hook("try:\n    return payload\nexcept KeyError as exc:\n    raise exc"))
    allow(hook("try:\n    return payload\nexcept KeyError:\n    raise"))
    for body in ('raise ValueError("x")', 'raise make("x")', "return {'error': 'x'}", "return 'x', 409",
                 "from flask import jsonify\nreturn jsonify(1)", "import flask\nflask.abort(404)"):
        expect(pd.R_ERROR, hook(body))
    expect(pd.R_ERROR, "class MineError(Exception):\n    pass\n\n\n" + INSTALL)
    expect(pd.R_ERROR, 'class Mine:\n    code = "MINE"\n\n\n' + INSTALL)


FORBIDDEN = '''class ForbiddenError(Exception):
    code = "FORBIDDEN"
    http_status = 403

    def __init__(self, message="forbidden"):
        super().__init__(message)
        self.message = message


'''


def test_gate_temporary_errors():
    """统一异常 G2 落地前：声明里标了临时、code 和 http_status 与规格一致、经 errors 登记的自定义异常放行。"""
    note = "临时，G2 落地后替换"
    marked = [{"name": "ForbiddenError", "note": note}]
    register = "    accept.errors = (ForbiddenError,)\n"
    body = code_of("trim_text").replace(
        "        return out\n", "        if value == 'bad':\n            raise ForbiddenError()\n        return out\n").replace(
        "    return accept\n", register + "    return accept\n")
    good = body.replace("def make_accept", FORBIDDEN + "def make_accept")
    status = "    http_status = 403\n"
    upstream = good.replace("ForbiddenError", "UpstreamError")
    errors = [*SPEC["errors"], {"name": "ForbiddenError", "code": "FORBIDDEN", "http_status": 403},
              {"name": "UpstreamError", "code": "UPSTREAM_ERROR", "status": 502}]
    with bench() as b:
        b.spec.write_text(json.dumps({**SPEC, "errors": errors}, ensure_ascii=False))
        b.start(plan_of(planned("trim_text")))
        helper = b.project / "parts/trim_text/trim_text/errs.py"

        def check(code, rows, text=""):
            write_part(b.project, "trim_text", declaration_of("trim_text", ext={"temporary_errors": rows}), code)
            problems = b.run("gate", 1 if text else 0, part="trim_text")["problems"]
            assert {p["rule"] for p in problems} == ({pd.R_ERROR} if text else set()), problems
            assert text in "；".join(p["detail"] for p in problems), (text, problems)

        check(good, marked)
        check(good.replace('    code = "FORBIDDEN"\n' + status, '    code, http_status = "FORBIDDEN", 403\n'), marked)
        check(good.replace("ForbiddenError", "NeedLoginError"), [{"name": "NeedLoginError", "note": note}])   # 类名可以不同
        check(upstream.replace('"FORBIDDEN"', '"UPSTREAM_ERROR"').replace("403", "502"),
              [{"name": "UpstreamError", "note": note}])
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text(FORBIDDEN)                                              # 类写在件内另一个文件里
        check("from .errs import ForbiddenError\n" + body, marked)
        helper.unlink()
        # 没标，或标得不对
        for rows in ([], None, "ForbiddenError", ["ForbiddenError"], [{"name": "ForbiddenError"}],
                     [{"name": "ForbiddenError", "note": "长期用"}], [{"name": ["ForbiddenError"], "note": note}]):
            check(good, rows, "自造异常 ForbiddenError")
        check(good, [*marked, {"name": "GhostError", "note": note}], "GhostError")  # 标了但代码里没有
        # code、http_status 和规格对不上
        for code in (good.replace('"FORBIDDEN"', '"NO_ENTRY"'), good.replace("403", "401"), good.replace("403", "502")):
            check(code, marked, "和规格 errors 对不上")
        check(upstream, [{"name": "UpstreamError", "note": note}], "和规格 errors 对不上")   # 规格有这个名字，却用了别人的码
        # 看不出最终是什么值
        for code in (good.replace(status, ""), good.replace("403", "int('403')"),
                     good.replace(status, status + "    http_status = 500\n"),
                     good.replace("        self.message", "        self.code = 'MINE'\n        self.message"),
                     good + "\n\nForbiddenError.http_status = 500\n"):
            check(code, marked, "字面量")
        check(good.replace(register, ""), marked, "没有经 errors 登记")
        # 标了一个，不等于别的也放行；响应格式仍不能自造
        check(good + "\n\nclass OtherError(Exception):\n    pass\n", marked, "自造异常 OtherError")
        check(good.replace("raise ForbiddenError()", "return {'error': 'x'}"), marked, "自己拼错误响应")
        # 规格 errors 只有名字、没写 code：没法核对，不放行，也不能借别条的码
        other = {"name": "NeedLoginError", "code": "FORBIDDEN", "http_status": 403}
        for listed in (["ForbiddenError"], ["ForbiddenError", other]):
            b.spec.write_text(json.dumps({**SPEC, "errors": [*SPEC["errors"], *listed]}))
            check(good, marked, "和规格 errors 对不上")


def test_gate_imports():
    allow("from . import helper\nimport json\n" + INSTALL, extra={"log_rows/helper.py": b"X = 1\n"})
    allow(hook("from .. import sqlite_store\nreturn payload"), internal=())      # 写进 depends 的件不在内部包里
    expect(pd.R_IMPORT, "import sqlite_store\n" + INSTALL)
    expect(pd.R_IMPORT, hook("from .. import sqlite_store\nreturn payload"))
    expect(pd.R_IMPORT, hook('import importlib\nimportlib.import_module("py._lib.sqlite_store")'))


def test_gate_params():
    limit = param("limit", "30")
    allow(INSTALL.replace('"log_rows_t"', '"log_rows_t", limit=30'), params=[TABLE, limit])
    expect(pd.R_PARAM, INSTALL.replace('"log_rows_t"', '"log_rows_t", limit=31'), params=[TABLE, limit])
    expect(pd.R_PARAM, INSTALL, params=[TABLE, limit])                                   # 设计有，没实现
    expect(pd.R_PARAM, INSTALL.replace('"log_rows_t"', '"log_rows_t", limit=30'))        # 实现了，设计没有
    expect(pd.R_PARAM, INSTALL.replace('"log_rows_t"', '"log_rows_t", colour=1'))        # 不在词典
    expect(pd.R_PARAM, INSTALL.replace('"log_rows_t"', '"log_rows_t", **kw'))
    pure = 'def clip(text, limit=30):\n    return text[:limit]\n'                        # 纯函数件：数据参数不查词典
    allow(pure, params=[limit])
    expect(pd.R_PARAM, pure.replace("limit", "most"), params=[])


def test_gate_command():
    with bench() as b:
        b.start(plan_of(planned("trim_text"), planned("cap_text", depends_on=["trim_text"])))
        write_part(b.project, "trim_text")
        assert b.run("gate", part="trim_text")["rules"] == list(pd.RULES)
        assert json.loads((b.project / "parts/trim_text/gate.json").read_text())["ok"] is True
        write_part(b.project, "trim_text", code="import cap_text\n" + code_of("trim_text"))
        assert "cap_text" in b.run("gate", 1, part="trim_text")["error"]          # 本批没声明依赖的件也不能导入
        write_part(b.project, "trim_text", code="def install(:\n")
        assert "无法解析" in b.run("gate", 1, part="trim_text")["error"]
        write_part(b.project, "cap_text", declaration_of("cap_text", depends=["trim_text@1"]),
                   "from .. import trim_text\n" + code_of("cap_text"))
        b.run("gate", part="cap_text")
        (b.project / "parts/cap_text/cap_text/link.py").symlink_to(b.spec)
        assert "符号链接" in b.run("gate", 1, part="cap_text")["error"]


def _one(name):
    globals()[name]()
    return name


def run():
    names = [n for n in globals() if n.startswith("test_")]
    with ProcessPoolExecutor(max_workers=4) as pool:
        jobs = {name: pool.submit(_one, name) for name in names}
        failed = []
        for name, job in jobs.items():
            error = job.exception()
            print(("  ✗ " if error else "  ✓ ") + name)
            if error:
                failed.append((name, error))
    for name, error in failed:
        print(f"\n== {name}\n{error.__cause__ or ''}\n{type(error).__name__}: {error}")
    if failed:
        raise SystemExit(f"基础零件指令：{len(failed)}/{len(names)} 个用例失败")
    print(f"基础零件指令：{len(names)} 个用例全部通过")


if __name__ == "__main__":
    run()
