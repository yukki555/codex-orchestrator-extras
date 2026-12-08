from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Optional

from . import mount_guard
from .formatters import format_bytes

MIB = 1024 ** 2
DEFAULT_SHARD_SIZE = 4 * 1024 ** 3
COPY_BUFFER = 4 * MIB
STDERR_LIMIT = 8192
MANIFEST = "MANIFEST.json"
SUMS = "SHA256SUMS"
BASENAMES = {"none": "archive.tar", "pigz": "archive.tar.gz", "gzip": "archive.tar.gz"}
PART_PREFIXES = tuple(f"{name}.part-" for name in sorted(set(BASENAMES.values())))
PART_NAME = re.compile(r"archive\.tar(?:\.gz)?\.part-[0-9]{4,}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def parse_size(spec: str) -> int:
    match = re.fullmatch(r"([0-9]+)(?:([KMGT])(?:iB)?)?", spec.strip(), re.IGNORECASE | re.ASCII)
    if match:
        number = int(match[1])
        if number > 0:
            power = " KMGT".index(match[2].upper()) if match[2] else 0
            return number * 1024 ** power
    raise ValueError(f"分片大小必须为正整数字节数或带 K/M/G/T、KiB/MiB/GiB/TiB 的整数：{spec!r}")


def _inode(path: Path):
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info.st_dev, info.st_ino


def _overlap(left: Path, right: Path) -> bool:
    if Path(os.path.commonpath([left, right])) in (left, right):
        return True
    # Also check existing aliases, including case-insensitive paths and bind mounts.
    for child, parent in ((left, right), (right, left)):
        identity = _inode(parent)
        if identity is not None and any(
            _inode(candidate) == identity for candidate in (child, *child.parents)
        ):
            return True
    return False


def _digest(path: Path) -> tuple[int, str]:
    size, digest = 0, hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(COPY_BUFFER), b""):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _check_digest(path: Path, expected: tuple[int, str]) -> None:
    size, digest = _digest(path)
    if size != expected[0] or digest != expected[1]:
        raise RuntimeError(
            f"{path.name} 回读校验失败，预期 {expected[0]} 字节、SHA-256 {expected[1]}，"
            f"实际 {size} 字节、SHA-256 {digest}。"
        )


def _open_new(path, flags):
    return os.open(path, flags | os.O_EXCL)


def _publish(local: BinaryIO, output: Path, expected: tuple[int, str], verify: bool) -> None:
    created = False
    try:
        with open(output, "wb", opener=_open_new) as dst:
            created = True
            shutil.copyfileobj(local, dst, length=COPY_BUFFER)
        if verify:
            _check_digest(output, expected)
    except BaseException:
        if created and output.name == MANIFEST:
            output.unlink(missing_ok=True)
        raise


def _probe(dest: Path) -> None:
    probe = dest / f".storage-audit-archive-probe.{os.getpid()}.tmp"
    payload = b"storage-audit archive probe\n"
    stream = probe.open("xb")
    try:
        with stream:
            stream.write(payload)
        _check_digest(probe, (len(payload), hashlib.sha256(payload).hexdigest()))
    finally:
        probe.unlink()


def _compressor(compress: str, threads: int) -> Optional[list[str]]:
    if compress == "pigz":
        binary = shutil.which("pigz")
        if not binary:
            raise ValueError("找不到 pigz，请安装 pigz 或使用 --compress gzip。")
        return [binary, "-1", "-p", str(threads), "-c"]
    if compress == "gzip" and shutil.which("gzip"):
        return ["gzip", "-1", "-c"]
    return None


def _drain_stderr(stream, tail: bytearray) -> None:
    for chunk in iter(lambda: stream.read(STDERR_LIMIT), b""):
        tail.extend(chunk)
        del tail[:-STDERR_LIMIT]


@contextmanager
def _producer(argv, *, env, stdin=None):
    with subprocess.Popen(
        argv, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
    ) as process:
        tail = bytearray()
        drain = threading.Thread(target=_drain_stderr, args=(process.stderr, tail))
        try:
            drain.start()
            yield process, drain, tail
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if drain.ident is not None:
                drain.join()


def _gzip_chunks(chunks):
    encoder = zlib.compressobj(level=1, wbits=31)
    for chunk in chunks:
        block = encoder.compress(chunk)
        if block:
            yield block
    yield encoder.flush()


