from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from . import __version__, mount_guard
from .archiver import DEFAULT_SHARD_SIZE, archive_directory, parse_size, verify_archive
from .duckdb_report import inventory_report, posix_report
from .formatters import format_bytes
from .gdu_parser import convert_gdu, read_export
from .mapping import purge_verified_source, record_bidirectional_mapping
from .walker import (
    ScanStats, atomic_path, ensure_external_output, external_temp_dir, is_gzip,
    pwalk_plan, scan_python, utf8, walk_to_csv,
)

TOOLS = ("duckdb", "pwalk", "gdu", "dua", "dust", "rclone", "ossutil")


def _integer(value: str) -> int:
    if not re.fullmatch(r"[+-]?[0-9]+", value):
        raise argparse.ArgumentTypeError("请输入整数。")
    try:
        return int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("整数超出有效范围。") from error


def _nonnegative(value: str) -> int:
    number = _integer(value)
    if not 0 <= number <= 2 ** 31 - 1:
        raise argparse.ArgumentTypeError("请输入范围内的非负整数。")
    return number


def _positive(value: str) -> int:
    number = _nonnegative(value)
    if not number:
        raise argparse.ArgumentTypeError("请输入正整数。")
    return number


def _depths(value: str) -> list[int]:
    return list(dict.fromkeys(_positive(part.strip()) for part in value.split(",")))


def _megabytes(value: str) -> int:
    match = re.fullmatch(r"([0-9]{1,39})(?:\.([0-9]{1,39}))?", value)
    if not match:
        raise argparse.ArgumentTypeError("请输入非负 MiB 数，可包含小数。")
    whole, fraction = match.groups(default="")
    denominator = 10 ** len(fraction)
    numerator = int(whole + fraction) * 1048576
    size = (numerator + denominator - 1) // denominator
    if size > 2 ** 127 - 1:
        raise argparse.ArgumentTypeError("容量超出有效范围。")
    return size


def _columns(value: str) -> tuple[str, ...]:
    try:
        return tuple(field.strip() for field in next(csv.reader([value], strict=True)))
    except csv.Error as error:
        raise argparse.ArgumentTypeError("请输入逗号分隔的 CSV 列名。") from error


def _path(value: str) -> Path:
    return Path(value).expanduser().absolute()


def _check(args) -> int:
    result = {"tools": {}}
    for name in TOOLS:
        executable = shutil.which(name)
        record = {"available": executable is not None, "path": executable, "version": None}
        if executable:
            argv = [executable, "version"] if name == "ossutil" else [executable, "--version"]
            try:
                process = subprocess.run(
                    argv, capture_output=True, text=True, errors="replace", timeout=5, shell=False,
                )
                text = process.stdout.strip() or process.stderr.strip()
                if name == "ossutil" and process.returncode:
                    process = subprocess.run(
                        [executable, "--version"], capture_output=True, text=True,
                        errors="replace", timeout=5, shell=False,
                    )
                    text = process.stdout.strip() or process.stderr.strip()
                if not process.returncode and text:
                    record["version"] = text.splitlines()[0]
            except (OSError, subprocess.TimeoutExpired):
                pass
        result["tools"][name] = record
    if args.path is not None:
        path = os.path.realpath(args.path)
        mount = mount_guard.inspect_mount(path)
        result.update(path=utf8(path), mount=mount.as_dict() if mount else None,
                      safe=None if mount is None else not mount.blocked)
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        for name, item in result["tools"].items():
            status = item["version"] or item["path"] or "未安装"
            print(f"{name:8s} {status}")
        if args.path is not None:
            mount = result["mount"]
            if mount:
                state = "禁止默认扫描" if mount["blocked"] else "可扫描"
                print(f"{result['path']} -> {mount['mountpoint']} ({mount['fstype']})，{state}")
            else:
                print(f"{result['path']} 的挂载类型未知。")
    return 0


