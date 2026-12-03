from __future__ import annotations

import json
import posixpath
import time
from dataclasses import dataclass
from pathlib import Path

from .walker import (
    DIRECTORY, REGULAR, SYMLINK, ScanStats, csv_output, extension, open_text, utf8,
)


class ExportReader:
    """Read the tree syntax incrementally, decoding one metadata object at a time."""

    def __init__(self, stream):
        self.stream = stream
        self.decoder = json.JSONDecoder()
        self.buffer = ""
        self.offset = 0
        self.eof = False

    def fill(self):
        self.buffer = self.buffer[self.offset:] + self.stream.read(65536)
        self.offset = 0
        if not self.buffer:
            self.eof = True

    def peek(self):
        while True:
            while self.offset < len(self.buffer):
                char = self.buffer[self.offset]
                if char not in " \t\r\n":
                    return char
                self.offset += 1
            if self.eof:
                return ""
            self.fill()

    def expect(self, char):
        if self.peek() != char:
            raise ValueError(f"gdu/ncdu v1 JSON 在此处应包含 {char!r}。")
        self.offset += 1

    def value(self):
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.offset)
                # A number can end at a chunk boundary before all digits are read.
                if end == len(self.buffer) and not self.eof:
                    self._extend()
                    continue
                self.offset = end
                return value
            except json.JSONDecodeError:
                if self.eof:
                    raise
                self._extend()

    def _extend(self):
        chunk = self.stream.read(65536)
        if chunk:
            if len(self.buffer) - self.offset > 4 * 1024 * 1024:
                raise ValueError("gdu/ncdu 单条元数据超过 4 MiB 或 JSON 损坏。")
            self.buffer = self.buffer[self.offset:] + chunk
            self.offset = 0
        else:
            self.eof = True

    def metadata(self):
        if self.peek() != "{":
            raise ValueError("gdu/ncdu v1 JSON 条目应包含元数据对象。")
        value = self.value()
        return value


def _integer(meta: dict, name: str, default: int = 0, *, signed: bool = False) -> int:
    value = meta.get(name)
    if value is None:
        return default
    if type(value) is not int or (value < 0 and not signed):
        raise ValueError(f"gdu/ncdu 字段 {name} 必须是有效整数。")
    return value


def _row(meta: dict, path: str, parent_inode: int, depth: int, device: int, mode: str):
    size = _integer(meta, "asize")
    disk = _integer(meta, "dsize", size)
    return [
        _integer(meta, "ino"), parent_inode, depth, utf8(path),
        "" if mode == DIRECTORY else utf8(extension(path)),
        _integer(meta, "uid"), _integer(meta, "gid"), size, _integer(meta, "dev", device),
        (disk + 511) // 512, _integer(meta, "nlink", 1), mode,
        _integer(meta, "atime", signed=True), _integer(meta, "mtime", signed=True),
        _integer(meta, "ctime", signed=True), 0 if mode == DIRECTORY else -1, 0,
    ]


@dataclass
class Directory:
    path: str
    row: list
    excluded: bool


def read_export(source: Path, emit, stats: ScanStats) -> ScanStats:
    started = time.monotonic()
    with open_text(source) as stream:
        reader = ExportReader(stream)
        reader.expect("[")
        major = reader.value()
        reader.expect(",")
        minor = reader.value()
        if type(major) is not int or major != 1 or type(minor) is not int or minor < 0:
            raise ValueError("仅支持 gdu/ncdu v1 JSON 导出。")
        reader.expect(",")
        reader.metadata()
        reader.expect(",")
        reader.expect("[")
        root_meta = reader.metadata()
        root_name = root_meta.get("name")
        if not isinstance(root_name, str) or not root_name:
            raise ValueError("gdu/ncdu 导出的根目录缺少有效的 name。")
        root = posixpath.normpath(root_name)
        stats.root = utf8(root)
        if root_meta.get("read_error"):
            stats.error(root, "read_error")
        stack = [Directory(root, _row(root_meta, root, 0, 0, 0, DIRECTORY), False)]
        while stack:
            parent = stack[-1]
            if reader.peek() == "]":
                reader.expect("]")
                stack.pop()
                if not parent.excluded:
                    emit(parent.row)
                    stats.count(DIRECTORY)
                continue
            reader.expect(",")
            is_dir = reader.peek() == "["
            if is_dir:
                reader.expect("[")
            meta = reader.metadata()
            name = meta.get("name")
            if not isinstance(name, str) or name in {"", ".", ".."} or "/" in name:
                raise ValueError("gdu/ncdu 子条目的 name 必须是单个 POSIX 路径组件。")
            path = posixpath.join(parent.path, name) if parent.path != "." else name
            if meta.get("read_error"):
                stats.error(path, "read_error")
            excluded = parent.excluded or bool(meta.get("excluded"))
            mode = DIRECTORY if is_dir else (SYMLINK if meta.get("notreg") else REGULAR)
            row = _row(meta, path, parent.row[0], parent.row[2] + 1, parent.row[8], mode)
            if is_dir:
                stack.append(Directory(path, row, excluded))
            elif not excluded:
                parent.row[15] += 1
                if mode == REGULAR:
                    parent.row[16] += row[7]
                emit(row)
                stats.count(mode)
        reader.expect("]")
        if reader.peek():
            raise ValueError("gdu/ncdu 导出结束后包含多余内容。")
    stats.finish(started)
    return stats


def convert_gdu(source: Path, output: Path, compress: bool = False) -> ScanStats:
    sidecars = [Path(str(output) + suffix) for suffix in (".meta.json", ".uid_map.json")]
    if source.resolve() in {path.resolve() for path in [output, *sidecars]}:
        raise ValueError("转换输出及旁文件必须与输入路径不同。")
    stats = ScanStats("", "gdu-json", 1)
    with csv_output(output, compress) as emit:
        read_export(source, emit, stats)
    stats.output_path = str(output)
    stats.save(output)
    return stats