def _stage_shards(chunks, run_stage: Path, dest: Path, basename: str, limit: int, verify: bool):
    shards = []
    pending = memoryview(next(chunks, b""))
    while pending:
        index = len(shards)
        name = f"{basename}.part-{index:04d}"
        local = run_stage / name
        size, digest = 0, hashlib.sha256()
        with local.open("wb") as staged:
            while pending and size < limit:
                block = pending[:limit - size]
                staged.write(block)
                digest.update(block)
                size += len(block)
                pending = pending[len(block):]
                if not pending and size < limit:
                    pending = memoryview(next(chunks, b""))
        expected = size, digest.hexdigest()
        started = time.monotonic()
        with local.open("rb") as staged:
            _publish(staged, dest / name, expected, verify)
        local.unlink()
        speed = size / MIB / max(time.monotonic() - started, 1e-9)
        status = "已写入并校验通过" if verify else "已写入"
        print(f"[分片 {index:04d}] {format_bytes(size)} {status} ({speed:.1f} MiB/s)", file=sys.stderr)
        shards.append({"name": name, "bytes": size, "sha256": expected[1], "verified": verify})
        if not pending:
            pending = memoryview(next(chunks, b""))
    return shards


def _archive_stream(source, run_stage, dest, basename, limit, verify, compress, compressor):
    env = {**os.environ, "COPYFILE_DISABLE": "1"}
    for key in ("TAR_OPTIONS", "GZIP", "PIGZ"):
        env.pop(key, None)
    tar_cmd = ["tar", "-cf", "-", "-C", str(source.parent)]
    if source.name.startswith("-"):
        tar_cmd.append("--")
    tar_cmd.append(source.name)
    with ExitStack() as stack:
        tar = stack.enter_context(_producer(tar_cmd, env=env))
        processes = [("tar", tar)]
        stream = tar[0].stdout
        if compressor:
            compressed = stack.enter_context(_producer(compressor, env=env, stdin=stream))
            stream.close()
            stream = compressed[0].stdout
            processes.append((compress, compressed))
        chunks = iter(lambda: stream.read(MIB), b"")
        if compress == "gzip" and compressor is None:
            chunks = _gzip_chunks(chunks)
        shards = _stage_shards(chunks, run_stage, dest, basename, limit, verify)
        failures = []
        for name, (process, drain, tail) in processes:
            code = process.wait()
            drain.join()
            if code:
                detail = tail.decode("utf-8", errors="replace").strip()
                failures.append(f"{name} 退出码 {code}" + (f"：{detail}" if detail else ""))
        if failures:
            raise RuntimeError("归档流失败。 " + "\n".join(failures))
        if not shards:
            raise RuntimeError("归档流为空。")
        return shards


def _archive_files(dest: Path):
    return [
        path for path in dest.iterdir()
        if path.name in (MANIFEST, SUMS) or path.name.startswith(PART_PREFIXES)
    ]


def _prepare_output(dest: Path, force: bool) -> None:
    outputs = sorted(_archive_files(dest), key=lambda path: path.name != MANIFEST)
    if outputs and not force:
        raise FileExistsError(f"目标已包含归档文件 {outputs[0].name}，请使用新目录或传入 --force。")
    for path in outputs:
        if path.name not in (MANIFEST, SUMS) and not PART_NAME.fullmatch(path.name):
            raise ValueError(f"目标包含未识别的分片文件名：{path.name}")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ValueError(f"目标归档文件必须是无其他硬链接的常规文件：{path.name}")
    for path in outputs:
        path.unlink()


@contextmanager
def _reserve_output(dest: Path):
    # Older cpfs-audit installations use the same lock to reserve the destination.
    lock = dest / ".cpfs_archive.lock"
    try:
        stream = lock.open("xb")
    except FileExistsError as error:
        raise FileExistsError(f"目标存在归档锁：{lock}") from error
    try:
        with stream:
            stream.write(f"{os.getpid()}\n".encode("ascii"))
        yield
    finally:
        lock.unlink()


def _restore_command(basename: str, count: int, compress: str) -> str:
    # Four-digit names sort in stream order through index 9999.
    command = f"cat {basename}.part-*"
    if count > 10000:
        command = 'while IFS= read -r entry; do cat "${entry#*  }" || exit 1; done < SHA256SUMS'
    if compress != "none":
        command += " | gzip -dc"
    return command + " | tar -xf - -C /path/to/restore"


