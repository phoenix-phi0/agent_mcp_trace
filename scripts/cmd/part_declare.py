"""零件的格式文件：照定稿 PLAN.json 里的一个零件条目生成，不用人写。

写 work/{project}/parts/<件>/ 下的：
- declaration.json：组件管理器认的声明；用到的基座异常和上下文从代码里认出来
- <件>/__init__.py：对外函数、install、登记钩子和异常，都转给 impl.py
- <件>/_links.py：能用的别的件的函数和异常、基座的异常、自己的临时异常
- <件>/impl.py：骨架，只在还没有时写；工程师往里填
同样的条目和代码，生成的内容一样；重复跑只是重写前三个文件。
退出码和输出同 part_design.py：0 成功；1 零件不合格；2 环境或参数有错。最后一行打印一个紧凑 JSON。
"""
import argparse
import ast
import sys
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import part_design as pd  # noqa: E402

IMPL, LINKS, SCHEMA = "impl", "_links", "SCHEMA_STATEMENTS"


def shape_of(state, item, spec, library):
    """这个件的外形：参数、异常、要不要 install 和 setup。几个文件都从它来。"""
    items = pd.by_name(state)
    params = {p["name"]: repr(pd.literal(p["default"])) for p in item["params"]}
    said, uses, borrowed = pd.errors_of(item) & spec["temporary"], {}, {}
    for row in item["uses"]:
        owner, _, symbol = row["ref"].partition(".")
        uses.setdefault(owner, []).append(symbol)
        given = pd.errors_of(items[owner]) if owner in items else {
            s for d in item["depends_on"] if d in library.parts and library.parts[d].name == owner
            for s in library.parts[d].interface}
        for error in sorted(said & set(given)):         # 同一个异常类只有一份，用依赖导出的
            borrowed.setdefault(error, owner)
    signed = {}         # 对外函数的参数 → 默认值的写法，没有默认值是 None
    for row in item["provides"]:
        args = pd.signature_of(row["signature"]).args
        positional = args.posonlyargs + args.args
        defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults + args.kw_defaults
        for arg, default in zip(positional + args.kwonlyargs, defaults):
            signed[arg.arg] = default and ast.unparse(default)
    # 参数不在对外函数的签名里，就要有 install 来收；签名里有默认值却不是配置参数的也一样，免得门禁当成配置参数
    loose = [p for p, value in params.items() if not signed.get(p) or pd.literal(signed[p]) != ast.literal_eval(value)]
    data = [p for p, default in signed.items() if default and p not in params]
    other = [s for ref in item["implements"] if ref["interface"] == pd.SLOTS
             for s in pd.points_of(item, ref) - {h["slot"] for h in item["hooks"]} - set(spec["errors"])]
    tables = pd.owned(item)
    setup = bool(item["hooks"] or item.get("app") or other or loose and not tables)
    return SimpleNamespace(
        name=item["name"], item=item, params=params, uses=uses, borrowed=borrowed,
        own={e: spec["error_codes"][e] for e in sorted(said - set(borrowed))},
        base_errors=sorted(set(spec["errors"]) - spec["temporary"]), tables=tables, setup=setup,
        install=bool(setup or tables or loose or data))


def exports(shape):
    return [*(p["name"] for p in shape.item["provides"]), *([SCHEMA] if shape.tables else []),
            *(["install"] if shape.install else [])]


