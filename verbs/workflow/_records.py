# -*- coding: utf-8 -*-
"""编排语句「写记录 <目录> <变量名>」：把变量当前值（结构化）写成 <目录>/<运行记录名>/<步号>.json。

步号是这条语句执行前最近一个已完成节点的步号；目录必须在工作目录的 work/ 里；
只在第一次执行到时写（回放时由 _workflow.py 判断后跳过），同名文件直接覆盖。
"""
import importlib.util
import json
import os
import re
from pathlib import Path

from tools.dsl_core import DSLError

_WF_TOOLS = Path(__file__).resolve().parents[2] / "scripts/cmd/wf_tools.py"
_VAR = re.compile(r"[^\W\d]\w*(?:\.\w+)*")


def _sensitive():
    spec = importlib.util.spec_from_file_location("_wf_tools_for_records", _WF_TOOLS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SENSITIVE


def check_var(name):
    if not _VAR.fullmatch(name or ""):
        raise DSLError(f"写记录后面写变量名（如 subdone），不带花括号；收到的是：{str(name)[:40]}")


def target(workdir, folder, run_name, step):
    """返回要写的文件路径；目录越出 work/ 、含 ..、像凭证文件名都报错。"""
    folder = str(folder).strip()
    if not folder or ".." in Path(folder).parts:
        raise DSLError(f"写记录的目录不能为空或含 ..：{folder}")
    root = Path(workdir).resolve()
    work = root / "work"
    path = (work.parent / folder / run_name / f"{step}.json").resolve()
    if work.resolve() not in path.parents:
        raise DSLError(f"写记录的目录要在工作目录的 work/ 里：{folder}")
    if _sensitive().search(path.relative_to(root).as_posix()):
        raise DSLError(f"写记录的路径像凭证文件，没有写入：{folder}")
    return path


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)
