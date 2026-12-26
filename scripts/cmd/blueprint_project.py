"""蓝图工作流的命令适配：由组件管理器负责装配及对账。"""
import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

REPO = Path(os.environ.get("AGENT_MCP_ROOT") or Path(__file__).resolve().parents[2])
WORK = REPO / "workflow_demo/work"
MANAGER = WORK / "complib_mgr"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def show(args):
    # 脚本由组件管理器自己的解释器执行。
    sys.path.insert(0, str(MANAGER))
    from complib_mgr.blueprint import load_blueprint_manifest
    from complib_mgr.config import ComplibConfig
    from complib_mgr.registry import load_part_model

    config = ComplibConfig(args.complib)
    revision, directory, _ = load_blueprint_manifest(
        config, args.rev, base_slots_path=args.slots)
    registry, model = load_part_model(config)
    parts = []
    for rid in sorted(set(revision.resolved_snapshot.values())):
        part = model.revisions[rid]
        detail = {"rev_id": rid, "name": model.masters[part.master_id].name,
                  "legacy_part_id": part.legacy_part_id, "attrs": part.attrs}
        entry = registry.by_part.get(part.legacy_part_id)
        if entry is not None:
            detail.update(interface=entry.interface, files=entry.files, depends=entry.depends)
        parts.append(detail)
    return {"blueprint": read_json(directory / "blueprint.json"),
            "revision": asdict(revision), "parts": parts}


