from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Optional

from .archiver import (
    MANIFEST, SUMS, _matching_sums, _overlap, _parse_manifest, _read_metadata, verify_archive,
)
from .formatters import format_bytes
from .mount_guard import inspect_mount, read_mounts
from .walker import iso_now

INDEX_JSONL = "ARCHIVE_INDEX.jsonl"
INDEX_MD = "ARCHIVE_INDEX.md"
INDEX_LOCK = ".storage_audit_index.lock"


def _write_verified(path: Path, data: bytes) -> None:
    mount = inspect_mount(str(path.parent))
    if mount and mount.blocked:
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError(f"映射目标必须是无其他硬链接的常规文件：{path}")
        with path.open("wb") as stream:
            stream.write(data)
            stream.flush()
    else:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    actual = path.read_bytes()
    if len(actual) != len(data) or hashlib.sha256(actual).digest() != hashlib.sha256(data).digest():
        raise RuntimeError(f"映射文件回读校验失败：{path}")


@contextmanager
def _index_lock(index_dir: Path, timeout_s: float = 30.0):
    lock_path = index_dir / INDEX_LOCK
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"等待索引锁超时：{lock_path}")
            time.sleep(min(0.05, remaining))
    try:
        os.close(descriptor)
        yield
    finally:
        lock_path.unlink()


