#!/usr/bin/env python3
"""Linux DSW CPU keepalive. Use 'serve' in tmux and 'run COMMAND ...' for training."""

import argparse
import contextlib
import csv
import ctypes
import datetime
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import resource
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

LOCK_DIR = Path("/tmp") / f"dsw-cpu-keepalive-{os.getuid()}"
PROC = Path("/proc")
PPU_NODE = re.compile(r"alixpu_ppu[0-9]+")
CPU_LABEL = re.compile(r"cpu([0-9]+)(?=\s|$)")
PPU_QUERY = ("--query-compute-apps=ppu_uuid,pid,process_name,used_memory", "--format=csv,noheader,nounits")
NONBLOCK = fcntl.LOCK_EX | fcntl.LOCK_NB


def prepare_lock_dir(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError(f"Lock directory must be owned by this user and protected from writes by others: {directory}")


@contextlib.contextmanager
def lock(directory, name, mode):
    fd = os.open(directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError(f"Invalid lock file: {directory / name}")
        fcntl.flock(fd, mode)
        yield fd
    finally:
        # Close rather than unlocking explicitly. Inherited worker descriptors must keep the lock.
        os.close(fd)


def lock_held(directory, name):
    try:
        with lock(directory, name, NONBLOCK):
            return False
    except BlockingIOError:
        return True


def resolve_ppu_smi(override):
    if override is not None:
        return shutil.which(override)
    return (shutil.which("ppu-smi")
            or shutil.which("/usr/local/PPU_SDK/ppu-smi/bin/ppu-smi")
            or shutil.which("/usr/local/PPU_SDK/bin/ppu-smi"))


def ppu_apps(binary, timeout):
    result = subprocess.run([binary, *PPU_QUERY], capture_output=True, text=True,
                            encoding="utf-8", check=True, timeout=timeout)
    apps = []
    for row in csv.reader(io.StringIO(result.stdout), skipinitialspace=True, strict=True):
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        if len(row) != 4:
            raise ValueError("expected four fields in ppu-smi CSV")
        uuid, pid, name, memory = (field.strip() for field in row)
        if not uuid or not name or not re.fullmatch(r"[0-9]+", pid) or int(pid) < 1:
            raise ValueError("invalid compute app in ppu-smi CSV")
        if not re.fullmatch(r"[0-9]+", memory):
            raise ValueError("invalid used_memory in ppu-smi CSV")
        apps.append(int(pid))
    return apps


def ppu_fd_holder(excluded, proc_root=PROC):
    for proc in proc_root.iterdir():
        if not proc.name.isascii() or not proc.name.isdecimal() or int(proc.name) in excluded:
            continue
        try:
            for fd in (proc / "fd").iterdir():
                try:
                    device = os.readlink(fd).removesuffix(" (deleted)")
                except OSError:
                    continue
                if device.startswith("/dev/") and PPU_NODE.fullmatch(device[5:]):
                    return int(proc.name)
        except OSError:
            continue
    return None


def cpu_ticks(raw):
    label, *values = raw.split()
    if (label != "cpu" and not CPU_LABEL.fullmatch(label)) or len(values) < 4:
        raise ValueError("invalid CPU counters in /proc/stat")
    # Linux includes guest and guest_nice in user and nice.
    fields = [int(value) for value in values[:8]]
    total = sum(fields)
    return total, total - fields[3] - (fields[4] if len(fields) > 4 else 0)


def child_ticks(raw):
    fields = raw.rsplit(")", 1)[1].split()
    return int(fields[11]) + int(fields[12])


class CpuMeter:
    def __init__(self, proc_root=PROC, affinity=None):
        self.proc_root = proc_root
        self.affinity = affinity if affinity is not None else getattr(os, "sched_getaffinity", None)
        self.allowed = None
        self.clk_tck = os.sysconf("SC_CLK_TCK")
        self.previous = None

    def _read_cpu_ticks(self, allowed):
        with (self.proc_root / "stat").open() as handle:
            aggregate = handle.readline()
            if allowed is not None:
                has_per_cpu = False
                counters = []
                for line in handle:
                    match = CPU_LABEL.match(line)
                    if match:
                        has_per_cpu = True
                        if int(match[1]) in allowed:
                            counters.append(cpu_ticks(line))
                if counters:
                    totals, busy = zip(*counters)
                    return sum(totals), sum(busy)
                if has_per_cpu:
                    raise ValueError("no counters for CPUs in the affinity mask in /proc/stat")
        return cpu_ticks(aggregate)

    def sample(self, children):
        allowed = self.affinity(0) if self.affinity is not None else None
        if allowed is not None:
            allowed = frozenset(allowed)
        if allowed != self.allowed:
            self.allowed = allowed
            self.previous = None
        live_ticks = 0
        for child in children:
            if child.poll() is not None:
                continue
            try:
                live_ticks += child_ticks((self.proc_root / str(child.pid) / "stat").read_text())
            except (OSError, ValueError, IndexError) as exc:
                if child.poll() is None:
                    raise OSError(f"cannot read CPU counters for live worker {child.pid}: {exc}") from exc
        self_usage = resource.getrusage(resource.RUSAGE_SELF)
        child_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        own = live_ticks + self.clk_tck * (
            self_usage.ru_utime + self_usage.ru_stime + child_usage.ru_utime + child_usage.ru_stime)
        total, busy = self._read_cpu_ticks(allowed)
        previous = self.previous
        if previous is not None and total == previous[0]:
            return None
        own = max(previous[2], own) if previous is not None else own
        self.previous = total, busy, own
        if previous is None or total < previous[0] or busy < previous[1]:
            return None
        elapsed = total - previous[0]
        busy -= previous[1]
        own -= previous[2]
        return (100.0 * busy / elapsed, 100.0 * min(busy, own) / elapsed,
                100.0 * max(0.0, busy - own) / elapsed)


def worker(parent):
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if sys.platform == "linux":
        with contextlib.suppress(OSError, AttributeError):
            ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
    try:
        os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    except (OSError, AttributeError) as exc:
        print(f"SCHED_IDLE unavailable, using nice(19): {exc}", file=sys.stderr, flush=True)
        os.nice(19)
    while not stopping and os.getppid() == parent:
        hashlib.pbkdf2_hmac("sha256", b"dsw", b"cpu", 50000)


def stop_workers(children, timeout):
    for child in children:
        if child.poll() is None:
            child.terminate()
    deadline = time.monotonic() + timeout
    for child in children:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.kill()
    for child in children:
        child.wait()
    children.clear()


def log(message):
    print(datetime.datetime.now().astimezone().isoformat(timespec="seconds"), message, flush=True)


def write_status(directory, snapshot):
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".status-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write((json.dumps(snapshot) + "\n").encode("utf-8"))
            handle.close()
            os.replace(temporary, directory / "status.json")
        finally:
            temporary.unlink(missing_ok=True)


class Daemon:
    def __init__(self, args):
        self.args = args
        self.children = []
        self.activity = contextlib.ExitStack()
        self.workers_fd = None
        self.meter = CpuMeter()
        self.pid = os.getpid()
        self.apps = self.cpu = None
        self.high_samples = self.crashes = 0
        self.needs_cooldown = self.stopping = False
        self.quiet_since = None
        self.last_crash = float("-inf")
        self.retry_at = self.heartbeat_at = 0.0
        self.reported = None

    def release_workers(self):
        if self.workers_fd is not None:
            stop_workers(self.children, self.args.stop_timeout)
            self.activity.close()
            self.workers_fd = None

    def fast_blocker(self):
        if lock_held(self.args.lock_dir, "training"):
            return "training wrapper"
        if self.args.scan_proc_fd:
            pid = ppu_fd_holder({self.pid, *(child.pid for child in self.children)})
            if pid is not None:
                return f"PPU device held by PID {pid}"
        return None

    def blocker(self):
        self.apps = None
        try:
            reason = self.fast_blocker()
            if reason:
                return reason
            binary = resolve_ppu_smi(self.args.ppu_smi)
            if binary:
                self.apps = ppu_apps(binary, self.args.ppu_smi_timeout)
                if self.apps:
                    return "PPU compute apps"
                return self.fast_blocker()
            return "ppu-smi unavailable" if self.args.require_ppu_smi else None
        except (OSError, subprocess.SubprocessError, ValueError, csv.Error) as exc:
            return f"PPU telemetry failed: {exc}"

    def publish(self, state, reason, now, remaining=0.0):
        current = state, reason
        if current == self.reported and now < self.heartbeat_at:
            return
        if current != self.reported:
            log(f"{state}: {reason}")
        total, own, external = self.cpu or (None, None, None)
        write_status(self.args.lock_dir, dict(
            pid=self.pid, state=state, reason=reason, workers_target=self.args.workers,
            workers_alive=len(self.children), total_cpu_pct=total, own_cpu_pct=own,
            external_cpu_pct=external, ppu_apps=self.apps, cooldown_remaining_s=remaining,
            updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat()))
        self.reported = current
        self.heartbeat_at = now + self.args.heartbeat_seconds

    def reap_workers(self, now):
        live = []
        exited = False
        for child in self.children:
            code = child.poll()
            if code is None:
                live.append(child)
            else:
                log(f"WARNING: CPU worker {child.pid} exited unexpectedly with code {code}")
                exited = True
        self.children = live
        if exited:
            if now - self.last_crash >= max(10.0, 2 * self.args.poll_interval):
                self.crashes = 0
            self.last_crash = now
            self.crashes += 1
            if self.crashes >= 3:
                self.crashes = 0
                self.retry_at = now + max(30.0, self.args.cooldown_seconds)

    def pause(self, reason, now):
        self.needs_cooldown = True
        self.quiet_since = None
        self.high_samples = 0
        self.release_workers()
        self.publish("paused", reason, now)

    def launch_workers(self):
        if self.workers_fd is None:
            self.workers_fd = self.activity.enter_context(lock(self.args.lock_dir, "workers", NONBLOCK))
        for _ in range(self.args.workers - len(self.children)):
            if self.stopping or lock_held(self.args.lock_dir, "training"):
                return
            self.children.append(subprocess.Popen(
                [sys.executable, __file__, "_worker", str(self.pid)], pass_fds=(self.workers_fd,)))

    def step(self):
        reason = self.blocker()
        if reason:
            self.release_workers()
        try:
            self.cpu = self.meter.sample(self.children)
        except (OSError, ValueError) as exc:
            self.cpu = None
            reason = reason or f"CPU telemetry failed: {exc}"
        now = time.monotonic()
        self.reap_workers(now)
        if reason or now < self.retry_at:
            return self.pause(reason or "CPU workers repeatedly exited, backing off", now)
        external = self.cpu[2] if self.cpu is not None else None
        high = external is not None and external >= self.args.external_cpu_pause_pct
        if external is not None:
            self.high_samples = self.high_samples + 1 if high else 0
        if self.needs_cooldown:
            if not (external is not None and external <= self.args.external_cpu_resume_pct
                    and external < self.args.external_cpu_pause_pct):
                self.quiet_since = None
                return self.publish("paused", "waiting for quiet external CPU", now)
            if self.quiet_since is None:
                self.quiet_since = now
            remaining = self.args.cooldown_seconds - (now - self.quiet_since)
            if remaining > 0:
                return self.publish("cooling_down", "external CPU is quiet", now, remaining)
            self.high_samples = 0
        elif self.high_samples >= self.args.cpu_pause_samples:
            return self.pause("high external CPU load", now)
        elif self.workers_fd is None and (external is None or high):
            return self.publish("paused", "waiting for a startup CPU sample below the pause threshold", now)

        try:
            self.launch_workers()
        except BlockingIOError:
            return self.pause("workers lock is held", now)
        except OSError as exc:
            self.retry_at = now + max(30.0, self.args.cooldown_seconds)
            return self.pause(f"failed to start CPU worker: {exc}", now)
        if lock_held(self.args.lock_dir, "training"):
            return self.pause("training wrapper", now)
        if not self.stopping:
            self.needs_cooldown = False
            self.publish("active", "idle-priority CPU workers", now)


def serve(args):
    if sys.platform != "linux":
        raise RuntimeError("serve requires Linux /proc CPU telemetry")
    devices = any(PPU_NODE.fullmatch(node.name) for node in Path("/dev").glob("alixpu_ppu*"))
    if not devices and (args.require_ppu_devices or not resolve_ppu_smi(args.ppu_smi)):
        raise RuntimeError("Required PPU telemetry source or device nodes are unavailable")
    with lock(args.lock_dir, "daemon", NONBLOCK), contextlib.ExitStack() as cleanup:
        daemon = Daemon(args)
        wake_read, wake_write = os.pipe()
        cleanup.callback(os.close, wake_read)
        cleanup.callback(os.close, wake_write)
        os.set_blocking(wake_write, False)

        def stop(signum, frame):
            daemon.stopping = True
            with contextlib.suppress(BlockingIOError):
                os.write(wake_write, b"\0")

        for signum in (signal.SIGTERM, signal.SIGINT):
            previous_handler = signal.signal(signum, stop)
            cleanup.callback(signal.signal, signum, previous_handler)
        try:
            while not daemon.stopping:
                daemon.step()
                if not daemon.stopping:
                    select.select([wake_read], [], [], args.poll_interval)
        finally:
            daemon.release_workers()
            daemon.publish("stopped", "daemon shut down", time.monotonic())


def run(directory, argv):
    with lock(directory, "training", fcntl.LOCK_SH), lock(directory, "workers", fcntl.LOCK_SH):
        return subprocess.call(argv)


def status(directory, as_json):
    snapshot = json.loads((directory / "status.json").read_text())
    pid = snapshot["pid"]
    if type(pid) is not int or pid <= 0:
        raise ValueError("invalid daemon PID in status.json")
    try:
        with contextlib.suppress(PermissionError):
            os.kill(pid, 0)
        alive = lock_held(directory, "daemon")
    except ProcessLookupError:
        alive = False
    if as_json:
        return print(json.dumps(dict(snapshot, daemon_alive=alive)))
    print(f"{snapshot['state']} (daemon {'live' if alive else 'stale'}, PID {pid}): "
          f"{snapshot['reason']}, workers {snapshot['workers_alive']}/{snapshot['workers_target']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    daemon = commands.add_parser("serve")
    wrapper = commands.add_parser("run")
    report = commands.add_parser("status")
    for command in (daemon, wrapper, report):
        command.add_argument("--lock-dir", type=Path, default=LOCK_DIR)
    daemon.add_argument("--workers", type=int)
    for name, default in (("target-cpu-pct", 15.0), ("poll-interval", 2.0),
                          ("external-cpu-pause-pct", 12.0), ("external-cpu-resume-pct", 8.0),
                          ("cooldown-seconds", 60.0), ("heartbeat-seconds", 300.0),
                          ("stop-timeout", 3.0), ("ppu-smi-timeout", 3.0)):
        daemon.add_argument(f"--{name}", type=float, default=default)
    daemon.add_argument("--cpu-pause-samples", type=int, default=2)
    daemon.add_argument("--ppu-smi")
    daemon.add_argument("--no-require-ppu-smi", action="store_false", dest="require_ppu_smi")
    daemon.add_argument("--no-scan-proc-fd", action="store_false", dest="scan_proc_fd")
    daemon.add_argument("--require-ppu-devices", action="store_true")
    wrapper.add_argument("argv", nargs=argparse.REMAINDER)
    report.add_argument("--json", action="store_true")
    commands.add_parser("_worker").add_argument("parent", type=int)
    args = parser.parse_args(argv)
    if args.command == "_worker":
        return worker(args.parent)
    if args.command == "serve":
        if not (0 <= args.external_cpu_resume_pct <= args.external_cpu_pause_pct <= 100
                and args.cpu_pause_samples >= 1):
            parser.error("require 0 <= resume <= pause <= 100 and at least one pause sample")
        if not (math.isfinite(args.target_cpu_pct) and 0 < args.target_cpu_pct <= 100):
            parser.error("require 0 < --target-cpu-pct <= 100")
        for name in ("poll_interval", "heartbeat_seconds", "ppu_smi_timeout", "cooldown_seconds", "stop_timeout"):
            value = getattr(args, name)
            if not math.isfinite(value) or value < 0 or (value == 0 and name in (
                    "poll_interval", "heartbeat_seconds", "ppu_smi_timeout")):
                parser.error(f"invalid --{name.replace('_', '-')}")
        affinity = getattr(os, "sched_getaffinity", None)
        cores = len(affinity(0)) if affinity else os.cpu_count() or 1
        if args.workers is None:
            args.workers = min(cores, max(1, math.ceil(cores * args.target_cpu_pct / 100.0)))
        if not 1 <= args.workers <= cores:
            parser.error(f"--workers must be within 1..{cores}")
    try:
        prepare_lock_dir(args.lock_dir)
        if args.command == "serve":
            return serve(args)
        if args.command == "status":
            return status(args.lock_dir, args.json)
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not argv:
            parser.error("supply the foreground training command after run")
        return run(args.lock_dir, argv)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
