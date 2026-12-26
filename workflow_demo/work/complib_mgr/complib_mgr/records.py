"""ECR/ECO/APPLY/基线只读查询（经 store_tx.read_consistent，不读 CATALOG/STATE，不写文件）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from complib_mgr.change import ECRStateError, _dump
from complib_mgr.config import ComplibConfig
from complib_mgr.errors import FatalError, ValidationProblemError
from complib_mgr.models import canonical_sha256
from complib_mgr.store_tx import commit, read_consistent

_ECR_RE = re.compile(r"^ECR-[1-9][0-9]*$")
_ECO_RE = re.compile(r"^ECO-[1-9][0-9]*$")


class RecordNotFoundError(ValidationProblemError):
    """记录 id 非法或记录不存在：退出码 1。"""

    exit_code = 1


class RecordFormatError(FatalError):
    """记录文件不是合法 JSON 对象：退出码 2。"""

    exit_code = 2


def _read_json(path: Path) -> dict[str, Any] | None:
    """经 read_consistent 读单个 JSON 对象文件；不存在返回 None。"""
    raw = read_consistent([path]).get(path)
    if raw is None:
        return None
    return _parse_json(path, raw)


def _parse_json(path: Path, raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RecordFormatError(f"记录文件不是合法 JSON：{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RecordFormatError(f"记录文件不是 JSON 对象：{path}")
    return data


def _public_ecr(record: dict[str, Any]) -> dict[str, Any]:
    """去掉 staged_* 的 base64 内容，换成排序后的路径列表。"""
    if record.get("schema") == "ecr.v2":
        return record
    out = dict(record)
    for key, new_key in (
        ("staged_artifacts", "staged_artifact_paths"),
        ("staged_tests", "staged_test_paths"),
    ):
        staged = out.pop(key, None)
        out[new_key] = sorted(staged) if isinstance(staged, dict) else []
    return out


def _matching_files(
    snapshot: dict[Path, bytes | None], directory: Path, pattern: str,
) -> list[tuple[tuple[int, ...], Path, bytes]]:
    """按文件名中的数字编号排序，只取目录直接子文件。"""
    items = []
    for path, raw in snapshot.items():
        if path.parent != directory or raw is None:
            continue
        match = re.fullmatch(pattern, path.name)
        if match is not None:
            items.append((tuple(int(n) for n in match.groups()), path, raw))
    return sorted(items, key=lambda item: item[0])


def _list_records(directory: Path, pattern: str) -> list[dict[str, Any]]:
    snapshot = read_consistent([], data_trees=[directory])
    return [_parse_json(path, raw) for _, path, raw in
            _matching_files(snapshot, directory, pattern)]


def _get(dir_: Path, rid: Any, pattern: re.Pattern[str], what: str) -> dict[str, Any]:
    if not isinstance(rid, str) or not pattern.match(rid):
        raise RecordNotFoundError(f"{what} 编号非法或不存在：{rid!r}")
    rec = _read_json(dir_ / f"{rid}.json")
    if rec is None:
        raise RecordNotFoundError(f"{what} 不存在：{rid}")
    return rec


def list_ecrs(config: ComplibConfig) -> list[dict[str, Any]]:
    return [_public_ecr(r) for r in _list_records(config.changes_dir, r"ECR-([1-9][0-9]*)\.json")]


def get_ecr(config: ComplibConfig, ecr_id: str) -> dict[str, Any]:
    return _public_ecr(_get(config.changes_dir, ecr_id, _ECR_RE, "ECR"))


def list_ecos(config: ComplibConfig) -> list[dict[str, Any]]:
    return _list_records(config.changes_dir, r"ECO-([1-9][0-9]*)\.json")


def get_eco(config: ComplibConfig, eco_id: str) -> dict[str, Any]:
    return _get(config.changes_dir, eco_id, _ECO_RE, "ECO")


def list_applies(config: ComplibConfig, eco_id: str | None = None) -> list[dict[str, Any]]:
    if eco_id is not None and (not isinstance(eco_id, str) or not _ECO_RE.match(eco_id)):
        raise RecordNotFoundError(f"ECO 编号非法或不存在：{eco_id!r}")
    snapshot = read_consistent([], data_trees=[config.changes_dir])
    if eco_id is not None:
        eco_path = config.changes_dir / f"{eco_id}.json"
        eco_raw = snapshot.get(eco_path)
        if eco_raw is None:
            raise RecordNotFoundError(f"ECO 不存在：{eco_id}")
        _parse_json(eco_path, eco_raw)

    internal_fields = (
        "recovery_snapshot", "old_fingerprint", "target_fingerprint",
        "old_manifest_sha", "target_manifest_sha", "lock_ref",
    )
    items = []
    for (eco_number, _), path, raw in _matching_files(
        snapshot, config.changes_dir, r"APPLY-ECO-([1-9][0-9]*)-([1-9][0-9]*)\.json",
    ):
        if eco_id is not None and eco_id != f"ECO-{eco_number}":
            continue
        record = _parse_json(path, raw)
        if not isinstance(record.get("results"), list):
            raise RecordFormatError(f"APPLY 记录或 results 格式非法：{path}")
        for row in record["results"]:
            if not isinstance(row, dict):
                raise RecordFormatError(f"APPLY results 项不是 JSON 对象：{path}")
            for field in internal_fields:
                row.pop(field, None)
        items.append(record)
    return items


def list_baselines(config: ComplibConfig) -> list[dict[str, Any]]:
    return _list_records(config.baselines_dir, r"([1-9][0-9]*)\.json")


def get_baseline(config: ComplibConfig, seq: int) -> dict[str, Any]:
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise RecordNotFoundError(f"基线序号非法：{seq!r}")
    rec = _read_json(config.baselines_dir / f"{seq}.json")
    if rec is None:
        raise RecordNotFoundError(f"基线不存在：{seq}")
    return rec


def reject_ecr(config: ComplibConfig, ecr_id: str, *, rejector: str, reason: str) -> dict[str, Any]:
    """旧单按原始字节提交驳回，新单委托 change 原子驳回。"""
    for label, val in (("rejector", rejector), ("reason", reason)):
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{label} 必须是非空字符串")
        try:
            val.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{label} 无法编码") from exc
    if not isinstance(ecr_id, str) or not _ECR_RE.match(ecr_id):
        raise RecordNotFoundError(f"ECR 编号非法或不存在：{ecr_id!r}")
    path = config.changes_dir / f"{ecr_id}.json"
    raw = read_consistent([path]).get(path)
    if raw is None:
        raise RecordNotFoundError(f"ECR 不存在：{ecr_id}")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RecordFormatError(f"记录文件不是合法 JSON：{path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise RecordFormatError(f"记录文件不是 JSON 对象：{path}")
    if doc.get("schema") == "ecr.v2":
        from complib_mgr.change import reject_ecr_atomic
        return reject_ecr_atomic(config, ecr_id, rejector=rejector, reason=reason)
    if doc.get("status") not in ("pending_review", "pending", "open"):
        raise ECRStateError(f"{ecr_id} 状态为 {doc.get('status')!r}，不能驳回")
    doc["status"] = "rejected"
    doc["rejected_by"] = rejector
    doc["reject_reason"] = reason
    commit([(path, canonical_sha256(raw), _dump(doc))])
    return _public_ecr(doc)
