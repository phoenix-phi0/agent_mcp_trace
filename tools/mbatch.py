# -*- coding: utf-8 -*-
"""MBatch：跟 cbatch 同样的批量接口，但只存任务、不起执行器。

cbatch.submit 是「提交就跑」：它起一个脱离进程的执行器去调 claude -p，
进度和输出写进 job.json。mbatch.submit 是「提交只存」：它只建任务目录、
写 job.json，状态停在 queued，什么都不跑。

执行端是 Muse：本机有个轮询（mbatch-watchdog hook，每 120 秒看一次
阿里云 ECS 上的 ~/.mbatch/jobs），一有 queued 的任务就唤醒 Muse；
Muse 认领（claim）之后自己做，做完把结果写回（set_task / finish），
状态变成 done / failed / partial。

所以这个模块里没有执行器、没有模型、没有权限模式——任务怎么做由
认领的 Muse 在做的时候判断。submit 的参数也因此比 cbatch 少：
只要 tasks / name / mode / cwd / timeout。

## 任务目录

跟 cbatch 一样的结构（job.json + 可选的 runner.log），放在
~/.mbatch/jobs/<job_id>/。job.json 的字段尽量跟 cbatch 一致，
现成的查状态工具（batch 状态页、detect 脚本）不用改就能读：

    {"id", "name", "mode", "cwd", "status", "created", "started",
     "finished", "pid": null, "executor": "muse",
     "claimed_by": null, "claimed_at": null,
     "options": {"timeout": 600, "executor": "muse"},
     "tasks": [{"prompt", "outfile", "status": "pending",
                "output": "", "error": "", "seconds": null,
                "engine_used": "muse"}]}

任务状态：pending（等做）/ running（在做）/ done / failed / cancelled。
整批状态：queued（等认领）/ running（已认领在做）/ done / failed /
partial（有的成有的败）/ cancelled。

## 对外接口（跟 cbatch.submit/status/wait/jobs/cancel/describe 对得上）

    from tools import mbatch

    j = mbatch.submit(["任务一", "任务二"])   # 只存，立刻返回
    mbatch.status(j["job_id"])                # 查进度
    mbatch.jobs()                             # 最近的任务
    mbatch.claim(j["job_id"])                 # 认领：queued -> running
    mbatch.set_task(j["job_id"], 0, output="…")  # 写一条的结果
    mbatch.finish(j["job_id"])                # 按各条结果结算整批
    mbatch.cancel(j["job_id"])                # 取消还没做完的
    mbatch.reclaim(j["job_id"])               # 认领后卡住的退回 queued
    mbatch.reclaim_stuck()                    # 认领超 15 分钟没写回的批量退回

cancel 只是改状态：Muse 每条开工前都会重读 job.json，看到 cancelled
就不做了；已经在做的那条由 Muse 自己停下，不像 cbatch 那样杀进程。
"""

import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from .zcode_tool import UnsafeWorkdirError, check_workdir

ROOT = Path(__file__).resolve().parents[1]

# 任务目录。环境变量可以改，测试用临时目录。
JOBS = Path(os.environ.get("MBATCH_HOME")
            or Path.home() / ".mbatch" / "jobs")

MAX_TASKS = 10
TASK_TIMEOUT = 600

# running 的任务多久没动静算卡住（reclaim 时不强制，只给人看）。
STALE_SECONDS = 4 * 3600


class MBatchError(Exception):
    pass


def _job_dir(job_id: str) -> Path:
    return JOBS / job_id


def _load(job_id: str) -> dict:
    f = _job_dir(job_id) / "job.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MBatchError(f"没有这个任务：{job_id}") from None


def _save(d: dict) -> None:
    """先写临时文件再改名：查状态的人随时在读，不能读到写了一半的。"""
    f = _job_dir(d["id"]) / "job.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, f)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _settle(d: dict) -> dict:
    """mbatch 没有执行器进程，所以没有 cbatch 那种「进程没了改 died」。

    queued / running 一直保持原样；认领后卡住的由人（或 Muse）调
    reclaim() 退回 queued，不在这里自动改——自动退回会把一个正在
    慢慢做的长任务误判成卡住。
    """
    return d


# ----------------------------------------------------------------------
# 对外接口


