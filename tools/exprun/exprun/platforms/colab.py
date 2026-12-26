"""Colab 真实适配器：调用本项目现有的 Colab 工具，不自己实现 Colab 协议。

工具（只调用、不修改）：
- config.COLAB_TOOL_PATH = rig/rt/colab_tool_long.py：colab_tool.py 的长任务包装，环境变量
  COLAB_MAX_HOURS 控制本地轮询上限，到点取回结果并 stop 会话。
- 用法（以前的提交写法）：STU_MAX_JOBS=40 COLAB_MAX_HOURS=9 COLAB_GPU=L4 python3 rt/colab_tool_long.py submit <脚本> ...
  submit 把文件上传到 Colab 的 /content/<文件名>，后台起 `_run` 进程申请 GPU、`bash /content/<脚本>`，
  马上打印「已提交，任务号 jMMDD_HHMMSS」后返回；同一时间只允许一个没跑完的任务。
- 任务目录 config.COLAB_OUT_DIR/<任务号>/：spec.json、progress.log；跑完（或开不了 GPU、启动失败）写 DONE
  （内容是结束原因，正常为「跑完」）；run.log（远端 /content/run.log 前 600 行）；out_<文件名>
  （远端 /content/out/ 顶层 ≤300KB 的文件）。wait/show/budget 只读这个目录，适配器直接读文件，不调它们。
- 工具没有「停止」子命令：会话只在 _run 结束时（RUN_DONE 或到 COLAB_MAX_HOURS）由它自己 stop。

本适配器的映射：
- submit：把 manifest 文件打成 exprun_bundle.tar.gz、生成启动脚本 exprun_run.sh（放 state_dir/colab/<job>-<attempt>/），
  调工具 submit；max_seconds 换算成 COLAB_MAX_HOURS（先扣 config.COLAB_OVERHEAD_SECONDS 会话开销），
  GPU 型号取 job_spec.resources.gpu。
- capabilities.self_stop = True：到 COLAB_MAX_HOURS 由工具自己取回并 stop 会话（「到点自停」）。
  注意：这依赖本机工具的后台 `_run` 进程一直活着；本机重启或进程被杀，会话不会自停，
  只能靠 exprun 的运行中费用硬闸（status/watch 报 COST_LIMIT_EXCEEDED）交人处理。
- stop：工具做不到停正在跑的会话 → 未结束时抛 PLATFORM_UNSUPPORTED；已结束（DONE）时幂等返回已停。
"""

from __future__ import annotations

import io
import json
import math
import os
import pathlib
import re
import shlex
import subprocess
import tarfile
import tempfile

from exprun import config, cost
from exprun.errors import ExprunError
from exprun.platforms.base import Platform
from exprun.state import atomic_write_bytes, atomic_write_json, read_json, sha256_file

_JID_RE = re.compile(r"j\d{4}_\d{6}")
_SUBMIT_OK_RE = re.compile(r"任务号\s*(j\d{4}_\d{6})")
_EXIT_RE = re.compile(r"EXPRUN_EXIT=(\d+)")
RUN_SCRIPT_NAME = "exprun_run.sh"
BUNDLE_NAME = "exprun_bundle.tar.gz"
# 启动脚本把入口的退出码写进 /content/out/ 下这个文件，工具会把它取回成 out_<名字>。
EXIT_CODE_FILE = "exprun_exit_code"
_DONE_OK = "跑完"
_OUTPUT_TAIL = 300


def _tail(text: str, n: int = _OUTPUT_TAIL) -> str:
    return text[-n:]


