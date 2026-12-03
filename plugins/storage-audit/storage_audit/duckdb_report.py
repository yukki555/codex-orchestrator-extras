from __future__ import annotations

import csv
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from .formatters import render_report
from .gdu_parser import convert_gdu
from .uid_map import load_uid_map
from .walker import is_gzip, open_text, write_json

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"
OSS_COLUMNS = (
    "Bucket", "Key", "Size", "LastModifiedDate", "ETag", "StorageClass",
    "IsMultipartUploaded", "EncryptionStatus",
)
OSS_REQUIRED = {"bucket", "key", "size", "lastmodifieddate", "storageclass"}
CPFS_USAGE = (
    ("file_count", "文件数"), ("apparent_bytes", "逻辑容量"),
    ("disk_bytes", "磁盘容量"), ("pct_of_disk", "磁盘占比"),
)
OSS_USAGE = (
    ("object_count", "对象数"), ("total_bytes", "逻辑容量"), ("pct_of_bytes", "容量占比"),
)


@dataclass(frozen=True)
class Table:
    filename: str
    heading: str
    query: str
    columns: tuple


def sql_literal(value: str) -> str:
    if "\x00" in value:
        raise ValueError("SQL 路径和字符串参数不能包含 NUL 字符。")
    return "'" + value.replace("'", "''") + "'"


def _setup(name: str, **bindings: str) -> str:
    sql = (SQL_DIR / name).read_text(encoding="utf-8")
    core = sql.split("-- Report setup\n", 1)[1].split("-- Standalone queries", 1)[0]
    # Bind trusted SQL expressions before sending SQL to the CLI. DuckDB 1.0 lacks SET VARIABLE.
    return re.sub(r"getvariable\('([a-z_]+)'\)", lambda match: bindings[match[1]], core)


def _compression(path: Path) -> str:
    return "gzip" if is_gzip(path) else "none"


def _run_duckdb(binary: Optional[str], sql: str, scratch: Path) -> None:
    executable = binary or shutil.which("duckdb")
    if executable is None:
        raise ValueError("找不到 DuckDB CLI，请安装 duckdb 或指定 --duckdb-bin。")
    spill = sql_literal(str(scratch / "duckdb-spill"))
    config = (
        f"SET threads = {min(8, os.cpu_count() or 1)};\n"
        f"SET temp_directory = {spill};\n"
        "SET preserve_insertion_order = false;\n"
    )
    result = subprocess.run(
        [executable, "-init", os.devnull, "-batch", "-bail", "-csv", ":memory:"],
        input=config + sql, text=True, encoding="utf-8", errors="replace",
        capture_output=True, env={**os.environ, "DUCKDB_AGENT_MODE": "0"}, shell=False,
    )
    if result.returncode:
        raise ValueError(f"DuckDB 退出码为 {result.returncode}。\n{result.stderr.strip()}")


def _cpfs_tables(depths: list[int], top: int, cold_depth: int,
                 cold_min_bytes: int, include_atime: bool) -> list[Table]:
    directory_columns = (
        ("dir_path", "目录"), ("file_count", "文件路径数"), ("unique_inodes", "去重文件数"),
        ("apparent_bytes", "逻辑容量"), ("disk_bytes", "磁盘容量"),
        ("pct_of_disk", "磁盘占比"), ("small_file_pct", "小文件占比"),
    )
    tables = [
        Table(
            f"by_depth_{depth}.csv", f"深度 {depth} 的目录容量",
            f"SELECT * EXCLUDE (known_mtime) FROM cpfs_directory({depth}) ORDER BY disk_bytes DESC, dir_path",
            directory_columns,
        ) for depth in depths
    ]
    tables.extend([
        Table("by_user.csv", "按文件所有者汇总", "SELECT * FROM cpfs_users ORDER BY disk_bytes DESC, uid",
              (("uid", "UID"), ("username", "用户名"), *CPFS_USAGE,
               ("cold_bytes", "冷数据容量"), ("cold_pct", "冷数据占比"))),
        Table("by_age.csv", "按修改时间分组", "SELECT * FROM cpfs_age(false)",
              (("bucket", "距参考时间"), *CPFS_USAGE)),
        Table("by_size_bucket.csv", "文件大小分布", "SELECT * FROM cpfs_sizes",
              (("bucket", "大小区间"), *CPFS_USAGE, ("count_pct", "文件数占比"),
               ("block_overhead_ratio", "块放大率"))),
        Table("by_extension.csv", "占用空间最多的扩展名",
              f"SELECT * FROM cpfs_extensions ORDER BY disk_bytes DESC, extension LIMIT {top}",
              (("extension", "扩展名"), *CPFS_USAGE)),
        Table("top_files.csv", "占用空间最大的文件",
              f"SELECT * FROM cpfs_largest ORDER BY disk_bytes DESC, apparent_bytes DESC, filename LIMIT {top}",
              (("filename", "路径"), ("username", "所有者"), ("apparent_bytes", "逻辑容量"),
               ("disk_bytes", "磁盘容量"), ("mtime_iso", "修改时间（UTC）"))),
        Table("cold_heavy_dirs.csv", "冷数据清理候选目录",
              f"SELECT * FROM cpfs_cold({cold_depth}, {cold_min_bytes}) ORDER BY disk_bytes DESC, dir_path",
              (*directory_columns, ("newest_mtime", "最近修改时间（Unix 秒）"))),
    ])
    if include_atime:
        tables.insert(len(depths) + 2, Table(
            "by_atime.csv", "按访问时间分组", "SELECT * FROM cpfs_age(true)",
            (("bucket", "距参考时间"), *CPFS_USAGE),
        ))
    return tables


