"""零件流程：part_declare 生成的声明和包，新建设计、加零件设计、制作三个入口从头跑到尾（离线假模型，指令真跑）。

组件库用副本，所有产出都在临时目录；引擎的如果、跳转有自己的测试，这里不测。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import contextlib
import copy
import importlib
import io
import json
import os
import shutil
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from dsl.client import ScriptClient
from test_wf_project_meeting import CHECK_DONE, decision, speech
from tools.dsl import DSLEngine
from tools.wf_submit import validate
from verbs.workflow._agents import load_agent

sys.path.insert(0, str(ROOT / "scripts/cmd"))
import part_declare  # noqa: E402

pd = part_declare.pd
LIBRARY = pd.WORK / "complib_v2"
SPEC = {
    "interfaces": {
        "slots": {"version": 2, "slots": ["guard", "accept"], "methods": ["add"], "symbols": ["InvalidInputError"]},
        "pure_function": 1},
    "params": {"column": {"default": "title"}, "table": {"required": True}, "limit": {"default": 30}},
    "errors": {"InvalidInputError": {"code": "INVALID_INPUT", "status": 400},
               "ForbiddenError": {"code": "FORBIDDEN", "status": 403, "provided": "否", "temporary": True}},
    "contexts": {"user.id": {"reads": ["ctx.user"]}}, "tables": [], "entities": []}


# ---------------------------------------------------------------------------
# 样例条目
# ---------------------------------------------------------------------------

def item(name, kind="part", parent="text_mod", **changes):
    empty = {key: [] for key in ("provides", "uses", "implements", "hooks", "columns", "params", "owned_tables",
                                 "reads", "writes", "depends_on", "tests")}
    return {"name": name, "kind": kind, "parent": parent, "action": "create", "responsibility": f"{name} 的分工", **empty, **changes}


def hook(slot, errors=()):
    return {"slot": slot, "name": slot, "signature": f"{slot}(op, ctx, payload)", "returns": "见职责",
            "errors": [{"name": e, "when": "不许做"} for e in errors]}


SLOTS = [{"interface": "slots", "version": 2, "symbols": []}]
STRIP = {"signature": "strip(value, limit=30) -> str", "returns": "整理好的文字",
         "errors": [{"name": "InvalidInputError", "when": "value 不是文字"}]}
USE = [{"ref": "trim_text.strip", **STRIP}]
TRIM = item("trim_text", parent="clean_group", responsibility="去掉首尾空白再截短", provides=[{"name": "strip", **STRIP}],
            implements=[{"interface": "pure_function", "version": 1, "symbols": []}],
            params=[{"name": "limit", "default": "30", "meaning": "最多几个字"}], tests=["空白去掉", "不是文字抛 InvalidInputError"])
LOG = item("row_log", responsibility="登录的人改数据时记一行，没登录不许改", depends_on=["trim_text"], uses=USE, implements=SLOTS,
           hooks=[hook("guard", ["ForbiddenError"])], params=[{"name": "table", "default": "row_log_rows", "meaning": "记到哪张表"}],
           owned_tables=[{"name": "row_log_rows", "columns": ["id INTEGER PRIMARY KEY", "note TEXT"]}], writes=["row_log_rows"],
           tests=["登录了就记一行整理过的文字", "没登录抛 ForbiddenError"])
CAP = item("cap_text", parent="clean_group", status="修改",responsibility="把一列文字整理后改成大写", depends_on=["trim_text"], uses=USE,
           implements=SLOTS, hooks=[hook("accept")], params=[{"name": "column", "default": "title", "meaning": "哪一列"}],
           tests=["这一列变成大写"])
# 新建时它还是计划中的件，加零件时写全成上面那样
CAP_PLANNED = {**{key: CAP[key] for key in ("name", "kind", "parent", "responsibility")}, "detail": "planned", "references": ["memo_trim_fill"]}
NEW = {"summary": "文字零件", "conventions": ["整套约定只有架构师看得到"], "base_needs": [], "risks": [], "open_questions": [],
       "modules": [item("text_mod", "module", ""), item("clean_group", "group"), TRIM, LOG, CAP_PLANNED]}
REQUEST = {"issue": "strip 不能去掉中间的空白", "verdict": "记录待定", "detail": "给 strip 加一个参数", "affected_parts": ["trim_text"]}
ADD = {"summary": "加大写", "modules": [CAP], "order": ["text_mod", "clean_group", "trim_text", "row_log", "cap_text"],
       "base_needs": [], "change_requests": [REQUEST], "risks": [], "open_questions": []}

# ---------------------------------------------------------------------------
# 假工程师写的代码
# ---------------------------------------------------------------------------

STUB = '''import sys
import types

trim_text = types.ModuleType("trim_text")
trim_text.strip = lambda value, limit=30: value.strip()[:limit]
sys.modules["trim_text"] = trim_text
'''
TRIM_FILES = {"trim_text/impl.py": '''from ._links import InvalidInputError


def strip(value, limit=30):
    if not isinstance(value, str):
        raise InvalidInputError("要文字")
    return value.strip()[:limit]
''', "tests/test_strip.py": '''import pytest
import trim_text
from trim_text._links import InvalidInputError


def test_strip():
    assert trim_text.strip("  ab ", 1) == "a"


def test_not_text():
    with pytest.raises(InvalidInputError):
        trim_text.strip(3)
'''}
LOG_FILES = {"row_log/impl.py": '''from ._links import ForbiddenError, strip


def schema(*, table="row_log_rows"):
    return [f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY, note TEXT)"]


def setup(slots, *, table="row_log_rows"):
    return None


def make_guard(*, table="row_log_rows"):
    def guard(op, ctx, payload):
        if ctx.user is None:
            raise ForbiddenError()
        ctx.conn.execute(f"INSERT INTO {table} (note) VALUES (?)", (strip(payload["note"]),))
    return guard
''', "tests/conftest.py": STUB, "tests/test_row_log.py": '''import sqlite3
from types import SimpleNamespace

import pytest
import row_log


def ready(user):
    conn = sqlite3.connect(":memory:")
    for statement in row_log.SCHEMA_STATEMENTS:
        conn.execute(statement)
    slots = []
    row_log.install(SimpleNamespace(add=lambda slot, fn: slots.append((slot, fn))))
    assert slots[0][0] == "guard"
    return SimpleNamespace(user=user, conn=conn), slots[0][1]


def test_logged():
    ctx, guard = ready("u1")
    guard("update", ctx, {"note": " a "})
    assert ctx.conn.execute("SELECT note FROM row_log_rows").fetchall() == [("a",)]


def test_forbidden():
    ctx, guard = ready(None)
    with pytest.raises(row_log.ForbiddenError):
        guard("update", ctx, {"note": "a"})
    assert guard.errors == (row_log.ForbiddenError,)
'''}
# 写死了表名，也没有整理文字：本件测试和门禁都过不了
LOG_WRONG = {**LOG_FILES, "row_log/impl.py": LOG_FILES["row_log/impl.py"].replace(
    'f"INSERT INTO {table}', '"INSERT INTO row_log_rows').replace('strip(payload["note"])', 'payload["note"]')}
CAP_FILES = {"cap_text/impl.py": '''from ._links import strip


def setup(slots, *, column="title"):
    return None


def make_accept(*, column="title"):
    def accept(op, ctx, payload):
        return {**payload, column: strip(payload[column]).upper()}
    return accept
''', "tests/conftest.py": STUB, "tests/test_cap_text.py": '''from types import SimpleNamespace

import cap_text


def test_upper():
    hooks = {}
    cap_text.install(SimpleNamespace(add=hooks.__setitem__), "name")
    assert hooks["accept"]("create", None, {"name": " ab "}) == {"name": "AB"}
'''}


def impl(name, files, issues=()):
    """假工程师的一次回复：交记录之前把文件写到 parts/<件>/ 下。"""
    return {"status": "完成", "summary": f"做了 {name}", "changes": [], "error_handling": [], "open_issues": [],
            "verification": {"executed": True, "method": "python -m pytest tests", "result": "过"},
            "need_architect": list(issues)}, name, files


def qa(part, decide="通过"):
    good = "满足" if decide == "通过" else "不满足"
    return {"decide": decide, "summary": "看过了", "checked": [{"item": "职责", "result": "满足", "evidence": "impl.py:1"}],
            "test_points": [{"point": p, "test": "test_x", "assertion": "assert x == 1", "breaks_when": "返回别的值", "result": good}
                            for p in part["tests"]],
            "deviations": [], "not_verified": [], **({} if decide == "通过" else {"task": "补上断言具体结果的测试"})}


class Client(ScriptClient):
    offline = True

    def __init__(self, project, replies):
        super().__init__(replies)
        self.project = project

    def _next(self):
        assert self._i < len(self.replies), "剧本用完了"
        reply = super()._next()
        if isinstance(reply, tuple):
            reply, name, files = reply
            assert (self.project / "parts" / name / name / "impl.py").is_file(), "工程师动手之前骨架已经放好"
            for rel, text in files.items():
                pd.write_text(self.project / "parts" / name / rel, text)
        return reply


# ---------------------------------------------------------------------------

@contextlib.contextmanager
def bench():
    """流程目录、组件库的临时副本，和指向本工作树脚本的命令表。"""
    (ROOT / "workflow_demo/work").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wf-part-", dir=ROOT / "workflow_demo/work") as folder:
        base = Path(folder)
        demo = base / "demo"
        shutil.copytree(ROOT / "workflow_demo", demo, ignore=shutil.ignore_patterns("work", "runs", "__pycache__"))
        shutil.copytree(LIBRARY / "components", base / "library/components", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("STATE.json", "PARTS.json"):
            shutil.copy2(LIBRARY / name, base / "library" / name)
        pd.write_json(base / "spec.json", SPEC)
        pd.write_json(base / "materials/parts.json", {"parts": [{"name": "memo_trim_fill", "family": "entity_data", "summary": "整理备注文字"}]})
        table = json.loads((ROOT / "tools/cmd_table.json").read_text())
        for command in table["commands"]:
            if command["name"].startswith("part_"):
                command["cwd"] = str(demo)
                command["steps"] = [s.replace("${AGENT_MCP_ROOT}/scripts/cmd/", f"{ROOT}/scripts/cmd/") for s in command["steps"]]
        pd.write_json(base / "commands.json", table)
        with patch.dict(os.environ, {"CMD_TABLE": str(base / "commands.json"), "CMD_HOME": str(base / "cmd")}):
            yield SimpleNamespace(base=base, demo=demo, project=demo / "work/parts1", spec=base / "spec.json",
                                  complib=base / "library/components")


def flow(b, entry, replies, content="做几个整理文字的零件"):
    """跑一个入口，返回（流程记录里的任务事件, 每次调模型的提示词, CONTRACT.json）。"""
    client = Client(b.project, replies)
    engine = DSLEngine(client=client, workdir=b.demo, verbs_root=ROOT / "verbs", verbose=False)
    engine.vars.update(content=content, project="parts1", spec=str(b.spec), complib=str(b.complib),
                       materials=str(b.base / "materials"), review_attendees="REVIEWER_GPT")
    engine.run_file(entry)
    assert client._i == len(replies), "剧本没有用完"
    events = json.loads(Path(engine.vars["workflow_trace"]).read_text())["events"]
    tasks = [e for e in events if e["type"] == "task"]
    for task in tasks:
        if "command" in task:
            assert_ascii(task["result"]["data"] or {})
    return tasks, [c["prompt"] for c in client.calls], json.loads((b.project / "CONTRACT.json").read_text())


def assert_ascii(value):
    if isinstance(value, dict):
        assert all(key.isascii() for key in value), list(value)
    for child in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        assert_ascii(child)


def names(tasks):
    return [t["name"] for t in tasks if "command" not in t]


def frozen(tasks):
    """定稿以后（第一次检查通过之后）没有再产出 plan 的步骤。"""
    done = max(i for i, t in enumerate(tasks) if t["name"] == "设计检查")
    assert tasks[done]["result"]["状态"] == "成功" and all(t["record"] != "plan" for t in tasks[done:])


def package(b, name):
    root = b.project / "parts" / name
    request = json.loads((root / "ecr_request.json").read_text())
    block = request["request"]["candidate_block"]
    assert request["review"]["decide"] == "通过" and block["name"] == name
    assert {f"{name}/__init__.py", f"{name}/impl.py", f"{name}/_links.py"} <= set(request["request"]["artifact_files"])
    assert request["request"]["test_files"] and (root / "declaration.json").is_file() and (root / "search_trace.json").is_file()


MEETING = [speech("没问题", agree=True), CHECK_DONE, decision([])]


def test_new_and_add():
    with bench() as b:
        # 没有约定就不做：先跑设计
        engine = DSLEngine(client=Client(b.project, []), workdir=b.demo, verbs_root=ROOT / "verbs", verbose=False)
        engine.vars.update(project="parts1", spec=str(b.spec), complib=str(b.complib))
        engine.run_file("run_part_make.zs")
        assert engine.halted["status"] == "失败" and "先跑设计" in engine.halted["reason"]

        engine.vars["project"] = "parts1"
        card = load_agent(engine, "PART_ARCHITECT")
        assert card["agentic"]["allowed_tools"] == ["Read", "Glob", "Grep"] and "# 设计通用零件库" in card["system"]

        # 新建设计：跑完约定就定下，还没做任何件
        tasks, prompts, designed = flow(b, "run_part_new.zs", [NEW, *MEETING])
        assert names(tasks) == ["零件设计", "评审发言", "评审判断", "评审结论"]
        assert tasks[1]["role"] == "PART_ARCHITECT" and "memo_trim_fill" in prompts[0]      # 素材目录一路传到架构师
        frozen(tasks)
        assert designed["architecture"] == NEW and designed["warnings"] == [] and designed["contract_notes"] == []
        assert not (b.project / "parts").exists()
        gaps = json.loads((b.project / "BASE_GAPS.json").read_text())["gaps"]
        assert [(g["kind"], g["name"], g["parts"]) for g in gaps] == [("error", "ForbiddenError", ["row_log"])]

        # 制作：第二件写错退回一次，约定确认只补充说明
        ruling = {"decisions": [{"issue": "没说空文字记不记", "verdict": "补充说明", "detail": "空文字也记一行",
                                 "affected_parts": ["row_log", "cap_text"]}]}
        tasks, prompts, contract = flow(b, "run_part_make.zs", [
            impl("trim_text", TRIM_FILES), qa(TRIM),
            impl("row_log", LOG_WRONG, ["没说空文字记不记"]), ruling, impl("row_log", LOG_FILES), qa(LOG)])
        assert names(tasks) == ["零件实现", "单件QA", "零件实现", "约定确认", "零件实现", "单件QA"]
        # 工程师和 QA 只拿自己这一件的条目
        for index in (0, 1):
            assert TRIM["responsibility"] in prompts[index] and "row_log" not in prompts[index]
        for index in (2, 4, 5):
            assert LOG["responsibility"] in prompts[index] and TRIM["responsibility"] not in prompts[index]
        assert all("整套约定只有架构师看得到" not in prompts[i] and "clean_group" not in prompts[i] for i in (2, 4, 5))
        assert "整套约定只有架构师看得到" in prompts[3]
        # 退回时带着测试和门禁的缺陷，还有架构师的补充说明
        assert "写死了表名 row_log_rows" in prompts[4] and "test_logged" in prompts[4] and "空文字也记一行" in prompts[4]
        assert json.dumps(contract["architecture"]) == json.dumps(designed["architecture"])
        assert contract["contract_notes"] == [{"module": "row_log", **ruling}]
        for name in ("trim_text", "row_log"):
            package(b, name)
        assert not (b.project / "parts/cap_text").exists()           # 计划中的件不做

        # 再跑一次制作：做完的件全跳过，不调模型，约定和零件都不变
        def files():
            return {p: p.read_bytes() for n in ("trim_text", "row_log") for p in (b.project / "parts" / n).rglob("*") if p.is_file()}
        made = files()
        tasks, prompts, again = flow(b, "run_part_make.zs", [])
        assert [t["name"] for t in tasks] == ["要做的条目"] and prompts == [] and files() == made
        assert all(again[key] == contract[key] for key in ("architecture", "contract_notes"))

        # 加零件设计：没写范围，把计划中的件写全；第一版漏了 order 里的这一件，检查退回；已有的件不动
        tasks, prompts, added = flow(b, "run_part_add.zs", [{**ADD, "order": ADD["order"][:-1]}, *MEETING, ADD], content="")
        assert names(tasks) == ["加零件设计", "评审发言", "评审判断", "评审结论", "检查修改"]
        frozen(tasks)
        assert LOG["responsibility"] in prompts[0] and "只许新增" in prompts[0]        # 设计看得到已有约定
        assert "没有写范围" in prompts[0] and '"count": 1, "referenced": 1, "unreferenced": []' in prompts[0]
        old = added["architecture"]["modules"]
        assert old[:4] == NEW["modules"][:4] and old[4] == {k: v for k, v in CAP.items() if k != "status"}
        # 要改已有件的请求：按涉及的零件记进 contract_notes，另有清单 CHANGE_REQUESTS.json 等人决定
        assert added["contract_notes"] == [*contract["contract_notes"], {"module": "trim_text", "decisions": [REQUEST]}]
        assert json.loads((b.project / "CHANGE_REQUESTS.json").read_text()) == {"requests": [REQUEST]}
        assert not (b.project / "parts/cap_text").exists()

        # 制作只做这次写全的件，QA 退回一次
        tasks, prompts, final = flow(b, "run_part_make.zs", [
            impl("cap_text", CAP_FILES), qa(CAP, "需修改"), impl("cap_text", CAP_FILES), qa(CAP)])
        assert names(tasks) == ["零件实现", "单件QA", "零件实现", "单件QA"]
        for prompt in prompts:
            assert CAP["responsibility"] in prompt and TRIM["responsibility"] not in prompt
            assert "row_log" not in prompt.replace("空文字也记一行", "").replace('"affected_parts": ["row_log", "cap_text"]', "")
            assert "空文字也记一行" in prompt                                           # 以前的裁决里和这一件有关的
        assert "补上断言具体结果的测试" in prompts[2]
        assert all(final[key] == added[key] for key in ("architecture", "contract_notes"))
        assert files() == made
        package(b, "cap_text")


def test_declare():
    """生成的声明过 load_declaration，包能导入，重新生成时认出用到的异常和上下文。"""
    with bench() as b:
        plan = copy.deepcopy(NEW)
        run(b, "part_design.py", pd.main, "plan_check", "--plan", json.dumps(plan, ensure_ascii=False))
        state = pd.load_state(b.project)
        spec = pd.effective_spec(pd.load_spec(b.spec)[0], state)
        for name in ("trim_text", "row_log"):
            data = run(b, "part_declare.py", part_declare.main, "--part", name)
            assert data["files"] == ["declaration.json", *(f"{name}/{f}.py" for f in ("__init__", "_links", "impl"))]
        with patch.object(sys, "path", [str(b.project / "parts/trim_text"), str(b.project / "parts/row_log"), *sys.path]):
            package = importlib.import_module("row_log")
        assert package.ForbiddenError().http_status == 403 and "row_log_rows" in package.SCHEMA_STATEMENTS[0]
        pd.write_text(b.project / "parts/row_log/row_log/impl.py", LOG_FILES["row_log/impl.py"].replace(
            "import ForbiddenError", "import InvalidInputError, ForbiddenError"))
        data = run(b, "part_declare.py", part_declare.main, "--part", "row_log")
        assert data["base_errors"] == ["InvalidInputError"] and data["contexts"] == ["user.id"]
        raw, declared, gaps = pd.load_declaration(b.project, state, "row_log", spec)
        assert not gaps and declared.requires_context == ("user.id",) and declared.owned_tables == ("row_log_rows",)
        assert raw["depends"] == ["trim_text@1"] and raw["ext"]["temporary_errors"][0]["name"] == "ForbiddenError"


def run(b, script, main, *args):
    out = io.StringIO()
    with patch.object(sys, "argv", [script, *args, "--project", str(b.project), "--spec", str(b.spec), "--complib", str(b.complib)]), \
            contextlib.redirect_stdout(out):
        code = main()
    data = json.loads(out.getvalue().splitlines()[-1])
    assert code == 0, data
    assert_ascii(data)
    return data


def test_formats_ascii():
    def keys(schema):
        if isinstance(schema, dict):
            yield from schema.get("properties", {})
        for child in schema.values() if isinstance(schema, dict) else schema if isinstance(schema, list) else ():
            yield from keys(child)
    files = sorted((ROOT / "workflow_demo/formats").glob("part_*.json"))
    assert len(files) == 4
    for path in files:
        assert all(key.isascii() for key in keys(json.loads(path.read_text()))), path.name
    # 只有计划中的零件能少写；没标 planned 的照旧要写全，模块不能标 planned
    for name, extra in (("part_architecture", {}), ("part_plan", {"status": "新增"})):
        schema = json.loads((ROOT / f"workflow_demo/formats/{name}.json").read_text())["properties"]["modules"]["items"]
        entry = {**CAP_PLANNED, **extra}
        assert validate(schema, entry) == []
        assert validate(schema, {**entry, "kind": "module"}) and validate(schema, {**entry, "detail": "full"})


if __name__ == "__main__":
    for case in (test_formats_ascii, test_declare, test_new_and_add):
        case()
        print("  ✓", case.__name__)
    print("零件流程：全部通过")
