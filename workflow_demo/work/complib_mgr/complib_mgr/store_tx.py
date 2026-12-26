"""原子存储事务与一致读（叶子）。

全项目唯一写『持久目标文件』的模块：
  - 保留名（事务日志、指针、暂存项）的识别规则，供创建与树扫描共用；
  - _lock_dir：把规范化绝对业务文件路径映射到应持有 flock 的目录；
  - _validate_batch_paths：同批目标的重复与路径前缀检查；
  - commit：跨多目录乐观并发原子批提交（单批单日志 redo）；
  - commit_strict：同一协议的严格提交，锁内强制核对全部旧 sha 与 guards，无「已达成」捷径；
  - read_consistent：共享锁下的一致读，遇未完成事务先整批前滚；
  - has_pending_tx：只读探测目录中是否有待恢复事务，不加锁、不前滚、不创建文件。

事务协议（日志 = 提交点）：
  1. 按规范路径排序，以目录描述符取排他 flock，先前滚已有未完成事务；
  2. 校验已达成 / 旧 sha，任一不符零写入；
  3. 先耐久写非主目录指针，再耐久发布主目录日志（提交点）；
  4. 逐项前滚（未达成才 replace / unlink，并 fsync 父目录）；
  5. 删日志并 fsync 主目录，再删指针并 fsync 各目录。
无匹配 tx_id 日志的指针一律忽略。
"""

from __future__ import annotations

import base64
import binascii
import errno
import fcntl
import json
import os
import re
import stat
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePath
from typing import Any

from complib_mgr.errors import ComplibError, FatalError, ValidationProblemError
from complib_mgr.models import CommitResult, canonical_sha256, is_runtime_artifact_path

JOURNAL_NAME = ".complib_tx_journal.json"
POINTER_PREFIX = ".complib_tx_ptr-"
POINTER_SUFFIX = ".json"
STAGE_PREFIX = ".complib_tx_stage-"
STAGE_SUFFIX = ".tmp"
LIB_DIR_NAME = "_lib"

_POINTER_RE = re.compile(r"\.complib_tx_ptr-.+\.json")
_STAGE_RE = re.compile(r"\.complib_tx_stage-.+\.tmp")


class StoreIOError(FatalError):
    """存储路径非法、目录锁不可用、磁盘 IO 或 fsync 失败：退出码 2。"""

    exit_code = 2


class ReadOnlyRecoveryError(FatalError):
    """存在未完成事务或需提交，但目录无写权限：退出码 2。"""

    exit_code = 2


class ConflictError(ValidationProblemError):
    """未达成目标不符合 expected_old_sha：退出码 1，本批零写入。"""

    exit_code = 1


MAX_ROUNDS = 8

_SHA_RE = re.compile(r"[0-9a-f]{64}")


def _hook(event: str, **info: Any) -> None:
    """测试注入点（故障注入 / 暂停）；生产中无操作。"""


# ---------------------------------------------------------------------------
# 保留名规则
# ---------------------------------------------------------------------------


def pointer_name(tx_id: str) -> str:
    """指针文件名 .complib_tx_ptr-<tx_id>.json。"""
    return f"{POINTER_PREFIX}{tx_id}{POINTER_SUFFIX}"


def stage_name(tx_id: str, index: int) -> str:
    """暂存项名 .complib_tx_stage-<tx_id>-<index>.tmp（文件与目录共用同一命名规则）。"""
    return f"{STAGE_PREFIX}{tx_id}-{index}{STAGE_SUFFIX}"


def is_staging_name(name: str) -> bool:
    """名字是否符合暂存项命名规则（不区分文件还是目录）。"""
    return _STAGE_RE.fullmatch(name) is not None


def is_reserved_name(name: str) -> bool:
    """名字是否被本模块保留：固定日志名、指针名或暂存项名。"""
    return (
        name == JOURNAL_NAME
        or _POINTER_RE.fullmatch(name) is not None
        or is_staging_name(name)
    )


# ---------------------------------------------------------------------------
# 路径校验与锁目录定位
# ---------------------------------------------------------------------------


def _checked_business_path(path: object) -> Path:
    """形状校验（不做 IO）：必须是绝对、已规范化、非根目录、不含保留名的路径。"""
    if not isinstance(path, PurePath):
        raise StoreIOError(f"目标路径必须是 Path，实际为 {type(path).__name__}")
    target = Path(path)
    if "\x00" in str(target):
        raise StoreIOError("目标路径含非法字符 NUL")
    if not target.is_absolute():
        raise StoreIOError(f"目标路径必须是绝对路径：{target}")
    if ".." in target.parts:
        raise StoreIOError(f"目标路径未规范化（含 ..）：{target}")
    if target.name == "":
        raise StoreIOError("目标路径不能是根目录")
    for part in target.parts[1:]:
        if is_reserved_name(part):
            raise StoreIOError(f"目标路径含事务保留名：{target}")
    return target