def _scan_target(args):
    root = os.path.realpath(args.path)
    mounts = mount_guard.read_mounts()
    mount = mount_guard.inspect_mount(root, mounts)
    nested = [entry for entry in mounts if entry.mountpoint != root
              and mount_guard.contains(root, entry.mountpoint)]
    blocked = [] if args.allow_fuse_oss else [entry for entry in nested if entry.blocked]
    if mount and mount.blocked and not args.allow_fuse_oss:
        print(mount_guard.blocked_message(mount), file=sys.stderr)
        return None
    if blocked and not getattr(args, "one_file_system", False):
        print(mount_guard.blocked_message(blocked[0]), file=sys.stderr)
        return None
    if not stat.S_ISDIR(os.lstat(args.path).st_mode):
        raise ValueError("扫描路径必须是目录。")
    network = (mount is not None and (mount.network or mount.blocked)) or any(
        entry.network or entry.blocked for entry in nested
    )
    threads = args.threads
    if network and threads > mount_guard.NETWORK_THREAD_CAP:
        threads = mount_guard.NETWORK_THREAD_CAP
        print(f"网络或并行文件系统已把线程数从 {args.threads} 限制为 {threads}。"
              "建议使用 8-16 个线程以保护共享 MDS 延迟。", file=sys.stderr)
    return root, mount, threads, tuple(entry.mountpoint for entry in blocked)


def _walk_summary(stats: ScanStats) -> None:
    speed = stats.files_seen / stats.elapsed_s if stats.elapsed_s else 0
    print(f"文件 {stats.files_seen:,}，目录 {stats.dirs_seen:,}，错误 {stats.errors_count:,}，"
          f"耗时 {stats.elapsed_s:.2f} s，吞吐 {speed:,.0f} files/s。输出 {stats.output_path}")


def _walk(args) -> int:
    target = _scan_target(args)
    if target is None:
        return 3
    root, mount, threads, skipped = target
    patterns = list(args.exclude)
    if args.exclude_file:
        with args.exclude_file.open(encoding="utf-8", errors="surrogateescape") as stream:
            patterns.extend(line.rstrip("\r\n") for line in stream if line.rstrip("\r\n"))
    binary = shutil.which("pwalk") if args.engine != "python" else None
    if args.engine == "pwalk" and binary is None:
        raise ValueError("找不到 pwalk，请安装 pwalk 或使用 --engine python。")
    plan = None
    if binary:
        multi_dev_one_fs = (
            args.one_file_system and mount is not None
            and mount.fstype.casefold() in {"overlay", "overlayfs", "aufs"}
        )
        if not (patterns or skipped or multi_dev_one_fs):
            plan = pwalk_plan(binary, threads, one_file_system=args.one_file_system)
        if plan is None:
            if skipped:
                reason = "需要在读取元数据前按路径跳过受阻的嵌套对象 FUSE 挂载点"
            elif patterns:
                reason = "需要应用 --exclude 或 --exclude-file 指定的排除模式"
            elif multi_dev_one_fs:
                reason = f"当前挂载 {mount.fstype} 中普通文件与目录的 st_dev 可能不同，pwalk --one-file-system 会遗漏文件"
            elif args.one_file_system and pwalk_plan(binary, threads) is not None:
                reason = "无法确认 pwalk 支持 --one-file-system"
            else:
                reason = f"无法确认 pwalk 的并发上限符合当前的 {threads} 线程限制"
            print(f"{reason}，改用 Python walker。", file=sys.stderr)
    argv, actual_threads = plan or (None, threads)
    mount_info = mount.as_dict() if mount else None
    stats = ScanStats(root, "pwalk" if argv else "python", actual_threads, mount_info)
    options = dict(compress=args.gzip, uid_map=args.capture_uid_map, patterns=patterns,
                   one_file_system=args.one_file_system, skip_mounts=skipped)
    try:
        walk_to_csv(root, args.output, stats, argv=argv, **options)
    except ValueError as error:
        if not argv or args.engine != "auto":
            raise
        print(f"pwalk 输出无法使用，改用 Python walker。{error}", file=sys.stderr)
        stats = walk_to_csv(root, args.output, ScanStats(root, "python", threads, mount_info), **options)
    _walk_summary(stats)
    return 0