def _oss_tables(depths: list[int], top: int) -> list[Table]:
    return [
        *[
            Table(
                f"by_depth_{depth}.csv", f"深度 {depth} 的对象前缀容量",
                f"SELECT * FROM oss_prefix({depth}) ORDER BY total_bytes DESC, bucket, prefix",
                (("bucket", "Bucket"), ("prefix", "前缀"), *OSS_USAGE, ("cold_bytes", "冷对象容量")),
            ) for depth in depths
        ],
        Table("by_storage_class.csv", "按存储类型汇总",
              "SELECT * FROM oss_classes ORDER BY total_bytes DESC, storage_class",
              (("storage_class", "存储类型"), *OSS_USAGE, ("cold_bytes", "冷对象容量"))),
        Table("by_age.csv", "按对象修改时间分组", "SELECT * FROM oss_age",
              (("bucket", "距参考时间"), *OSS_USAGE)),
        Table("by_extension.csv", "容量最大的扩展名",
              f"SELECT * FROM oss_extensions ORDER BY total_bytes DESC, extension LIMIT {top}",
              (("extension", "扩展名"), *OSS_USAGE)),
        Table("top_objects.csv", "容量最大的对象",
              f"SELECT * FROM oss_largest ORDER BY total_bytes DESC, bucket, key LIMIT {top}",
              (("bucket", "Bucket"), ("key", "对象 Key"), ("total_bytes", "逻辑容量"),
               ("storage_class", "存储类型"), ("last_modified_iso", "修改时间（UTC）"))),
    ]


def _publish(source: Path, directory: Path, scratch: Path, binary: Optional[str], setup: str,
             summary_view: str, tables: list[Table], top: int, oss: bool) -> dict:
    names = ["summary.json", *(table.filename for table in tables), "report.md"]
    if source.resolve() in {(directory / name).resolve() for name in names}:
        raise ValueError("报表输出不能覆盖输入文件。")
    raw_summary = scratch / "summary-rows.json"
    queries = [
        f"COPY (SELECT * FROM {summary_view}) TO {sql_literal(str(raw_summary))} (FORMAT JSON, ARRAY true);",
    ]
    for table in tables:
        target = sql_literal(str(scratch / table.filename))
        queries.append(f"COPY ({table.query}) TO {target} (FORMAT CSV, HEADER true);")
    _run_duckdb(binary, setup + "\n" + "\n".join(queries) + "\n", scratch)
    summary_rows = json.loads(raw_summary.read_text(encoding="utf-8"))
    summary, = summary_rows
    write_json(scratch / "summary.json", summary)
    sections = [(table.filename, table.heading, table.columns) for table in tables]
    (scratch / "report.md").write_text(
        render_report(scratch, summary, sections, top, oss), encoding="utf-8",
    )
    for name in names:
        os.replace(scratch / name, directory / name)
    return summary


def _validate_numbers(depths, top, cold_days, now) -> int:
    if not depths or any(type(depth) is not int or not 1 <= depth <= 2 ** 31 - 1 for depth in depths):
        raise ValueError("目录深度必须是正整数。")
    if type(top) is not int or not 1 <= top <= 2 ** 31 - 1:
        raise ValueError("Top-N 必须是正整数。")
    if type(cold_days) is not int or not 0 <= cold_days <= 2 ** 31 - 1:
        raise ValueError("冷数据阈值必须是范围内的非负整数天数。")
    now = int(time.time()) if now is None else now
    if type(now) is not int or not -62135596800 <= now <= 253402300799:
        raise ValueError("参考时间必须是公元 1 至 9999 年间的 Unix 秒数。")
    return now


def _uid_setup(names: dict, scratch: Path) -> str:
    if not names:
        return ""
    path = scratch / "uid-names.csv"
    with path.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(names.items())
    return f"COPY uid_names FROM {sql_literal(str(path))} (FORMAT CSV, HEADER false, DELIMITER ',');"