def submit(tasks, name: str = "", mode: str = "isolated", cwd: str = None,
           timeout: int = TASK_TIMEOUT) -> dict:
    """提交一批任务，只存不跑，立刻返回。

    tasks：提示词列表，或 {prompt, outfile} 字典列表。outfile 给了的话，
        那条的最终回复另存一份到这个文件（相对 cwd）——由做任务的 Muse
        在写结果时处理，不是这里。
    mode="isolated"：每条独立。默认这个。
    mode="share"：后一条接着前一条的上下文做（Muse 自己把握）。
    cwd：任务在哪个目录做，决定能看到哪些文件。默认当前目录。
        不收 ~、/、家目录和含 .ssh 等凭证的父目录（规则同 cbatch）。
    timeout：单条任务的秒数上限（给做任务的 Muse 参考，不是强制杀）。

    返回 {"job_id", "status", "tasks", "dir"}。
    """
    items = []
    for t in tasks:
        if isinstance(t, str) and t.strip():
            items.append({"prompt": t, "outfile": ""})
        elif isinstance(t, dict) and t.get("prompt"):
            items.append({"prompt": t["prompt"],
                          "outfile": t.get("outfile", "")})
        else:
            raise MBatchError(f"任务要是非空字符串或含 prompt 的字典，收到：{t!r}")

    if not items:
        raise MBatchError("一条任务都没有")
    if len(items) > MAX_TASKS:
        raise MBatchError(f"一次最多 {MAX_TASKS} 条，这次给了 {len(items)} 条。")
    if mode not in ("share", "isolated"):
        raise MBatchError(f"mode 只能是 share 或 isolated，收到：{mode}")

    try:
        cwd = check_workdir(cwd or os.getcwd())
    except UnsafeWorkdirError as e:
        raise MBatchError(f"cwd 不能用：{e}") from None

    # 编号跟 cbatch 一样：jobs() 按编号排新旧。
    now = datetime.now()
    job_id = now.strftime("%Y%m%d-%H%M%S-") + f"{now.microsecond // 1000:03d}" \
        + uuid.uuid4().hex[:4]
    jd = _job_dir(job_id)
    jd.mkdir(parents=True)

    d = {
        "id": job_id, "name": name, "mode": mode, "cwd": cwd,
        "status": "queued", "created": _now(), "started": None,
        "finished": None, "pid": None, "executor": "muse",
        "claimed_by": None, "claimed_at": None,
        "options": {"timeout": int(timeout), "executor": "muse"},
        "tasks": [dict(it, status="pending", output="", error="",
                       seconds=None, engine_used="muse") for it in items],
    }
    _save(d)
    # 注意：这里不像 cbatch 那样起执行器。任务就存在这里，等 Muse 轮询认领。
    return {"job_id": job_id, "status": "queued", "tasks": len(items),
            "dir": str(jd)}


def status(job_id: str, full: bool = False) -> dict:
    """查一个任务的进度和输出。

    full=False 时每条输出截断到 500 字，理由同 cbatch.status。
    """
    d = _settle(_load(job_id))
    done = sum(t["status"] not in ("pending", "running") for t in d["tasks"])
    d["progress"] = f"{done}/{len(d['tasks'])}"
    if not full:
        for t in d["tasks"]:
            out = t.get("output") or ""
            if len(out) > 500:
                t["output"] = out[:500] + f"…（还有 {len(out) - 500} 字）"
    return d


def wait(job_id: str, timeout: int = 300, every: int = 5) -> dict:
    """等一个任务跑完，返回最终状态。超时返回当前状态，不报错。"""
    deadline = time.time() + timeout
    while True:
        d = status(job_id)
        if d["status"] not in ("queued", "running"):
            return d
        if time.time() >= deadline:
            d["_note"] = f"等了 {timeout} 秒还在跑，这是中途状态"
            return d
        time.sleep(every)


def jobs(limit: int = 10) -> list:
    """最近的任务（新的在前），每个只给概要。"""
    if not JOBS.is_dir():
        return []
    out = []
    for jd in sorted(JOBS.iterdir(), reverse=True):
        if not (jd / "job.json").is_file():
            continue
        d = _settle(_load(jd.name))
        done = sum(t["status"] not in ("pending", "running") for t in d["tasks"])
        out.append({"id": d["id"], "name": d["name"], "status": d["status"],
                    "progress": f"{done}/{len(d['tasks'])}",
                    "created": d["created"]})
        if len(out) >= limit:
            break
    return out