class QuickUsage:
    def __init__(self, depth: int, stack: ExitStack, scratch):
        self.depth = depth
        self.stack = stack
        self.scratch = scratch
        self.buffer = {}
        self.database = None

    def _add(self, depth, path, apparent=0, blocks=0, file_count=0):
        values = self.buffer.setdefault((depth, path), [0, 0, 0])
        values[0] += apparent
        values[1] += blocks
        values[2] += file_count
        if len(self.buffer) >= 8192:
            self._flush()

    def _flush(self):
        if self.database is None:
            directory = self.stack.enter_context(self.scratch())
            self.database = sqlite3.connect(Path(directory) / "quick.db", check_same_thread=False)
            self.stack.callback(self.database.close)
            self.database.execute("PRAGMA journal_mode = OFF")
            self.database.execute(
                "CREATE TABLE sizes (depth INTEGER, path TEXT, apparent INTEGER, disk INTEGER, files INTEGER,"
                " PRIMARY KEY(depth, path)) WITHOUT ROWID"
            )
        self.database.executemany(
            "INSERT INTO sizes VALUES (?, ?, ?, ?, ?) ON CONFLICT(depth, path) DO UPDATE SET "
            "apparent=apparent+excluded.apparent, disk=disk+excluded.disk, files=files+excluded.files",
            ((depth, path, *values) for (depth, path), values in self.buffer.items()),
        )
        self.buffer.clear()

    def add(self, row):
        depth, path, apparent, blocks, mode = row[2], row[3], row[7], row[9], row[11]
        if mode.startswith("004") and depth <= self.depth:
            self._add(depth, path)
        if not mode.startswith("010"):
            return
        parent = os.path.dirname(path) or "."
        parent_depth = depth - 1
        while parent_depth > self.depth:
            parent = os.path.dirname(parent) or "."
            parent_depth -= 1
        while parent_depth >= 0:
            self._add(parent_depth, parent, apparent, blocks * 512, 1)
            parent = os.path.dirname(parent) or "."
            parent_depth -= 1

    def table(self, top: int) -> str:
        if self.database:
            self._flush()
            depths = [row[0] for row in self.database.execute("SELECT DISTINCT depth FROM sizes ORDER BY depth")]
        else:
            depths = sorted({depth for depth, _ in self.buffer})
        sections = []
        for depth in depths:
            if self.database:
                rows = self.database.execute(
                    "SELECT path, apparent, disk, files FROM sizes WHERE depth=? "
                    "ORDER BY disk DESC, apparent DESC, path LIMIT ?", (depth, top),
                )
            else:
                rows = sorted(
                    ((path, *values) for (level, path), values in self.buffer.items() if level == depth),
                    key=lambda row: (-row[2], -row[1], row[0]),
                )[:top]
            lines = [f"深度 {depth}", "逻辑容量          磁盘容量           文件数  目录"]
            for path, apparent, disk, files in rows:
                visible = "".join(char if char.isprintable() else repr(char)[1:-1] for char in path)
                lines.append(f"{format_bytes(apparent):>12}  {format_bytes(disk):>12}  {files:>12,}  {visible}")
            sections.append("\n".join(lines))
        return "\n\n".join(sections) + "\n"


def _show(output: str, interactive: bool) -> int:
    pager = shutil.which("less") if interactive and sys.stdout.isatty() else None
    if pager:
        result = subprocess.run(
            [pager, "-F", "-X"], input=output, text=True,
            env={**os.environ, "LESSSECURE": "1", "LESS": ""}, shell=False,
        )
        return result.returncode
    print(output, end="")
    return 0


