from __future__ import annotations

import csv
from itertools import islice
from pathlib import Path


def format_bytes(value) -> str:
    amount = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if abs(amount) < 1024 or unit == "EiB":
            return f"{amount:,.0f} {unit}" if unit == "B" else f"{amount:,.2f} {unit}"
        amount /= 1024
    raise AssertionError("unreachable")


def _cell(value) -> str:
    if value is None:
        return ""
    text = (
        str(value).replace("|", "\\|")
        .replace("\r\n", "<br>").replace("\r", "<br>").replace("\n", "<br>")
    )
    return f"`{text}`" if text.startswith("<") and text.endswith(">") else text


def markdown_table(headers, rows) -> str:
    def line(values):
        return "| " + " | ".join(map(_cell, values)) + " |"

    return "\n".join([line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)])


def _percentage(value) -> str:
    return f"{float(value or 0):.2f}%"


def _display_row(row, columns):
    for name, _ in columns:
        value = row.get(name)
        if value in ("", None):
            yield ""
        elif name.endswith("_ratio"):
            yield f"{float(value):.2f}x"
        elif name.endswith("_bytes"):
            yield format_bytes(value)
        elif name.startswith("pct_") or name.endswith("_pct"):
            yield _percentage(value)
        elif name.endswith("_count") or name in {"unique_inodes"}:
            yield f"{int(value):,}"
        else:
            yield value


def render_report(directory: Path, summary: dict, sections: list, top: int, oss: bool) -> str:
    title = "对象存储清单容量审计" if oss else "存储容量审计"
    lines = [f"# {title}", "", "## 概览", ""]
    if oss:
        rows = [
            ("对象数", f"{summary['total_objects']:,}"),
            ("总逻辑容量", format_bytes(summary["total_bytes"])),
            ("冷对象容量", format_bytes(summary["cold_bytes"])),
            ("冷对象容量占比", _percentage(summary["cold_pct"])),
            ("缺少有效修改时间的对象", f"{summary['unknown_mtime_objects']:,}"),
        ]
    else:
        rows = [
            ("扫描根目录", summary["scan_root"]),
            ("常规文件路径数", f"{summary['total_regular_files']:,}"),
            ("去重后的常规文件数", f"{summary['unique_inodes']:,}"),
            ("硬链接重复路径数", f"{summary['hardlink_duplicate_entries']:,}"),
            ("去重扣除的磁盘容量", format_bytes(summary["hardlink_saved_bytes"])),
            ("目录数", f"{summary['total_directories']:,}"),
            ("符号链接数", f"{summary['symlinks']:,}"),
            ("其他特殊条目数", f"{summary['special_entries']:,}"),
            ("逻辑容量", format_bytes(summary["apparent_bytes"])),
            ("磁盘容量", format_bytes(summary["disk_bytes"])),
            ("磁盘容量与逻辑容量之比", f"{summary['block_amplification_ratio']:.2f}x"),
            ("小于 64 KiB 的文件", f"{summary['small_files_count']:,}"),
            ("小文件占比", _percentage(summary["small_file_pct"])),
            ("冷文件磁盘容量", format_bytes(summary["cold_bytes"])),
            ("冷文件磁盘容量占比", _percentage(summary["cold_pct"])),
            ("缺少有效修改时间的文件", f"{summary['unknown_mtime_files']:,}"),
        ]
    rows.extend([("参考时间（Unix 秒）", summary["now"]), ("冷数据阈值（天）", summary["cold_days"])])
    lines.append(markdown_table(("指标", "值"), rows))
    if not oss and summary["small_files_count"]:
        lines.extend([
            "",
            f"小文件占去重后文件数的 {_percentage(summary['small_file_pct'])}。"
            "小文件集中时应同时查看文件数、磁盘占比和块放大率，再评估元数据压力。",
        ])
    for filename, heading, columns in sections:
        lines.extend(["", f"## {heading}", ""])
        with (directory / filename).open(encoding="utf-8", newline="") as stream:
            preview = list(islice(csv.DictReader(stream), top + 1))
        if preview:
            lines.append(markdown_table(
                [label for _, label in columns],
                [_display_row(row, columns) for row in preview[:top]],
            ))
            if len(preview) > top:
                lines.extend(["", f"此处展示前 {top} 行，完整结果见 [{filename}](./{filename})。"])
        else:
            lines.append("没有符合条件的记录。")
        if filename == "cold_heavy_dirs.csv":
            lines.extend(["", "该表供清理前核查。请确认数据归属、保留要求和硬链接位置。"])
    return "\n".join(lines) + "\n"