def links_code(shape):
    lines = ['"""指令照设计生成，不要手改：能用的别的件的函数、基座的异常、自己的临时异常。实现里从这里导入。"""']
    for dep, symbols in shape.uses.items():
        taken = [*symbols, *(e for e, owner in shape.borrowed.items() if owner == dep)]
        lines += ["try:", f"    from .. import {dep}", "except ImportError:         # 单独测试时各件在顶层",
                  f"    import {dep}", "", *(f"{name} = {dep}.{name}" for name in taken), ""]
    if shape.base_errors:
        lines += ["try:", f"    from ...slots import {', '.join(shape.base_errors)}", "except ImportError:         # 单独测试时没有基座",
                  *(f'    {e} = type("{e}", (Exception,), {{}})' for e in shape.base_errors)]
    for name, (code, status) in shape.own.items():
        lines += ["", "", f"class {name}(Exception):", '    """临时异常：基座提供以后换成基座的。"""', f"    code = {code!r}",
                  f"    http_status = {status}", "", f"    def __init__(self, message={code!r}):",
                  "        super().__init__(message)", "        self.message = message"]
    return "\n".join(lines).rstrip() + "\n"


def package_code(shape):
    errors = [*shape.own, *shape.borrowed]
    registered = f"({', '.join(errors)},)"
    options = ", ".join(f"{p}={p}" for p in shape.params)
    lines = ['"""指令照设计生成，不要手改：实现写在 impl.py。"""', f"from . import {IMPL}"]
    if errors:
        lines.append(f"from .{LINKS} import {', '.join(errors)}")
    lines += ["", f"BLOCK_NAME = {shape.name!r}", f"BLOCK_VERSION = {shape.item['version']}",
              f"__all__ = {[*exports(shape), *errors]!r}"]
    if shape.tables:
        lines.append(f"{SCHEMA} = tuple({IMPL}.schema())")
    for row in shape.item["provides"]:
        args = pd.signature_of(row["signature"]).args
        handed = [a.arg for a in args.posonlyargs + args.args] + [f"{a.arg}={a.arg}" for a in args.kwonlyargs]
        lines += ["", "", f"def {row['name']}({ast.unparse(args)}):", f"    return {IMPL}.{row['name']}({', '.join(handed)})"]
        if errors:
            lines += ["", "", f"{row['name']}.errors = {registered}"]
    if shape.install:
        lines += ["", "", f"def install({', '.join(['slots', *(f'{p}={v}' for p, v in shape.params.items())])}):"]
        if shape.setup:
            lines.append(f"    {IMPL}.setup({', '.join(filter(None, ['slots', options]))})")
        for index, hook in enumerate(shape.item["hooks"]):
            lines.append(f"    hook_{index} = {IMPL}.make_{hook['name']}({options})")
            if errors:
                lines.append(f"    hook_{index}.errors = {registered}")
            lines.append(f"    slots.add({hook['slot']!r}, hook_{index})")
        lines.append("    return None")
    return "\n".join(lines) + "\n"


def skeleton(shape):
    """impl.py 的骨架：函数名、参数和默认值已经对好。"""
    names = [*(s for symbols in shape.uses.values() for s in symbols), *shape.borrowed, *shape.own, *shape.base_errors]
    options = ", ".join(f"{p}={v}" for p, v in shape.params.items())
    options = f"*, {options}" if options else ""
    todo = 'raise NotImplementedError("还没有写")'
    lines = [f'"""{shape.name} 的实现。函数名、参数和默认值照这个骨架，不要改；自己用的小函数可以另加。', "",
             f"能用的都从 .{LINKS} 导入：{'、'.join(names) or '没有'}。", '"""']
    for row in shape.item["provides"]:
        lines += ["", "", f"def {row['name']}({ast.unparse(pd.signature_of(row['signature']).args)}):", f"    {todo}"]
    if shape.tables:
        # 每张表都有一个默认值是表名的参数（part_plan_check 查过）；列照条目原样抄，约束要工程师核对
        rows = [(next(p for p, v in shape.params.items() if ast.literal_eval(v) == table["name"]), ", ".join(table["columns"]))
                for table in shape.item["owned_tables"]]
        lines += ["", "", f"def schema({options}):",
                  f'    """返回建表语句的列表，包里的 {SCHEMA} 就是它；表名从参数取，每条都能重复执行。列照设计抄的，核对类型和约束。"""',
                  "    return [", *(f'        f"CREATE TABLE IF NOT EXISTS {{{param}}} " + {f"({columns})"!r},' for param, columns in rows), "    ]"]
    if shape.setup:
        lines += ["", "", f"def setup({', '.join(filter(None, ['slots', options]))}):",
                  '    """装配时最先调一次：钩子以外的登记写在这里，没有就留空。钩子由包的 install 登记，这里不要 add。"""',
                  "    return None"]
    for hook in shape.item["hooks"]:
        inner = ast.unparse(pd.signature_of(hook["signature"]).args)
        lines += ["", "", f"def make_{hook['name']}({options}):",
                  f'    """装配时调一次，返回接在 {hook["slot"]} 上的函数；参数不对在这里报。"""',
                  f"    def {hook['name']}({inner}):", f"        {todo}", f"    return {hook['name']}"]
    return "\n".join(lines) + "\n"