def _quick(args) -> int:
    target = _scan_target(args)
    if target is None:
        return 3
    root, mount, threads, _ = target
    if args.save_gdu_json and args.tool not in {"auto", "gdu"}:
        raise ValueError("--save-gdu-json 只能与 --tool auto 或 --tool gdu 一起使用。")
    tool = args.tool
    if tool == "auto":
        order = ("gdu",) if args.save_gdu_json else ("dua", "gdu", "dust")
        tool = next((candidate for candidate in order if shutil.which(candidate)), "python")
    binary = shutil.which(tool) if tool != "python" else None
    if (tool != "python" and not binary) or (args.save_gdu_json and tool != "gdu"):
        raise ValueError(f"找不到 {'gdu' if args.save_gdu_json else tool}，请先安装该工具。")

    def scratch():
        location = external_temp_dir(root)
        if location is None:
            raise ValueError("快扫需要扫描根目录之外的临时目录。请设置 TMPDIR。")
        return tempfile.TemporaryDirectory(prefix="storage-audit-quick-", dir=location)

    if tool == "dust":
        command = [binary, "-T", str(threads), "-d", str(args.depth), "-n", str(args.top), "--", root]
        if not args.interactive:
            return subprocess.run(command, shell=False).returncode
        result = subprocess.run(command, stdout=subprocess.PIPE, text=True, errors="replace", shell=False)
        return result.returncode or _show(result.stdout, True)
    if tool == "dua":
        with scratch() as directory, (Path(directory) / "dua.tsv").open("w+b") as output:
            result = subprocess.run(
                [binary, "-t", str(threads), "aggregate"], cwd=root, stdout=output, shell=False,
            )
            output.seek(0)
            tail = deque((line.decode("utf-8", "replace") for line in output), maxlen=args.top + 1)
        return result.returncode or _show("".join(tail), args.interactive)

    with ExitStack() as stack:
        usage = QuickUsage(args.depth, stack, scratch)
        if tool == "python":
            stats = ScanStats(root, "python", threads, mount.as_dict() if mount else None)
            scan_python(root, threads, usage.add, stats)
            if stats.errors_count:
                print(f"快扫遇到 {stats.errors_count:,} 个读取错误，容量可能偏低。", file=sys.stderr)
        else:
            saved = args.save_gdu_json
            if saved:
                ensure_external_output(root, saved)
                directory = saved.parent
                directory.mkdir(parents=True, exist_ok=True)
                stage = stack.enter_context(tempfile.TemporaryDirectory(prefix=".storage-audit-quick-", dir=directory))
            else:
                stage = stack.enter_context(scratch())
            exported = Path(stage) / "gdu-export.json"
            command = [binary, "-n", "-p", "-m", str(threads), "-o", str(exported), "--", root]
            result = subprocess.run(command, shell=False)
            if result.returncode:
                return result.returncode
            stats = read_export(exported, usage.add, ScanStats(root, "gdu-json", threads))
            if stats.errors_count:
                print(f"gdu 导出记录了 {stats.errors_count:,} 个读取错误。", file=sys.stderr)
            if saved:
                if saved.suffix.lower() == ".gz" and not is_gzip(exported):
                    with atomic_path(saved) as temporary, exported.open("rb") as incoming, gzip.open(
                        temporary, "wb", compresslevel=3,
                    ) as outgoing:
                        shutil.copyfileobj(incoming, outgoing)
                else:
                    os.replace(exported, saved)
                print(f"已保存 gdu JSON：{saved}", file=sys.stderr)
        return _show(usage.table(args.top), args.interactive)


def _convert(args) -> int:
    _walk_summary(convert_gdu(args.input, args.output, args.gzip))
    return 0


def _report(args) -> int:
    posix_report(
        args.input, args.output, root=args.root, depths=args.depths, top=args.top,
        cold_days=args.cold_days, cold_depth=args.cold_depth, cold_min_bytes=args.cold_min_mb,
        uid_map=args.uid_map, now=args.now, binary=args.duckdb_bin, include_atime=args.include_atime,
    )
    print(f"存储容量报表已写入 {args.output / 'report.md'}")
    return 0