def posix_report(source: Path, directory: Path, *, root: Optional[str], depths: list[int],
                 top: int, cold_days: int, cold_depth: int, cold_min_bytes: int,
                 uid_map: Optional[Path], now: Optional[int], binary: Optional[str],
                 include_atime: bool) -> dict:
    now = _validate_numbers([*depths, cold_depth], top, cold_days, now)
    if type(cold_min_bytes) is not int or not 0 <= cold_min_bytes <= 2 ** 127 - 1:
        raise ValueError("冷目录最小容量超出有效范围。")
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".storage-audit-", dir=directory) as temp:
        scratch = Path(temp)
        data = source
        exported = source.name.lower().endswith((".json", ".json.gz"))
        if exported:
            data = scratch / "converted.csv.gz"
            convert_gdu(source, data)
        else:
            sidecar = Path(str(source) + ".meta.json")
            if sidecar.is_file():
                metadata = json.loads(sidecar.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict):
                    raise ValueError(f"扫描元数据文件应包含 JSON 对象：{sidecar}")
                exported = metadata.get("engine") == "gdu-json"
        sibling = Path(str(source) + ".uid_map.json")
        mapping = uid_map if uid_map is not None else (sibling if sibling.is_file() else None)
        names = load_uid_map(mapping)["uids"] if mapping is not None else {}
        setup = _setup(
            "posix_report.sql", input_csv=sql_literal(str(data)),
            scan_root=sql_literal(os.path.normpath(root)) if root else "NULL",
            now_epoch=str(now), cold_days=str(cold_days),
            input_compression=sql_literal(_compression(data)),
            zero_is_unknown="true" if exported else "false",
        ) + _uid_setup(names, scratch)
        tables = _cpfs_tables(depths, top, cold_depth, cold_min_bytes, include_atime)
        return _publish(source, directory, scratch, binary, setup, "cpfs_summary", tables, top, False)


def _validate_columns(columns: tuple[str, ...]) -> list[str]:
    lower = [column.casefold() for column in columns]
    if len(lower) != len(set(lower)) or any(not name for name in lower):
        raise ValueError("对象存储清单（Inventory）列名必须非空且互不相同。")
    missing = OSS_REQUIRED.difference(lower)
    if missing:
        raise ValueError(f"对象存储清单（Inventory）缺少必需列 {', '.join(sorted(missing))}。")
    return lower


def _decode_inventory(source: Path, output: Path, columns: Optional[tuple[str, ...]],
                      has_header: bool) -> None:
    with open_text(source) as incoming, gzip.open(
        output, "wt", encoding="utf-8", newline="", compresslevel=3,
    ) as outgoing:
        reader = csv.reader(incoming, strict=True)
        writer = csv.writer(outgoing)
        if has_header:
            header = next(reader, None)
            if header is None:
                raise ValueError("对象存储清单（Inventory）缺少 CSV 表头。")
            writer.writerow(header)
            if columns is None:
                columns = tuple(header)
        names = _validate_columns(columns or OSS_COLUMNS)
        key_index = names.index("key")
        for row in reader:
            if not row:
                continue
            if len(row) != len(names):
                raise ValueError(f"对象存储清单（Inventory）第 {reader.line_num} 行的列数与声明不一致。")
            row[key_index] = unquote(row[key_index], encoding="utf-8", errors="replace")
            writer.writerow(row)


def inventory_report(source: Path, directory: Path, *, depths: list[int], top: int,
                     cold_days: int, has_header: bool, columns: Optional[tuple[str, ...]],
                     url_decode: bool, now: Optional[int], binary: Optional[str]) -> dict:
    now = _validate_numbers(depths, top, cold_days, now)
    if columns is None and not has_header:
        columns = OSS_COLUMNS
    if columns is not None:
        _validate_columns(columns)
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".storage-audit-", dir=directory) as temp:
        scratch = Path(temp)
        data = source
        if url_decode:
            data = scratch / "decoded.csv.gz"
            _decode_inventory(source, data, columns, has_header)
        reader = "all_varchar=true"
        if columns is not None:
            types = ", ".join(f"{sql_literal(name)}: 'VARCHAR'" for name in columns)
            reader = f"auto_detect=false, columns={{{types}}}"
        header = "true" if has_header else "false"
        setup = (
            "CREATE TEMP VIEW inventory_source AS SELECT * FROM read_csv("
            f"{sql_literal(str(data))}, header={header}, delim=',', "
            f"compression={sql_literal(_compression(data))}, {reader});\n"
            + _setup("object_inventory_report.sql", now_epoch=str(now), cold_days=str(cold_days))
        )
        return _publish(source, directory, scratch, binary, setup, "oss_summary",
                        _oss_tables(depths, top), top, True)


cpfs_report = posix_report
oss_report = inventory_report
