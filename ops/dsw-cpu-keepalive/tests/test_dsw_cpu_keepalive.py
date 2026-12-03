import argparse
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import dsw_cpu_keepalive as keep


def process(pid, code=None):
    child = Mock(spec=subprocess.Popen)
    child.pid = pid
    child.poll.return_value = code
    return child


class CpuMeterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.usage = {keep.resource.RUSAGE_SELF: (0.0, 0.0),
                      keep.resource.RUSAGE_CHILDREN: (0.0, 0.0)}

        def rusage(who):
            user, system = self.usage[who]
            return SimpleNamespace(ru_utime=user, ru_stime=system)

        usage_patch = patch.object(keep.resource, "getrusage", side_effect=rusage)
        usage_patch.start()
        self.addCleanup(usage_patch.stop)
        with patch.object(keep.os, "sysconf", return_value=100) as sysconf:
            self.meter = keep.CpuMeter(self.root, affinity=lambda pid: None)
        sysconf.assert_called_once_with("SC_CLK_TCK")

    def totals(self, total, busy):
        (self.root / "stat").write_text(f"cpu  {busy} 0 0 {total - busy} 0 0 0 0\ncpu0 0 0 0 0\n")

    def per_cpu(self, total, busy_by_cpu):
        busy = sum(busy_by_cpu)
        lines = [f"cpu {busy} 0 0 {len(busy_by_cpu) * total - busy}\n"]
        for cpu, busy in enumerate(busy_by_cpu):
            lines.append(f"cpu{cpu} {busy} 0 0 {total - busy}\n")
        (self.root / "stat").write_text("".join(lines))

    def child_stat(self, pid, user, system=0):
        folder = self.root / str(pid)
        folder.mkdir(exist_ok=True)
        path = folder / "stat"
        path.write_text(f"{pid} (cpu job ) (test)) S " + "0 " * 10 + f"{user} {system} 0\n")
        return path

    def test_proc_parsers(self):
        self.assertEqual(keep.cpu_ticks("cpu 5 1 3 20"), (29, 9))
        self.assertEqual(keep.cpu_ticks("cpu 5 1 3 20 7 1 1 1"), (39, 12))
        self.assertEqual(keep.cpu_ticks("cpu 10 0 0 90 0 0 0 0 10 0"), (100, 10))
        self.assertEqual(keep.cpu_ticks("cpu7 10 5 0 85 0 0 0 0 10 5"), (100, 15))
        self.assertEqual(keep.child_ticks(self.child_stat(42, 120, 17).read_text()), 137)

    def test_external_cpu_uses_only_the_four_allowed_cpus(self):
        allowed = {1, 3, 5, 7}
        with patch.object(keep.os, "sched_getaffinity", return_value=allowed, create=True) as affinity:
            meter = keep.CpuMeter(self.root)
            self.per_cpu(1000, [0] * 16)
            self.assertIsNone(meter.sample([]))
            self.per_cpu(1100, [100 if cpu in allowed else 0 for cpu in range(16)])
            self.assertAlmostEqual(meter.sample([])[2], 100.0)
            self.per_cpu(1200, [100] * 16)
            self.assertAlmostEqual(meter.sample([])[2], 0.0)
        self.assertEqual(affinity.call_count, 3)
        affinity.assert_called_with(0)

    def test_affinity_change_restarts_baseline(self):
        allowed = {0}
        meter = keep.CpuMeter(self.root, affinity=lambda pid: allowed)
        self.per_cpu(100, [0, 0])
        self.assertIsNone(meter.sample([]))
        self.per_cpu(200, [100, 0])
        self.assertEqual(meter.sample([])[2], 100.0)
        allowed.remove(0)
        allowed.add(1)
        self.per_cpu(300, [100, 150])
        self.assertIsNone(meter.sample([]))
        self.per_cpu(400, [100, 175])
        self.assertEqual(meter.sample([])[2], 25.0)

    def test_affinity_falls_back_only_when_per_cpu_counters_are_absent(self):
        meter = keep.CpuMeter(self.root, affinity=lambda pid: {7})
        (self.root / "stat").write_text("cpu 10 0 0 90\nintr 0\n")
        self.assertIsNone(meter.sample([]))
        (self.root / "stat").write_text("cpu 20 0 0 180\nintr 0\n")
        self.assertEqual(meter.sample([])[2], 10.0)
        self.totals(300, 30)
        with self.assertRaisesRegex(ValueError, "no counters for CPUs in the affinity mask"):
            meter.sample([])

    def test_fourteen_busy_workers_and_reaped_children_are_subtracted(self):
        children = [process(pid) for pid in range(1000, 1014)]
        self.totals(100_000, 10_000)
        for child in children:
            self.child_stat(child.pid, 0)
        self.assertIsNone(self.meter.sample(children))
        for child in children:
            self.child_stat(child.pid, 195, 5)
        self.usage[keep.resource.RUSAGE_SELF] = (0.03, 0.01)
        self.usage[keep.resource.RUSAGE_CHILDREN] = (0.07, 0.01)
        self.totals(117_600, 12_812)
        total, own, external = self.meter.sample(children)
        self.assertAlmostEqual(total, 100 * 2812 / 17600)
        self.assertAlmostEqual(own, total)
        self.assertEqual(external, 0.0)
        for child in children:
            self.child_stat(child.pid, 390, 10)
        self.totals(135_200, 17_900)
        self.assertAlmostEqual(self.meter.sample(children)[2], 13.0)

    def test_child_cpu_moves_to_rusage_without_an_external_spike(self):
        child = process(42)
        path = self.child_stat(child.pid, 190, 10)
        self.totals(10_000, 500)
        self.assertIsNone(self.meter.sample([child]))
        path.unlink()

        def poll():
            self.usage[keep.resource.RUSAGE_CHILDREN] = (2.3, 0.2)
            return 0

        child.poll.side_effect = [None, None]
        self.totals(10_500, 525)
        with self.assertRaisesRegex(OSError, "live worker 42"):
            self.meter.sample([child])
        child.poll.side_effect = poll
        # The preceding incomplete reading must not replace the complete baseline.
        self.totals(11_000, 550)
        self.assertEqual(self.meter.sample([child]), (5.0, 5.0, 0.0))
        self.totals(12_000, 550)
        self.assertEqual(self.meter.sample([]), (0.0, 0.0, 0.0))

    def test_decreasing_own_counters_are_clamped_and_zero_tick_sample_is_skipped(self):
        self.totals(100, 50)
        self.usage[keep.resource.RUSAGE_SELF] = (0.1, 0.0)
        self.assertIsNone(self.meter.sample([]))
        self.usage[keep.resource.RUSAGE_SELF] = (0.09, 0.0)
        self.assertIsNone(self.meter.sample([]))
        self.totals(200, 50)
        self.assertEqual(self.meter.sample([]), (0.0, 0.0, 0.0))
        self.assertEqual(self.meter.previous, (200, 50, 10.0))
        self.usage[keep.resource.RUSAGE_SELF] = (0.13, 0.0)
        self.totals(300, 52)
        self.assertEqual(self.meter.sample([]), (2.0, 2.0, 0.0))