def _archive_metadata(archive_dir: Path) -> dict:
    archive_dir = archive_dir.resolve()
    manifest_data = _read_metadata(archive_dir / MANIFEST)
    sums_data = _read_metadata(archive_dir / SUMS)
    manifest = _parse_manifest(manifest_data)
    source = manifest.get("source_path")
    if not isinstance(source, str) or not source.strip() or "\x00" in source:
        raise ValueError("归档清单的 source_path 无效。")
    for field in ("compress", "finished_at", "verify_cmd", "restore_cmd"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise ValueError(f"归档清单的 {field} 无效。")
    errors = []
    _matching_sums(sums_data, manifest["shards"], errors)
    if errors:
        raise ValueError("\n".join(errors))
    for shard in manifest["shards"]:
        path = archive_dir / shard["name"]
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != shard["bytes"]:
            raise ValueError(f"分片类型或大小与归档清单不一致：{path}")
    return {
        "manifest": manifest, "archive_dir": str(archive_dir), "source_path": source,
        "manifest_sha256": hashlib.sha256(manifest_data).hexdigest(),
        "sha256sums_sha256": hashlib.sha256(sums_data).hexdigest(),
    }


def validate_archive_receipt(archive_dir: Path, verify_json: Optional[Path] = None) -> dict:
    metadata = _archive_metadata(archive_dir)
    manifest = metadata["manifest"]
    archive_dir = Path(metadata["archive_dir"])
    if verify_json is None:
        receipt = verify_archive(archive_dir)
    else:
        receipt = json.loads(verify_json.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or receipt.get("ok") is not True or receipt.get("errors") != []:
        errors = receipt.get("errors") if isinstance(receipt, dict) else None
        raise ValueError(f"归档校验未通过：{errors}")
    reported_dir = receipt.get("archive_dir")
    if not isinstance(reported_dir, str) or not reported_dir or Path(reported_dir).resolve() != archive_dir:
        raise ValueError("校验凭据的 archive_dir 与归档目录不一致。")
    for field, expected in (
        ("shard_count", manifest["shard_count"]), ("verified_shards", manifest["shard_count"]),
        ("total_bytes", manifest["total_archive_bytes"]),
    ):
        if type(receipt.get(field)) is not int or receipt[field] != expected:
            raise ValueError(f"校验凭据的 {field} 与归档清单不一致。")
    for field in ("manifest_sha256", "sha256sums_sha256"):
        if (verify_json is None or receipt.get(field) is not None) and receipt.get(field) != metadata[field]:
            raise ValueError(f"校验凭据的 {field} 与当前归档元数据不一致。")
    return {**metadata, "verify_receipt": receipt}


def default_tombstone_path(source_path: Path) -> Path:
    return source_path.parent / f"{source_path.name}.MOVED_TO_OSS.md"


def _mapping_paths(metadata: dict, tombstone_path: Optional[Path], write_tombstone: bool,
                   index_dirs: tuple[Path, ...], verify_json: Optional[Path]) -> tuple:
    source = Path(metadata["source_path"])
    archive_dir = Path(metadata["archive_dir"])
    tombstone = (tombstone_path or default_tombstone_path(source)).resolve() if write_tombstone else None
    indexes = tuple(dict.fromkeys(path.resolve() for path in index_dirs))
    index_paths = {index / name for index in indexes for name in (INDEX_JSONL, INDEX_MD, INDEX_LOCK)}
    archive_paths = {archive_dir / name for name in (MANIFEST, SUMS, ".cpfs_archive.lock")}
    archive_paths.update(archive_dir / shard["name"] for shard in metadata["manifest"]["shards"])
    if tombstone is not None and (
        _overlap(source.resolve(), tombstone) or tombstone in index_paths or tombstone in archive_paths
    ):
        raise ValueError(f"存根路径与源目录、归档文件或索引文件冲突：{tombstone}")
    if verify_json is not None and verify_json.resolve() in index_paths | {tombstone}:
        raise ValueError(f"校验凭据与映射文件路径冲突：{verify_json}")
    return tombstone, indexes


def _tombstone_data(record: dict) -> bytes:
    fields = (
        ("CPFS 源路径", "source_path"), ("归档目录", "archive_dir"), ("目标 URI", "dest_uri"),
        ("归档文件名", "archive_basename"), ("压缩模式", "compress"), ("分片数量", "shard_count"),
        ("归档大小（字节）", "total_archive_bytes"), ("MANIFEST.json SHA-256", "manifest_sha256"),
        ("SHA256SUMS SHA-256", "sha256sums_sha256"), ("校验通过", "verify_ok"),
        ("归档时间", "archived_at"), ("记录时间", "recorded_at"), ("源目录状态", "source_status"),
        ("源目录删除时间", "source_deleted_at"), ("校验命令", "verify_cmd"),
        ("恢复命令", "restore_cmd"), ("存根路径", "tombstone_path"),
    )
    details = "\n".join(f"- {label}：{record[key]}" for label, key in fields)
    metadata = json.dumps(record, ensure_ascii=False, indent=2)
    text = f"# 归档映射记录\n\n{details}\n\n```json\n{metadata}\n```\n"
    return text.encode("utf-8", errors="backslashreplace")


def _read_index(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as stream:
        records = [json.loads(line) for line in stream if line.strip()]
    if any(not isinstance(record, dict) or not all(
        isinstance(record.get(field), str) for field in ("source_path", "archive_dir", "archived_at")
    ) for record in records):
        raise ValueError(f"索引记录无效：{path}")
    return records


def _record_key(record: dict) -> tuple[str, str]:
    return record["source_path"], record["archive_dir"]


def _index_row(record: dict) -> str:
    archive = record["archive_dir"]
    if record["dest_uri"]:
        archive += f"<br>{record['dest_uri']}"
    fields = (
        record["source_path"], archive, format_bytes(record["total_archive_bytes"]),
        record["shard_count"], "通过" if record["verify_ok"] else "未校验", record["source_status"],
        record["archived_at"], record["source_deleted_at"] or "", record["restore_cmd"],
    )
    cells = [str(field).replace("\\", "\\\\").replace("|", "\\|").replace("\r", "&#13;")
             .replace("\n", "&#10;") for field in fields]
    return "| " + " | ".join(cells) + " |"


def _check_index_record(path: Path, record: dict) -> None:
    expected = {key: value for key, value in record.items() if key != "recorded_at"}
    if not any(all(item.get(key) == value for key, value in expected.items())
               for item in _read_index(path)):
        raise RuntimeError(f"索引中缺少已写入的映射记录：{path}")


def _update_index(index_dir: Path, record: dict) -> tuple[Path, Path]:
    index_dir.mkdir(parents=True, exist_ok=True)
    jsonl, markdown = index_dir / INDEX_JSONL, index_dir / INDEX_MD
    with _index_lock(index_dir):
        try:
            records = {_record_key(item): item for item in _read_index(jsonl)}
        except FileNotFoundError:
            records = {}
        key = _record_key(record)
        prior = records.get(key, {})
        records[key] = {**record, "recorded_at": prior.get("recorded_at", record["recorded_at"])}
        ordered = sorted(records.values(), key=lambda item: (item["archived_at"], *_record_key(item)))
        lines = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in ordered)
        rows = "\n".join(_index_row(item) for item in ordered)
        table = (
            "# 归档索引\n\n"
            "| 源路径 | 归档目录 / 目标 URI | 大小 | 分片数 | 校验 | 源目录状态 | 归档时间 | 删除时间 | 恢复命令 |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
            f"{rows}\n"
        )
        _write_verified(jsonl, lines.encode("utf-8", errors="backslashreplace"))
        _write_verified(markdown, table.encode("utf-8", errors="backslashreplace"))
        _check_index_record(jsonl, record)
    return jsonl, markdown


def _check_tombstone(path: Path, record: dict) -> None:
    if path.read_bytes() != _tombstone_data(record):
        raise RuntimeError(f"存根中缺少已写入的映射记录：{path}")


def record_bidirectional_mapping(
    archive_dir: Path, *, dest_uri: Optional[str] = None, tombstone_path: Optional[Path] = None,
    write_tombstone: bool = True, index_dirs: tuple[Path, ...] = (),
    verify_json: Optional[Path] = None, require_verify: bool = True,
    source_status: str = "retained", source_deleted_at: Optional[str] = None,
) -> dict:
    if source_status not in {"retained", "deleting", "deleted"}:
        raise ValueError(f"无效的源目录状态：{source_status}")
    metadata = (validate_archive_receipt(archive_dir, verify_json)
                if require_verify else _archive_metadata(archive_dir))
    manifest = metadata["manifest"]
    tombstone, indexes = _mapping_paths(metadata, tombstone_path, write_tombstone, index_dirs, verify_json)
    record = {
        "schema_version": 1, "source_path": metadata["source_path"], "archive_dir": metadata["archive_dir"],
        "dest_uri": dest_uri or manifest.get("dest_uri") or "", "archive_basename": manifest["archive_basename"],
        "compress": manifest["compress"], "shard_count": manifest["shard_count"],
        "total_archive_bytes": manifest["total_archive_bytes"], "manifest_sha256": metadata["manifest_sha256"],
        "sha256sums_sha256": metadata["sha256sums_sha256"], "verify_ok": bool(require_verify),
        "archived_at": manifest["finished_at"], "recorded_at": iso_now(), "source_status": source_status,
        "source_deleted_at": source_deleted_at, "verify_cmd": manifest["verify_cmd"],
        "restore_cmd": manifest["restore_cmd"], "tombstone_path": str(tombstone) if tombstone else None,
    }
    if tombstone is not None:
        tombstone.parent.mkdir(parents=True, exist_ok=True)
        _write_verified(tombstone, _tombstone_data(record))
        _check_tombstone(tombstone, record)
    index_files = [str(path) for index in indexes for path in _update_index(index, record)]
    return {
        "ok": True, "record": record, "tombstone_path": record["tombstone_path"],
        "index_files": index_files, "reverse_manifest_path": str(Path(metadata["archive_dir"]) / MANIFEST),
    }


def _validate_source(path: Path, targets: tuple[Path, ...]) -> Path:
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError(f"源路径必须是已存在的绝对目录，且不能是符号链接：{path}")
    source = path.resolve()
    if len(source.parts) < 3 or source == Path.home().resolve() or os.path.ismount(str(source)):
        raise ValueError(f"源路径是根目录、顶层目录、用户主目录或挂载点：{source}")
    for mount in read_mounts():
        mountpoint = Path(mount.mountpoint).resolve()
        if source == mountpoint or source in mountpoint.parents:
            raise ValueError(f"源目录是挂载点或包含挂载点：{mountpoint}")
    for target in targets:
        if _overlap(source, target):
            raise ValueError(f"源目录与归档或映射路径重叠：{target}")
    return source


def _remove_child(path: Path) -> None:
    if stat.S_ISDIR(path.lstat().st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def purge_verified_source(
    archive_dir: Path, *, yes_delete_source: bool, dest_uri: Optional[str] = None,
    tombstone_path: Optional[Path] = None, write_tombstone: bool = True,
    index_dirs: tuple[Path, ...] = (), verify_json: Optional[Path] = None,
    workers: int = 8, dry_run: bool = False,
) -> dict:
    if yes_delete_source is not True and not dry_run:
        raise ValueError("删除源目录必须显式传入 --yes-delete-source。")
    if not write_tombstone and not index_dirs:
        raise ValueError("删除前必须至少启用原地存根或一个索引目录以保证双向映射。")
    metadata = validate_archive_receipt(archive_dir, verify_json)
    archive_dir = Path(metadata["archive_dir"])
    tombstone, indexes = _mapping_paths(metadata, tombstone_path, write_tombstone, index_dirs, verify_json)
    targets = (archive_dir, *(index / name for index in indexes for name in (INDEX_JSONL, INDEX_MD, INDEX_LOCK)))
    if tombstone is not None:
        targets += (tombstone,)
    source_path = Path(metadata["source_path"])
    source = _validate_source(source_path, targets)
    manifest_sha256 = metadata["manifest_sha256"]
    if dry_run:
        return {
            "dry_run": True, "would_delete": str(source_path), "archive_dir": str(archive_dir),
            "tombstone_path": str(tombstone) if tombstone else None, "index_dirs": list(map(str, indexes)),
            "verify_ok": True, "manifest_sha256": manifest_sha256,
        }

    identity = source.stat()
    receipt_will_be_deleted = verify_json is not None and (
        source in verify_json.absolute().parents or source in verify_json.resolve().parents
    )
    options = dict(dest_uri=dest_uri, tombstone_path=tombstone, write_tombstone=write_tombstone,
                   index_dirs=indexes, verify_json=verify_json, require_verify=True)
    receipt = record_bidirectional_mapping(archive_dir, **options, source_status="deleting")
    record = receipt["record"]
    if (receipt.get("ok") is not True
            or any(record[field] != metadata[field] for field in
                   ("source_path", "archive_dir", "manifest_sha256", "sha256sums_sha256"))):
        raise RuntimeError("归档元数据在写入映射期间发生变化，已停止删除。")
    if tombstone is not None:
        _check_tombstone(tombstone, record)
    for index in indexes:
        with _index_lock(index):
            _check_index_record(index / INDEX_JSONL, record)
            expected_row = _index_row(record).encode("utf-8", errors="backslashreplace")
            if expected_row not in (index / INDEX_MD).read_bytes().split(b"\n"):
                raise RuntimeError(f"索引摘要中缺少已写入的映射记录：{index / INDEX_MD}")
    current = (validate_archive_receipt(archive_dir) if receipt_will_be_deleted
               else _archive_metadata(archive_dir))
    if any(current[field] != metadata[field] for field in ("manifest_sha256", "sha256sums_sha256")):
        raise RuntimeError("归档元数据在回读映射期间发生变化，已停止删除。")
    if _validate_source(source_path, targets) != source or not os.path.samestat(source.stat(), identity):
        raise RuntimeError(f"源目录在写入映射期间发生变化，已停止删除：{source}")

    worker_count = max(1, min(workers, 32))
    children = map(source.joinpath, os.listdir(source))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        while batch := tuple(islice(children, worker_count)):
            for _ in executor.map(_remove_child, batch):
                pass
    if not os.path.samestat(source.lstat(), identity):
        raise RuntimeError(f"源目录在删除期间发生变化：{source}")
    os.rmdir(source)
    if source.exists() or source.is_symlink():
        raise RuntimeError(f"源目录删除后仍然存在：{source}")

    deleted_at = iso_now()
    if receipt_will_be_deleted:
        options["verify_json"] = None
    try:
        updated = record_bidirectional_mapping(archive_dir, **options, source_status="deleted",
                                               source_deleted_at=deleted_at)
    except (OSError, ValueError, RuntimeError) as error:
        raise RuntimeError(f"源目录已于 {deleted_at} 删除，更新映射失败：{error}") from error
    return {
        "ok": True, "deleted": True, "source_path": record["source_path"], "archive_dir": str(archive_dir),
        "dest_uri": record["dest_uri"], "tombstone_path": updated["tombstone_path"],
        "index_files": updated["index_files"], "manifest_sha256": manifest_sha256,
        "total_archive_bytes": record["total_archive_bytes"], "shard_count": record["shard_count"],
        "source_deleted_at": deleted_at,
    }