def queued(limit: int = 20) -> list:
    """正在排队等认领的任务（新的在前），给轮询用的。

    每个条目带任务数和每条 prompt 的前 300 字，够唤醒的人判断要不要接；
    完整 prompt 在 claim() 返回的记录里。
    """
    if not JOBS.is_dir():
        return []
    out = []
    for jd in sorted(JOBS.iterdir(), reverse=True):
        if not (jd / "job.json").is_file():
            continue
        d = _settle(_load(jd.name))
        if d["status"] != "queued":
            continue
        out.append({"job_id": d["id"], "name": d["name"],
                    "created": d["created"],
                    "task_count": len(d["tasks"]),
                    "prompts": [(t.get("prompt") or "")[:300]
                                for t in d["tasks"]]})
        if len(out) >= limit:
            break
    return out


def cancel(job_id: str) -> dict:
    """取消：只改状态，不杀进程（没有执行器进程可杀）。

    已经认领在做的，Muse 下次读 job.json 时看到 cancelled 就停下。
    """
    d = _load(job_id)
    if d["status"] not in ("queued", "running"):
        return {"job_id": job_id, "status": d["status"], "note": "已经结束了"}
    d["status"] = "cancelled"
    d["finished"] = _now()
    for t in d["tasks"]:
        if t["status"] in ("pending", "running"):
            t["status"] = "cancelled"
    _save(d)
    return {"job_id": job_id, "status": "cancelled"}


def describe() -> str:
    """人话版的概况：执行端是 Muse 轮询、最近跑了什么。排查时先跑这个。"""
    lines = ["执行端：Muse（轮询认领，见 mbatch-watchdog hook）",
             f"任务目录：{JOBS}"]
    js = jobs(5)
    lines.append(f"最近 {len(js)} 个任务" if js else "还没有任务")
    for j in js:
        lines.append(f"  {j['id']}  {j['status']:10} {j['progress']:6} "
                     f"{j['name'][:30]}")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 认领 / 写结果：给轮询的 Muse 用的


def claim(job_id: str) -> dict:
    """认领一个 queued 的任务：queued -> running。

    只能认领 queued 的；已经 running / 结束的会报错，别重复做。
    返回整条记录（含每条的 prompt），认领的人直接按这个做。
    """
    d = _load(job_id)
    if d["status"] != "queued":
        raise MBatchError(f"认领不了：{job_id} 现在是 {d['status']}，不是 queued")
    d["status"] = "running"
    d["started"] = _now()
    d["claimed_by"] = "muse"
    d["claimed_at"] = _now()
    for t in d["tasks"]:
        if t["status"] == "pending":
            t["status"] = "running"
    _save(d)
    return d


def set_task(job_id: str, index: int, output: str = "", error: str = "",
             status: str = "done", seconds: float = None) -> dict:
    """写一条任务的结果。index 从 0 数。status 只能是 done / failed。"""
    if status not in ("done", "failed"):
        raise MBatchError(f"set_task 的 status 只能是 done / failed，收到：{status!r}")
    d = _load(job_id)
    try:
        t = d["tasks"][index]
    except IndexError:
        raise MBatchError(f"没有第 {index} 条任务，一共 {len(d['tasks'])} 条") from None
    t["output"] = output or ""
    t["error"] = error or ""
    t["status"] = status
    if seconds is not None:
        t["seconds"] = seconds
    _save(d)
    return t


def finish(job_id: str) -> dict:
    """按各条结果结算整批：全 done 就是 done；有败有成是 partial；
    全败是 failed。还没写结果的 pending/running 按 failed 计（没做完）。"""
    d = _load(job_id)
    if d["status"] not in ("queued", "running"):
        return {"job_id": job_id, "status": d["status"], "note": "已经结束了"}
    for t in d["tasks"]:
        if t["status"] in ("pending", "running"):
            t["status"] = "failed"
            t["error"] = (t.get("error") or "") + "（结束时还没写结果）"
    done = sum(t["status"] == "done" for t in d["tasks"])
    failed = sum(t["status"] == "failed" for t in d["tasks"])
    if failed == 0:
        d["status"] = "done"
    elif done == 0:
        d["status"] = "failed"
    else:
        d["status"] = "partial"
    d["finished"] = _now()
    _save(d)
    return d


