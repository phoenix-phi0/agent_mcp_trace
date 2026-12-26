"""AutoDL 真实适配器：经可注入的 backend 封装 autodl CLI（npx --no-install autodl ... --format json）。

分层：
- AutoDLBackend：对一台实例做的原子操作（状态、开关机、执行命令、SFTP 上传、按范围读文件、列目录）。
  默认实现 AutoDLCliBackend 通过可注入的 runner(argv, timeout, stdin) 调 CLI；测试注入假 backend 或假 runner，
  完全离线。适配器本身不碰网络、不起进程（默认 runner 才起 subprocess）。
- AutoDLPlatform：把 Platform 契约映射到 backend。

映射：
- 实例由 job_spec.resources.instance_uuid 指定（不创建、不释放实例，只开关机）；缺了报 PLATFORM_UNSUPPORTED。
- remote_id = autodl-<uuid，其中 '-' 写成 '.'>-<job>-a<attempt>；本地状态 state_dir/autodl/<job>-a<attempt>/{submit.json,包,run.sh}。
- submit：开机（等 running）→ 写 pending → SFTP 上传 manifest 包与 run.sh → 后台起 run.sh → 写 submitted。
  幂等键 (job, attempt)：已 submitted 直接返回；pending 时先看远端 started 文件，已起则不重复起。
  self_stop=True：run.sh 用 timeout 限制 max_seconds，结束后（含超时）写退出码并 shutdown；另有保险定时器。
- poll：远端 out/exprun_exit_code 存在则 DONE（0）/FAILED（非 0，124=超时）；实例已关则以「无卡模式」开机读一次再关。
- stop：幂等，实例在跑就 power-off，并核对已不在 running；返回 stopped=True。
- 凭证：JWT、root_password 等一律脱敏——错误 detail、落盘的 submit.json、任何返回值都不含；
  脱敏见 scrub_text / scrub_obj；backend 读到的敏感值登记进 Redactor，之后任何位置出现都替换。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import re
import shlex
import subprocess
import tarfile
import time
from collections.abc import Callable, Iterator

from exprun import config, cost
from exprun.errors import ExprunError
from exprun.platforms.base import Platform
from exprun.state import atomic_write_bytes, atomic_write_json, read_json

BUNDLE_NAME = "exprun_bundle.tar.gz"
RUN_SCRIPT_NAME = "run.sh"
STARTED_FILE = "started"
EXIT_CODE_FILE = "exprun_exit_code"
TIMEOUT_EXIT = 124
_REDACTED = "***"
_SHORT_SECRET_LEN = 4  # 短于此长度的已知口令只做整词匹配

_JOB_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,63}")
_UUID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{2,62}[A-Za-z0-9]")
# remote_id 里 uuid 的 '-' 编码成 '.'（job 名与 uuid 都不含 '.'），第一段无 '-'，切分无歧义
_REMOTE_RE = re.compile(r"autodl-([A-Za-z0-9][A-Za-z0-9.]{2,62}[A-Za-z0-9])-([a-z0-9][a-z0-9_-]{2,63})-a(\d+)")

# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_RE = re.compile(
    r"pass(?:word|wd)?|pwd|token|jwt|secret|credential|authorization|api[_-]?key|private[_-]?key|cookie",
    re.I,
)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[^\s\"',;]+")
_SSHPASS_RE = re.compile(r"(?i)(sshpass\s+-p\s*)\S+")
_KV_RE = re.compile(
    r"(?i)([\"']?[\w-]*(?:pass(?:word|wd)?|pwd|token|jwt|secret|authorization|api[_-]?key)[\w-]*[\"']?\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)"
)


_SPEC_KEY_SNAKE_RE = re.compile(
    r"(?:^|[_\-.])(?:pass|password|passwd|pwd|token|jwt|secret|credential|authorization|api[_-]?key|private[_-]?key|cookie)s?$"
)
_SPEC_KEY_CAMEL_RE = re.compile(
    r"[a-z0-9](?:Pass|Password|Passwd|Pwd|Token|Jwt|Secret|Credential|Authorization|ApiKey|PrivateKey|Cookie)s?$"
)


def _spec_key_sensitive(key: object) -> bool:
    """任务规格里的键是否表示凭证：词边界匹配（api_token、rootPassword 是；tokenizer、bypass、passage 不是）。"""
    return isinstance(key, str) and bool(_SPEC_KEY_SNAKE_RE.search(key.lower()) or _SPEC_KEY_CAMEL_RE.search(key))


def scrub_text(text: object, extra: tuple[str, ...] | list[str] | set[str] = ()) -> str:
    """把字符串里的 JWT、Bearer、password/token=… 等替换成 ***；extra 是已知的敏感原值。"""
    s = text if isinstance(text, str) else str(text)
    for secret in sorted((x for x in extra if isinstance(x, str) and x), key=len, reverse=True):
        if len(secret) >= _SHORT_SECRET_LEN:
            s = s.replace(secret, _REDACTED)
        else:  # 短口令：整词匹配，避免把无关文字里的同样字母也抹掉
            s = re.sub(r"(?<![A-Za-z0-9_])" + re.escape(secret) + r"(?![A-Za-z0-9_])", _REDACTED, s)
    s = _JWT_RE.sub(_REDACTED, s)
    s = _BEARER_RE.sub(lambda m: m.group(1) + _REDACTED, s)
    s = _SSHPASS_RE.sub(lambda m: m.group(1) + _REDACTED, s)
    s = _KV_RE.sub(lambda m: m.group(1) + ('"' + _REDACTED + '"' if m.group(2)[:1] in "\"'" else _REDACTED), s)
    return s


def _unique_key(key: object, used: dict) -> object:
    """脱敏后的字典键可能撞车（多个 JWT 键都变成 ***）：加序号区分，保证不丢条目。"""
    if key not in used:
        return key
    n = 2
    while f"{key}#{n}" in used:
        n += 1
    return f"{key}#{n}"


def scrub_obj(obj: object, extra: tuple[str, ...] | list[str] | set[str] = ()) -> object:
    """递归脱敏：敏感键的值整个替换，其余字符串走 scrub_text；字典的键本身也脱敏（键里可能带 JWT）。"""
    if isinstance(obj, dict):
        out: dict = {}
        for k, v in obj.items():
            nk = _unique_key(scrub_text(k, extra) if isinstance(k, str) else k, out)
            out[nk] = _REDACTED if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) else scrub_obj(v, extra)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub_obj(v, extra) for v in obj]
    if isinstance(obj, str):
        return scrub_text(obj, extra)
    return obj


class Redactor:
    """记住运行中见过的敏感原值（如 CLI 返回的 root_password），之后任何文本里出现都替换。"""

    def __init__(self) -> None:
        self.secrets: set[str] = set()

    def learn(self, obj: object) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v:
                    self.secrets.add(v)
                else:
                    self.learn(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                self.learn(v)

    def text(self, value: object) -> str:
        return scrub_text(value, self.secrets)

    def obj(self, value: object) -> object:
        return scrub_obj(value, self.secrets)


# ---------------------------------------------------------------------------
# backend
# ---------------------------------------------------------------------------


class AutoDLBackendError(Exception):
    """backend 的失败。kind：not_found | timeout | cli_not_runnable | cli_failed | bad_response | ..."""

    def __init__(self, kind: str, message: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class AutoDLBackend:
    """适配器需要的实例操作。实现者不得把凭证放进异常信息（适配器还会再脱敏一次）。"""

    def instance_status(self, uuid: str) -> str:
        raise NotImplementedError

    def power_on(self, uuid: str, no_card: bool = False) -> None:
        raise NotImplementedError

    def power_off(self, uuid: str) -> None:
        raise NotImplementedError

    def exec(self, uuid: str, command: str, timeout: int | None = None) -> tuple[int, str]:
        """在实例上执行命令，返回 (退出码, stdout)。"""
        raise NotImplementedError

    def upload(self, uuid: str, local: pathlib.Path, remote: str) -> None:
        raise NotImplementedError

    def read_range(self, uuid: str, remote: str, offset: int, length: int) -> bytes:
        """文件不存在抛 AutoDLBackendError('not_found')。"""
        raise NotImplementedError

    def list_files(self, uuid: str, remote_dir: str) -> list[dict]:
        """递归列文件，返回 [{'path': 相对目录的 posix 路径, 'size': int, 'sha256': str|None}]；目录不存在抛 not_found。"""
        raise NotImplementedError


Runner = Callable[[list[str], int, "bytes | None"], "tuple[int, bytes, bytes]"]


def subprocess_runner(argv: list[str], timeout: int, stdin: bytes | None = None) -> tuple[int, bytes, bytes]:
    """默认 runner：真起进程。测试不使用它。"""
    env = dict(os.environ)
    if not env.get(config.AUTODL_TOKEN_FILE_ENV) and getattr(config, "AUTODL_TOKEN_FILE_DEFAULT", ""):
        env[config.AUTODL_TOKEN_FILE_ENV] = config.AUTODL_TOKEN_FILE_DEFAULT
    try:
        proc = subprocess.run(
            argv,
            input=stdin if stdin is not None else None,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            cwd=getattr(config, "AUTODL_CLI_CWD", None) or None,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise AutoDLBackendError("timeout", f"cli timeout after {timeout}s") from None
    except OSError as exc:
        raise AutoDLBackendError("cli_not_runnable", type(exc).__name__) from None
    return proc.returncode, proc.stdout, proc.stderr


_NOT_FOUND_RE = re.compile(r"(?i)no such file|not found|enoent|does not exist")


def _tail(text: str, n: int = 300) -> str:
    return text if len(text) <= n else text[-n:]


HttpPost = Callable[[str, dict, str, int], object]
SshConnect = Callable[[str, int, str, str, int], object]

_SSH_CMD_RE = re.compile(r"-p\s+(\d+)\s+(\w+)@([\w.\-]+)")


def default_http_post(url: str, body: dict, token: str, timeout: int) -> object:
    """默认 HTTP：POST JSON，Authorization 头放 JWT。只在无卡开机时用；测试不使用它。"""
    import urllib.request

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": token, "Content-Type": "application/json;charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 域名
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        raise AutoDLBackendError("cli_failed", type(exc).__name__) from None


def default_ssh_connect(host: str, port: int, user: str, password: str, timeout: int) -> object:
    """默认 SSH：paramiko（惰性导入；没装就报 cli_not_runnable）。测试不使用它。"""
    try:
        import paramiko  # type: ignore[import-not-found]
    except ImportError:
        raise AutoDLBackendError("cli_not_runnable", "paramiko not installed") from None
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, port=port, username=user, password=password, timeout=20, banner_timeout=30, auth_timeout=30)
    return client


# 默认后端的真实接口依据（脱敏运行记录，随代码走，验收环境不必去读 data/tmp）。
# 来源：本仓库已跑通的 AutoDL 脚本 data/tmp/attn_exp/autodl/{adl,run_fit,nongpu,sshx}.py 及
# run_fit.log（2026-12-08 实跑：关机态开机 → 等 running → SSH 执行 → SFTP 上传 → 后台起脚本 → 取回 → 关机）。
# 所有 uuid、主机、端口、口令、JWT 均已替换；tests/test_autodl_platform.py::test_default_backend_matches_real_interface_record
# 用假 runner / 假 SSH 逐条核对本实现的调用与此记录一致。
REAL_INTERFACE_RECORD: dict = {
    "cli": {
        # adl.py：subprocess.run(f"npx --no-install autodl {cmd}")，JSON 命令追加 --format json
        "argv_prefix": ["npx", "--no-install", "autodl"],
        "list": {"argv": ["list", "--format", "json"], "result": "JSON 数组，每项含 uuid/status/startMode/gpu/sshCommand/rootPassword"},
        # run_fit.log 16:23:55：start 的输出是文本「ok: true   message: 开机指令已提交: <uuid>   code: Success」，不是 JSON
        "start": {"argv": ["start", "<uuid>"], "stdout": "ok: true   message: 开机指令已提交: <uuid>   code: Success"},
        # run_fit.log 16:44:59
        "stop": {"argv": ["stop", "<uuid>"], "stdout": "ok: true   message: 关机指令已提交: <uuid>   code: Success"},
        # run_fit.log 16:23:57~16:24:26：starting → running（running 且 sshCommand 非空才可连）；关机态为 shutdown/stopped
        "status_sequence": ["shutdown", "starting", "running"],
        "status_aliases": {"stopped": "shutdown", "cpu": "running"},  # nongpu.py：无卡运行时 status 为 running 或 cpu
        "row_ssh_fields": {"sshCommand": "ssh -p <port> root@<host>", "rootPassword": "<redacted>"},
    },
    "rest_no_card_power_on": {
        # nongpu.py：POST https://www.autodl.com/api/v1/instance/power_on，Authorization 头放 JWT（文件 $AGENT_MCP_WORKROOT/autodl/jwt）
        "url": "https://www.autodl.com/api/v1/instance/power_on",
        "headers": {"Authorization": "<jwt>", "Content-Type": "application/json;charset=utf-8"},
        "body": {"instance_uuid": "<uuid>", "payload": "non_gpu"},
        "timeout_seconds": 30,
        "success_envelope": {"code": "Success"},
    },
    "ssh": {
        # sshx.py：re.search(r"-p\s+(\d+)\s+(\w+)@([\w\.\-]+)", info["sshCommand"])；password=info["rootPassword"]
        "command_regex": r"-p\s+(\d+)\s+(\w+)@([\w.\-]+)",
        "connect": {"timeout": 20, "banner_timeout": 30, "auth_timeout": 30, "host_key_policy": "AutoAddPolicy"},
        "exec": "client.exec_command(cmd, timeout=T) → (stdin, stdout, stderr)；退出码 stdout.channel.recv_exit_status()",
        # run_fit.py：mkdir -p … 后 setsid nohup bash <脚本> > /dev/null 2>&1 < /dev/null & 后台起；
        # 本实现写成 nohup setsid bash（同样脱离 SSH 会话、输出全丢 /dev/null），要点是下面这几项
        "launch_tokens": ["setsid", "nohup", "bash", "> /dev/null 2>&1 < /dev/null", "&"],
        # sshx.py put()：c.open_sftp(); s.put(local, remote); s.close()
        "sftp_upload": "sftp.put(local, remote)；用完 sftp.close()",
        # run_fit.py get_tree()：s.get / listdir_attr 取回；按偏移读用 paramiko 标准 SFTPFile.seek/read（仓库脚本无偏移读运行记录）
        "sftp_read_range": "sftp.open(remote, 'rb') → fh.seek(offset) → fh.read(length)；文件不存在抛 OSError(errno=2)",
    },
}


class AutoDLCliBackend(AutoDLBackend):
    """按真实 AutoDL 接口实现（依据：本仓库 data/tmp/attn_exp/autodl/{adl,run_fit,nongpu,sshx}.py 的已跑通用法）。

    - 状态：`npx --no-install autodl list --format json` → JSON 数组，每项含 uuid、status
      （running / shutdown / stopped / starting…，无卡运行为 cpu）、startMode、sshCommand（"ssh -p 端口 root@主机"）、
      rootPassword；按 uuid 取行。
    - 开机 `autodl start <uuid>`、关机 `autodl stop <uuid>`（CLI 不带 --format json，只看退出码）。
    - 无卡开机 CLI 不支持，走 REST：POST https://www.autodl.com/api/v1/instance/power_on
      {"instance_uuid": ..., "payload": "non_gpu"}，Authorization 头是 JWT（从环境变量 AUTODL_TOKEN_FILE 指的文件读）。
    - 执行命令、SFTP 上传、按范围读：CLI 没有对应子命令，用 sshCommand 里的端口/用户/主机 + rootPassword 经 SSH（paramiko）。
    runner、http、ssh_connect 都可注入，测试全部离线。凭证只进 redactor，不进任何异常和返回值。
    """

    def __init__(
        self,
        runner: Runner | None = None,
        redactor: Redactor | None = None,
        http: HttpPost | None = None,
        ssh_connect: SshConnect | None = None,
    ) -> None:
        self._runner = runner or subprocess_runner
        self._http = http or default_http_post
        self._ssh_connect = ssh_connect or default_ssh_connect
        self.redactor = redactor or Redactor()

    def _cli(self, sub: list[str], timeout: int | None = None, as_json: bool = True) -> object:
        argv = [*config.AUTODL_CLI_ARGV, *sub, *(["--format", "json"] if as_json else [])]
        limit = int(timeout or config.AUTODL_CMD_TIMEOUT_SECONDS)
        rc, out, err = self._runner(argv, limit, None)
        out_t = out.decode("utf-8", "replace") if isinstance(out, (bytes, bytearray)) else str(out)
        err_t = err.decode("utf-8", "replace") if isinstance(err, (bytes, bytearray)) else str(err)
        obj: object = None
        if as_json and out_t.strip():
            try:
                obj = json.loads(out_t)
            except json.JSONDecodeError:
                obj = None
        self.redactor.learn(obj)
        if rc != 0:
            text = self.redactor.text(err_t + " " + out_t)
            kind = "not_found" if _NOT_FOUND_RE.search(text) else "cli_failed"
            raise AutoDLBackendError(kind, f"rc={rc} {_tail(text.strip())}")
        if as_json and obj is None:
            raise AutoDLBackendError("bad_response", "cli output is not json")
        return obj

    def _row(self, uuid: str) -> dict:
        obj = self._cli(["list"])
        rows = obj.get("data") if isinstance(obj, dict) else obj
        if not isinstance(rows, list):
            raise AutoDLBackendError("bad_response", "list is not an array")
        for row in rows:
            if isinstance(row, dict) and row.get("uuid") == uuid:
                return row
        raise AutoDLBackendError("not_found", "instance not found")

    def instance_status(self, uuid: str) -> str:
        status = self._row(uuid).get("status")
        if not isinstance(status, str) or not status.strip():
            raise AutoDLBackendError("bad_response", "status missing")
        s = status.strip().lower()
        return {"stopped": "shutdown", "cpu": "running"}.get(s, s)

    def power_on(self, uuid: str, no_card: bool = False) -> None:
        if not no_card:
            self._cli(["start", uuid], as_json=False)
            return
        token_file = os.environ.get(config.AUTODL_TOKEN_FILE_ENV, "") or getattr(config, "AUTODL_TOKEN_FILE_DEFAULT", "")
        try:
            token = pathlib.Path(token_file).read_text(encoding="utf-8").strip() if token_file else ""
        except OSError:
            token = ""
        if not token:
            raise AutoDLBackendError("cli_failed", f"{config.AUTODL_TOKEN_FILE_ENV} not readable")
        self.redactor.secrets.add(token)
        resp = self._http(
            f"{str(config.AUTODL_API_BASE).rstrip('/')}/api/v1/instance/power_on",
            {"instance_uuid": uuid, "payload": "non_gpu"},
            token,
            int(config.AUTODL_CMD_TIMEOUT_SECONDS),
        )
        self.redactor.learn(resp)
        if isinstance(resp, dict) and resp.get("code") not in (None, "Success", 0, "0"):
            raise AutoDLBackendError("cli_failed", self.redactor.text(f"power_on rejected: {resp.get('msg', '')}")[:200])

    def power_off(self, uuid: str) -> None:
        self._cli(["stop", uuid], as_json=False)

    @contextlib.contextmanager
    def _ssh(self, uuid: str, timeout: int | None = None) -> Iterator[object]:
        row = self._row(uuid)
        cmd, pw = row.get("sshCommand"), row.get("rootPassword")
        m = _SSH_CMD_RE.search(cmd) if isinstance(cmd, str) else None
        if m is None or not isinstance(pw, str) or not pw:
            raise AutoDLBackendError("bad_response", "ssh info missing (instance not running?)")
        self.redactor.secrets.add(pw)
        try:
            client = self._ssh_connect(m.group(3), int(m.group(1)), m.group(2), pw, int(timeout or config.AUTODL_CMD_TIMEOUT_SECONDS))
        except AutoDLBackendError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AutoDLBackendError("ssh_failed", self.redactor.text(f"{type(exc).__name__}: {exc}")[:300]) from None
        try:
            yield client
        except AutoDLBackendError:
            raise
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, OSError) and exc.errno == 2:
                raise AutoDLBackendError("not_found", "no such file") from None
            kind = "timeout" if "timeout" in type(exc).__name__.lower() else "ssh_failed"
            raise AutoDLBackendError(kind, self.redactor.text(f"{type(exc).__name__}: {exc}")[:300]) from None
        finally:
            with contextlib.suppress(Exception):
                client.close()  # type: ignore[attr-defined]

    def exec(self, uuid: str, command: str, timeout: int | None = None) -> tuple[int, str]:
        with self._ssh(uuid, timeout) as client:
            _stdin, out, err = client.exec_command(command, timeout=timeout or config.AUTODL_CMD_TIMEOUT_SECONDS)  # type: ignore[attr-defined]
            stdout = out.read().decode("utf-8", "replace")
            stderr = err.read().decode("utf-8", "replace")
            code = out.channel.recv_exit_status()
        if isinstance(code, bool) or not isinstance(code, int) or code < 0:
            raise AutoDLBackendError("bad_response", "exec exit status malformed")
        return code, (self.redactor.text(stdout + stderr) if code != 0 else stdout)

    def upload(self, uuid: str, local: pathlib.Path, remote: str) -> None:
        with self._ssh(uuid, config.AUTODL_UPLOAD_TIMEOUT_SECONDS) as client:
            sftp = client.open_sftp()  # type: ignore[attr-defined]
            try:
                sftp.put(str(local), remote)
            finally:
                sftp.close()

    def read_range(self, uuid: str, remote: str, offset: int, length: int) -> bytes:
        with self._ssh(uuid) as client:
            sftp = client.open_sftp()  # type: ignore[attr-defined]
            try:
                with sftp.open(remote, "rb") as fh:
                    fh.seek(int(offset))
                    data = fh.read(int(length))
            finally:
                sftp.close()
        if not isinstance(data, (bytes, bytearray)):
            raise AutoDLBackendError("bad_response", "sftp read returned non-bytes")
        return bytes(data[:length])

    def list_files(self, uuid: str, remote_dir: str) -> list[dict]:
        d = shlex.quote(remote_dir)
        cmd = (
            f"cd {d} && find . -type f -printf '%s\\t%P\\n'; echo ---SHA---; "
            "find . -type f -exec sha256sum {} +"
        )
        code, stdout = self.exec(uuid, cmd)
        if code != 0:
            raise AutoDLBackendError("not_found", f"list failed rc={code}")
        head, _, tail = stdout.partition("---SHA---\n")
        shas: dict[str, str] = {}
        for line in tail.splitlines():
            h, sep, p = line.partition("  ")
            if sep and re.fullmatch(r"[0-9a-f]{64}", h):
                shas[p[2:] if p.startswith("./") else p] = h
        items: list[dict] = []
        for line in head.splitlines():
            size_s, sep, path = line.partition("\t")
            if sep and size_s.isdigit() and path:
                items.append({"path": path, "size": int(size_s), "sha256": shas.get(path)})
        return items


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------

_UP = frozenset({"running", "starting", "booting", "creating", "pending", "powering_on", "power_on"})
_STARTING = _UP - {"running"}
_DOWNING = frozenset({"shutting_down", "stopping", "powering_off"})


class AutoDLPlatform(Platform):
    name = "autodl"

    def __init__(
        self,
        state_dir: pathlib.Path,
        backend: AutoDLBackend | None = None,
        runner: Runner | None = None,
        sleep: Callable[[float], None] | None = None,
        http: HttpPost | None = None,
        ssh_connect: SshConnect | None = None,
    ) -> None:
        super().__init__(state_dir)
        self.redactor = backend.redactor if isinstance(getattr(backend, "redactor", None), Redactor) else Redactor()
        self.backend: AutoDLBackend = backend or AutoDLCliBackend(runner, self.redactor, http, ssh_connect)
        self._sleep = sleep or time.sleep

    # ------------------------------------------------------------------ 公共小工具

    def _err(self, code: str, **detail) -> ExprunError:
        return ExprunError(code, detail=self.redactor.obj(detail))  # type: ignore[arg-type]

    def _clean(self, exc: ExprunError) -> ExprunError:
        """backend 抛出的业务错误：重建一份 detail 已脱敏、无异常链的副本。"""
        return ExprunError(
            exc.code,
            detail=self.redactor.obj(exc.detail) if isinstance(exc.detail, dict) else None,  # type: ignore[arg-type]
            retryable=getattr(exc, "retryable", None),
            action=getattr(exc, "action", None),
        )

    def _call(self, op: str, fn: Callable, *args, **kwargs):
        """调 backend：业务错误脱敏后重抛，其余一律转成已脱敏的 PLATFORM_ERROR（不带异常链）。"""
        try:
            return fn(*args, **kwargs)
        except ExprunError as exc:
            raise self._clean(exc) from None
        except AutoDLBackendError as exc:
            raise self._err(
                "PLATFORM_ERROR", op=op, reason=exc.kind, message=self.redactor.text(exc.message)[:300]
            ) from None
        except Exception as exc:  # noqa: BLE001 - backend 的任何异常都不能带着凭证漏出去
            raise self._err(
                "PLATFORM_ERROR",
                op=op,
                reason="backend_exception",
                error=type(exc).__name__,
                message=self.redactor.text(str(exc))[:300],
            ) from None

    def _parse_remote(self, remote_id: object, op: str) -> tuple[str, str, int]:
        m = _REMOTE_RE.fullmatch(remote_id) if isinstance(remote_id, str) else None
        if m is None:
            raise self._err("PLATFORM_ERROR", op=op, reason="bad_remote_id", remote_id=self.redactor.text(remote_id)[:80])
        return m.group(1).replace(".", "-"), m.group(2), int(m.group(3))

    @staticmethod
    def _remote_id(uuid: str, job: str, attempt: int) -> str:
        return f"autodl-{uuid.replace('-', '.')}-{job}-a{attempt}"

    def _work_dir(self, job: str, attempt: int) -> pathlib.Path:
        return self.state_dir / "autodl" / f"{job}-a{attempt}"

    def _marker_path(self, job: str, attempt: int) -> pathlib.Path:
        return self._work_dir(job, attempt) / "submit.json"

    def _save_marker(self, job: str, attempt: int, data: dict) -> None:
        self._marker_path(job, attempt).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._marker_path(job, attempt), self.redactor.obj(data))

    def _read_marker(self, job: str, attempt: int) -> dict | None:
        marker = read_json(self._marker_path(job, attempt))
        return marker if isinstance(marker, dict) else None

    @staticmethod
    def _remote_dir(job: str, attempt: int) -> str:
        return f"{str(config.AUTODL_REMOTE_ROOT).rstrip('/')}/{job}-a{attempt}"

    def _status(self, uuid: str, op: str) -> str:
        return self._call(op, self.backend.instance_status, uuid)

    def _wait_running(self, uuid: str, op: str) -> None:
        for i in range(int(config.AUTODL_BOOT_POLL_MAX)):
            if self._status(uuid, op) == "running":
                return
            if i + 1 < int(config.AUTODL_BOOT_POLL_MAX):
                self._sleep(config.AUTODL_BOOT_POLL_SECONDS)
        raise self._err("PLATFORM_ERROR", op=op, reason="boot_timeout", instance=uuid)

    def _boot(self, uuid: str, op: str, no_card: bool) -> bool:
        """保证实例在 running；返回是否由本次开机。"""
        st = self._status(uuid, op)
        if st == "running":
            return False
        for i in range(int(config.AUTODL_STOP_POLL_MAX)):  # 正在关机：等关完再开，不在关机途中发开机
            if st not in _DOWNING:
                break
            self._sleep(config.AUTODL_STOP_POLL_SECONDS)
            st = self._status(uuid, op)
        else:
            raise self._err("PLATFORM_ERROR", op=op, reason="still_shutting_down", instance=uuid, status=st)
        if st == "running":
            return False
        booted = False
        if st not in _STARTING:
            self._call(op, self.backend.power_on, uuid, no_card)
            booted = True
        self._wait_running(uuid, op)
        return booted

    @contextlib.contextmanager
    def _session(self, uuid: str, op: str) -> Iterator[None]:
        """读远端文件的会话：实例没开就以无卡模式开机，读完由本次开的机再关掉。"""
        booted = self._boot(uuid, op, no_card=True)
        try:
            yield
        finally:
            if booted:
                with contextlib.suppress(ExprunError):
                    self._call(op, self.backend.power_off, uuid)

    def _read_remote(self, uuid: str, op: str, path: str, length: int = 4096) -> bytes | None:
        try:
            return self.backend.read_range(uuid, path, 0, length)
        except AutoDLBackendError as exc:
            if exc.kind == "not_found":
                return None
            raise self._err(
                "PLATFORM_ERROR", op=op, reason=exc.kind, message=self.redactor.text(exc.message)[:300]
            ) from None
        except ExprunError as exc:
            raise self._clean(exc) from None
        except Exception as exc:  # noqa: BLE001
            raise self._err(
                "PLATFORM_ERROR", op=op, reason="backend_exception", error=type(exc).__name__,
                message=self.redactor.text(str(exc))[:300],
            ) from None

    # ------------------------------------------------------------------ 能力

    def capabilities(self) -> dict:
        # run.sh 在到 max_seconds（timeout）或跑完后自己 shutdown。
        return {"self_stop": True}

    # ------------------------------------------------------------------ find

    def find(self, job: str, attempt: int) -> str | None:
        """只读：按本地 submit.json 找 remote_id；pending 时看远端 started 文件判断是否已起。"""
        self._check_key(job, attempt)
        marker = self._read_marker(job, attempt)
        if marker is None:
            return None
        uuid = marker.get("instance_uuid")
        if not isinstance(uuid, str) or _UUID_RE.fullmatch(uuid) is None:
            return None
        rid = self._remote_id(uuid, job, attempt)
        state = marker.get("state")
        if state == "submitted":
            return rid
        if state != "pending":
            return None
        if self._started(uuid, job, attempt, "find"):
            return rid
        return None

    def _started(self, uuid: str, job: str, attempt: int, op: str) -> bool:
        with self._session(uuid, op):
            return self._read_remote(uuid, op, f"{self._remote_dir(job, attempt)}/{STARTED_FILE}", 64) is not None

    def _check_key(self, job: object, attempt: object) -> None:
        if not isinstance(job, str) or _JOB_RE.fullmatch(job) is None:
            raise self._err("INPUT_INVALID", field="job")
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
            raise self._err("INPUT_INVALID", field="attempt")

    # ------------------------------------------------------------------ submit

    def _learn_spec(self, obj: object) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str) and v and _spec_key_sensitive(k):
                    self.redactor.secrets.add(v)
                else:
                    self._learn_spec(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                self._learn_spec(v)

    def _scrub_spec(self, obj: object) -> object:
        """任务规格脱敏：字符串走 redactor.text；敏感键（以 password/token/secret… 结尾的词）下的字符串整个替换；
        非字符串值（如 max_tokens: 5）和 tokenizer、bypass 这类普通键保持不变。"""
        if isinstance(obj, dict):
            out: dict = {}
            for k, v in obj.items():
                nk = _unique_key(self.redactor.text(k) if isinstance(k, str) else k, out)
                out[nk] = _REDACTED if isinstance(v, str) and _spec_key_sensitive(k) else self._scrub_spec(v)
            return out
        if isinstance(obj, (list, tuple)):
            return [self._scrub_spec(v) for v in obj]
        if isinstance(obj, str):
            return self.redactor.text(obj)
        return obj

    @staticmethod
    def _build_bundle(manifest: dict, job_spec: dict) -> bytes:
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

    @staticmethod
    def _run_script(job: str, attempt: int, job_spec: dict, self_stop: bool, max_seconds: int | None) -> str:
        work = AutoDLPlatform._remote_dir(job, attempt)
        q = shlex.quote
        entry = q(str(job_spec["entry"]))
        args = " ".join(q(str(a)) for a in job_spec.get("args", []))
        timeout = ""
        if self_stop and max_seconds:
            timeout = f"timeout --signal=TERM --kill-after=30 {int(max_seconds)} "
        lines = [
            "#!/bin/bash",
            f"# exprun 生成：job={job} attempt={attempt}。不含任何凭证。",
            f"cd {q(work)} || exit 1",
            # 非交互 SSH 起的 bash 没有 conda 的 PATH，AutoDL 镜像的 python 在 /root/miniconda3/bin
            "[ -d /root/miniconda3/bin ] && export PATH=/root/miniconda3/bin:$PATH",
            "mkdir -p out job",
            f"date +%s > {STARTED_FILE}",
        ]
        if self_stop and max_seconds:
            # 保险：入口卡死、timeout 也杀不掉时，仍到点关机。
            lines.append(f"( sleep {int(max_seconds) + 120}; sync; shutdown -h now || poweroff ) > /dev/null 2>&1 &")
        lines += [
            f"export EXPRUN_OUT_DIR={q(work + '/out')} EXPRUN_JOB_SPEC={q(work + '/job/exprun_job_spec.json')}",
            f"export EXPRUN_JOB={q(job)} EXPRUN_ATTEMPT={int(attempt)}",
            f"( cd job && tar -xzf ../{BUNDLE_NAME} && {timeout}python3 {entry} {args}".rstrip() + " ) > out/run.log 2>&1",
            "rc=$?",
            f"echo \"$rc\" > .exit.tmp && mv .exit.tmp out/{EXIT_CODE_FILE}",
        ]
        if self_stop:
            lines.append("sync; shutdown -h now || poweroff")
        return "\n".join(lines) + "\n"

    def submit(
        self,
        job: str,
        attempt: int,
        job_spec: dict,
        manifest: dict,
        self_stop: bool,
        max_seconds: int | None = None,
    ) -> dict:
        self._check_key(job, attempt)
        want_stop = bool(self_stop)
        marker = self._read_marker(job, attempt)
        if marker and marker.get("state") == "submitted" and isinstance(marker.get("instance_uuid"), str):
            return {"remote_id": self._remote_id(marker["instance_uuid"], job, attempt), "self_stop": bool(marker.get("self_stop", want_stop))}

        resources = job_spec.get("resources") if isinstance(job_spec, dict) else None
        uuid = resources.get("instance_uuid") if isinstance(resources, dict) else None
        if uuid is None:
            raise self._err("PLATFORM_UNSUPPORTED", platform="autodl", op="submit", reason="instance_uuid_missing")
        if not isinstance(uuid, str) or _UUID_RE.fullmatch(uuid) is None:
            raise self._err("INPUT_INVALID", field="resources.instance_uuid")
        if max_seconds is not None and (isinstance(max_seconds, bool) or not isinstance(max_seconds, int) or max_seconds <= 0):
            raise self._err("INPUT_INVALID", field="max_seconds")
        if marker and marker.get("state") == "pending" and self._started(uuid, job, attempt, "submit"):
            self._save_marker(job, attempt, dict(marker, state="submitted"))
            return {"remote_id": self._remote_id(uuid, job, attempt), "self_stop": bool(marker.get("self_stop", want_stop))}

        # 打包和 run.sh 用的任务规格先脱敏：JWT、SSH 密码（含 backend 已见过的原值）不得落进状态目录或远端文件。
        self._learn_spec(job_spec)
        bundle = self._build_bundle(manifest, self._scrub_spec(job_spec))
        if len(bundle) > config.AUTODL_MAX_BUNDLE_BYTES:
            raise self._err(
                "PLATFORM_UNSUPPORTED", platform="autodl", op="submit", reason="bundle_too_large",
                bytes=len(bundle), limit=config.AUTODL_MAX_BUNDLE_BYTES,
            )
        known = frozenset(self.redactor.secrets)
        pending = {
            "state": "pending", "job": job, "attempt": attempt, "instance_uuid": uuid,
            "self_stop": want_stop, "max_seconds": max_seconds, "submitted_ts": cost.now(),
        }
        self._boot(uuid, "submit", no_card=False)
        self._save_marker(job, attempt, pending)
        rdir = self._remote_dir(job, attempt)
        self._call("submit", self.backend.exec, uuid, f"mkdir -p {shlex.quote(rdir)}")
        # 开机或首次 SSH 连接时 backend 才读到实例的 SSH 口令：登记了新口令就按新口令重新脱敏、重新打包再写盘和上传。
        safe_spec = self._scrub_spec(job_spec)
        if frozenset(self.redactor.secrets) != known:
            bundle = self._build_bundle(manifest, safe_spec)
        work = self._work_dir(job, attempt)
        work.mkdir(parents=True, exist_ok=True)
        bundle_path, script_path = work / BUNDLE_NAME, work / RUN_SCRIPT_NAME
        atomic_write_bytes(bundle_path, bundle)
        atomic_write_bytes(script_path, self._run_script(job, attempt, safe_spec, want_stop, max_seconds).encode("utf-8"))
        self._call("submit", self.backend.upload, uuid, bundle_path, f"{rdir}/{BUNDLE_NAME}")
        self._call("submit", self.backend.upload, uuid, script_path, f"{rdir}/{RUN_SCRIPT_NAME}")
        launch = f"cd {shlex.quote(rdir)} && (nohup setsid bash {RUN_SCRIPT_NAME} > /dev/null 2>&1 < /dev/null &) ; echo launched"
        code, _out = self._call("submit", self.backend.exec, uuid, launch)
        if code != 0:
            raise self._err("PLATFORM_ERROR", op="submit", reason="launch_failed", exit_code=code)
        self._save_marker(job, attempt, dict(pending, state="submitted"))
        return {"remote_id": self._remote_id(uuid, job, attempt), "self_stop": want_stop}

    # ------------------------------------------------------------------ poll

    def _exit_phase(self, uuid: str, job: str, attempt: int, self_stop: bool, op: str) -> tuple[str, str] | None:
        raw = self._read_remote(uuid, op, f"{self._remote_dir(job, attempt)}/out/{EXIT_CODE_FILE}", 32)
        if raw is None:
            return None
        text = raw.decode("utf-8", "replace").strip()
        if text == "0":
            return "DONE", ""
        if not text.isdigit():
            return "FAILED", "exit=unknown"
        code = int(text)
        if code == TIMEOUT_EXIT and self_stop:
            return "FAILED", "max_seconds_exceeded; exit=124"
        return "FAILED", f"exit={code}"

    def poll(self, remote_id: str) -> dict:
        uuid, job, attempt = self._parse_remote(remote_id, "poll")
        marker = self._read_marker(job, attempt)
        st = self._status(uuid, "poll")
        alive = st in _UP or st in _DOWNING
        if st in _STARTING:
            return {"phase": "RUNNING", "instance_alive": True, "cost_cny": None, "message": "instance starting"}
        self_stop = bool(marker.get("self_stop")) if marker else False
        if st == "running":
            res = self._exit_phase(uuid, job, attempt, self_stop, "poll")
        else:
            with self._session(uuid, "poll"):
                res = self._exit_phase(uuid, job, attempt, self_stop, "poll")
            if res is None:
                res = ("FAILED", "instance_off_without_result")
        if res is None:
            return {"phase": "RUNNING", "instance_alive": True, "cost_cny": None, "message": ""}
        phase, message = res
        return {"phase": phase, "instance_alive": alive, "cost_cny": None, "message": message}

    # ------------------------------------------------------------------ outputs

    def list_outputs(self, remote_id: str) -> list[dict]:
        uuid, job, attempt = self._parse_remote(remote_id, "list_outputs")
        out_dir = f"{self._remote_dir(job, attempt)}/out"
        with self._session(uuid, "list_outputs"):
            try:
                raw = self.backend.list_files(uuid, out_dir)
            except AutoDLBackendError as exc:
                if exc.kind != "not_found":
                    raise self._err(
                        "PLATFORM_ERROR", op="list_outputs", reason=exc.kind,
                        message=self.redactor.text(exc.message)[:300],
                    ) from None
                raw = []
            except ExprunError as exc:
                raise self._clean(exc) from None
            except Exception as exc:  # noqa: BLE001
                raise self._err(
                    "PLATFORM_ERROR", op="list_outputs", reason="backend_exception", error=type(exc).__name__,
                    message=self.redactor.text(str(exc))[:300],
                ) from None
        items: list[dict] = []
        for it in raw if isinstance(raw, list) else []:
            p = it.get("path") if isinstance(it, dict) else None
            size = it.get("size") if isinstance(it, dict) else None
            sha = it.get("sha256") if isinstance(it, dict) else None
            if (
                not isinstance(p, str) or not self._safe_path(p)
                or isinstance(size, bool) or not isinstance(size, int) or size < 0
                or not (sha is None or isinstance(sha, str))
            ):
                raise self._err("PLATFORM_ERROR", op="list_outputs", reason="bad_response")
            items.append({"path": p, "size": size, "sha256": sha})
        return sorted(items, key=lambda i: i["path"])

    @staticmethod
    def _safe_path(path: str) -> bool:
        if not path or path.startswith("/") or "\\" in path or "\x00" in path:
            return False
        return all(seg not in ("", ".", "..") for seg in path.split("/"))

    def read_output(self, remote_id: str, path: str, offset: int, length: int) -> bytes:
        uuid, job, attempt = self._parse_remote(remote_id, "read_output")
        bad = self._err("PLATFORM_ERROR", op="read_output", remote_id=remote_id, path=self.redactor.text(path)[:200])
        for n in (offset, length):
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                raise bad
        if not isinstance(path, str) or not self._safe_path(path):
            raise bad
        if length == 0:
            return b""
        length = min(length, int(config.AUTODL_MAX_READ_BYTES))
        remote = f"{self._remote_dir(job, attempt)}/out/{path}"
        with self._session(uuid, "read_output"):
            try:
                data = self.backend.read_range(uuid, remote, offset, length)
            except AutoDLBackendError as exc:
                if exc.kind == "not_found":
                    raise bad from None
                raise self._err(
                    "PLATFORM_ERROR", op="read_output", reason=exc.kind, message=self.redactor.text(exc.message)[:300]
                ) from None
            except ExprunError as exc:
                raise self._clean(exc) from None
            except Exception as exc:  # noqa: BLE001
                raise self._err(
                    "PLATFORM_ERROR", op="read_output", reason="backend_exception", error=type(exc).__name__,
                    message=self.redactor.text(str(exc))[:300],
                ) from None
        if not isinstance(data, (bytes, bytearray)):
            raise self._err("PLATFORM_ERROR", op="read_output", reason="bad_response")
        return bytes(data[:length])

    # ------------------------------------------------------------------ stop

    def stop(self, remote_id: str) -> dict:
        uuid, job, attempt = self._parse_remote(remote_id, "stop")
        st = self._status(uuid, "stop")
        if st in _UP:
            self._call("stop", self.backend.power_off, uuid)
        for i in range(int(config.AUTODL_STOP_POLL_MAX)):
            st = self._status(uuid, "stop")
            if st not in _UP and st not in _DOWNING:
                break
            if i + 1 < int(config.AUTODL_STOP_POLL_MAX):
                self._sleep(config.AUTODL_STOP_POLL_SECONDS)
        else:
            raise self._err("PLATFORM_ERROR", op="stop", reason="still_running", instance=uuid, status=st)
        marker = self._read_marker(job, attempt)
        if marker is not None and not marker.get("stopped"):
            self._save_marker(job, attempt, dict(marker, stopped=True))
        return {"stopped": True, "cost_cny": None}