def _write_metadata(manifest: dict, dest: Path, verify: bool) -> None:
    # Metadata grows with the shard count. Stage one file at a time in memory.
    for name in (SUMS, MANIFEST):
        with io.BytesIO() as staged:
            if name == SUMS:
                for shard in manifest["shards"]:
                    staged.write(f'{shard["sha256"]}  {shard["name"]}\n'.encode("ascii"))
            else:
                for chunk in json.JSONEncoder(ensure_ascii=True, indent=2).iterencode(manifest):
                    staged.write(chunk.encode("ascii"))
                staged.write(b"\n")
            expected = staged.tell(), hashlib.sha256(staged.getbuffer()).hexdigest()
            staged.seek(0)
            _publish(staged, dest / name, expected, verify)


def archive_directory(
    source: Path, dest: Path, shard_size: int = DEFAULT_SHARD_SIZE, compress: str = "none",
    pigz_threads: int = 16, stage_dir: Optional[Path] = None, verify: bool = True,
    dry_run: bool = False, force: bool = False, dest_uri: Optional[str] = None,
) -> dict:
    started_at = datetime.now(timezone.utc).isoformat()
    started = time.monotonic()
    source, dest = (Path(os.path.realpath(path)) for path in (source, dest))
    stage = Path(os.path.realpath(stage_dir if stage_dir is not None else
                                 Path(tempfile.gettempdir()) / "storage-audit-archive-stage"))
    if not source.is_dir():
        raise ValueError(f"源路径必须是已存在的目录：{source}")
    if _overlap(source, dest):
        raise ValueError("目标目录不能与源目录重叠。")
    if _overlap(source, stage) or _overlap(dest, stage):
        raise ValueError("暂存目录不能与源目录或目标目录重叠。")
    stage_mount = mount_guard.inspect_mount(str(stage))
    if stage_mount and stage_mount.blocked:
        raise ValueError(f"暂存目录必须位于本地文件系统，当前挂载为 {stage_mount.fstype}：{stage}")
    if not force and (dest / MANIFEST).exists():
        raise FileExistsError(f"目标已包含 {MANIFEST}，请使用新目录或传入 --force。")
    if type(shard_size) is not int or shard_size < 1:
        raise ValueError("分片大小必须为正整数字节数。")
    if compress not in BASENAMES:
        raise ValueError("压缩模式必须为 none、pigz 或 gzip。")
    if type(pigz_threads) is not int or pigz_threads < 1:
        raise ValueError("pigz 线程数必须为正整数。")
    if not shutil.which("tar"):
        raise ValueError("找不到 tar，请安装 tar。")
    compressor = _compressor(compress, pigz_threads)
    stage.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(stage).free
    required = shard_size + 64 * MIB
    warnings = []
    if free < required:
        message = f"暂存空间不足：{stage} 可用 {free} 字节，需要至少 {required} 字节。"
        if not dry_run:
            raise ValueError(message)
        warnings.append(message)
    mount = mount_guard.inspect_mount(str(dest))
    dest_mount = mount.as_dict() if mount else None
    dest.mkdir(parents=True, exist_ok=True)
    if dry_run:
        _probe(dest)
        return {
            "dry_run": True, "source_path": str(source), "source_exists": True,
            "dest_path": str(dest), "compress": compress,
            "pipeline": "tar" if compress == "none" else f"tar + {compress}",
            "shard_size_bytes": shard_size, "stage_dir": str(stage), "stage_free_bytes": free,
            "stage_required_bytes": required, "dest_mount": dest_mount, "warnings": warnings,
        }

    basename = BASENAMES[compress]
    run_stage = Path(tempfile.mkdtemp(prefix=".storage-audit-archive-", dir=stage))
    try:
        with _reserve_output(dest):
            _prepare_output(dest, force)
            shards = _archive_stream(source, run_stage, dest, basename, shard_size, verify,
                                     compress, compressor)
            elapsed = time.monotonic() - started
            total = sum(shard["bytes"] for shard in shards)
            manifest = {
                "schema_version": 1, "source_path": str(source), "archive_basename": basename,
                "compress": compress, "shard_size_bytes": shard_size, "shard_count": len(shards),
                "total_archive_bytes": total, "verified": verify, "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(), "elapsed_s": elapsed,
                "throughput_mib_s": total / MIB / max(elapsed, 1e-9), "dest_mount": dest_mount,
                "restore_cmd": _restore_command(basename, len(shards), compress),
                "verify_cmd": f"storage-audit verify-archive {shlex.quote(str(dest))}", "shards": shards,
            }
            if dest_uri is not None:
                manifest["dest_uri"] = dest_uri
            _write_metadata(manifest, dest, verify)
            return manifest
    finally:
        shutil.rmtree(run_stage)