def reclaim(job_id: str) -> dict:
    """认领后卡住的任务退回 queued（claimed 信息清掉，没做的条回 pending），
    等下一轮轮询再认领。已经结束的不能退回。"""
    d = _load(job_id)
    if d["status"] != "running":
        raise MBatchError(f"退回不了：{job_id} 现在是 {d['status']}，不是 running")
    d["status"] = "queued"
    d["started"] = None
    d["claimed_by"] = None
    d["claimed_at"] = None
    for t in d["tasks"]:
        if t["status"] == "running":
            t["status"] = "pending"
    _save(d)
    return {"job_id": job_id, "status": "queued"}


def reclaim_stuck(older_than_secs: int = 900) -> list:
    """把认领后卡住的 running 任务退回 queued（给轮询调）。

    只退认领超过 older_than_secs（默认 900 秒 = 15 分钟）还没写回的。
    15 分钟是实测最长做活（约 9 分钟，2026-11-27 第 23 步 9 分 05 秒）的 1.6 倍：正常任务几分钟就做完写回，
    超过这个时间没动静，认领的 worker 大概率已经没了。2026-11-19 就有
    一单死在写回前，挂了 5 个多小时才被人发现——那时没有任何自动回收。

    认领时间用 claimed_at（naive 本地时间）和本机 now 比。认领和回收
    都走 workbench exec，是同一台机器的同一个时钟；经 MCP 认领的
    claimed_at 会带另一套时区，那种任务要晚 1 小时才会被判定卡住，
    可以接受。

    已经写好结果的条目（done / failed）不动，只把还在 running 的条目
    回 pending；退回后轮询下一轮会当新任务重新唤醒 worker。
    """
    if not JOBS.is_dir():
        return []
    now = datetime.now()
    out = []
    for jd in sorted(JOBS.iterdir()):
        if not (jd / "job.json").is_file():
            continue
        d = _load(jd.name)
        if d["status"] != "running":
            continue
        claimed_at = d.get("claimed_at")
        if not claimed_at:
            continue
        try:
            age = (now - datetime.fromisoformat(claimed_at)).total_seconds()
        except ValueError:
            continue
        if age < older_than_secs:
            continue
        try:
            reclaim(d["id"])
        except MBatchError:
            continue
        out.append({"job_id": d["id"], "claimed_at": claimed_at,
                    "age_secs": int(age)})
    return out


# ----------------------------------------------------------------------
# 命令行：python -m tools.mbatch <submit|status|jobs|describe> ...

def _main(argv) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("用法：python -m tools.mbatch submit <提示词...> [--name 名字] [--cwd 目录]")
        print("      python -m tools.mbatch status <job_id>")
        print("      python -m tools.mbatch jobs [条数]")
        print("      python -m tools.mbatch describe")
        return 0
    cmd = argv[0]
    try:
        if cmd == "submit":
            rest = argv[1:]
            prompts = []
            name = ""
            cwd = None
            i = 0
            while i < len(rest):
                if rest[i] == "--name" and i + 1 < len(rest):
                    name = rest[i + 1]
                    i += 2
                elif rest[i] == "--cwd" and i + 1 < len(rest):
                    cwd = rest[i + 1]
                    i += 2
                elif rest[i].startswith("--"):
                    i += 1
                else:
                    prompts.append(rest[i])
                    i += 1
            print(json.dumps(submit(prompts, name=name, cwd=cwd),
                             ensure_ascii=False, indent=2))
        elif cmd == "status":
            print(json.dumps(status(argv[1], full=True),
                             ensure_ascii=False, indent=2))
        elif cmd == "jobs":
            print(json.dumps(jobs(int(argv[1]) if len(argv) > 1 else 10),
                             ensure_ascii=False, indent=2))
        elif cmd == "describe":
            print(describe())
        else:
            print(f"不认识的命令：{cmd}")
            return 2
    except MBatchError as e:
        print(f"mbatch: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