def used_in_code(project, shape, spec):
    """工程师写的代码用到了哪些基座异常、读了规格的哪些上下文。返回（异常, 上下文）。"""
    generated = {f"{shape.name}/__init__.py", f"{shape.name}/{LINKS}.py"}
    sources = [pd.Source(rel, data) for rel, data in pd.part_files(project, shape.name)[0].items()
               if rel.endswith(".py") and rel not in generated]
    names = {a.name for s in sources for n in s.nodes if isinstance(n, ast.ImportFrom) for a in n.names}
    names |= {pd.last(n) for s in sources for n in s.nodes if isinstance(n, (ast.Name, ast.Attribute))}

    def undeclared(contexts):
        found = []
        for source in sources:
            for node in source.nodes:
                pd._check_context(source, node, SimpleNamespace(requires_context=contexts), spec, lambda *row: found.append(row))
        return len(found)
    every = undeclared([])
    return [e for e in shape.base_errors if e in names], [c for c in spec["contexts"] if undeclared([c]) < every]


def declaration_of(state, shape, base_errors, contexts):
    item = shape.item
    return {"part_id": pd.part_ref(state, shape.name), "summary": item["responsibility"][:300],
            "depends": pd.depend_ids(state, item), "interface": exports(shape),
            "attrs": pd.attrs_of(item, base_errors, contexts), **({"fff": item["fff"]} if item.get("fff") else {}),
            pd.EXT: {"params": [{**p, "default": pd.literal(p["default"])} for p in item["params"]],
"provides": item["provides"], "owned_tables": item["owned_tables"],
                     pd.TEMPORARY: [{"name": e, "note": pd.TEMPORARY_NOTE} for e in shape.own]}}


def run(args):
    library, (spec, _) = pd.Library(args.complib), pd.load_spec(args.spec)
    state = pd.load_state(args.project)
    item, spec = pd.entry_of(state, args.part), pd.effective_spec(spec, state)
    shape, root = shape_of(state, item, spec, library), args.project / "parts" / args.part
    package = root / args.part
    pd.write_text(package / "__init__.py", package_code(shape))
    pd.write_text(package / f"{LINKS}.py", links_code(shape))
    if not (package / f"{IMPL}.py").exists():
        pd.write_text(package / f"{IMPL}.py", skeleton(shape))
    (root / "tests").mkdir(exist_ok=True)
    base_errors, contexts = used_in_code(args.project, shape, spec)
    pd.write_json(root / "declaration.json", declaration_of(state, shape, base_errors, contexts))
    pd.load_declaration(args.project, state, args.part, spec)       # 生成的声明自己先核对一遍
    return pd.outcome([], dir=str(root), files=sorted(p.relative_to(root).as_posix() for p in (
        root / "declaration.json", *package.glob("*.py"))), base_errors=base_errors, contexts=contexts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--part", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--complib", default=str(pd.WORK / "complib_v2/components"))
    return pd.report(parser.parse_args(), run)


if __name__ == "__main__":
    sys.exit(main())