def _inventory_report(args) -> int:
    inventory_report(
        args.input, args.output, depths=args.depths, top=args.top, cold_days=args.cold_days,
        has_header=args.has_header, columns=args.columns, url_decode=args.url_decode,
        now=args.now, binary=args.duckdb_bin,
    )
    print(f"对象存储清单报表已写入 {args.output / 'report.md'}")
    return 0


def _shard_size(value: str) -> int:
    try:
        return parse_size(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _archive(args) -> int:
    result = archive_directory(
        args.source, args.output, args.shard_size, args.compress, args.pigz_threads,
        args.stage_dir, not args.no_verify, args.dry_run, args.force, dest_uri=args.dest_uri,
    )
    if not args.dry_run and not args.no_verify and (args.index_dir or args.write_tombstone):
        record_bidirectional_mapping(
            args.output, dest_uri=args.dest_uri, write_tombstone=args.write_tombstone,
            index_dirs=tuple(args.index_dir),
        )
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    elif args.dry_run:
        mount = result["dest_mount"]
        mount_info = f"{mount['mountpoint']} ({mount['fstype']})" if mount else "未知"
        print(f"源目录 {result['source_path']} 已存在。归档命令 {result['pipeline']}，"
              f"分片上限 {format_bytes(result['shard_size_bytes'])}。")
        print(f"暂存目录 {result['stage_dir']}，可用 {format_bytes(result['stage_free_bytes'])}。")
        print(f"目标目录 {result['dest_path']} 已通过写入和回读检查。挂载 {mount_info}。")
        for warning in result["warnings"]:
            print(warning, file=sys.stderr)
    else:
        print(f"归档已写入 {args.output}，共 {result['shard_count']} 个分片，"
              f"{format_bytes(result['total_archive_bytes'])}。")
    return 0


def _verify_archive(args) -> int:
    result = verify_archive(args.path)
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        status = "通过" if result["ok"] else "失败"
        print(f"归档校验{status}。已校验 {result['verified_shards']}/{result['shard_count']} 个分片，"
              f"读取 {format_bytes(result['total_bytes'])}。")
        for error in result["errors"]:
            print(error, file=sys.stderr)
    return 0 if result["ok"] else 1


def _mapping_options(args) -> dict:
    return dict(dest_uri=args.dest_uri, tombstone_path=args.tombstone,
                write_tombstone=not args.no_tombstone, index_dirs=tuple(args.index_dir),
                verify_json=args.verify_json)


def _record_mapping(args) -> int:
    result = record_bidirectional_mapping(
        args.path, **_mapping_options(args), require_verify=not args.skip_verify,
        source_status=args.source_status,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        print(f"已记录 {result['record']['source_path']} 与 {result['record']['archive_dir']} 的映射。")
        for path in (result["tombstone_path"], *result["index_files"]):
            if path:
                print(path)
    return 0


def _purge_verified(args) -> int:
    result = purge_verified_source(
        args.path, **_mapping_options(args), yes_delete_source=args.yes_delete_source,
        workers=args.workers, dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    elif args.dry_run:
        print(f"归档已验证。计划删除源目录 {result['would_delete']}。")
    else:
        print(f"已删除源目录 {result['source_path']}，并更新与 {result['archive_dir']} 的映射。")
    return 0


def _index_options(parser):
    parser.add_argument("--dest-uri", metavar="URI", help="归档的对象存储 URI")
    parser.add_argument("--index-dir", type=_path, action="append", default=[], metavar="DIR",
                        help="中央索引目录，可重复指定")


def _mapping_arguments(parser):
    parser.add_argument("path", type=_path, metavar="ARCHIVE_DIR", help="归档目录")
    _index_options(parser)
    tombstone = parser.add_mutually_exclusive_group()
    tombstone.add_argument("--tombstone", type=_path, metavar="PATH", help="指定映射存根文件")
    tombstone.add_argument("--no-tombstone", action="store_true", help="禁用映射存根")
    parser.add_argument("--verify-json", type=_path, metavar="FILE", help="verify-archive 的 JSON 校验凭据")
    parser.add_argument("--json", action="store_true", help="输出 JSON")


def _output(parser):
    parser.add_argument("-o", "--output", required=True, type=_path, help="输出路径")


def _scan_options(parser):
    parser.add_argument("path", type=_path, metavar="PATH", help="扫描目录")
    parser.add_argument("--threads", type=_positive, default=16, help="线程数，默认 16")
    parser.add_argument("--allow-fuse-oss", action="store_true", help="显式允许扫描对象存储 FUSE 挂载")


def _report_options(parser, depths):
    parser.add_argument("input", type=_path, metavar="INPUT", help="输入文件")
    _output(parser)
    parser.add_argument("--depths", type=_depths, default=depths, help="以逗号分隔的目录或前缀深度")
    parser.add_argument("--top", type=_positive, default=20, help="Top-N 记录数，默认 20")
    parser.add_argument("--cold-days", type=_nonnegative, default=90, help="冷数据阈值（天），默认 90")
    parser.add_argument("--now", type=_integer, help="参考时间（Unix 秒），默认使用当前时间")
    parser.add_argument("--duckdb-bin", help="DuckDB CLI 的路径，默认从 PATH 查找")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="storage-audit",
        description="审计本地磁盘与 CPFS、Lustre、GPFS、NFS、CephFS 等共享存储，"
                    "分析对象存储清单（Inventory），并安全地向 FUSE 挂载写入分片归档。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="检查工具版本和挂载类型")
    check.add_argument("--path", type=_path, help="要检查的目录")
    check.add_argument("--json", action="store_true", help="输出 JSON")
    check.set_defaults(handler=_check)

    quick = commands.add_parser("quick", help="快速查看占用空间最多的目录")
    _scan_options(quick)
    quick.add_argument("--tool", choices=("auto", "dua", "gdu", "dust", "python"), default="auto")
    quick.add_argument("--depth", type=_positive, default=2, help="最大分组深度，默认 2")
    quick.add_argument("--top", type=_positive, default=20, help="Top-N 记录数，默认 20")
    quick.add_argument("--interactive", action="store_true", help="在终端以只读分页器浏览结果")
    quick.add_argument("--save-gdu-json", type=_path, help="将 gdu v1 JSON 导出至指定文件")
    quick.set_defaults(handler=_quick)

    walk = commands.add_parser("walk", help="流式输出 pwalk 兼容的元数据 CSV")
    _scan_options(walk)
    _output(walk)
    walk.add_argument("--engine", choices=("auto", "pwalk", "python"), default="auto")
    walk.add_argument("--one-file-system", "-x", action="store_true", help="跳过不同设备上的条目")
    walk.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="可重复使用的排除 glob 或路径前缀")
    walk.add_argument("--exclude-file", type=_path, help="排除模式文件，每行一个")
    walk.add_argument("--gzip", action="store_true", help="强制 gzip 压缩，保留指定文件名")
    identities = walk.add_mutually_exclusive_group()
    identities.add_argument("--capture-uid-map", dest="capture_uid_map", action="store_true",
                            default=True, help="同时保存 UID/GID 名称映射，默认开启")
    identities.add_argument("--no-uid-map", dest="capture_uid_map", action="store_false",
                            help="关闭 UID/GID 名称映射")
    walk.set_defaults(handler=_walk)

    convert = commands.add_parser("convert-gdu", help="将 gdu 或 ncdu v1 JSON 转为 pwalk CSV")
    convert.add_argument("input", type=_path, metavar="INPUT", help="JSON 或 JSON.gz 文件")
    _output(convert)
    convert.add_argument("--gzip", action="store_true", help="强制 gzip 压缩，保留指定文件名")
    convert.set_defaults(handler=_convert)

    report = commands.add_parser("report", help="生成 POSIX 和共享存储容量与冷数据报表")
    _report_options(report, [1, 2, 3])
    report.add_argument("--root", help="显式指定 CSV 中的扫描根目录")
    report.add_argument("--cold-depth", type=_positive, default=2, help="冷目录的分组深度，默认 2")
    report.add_argument("--cold-min-mb", type=_megabytes, default=0, help="候选目录的最小磁盘容量（MiB）")
    report.add_argument("--uid-map", type=_path, help="passwd 或 UID/GID JSON 文件")
    report.add_argument("--include-atime", action="store_true", help="输出访问时间分布")
    report.set_defaults(handler=_report)

    inventory = commands.add_parser(
        "inventory-report", aliases=("oss-report",), help="分析对象存储清单（Inventory）CSV",
    )
    _report_options(inventory, [1, 2])
    inventory.add_argument("--has-header", action="store_true", help="输入 CSV 包含表头")
    inventory.add_argument("--columns", type=_columns, help="按 CSV 顺序指定列名")
    inventory.add_argument("--url-decode", action="store_true", help="解码对象 Key 中的百分号编码")
    inventory.set_defaults(handler=_inventory_report)

    archive = commands.add_parser("archive", help="流式归档目录并逐片写入与回读校验")
    archive.add_argument("source", type=_path, metavar="SRC_DIR", help="源目录")
    _output(archive)
    archive.add_argument("--shard-size", type=_shard_size, default=DEFAULT_SHARD_SIZE,
                         help="分片大小上限，默认 4G")
    archive.add_argument("--compress", choices=("none", "pigz", "gzip"), default="none")
    archive.add_argument("--pigz-threads", type=_positive, default=16, help="pigz 线程数，默认 16")
    archive.add_argument("--stage-dir", type=_path, metavar="DIR", help="本地暂存目录")
    archive.add_argument("--dry-run", action="store_true", help="检查路径、空间和目标读写")
    archive.add_argument("--no-verify", action="store_true", help="跳过写入后的回读校验")
    archive.add_argument("--force", action="store_true", help="清除已有归档分片和清单后重新写入")
    _index_options(archive)
    archive.add_argument("--write-tombstone", action="store_true", help="在源目录旁写入映射存根")
    archive.add_argument("--json", action="store_true", help="输出 JSON")
    archive.set_defaults(handler=_archive)

    verify = commands.add_parser("verify-archive", help="根据清单验证所有归档分片")
    verify.add_argument("path", type=_path, metavar="ARCHIVE_DIR", help="归档目录")
    verify.add_argument("--json", action="store_true", help="输出 JSON")
    verify.set_defaults(handler=_verify_archive)

    record = commands.add_parser("record-mapping", help="记录源目录与归档之间的双向映射")
    _mapping_arguments(record)
    record.add_argument("--skip-verify", action="store_true", help="仅检查归档元数据和分片大小")
    record.add_argument("--source-status", choices=("retained", "deleted"), default="retained")
    record.set_defaults(handler=_record_mapping)

    purge = commands.add_parser("purge-verified", help="校验归档并确认双向映射后删除源目录")
    _mapping_arguments(purge)
    purge.add_argument("--yes-delete-source", action="store_true", help="明确确认删除源目录")
    purge.add_argument("--workers", type=_positive, default=8, metavar="N", help="删除线程数，默认 8")
    purge.add_argument("--dry-run", action="store_true", help="验证并预览待删除路径")
    purge.set_defaults(handler=_purge_verified)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, ValueError, csv.Error, EOFError, RuntimeError, sqlite3.Error,
            subprocess.SubprocessError) as error:
        print(f"storage-audit: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("storage-audit: 已中断。", file=sys.stderr)
        return 130
