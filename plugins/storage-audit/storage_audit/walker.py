from __future__ import annotations

import csv
import fnmatch
import gzip
import hashlib
import io
import json
import os
import pickle
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .mount_guard import contains
from .uid_map import capture_uid_map

HEADER = (
    "inode", "parent-inode", "directory-depth", "filename", "fileExtension",
    "UID", "GID", "st_size", "st_dev", "st_blocks", "st_nlink", "st_mode",
    "st_atime", "st_mtime", "st_ctime", "pw_fcount", "pw_dirsum",
)
DIRECTORY = "0040755"
REGULAR = "0100644"
SYMLINK = "0120777"


def utf8(value: str) -> str:
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        value = re.sub(r"[\ud800-\udc7f\udd00-\udfff]", "\ufffd", value)
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def extension(name: str) -> str:
    return os.path.splitext(os.path.basename(name))[1][1:].lower()


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def external_temp_dir(root: str) -> Optional[str]:
    candidates = [os.getenv(name) for name in ("TMPDIR", "TEMP", "TMP")] + ["/tmp", "/var/tmp"]
    for path in candidates:
        if path:
            location = os.path.realpath(path)
            if not contains(root, location) and os.path.isdir(location) and os.access(location, os.W_OK):
                return location
    return None


def is_gzip(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(2) == b"\x1f\x8b"


def open_text(path: Path):
    opener = gzip.open if is_gzip(path) else open
    return opener(path, "rt", encoding="utf-8", errors="replace", newline="")


@contextmanager
def atomic_path(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".storage-audit-", delete=False,
    ) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value) -> None:
    with atomic_path(path) as temporary:
        with temporary.open("w", encoding="utf-8", errors="replace") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")


@contextmanager
def csv_output(path: Path, compress: bool = False):
    with atomic_path(path) as temporary:
        opener = gzip.open if compress or path.suffix.lower() == ".gz" else open
        kwargs = {"compresslevel": 3} if opener is gzip.open else {}
        with opener(temporary, "wt", encoding="utf-8", newline="", **kwargs) as stream:
            writer = csv.writer(stream)
            writer.writerow(HEADER)
            yield writer.writerow


@dataclass
class ScanStats:
    root: str
    engine: str
    threads: int
    mount_info: Optional[dict] = None
    started_at: str = field(default_factory=iso_now)
    finished_at: str = ""
    elapsed_s: float = 0.0
    files_seen: int = 0
    dirs_seen: int = 0
    symlinks_seen: int = 0
    special_seen: int = 0
    errors_count: int = 0
    sample_errors: list = field(default_factory=list)
    output_path: Optional[str] = None

    def error(self, path: str, error) -> None:
        self.errors_count += 1
        if len(self.sample_errors) < 50:
            self.sample_errors.append({"path": utf8(path), "error": utf8(str(error))})

    def count(self, mode: str) -> None:
        kind = stat.S_IFMT(int(mode, 8))
        if kind == stat.S_IFREG:
            self.files_seen += 1
        elif kind == stat.S_IFDIR:
            self.dirs_seen += 1
        elif kind == stat.S_IFLNK:
            self.symlinks_seen += 1
        else:
            self.special_seen += 1

    def finish(self, started: float, output: Optional[Path] = None) -> None:
        self.finished_at = iso_now()
        self.elapsed_s = round(time.monotonic() - started, 6)
        if output is not None:
            self.output_path = str(output)

    def save(self, output: Path, uid_map: Optional[dict] = None) -> None:
        sidecar = Path(str(output) + ".uid_map.json")
        if uid_map is not None:
            write_json(sidecar, uid_map)
        else:
            sidecar.unlink(missing_ok=True)
        write_json(Path(str(output) + ".meta.json"), asdict(self))


