from __future__ import annotations

import grp
import json
import pwd
from pathlib import Path


def _system_id(number: int) -> str:
    # Darwin directory services expose some uid_t/gid_t values as signed integers.
    return str(number if number >= 0 else number + 2 ** 32)


def capture_uid_map() -> dict:
    uids, gids = {}, {}
    for entry in pwd.getpwall():
        uids.setdefault(_system_id(entry.pw_uid), entry.pw_name)
    for entry in grp.getgrall():
        gids.setdefault(_system_id(entry.gr_gid), entry.gr_name)
    return {"uids": uids, "gids": gids}


def _names(values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("UID/GID 映射必须是 JSON 对象。")
    result = {}
    for key, name in values.items():
        if not key.isascii() or not key.removeprefix("-").isdecimal() or not isinstance(name, str):
            raise ValueError("UID/GID 映射只接受整数 ID 和名称。")
        number = int(key)
        if not -2 ** 31 <= number < 2 ** 64:
            raise ValueError("UID/GID 超出有效范围。")
        result[_system_id(number)] = name
    return result


def load_uid_map(path: Path) -> dict:
    if path.resolve() == Path("/etc/shadow").resolve():
        raise ValueError("UID/GID 映射请使用 passwd 或 JSON 文件。")
    with path.open(encoding="utf-8", errors="replace") as stream:
        first = stream.read(4096).lstrip()
        stream.seek(0)
        if path.suffix.lower() == ".json" or first.startswith("{"):
            data = json.load(stream)
            if not isinstance(data, dict):
                raise ValueError("UID/GID 映射必须是 JSON 对象。")
            return {"uids": _names(data.get("uids", {})), "gids": _names(data.get("gids", {}))}
        uids = {}
        for line in stream:
            fields = line.rstrip("\r\n").split(":")
            if len(fields) == 7 and fields[2].isascii() and fields[2].removeprefix("-").isdecimal():
                uids[fields[2]] = fields[0]
        return {"uids": _names(uids), "gids": {}}