def _lstat(path: Path) -> os.stat_result | None:
    """探测路径本身（不跟随符号链接）；不存在返回 None，其他 IO 失败抛 StoreIOError。"""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreIOError(f"探测路径失败：{path}（{exc.strerror or exc}）") from exc


def _lock_dir(path: Path, *, for_write: bool) -> Path | None:
    """返回应对其持有 flock 的目录。

    规则：
      - 目标必须是普通文件或不存在；目录、符号链接、其他特殊文件非法。
      - 任一祖先不得是符号链接，且必须是目录（已存在的部分）。
      - 目标位于某个已存在的 _lib 目录之下（任意深度，中间目录可缺失）时，
        返回最外层已存在的 _lib 根，使同一棵 _lib 树共用一把锁。
      - 否则返回父目录；父目录缺失时：读返回 None，写抛 StoreIOError。
    仅做 os.lstat 探测，不创建任何东西。
    """
    target = _checked_business_path(path)

    lib_root: Path | None = None
    parent_missing = False
    # 自顶向下逐级探测祖先，遇到缺失即停止（更深层必然也不存在）。
    for ancestor in reversed(target.parents):
        st = _lstat(ancestor)
        if st is None:
            parent_missing = True
            break
        if stat.S_ISLNK(st.st_mode):
            raise StoreIOError(f"路径祖先含符号链接：{ancestor}")
        if not stat.S_ISDIR(st.st_mode):
            raise StoreIOError(f"路径祖先不是目录：{ancestor}")
        if lib_root is None and ancestor.name == LIB_DIR_NAME:
            lib_root = ancestor

    st_target = _lstat(target)
    if st_target is not None:
        if stat.S_ISLNK(st_target.st_mode):
            raise StoreIOError(f"目标是符号链接：{target}")
        if not stat.S_ISREG(st_target.st_mode):
            raise StoreIOError(f"目标不是普通文件：{target}")

    if lib_root is not None:
        return lib_root
    if parent_missing:
        if for_write:
            raise StoreIOError(f"普通写入目标的父目录不存在：{target.parent}")
        return None
    return target.parent


def _validate_batch_paths(paths: Sequence[Path]) -> None:
    """同批目标不得重复，也不得互为路径前缀（按路径组件比较，不是字符串前缀）。

    只做纯比较，不做文件系统探测；空批合法。
    """
    normalized = [Path(p) for p in paths]
    for i, left in enumerate(normalized):
        for right in normalized[i + 1 :]:
            if left == right:
                raise StoreIOError(f"同一批内目标重复：{left}")
            if _is_path_prefix(left, right) or _is_path_prefix(right, left):
                raise StoreIOError(f"同一批内目标互为路径前缀：{left} 与 {right}")


def _is_path_prefix(outer: Path, inner: Path) -> bool:
    """outer 是否是 inner 的真祖先（按组件）。"""
    return len(outer.parts) < len(inner.parts) and inner.parts[: len(outer.parts)] == outer.parts


# ---------------------------------------------------------------------------
# 底层 IO 原语（错误统一映射为 StoreIOError / ReadOnlyRecoveryError）
# ---------------------------------------------------------------------------

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_READONLY_ERRNOS = {errno.EACCES, errno.EPERM, errno.EROFS}


def _write_failure(exc: OSError, what: str) -> ComplibError:
    """写操作失败：权限 / 只读文件系统归为 ReadOnlyRecoveryError，其余为 StoreIOError。"""
    detail = f"{what}（{exc.strerror or exc}）"
    if isinstance(exc, PermissionError) or exc.errno in _READONLY_ERRNOS:
        return ReadOnlyRecoveryError(f"目录无写权限，无法{detail}")
    return StoreIOError(f"无法{detail}")