class PpuTests(unittest.TestCase):
    def test_resolution_order_and_explicit_override(self):
        with patch.object(keep.shutil, "which", side_effect=[None, None, "/resolved/ppu-smi"]) as which:
            self.assertEqual(keep.resolve_ppu_smi(None), "/resolved/ppu-smi")
            self.assertEqual([call.args[0] for call in which.call_args_list], [
                "ppu-smi", "/usr/local/PPU_SDK/ppu-smi/bin/ppu-smi", "/usr/local/PPU_SDK/bin/ppu-smi"])
        with patch.object(keep.shutil, "which", return_value=None) as which:
            self.assertIsNone(keep.resolve_ppu_smi("/explicit/ppu-smi"))
            which.assert_called_once_with("/explicit/ppu-smi")

    def test_compute_apps_csv_and_query_arguments(self):
        result = SimpleNamespace(stdout='\nPPU-1, 141, "job, worker", 200\nPPU-2, 147, job, 0\n')
        with patch.object(keep.subprocess, "run", return_value=result) as run:
            self.assertEqual(keep.ppu_apps("/ppu-smi", 3.0), [141, 147])
            run.assert_called_once_with(
                ["/ppu-smi", "--query-compute-apps=ppu_uuid,pid,process_name,used_memory",
                 "--format=csv,noheader,nounits"], capture_output=True, text=True,
                encoding="utf-8", check=True, timeout=3.0)
            result.stdout = "\n \n"
            self.assertEqual(keep.ppu_apps("/ppu-smi", 3.0), [])
            for malformed in ("GPU,0,job,0", "GPU,3,job,N/A", 'GPU,4,"job,0', "GPU,4,job,0\nerror"):
                with self.subTest(malformed=malformed), self.assertRaises((ValueError, keep.csv.Error)):
                    result.stdout = malformed
                    keep.ppu_apps("/ppu-smi", 3.0)

    def test_proc_fd_scan_excludes_own_processes_and_skips_denied_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            links = {}
            for pid, target in ((100, "/dev/alixpu_ppu0"), (101, "/dev/alixpu_ppu1"),
                                (102, "/dev/alixpu_ppu2"), (103, "/dev/alixpu_ppu3extra"),
                                (104, "/dev/alixpu_ppu4"), (105, "/dev/alixpu_ppu5")):
                folder = root / str(pid) / "fd"
                folder.mkdir(parents=True)
                links[pid] = folder / "7"
                links[pid].symlink_to(target)
            readlink = os.readlink
            iterdir = Path.iterdir

            def read_fd(path):
                if path == links[102]:
                    raise PermissionError(path)
                if path == links[105]:
                    raise FileNotFoundError(path)
                return readlink(path)

            def list_fds(path):
                if path == links[104].parent:
                    raise PermissionError(path)
                return iterdir(path)

            with patch.object(keep.os, "readlink", side_effect=read_fd), patch.object(Path, "iterdir", list_fds):
                self.assertIsNone(keep.ppu_fd_holder({100, 101}, root))
                links[103].unlink()
                links[103].symlink_to("/dev/alixpu_ppu7")
                self.assertEqual(keep.ppu_fd_holder({100, 101}, root), 103)


class DaemonTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.args = argparse.Namespace(
            lock_dir=Path(directory.name), workers=2, poll_interval=2.0,
            external_cpu_pause_pct=12.0, external_cpu_resume_pct=8.0,
            cpu_pause_samples=2, cooldown_seconds=60.0, heartbeat_seconds=300.0,
            stop_timeout=3.0, scan_proc_fd=True, require_ppu_smi=True, ppu_smi=None,
            ppu_smi_timeout=3.0)
        self.daemon = keep.Daemon(self.args)
        self.addCleanup(self.daemon.release_workers)
        self.clock = self.mock(keep.time, "monotonic", return_value=100.0)
        self.scan = self.mock(keep, "ppu_fd_holder", return_value=None)
        self.resolve = self.mock(keep, "resolve_ppu_smi", return_value="/ppu-smi")
        self.query = self.mock(keep.subprocess, "run", return_value=SimpleNamespace(stdout=""))
        self.spawn = self.mock(keep.subprocess, "Popen", side_effect=self.new_worker)
        self.log = self.mock(keep, "log")
        self.sample = self.mock(self.daemon.meter, "sample")
        self.next_pid = 400

    def mock(self, target, attribute, **kwargs):
        patcher = patch.object(target, attribute, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def new_worker(self, *args, **kwargs):
        self.next_pid += 1
        child = Mock()
        child.pid = self.next_pid
        child.poll.return_value = None
        return child

    def step(self, external=0.0, elapsed=0.0):
        self.clock.return_value += elapsed
        self.sample.return_value = None if external is None else (16.0 + external, 16.0, external)
        self.daemon.step()
        return json.loads((self.args.lock_dir / "status.json").read_text())

    def test_cpu_debounce_hysteresis_and_continuous_cooldown(self):
        self.assertEqual(self.step(None)["state"], "paused")
        self.assertEqual(self.step(elapsed=2)["state"], "active")
        for external in (14, 0, 12):
            self.assertEqual(self.step(external, 2)["state"], "active")
        self.assertEqual(self.step(12, 2)["reason"], "high external CPU load")
        self.assertEqual(self.step(10, 60)["state"], "paused")
        first_quiet = self.step(8, 2)
        self.assertEqual(first_quiet["state"], "cooling_down")
        self.assertEqual(first_quiet["cooldown_remaining_s"], 60)
        self.assertEqual(self.step(10, 59)["state"], "paused")
        self.assertEqual(self.step(8, 2)["state"], "cooling_down")
        self.assertEqual(self.step(8, 59)["state"], "cooling_down")
        self.assertEqual(self.step(8, 1)["state"], "active")
        self.assertEqual(self.spawn.call_count, 4)

    def test_skipped_cpu_sample_preserves_high_sample_count(self):
        self.assertEqual(self.step()["state"], "active")
        self.assertEqual(self.step(24.0, 2)["state"], "active")
        self.assertEqual(self.step(None, 2)["state"], "active")
        self.assertEqual(self.daemon.high_samples, 1)
        snapshot = self.step(24.0, 2)
        self.assertEqual((snapshot["state"], snapshot["reason"]), ("paused", "high external CPU load"))

    def test_unreadable_live_worker_cpu_stat_pauses_daemon(self):
        self.assertEqual(self.step()["state"], "active")
        self.daemon.meter = keep.CpuMeter(self.args.lock_dir, affinity=lambda pid: None)
        children = self.daemon.children[:]
        self.daemon.step()
        snapshot = json.loads((self.args.lock_dir / "status.json").read_text())
        self.assertEqual(snapshot["state"], "paused")
        self.assertTrue(snapshot["reason"].startswith("CPU telemetry failed:"))
        self.assertIn(f"live worker {children[0].pid}", snapshot["reason"])
        self.assertEqual(snapshot["workers_alive"], 0)
        for child in children:
            child.terminate.assert_called_once()
        self.assertFalse(keep.lock_held(self.args.lock_dir, "workers"))

    def test_equal_pause_and_resume_threshold_stays_paused(self):
        self.args.external_cpu_resume_pct = 12.0
        self.args.cooldown_seconds = 0.0
        self.assertEqual(self.step()["state"], "active")
        self.assertEqual(self.step(12.0, 2)["state"], "active")
        self.assertEqual(self.step(12.0, 2)["state"], "paused")
        self.assertEqual(self.step(12.0, 2)["reason"], "waiting for quiet external CPU")
        self.assertEqual(self.step(11.9, 2)["state"], "active")

    def test_ppu_apps_and_fd_holder_pause_without_debounce(self):
        self.assertEqual(self.step()["state"], "active")
        self.query.return_value.stdout = "PPU-0,1200,compute,10\n"
        snapshot = self.step(elapsed=2)
        self.assertEqual(snapshot["state"], "paused")
        self.assertEqual(snapshot["reason"], "PPU compute apps")
        self.assertEqual(snapshot["ppu_apps"], [1200])
        self.assertEqual(snapshot["workers_alive"], 0)
        self.query.return_value.stdout = ""
        self.assertEqual(self.step(elapsed=2)["state"], "cooling_down")
        self.scan.return_value = 1201
        queries = self.query.call_count
        self.assertEqual(self.step(elapsed=61)["reason"], "PPU device held by PID 1201")
        self.assertEqual(self.query.call_count, queries)
        self.scan.return_value = None
        self.assertEqual(self.step()["cooldown_remaining_s"], 60)

    def test_unhealthy_ppu_telemetry_stops_workers_and_prevents_restart(self):
        for failure in (subprocess.TimeoutExpired("ppu-smi", 3),
                        subprocess.CalledProcessError(1, "ppu-smi"), None):
            with self.subTest(failure=failure):
                self.query.side_effect = None
                self.query.return_value.stdout = ""
                self.step(elapsed=2)
                self.assertEqual(self.step(elapsed=60)["state"], "active")
                self.query.side_effect = failure
                self.query.return_value.stdout = "invalid CSV"
                snapshot = self.step(elapsed=2)
                self.assertEqual(snapshot["state"], "paused")
                self.assertTrue(snapshot["reason"].startswith("PPU telemetry failed"))
                self.assertIsNone(snapshot["ppu_apps"])
                self.assertEqual(snapshot["workers_alive"], 0)
                self.assertEqual(self.step(elapsed=120)["state"], "paused")

    def test_missing_ppu_smi_requires_explicit_opt_out(self):
        self.resolve.return_value = None
        self.assertEqual(self.step()["reason"], "ppu-smi unavailable")
        self.spawn.assert_not_called()
        self.args.require_ppu_smi = False
        self.assertEqual(self.step(elapsed=2)["state"], "cooling_down")
        self.assertEqual(self.step(elapsed=60)["state"], "active")
        self.resolve.return_value = "/ppu-smi"
        self.query.side_effect = subprocess.CalledProcessError(1, "ppu-smi")
        self.assertEqual(self.step()["state"], "paused")

    def test_training_arriving_during_ppu_query_prevents_worker_launch(self):
        with contextlib.ExitStack() as wrapper:
            def request_training(*args, **kwargs):
                wrapper.enter_context(keep.lock(self.args.lock_dir, "training", fcntl.LOCK_SH))
                return SimpleNamespace(stdout="")

            self.query.side_effect = request_training
            self.assertEqual(self.step()["reason"], "training wrapper")
        self.spawn.assert_not_called()

    def test_training_stops_running_workers_before_the_next_ppu_query(self):
        self.assertEqual(self.step()["state"], "active")
        workers = list(self.daemon.children)
        self.query.reset_mock()
        with keep.lock(self.args.lock_dir, "training", fcntl.LOCK_SH):
            self.assertEqual(self.step(elapsed=2)["reason"], "training wrapper")
            self.query.assert_not_called()
            self.assertFalse(keep.lock_held(self.args.lock_dir, "workers"))
            for worker in workers:
                worker.terminate.assert_called_once()
                worker.wait.assert_called_with()
        self.assertEqual(self.step(elapsed=2)["state"], "cooling_down")

    def test_unexpected_exit_is_replaced_and_repeated_exits_back_off(self):
        self.assertEqual(self.step()["state"], "active")
        first, survivor = self.daemon.children
        for count in range(2):
            self.daemon.children[0 if count == 0 else 1].poll.return_value = 7
            self.assertEqual(self.step(elapsed=2)["state"], "active")
            self.assertIs(self.daemon.children[0], survivor)
            self.assertEqual(len(self.daemon.children), 2)
        self.assertNotIn(first, self.daemon.children)
        self.daemon.children[1].poll.return_value = 7
        self.assertEqual(self.step(elapsed=2)["reason"], "CPU workers repeatedly exited, backing off")
        self.assertEqual(self.spawn.call_count, 4)
        self.assertEqual(self.step(elapsed=59)["state"], "paused")
        self.assertEqual(self.step(elapsed=1)["state"], "cooling_down")
        self.assertEqual(self.step(elapsed=60)["state"], "active")
        self.assertEqual(self.spawn.call_count, 6)

    def test_partial_spawn_failure_reaps_started_workers_and_unlocks(self):
        child = self.new_worker()
        self.spawn.side_effect = [child, OSError("cannot spawn")]
        self.assertTrue(self.step()["reason"].startswith("failed to start CPU worker"))
        child.terminate.assert_called_once()
        child.wait.assert_called_with()
        self.assertFalse(keep.lock_held(self.args.lock_dir, "workers"))

    def test_heartbeat_refreshes_metrics_and_shutdown_publishes_stopped(self):
        initial = self.step()
        self.assertEqual(initial["workers_alive"], 2)
        self.assertEqual(self.step(5, 299), initial)
        self.assertEqual(self.step(5, 1)["external_cpu_pct"], 5)
        self.daemon.release_workers()
        self.daemon.publish("stopped", "daemon shut down", self.clock.return_value)
        snapshot = json.loads((self.args.lock_dir / "status.json").read_text())
        self.assertEqual((snapshot["state"], snapshot["workers_alive"]), ("stopped", 0))
        self.assertEqual(list(self.args.lock_dir.glob(".status-*")), [])


class LifecycleTests(unittest.TestCase):
    def test_terminate_all_escalate_and_wait_before_return(self):
        first, second, exited = process(1), process(2), process(3, 0)
        calls = Mock()
        for index, child in enumerate((first, second, exited)):
            for method in ("terminate", "wait", "kill"):
                calls.attach_mock(getattr(child, method), f"{method}_{index}")
        first.wait.side_effect = [subprocess.TimeoutExpired("worker", 3), -signal.SIGKILL]
        children = [first, second, exited]
        with patch.object(keep.time, "monotonic", side_effect=[10, 10, 13, 13]):
            keep.stop_workers(children, 3)
        self.assertEqual([call[0] for call in calls.mock_calls], [
            "terminate_0", "terminate_1", "wait_0", "kill_0", "wait_1", "wait_2",
            "wait_0", "wait_1", "wait_2"])
        self.assertEqual(second.wait.call_args_list[0].kwargs["timeout"], 0)
        self.assertEqual(children, [])

    def test_worker_sets_parent_death_signal_and_scheduler_then_stops_on_signal(self):
        handlers = {}
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(keep.sys, "platform", "linux"))
            cdll = stack.enter_context(patch.object(keep.ctypes, "CDLL"))
            stack.enter_context(patch.object(keep.signal, "signal", side_effect=handlers.__setitem__))
            stack.enter_context(patch.object(keep.os, "getppid", return_value=11))
            stack.enter_context(patch.object(keep.os, "SCHED_IDLE", 5, create=True))
            stack.enter_context(patch.object(keep.os, "sched_param", lambda value: value, create=True))
            scheduler = stack.enter_context(patch.object(keep.os, "sched_setscheduler", create=True))
            compute = stack.enter_context(patch.object(
                keep.hashlib, "pbkdf2_hmac", side_effect=lambda *args: handlers[signal.SIGTERM](None, None)))
            keep.worker(11)
        cdll.return_value.prctl.assert_called_once_with(1, signal.SIGTERM, 0, 0, 0)
        scheduler.assert_called_once_with(0, 5, 0)
        compute.assert_called_once_with("sha256", b"dsw", b"cpu", 50000)
        self.assertIn(signal.SIGINT, handlers)

    def test_worker_falls_back_to_nice_and_does_no_work_after_reparenting(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(keep.sys, "platform", "darwin"))
            stack.enter_context(patch.object(keep.signal, "signal"))
            stack.enter_context(patch.object(keep.os, "getppid", return_value=1))
            stack.enter_context(patch.object(
                keep.os, "sched_setscheduler", side_effect=PermissionError, create=True))
            stack.enter_context(patch.object(keep.os, "SCHED_IDLE", 5, create=True))
            stack.enter_context(patch.object(keep.os, "sched_param", lambda value: value, create=True))
            nice = stack.enter_context(patch.object(keep.os, "nice"))
            compute = stack.enter_context(patch.object(keep.hashlib, "pbkdf2_hmac"))
            stderr = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            keep.worker(11)
        nice.assert_called_once_with(19)
        compute.assert_not_called()
        self.assertIn("SCHED_IDLE unavailable", stderr.getvalue())


