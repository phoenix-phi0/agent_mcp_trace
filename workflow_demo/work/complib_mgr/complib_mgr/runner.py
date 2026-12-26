"""契约与项目测试子进程执行器（M-runner）。

在 tempfile 沙箱内物化制品/依赖/测试字节，用当前解释器跑 pytest --junitxml，
统计只取 JUnit XML（不解析 stdout）。只报结果，不判兼容。
沙箱内的临时写入属 store_tx 例外，不写任何真实目录。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import Mapping

from .errors import FatalError
from .models import TestRunReport

__all__ = ["RunnerExecutionError", "run_artifact_tests", "run_project_tests"]


class RunnerExecutionError(FatalError):
    """pytest 超时、无法启动、JUnit 无法解析，或沙箱输入非法/制品被改动。"""

    exit_code = 2


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_rel(rel: str) -> PurePosixPath:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        raise RunnerExecutionError(f"非法相对路径: {rel!r}")
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or any(x in ("..", ".", "") for x in p.parts):
        raise RunnerExecutionError(f"路径越界或非法: {rel!r}")
    return p


def _materialize(
    root: Path,
    groups: list[tuple[str, Mapping[str, bytes]]],
) -> dict[str, dict[str, str]]:
    """把各组字节写入 root；返回各组 {输入路径: 落盘字节 sha256}。"""
    written: dict[PurePosixPath, tuple[bytes, str]] = {}
    shas: dict[str, dict[str, str]] = {}
    root_res = root.resolve()
    for label, files in groups:
        shas[label] = {}
        for rel, data in files.items():
            p = _safe_rel(rel)
            if not isinstance(data, (bytes, bytearray)):
                raise RunnerExecutionError(f"{label} 内容必须是 bytes: {rel}")
            data = bytes(data)
            prev = written.get(p)
            if prev is not None:
                if prev[0] != data:
                    raise RunnerExecutionError(
                        f"内容冲突: {rel} 在 {prev[1]} 与 {label} 中字节不同"
                    )
            else:
                target = root.joinpath(*p.parts)
                try:
                    if root_res not in target.resolve().parents:
                        raise RunnerExecutionError(f"路径越界: {rel!r}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                except OSError as exc:
                    raise RunnerExecutionError(f"写入沙箱失败 {rel}: {exc}") from exc
                written[p] = (data, label)
            try:
                actual = root.joinpath(*p.parts).read_bytes()
            except OSError as exc:
                raise RunnerExecutionError(f"回读沙箱失败 {rel}: {exc}") from exc
            shas[label][rel] = _sha(actual)
    return shas


def _disk_shas(root: Path, rels: Mapping[str, str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for rel in rels:
        try:
            out[rel] = _sha(root.joinpath(*PurePosixPath(rel).parts).read_bytes())
        except OSError:
            out[rel] = None
    return out


def _parse_junit(path: Path) -> tuple[int, int, int, int]:
    """只数 testcase 叶子节点，避免父子套件重复累加。"""
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError) as exc:
        raise RunnerExecutionError(f"JUnit XML 无法解析: {exc}") from exc
    passed = failed = errors = skipped = 0
    for tc in tree.getroot().iter("testcase"):
        tags = {c.tag for c in tc}
        if "failure" in tags:
            failed += 1
        elif "error" in tags:
            errors += 1
        elif "skipped" in tags:
            skipped += 1
        else:
            passed += 1
    return passed, failed, errors, skipped


def _run_pytest(
    args: list[str],
    *,
    cwd: Path,
    pythonpath: Path,
    junit: Path,
    timeout_sec: float,
) -> tuple[subprocess.CompletedProcess, tuple[int, int, int, int]]:
    """启动 pytest 子进程并解析 JUnit（第 2 项复用）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(pythonpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    cmd = [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
        f"--junitxml={junit}", *args,
    ]
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
            errors="replace", timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        raise RunnerExecutionError(f"pytest 超时（{timeout_sec}s）") from exc
    except OSError as exc:
        raise RunnerExecutionError(f"无法启动 pytest: {exc}") from exc
    return proc, _parse_junit(junit)


def run_artifact_tests(
    artifact_files: Mapping[str, bytes],
    test_files: Mapping[str, bytes],
    *,
    extra_dep_files: Mapping[str, bytes] | None = None,
    timeout_sec: float = 60.0,
) -> TestRunReport:
    """在临时沙箱里对制品跑契约测试；断言失败/导入错误照常返回报告。"""
    deps = extra_dep_files or {}
    with tempfile.TemporaryDirectory(prefix="complib_runner_") as tmp:
        base = Path(tmp)
        root = base / "sandbox"
        root.mkdir()
        junit = base / "junit.xml"
        shas = _materialize(
            root,
            [("制品", artifact_files), ("依赖", deps), ("测试", test_files)],
        )
        art_shas, test_shas = shas["制品"], shas["测试"]
        if _disk_shas(root, art_shas) != art_shas:
            raise RunnerExecutionError("运行前制品字节与输入不一致")
        proc, (p, f, e, s) = _run_pytest(
            sorted(test_files), cwd=root, pythonpath=root, junit=junit,
            timeout_sec=timeout_sec,
        )
        after = _disk_shas(root, art_shas)
        if after != art_shas:
            bad = sorted(k for k in art_shas if after.get(k) != art_shas[k])
            raise RunnerExecutionError(f"运行后制品被改写或删除: {bad}")
        return TestRunReport(
            passed=p, failed=f, errors=e, skipped=s,
            returncode=proc.returncode,
            artifact_shas=dict(art_shas), test_shas=dict(test_shas),
            stdout=proc.stdout, stderr=proc.stderr,
        )


def run_project_tests(project_dir: Path, *, timeout_sec: float = 120.0) -> TestRunReport:
    """对项目目录跑 pytest；JUnit、缓存与 pytest 临时文件全在 tempfile，不写项目目录。"""
    try:
        proj = Path(project_dir).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RunnerExecutionError(f"项目目录无法解析: {project_dir}: {exc}") from exc
    if not proj.is_dir():
        raise RunnerExecutionError(f"项目路径不是目录: {proj}")
    with tempfile.TemporaryDirectory(prefix="complib_project_") as tmp:
        base = Path(tmp)
        junit = base / "junit.xml"
        proc, (p, f, e, s) = _run_pytest(
            [f"--basetemp={base / 'basetemp'}", "-o", f"cache_dir={base / 'cache'}", "."],
            cwd=proj, pythonpath=proj, junit=junit, timeout_sec=timeout_sec,
        )
        return TestRunReport(
            passed=p, failed=f, errors=e, skipped=s,
            returncode=proc.returncode,
            artifact_shas={}, test_shas={},
            stdout=proc.stdout, stderr=proc.stderr,
        )