def manager(args, action, options):
    command = [sys.executable, "-m", "complib_mgr.blueprint", action,
               "--complib", str(args.complib), "--generator-root", str(args.generator_root),
               "--base-slots", str(args.slots), *options]
    result = subprocess.run(command, cwd=MANAGER, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    output = result.stdout.strip()
    if output:
        try:
            data = json.loads(output.splitlines()[-1])
        except ValueError:
            data = {}
    else:
        data = {}
    if result.returncode:
        data["错误"] = (result.stderr.strip() or
                      ("蓝图对账未通过" if data else output) or
                      f"退出码 {result.returncode}")
    return result.returncode, data


def instantiate(args, target):
    """按参数里的蓝图、实体和专用件，在 target 装配一个新项目。"""
    roots = args.roots
    parts = json.loads(args.parts)
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        raise ValueError("roots 必须是修订字符串列表")
    if not isinstance(parts, list):
        raise ValueError("parts 必须是专用件列表")
    converted = []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("专用件必须是对象")
        part = dict(part)
        if "slot" in part:
            slot = part.pop("slot")
            part["slot_id"] = None if slot == "新增" else slot
        elif part.get("slot_id") == "新增":
            part["slot_id"] = None
        converted.append(part)
    with tempfile.TemporaryDirectory(prefix="blueprint-input-") as temp:
        entity = Path(temp) / "model.entity"
        entity.write_text(args.entities, encoding="utf-8")
        part_file = Path(temp) / "parts.json"
        part_file.write_text(json.dumps(converted, ensure_ascii=False), encoding="utf-8")
        options = ["--blueprint-rev", args.rev, "--entity", str(entity),
                   "--target", str(target), "--parts", str(part_file)]
        for root in roots:
            options.extend(["--extra-root", root])
        return manager(args, "instantiate", options)


def assembled(project):
    """装配成功后交给流程的摘要。"""
    blueprint = read_json(project / "BLUEPRINT.json")
    return {"项目目录": str(project),
            "BLUEPRINT": {key: blueprint[key] for key in
                          ("blueprint_rev_id", "blueprint_name", "blueprint_version",
                           "inputs", "custom_parts")},
            "architecture": read_json(project / "CONTRACT.json")["architecture"]}


def assemble(args):
    target_existed = args.project.exists() or args.project.is_symlink()
    code, result = instantiate(args, args.project)
    if code:
        # 实例化的冒烟失败会保留本次生成的项目。清理本次创建的目录，
        # 让架构师可以修订后再次装配；已有目标由管理器拒绝，绝不删除。
        if (not target_existed and result.get("错误", "").startswith("BlueprintSmokeTestError：")
                and not args.project.is_symlink() and (args.project / "BLUEPRINT.json").is_file()):
            shutil.rmtree(args.project)
        return code, result
    return 0, assembled(args.project)


def file_sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def locked_paths(record):
    paths = [path for layer in record["locked_files"].values() for path in layer]
    for path in paths:
        # 项目里的记录可能被改过：越出项目目录的路径不能拿来删、写文件
        if Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError(f"BLUEPRINT.json 里的锁定路径非法：{path}")
    return paths


def reject_links(project):
    """链接会让后面的删、写落到项目外面；装配只建 .venv 这一个链接。"""
    for folder, dirs, files in os.walk(project):
        here = Path(folder)
        if here == project:
            dirs[:] = [d for d in dirs if d not in (".venv", ".git")]
            files = [f for f in files if f != ".venv"]
        for name in (*dirs, *files):
            if (here / name).is_symlink():
                raise ValueError(f"项目里有符号链接，不能重装：{(here / name).relative_to(project)}")


def merge(project, fresh, merged):
    """merged = 原项目的副本，锁定层、标准件和元数据换成 fresh 的；专用件和其他文件原样保留。"""
    old, new = read_json(project / "BLUEPRINT.json"), read_json(fresh / "BLUEPRINT.json")
    package = new["inputs"]["package_name"]
    if old["inputs"]["package_name"] != package:
        raise ValueError(f"重装后包名变了（{old['inputs']['package_name']} → {package}），专用件接不上")
    old_locked, new_locked = locked_paths(old), locked_paths(new)
    # 装配粘合（wiring）由装配生成初稿，之后允许手改：没改过就用新初稿；改过而初稿没变就保留；
    # 改过、初稿也变了，合不到一起，交人处理。对账更新过记录（rev 大于 1）的一律算改过。
    glue, wiring = old["custom_parts"][0], new["custom_parts"][0]
    (wiring_path, draft_sha), = wiring["files"].items()
    recorded, current = glue["files"].get(wiring_path), file_sha(project / wiring_path)
    untouched = current is None or (glue["rev"] == 1 and current == recorded)
    if not untouched and current != draft_sha and recorded != draft_sha:
        raise ValueError(f"{wiring_path} 改过，重装生成的初稿也变了，需要人工合并")

    reject_links(project)
    shutil.copytree(project, merged, symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    for path in old_locked:
        (merged / path).unlink(missing_ok=True)
    library = f"{package}/_lib"
    if (merged / library).exists():
        shutil.rmtree(merged / library)
    shutil.copytree(fresh / library, merged / library, ignore=shutil.ignore_patterns("__pycache__"))
    for path in new_locked:
        if (merged / path).exists():
            raise ValueError(f"重装要生成 {path}，原项目里已有同名的非锁定文件")
    for path in (*new_locked, "BLUEPRINT.json", "CONTRACT.json", *([wiring_path] if untouched else [])):
        (merged / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fresh / path, merged / path)


def reassemble(args):
    """重装已有项目：在旁边的临时目录里装好、合并、对账，全部通过才换上去；中途失败原项目不动。"""
    project = args.project
    if not (project / "BLUEPRINT.json").is_file():
        raise ValueError(f"没有可重装的蓝图项目：{project}")
    staging = Path(tempfile.mkdtemp(prefix=f".{project.name}.rebuild-", dir=project.parent))
    try:
        fresh, merged = staging / "fresh", staging / "merged"
        code, result = instantiate(args, fresh)
        if code:
            return code, result
        merge(project, fresh, merged)
        code, result = manager(args, "check", ["--project", str(merged)])
        if code:
            bad = [f"{entry['path']}（{entry['status']}）" for row in result.get("bom", [])
                   for entry in row["files"] if entry["status"] not in ("一致", "新修订")]
            return code, {"错误": "；".join([f"重装后{result['错误']}，原项目未改动", *bad[:20]])}
        backup = project.with_name(f".{project.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        if backup.exists():
            raise ValueError(f"备份目录已存在：{backup}")
        project.rename(backup)
        try:
            merged.rename(project)
        except BaseException:
            backup.rename(project)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return 0, {**assembled(project), "备份目录": str(backup)}


def checked_path(value):
    path = Path(value).resolve()
    if not path.is_relative_to(WORK) or any(
            p in {".git", ".config", ".codex", ".claude"} for p in path.parts):
        raise ValueError(f"路径不在允许范围：{value}")
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["show", "assemble", "check"])
    parser.add_argument("--complib", default=str(WORK / "complib_v2/components"))
    parser.add_argument("--generator-root", default=str(WORK / "agent_mcp_pybase"))
    parser.add_argument("--slots", default=str(WORK / "complib_v2/base/slots.py"))
    parser.add_argument("--project")
    parser.add_argument("--rev")
    parser.add_argument("--entities", default="")
    parser.add_argument("--roots", nargs="*", default=[])
    parser.add_argument("--parts", default="[]")
    parser.add_argument("--update-parts", choices=["true", "false"], default="false")
    parser.add_argument("--rebuild", choices=["true", "false"], default="false")
    args = parser.parse_args()
    code = 0
    try:
        for field in ("complib", "generator_root", "slots", "project"):
            value = getattr(args, field)
            if value is not None:
                setattr(args, field, checked_path(value))
        if args.action == "show":
            result = show(args)
        elif args.action == "assemble":
            code, result = reassemble(args) if args.rebuild == "true" else assemble(args)
        else:
            options = ["--project", str(args.project)]
            if args.update_parts == "true":
                options.append("--update-parts")
            code, result = manager(args, "check", options)
    except Exception as exc:
        code, result = 1, {"错误": str(exc)}
    result.update({"状态": "失败" if code else "成功"})
    result.setdefault("错误", "")
    if args.project:
        result.setdefault("项目目录", str(args.project))
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return code


if __name__ == "__main__":
    sys.exit(main())
