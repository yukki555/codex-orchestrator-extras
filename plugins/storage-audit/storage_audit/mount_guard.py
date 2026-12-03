from __future__ import annotations

import os
import platform
import re
import subprocess
from dataclasses import dataclass
from typing import Iterable, Optional

OBJECT_FS = {"ossfs", "ossfs2", "s3fs", "goofys", "gcsfuse", "cosfs"}
NETWORK_FS = {
    "cpfs", "bmcpfs", "fuse.cpfs", "fuse.aliyun-alinas-efc", "aliyun-alinas-efc",
    "alinas", "fuse.alinas", "lustre", "gpfs", "nfs", "nfs4",
    "ceph", "fuse.ceph", "eflo",
}
NETWORK_THREAD_CAP = 32


def contains(directory: str, path: str) -> bool:
    return path == directory or path.startswith(directory.rstrip("/") + "/")


@dataclass(frozen=True)
class Mount:
    device: str
    mountpoint: str
    fstype: str

    @property
    def blocked(self) -> bool:
        device = self.device.casefold()
        source = re.split(r"[:#@]", device, maxsplit=1)[0].rsplit("/", 1)[-1]
        return bool(OBJECT_FS.intersection({
            self.fstype.casefold().removeprefix("fuse."),
            source.removeprefix("fuse."),
        }))

    @property
    def network(self) -> bool:
        return self.fstype.casefold() in NETWORK_FS

    def as_dict(self) -> dict:
        return {
            "device": self.device, "mountpoint": self.mountpoint, "fstype": self.fstype,
            "blocked": self.blocked, "network": self.network,
        }


def _unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def parse_proc_mounts(content: str) -> list[Mount]:
    mounts = []
    for line in content.splitlines():
        fields = line.split()
        if len(fields) >= 3:
            device, mountpoint, fstype = map(_unescape, fields[:3])
            mounts.append(Mount(device, os.path.normpath(mountpoint), fstype))
    return mounts


def parse_macos_mount(content: str) -> list[Mount]:
    mounts = []
    for line in content.splitlines():
        match = re.fullmatch(r"(.+?) on (.+) \(([^,()]+)(?:,.*)?\)", line)
        if match:
            device, mountpoint, fstype = map(_unescape, match.groups())
            mounts.append(Mount(device, os.path.normpath(mountpoint), fstype.strip()))
    return mounts


def read_mounts() -> list[Mount]:
    if platform.system() == "Linux":
        with open("/proc/mounts", encoding="utf-8", errors="surrogateescape") as stream:
            return parse_proc_mounts(stream.read())
    if platform.system() == "Darwin":
        process = subprocess.run(
            ["/sbin/mount"], capture_output=True, text=True, errors="replace",
            check=True, shell=False,
        )
        return parse_macos_mount(process.stdout)
    return []


def inspect_mount(path: str, mounts: Optional[Iterable[Mount]] = None) -> Optional[Mount]:
    target = os.path.realpath(path)
    best = None
    for mount in read_mounts() if mounts is None else mounts:
        if contains(mount.mountpoint, target) and (
            best is None or len(mount.mountpoint) >= len(best.mountpoint)
        ):
            best = mount
    return best


def blocked_message(mount: Mount) -> str:
    return (
        f"已阻止扫描对象存储挂载 {mount.mountpoint!r}（{mount.fstype}，{mount.device}）。\n"
        "通过 ossfs/ossfs2 等 FUSE 挂载做 POSIX 遍历会产生大量对象 API 请求，"
        "可能触发限流、增加费用并拖慢共享挂载。\n"
        "可用 rclone 浏览：rclone ncdu --fast-list 'remote:bucket/prefix'\n"
        "可用 ossutil 2.0 汇总：ossutil du 'oss://bucket/prefix/'\n"
        "全量报表可使用对象存储清单（Inventory）：storage-audit inventory-report inventory.csv.gz -o inventory-report\n"
        "只有确认可接受请求量时才使用 --allow-fuse-oss。"
    )