def _read_regular(path: Path) -> bytes | None:
    """不跟随符号链接读取普通文件；不存在（含父目录不存在）返回 None。只读打开，不创建。"""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StoreIOError(f"拒绝读取符号链接：{path}") from exc
        raise StoreIOError(f"读取文件失败：{path}（{exc.strerror or exc}）") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StoreIOError(f"不是普通文件：{path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise StoreIOError(f"读取文件失败：{path}（{exc.strerror or exc}）") from exc
    finally:
        os.close(fd)


def _read_target(path: Path) -> bytes | None:
    """读取提交目标当前字节：须为普通文件或不存在。"""
    st = _lstat(path)
    if st is None:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise StoreIOError(f"目标不是普通文件：{path}")
    return _read_regular(path)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
    except OSError as exc:
        raise StoreIOError(f"打开目录失败：{directory}（{exc.strerror or exc}）") from exc
    try:
        os.fsync(fd)
    except OSError as exc:
        raise StoreIOError(f"fsync 目录失败：{directory}（{exc.strerror or exc}）") from exc
    finally:
        os.close(fd)


def _unlink_quiet(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _write_durable(
    directory: Path, final_name: str, data: bytes, stage: str, mode: int | None = None
) -> None:
    """写暂存文件 → fsync → 原子 replace 到 final_name → fsync 目录。"""
    tmp = directory / stage
    final = directory / final_name
    try:
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW | _O_CLOEXEC, 0o644
        )
    except OSError as exc:
        raise _write_failure(exc, f"创建暂存文件 {tmp}") from exc
    try:
        try:
            if mode is not None:
                os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        _unlink_quiet(tmp)
        raise _write_failure(exc, f"写入暂存文件 {tmp}") from exc
    try:
        os.replace(tmp, final)
    except OSError as exc:
        _unlink_quiet(tmp)
        raise _write_failure(exc, f"替换 {final}") from exc
    _fsync_dir(directory)


def _unlink_durable(path: Path) -> None:
    """删除文件（已不存在视为成功）并 fsync 父目录。"""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise _write_failure(exc, f"删除 {path}") from exc
    _fsync_dir(path.parent)


def _check_writable(dirs: Sequence[Path]) -> None:
    for d in dirs:
        if not os.access(d, os.W_OK):
            raise ReadOnlyRecoveryError(f"目录无写权限：{d}")


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


# ---------------------------------------------------------------------------
# 目录锁
# ---------------------------------------------------------------------------


def _sorted_dirs(dirs: Any) -> list[Path]:
    return sorted({Path(d) for d in dirs}, key=str)


def _acquire(dirs: Sequence[Path], *, exclusive: bool) -> list[int]:
    """按规范路径顺序以只读目录描述符获取 flock；任何失败释放已持有的锁并抛 StoreIOError。"""
    fds: list[int] = []
    op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        for d in _sorted_dirs(dirs):
            fd = os.open(d, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
            fds.append(fd)
            fcntl.flock(fd, op)
    except OSError as exc:
        _release(fds)
        raise StoreIOError(f"获取目录锁失败：{exc.strerror or exc}") from exc
    return fds


def _release(fds: list[int]) -> None:
    for fd in reversed(fds):
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
    fds.clear()


# ---------------------------------------------------------------------------
# 日志与指针
# ---------------------------------------------------------------------------


def _abs_path(value: Any, what: str) -> Path:
    if not isinstance(value, str) or not value:
        raise StoreIOError(f"事务记录字段 {what} 非法")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise StoreIOError(f"事务记录字段 {what} 不是规范绝对路径：{value}")
    return path


def _parse_journal(journal_path: Path, raw: bytes) -> dict:
    """解析并校验主日志结构；不合法抛 StoreIOError。"""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StoreIOError(f"事务日志损坏：{journal_path}") from exc
    if not isinstance(data, dict):
        raise StoreIOError(f"事务日志结构非法：{journal_path}")
    tx_id = data.get("tx_id")
    dirs = data.get("dirs")
    entries = data.get("entries")
    if not isinstance(tx_id, str) or not tx_id:
        raise StoreIOError(f"事务日志缺 tx_id：{journal_path}")
    if not isinstance(dirs, list) or not dirs or not isinstance(entries, list):
        raise StoreIOError(f"事务日志缺 dirs / entries：{journal_path}")
    dir_paths = [_abs_path(d, "dirs") for d in dirs]
    if [str(d) for d in dir_paths] != sorted({str(d) for d in dir_paths}):
        raise StoreIOError(f"事务日志 dirs 未排序或重复：{journal_path}")
    if journal_path.parent != dir_paths[0]:
        raise StoreIOError(f"事务日志不在其首目录：{journal_path}")
    for entry in entries:
        if not isinstance(entry, dict):
            raise StoreIOError(f"事务日志条目非法：{journal_path}")
        target = _checked_business_path(_abs_path(entry.get("path"), "path"))
        if not any(d == target.parent or d in target.parents for d in dir_paths):
            raise StoreIOError(f"事务日志条目不在锁目录内：{target}")
        old = entry.get("expected_old_sha")
        if old is not None and not (isinstance(old, str) and _SHA_RE.fullmatch(old)):
            raise StoreIOError(f"事务日志 expected_old_sha 非法：{target}")
        op = entry.get("op")
        new_sha = entry.get("new_sha")
        staged = entry.get("staged_b64")
        if op == "write":
            if not (isinstance(new_sha, str) and _SHA_RE.fullmatch(new_sha)) or not isinstance(
                staged, str
            ):
                raise StoreIOError(f"事务日志写条目缺新值：{target}")
        elif op == "delete":
            if new_sha is not None or staged is not None:
                raise StoreIOError(f"事务日志删除条目不应带新值：{target}")
        else:
            raise StoreIOError(f"事务日志 op 非法：{target}")
    return data


def _load_journal(journal_path: Path) -> dict | None:
    raw = _read_regular(journal_path)
    if raw is None:
        return None
    return _parse_journal(journal_path, raw)


def _parse_pointer(pointer_path: Path) -> tuple[str, Path] | None:
    raw = _read_regular(pointer_path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StoreIOError(f"事务指针损坏：{pointer_path}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tx_id"), str):
        raise StoreIOError(f"事务指针结构非法：{pointer_path}")
    tx_id = data["tx_id"]
    if pointer_path.name != pointer_name(tx_id):
        raise StoreIOError(f"事务指针文件名与 tx_id 不符：{pointer_path}")
    journal_path = _abs_path(data.get("journal_path"), "journal_path")
    if journal_path.name != JOURNAL_NAME:
        raise StoreIOError(f"事务指针指向的不是事务日志：{pointer_path}")
    return tx_id, journal_path


def _pending_in_dirs(dirs: Sequence[Path]) -> dict[str, tuple[Path, dict]]:
    """在（已加锁的）目录中查找未完成事务：本目录主日志，或指针指向且 tx_id 匹配的日志。"""
    pending: dict[str, tuple[Path, dict]] = {}
    for d in dirs:
        journal_path = d / JOURNAL_NAME
        journal = _load_journal(journal_path)
        if journal is not None:
            pending.setdefault(journal["tx_id"], (journal_path, journal))
        try:
            names = sorted(os.listdir(d))
        except OSError as exc:
            raise StoreIOError(f"列举目录失败：{d}（{exc.strerror or exc}）") from exc
        for name in names:
            if _POINTER_RE.fullmatch(name) is None:
                continue
            parsed = _parse_pointer(d / name)
            if parsed is None:
                continue
            tx_id, target_journal = parsed
            if tx_id in pending:
                continue
            journal = _load_journal(target_journal)
            if journal is None or journal["tx_id"] != tx_id:
                continue  # 无匹配 tx_id 的旧指针：忽略
            pending[tx_id] = (target_journal, journal)
    return pending


# ---------------------------------------------------------------------------
# 前滚
# ---------------------------------------------------------------------------


def _ensure_parent(target: Path, dirs: Sequence[Path]) -> None:
    """为 _lib 树内目标耐久创建缺失的中间目录；普通目标父目录须已存在。"""
    missing: list[Path] = []
    current = target.parent
    while True:
        st = _lstat(current)
        if st is None:
            missing.append(current)
            current = current.parent
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise StoreIOError(f"目标祖先不是目录：{current}")
        break
    if not missing:
        return
    anchored = any(
        d.name == LIB_DIR_NAME and (d == current or d in current.parents) for d in dirs
    )
    if not anchored:
        raise StoreIOError(f"普通写入目标的父目录不存在：{target.parent}")
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o755)
        except FileExistsError:
            st = _lstat(directory)
            if st is None or not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
                raise StoreIOError(f"中间路径不是目录：{directory}")
            continue
        except OSError as exc:
            raise _write_failure(exc, f"创建目录 {directory}") from exc
        _fsync_dir(directory.parent)


def _apply_entry(entry: dict, index: int, tx_id: str, dirs: Sequence[Path]) -> None:
    """前滚单个条目：未达成才 replace / unlink，并 fsync 父目录。"""
    target = Path(entry["path"])
    st = _lstat(target)
    if st is not None and not stat.S_ISREG(st.st_mode):
        raise StoreIOError(f"目标不是普通文件：{target}")
    if entry["op"] == "delete":
        if st is None:
            # 已达成：可能是上次 unlink 后、fsync 前崩溃，补一次父目录 fsync 保证耐久。
            if _lstat(target.parent) is not None:
                _fsync_dir(target.parent)
            return
        _unlink_durable(target)
        return
    try:
        data = base64.b64decode(entry["staged_b64"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise StoreIOError(f"事务日志暂存字节损坏：{target}") from exc
    if canonical_sha256(data) != entry["new_sha"]:
        raise StoreIOError(f"事务日志暂存字节与 new_sha 不符：{target}")
    if st is not None:
        current = _read_regular(target)
        if current is not None and canonical_sha256(current) == entry["new_sha"]:
            _fsync_dir(target.parent)  # 已达成：补 fsync，防上次 replace 后未 fsync 即崩溃
            return
    _ensure_parent(target, dirs)
    mode = stat.S_IMODE(st.st_mode) if st is not None else None
    _write_durable(target.parent, target.name, data, stage_name(tx_id, index), mode)


def _roll_forward_locked(journal_path: Path, journal: dict) -> None:
    """调用方已持有日志全部目录的排他锁：整批前滚并清理日志与指针。"""
    tx_id = journal["tx_id"]
    dirs = [Path(d) for d in journal["dirs"]]
    _check_writable(dirs)
    for index, entry in enumerate(journal["entries"]):
        _apply_entry(entry, index, tx_id, dirs)
        _hook("entry_applied", tx_id=tx_id, index=index, path=Path(entry["path"]))
    _unlink_durable(journal_path)
    _hook("journal_removed", tx_id=tx_id)
    for d in dirs[1:]:
        _unlink_durable(d / pointer_name(tx_id))
        _hook("pointer_removed", tx_id=tx_id, dir=d)


def _recover_tx(journal_path: Path, tx_id: str) -> None:
    """未持锁时恢复一个事务：按序取日志全部目录排他锁，复核 tx_id 后整批前滚。"""
    journal = _load_journal(journal_path)
    if journal is None or journal["tx_id"] != tx_id:
        return
    fds = _acquire([Path(d) for d in journal["dirs"]], exclusive=True)
    try:
        journal = _load_journal(journal_path)
        if journal is None or journal["tx_id"] != tx_id:
            return
        _roll_forward_locked(journal_path, journal)
    finally:
        _release(fds)


def _recover_held(held: Sequence[Path]) -> list[tuple[Path, str]]:
    """持有 held 排他锁时：就地前滚锁集合内的事务，返回需扩大锁集合才能恢复的事务。"""
    held_set = set(held)
    for _ in range(MAX_ROUNDS):
        pending = _pending_in_dirs(held)
        inside = [
            (jp, j)
            for _tx, (jp, j) in sorted(pending.items())
            if {Path(d) for d in j["dirs"]} <= held_set
        ]
        if not inside:
            return [(jp, tx) for tx, (jp, _j) in sorted(pending.items())]
        for jp, j in inside:
            _roll_forward_locked(jp, j)
    raise StoreIOError("持锁前滚后仍有未完成事务")


# ---------------------------------------------------------------------------
# commit
# ---------------------------------------------------------------------------


def _normalize_batch(
    batch: Sequence[tuple[Path, str | None, bytes | None]],
) -> list[tuple[Path, str | None, bytes | None]]:
    if isinstance(batch, (str, bytes)):
        raise StoreIOError("batch 必须是三元组序列")
    items: list[tuple[Path, str | None, bytes | None]] = []
    for item in batch:
        if not isinstance(item, tuple) or len(item) != 3:
            raise StoreIOError("batch 每项必须是 (path, expected_old_sha, new_bytes) 三元组")
        path, old, new = item
        target = _checked_business_path(path)
        if old is not None and not (isinstance(old, str) and _SHA_RE.fullmatch(old)):
            raise StoreIOError(f"expected_old_sha 必须是 None 或 64 位小写十六进制：{target}")
        if new is not None and not isinstance(new, bytes):
            raise StoreIOError(f"新值必须是 bytes 或 None：{target}")
        items.append((target, old, new))
    return items


def commit(batch: Sequence[tuple[Path, str | None, bytes | None]]) -> CommitResult:
    """跨目录乐观并发原子批提交。见模块文档的事务协议。"""
    items = _normalize_batch(batch)
    _validate_batch_paths([p for p, _o, _n in items])
    final_shas: dict[Path, str | None] = {
        p: (canonical_sha256(new) if new is not None else None) for p, _o, new in items
    }
    if not items:
        return CommitResult(applied=False, already_current=True, shas=final_shas)
    lock_of = {p: _lock_dir(p, for_write=True) for p, _o, _n in items}
    dirs = _sorted_dirs(lock_of.values())
    return _with_exclusive_locks(dirs, lambda: _commit_locked(items, lock_of, final_shas))


def _with_exclusive_locks(dirs: Sequence[Path], action: Any) -> CommitResult:
    """按序取 dirs 的排他锁、先前滚锁内未完成事务，无待恢复事务时在同一次持锁内执行 action。

    锁集合外的未完成事务放锁后单独恢复，再重取锁重试，最多 MAX_ROUNDS 轮。
    """
    for _ in range(MAX_ROUNDS):
        outside: list[tuple[Path, str]] = []
        fds = _acquire(dirs, exclusive=True)
        try:
            outside = _recover_held(dirs)
            if not outside:
                return action()
        finally:
            _release(fds)
        for journal_path, tx_id in outside:
            _recover_tx(journal_path, tx_id)
    raise StoreIOError(f"{MAX_ROUNDS} 轮内无法在无未完成事务的状态下提交")


def _commit_locked(
    items: list[tuple[Path, str | None, bytes | None]],
    lock_of: dict[Path, Path | None],
    final_shas: dict[Path, str | None],
) -> CommitResult:
    todo: list[tuple[Path, str | None, bytes | None]] = []
    conflicts: list[str] = []
    for path, old, new in items:
        current = _read_target(path)
        if new is None:
            achieved = current is None
        else:
            achieved = current is not None and canonical_sha256(current) == final_shas[path]
        if achieved:
            continue
        current_sha = canonical_sha256(current) if current is not None else None
        if current_sha != old:
            conflicts.append(f"{path}（期望 {old}，实际 {current_sha}）")
        else:
            todo.append((path, old, new))
    if conflicts:
        raise ConflictError("旧 sha 不符，本批未写入：" + "；".join(conflicts))
    if not todo:
        return CommitResult(applied=False, already_current=True, shas=final_shas)
    _journal_and_apply_locked(todo, lock_of, final_shas)
    return CommitResult(applied=True, already_current=False, shas=final_shas)


def _journal_and_apply_locked(
    todo: list[tuple[Path, str | None, bytes | None]],
    lock_of: dict[Path, Path | None],
    final_shas: dict[Path, str | None],
) -> None:
    """调用方已持有全部锁目录排他锁、且已完成核对：写指针与日志（提交点）后整批前滚。"""
    tx_id = uuid.uuid4().hex
    tx_dirs = _sorted_dirs(lock_of[p] for p, _o, _n in todo)
    _check_writable(tx_dirs)
    primary = tx_dirs[0]
    journal_path = primary / JOURNAL_NAME
    journal = {
        "tx_id": tx_id,
        "dirs": [str(d) for d in tx_dirs],
        "entries": [
            {
                "path": str(path),
                "expected_old_sha": old,
                "op": "delete" if new is None else "write",
                "new_sha": None if new is None else final_shas[path],
                "staged_b64": None if new is None else base64.b64encode(new).decode("ascii"),
            }
            for path, old, new in todo
        ],
    }
    pointer_bytes = _dumps({"tx_id": tx_id, "journal_path": str(journal_path)})
    try:
        for d in tx_dirs[1:]:
            _write_durable(d, pointer_name(tx_id), pointer_bytes, stage_name(f"{tx_id}-ptr", 0))
        _hook("pointers_written", tx_id=tx_id)
        _write_durable(primary, JOURNAL_NAME, _dumps(journal), stage_name(f"{tx_id}-journal", 0))
    except ComplibError:
        # 指针可能已 replace 成功但目录 fsync 失败，故对全部非主目录尽力清理。
        _abort_uncommitted(journal_path, tx_id, tx_dirs[1:])
        raise
    _hook("journal_published", tx_id=tx_id)
    _roll_forward_locked(journal_path, journal)


# ---------------------------------------------------------------------------
# commit_strict
# ---------------------------------------------------------------------------


def _normalize_guards(guards: Sequence[tuple[Path, str | None]]) -> list[tuple[Path, str | None]]:
    if isinstance(guards, (str, bytes)):
        raise StoreIOError("guards 必须是二元组序列")
    items: list[tuple[Path, str | None]] = []
    for item in guards:
        if not isinstance(item, tuple) or len(item) != 2:
            raise StoreIOError("guards 每项必须是 (path, expected_sha) 二元组")
        path, expected = item
        target = _checked_business_path(path)
        if expected is not None and not (
            isinstance(expected, str) and _SHA_RE.fullmatch(expected)
        ):
            raise StoreIOError(f"guard expected_sha 必须是 None 或 64 位小写十六进制：{target}")
        items.append((target, expected))
    return items


def commit_strict(
    batch: Sequence[tuple[Path, str | None, bytes | None]],
    *,
    guards: Sequence[tuple[Path, str | None]] = (),
) -> CommitResult:
    """严格原子批提交：锁内对每个 batch 目标和 guard 强制核对旧 sha，无「已达成」捷径。

    路径规则、锁目录、排序排他 flock、先前滚、日志与前滚流程同 commit；锁集合另含
    guards 的锁目录。guards 只加锁核对、不写、不进日志。核对与写入在同一次持锁内完成。
    """
    items = _normalize_batch(batch)
    guard_items = _normalize_guards(guards)
    # batch 与 guards 合并做重复 / 互为前缀检查：重复即 StoreIOError。
    _validate_batch_paths([p for p, _o, _n in items] + [p for p, _e in guard_items])
    final_shas: dict[Path, str | None] = {
        p: (canonical_sha256(new) if new is not None else None) for p, _o, new in items
    }
    lock_of: dict[Path, Path | None] = {p: _lock_dir(p, for_write=True) for p, _o, _n in items}
    # guard 只读：父目录缺失时无需加锁（该 guard 必然不存在，store_tx 不会创建普通父目录）。
    guard_locks = [_lock_dir(p, for_write=False) for p, _e in guard_items]
    dirs = _sorted_dirs(
        [d for d in lock_of.values() if d is not None] + [d for d in guard_locks if d is not None]
    )
    return _with_exclusive_locks(
        dirs, lambda: _commit_strict_locked(items, guard_items, lock_of, final_shas)
    )


def _commit_strict_locked(
    items: list[tuple[Path, str | None, bytes | None]],
    guard_items: list[tuple[Path, str | None]],
    lock_of: dict[Path, Path | None],
    final_shas: dict[Path, str | None],
) -> CommitResult:
    conflicts: list[str] = []
    checks = [(p, old) for p, old, _n in items] + [(p, exp) for p, exp in guard_items]
    for path, expected in checks:
        current = _read_target(path)
        current_sha = canonical_sha256(current) if current is not None else None
        if current_sha != expected:
            conflicts.append(f"{path}（期望 {expected}，实际 {current_sha}）")
    if conflicts:
        raise ConflictError("旧 sha 不符，本批未写入：" + "；".join(conflicts))
    if items:
        _journal_and_apply_locked(items, lock_of, final_shas)
    return CommitResult(applied=bool(items), already_current=False, shas=final_shas)


def _abort_uncommitted(journal_path: Path, tx_id: str, written: Sequence[Path]) -> None:
    """提交点之前失败：尽力删除本批已写指针；若日志其实已可见则保留，留待前滚。"""
    try:
        journal = _load_journal(journal_path)
    except ComplibError:
        return
    if journal is not None and journal["tx_id"] == tx_id:
        return
    for d in written:
        _unlink_quiet(d / pointer_name(tx_id))
        try:
            _fsync_dir(d)
        except ComplibError:
            pass


# ---------------------------------------------------------------------------
# read_consistent
# ---------------------------------------------------------------------------


def _tree_lock_dir(tree: Path) -> Path | None:
    """lib_trees 的锁目录：最外层既有 _lib 根。

    路径中没有 _lib 组件为不支持路径；树本身缺失但其上已有既有 _lib 根时仍锁该根
    （其中可能有待前滚的事务会创建这棵子树），遍历在锁内再判断是否存在；
    连 _lib 根都不存在时返回 None（store_tx 不会创建 _lib 根）。
    """
    if LIB_DIR_NAME not in tree.parts:
        raise StoreIOError(f"lib_trees 必须位于 _lib 内：{tree}")
    lib_root: Path | None = None
    for ancestor in [*reversed(tree.parents), tree]:
        st = _lstat(ancestor)
        if st is None:
            return lib_root
        if stat.S_ISLNK(st.st_mode):
            raise StoreIOError(f"路径含符号链接：{ancestor}")
        if not stat.S_ISDIR(st.st_mode):
            raise StoreIOError(f"lib_trees 路径不是目录：{ancestor}")
        if lib_root is None and ancestor.name == LIB_DIR_NAME:
            lib_root = ancestor
    if lib_root is None:
        raise StoreIOError(f"lib_trees 必须是既有 _lib 根：{tree}")
    return lib_root


def _walk_tree(directory: Path, out: dict[Path, bytes | None]) -> None:
    try:
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        raise StoreIOError(f"列举目录失败：{directory}（{exc.strerror or exc}）") from exc
    for entry in entries:
        if is_reserved_name(entry.name) or is_runtime_artifact_path(entry.name):
            continue
        path = directory / entry.name
        try:
            if entry.is_symlink():
                raise StoreIOError(f"lib 树内拒绝符号链接：{path}")
            if entry.is_dir(follow_symlinks=False):
                _walk_tree(path, out)
            elif entry.is_file(follow_symlinks=False):
                data = _read_regular(path)
                if data is None:
                    raise StoreIOError(f"持锁期间文件消失：{path}")
                out[path] = data
            else:
                raise StoreIOError(f"lib 树内不支持的文件类型：{path}")
        except OSError as exc:
            raise StoreIOError(f"探测失败：{path}（{exc.strerror or exc}）") from exc


def _data_tree_lock_dirs(tree: Path) -> set[Path]:
    """普通目录中的每个现存父目录使用与提交相同的锁。"""
    for ancestor in [*reversed(tree.parents), tree]:
        st = _lstat(ancestor)
        if st is None:
            return set()
        if not stat.S_ISDIR(st.st_mode):
            raise StoreIOError(f"data_trees 路径不是普通目录：{ancestor}")
    if LIB_DIR_NAME in tree.parts:
        return {_tree_lock_dir(tree)}
    dirs = {tree}
    try:
        with os.scandir(tree) as entries:
            for entry in entries:
                if is_reserved_name(entry.name) or is_runtime_artifact_path(entry.name):
                    continue
                if entry.is_symlink():
                    raise StoreIOError(f"data_trees 拒绝符号链接：{entry.path}")
                if entry.is_dir(follow_symlinks=False):
                    dirs.update(_data_tree_lock_dirs(Path(entry.path)))
    except OSError as exc:
        raise StoreIOError(f"列举目录失败：{tree}（{exc}）") from exc
    return dirs


def read_consistent(
    paths: Sequence[Path], *, lib_trees: Sequence[Path] = (),
    data_trees: Sequence[Path] = (),
) -> dict[Path, bytes | None]:
    """共享锁下一致读整批；遇未完成事务先整批前滚，最多 MAX_ROUNDS 轮。"""
    targets = [_checked_business_path(p) for p in paths]
    trees = [_checked_business_path(t) for t in lib_trees]
    lock_dirs: set[Path] = set()
    for target in targets:
        d = _lock_dir(target, for_write=False)
        if d is not None:
            lock_dirs.add(d)
    live_trees: list[Path] = []
    for tree in trees:
        d = _tree_lock_dir(tree)
        if d is not None:
            lock_dirs.add(d)
            live_trees.append(tree)
    for raw_tree in data_trees:
        tree = _checked_business_path(raw_tree)
        data_dirs = _data_tree_lock_dirs(tree)
        if data_dirs:
            lock_dirs.update(data_dirs)
            live_trees.append(tree)
    dirs = _sorted_dirs(lock_dirs)

    for _ in range(MAX_ROUNDS):
        pending: dict[str, tuple[Path, dict]] = {}
        fds = _acquire(dirs, exclusive=False)
        try:
            pending = _pending_in_dirs(dirs)
            if not pending:
                result: dict[Path, bytes | None] = {}
                for index, target in enumerate(targets):
                    _hook("read_file", index=index, path=target)
                    result[target] = _read_regular(target)
                for tree in live_trees:
                    st = _lstat(tree)
                    if st is None:
                        continue  # 锁内确认子树不存在：无隐式条目
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                        raise StoreIOError(f"lib_trees 路径不是目录：{tree}")
                    _walk_tree(tree, result)
                return result
        finally:
            _release(fds)
        for tx_id, (journal_path, _journal) in sorted(pending.items()):
            _recover_tx(journal_path, tx_id)
    raise StoreIOError(f"{MAX_ROUNDS} 轮内无法获得无未完成事务的一致快照")


# ---------------------------------------------------------------------------
# has_pending_tx（只读探测）
# ---------------------------------------------------------------------------


def has_pending_tx(dirs: Sequence[Path]) -> bool:
    """只读探测 dirs 中是否有待恢复事务：存在事务日志，或存在其日志仍在的指针。

    不加排他锁、不前滚、不创建任何文件（包括锁文件、锁目录）；
    目录不存在按 False；无匹配日志的孤立指针不算。
    列目录、读日志或指针失败，以及目录为符号链接或非目录，抛 StoreIOError。
    """
    existing: list[Path] = []
    for raw in dirs:
        d = Path(raw)
        st = _lstat(d)
        if st is None:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise StoreIOError(f"探测目标不是普通目录：{d}")
        existing.append(d)
    return bool(_pending_in_dirs(_sorted_dirs(existing)))