def _require_regular(path: Path) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{path.name} 必须是常规文件。")


def _read_metadata(path: Path) -> bytes:
    _require_regular(path)
    return path.read_bytes()


def _parse_manifest(data: bytes) -> dict:
    manifest = json.loads(data.decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError("归档清单版本无效。")
    basename = manifest.get("archive_basename")
    shards, limit = manifest.get("shards"), manifest.get("shard_size_bytes")
    if (basename not in BASENAMES.values() or not isinstance(shards, list) or not shards
            or type(limit) is not int or limit < 1
            or type(manifest.get("shard_count")) is not int or manifest["shard_count"] != len(shards)):
        raise ValueError("归档清单的分片列表或大小无效。")
    for index, shard in enumerate(shards):
        name = f"{basename}.part-{index:04d}"
        minimum = limit if index < len(shards) - 1 else 1
        if (not isinstance(shard, dict) or shard.get("name") != name
                or type(shard.get("bytes")) is not int or not minimum <= shard["bytes"] <= limit
                or not isinstance(shard.get("sha256"), str) or not DIGEST.fullmatch(shard["sha256"])):
            raise ValueError(f"归档清单中的分片 {name} 无效。")
    if (type(manifest.get("total_archive_bytes")) is not int
            or manifest["total_archive_bytes"] != sum(shard["bytes"] for shard in shards)):
        raise ValueError("归档清单的分片总字节数无效。")
    return manifest


def _matching_sums(data: bytes, shards: list[dict], errors: list[str]) -> set[str]:
    matched = set()
    with io.StringIO(data.decode("utf-8"), newline=None) as stream:
        for shard in shards:
            name = shard["name"]
            if stream.readline().rstrip("\n") == f'{shard["sha256"]}  {name}':
                matched.add(name)
            else:
                errors.append(f"{SUMS} 中的 {name} 与 {MANIFEST} 不一致。")
        if stream.readline():
            errors.append(f"{SUMS} 包含额外条目。")
    return matched


def verify_archive(archive_dir: Path) -> dict:
    started = time.monotonic()
    errors = []
    shards = []
    verified = total = 0
    manifest_sha256 = sha256sums_sha256 = None
    try:
        data = _read_metadata(archive_dir / MANIFEST)
        manifest_sha256 = hashlib.sha256(data).hexdigest()
        shards = _parse_manifest(data)["shards"]
    except (OSError, ValueError, RecursionError) as error:
        errors.append(f"{MANIFEST}：{error}")
    matched = set()
    try:
        data = _read_metadata(archive_dir / SUMS)
        sha256sums_sha256 = hashlib.sha256(data).hexdigest()
        if shards:
            matched = _matching_sums(data, shards, errors)
    except (OSError, ValueError) as error:
        if shards:
            errors.append(f"{SUMS}：{error}")
    if shards:
        for shard in shards:
            name = shard["name"]
            path = archive_dir / name
            try:
                _require_regular(path)
                size, digest = _digest(path)
                total += size
                if size != shard["bytes"] or digest != shard["sha256"]:
                    errors.append(f"{name} 校验失败，实际 {size} 字节、SHA-256 {digest}。")
                elif name in matched:
                    verified += 1
            except (OSError, ValueError) as error:
                errors.append(f"{name}：{error}")
        known = {shard["name"] for shard in shards} | {MANIFEST, SUMS}
        try:
            for path in _archive_files(archive_dir):
                if path.name not in known:
                    errors.append(f"存在清单之外的分片：{path.name}")
        except OSError as error:
            errors.append(f"无法检查归档目录：{error}")
    return {
        "ok": not errors, "archive_dir": str(archive_dir), "shard_count": len(shards),
        "verified_shards": verified, "total_bytes": total, "elapsed_s": time.monotonic() - started,
        "errors": errors, "manifest_sha256": manifest_sha256, "sha256sums_sha256": sha256sums_sha256,
    }