class DirectoryQueue:
    """Bound the in-memory frontier and spill wide directories to a temporary FIFO."""

    def __init__(self, root, capacity, spill):
        self.ready = deque([root])
        self.capacity = capacity
        self.spill = spill
        self.read_offset = 0
        self.write_offset = 0
        self.active = 0
        self.stopped = threading.Event()
        self.condition = threading.Condition()

    def put(self, job):
        with self.condition:
            if self.stopped.is_set():
                return
            if len(self.ready) < self.capacity:
                self.ready.append(job)
            else:
                if self.spill is None:
                    raise ValueError("待处理目录队列需要扫描根目录之外的临时空间。")
                # The pickle contains only jobs produced by these workers.
                self.spill.seek(self.write_offset)
                pickle.dump(job, self.spill)
                self.write_offset = self.spill.tell()
            self.condition.notify()

    def take(self):
        with self.condition:
            while not self.stopped.is_set():
                if self.ready:
                    job = self.ready.popleft()
                elif self.read_offset < self.write_offset:
                    self.spill.seek(self.read_offset)
                    job = pickle.load(self.spill)
                    self.read_offset = self.spill.tell()
                    if self.read_offset == self.write_offset:
                        self.spill.seek(0)
                        self.spill.truncate()
                        self.read_offset = self.write_offset = 0
                elif self.active:
                    self.condition.wait()
                    continue
                else:
                    break
                self.active += 1
                return job
            return None

    def done(self):
        with self.condition:
            self.active -= 1
            if not self.active:
                self.condition.notify_all()

    def abort(self):
        with self.condition:
            self.stopped.set()
            self.condition.notify_all()


def _row(path: str, info, parent: int, depth: int) -> list:
    is_dir = stat.S_ISDIR(info.st_mode)
    return [
        info.st_ino, parent, depth, utf8(path), "" if is_dir else utf8(extension(path)),
        info.st_uid, info.st_gid, info.st_size, info.st_dev, info.st_blocks,
        info.st_nlink, format(info.st_mode, "07o"), int(info.st_atime), int(info.st_mtime),
        int(info.st_ctime), 0 if is_dir else -1, 0,
    ]