class CliTests(unittest.TestCase):
    def test_serve_default_worker_count_and_validation(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
                keep.os, "sched_getaffinity", return_value=range(88), create=True), patch.object(
                keep, "serve") as serve, contextlib.redirect_stderr(io.StringIO()):
            prefix = ["serve", "--lock-dir", directory]
            keep.main(prefix)
            self.assertEqual(serve.call_args.args[0].workers, 14)
            keep.main(prefix + ["--workers", "2", "--target-cpu-pct", "99"])
            self.assertEqual(serve.call_args.args[0].workers, 2)
            for flags in (["--workers", "89"], ["--external-cpu-resume-pct", "13"],
                          ["--target-cpu-pct", "0"], ["--target-cpu-pct", "nan"],
                          ["--target-cpu-pct", "inf"], ["--target-cpu-pct", "101"],
                          ["--cpu-pause-samples", "0"], ["--poll-interval", "nan"],
                          ["--ppu-smi-timeout", "0"], ["--stop-timeout", "-1"]):
                with self.subTest(flags=flags), self.assertRaises(SystemExit) as exc:
                    keep.main(prefix + flags)
                self.assertEqual(exc.exception.code, 2)
            self.assertEqual(serve.call_count, 2)

    def test_startup_accepts_either_source_unless_devices_required(self):
        args = argparse.Namespace(lock_dir=Path("/unused"), require_ppu_devices=False, ppu_smi=None)
        with patch.object(keep.sys, "platform", "linux"), patch.object(
                Path, "glob", return_value=[]) as glob, patch.object(
                keep, "resolve_ppu_smi") as resolve, patch.object(
                keep, "lock", return_value=contextlib.nullcontext()), patch.object(
                keep.signal, "signal"), patch.object(keep, "Daemon") as daemon:
            daemon.return_value.stopping = True
            resolve.return_value = "/ppu-smi"
            keep.serve(args)
            args.require_ppu_devices = True
            with self.assertRaises(RuntimeError):
                keep.serve(args)
            args.require_ppu_devices = False
            resolve.return_value = None
            with self.assertRaises(RuntimeError):
                keep.serve(args)
            glob.return_value = [Path("/dev/alixpu_ppu0")]
            keep.serve(args)

    def test_serve_signals_interrupt_long_poll_and_release_locks(self):
        script = """
import select
import sys
import time
import dsw_cpu_keepalive as keep

sys.platform = "linux"
keep.resolve_ppu_smi = lambda override: "/unused"
keep.Daemon.blocker = lambda self: None
keep.CpuMeter.sample = lambda self, children: (0.0, 0.0, 0.0)
keep.log = lambda message: None

def announce_wait(wait):
    def waiting(*args):
        print("waiting", flush=True)
        return wait(*args)
    return waiting

select.select = announce_wait(select.select)
time.sleep = announce_wait(time.sleep)
raise SystemExit(keep.main(sys.argv[1:]))
"""
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                command = [sys.executable, "-c", script, "serve", "--lock-dir", directory,
                           "--workers", "1", "--poll-interval", "30", "--stop-timeout", "0.5"]
                with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as daemon:
                    try:
                        self.assertTrue(select.select([daemon.stdout], [], [], 5)[0], "serve did not enter its wait")
                        self.assertEqual(daemon.stdout.readline().strip(), "waiting")
                        self.assertTrue(keep.lock_held(path, "daemon"))
                        self.assertTrue(keep.lock_held(path, "workers"))
                        time.sleep(0.05)
                        start = time.monotonic()
                        daemon.send_signal(signum)
                        _, stderr = daemon.communicate(timeout=2.0)
                        self.assertLess(time.monotonic() - start, 3.0)
                        self.assertEqual(daemon.returncode, 0, stderr)
                    finally:
                        if daemon.poll() is None:
                            daemon.kill()
                            daemon.communicate(timeout=2.0)
                snapshot = json.loads((path / "status.json").read_text())
                self.assertEqual((snapshot["state"], snapshot["workers_alive"]), ("stopped", 0))
                self.assertFalse(keep.lock_held(path, "workers"))
                self.assertFalse(keep.lock_held(path, "daemon"))

    def test_run_waits_for_workers_and_propagates_foreground_exit_code(self):
        script = str(Path(keep.__file__).resolve())
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as owner:
            path = Path(directory)
            fd = owner.enter_context(keep.lock(path, "workers", keep.NONBLOCK))
            # This child stands in for a worker holding its inherited descriptor.
            with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE, pass_fds=(fd,)) as worker:
                with subprocess.Popen(
                    [sys.executable, script, "run", "--lock-dir", directory, "--",
                     sys.executable, "-c", 'print("started"); raise SystemExit(7)'],
                    stdout=subprocess.PIPE, text=True,
                ) as wrapper:
                    try:
                        deadline = time.monotonic() + 5
                        while not keep.lock_held(path, "training"):
                            self.assertLess(time.monotonic(), deadline)
                            time.sleep(0.01)
                        self.assertIsNone(wrapper.poll())
                        owner.close()
                        self.assertTrue(keep.lock_held(path, "workers"))
                        with self.assertRaises(subprocess.TimeoutExpired):
                            wrapper.wait(timeout=0.05)
                        worker.communicate(timeout=5)
                        stdout, _ = wrapper.communicate(timeout=5)
                        self.assertEqual(stdout.strip(), "started")
                        self.assertEqual(wrapper.returncode, 7)
                        self.assertFalse(keep.lock_held(path, "training"))
                    finally:
                        if wrapper.poll() is None:
                            wrapper.kill()
                        if worker.poll() is None:
                            worker.kill()

    def test_status_checks_pid_and_lock_without_changing_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            snapshot = dict(pid=os.getpid(), state="active", reason="workers started",
                            workers_alive=2, workers_target=2)
            keep.write_status(path, snapshot)

            def output(*flags):
                with contextlib.redirect_stdout(io.StringIO()) as stdout:
                    keep.status(path, "--json" in flags)
                return stdout.getvalue()

            with keep.lock(path, "daemon", keep.NONBLOCK):
                self.assertIn("daemon live", output())
                self.assertTrue(json.loads(output("--json"))["daemon_alive"])
                with patch.object(keep.os, "kill", side_effect=ProcessLookupError):
                    self.assertFalse(json.loads(output("--json"))["daemon_alive"])
            self.assertIn("daemon stale", output())
            self.assertFalse(json.loads(output("--json"))["daemon_alive"])
            self.assertEqual(json.loads((path / "status.json").read_text()), snapshot)


if __name__ == "__main__":
    unittest.main()