class ColabPlatform(Platform):
    name = "colab"

    # ------------------------------------------------------------------ 路径

    def _work_dir(self, job: str, attempt: int) -> pathlib.Path:
        return self.state_dir / "colab" / f"{job}-{attempt}"

    def _marker_path(self, job: str, attempt: int) -> pathlib.Path:
        return self._work_dir(job, attempt) / "submit.json"

    @staticmethod
    def _out_dir() -> pathlib.Path:
        return pathlib.Path(config.COLAB_OUT_DIR)

    def _job_dir(self, remote_id: str, op: str) -> pathlib.Path:
        if not isinstance(remote_id, str) or _JID_RE.fullmatch(remote_id) is None:
            raise ExprunError("PLATFORM_ERROR", detail={"op": op, "remote_id": str(remote_id)[:80]})
        d = self._out_dir() / remote_id
        if not d.is_dir():
            raise ExprunError(
                "PLATFORM_ERROR", detail={"op": op, "remote_id": remote_id, "reason": "no_job_dir"}
            )
        return d

    # ------------------------------------------------------------------ 能力

    def capabilities(self) -> dict:
        # 到 COLAB_MAX_HOURS 工具自己取回并 stop 会话；依赖本机后台 _run 进程活着（见模块说明）。
        return {"self_stop": True}

    # ------------------------------------------------------------------ find

    def find(self, job: str, attempt: int) -> str | None:
        """只读：按本适配器提交时留下的 submit.json 找任务号。

        submit.json 只到 pending（调工具后没来得及记下任务号就中断）时，按工具 spec.json 里的
        文件列表在任务目录里找：恰好一个就是它，没有返回 None，多于一个报 PLATFORM_ERROR。
        """
        marker = read_json(self._marker_path(job, attempt))
        if not isinstance(marker, dict):
            return None
        status = marker.get("state")
        if status == "submitted" and isinstance(marker.get("jid"), str):
            return marker["jid"]
        if status != "pending":
            return None
        files = marker.get("files")
        out_dir = self._out_dir()
        if not isinstance(files, list) or not out_dir.is_dir():
            return None
        found: list[str] = []
        for d in sorted(out_dir.iterdir()):
            if not d.is_dir() or _JID_RE.fullmatch(d.name) is None:
                continue
            try:
                spec = read_json(d / "spec.json")
            except ExprunError:
                continue
            if isinstance(spec, dict) and spec.get("files") == files:
                found.append(d.name)
        if len(found) > 1:
            raise ExprunError(
                "PLATFORM_ERROR",
                detail={"op": "find", "job": job, "attempt": attempt, "reason": "ambiguous", "candidates": found},
            )
        return found[0] if found else None

    # ------------------------------------------------------------------ submit

    @staticmethod
    def max_hours_for(max_seconds: int) -> str:
        """max_seconds → COLAB_MAX_HOURS（小时，先扣会话开销，向下取 4 位小数）。"""
        loop_seconds = int(max_seconds) - int(config.COLAB_OVERHEAD_SECONDS)
        if loop_seconds < 60:
            raise ExprunError(
                "PLATFORM_UNSUPPORTED",
                detail={
                    "platform": "colab",
                    "op": "submit",
                    "reason": "max_seconds_too_short",
                    "max_seconds": max_seconds,
                    "overhead_seconds": config.COLAB_OVERHEAD_SECONDS,
                },
            )
        hours = math.floor(loop_seconds / 3600 * 10000) / 10000
        return f"{hours:.4f}"

    @staticmethod
    def _drive_fetch_lines(drive: dict) -> list[str]:
        """大包模式：cwd(/content) 没有包时从 Drive 取；解包前核 sha256（找不到 3、不符 4）。"""
        q = shlex.quote
        remote = f"{drive['dir']}/{BUNDLE_NAME}"
        return [
            "# 大包走 Drive：凭证（工具传来的 rclone.conf）用来取包和跑完后把 /content/out 备份到 Drive，备份完即删（失败退出时立刻删）。",
            "mkdir -p /content/out",
            "fail() {",
            f"  echo \"$1\" > /content/out/{EXIT_CODE_FILE}",
            "  { echo \"$2\"; echo \"EXPRUN_EXIT=$1\"; echo RUN_DONE; } > /content/run.log 2>&1",
            # 早退也留日志：rclone 已就位时把 run.log 拷到 Drive，再删凭证
            f"  command -v rclone > /dev/null 2>&1 && [ -f /root/.config/rclone/rclone.conf ] && rclone copy /content/run.log {q(drive['dir'] + '/out')} --retries 3 > /dev/null 2>&1",
            "  rm -f /content/rclone.conf /root/.config/rclone/rclone.conf",
            "  exit \"$1\"",
            "}",
            "cd /content || exit 1",
            f"if [ ! -f /content/{BUNDLE_NAME} ]; then",
            "  if [ -f /content/rclone.conf ]; then",
            "    ( cd /content && curl -sSLo rc.zip https://downloads.rclone.org/rclone-current-linux-amd64.zip"
            " && python3 -c \"import zipfile;zipfile.ZipFile('rc.zip').extractall('.')\""
            " && cp rclone-*-linux-amd64/rclone /usr/local/bin/ && chmod +x /usr/local/bin/rclone ) > /dev/null 2>&1",
            "    mkdir -p /root/.config/rclone && mv /content/rclone.conf /root/.config/rclone/rclone.conf"
            " && chmod 600 /root/.config/rclone/rclone.conf",
            "  fi",
            f"  command -v rclone > /dev/null 2>&1 && rclone copy {q(remote)} /content/ --retries 3 > /dev/null 2>&1",
            "fi",
            "rm -f /content/rclone.conf",
            f"[ -f /content/{BUNDLE_NAME} ] || fail 3 'bundle_not_found'",
            f"echo {q(drive['sha256'] + '  /content/' + BUNDLE_NAME)} | sha256sum -c - > /dev/null 2>&1"
            " || fail 4 \"bundle_sha256_mismatch size=$(stat -c%s /content/" + BUNDLE_NAME + " 2>&1)"
            " sha=$(sha256sum /content/" + BUNDLE_NAME + " 2>&1 | cut -c1-64)\"",
        ]

    @staticmethod
    def _run_script(job: str, attempt: int, job_spec: dict, drive: dict | None = None) -> str:
        entry = shlex.quote(str(job_spec["entry"]))
        args = " ".join(shlex.quote(str(a)) for a in job_spec.get("args", []))
        if drive is None:
            cred_lines = [
                "# 本任务不用 rclone：工具上传的配置文件先删掉。",
                "rm -f /content/rclone.conf /root/.config/rclone/rclone.conf",
            ]
            backup_lines = []
        else:
            cred_lines = ColabPlatform._drive_fetch_lines(drive)
            # 防丢：本机轮询进程挂了也不丢结果——RUN_DONE 前把输出拷到 Drive，再删凭证。
            backup_lines = [
                f"  command -v rclone > /dev/null 2>&1 && rclone copy /content/out {shlex.quote(drive['dir'] + '/out')}"
                " --retries 3 > /dev/null 2>&1",
                # run.log 在 /content/out 外面，单独拷（含到此为止的全部输出）
                f"  command -v rclone > /dev/null 2>&1 && rclone copy /content/run.log {shlex.quote(drive['dir'] + '/out')}"
                " --retries 3 > /dev/null 2>&1",
                "  rm -f /root/.config/rclone/rclone.conf",
            ]
        return "\n".join(
            [
                "#!/bin/bash",
                f"# exprun 生成：job={job} attempt={attempt}。由 colab_tool 上传到 /content 后 bash 运行。",
                *cred_lines,
                "mkdir -p /content/out /content/exprun_job",
                "cd /content/exprun_job || exit 1",
                f"tar -xzf /content/{BUNDLE_NAME}",
                "export EXPRUN_OUT_DIR=/content/out EXPRUN_JOB_SPEC=/content/exprun_job/exprun_job_spec.json",
                f"export EXPRUN_JOB={shlex.quote(job)} EXPRUN_ATTEMPT={int(attempt)}",
                "{",
                f"  python3 {entry} {args}".rstrip(),
                "  rc=$?",
                f"  echo \"$rc\" > /content/out/{EXIT_CODE_FILE}",
                "  echo \"EXPRUN_EXIT=$rc\"",
                *backup_lines,
                "  echo RUN_DONE",
                "} > /content/run.log 2>&1",
                "",
            ]
        )

    def _plan(self, manifest: dict, job_spec: dict) -> tuple[dict, bytes]:
        """打包、算字节、选模式、判超限；无副作用（不写盘、不调平台）。返回 (计划, 包字节)。"""
        bundle = self._build_bundle_with_spec(manifest, job_spec)
        if len(bundle) > config.COLAB_MAX_BUNDLE_BYTES:
            raise ExprunError(
                "PLATFORM_UNSUPPORTED",
                detail={
                    "platform": "colab",
                    "op": "submit",
                    "reason": "bundle_too_large",
                    "bytes": len(bundle),
                    "limit": config.COLAB_MAX_BUNDLE_BYTES,
                },
            )
        use_drive = len(bundle) > config.COLAB_MAX_UPLOAD_BYTES
        plan = {
            "bytes": len(bundle),
            "limit": config.COLAB_MAX_UPLOAD_BYTES,
            "mode": "drive" if use_drive else "direct",
            "bundle_name": BUNDLE_NAME,
            "tool_timeout": config.COLAB_TOOL_TIMEOUT_SECONDS,
        }
        return plan, bundle

    def plan_upload(self, manifest: dict, job_spec: dict, job: str, attempt: int) -> dict:
        """只算不做：返回 {bytes, limit, mode(direct|drive), bundle_name, tool_timeout}；超限抛与 submit 相同的错。"""
        plan, _ = self._plan(manifest, job_spec)
        return plan

    def submit(
        self,
        job: str,
        attempt: int,
        job_spec: dict,
        manifest: dict,
        self_stop: bool,
        max_seconds: int | None = None,
    ) -> dict:
        # 幂等：同 (job, attempt) 已记下任务号就直接返回。
        marker_path = self._marker_path(job, attempt)
        marker = read_json(marker_path)
        if isinstance(marker, dict) and marker.get("state") == "submitted" and isinstance(marker.get("jid"), str):
            return {"remote_id": marker["jid"], "self_stop": True}

        if isinstance(max_seconds, bool) or not isinstance(max_seconds, int) or max_seconds <= 0:
            raise ExprunError("INPUT_INVALID", detail={"field": "max_seconds"})
        gpu = cost.colab_gpu(job_spec)
        colab_max_hours = self.max_hours_for(max_seconds)

        plan, bundle = self._plan(manifest, job_spec)
        use_drive = plan["mode"] == "drive"
        work = self._work_dir(job, attempt)
        work.mkdir(parents=True, exist_ok=True)
        bundle_path = work / BUNDLE_NAME
        script_path = work / RUN_SCRIPT_NAME
        atomic_write_bytes(bundle_path, bundle)
        drive_info: dict | None = None
        if use_drive:
            drive_info = self._upload_to_drive(job, attempt, bundle_path)
            script = self._run_script(job, attempt, job_spec, drive=drive_info)
        else:
            script = self._run_script(job, attempt, job_spec)
        atomic_write_bytes(script_path, script.encode("utf-8"))

        # 工具 spec.json 里记的就是这串路径（绝对路径，工具用 os.path.join(HERE, f) 原样取用）。
        # 大包走 Drive 时只上传启动脚本，包不经工具上传。
        files = [str(script_path)] if use_drive else [str(script_path), str(bundle_path)]
        pending = {
            "state": "pending",
            "files": files,
            "gpu": gpu,
            "max_seconds": max_seconds,
            "colab_max_hours": colab_max_hours,
            "submitted_ts": cost.now(),
        }
        if drive_info is not None:
            pending.update(mode="drive", drive_path=drive_info["path"], sha256=drive_info["sha256"])
        atomic_write_json(marker_path, pending)

        env = dict(os.environ)
        env["COLAB_MAX_HOURS"] = colab_max_hours
        env["COLAB_GPU"] = gpu
        env["STU_MAX_JOBS"] = str(config.COLAB_STU_MAX_JOBS)
        argv = [config.COLAB_PYTHON, str(config.COLAB_TOOL_PATH), "submit", *files]
        try:
            proc = subprocess.run(
                argv,
                cwd=str(config.COLAB_RIG_DIR),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=config.COLAB_TOOL_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            # 结果未知：保留 pending，retry 时 find 按文件列表去任务目录里找。
            raise ExprunError("PLATFORM_ERROR", detail={"op": "submit", "reason": "tool_timeout"}) from exc
        except OSError as exc:
            atomic_write_json(marker_path, dict(pending, state="refused"))
            raise ExprunError(
                "PLATFORM_ERROR", detail={"op": "submit", "reason": "tool_not_runnable", "error": type(exc).__name__}
            ) from exc

        output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        m = _SUBMIT_OK_RE.search(output)
        if proc.returncode != 0 or m is None:
            # 工具拒绝（还有任务没跑完、到提交次数上限、文件不存在或太大）：没有创建任务。
            atomic_write_json(marker_path, dict(pending, state="refused", output=_tail(output)))
            raise ExprunError(
                "PLATFORM_ERROR",
                detail={
                    "op": "submit",
                    "reason": "tool_refused",
                    "returncode": proc.returncode,
                    "output": _tail(output),
                },
            )
        jid = m.group(1)
        atomic_write_json(marker_path, dict(pending, state="submitted", jid=jid))
        return {"remote_id": jid, "self_stop": True}

    @staticmethod
    def _upload_to_drive(job: str, attempt: int, bundle_path: pathlib.Path) -> dict:
        """rclone 把包传到 <前缀>/<job>-a<attempt>/，再下载回读核对 sha256；失败都是可重试的 PLATFORM_ERROR。"""
        prefix = str(config.COLAB_DRIVE_PREFIX).rstrip("/")
        remote_dir = f"{prefix}/{job}-a{int(attempt)}"
        remote_file = f"{remote_dir}/{BUNDLE_NAME}"
        local_sha = sha256_file(bundle_path)
        base = [str(config.COLAB_RCLONE_PATH), "--config", str(config.COLAB_RCLONE_CONF)]
        timeout = config.COLAB_DRIVE_UPLOAD_TIMEOUT_SECONDS

        def fail(why: str, **extra) -> ExprunError:
            return ExprunError(
                "PLATFORM_ERROR",
                detail={"op": "submit", "reason": "drive_upload_failed", "why": why, "retryable": True, **extra},
            )

        def run(argv: list[str], what: str) -> None:
            try:
                proc = subprocess.run(
                    argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout
                )
            except subprocess.TimeoutExpired as exc:
                raise fail("timeout", step=what) from exc
            except OSError as exc:
                raise fail("rclone_not_runnable", step=what, error=type(exc).__name__) from exc
            if proc.returncode != 0:
                raise fail(
                    "rclone_failed", step=what, returncode=proc.returncode,
                    output=_tail(proc.stderr.decode("utf-8", "replace"), 200),
                )

        run([*base, "copy", str(bundle_path), remote_dir + "/"], "upload")
        with tempfile.TemporaryDirectory(prefix="exprun_drive_") as tmp:
            back = pathlib.Path(tmp) / BUNDLE_NAME
            run([*base, "copyto", remote_file, str(back)], "readback")
            if not back.is_file() or sha256_file(back) != local_sha:
                raise fail("sha256_mismatch", expected=local_sha)
        return {"dir": remote_dir, "path": remote_file, "sha256": local_sha}

    def _build_bundle_with_spec(self, manifest: dict, job_spec: dict) -> bytes:
        """manifest 文件 + exprun_job_spec.json（入口可按 EXPRUN_JOB_SPEC 读 runs 等）。"""
        root = manifest.get("root_realpath")
        files = manifest.get("files")
        if not isinstance(root, str) or not isinstance(files, list):
            raise ExprunError("INTERNAL", detail={"error": "manifest_shape"})
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for item in sorted(files, key=lambda i: str(i.get("path", "")) if isinstance(i, dict) else ""):
                rel = item.get("path") if isinstance(item, dict) else None
                if not isinstance(rel, str):
                    continue
                tar.add(os.path.join(root, rel), arcname=rel, recursive=False)
            spec_bytes = json.dumps(job_spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
            info = tarfile.TarInfo("exprun_job_spec.json")
            info.size = len(spec_bytes)
            tar.addfile(info, io.BytesIO(spec_bytes))
        return buf.getvalue()

    # ------------------------------------------------------------------ poll

    def poll(self, remote_id: str) -> dict:
        d = self._job_dir(remote_id, "poll")
        done_path = d / "DONE"
        if not done_path.is_file():
            return {"phase": "RUNNING", "instance_alive": True, "cost_cny": None, "message": ""}
        reason = done_path.read_text(encoding="utf-8", errors="replace").strip()
        phase = "FAILED"
        message = reason[:200]
        if reason == _DONE_OK:
            code = self._exit_code(d)
            if code == 0:
                phase = "DONE"
            else:
                message = f"{reason}; exit={'unknown' if code is None else code}"
        # DONE 由工具在取回结果并 stop 会话后写（开不了 GPU / 启动失败时紧接着 stop）。
        return {"phase": phase, "instance_alive": False, "cost_cny": None, "message": message}

    @staticmethod
    def _exit_code(d: pathlib.Path) -> int | None:
        f = d / ("out_" + EXIT_CODE_FILE)
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace").strip()
            if text.isdigit():
                return int(text)
        log = d / "run.log"
        if log.is_file():
            hits = _EXIT_RE.findall(log.read_text(encoding="utf-8", errors="replace"))
            if hits:
                return int(hits[-1])
        return None

    # ------------------------------------------------------------------ outputs

    def list_outputs(self, remote_id: str) -> list[dict]:
        """工具取回的结果文件（out_<名字>，平铺、单个 ≤300KB），path 为去掉 out_ 前缀的名字。"""
        d = self._job_dir(remote_id, "list_outputs")
        items: list[dict] = []
        for f in sorted(d.iterdir()):
            if f.is_file() and f.name.startswith("out_") and len(f.name) > 4:
                items.append({"path": f.name[4:], "size": f.stat().st_size, "sha256": sha256_file(f)})
        return items

    def read_output(self, remote_id: str, path: str, offset: int, length: int) -> bytes:
        d = self._job_dir(remote_id, "read_output")
        bad = ExprunError("PLATFORM_ERROR", detail={"op": "read_output", "remote_id": remote_id, "path": str(path)[:200]})
        if (
            not isinstance(path, str)
            or not path
            or path in (".", "..")
            or any(c in path for c in ("/", "\\", "\x00"))
            or offset < 0
            or length < 0
        ):
            raise bad
        target = d / ("out_" + path)
        if not target.is_file():
            raise bad
        if length == 0:
            return b""
        with open(target, "rb") as fh:
            fh.seek(offset)
            return fh.read(length)

    # ------------------------------------------------------------------ stop

    def stop(self, remote_id: str) -> dict:
        d = self._job_dir(remote_id, "stop")
        if (d / "DONE").is_file():
            return {"stopped": True, "cost_cny": None}
        # 工具没有停止子命令：会话只会在到 COLAB_MAX_HOURS 或脚本跑完时由工具后台进程自己 stop。
        raise ExprunError(
            "PLATFORM_UNSUPPORTED",
            detail={"platform": "colab", "op": "stop", "remote_id": remote_id, "reason": "tool_has_no_stop"},
        )