def _matches(path: str, relative: str, name: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.rstrip("/") or "/"
        if pattern.startswith("/"):
            if contains(pattern, path) or fnmatch.fnmatchcase(path, pattern):
                return True
        elif (
            contains(pattern, relative) or fnmatch.fnmatchcase(relative, pattern)
            or ("/" not in pattern and fnmatch.fnmatchcase(name, pattern))
        ):
            return True
    return False


def scan_python(root: str, threads: int, emit, stats: ScanStats, *,
                one_file_system: bool = False, patterns: Optional[list[str]] = None,
                skip_mounts: tuple[str, ...] = ()) -> None:
    started = time.monotonic()
    root_info = os.lstat(root)
    if not stat.S_ISDIR(root_info.st_mode):
        raise ValueError("扫描路径必须是目录。")
    patterns = patterns or []
    writer_lock = threading.Lock()
    root_prefix_length = len(root.rstrip("/")) + 1
    skipped = set(skip_mounts)
    temp_location = external_temp_dir(root)

    def record(path, error):
        with writer_lock:
            stats.error(path, error)

    def output(row):
        with writer_lock:
            emit(row)
            stats.count(row[11])

    def scan(job):
        path, dir_row = job
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            record(path, error)
            output(dir_row)
            return
        try:
            try:
                current = os.fstat(descriptor)
                if (current.st_ino, current.st_dev) != (dir_row[0], dir_row[8]):
                    raise OSError("目录在读取元数据后发生替换。")
                entries = os.scandir(descriptor)
            except OSError as error:
                record(path, error)
                entries = None
            if entries is not None:
                with entries:
                    while not queue.stopped.is_set():
                        try:
                            entry = next(entries, None)
                        except OSError as error:
                            record(path, error)
                            break
                        if entry is None:
                            break
                        child = os.path.join(path, entry.name)
                        if child in skipped or (
                            patterns and _matches(child, child[root_prefix_length:], entry.name, patterns)
                        ):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError as error:
                            record(child, error)
                            continue
                        if one_file_system and stat.S_ISDIR(info.st_mode) and info.st_dev != root_info.st_dev:
                            continue
                        row = _row(child, info, dir_row[0], dir_row[2] + 1)
                        if stat.S_ISDIR(info.st_mode):
                            queue.put((child, row))
                        else:
                            dir_row[15] += 1
                            if stat.S_ISREG(info.st_mode):
                                dir_row[16] += info.st_size
                            output(row)
        finally:
            os.close(descriptor)
        output(dir_row)

    def worker():
        try:
            while True:
                job = queue.take()
                if job is None:
                    return
                try:
                    scan(job)
                finally:
                    queue.done()
        except BaseException:
            queue.abort()
            raise

    # Use a memory spool first so small audits and scans of / need no scratch writes.
    capacity = max(64, min(4096, threads * 16))
    spool = (tempfile.SpooledTemporaryFile(max_size=1024 * 1024, dir=temp_location)
             if temp_location else nullcontext())
    with spool as spill:
        queue = DirectoryQueue((root, _row(root, root_info, 0, 0)), capacity, spill)
        with ThreadPoolExecutor(max_workers=threads) as pool:
            try:
                futures = [pool.submit(worker) for _ in range(threads)]
                for future in futures:
                    future.result()
            except BaseException:
                queue.abort()
                raise
    stats.finish(started)


def pwalk_plan(binary: str, requested: int, *, one_file_system: bool = False) -> Optional[tuple[list[str], int]]:
    argv = [binary, "--header"]
    actual = None
    path = Path(binary).resolve()
    for suffix in (".storage-audit-threads", ".cpfs-audit-threads"):
        manifest = path.with_name(path.name + suffix)
        try:
            cap, digest = manifest.read_text(encoding="ascii").split()
            limit = int(cap)
            if limit > 0 and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                if limit <= requested:
                    actual = limit
                break
        except (OSError, ValueError):
            continue
    if actual is not None and not one_file_system:
        return argv, actual
    try:
        help_result = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, errors="replace",
            timeout=5, shell=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    help_text = help_result.stdout + "\n" + help_result.stderr
    if actual is None:
        if not re.search(r"(?<![\w-])--threads\b", help_text):
            return None
        argv.extend(("--threads", str(requested)))
        actual = requested
    if one_file_system:
        if not re.search(r"(?<![\w-])--one-file-system\b", help_text):
            return None
        argv.append("--one-file-system")
    return argv, actual


def scan_pwalk(argv: list[str], root: str, emit, stats: ScanStats) -> None:
    started = time.monotonic()
    temporary = external_temp_dir(root)
    if temporary is None:
        raise ValueError("pwalk 需要扫描根目录之外的临时空间。")
    with tempfile.TemporaryFile(mode="w+b", dir=temporary) as log:
        with subprocess.Popen(
            argv + [root], stdout=subprocess.PIPE, stderr=log, shell=False,
        ) as process:
            stream = io.TextIOWrapper(process.stdout, encoding="utf-8", errors="replace", newline="")
            header_error = None
            try:
                reader = csv.reader(stream, strict=True)
                header = next(reader, None)
                if header != list(HEADER):
                    raise ValueError("pwalk --header 的输出与要求的 17 列 CSV 表头不一致。")
                prefix = root.rstrip("/") + "/"
                found_root = False
                for row in reader:
                    if len(row) != len(HEADER):
                        raise ValueError("pwalk 输出包含列数错误的记录。")
                    filename = os.path.normpath(row[3])
                    if filename == root:
                        row[2] = 0
                    elif filename.startswith(prefix):
                        row[2] = len(filename[len(prefix):].split("/"))
                    else:
                        raise ValueError("pwalk 输出包含扫描根目录以外的路径。")
                    row[3] = filename
                    mode = stat.S_IFMT(int(row[11], 8))
                    row[11] = format(int(row[11], 8), "07o")
                    if row[2] == 0 and mode == stat.S_IFDIR:
                        found_root = True
                    row[4] = "" if mode == stat.S_IFDIR else extension(filename)
                    if mode != stat.S_IFDIR:
                        row[15], row[16] = -1, 0
                    stats.count(row[11])
                    emit(row)
                if not found_root:
                    raise ValueError("pwalk 输出缺少扫描根目录记录。")
            except (ValueError, csv.Error) as error:
                header_error = error
                process.terminate()
            except BaseException:
                process.terminate()
                raise
            finally:
                stream.close()
            status = process.wait()
        log.seek(0)
        for line in log:
            message = line.decode("utf-8", "replace").strip()
            if message:
                stats.error(root, message)
        if header_error is not None:
            raise ValueError(str(header_error))
        if status != 0:
            raise ValueError(f"pwalk 退出码为 {status}，诊断信息为 {stats.sample_errors[:3]!r}。")
    stats.finish(started)


def ensure_external_output(root: str, output: Path) -> None:
    for path in (output, Path(str(output) + ".meta.json"), Path(str(output) + ".uid_map.json")):
        if contains(root, os.path.realpath(path)):
            raise ValueError(f"输出路径必须位于扫描目录之外：{path}")


def walk_to_csv(root: str, output: Path, stats: ScanStats, *, argv=None,
                compress: bool = False, uid_map: bool = True, **scan_options) -> ScanStats:
    ensure_external_output(root, output)
    identities = capture_uid_map() if uid_map else None
    with csv_output(output, compress) as emit:
        if argv is None:
            scan_python(root, stats.threads, emit, stats, **scan_options)
        else:
            scan_pwalk(argv, root, emit, stats)
    stats.output_path = str(output)
    stats.save(output, identities)
    return stats
