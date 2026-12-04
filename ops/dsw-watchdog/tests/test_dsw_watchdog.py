import base64
import builtins
import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import dsw_watchdog as dsw


INSTANCE = dsw.Instance("dsw-test", "test Hangzhou")
QUOTA_ID = "quota-test-parent"
SCRIPT = Path(dsw.__file__).resolve()


class ApiError(Exception):
    def __init__(self, status_code, message="private SDK error", code=""):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


def run_cli(*args, client=None):
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = dsw.main(args, client=client)
    return code, stdout.getvalue(), stderr.getvalue()


class FakeClient:
    def __init__(self):
        self.instance = {
            "Status": "Stopped", "OversoldType": dsw.OVERSOLD,
            "RequestedResource": {"GPU": 8},
        }
        self.jobs = []
        self.calls = []
        self.get_error = None
        self.update_error = None
        self.queue_error = None

    def get_instance(self, instance_id):
        self.calls.append(("get", instance_id))
        if self.get_error:
            raise self.get_error
        return self.instance

    def list_quota_workloads(self, quota_id, *, status):
        self.calls.append(("list", quota_id, status))
        if self.queue_error:
            raise self.queue_error
        return self.jobs

    def update_instance(self, instance_id, oversold_type, start_instance):
        self.calls.append(("update", instance_id, oversold_type, start_instance))
        if self.update_error:
            raise self.update_error

    def start_instance(self, instance_id):
        self.calls.append(("start", instance_id))

    @property
    def mutations(self):
        return [call for call in self.calls if call[0] in ("update", "start")]


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1_800_000_000
        self.config = dsw.Config((INSTANCE,), parent_quota_id=QUOTA_ID, state_dir=self.root)
        self.client = FakeClient()
        self.watchdog = self.make_watchdog()

    def make_watchdog(self, **settings):
        return dsw.Watchdog(replace(self.config, **settings), self.client, clock=lambda: self.now)

    def tick(self, **kwargs):
        return self.watchdog.tick(**kwargs)["instances"][0]

    def events(self):
        return [json.loads(line) for line in (self.root / "events.jsonl").read_text().splitlines()]

    def entry(self):
        return dsw.read_json(self.root / "state.json")["instances"][INSTANCE.id]

    def cli(self, *args, env_config=False, client=True):
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "state_dir": str(self.root),
            "parent_quota_id": QUOTA_ID,
            "instances": [{"id": INSTANCE.id, "label": INSTANCE.label}],
        }))
        argv = args if env_config else (*args, "--config", str(config))
        stdout, stderr = io.StringIO(), io.StringIO()
        environ = {"DSW_WATCHDOG_CONFIG": str(config)} if env_config else {}
        with patch.dict(os.environ, environ), redirect_stdout(stdout), redirect_stderr(stderr):
            code = dsw.main(argv, client=self.client if client else None)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_discover_reads_stopped_instance_without_creating_state_directory(self):
        config_path = self.root / "config.json"
        state_dir = self.root / "unused-state"
        config_path.write_text(json.dumps({
            "state_dir": str(state_dir),
            "instances": [{"id": INSTANCE.id, "label": INSTANCE.label}],
        }))
        self.client.queue_error = ApiError(403)
        self.client.instance["UserVpc"] = {"Ip": "10.12.0.9"}
        code, output, errors = run_cli("discover", "--config", str(config_path), "--json",
                                       client=self.client)
        self.assertEqual((code, errors), (0, ""))
        result = json.loads(output)
        host = result["hosts"][INSTANCE.label]
        self.assertEqual((host["status"], host["ip"]), ("Stopped", "10.12.0.9"))
        self.assertTrue(host["ssh_observation"]["live"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.client.calls, [("get", INSTANCE.id)])
        self.assertFalse(state_dir.exists())

    def test_discover_publish_uses_cycle_lock_and_marks_failed_reads(self):
        failed = dsw.Instance("dsw-unavailable", "Unavailable", enabled=False)
        watchdog = self.make_watchdog(instances=(INSTANCE, failed))
        endpoint_file = watchdog.store.endpoints_path
        endpoint_file.write_text("{}")
        previous_inode = endpoint_file.stat().st_ino

        def read_instance(instance_id):
            with self.assertRaises(dsw.LockBusy):
                with dsw.locked(watchdog.store.cycle_lock, blocking=False):
                    self.fail("Discovery must hold the cycle lock")
            if instance_id == failed.id:
                raise ApiError(403, "private provider response")
            return {"Status": "Running", "UserVpc": {"Ip": "10.12.0.9"}}

        with patch.object(self.client, "get_instance", side_effect=read_instance) as get:
            result = watchdog.discover(publish_endpoints=True)
        self.assertEqual([call.args for call in get.call_args_list], [(INSTANCE.id,), (failed.id,)])
        errors = result.pop("errors")
        self.assertEqual([item["instance_id"] for item in errors], [failed.id])
        self.assertNotIn("private provider response", str(errors))
        self.assertEqual(json.loads(endpoint_file.read_text()), result)
        self.assertNotEqual(endpoint_file.stat().st_ino, previous_inode)
        self.assertEqual(set(result), {"schema_version", "updated_at", "hosts"})
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["hosts"][INSTANCE.label], {
            "instance_id": INSTANCE.id, "label": INSTANCE.label, "user": "root",
            "ip": "10.12.0.9", "port": 22, "status": "Running", "oversold_type": None,
            "updated_at": dsw.utc(self.now), "ssh_observation": {
                "live": True, "status": "Running", "ip": "10.12.0.9",
                "observed_at": dsw.utc(self.now),
            },
        })
        self.assertEqual(result["hosts"][failed.label]["ssh_observation"], {
            "live": False, "status": None, "ip": None, "observed_at": None,
        })
        self.assertEqual(self.client.calls, [])
        self.assertFalse(watchdog.store.state_path.exists())
        self.assertFalse(watchdog.store.status_path.exists())
        self.assertFalse(watchdog.store.event_path.exists())

    def test_discover_cli_publishes_even_when_a_read_fails_and_exits_nonzero(self):
        self.client.get_error = ApiError(403)
        code, output, errors = self.cli("discover", "--publish-endpoints", "--json")
        self.assertEqual((code, errors), (1, ""))
        result = json.loads(output)
        self.assertEqual(len(result.pop("errors")), 1)
        self.assertEqual(result, json.loads((self.root / "endpoints.json").read_text()))
        self.assertFalse(result["hosts"][INSTANCE.label]["ssh_observation"]["live"])
        self.assertEqual(self.client.calls, [("get", INSTANCE.id)])

    def test_smart_for_both_terminal_states_and_queue_sizes(self):
        for status in ("Stopped", "Failed"):
            for jobs, oversold, action in (
                ([], dsw.GUARANTEED, "restart_guaranteed"),
                ([{"WorkloadId": "dlc-1", "WorkloadName": "train"}], dsw.OVERSOLD,
                 "restart_oversold"),
            ):
                with self.subTest(status=status, oversold=oversold):
                    self.now += self.config.restart_cooldown_s
                    self.client.instance["Status"] = status
                    self.client.jobs = jobs
                    state = self.watchdog.tick()
                    item = state["instances"][0]
                    self.assertEqual(item["last_action"], action)
                    self.assertEqual(item["requested_resource"], {"GPU": 8})
                    self.assertEqual(state["parent_quota"]["enqueued_count"], len(jobs))
                    self.assertEqual(self.client.mutations[-1],
                                     ("update", INSTANCE.id, oversold, True))
        self.assertEqual(self.entry()["restart_count"], 4)
        self.assertIn(("list", QUOTA_ID, "Enqueued"), self.client.calls)

    def test_guaranteed_only_waits_then_starts(self):
        self.watchdog = self.make_watchdog(instances=(replace(INSTANCE, mode="guaranteed_only"),))
        self.client.jobs = [{"Id": "job"}]
        self.assertEqual(self.tick()["last_action"], "waiting_parent_queue_clear")
        self.assertEqual(self.client.mutations, [])
        self.client.jobs = []
        self.assertEqual(self.tick()["last_action"], "restart_guaranteed")
        self.assertEqual(self.client.mutations, [("update", INSTANCE.id, dsw.GUARANTEED, True)])

    def test_restart_as_is_ignores_unavailable_queue(self):
        self.watchdog = self.make_watchdog(instances=(replace(INSTANCE, mode="restart_as_is"),))
        self.client.queue_error = TimeoutError()
        status = self.watchdog.tick()
        self.assertIsNone(status["parent_quota"]["enqueued_count"])
        self.assertEqual(status["instances"][0]["last_action"], "restart_as_is")
        self.assertEqual(self.client.mutations, [("start", INSTANCE.id)])

    def test_failed_queue_read_blocks_smart_and_guaranteed_only(self):
        for mode in ("smart", "guaranteed_only"):
            with self.subTest(mode=mode):
                self.watchdog = self.make_watchdog(instances=(replace(INSTANCE, mode=mode),))
                self.client.queue_error = TimeoutError()
                self.assertEqual(self.tick()["last_action"], "error")
                self.assertEqual(self.client.mutations, [])

    def test_missing_parent_quota_blocks_queue_dependent_restart(self):
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps({
            "state_dir": str(self.root),
            "instances": [{"id": INSTANCE.id, "label": INSTANCE.label}],
        }))
        config = dsw.Config.load(config_path)
        watchdog = dsw.Watchdog(config, self.client, clock=lambda: self.now)
        status = watchdog.tick()
        self.assertIsNone(status["parent_quota"]["enqueued_count"])
        self.assertIn("set parent_quota_id", status["instances"][0]["last_error"])
        self.assertEqual(self.client.calls, [("get", INSTANCE.id)])

    def test_all_active_transitional_and_unknown_statuses_are_read_only(self):
        for status in ("Running", "Starting", "Queuing", "Stopping", "Creating",
                       "Saving", "Deleting", "Initializing", "FutureState"):
            with self.subTest(status=status):
                self.client.instance["Status"] = status
                self.assertEqual(self.tick()["last_action"], "observe")
        self.assertEqual(self.client.mutations, [])

    def test_guaranteed_window_is_an_edge_across_ticks_and_process_restarts(self):
        self.client.instance["Status"] = "Running"
        self.client.jobs = [{"Id": "job"}]
        self.assertFalse(self.tick()["guaranteed_window_open"])
        self.client.jobs = []
        self.assertTrue(self.tick()["guaranteed_window_open"])
        self.watchdog = self.make_watchdog()
        self.assertTrue(self.tick()["guaranteed_window_open"])
        self.client.queue_error = TimeoutError()
        self.assertFalse(self.tick()["guaranteed_window_open"])
        self.client.queue_error = None
        self.assertTrue(self.tick()["guaranteed_window_open"])
        self.assertEqual(sum(item["event"] == "guaranteed_window_opened"
                             for item in self.events()), 1)
        self.client.jobs = [{"Id": "job"}]
        self.assertFalse(self.tick()["guaranteed_window_open"])
        self.client.jobs = []
        self.assertTrue(self.tick()["guaranteed_window_open"])
        self.assertEqual(sum(item["event"] == "guaranteed_window_opened"
                             for item in self.events()), 2)
        self.assertEqual(self.client.mutations, [])

    def test_window_event_is_recovered_after_append_before_state_commit(self):
        self.client.instance["Status"] = "Running"
        store = self.watchdog.store
        save = store.save

        def interrupt_after_event(state):
            if "pending_window_event" not in state:
                raise OSError("simulated termination")
            save(state)

        with patch.object(store, "save", side_effect=interrupt_after_event):
            with self.assertRaises(OSError):
                self.tick()
        self.watchdog = self.make_watchdog()
        self.assertTrue(self.tick()["guaranteed_window_open"])
        self.assertEqual(sum(item["event"] == "guaranteed_window_opened"
                             for item in self.events()), 1)

    def test_pause_resume_by_label_and_id_and_status_without_sdk(self):
        self.assertEqual(self.cli("pause", INSTANCE.label, client=False)[0], 0)
        self.assertTrue((self.root / f"pause.{INSTANCE.id}").exists())
        self.assertEqual(self.tick()["last_action"], "paused")
        self.assertEqual(self.client.mutations, [])
        self.assertEqual(self.cli("resume", INSTANCE.id, client=False)[0], 0)
        code, stdout, _ = self.cli("status", "--json", client=False)
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(stdout)["instances"][0]["paused"])
        self.assertEqual(self.tick()["last_action"], "restart_guaranteed")
        self.assertIn("paused", [item["event"] for item in self.events()])

    def test_disabled_instance_is_observed_without_restarting(self):
        self.watchdog = self.make_watchdog(instances=(replace(INSTANCE, enabled=False),))
        self.assertEqual(self.tick()["last_action"], "disabled")
        self.assertEqual(self.client.mutations, [])

    def test_cooldown_survives_new_watchdog_and_expires_on_boundary(self):
        self.assertEqual(self.tick()["restart_count"], 1)
        self.now += self.config.restart_cooldown_s - 1
        self.watchdog = self.make_watchdog()
        self.assertEqual(self.tick()["last_action"], "cooldown")
        self.assertEqual(len(self.client.mutations), 1)
        self.now += 1
        self.assertEqual(self.tick()["restart_count"], 2)
        self.assertEqual(len(self.client.mutations), 2)

    def test_crash_after_submitting_a_restart_retains_its_reservation(self):
        def interrupted(*args):
            raise KeyboardInterrupt

        with patch.object(self.client, "update_instance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.tick()
        self.watchdog = self.make_watchdog()
        item = self.tick()
        self.assertEqual(item["last_action"], "cooldown")
        self.assertEqual(item["last_restart_at"], dsw.utc(self.now))
        self.assertEqual(item["restart_count"], 0)

    def test_circuit_breaker_is_per_instance_and_survives_new_watchdog(self):
        second = dsw.Instance("dsw-second", "second")
        self.config = replace(self.config, instances=(INSTANCE, second),
                              max_consecutive_errors=2, error_backoff_s=60)
        self.watchdog = self.make_watchdog()

        def get(instance_id):
            if instance_id == INSTANCE.id:
                raise TimeoutError()
            return {"Status": "Running"}

        with patch.object(self.client, "get_instance", side_effect=get) as read:
            self.assertEqual(self.tick()["consecutive_errors"], 1)
            self.assertEqual(self.tick()["consecutive_errors"], 2)
            self.watchdog = self.make_watchdog()
            self.now += 59
            self.assertEqual(self.tick()["last_action"], "circuit_breaker_backoff")
            self.assertEqual(read.call_count, 5)
            self.now += 1
            read.side_effect = None
            read.return_value = {"Status": "Queuing"}
            item = self.tick()
            self.assertEqual(item["consecutive_errors"], 0)
            self.assertIsNone(item["last_error"])
        self.assertEqual(sum(item["event"] == "circuit_breaker_opened"
                             for item in self.events()), 1)

    def test_dry_run_cli_makes_no_mutations_or_restart_reservation(self):
        code, stdout, stderr = self.cli("once", "--dry-run", "--json", env_config=True)
        self.assertEqual((code, stderr), (0, ""))
        item = json.loads(stdout)["instances"][0]
        self.assertEqual(item["last_action"], "dry_run_restart_guaranteed")
        self.assertEqual(self.client.mutations, [])
        self.assertIsNone(item["last_restart_at"])
        self.assertNotIn("last_restart_ts", self.entry())
        self.assertEqual(self.tick()["restart_count"], 1)

    def test_dry_run_records_each_window_transition_once(self):
        self.client.instance["Status"] = "Running"
        for dry_run in (True, True, False):
            self.assertTrue(self.tick(dry_run=dry_run)["guaranteed_window_open"])
        self.assertEqual(sum(item["event"] == "guaranteed_window_opened"
                             for item in self.events()), 1)
        self.assertEqual(self.client.mutations, [])

    def test_smart_falls_back_only_on_explicit_guaranteed_change_rejection(self):
        self.client.update_error = ValueError("OversoldType cannot be changed for this instance")
        item = self.tick()
        self.assertEqual(item["last_action"], "restart_fallback_as_is")
        self.assertEqual(item["restart_count"], 1)
        self.assertEqual(self.client.mutations, [
            ("update", INSTANCE.id, dsw.GUARANTEED, True), ("start", INSTANCE.id),
        ])
        self.assertIn("warning", [event.get("level") for event in self.events()])

    def test_other_modes_and_oversold_start_do_not_fall_back(self):
        self.client.update_error = ValueError("oversold_type is unsupported")
        for mode, jobs in (("smart", [{"Id": "job"}]), ("guaranteed_only", [])):
            self.watchdog = self.make_watchdog(instances=(replace(INSTANCE, mode=mode),))
            self.client.jobs = jobs
            self.assertEqual(self.tick()["last_action"], "error")
            self.now += self.config.restart_cooldown_s
        self.assertEqual([call[0] for call in self.client.mutations], ["update", "update"])

    def test_ambiguous_update_timeout_never_falls_back_and_has_cooldown(self):
        self.client.update_error = TimeoutError("oversold_type is unsupported")
        self.assertEqual(self.tick()["last_action"], "error")
        self.assertEqual(self.tick()["last_action"], "cooldown")
        self.assertEqual([call[0] for call in self.client.mutations], ["update"])

    def test_restart_errors_accumulate_across_cooldown_polls(self):
        self.watchdog = self.make_watchdog(max_consecutive_errors=2, error_backoff_s=600)
        self.client.update_error = TimeoutError()
        self.assertEqual(self.tick()["consecutive_errors"], 1)
        self.now += 90
        self.assertEqual(self.tick()["last_action"], "cooldown")
        self.assertEqual(self.entry()["consecutive_errors"], 1)
        self.now += self.config.restart_cooldown_s - 90
        self.assertEqual(self.tick()["consecutive_errors"], 2)
        self.now += self.config.restart_cooldown_s
        self.assertEqual(self.tick()["last_action"], "circuit_breaker_backoff")
        self.client.update_error = None
        self.now += 600 - self.config.restart_cooldown_s
        self.assertEqual(self.tick()["consecutive_errors"], 0)
        self.assertEqual(self.entry()["restart_count"], 1)

    def test_singleton_rejects_duplicate_and_status_checks_pid_and_lock(self):
        store = self.watchdog.store
        self.client.instance["Status"] = "Running"
        self.tick()
        dsw.atomic_json(store.pid_path, {"pid": os.getpid(), "started_at": dsw.utc(self.now)})
        with dsw.locked(store.daemon_lock):
            with self.assertRaises(dsw.LockBusy):
                self.watchdog.daemon()
            code, stdout, stderr = self.cli("status", "--json", client=False)
            self.assertEqual((code, stderr), (0, ""))
            self.assertTrue(json.loads(stdout)["daemon_alive"])
        self.assertFalse(json.loads(self.cli("status", "--json", client=False)[1])["daemon_alive"])

    def test_daemon_handles_sigterm_and_sigint_and_cleans_pid(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.watchdog = self.make_watchdog()
                store = self.watchdog.store
                previous = signal.getsignal(signum)

                def stop_during_read(_instance_id):
                    self.assertEqual(dsw.read_json(store.pid_path)["pid"], os.getpid())
                    os.kill(os.getpid(), signum)
                    return self.client.instance

                with patch.object(self.client, "get_instance", side_effect=stop_during_read):
                    self.watchdog.daemon()
                self.assertFalse(store.pid_path.exists())
                self.assertIsNone(store.active_pid())
                self.assertEqual(signal.getsignal(signum), previous)
                self.assertEqual(self.client.mutations, [])

    def test_switch_guaranteed_requires_safe_state_and_force_only_bypasses_queue(self):
        self.client.jobs = [{"Id": "queued-job"}]
        self.client.instance["Status"] = "Running"
        self.assertEqual(self.cli("switch-guaranteed", INSTANCE.id, "--force")[0], 1)
        self.client.instance["Status"] = "Failed"
        self.assertEqual(self.cli("switch-guaranteed", INSTANCE.label)[0], 1)
        self.assertEqual(self.client.mutations, [])
        self.assertEqual(self.cli("switch-guaranteed", INSTANCE.id, "--force")[0], 0)
        self.assertEqual(self.client.mutations, [("update", INSTANCE.id, dsw.GUARANTEED, True)])
        self.assertEqual(self.cli("switch-guaranteed", INSTANCE.id, "--force")[0], 1)
        self.assertEqual(len(self.client.mutations), 1)

    def test_switch_guaranteed_starts_with_clear_parent_queue(self):
        self.client.instance["Status"] = "Stopped"
        self.assertEqual(self.cli("switch-guaranteed", INSTANCE.label)[0], 0)
        self.assertEqual(self.client.mutations, [("update", INSTANCE.id, dsw.GUARANTEED, True)])

    def test_logs_events_and_status_do_not_leak_secrets(self):
        secrets = {
            "ALIBABA_CLOUD_ACCESS_KEY_ID": "LTAIExampleAccessKeyId",
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "explicit-secret-sample",
            "ALIBABA_CLOUD_SECURITY_TOKEN": "temporary-session-token",
            "ALIBABA_CLOUD_CREDENTIALS_URI": "http://169.254.170.23/role?token=uriSecret",
        }
        unknown = "unrecognized-sdk-secret"
        with patch.dict(os.environ, secrets):
            self.client.update_error = RuntimeError(" ".join([*secrets.values(), unknown]))
            self.client.jobs = [{"Id": "dlc-1", "Name": " ".join(secrets.values())}]
            self.client.instance["RequestedResource"] = {"SecurityToken": unknown, "GPU": 8}
            code, stdout, stderr = self.cli("once", "--json")
            self.assertEqual(code, 0)
        output = stdout + stderr
        for filename in ("events.jsonl", "status.json", "state.json"):
            output += (self.root / filename).read_text()
        for secret in (*secrets.values(), unknown, "uriSecret"):
            self.assertNotIn(secret, output)
        self.assertIn("[REDACTED]", output)
        self.assertIn("UpdateInstance: request failed", output)

    def test_events_repair_partial_write_and_rotate(self):
        log = self.root / "events.jsonl"
        self.client.instance["Status"] = "Starting"
        self.tick()
        with log.open("ab") as stream:
            stream.write(b'{"partial":')
        self.client.instance["Status"] = "Running"
        self.tick()
        self.assertEqual(self.events()[-1]["event"], "guaranteed_window_opened")
        with patch.object(dsw, "EVENT_LIMIT", 10):
            self.client.instance["Status"] = "Starting"
            self.tick()
        self.assertTrue((self.root / "events.jsonl.1").exists())
        self.assertEqual(self.events()[-1]["event"], "status_changed")

    def test_invalid_config_and_corrupt_state_fail_before_mutation(self):
        config = self.root / "invalid.json"
        config.write_text(json.dumps({"instances": [
            {"id": "../outside", "label": "unsafe"},
        ]}))
        with self.assertRaises(dsw.WatchdogError):
            dsw.Config.load(config)
        (self.root / "state.json").write_text("{")
        with self.assertRaises(dsw.WatchdogError):
            self.tick()
        self.assertEqual(self.client.calls, [])


    def test_endpoint_snapshot_tracks_ip_and_preserves_last_known_value(self):
        instance = replace(INSTANCE, ssh_user="worker", ssh_port=2222)
        self.watchdog = self.make_watchdog(instances=(instance,))
        self.client.instance.update(
            Status="Running", user_vpc={"iP": "10.12.0.1"},
            ForwardInfos=[{"ExternalPort": 1024}],
            user_command={"ON_START": {"content": "bash keepalive.sh"}},
        )
        item = self.tick()
        path = self.root / "endpoints.json"
        self.assertEqual(dsw.read_json(path), {
            "schema_version": 1, "updated_at": dsw.utc(self.now),
            "hosts": {instance.label: {
                "instance_id": instance.id, "label": instance.label, "user": "worker",
                "ip": "10.12.0.1", "port": 2222, "status": "Running",
                "oversold_type": dsw.OVERSOLD, "updated_at": dsw.utc(self.now),
                "ssh_observation": {"live": True, "status": "Running", "ip": "10.12.0.1",
                                    "observed_at": dsw.utc(self.now)},
            }},
        })
        for key, value in {"vpc_ip": "10.12.0.1", "ssh_user": "worker", "ssh_port": 2222,
                           "on_start_command": "bash keepalive.sh"}.items():
            self.assertEqual(item[key], value)
            self.assertEqual(self.entry()[key], value)
        self.assertFalse(any(event["event"] == "endpoint_ip_changed" for event in self.events()))

        self.now += 90
        self.client.instance["user_vpc"]["iP"] = "2001:db8::1"
        self.tick()
        changed_at = dsw.utc(self.now)
        self.watchdog.store.set_paused(instance, True)
        self.client.instance["Status"] = "Stopped"
        for vpc in ({"Ip": "fe80::1%eth0;exit"}, {"Ip": 2130706433}, {}, None):
            with self.subTest(vpc=vpc):
                self.now += 90
                self.client.instance["user_vpc"] = vpc
                item = self.tick()
                self.assertEqual((item["status"], item["vpc_ip"]), ("Stopped", "2001:db8::1"))
                host = dsw.read_json(path)["hosts"][instance.label]
                self.assertEqual((host["status"], host["ip"], host["updated_at"]),
                                 ("Stopped", "2001:db8::1", changed_at))
                self.assertEqual(host["ssh_observation"], {
                    "live": True, "status": "Stopped", "ip": None,
                    "observed_at": dsw.utc(self.now),
                })
        changes = [event for event in self.events() if event["event"] == "endpoint_ip_changed"]
        self.assertEqual(changes, [{
            "at": changed_at, "event": "endpoint_ip_changed", "instance_id": instance.id,
            "label": instance.label, "previous_ip": "10.12.0.1", "ip": "2001:db8::1",
            "port": 2222, "status": "Running",
        }])

    def test_endpoint_ssh_observation_does_not_reuse_ip_after_error_or_during_backoff(self):
        self.watchdog = self.make_watchdog(max_consecutive_errors=1, error_backoff_s=120)
        self.client.instance.update(Status="Running", UserVpc={"Ip": "10.12.0.1"})
        self.tick()
        path = self.root / "endpoints.json"
        self.client.get_error = TimeoutError()
        for action in ("error", "circuit_breaker_backoff"):
            with self.subTest(action=action):
                self.now += 10
                self.assertEqual(self.tick()["last_action"], action)
                host = dsw.read_json(path)["hosts"][INSTANCE.label]
                self.assertEqual((host["ip"], host["status"]), ("10.12.0.1", "Running"))
                self.assertEqual(host["ssh_observation"], {
                    "live": False, "status": None, "ip": None, "observed_at": None,
                })
        self.assertEqual(self.client.calls.count(("get", INSTANCE.id)), 2)

    def test_dry_run_leaves_endpoints_untouched_and_state_redacts_command(self):
        secret = "private-command-secret"
        self.client.instance.update(Status="Running", UserVpc={"Ip": "bad.example"}, UserCommand={
            "OnStart": {"Content": f"ALIBABA_CLOUD_ACCESS_KEY_SECRET={secret} bash keepalive.sh"},
        })
        endpoints = self.root / "endpoints.json"
        with patch.dict(os.environ, {"ALIBABA_CLOUD_ACCESS_KEY_SECRET": secret}):
            self.watchdog = self.make_watchdog()
        self.assertIsNone(self.tick(dry_run=True)["vpc_ip"])
        self.assertFalse(endpoints.exists())
        item = self.tick()
        self.assertNotIn(secret, item["on_start_command"])
        self.assertIsNone(dsw.read_json(endpoints)["hosts"][INSTANCE.label]["ip"])
        before = endpoints.read_bytes(), endpoints.stat().st_ino
        self.client.instance["UserVpc"]["Ip"] = "10.0.0.1"
        self.assertEqual(self.tick(dry_run=True)["vpc_ip"], "10.0.0.1")
        self.assertEqual((endpoints.read_bytes(), endpoints.stat().st_ino), before)
        for filename in ("state.json", "status.json", "endpoints.json", "events.jsonl"):
            self.assertNotIn(secret, (self.root / filename).read_text())

    def test_onstart_config_inheritance_and_validation(self):
        path = self.root / "config.json"
        data = {"on_start_command": " bash default.sh ", "instances": [
            {"id": "dsw-default", "label": "default"},
            {"id": "dsw-override", "label": "override", "ssh_user": "dsw-user.2",
             "ssh_port": 65535, "on_start_command": " bash custom.sh  "},
            {"id": "dsw-nohook", "label": "nohook", "on_start_command": ""},
        ]}
        path.write_text(json.dumps(data))
        config = dsw.Config.load(path)
        self.assertEqual([config.effective_on_start_command(instance)
                          for instance in config.instances],
                         ["bash default.sh", "bash custom.sh", None])
        self.assertIsNone(dsw.Config((INSTANCE,)).effective_on_start_command(INSTANCE))
        self.assertEqual((config.instances[0].ssh_user, config.instances[0].ssh_port), ("root", 22))
        for key, bad in (("ssh_user", ""), ("ssh_user", "root;cmd"), ("ssh_port", True),
                         ("ssh_port", "22"), ("ssh_port", 0), ("ssh_port", 65536),
                         ("on_start_command", [])):
            with self.subTest(key=key, value=bad):
                path.write_text(json.dumps({**data, "instances": [
                    {**data["instances"][0], key: bad},
                ]}))
                with self.assertRaises(dsw.WatchdogError):
                    dsw.Config.load(path)
        path.write_text(json.dumps({**data, "on_start_command": False}))
        with self.assertRaises(dsw.WatchdogError):
            dsw.Config.load(path)

    def test_restart_injects_onstart_with_and_without_oversold_change(self):
        self.watchdog = self.make_watchdog(on_start_command="bash keepalive.sh")
        unsupported = ValueError("OversoldType cannot be changed for this instance")
        rejected = ApiError(400, "UserCommand update not supported")
        with patch.object(self.client, "update_instance", side_effect=[unsupported, rejected]) as update:
            self.assertEqual(self.tick()["last_action"], "restart_fallback_as_is")
        first, second = update.call_args_list
        self.assertEqual(first.args, (INSTANCE.id, dsw.GUARANTEED, True))
        self.assertEqual(first.kwargs, {"on_start_command": "bash keepalive.sh"})
        self.assertEqual(second.args, (INSTANCE.id,))
        self.assertEqual(second.kwargs, {"oversold_type": None, "start_instance": True,
                                         "on_start_command": "bash keepalive.sh"})
        self.assertEqual(self.client.mutations, [("start", INSTANCE.id)])

    def test_restart_as_is_checks_current_onstart_and_does_not_retry_timeout(self):
        instance = replace(INSTANCE, mode="restart_as_is")
        self.watchdog = self.make_watchdog(instances=(instance,), on_start_command="bash keepalive.sh")
        with patch.object(self.client, "update_instance") as update:
            self.assertEqual(self.tick()["last_action"], "restart_as_is")
            update.assert_called_once_with(INSTANCE.id, oversold_type=None, start_instance=True,
                                           on_start_command="bash keepalive.sh")
            self.now += self.config.restart_cooldown_s
            self.client.instance["UserCommand"] = {"OnStart": {"Content": "bash keepalive.sh"}}
            self.assertEqual(self.tick()["last_action"], "restart_as_is")
            self.assertEqual(update.call_count, 1)
            self.now += self.config.restart_cooldown_s
            self.client.instance.pop("UserCommand")
            update.side_effect = TimeoutError("private error")
            self.assertEqual(self.tick()["last_action"], "error")
            self.assertEqual(update.call_count, 2)
            self.assertEqual(self.client.mutations, [("start", INSTANCE.id)])

    def test_restart_as_is_preserves_id_only_command_and_updates_known_mismatch(self):
        instance = replace(INSTANCE, mode="restart_as_is")
        self.watchdog = self.make_watchdog(instances=(instance,), on_start_command="bash keepalive.sh")
        self.client.instance.update(UserCommand=None, UserCommandId="command-123")
        with patch.object(self.client, "update_instance") as update:
            item = self.tick()
            self.assertEqual(item["last_action"], "restart_as_is")
            self.assertEqual(item["user_command_id"], "command-123")
            self.assertIsNone(item["on_start_command"])
            self.assertEqual(self.client.mutations, [("start", INSTANCE.id)])
            update.assert_not_called()

            self.now += self.config.restart_cooldown_s
            self.client.instance["UserCommand"] = {"OnStart": {"Content": "bash older.sh"}}
            self.assertEqual(self.tick()["last_action"], "restart_as_is")
            update.assert_called_once_with(INSTANCE.id, oversold_type=None, start_instance=True,
                                           on_start_command="bash keepalive.sh")

    def test_oversold_restart_passes_configured_onstart_with_id_only_observation(self):
        self.client.instance.update(UserCommand=None, UserCommandId="command-123")
        for mode in ("smart", "guaranteed_only"):
            with self.subTest(mode=mode), patch.object(self.client, "update_instance") as update:
                instance = replace(INSTANCE, mode=mode)
                self.watchdog = self.make_watchdog(instances=(instance,),
                                                    on_start_command="bash keepalive.sh")
                self.assertEqual(self.tick()["last_action"], "restart_guaranteed")
                update.assert_called_once_with(INSTANCE.id, dsw.GUARANTEED, True,
                                               on_start_command="bash keepalive.sh")
                self.now += self.config.restart_cooldown_s

    def test_user_command_id_is_redacted_and_persisted_independently_of_inline_content(self):
        secret = "private-command-id-value"
        self.client.instance.update(Status="Running", UserCommand=None, user_command_id=secret)
        with patch.dict(os.environ, {"ALIBABA_CLOUD_SECURITY_TOKEN": secret}):
            self.watchdog = self.make_watchdog()
            item = self.tick()
            code, result = self.onstart_cli()
        self.assertEqual(code, 0)
        self.assertEqual(result["instances"][0]["user_command_id"], "[REDACTED]")
        self.assertEqual(item["user_command_id"], "[REDACTED]")
        self.assertIsNone(item["on_start_command"])
        self.assertEqual(self.entry()["user_command_id"], "[REDACTED]")
        saved = dsw.read_json(self.root / "status.json")
        self.assertEqual(saved["instances"][0]["user_command_id"], "[REDACTED]")
        self.client.instance["user_command_id"] = {"id": secret}
        self.assertIsNone(self.tick()["user_command_id"])
        self.client.instance.pop("user_command_id")
        self.assertIsNone(self.tick()["user_command_id"])

    def onstart_cli(self, *args):
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "state_dir": str(self.root), "on_start_command": "bash keepalive.sh",
            "instances": [
                {"id": INSTANCE.id, "label": INSTANCE.label},
                {"id": "dsw-skip", "label": "skip", "on_start_command": ""},
                {"id": "dsw-disabled", "label": "disabled", "enabled": False},
            ],
        }))
        code, output, errors = run_cli("configure-onstart", "--config", str(config), "--json",
                                       *args, client=self.client)
        self.assertEqual(errors, "")
        self.assertNotIn("private SDK error", output)
        return code, json.loads(output)

    def test_configure_onstart_targeting_dry_run_and_success(self):
        self.client.instance.update(Status="Running", UserCommand={
            "OnStart": {"Content": "bash keepalive.sh"},
        })
        with patch.object(self.client, "update_instance") as update:
            code, result = self.onstart_cli()
            self.assertEqual(code, 0)
            self.assertEqual([item["action"] for item in result["instances"]],
                             ["already_configured", "skipped_not_configured"])
            self.assertEqual(self.client.calls, [("get", INSTANCE.id)])
            self.client.instance.pop("UserCommand")
            self.client.instance["Status"] = "Stopped"
            code, result = self.onstart_cli(INSTANCE.label, "--dry-run")
            self.assertEqual(code, 0)
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["instances"][0]["action"], "dry_run_update_onstart")
            update.assert_not_called()
            code, result = self.onstart_cli("dsw-disabled")
            self.assertEqual(code, 0)
            self.assertEqual(result["instances"][0]["action"], "updated")
            update.assert_called_once_with("dsw-disabled", oversold_type=None, start_instance=False,
                                           on_start_command="bash keepalive.sh")
        self.assertEqual(self.events()[0]["event"], "onstart_configured")
        self.assertFalse(self.client.mutations)

    def test_configure_onstart_defers_active_instances_and_allows_explicit_rebuild(self):
        self.client.instance.update(UserCommand=None, UserCommandId="command-123")
        reason = ("instance is active; pass --allow-running-rebuild to apply immediately "
                  "(triggers pod rebuild)")
        with patch.object(self.client, "update_instance") as update:
            for status in ("Starting", "Updating", "Running"):
                with self.subTest(status=status):
                    self.client.instance["Status"] = status
                    code, result = self.onstart_cli(INSTANCE.id)
                    self.assertEqual(code, 0)
                    item = result["instances"][0]
                    self.assertEqual(item["action"], "deferred_until_next_restart")
                    self.assertEqual(item["reason"], reason)
                    self.assertEqual(item["user_command_id"], "command-123")
                    self.assertEqual(self.events()[-1]["event"], "onstart_update_deferred")
                    self.assertEqual(self.events()[-1]["status"], status)
                    self.assertEqual(self.events()[-1]["reason"], reason)

            code, result = self.onstart_cli(INSTANCE.id, "--dry-run")
            self.assertEqual((code, result["instances"][0]["action"]),
                             (0, "deferred_until_next_restart"))
            code, result = self.onstart_cli(INSTANCE.id, "--allow-running-rebuild", "--dry-run")
            self.assertEqual((code, result["instances"][0]["action"]),
                             (0, "dry_run_update_onstart"))
            self.assertEqual(len(self.events()), 3)
            update.assert_not_called()

            code, result = self.onstart_cli(INSTANCE.id, "--allow-running-rebuild")
            self.assertEqual((code, result["instances"][0]["action"]), (0, "updated"))
            self.assertEqual(result["instances"][0]["user_command_id"], "command-123")
            update.assert_called_once_with(INSTANCE.id, oversold_type=None, start_instance=False,
                                           on_start_command="bash keepalive.sh")
        self.assertEqual(self.events()[-1]["event"], "onstart_configured")

    def test_configure_onstart_defers_eligible_rejections_and_reports_other_errors(self):
        for status, error, action in (
            ("Running", ApiError(400), "deferred_until_next_restart"),
            ("Stopped", ApiError(412, code="IncorrectInstanceStatus"), "deferred_until_next_restart"),
            ("Running", ApiError(401, "running"), "error"),
            ("Running", ApiError(403, "running"), "error"),
            ("Running", ApiError(503, "running"), "error"),
            ("Running", TimeoutError("private SDK error"), "error"),
            ("Stopped", ApiError(400), "error"),
        ):
            with self.subTest(status=status, error=error):
                self.client.instance["Status"] = status
                with patch.object(self.client, "update_instance", side_effect=error) as update:
                    code, result = self.onstart_cli("--allow-running-rebuild")
                item = result["instances"][0]
                self.assertEqual((code, item["action"]), (int(action == "error"), action))
                self.assertIn("error" if action == "error" else "reason", item)
                update.assert_called_once_with(INSTANCE.id, oversold_type=None, start_instance=False,
                                               on_start_command="bash keepalive.sh")
        self.client.get_error = ApiError(409, "instance must be stopped")
        code, result = self.onstart_cli()
        self.assertEqual((code, result["instances"][0]["action"]), (1, "error"))
        self.assertEqual([event["event"] for event in self.events()],
                         ["onstart_update_deferred", "onstart_update_deferred"])
        self.assertFalse((self.root / "state.json").exists())


class SdkAdapterTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.environ = {"HOME": str(self.home)}
        self.config = dsw.Config((INSTANCE,))
        self.calls = []
        self.credentials = []
        self.endpoints = []
        self.requested_resource = None
        self.update_error = None
        test = self

        class Options(types.SimpleNamespace):
            pass

        class ListRequest:
            def __init__(self, status):
                self.status = status
                self.page_number = self.page_size = None

        class Model(dict):
            def to_map(self):
                return dict(self)

        def reply(**body):
            test.assertTrue(all(key not in os.environ for key in dsw.PROXIES))
            return Options(body=Model(body), status_code=200)

        class Credentials:
            def __init__(self, config=None):
                test.credentials.append(config)

        class Dsw:
            def __init__(self, config):
                test.endpoints.append(config.endpoint)
                test.assertTrue(all(key not in os.environ for key in dsw.PROXIES))

            def get_instance_with_options(self, instance_id, request, runtime):
                test.calls.append(("get", instance_id, runtime))
                return reply(Status="Stopped", OversoldType=dsw.OVERSOLD,
                             RequestedResource=test.requested_resource)

            def start_instance_with_options(self, instance_id, runtime):
                test.calls.append(("start", instance_id, runtime))
                return reply(RequestId="start")

            def update_instance_with_options(self, instance_id, request, headers, runtime):
                test.calls.append(("update", instance_id, request, headers, runtime))
                if test.update_error:
                    raise test.update_error
                return Options(body=None, status_code=204)

        class Studio:
            def __init__(self, config):
                test.endpoints.append(config.endpoint)

            def list_quota_workloads_with_options(self, quota_id, request, runtime):
                test.calls.append(("list", quota_id, request, runtime))
                return reply(Workloads=[{"WorkloadId": f"job-{request.page_number}"}],
                             TotalCount=2)

        self.modules = {
            "alibabacloud_credentials": Options(models=Options(Config=Options)),
            "alibabacloud_credentials.client": Options(Client=Credentials),
            "alibabacloud_tea_openapi.models": Options(Config=Options),
            "alibabacloud_tea_util.models": Options(RuntimeOptions=Options),
            "alibabacloud_pai_dsw20220101": Options(models=Options(
                UpdateInstanceRequest=Options, GetInstanceRequest=Options,
                UpdateInstanceRequestUserCommand=type("UserCommand", (Options,), {}),
                UpdateInstanceRequestUserCommandOnStart=type("OnStart", (Options,), {}))),
            "alibabacloud_pai_dsw20220101.client": Options(Client=Dsw),
            "alibabacloud_paistudio20220112": Options(models=Options(
                ListQuotaWorkloadsRequest=ListRequest)),
            "alibabacloud_paistudio20220112.client": Options(Client=Studio),
        }

    def test_sdk_paths_are_expanded_and_prepended_before_lazy_import(self):
        config_file = self.home / "config.json"
        config_file.write_text(json.dumps({"instances": [], "sdk_paths": [
            "~/pydeps", "$EXTERNAL_SDK", "~/pydeps", "/already-present",
        ]}))
        original_import = builtins.__import__
        import_paths = []

        def check_import(name, *args, **kwargs):
            if name.startswith("alibabacloud_"):
                import_paths.append(tuple(sys.path[:3]))
            return original_import(name, *args, **kwargs)

        environ = {**self.environ, "EXTERNAL_SDK": "/external/pydeps"}
        with patch.dict(os.environ, environ, clear=True), patch.dict(sys.modules, self.modules), \
                patch.object(sys, "path", ["/already-present", *sys.path]), \
                patch.object(builtins, "__import__", side_effect=check_import):
            client = dsw.PaiDswClient(dsw.Config.load(config_file))
            self.assertEqual(sys.path[0], "/already-present")
            self.assertEqual(import_paths, [])
            client.get_instance(INSTANCE.id)
            client.get_instance(INSTANCE.id)
            self.assertEqual(sys.path.count(str(self.home / "pydeps")), 1)
        self.assertTrue(import_paths)
        expected = (str(self.home / "pydeps"), "/external/pydeps", "/already-present")
        self.assertTrue(all(paths == expected for paths in import_paths))

    def test_sdk_paths_environment_override_and_invalid_values(self):
        config_file = self.home / "config.json"
        with patch.dict(os.environ, {"DSW_WATCHDOG_SDK_PATHS": "/first:/second"}):
            config_file.write_text(json.dumps({"instances": [], "sdk_paths": ["/json"]}))
            self.assertEqual(dsw.Config.load(config_file).sdk_paths, ("/first", "/second"))
            for paths in (None, "/directory", [""], ["  "], [42], ["/a\0b"]):
                with self.subTest(paths=paths):
                    config_file.write_text(json.dumps({"instances": [], "sdk_paths": paths}))
                    with self.assertRaisesRegex(dsw.WatchdogError, "sdk_paths"):
                        dsw.Config.load(config_file)
        config_file.write_text('{"instances": []}')
        with patch.dict(os.environ, {"DSW_WATCHDOG_SDK_PATHS": "/first::/second"}):
            with self.assertRaisesRegex(dsw.WatchdogError, "DSW_WATCHDOG_SDK_PATHS"):
                dsw.Config.load(config_file)

    def test_generated_sdk_calls_runtime_proxy_bypass_and_pagination(self):
        proxies = {key: "http://corp.invalid" for key in dsw.PROXIES}
        environ = {**self.environ, **proxies}
        with patch.dict(sys.modules, self.modules), patch.dict(os.environ, environ, clear=True):
            client = dsw.PaiDswClient(self.config)
            self.assertEqual(client.get_instance(INSTANCE.id)["Status"], "Stopped")
            client.update_instance(INSTANCE.id, dsw.GUARANTEED)
            client.start_instance(INSTANCE.id)
            jobs = client.list_quota_workloads(QUOTA_ID, status="Enqueued")
            self.assertEqual(jobs, [{"WorkloadId": "job-1"}, {"WorkloadId": "job-2"}])
            self.assertEqual(dict(os.environ), environ)
        self.assertEqual(self.endpoints, [self.config.paistudio_endpoint,
                                          self.config.dsw_endpoint])
        self.assertEqual(vars(self.calls[1][2]),
                         {"oversold_type": dsw.GUARANTEED, "start_instance": True})
        for call in self.calls:
            self.assertEqual(vars(call[-1]), {
                "autoretry": False, "max_attempts": 1,
                "connect_timeout": 10000, "read_timeout": 15000,
            })
        for call, page in zip(self.calls[-2:], (1, 2)):
            self.assertEqual(call[1], QUOTA_ID)
            self.assertEqual(call[2].status, "Enqueued")
            self.assertEqual(call[2].page_number, page)

    def test_update_instance_builds_nested_onstart_models_and_omits_unset_fields(self):
        proxies = {key: "http://corp.invalid" for key in dsw.PROXIES}
        with patch.dict(sys.modules, self.modules), patch.dict(os.environ, proxies):
            client = dsw.PaiDswClient(self.config)
            client.update_instance(INSTANCE.id, start_instance=False, on_start_command="bash hook.sh")
            client.update_instance(INSTANCE.id, start_instance=None)
        request = self.calls[0][2]
        models = self.modules["alibabacloud_pai_dsw20220101"].models
        self.assertEqual(set(vars(request)), {"start_instance", "user_command"})
        self.assertIs(request.start_instance, False)
        self.assertIsInstance(request.user_command, models.UpdateInstanceRequestUserCommand)
        self.assertIsInstance(request.user_command.on_start, models.UpdateInstanceRequestUserCommandOnStart)
        self.assertEqual(request.user_command.on_start.content, "bash hook.sh")
        self.assertEqual(vars(self.calls[1][2]), {})

    def test_cloud_error_preserves_http_status_and_classifies_rejection(self):
        for error, http_status, state, oversold in (
            (ApiError(422, "instance must be stopped"), 422, True, False),
            (ApiError(409, code="InvalidStatus"), 409, True, False),
            (ApiError(400, "OversoldType cannot be changed"), 400, False, True),
            (ApiError(429, "instance running"), 429, False, False),
            (ApiError("409", "instance running"), None, False, False),
            (ApiError(600), None, False, False),
        ):
            with self.subTest(error=error), patch.dict(sys.modules, self.modules):
                self.update_error = error
                client = dsw.PaiDswClient(self.config)
                with self.assertRaises(dsw.CloudError) as caught:
                    dsw.call_cloud("UpdateInstance", client.update_instance, INSTANCE.id)
                exc = caught.exception
                self.assertEqual((exc.http_status, exc.state_rejected, exc.oversold_unsupported),
                                 (http_status, state, oversold))
                self.assertNotIn(error.message, str(exc))

    def write_cli_config(self, data, path=None):
        path = path or self.home / ".aliyun" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def sdk_credentials(self, variables=None, config=None):
        environ = {**self.environ, **(variables or {})}
        with patch.dict(sys.modules, self.modules), patch.dict(os.environ, environ, clear=True):
            dsw.PaiDswClient(config or self.config).get_instance(INSTANCE.id)
        credential = self.credentials[-1]
        return vars(credential) if credential is not None else None

    def test_credentials_precedence(self):
        explicit = {"ALIBABA_CLOUD_ACCESS_KEY_ID": "accessId",
                    "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "secret"}
        uri = {"ALIBABA_CLOUD_CREDENTIALS_URI": "http://169.254.1.1/credentials"}
        cli_uri = "http://169.254.1.2/cli-credentials"
        self.write_cli_config({"profiles": {"default": {"credentials_uri": cli_uri}}})
        for variables, expected in (
            ({**explicit, **uri}, {"type": "access_key", "access_key_id": "accessId",
                                  "access_key_secret": "secret"}),
            (uri, {"type": "credentials_uri", "credentials_uri": next(iter(uri.values()))}),
            ({"ALIBABA_CLOUD_ACCESS_KEY_ID": "incomplete"},
             {"type": "credentials_uri", "credentials_uri": cli_uri}),
        ):
            with self.subTest(tier=expected["type"]):
                self.assertEqual(self.sdk_credentials(variables), expected)

    def test_cli_access_key_uses_current_profile_from_list(self):
        access = {"access_key_id": "cliAccessId", "access_key_secret": "cliAccessSecret"}
        self.write_cli_config({
            "current": "selected",
            "current_profile": "default",
            "profiles": [{"name": "default", "credentials_uri": "http://unused.invalid/"},
                         {"name": "selected", **access}],
        })
        self.assertEqual(self.sdk_credentials(), {"type": "access_key", **access})

    def test_cli_sts_uses_current_profile_from_dict(self):
        access = {"access_key_id": "cliStsId", "access_key_secret": "cliStsSecret"}
        for token_field in ("sts_token", "security_token"):
            with self.subTest(field=token_field):
                self.write_cli_config({
                    "current_profile": "selected",
                    "profiles": {"selected": {**access, token_field: "cliStsToken"}},
                })
                self.assertEqual(self.sdk_credentials(), {
                    "type": "sts", **access, "security_token": "cliStsToken",
                })

    def test_cli_credentials_uri_uses_default_profile_and_accepts_both_fields(self):
        uri = "http://169.254.1.2/cli-credentials"
        for uri_field in ("credentials_uri", "credentials_uri_path"):
            with self.subTest(field=uri_field):
                self.write_cli_config({"profiles": [{"name": "default", uri_field: uri}]})
                self.assertEqual(self.sdk_credentials(),
                                 {"type": "credentials_uri", "credentials_uri": uri})

    def test_cli_path_overrides(self):
        env_uri = "http://env.invalid/credentials"
        field_uri = "http://field.invalid/credentials"
        env_path = self.write_cli_config({"profiles": {"default": {"credentials_uri": env_uri}}},
                                         self.home / "env.json")
        self.write_cli_config({"profiles": {"default": {"credentials_uri": field_uri}}},
                              self.home / "field.json")
        watchdog_config = self.home / "watchdog.json"
        watchdog_config.write_text(json.dumps({
            "instances": [], "aliyun_cli_config_path": "~/field.json",
        }), encoding="utf-8")
        variables = {"ALIYUN_CLI_CONFIG_PATH": str(env_path)}
        self.assertEqual(self.sdk_credentials(variables),
                         {"type": "credentials_uri", "credentials_uri": env_uri})
        self.assertEqual(self.sdk_credentials(variables, dsw.Config.load(watchdog_config)),
                         {"type": "credentials_uri", "credentials_uri": field_uri})

    def test_unusable_cli_profiles_fall_through_to_default_chain(self):
        self.assertIsNone(self.sdk_credentials())
        path = self.write_cli_config({
            "current": "other",
            "profiles": {"default": {"credentials_uri": "http://unused.invalid/"}},
        })
        self.assertIsNone(self.sdk_credentials())
        path.write_text("{invalid JSON", encoding="utf-8")
        self.assertIsNone(self.sdk_credentials())
        self.write_cli_config({"profiles": {"default": {"access_key_id": "incomplete"}}})
        self.assertIsNone(self.sdk_credentials())

    def test_cli_profile_secrets_are_redacted_in_errors_events_and_status(self):
        profile = {
            "access_key_id": "local-cli-key-identifier",
            "access_key_secret": "local-cli-key-secret",
            "security_token": "local-cli-security-token",
        }
        self.write_cli_config({"profiles": {"default": profile}})
        self.requested_resource = " ".join(profile.values())
        self.update_error = RuntimeError(self.requested_resource)
        state_dir = self.home / "state"
        config_path = self.home / "watchdog.json"
        config_path.write_text(json.dumps({
            "state_dir": str(state_dir),
            "parent_quota_id": QUOTA_ID,
            "instances": [{"id": INSTANCE.id, "label": INSTANCE.label}],
        }), encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, self.modules), patch.dict(os.environ, self.environ, clear=True):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(dsw.main(["once", "--config", str(config_path), "--json"]), 0)
        output = stdout.getvalue() + stderr.getvalue()
        for filename in ("status.json", "events.jsonl", "state.json"):
            output += (state_dir / filename).read_text(encoding="utf-8")
        for secret in profile.values():
            self.assertNotIn(secret, output)
        self.assertIn("[REDACTED]", output)
        self.assertIn("UpdateInstance: request failed", output)

    def test_proxy_environment_is_restored_when_sdk_raises(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://corp.invalid"}, clear=True):
            with self.assertRaises(RuntimeError):
                with dsw.without_proxies():
                    self.assertNotIn("HTTPS_PROXY", os.environ)
                    raise RuntimeError
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://corp.invalid")


class SyncAgentsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.agents = self.root / "AGENTS.md"
        self.endpoints = self.root / "endpoints.json"
        self.args = ("sync-agents-md", "--agents-file", str(self.agents), "--json")

    def write_hosts(self, **hosts):
        self.endpoints.write_text(json.dumps({"hosts": hosts}))

    def local(self, *args):
        code, output, errors = run_cli(*self.args, "--endpoints-file", str(self.endpoints), *args)
        self.assertEqual((code, errors), (0, ""))
        return json.loads(output)

    def test_sync_preserves_format_mode_and_no_op_inode(self):
        original = (b"# Servers\r\n"
                    b"Hangzhou-8PPU:           ssh root@10.12.0.1   -p  22      # keep this\r\n"
                    b"Hangzhou-8PPU-spot: ssh ops@10.12.0.3\n"
                    b"Unmanaged: ssh user@10.12.0.5 -p 22    # fixed\n"
                    b"Other: ssh root@10.12.0.6 # note")
        self.agents.write_bytes(original)
        self.agents.chmod(0o640)
        self.write_hosts(**{
            "Hangzhou-8PPU": {"status": "Running", "user": "guest", "ip": "10.12.0.199", "port": 2222},
            "Hangzhou-8PPU-spot": {"status": "Running", "ip": "2001:db8::1"},
            "Other": {"status": "Running", "ip": "10.12.0.7", "port": 2200},
            "Missing": {"status": "Running", "ip": "10.12.0.8"},
        })
        before = self.agents.stat()
        preview = self.local("--dry-run")
        self.assertFalse(preview["updated"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(len(preview["changes"]), 3)
        self.assertEqual(self.agents.read_bytes(), original)
        self.assertEqual(self.agents.stat().st_ino, before.st_ino)
        result = self.local()
        self.assertTrue(result["updated"])
        self.assertEqual(result["agents_file"], str(self.agents))
        self.assertEqual(result["changes"], preview["changes"])
        self.assertEqual(result["skipped"], [{"label": "Missing", "reason": "no_matching_line"}])
        updated = self.agents.read_bytes()
        self.assertIn(b"ssh guest@10.12.0.199 -p 2222    # keep this\r\n", updated)
        self.assertEqual(updated.splitlines()[1].index(b"#"), original.splitlines()[1].index(b"#"))
        self.assertIn(b"Hangzhou-8PPU-spot: ssh ops@2001:db8::1\n", updated)
        self.assertIn(b"Unmanaged: ssh user@10.12.0.5 -p 22    # fixed\n", updated)
        self.assertTrue(updated.endswith(b"Other: ssh root@10.12.0.7 -p 2200  # note"))
        before = self.agents.stat()
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o640)
        result = self.local()
        self.assertFalse(result["updated"])
        self.assertEqual(result["unchanged"], ["Hangzhou-8PPU", "Hangzhou-8PPU-spot", "Other"])
        after = self.agents.stat()
        self.assertEqual((after.st_mtime_ns, after.st_ino), (before.st_mtime_ns, before.st_ino))

    def test_non_running_and_invalid_endpoint_entries_are_skipped(self):
        data = {
            "Stopped": ({"status": "Stopped", "ip": "10.0.0.2"}, "not_running"),
            "MissingIp": ({"status": "Running", "ip": None}, "missing_ip"),
            "EmptyIp": ({"status": "Running", "ip": ""}, "missing_ip"),
            "HostName": ({"status": "Running", "ip": "evil.example"}, "invalid_ip"),
            "Spaces": ({"status": "Running", "ip": "10.0.0.2 "}, "invalid_ip"),
            "Injection": ({"status": "Running", "ip": "fe80::1%eth0;echo x"}, "invalid_ip"),
            "PortBool": ({"status": "Running", "ip": "10.0.0.2", "port": True}, "invalid_port"),
            "PortTooHigh": ({"status": "Running", "ip": "10.0.0.2", "port": 65536}, "invalid_port"),
            "User": ({"status": "Running", "ip": "10.0.0.2", "user": "root\nInjected"}, "invalid_user"),
            "Invalid": ([], "invalid_entry"),
        }
        original = "".join(f"{label}: ssh root@10.0.0.1\n" for label in data)
        self.agents.write_text(original)
        self.write_hosts(**{label: entry for label, (entry, _) in data.items()})
        self.assertEqual({item["label"]: item["reason"] for item in self.local()["skipped"]},
                         {label: reason for label, (_, reason) in data.items()})
        self.assertEqual(self.agents.read_text(), original)
        result = self.local("--include-non-running")
        self.assertEqual([item["label"] for item in result["changes"]], ["Stopped"])
        self.assertEqual(self.agents.read_text(), original.replace("10.0.0.1", "10.0.0.2", 1))

    def test_sync_and_help_run_without_site_packages_or_config(self):
        self.agents.write_text("DSW: ssh root@10.0.0.1\n")
        self.write_hosts(DSW={"status": "Running", "ip": "10.0.0.2"})
        env = {**os.environ, "DSW_WATCHDOG_CONFIG": str(self.root / "config.json")}
        for args in (
            ("sync-agents-md", "--help"),
            ("configure-onstart", "--help"),
            ("sync-agents-md", "--agents-file", str(self.agents),
             "--endpoints-file", str(self.endpoints)),
        ):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-IS", str(SCRIPT), *args],
                                        cwd=self.root, env=env, capture_output=True, text=True,
                                        timeout=10)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(self.agents.read_text(), "DSW: ssh root@10.0.0.2\n")
        self.assertFalse((self.root / "config.json").exists())

    def test_gateway_uses_single_quoted_ssh_command(self):
        self.agents.write_text("DSW: ssh root@10.0.0.1\n")
        remote = "/mnt/with a space/endpoint's $(touch pwned).json"
        body = json.dumps({"hosts": {"DSW": {"status": "Running", "ip": "10.0.0.2"}}})
        with patch.object(dsw.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, body, "")) as ssh:
            code, output, errors = run_cli(*self.args, "--gateway", "root@10.1.0.1",
                                           "--gateway-port", "1024", "--ssh-timeout", "7",
                                           "--remote-endpoints", remote)
        self.assertEqual((code, errors), (0, ""))
        self.assertTrue(json.loads(output)["updated"])
        command = ssh.call_args.args[0]
        self.assertEqual(command[:-1], [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=7",
            "-o", "StrictHostKeyChecking=accept-new", "-p", "1024", "root@10.1.0.1", "--",
        ])
        self.assertEqual(shlex.split(command[-1]), ["cat", remote])
        self.assertEqual(ssh.call_args.kwargs, {"capture_output": True, "text": True, "timeout": 12})

    def test_gateway_rejects_unsafe_targets_and_reports_redacted_errors(self):
        for options in (("--gateway=-oProxyCommand",), ("--gateway", "host;cmd"),
                        ("--gateway", "host\ncmd"), ("--gateway", "host", "--gateway-port", "0"),
                        ("--gateway", "host", "--ssh-timeout", "121")):
            with self.subTest(options=options), patch.object(dsw.subprocess, "run") as ssh:
                code, _, errors = run_cli(*self.args, *options)
                self.assertEqual(code, 1)
                self.assertTrue(errors)
                ssh.assert_not_called()
        private = "untrusted ssh output"
        for result, error, expected in (
            (None, subprocess.TimeoutExpired(private, 20), "timed out"),
            (None, OSError(private), "Could not run SSH"),
            (subprocess.CompletedProcess([], 255, private, private), None, "failed (exit 255)"),
            (subprocess.CompletedProcess([], 0, private, private), None, "invalid endpoint JSON"),
            (subprocess.CompletedProcess([], 0, '[]', ""), None, "must contain a hosts object"),
        ):
            with self.subTest(error=error, result=result), patch.object(
                    dsw.subprocess, "run", return_value=result, side_effect=error):
                code, output, errors = run_cli(*self.args, "--gateway", "host")
                self.assertEqual((code, output), (1, ""))
                self.assertIn(expected, errors)
                self.assertNotIn(private, errors)

    def test_gateway_fallback_orders_candidates_and_uses_individual_ports_and_paths(self):
        self.agents.write_text("DSW: ssh root@10.0.0.1\n")
        private = "private SSH output"
        legacy = {"hosts": {"DSW": {"status": "Running", "ip": "10.0.0.2"}}}
        non_live = {"hosts": {"DSW": {**legacy["hosts"]["DSW"],
                                     "ssh_observation": {"live": False}}}}
        responses = [subprocess.TimeoutExpired(private, 9),
                     subprocess.CompletedProcess([], 0, json.dumps(non_live), ""),
                     subprocess.CompletedProcess([], 0, json.dumps(legacy), "")]
        with patch.object(dsw.subprocess, "run", side_effect=responses) as ssh:
            code, output, errors = run_cli(
                *self.args, "--gateway", "first,root@[2001:db8::1]:1025=/custom path.json",
                "--gateway", "ops@third:1026", "--gateway", "unused", "--gateway-port", "1024",
                "--remote-endpoints", "/default.json", "--ssh-timeout", "4")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.agents.read_text(), "DSW: ssh root@10.0.0.2\n")
        result = json.loads(output)
        self.assertEqual(result["selected_gateway"], "ops@third:1026")
        self.assertEqual([item["gateway"] for item in result["gateway_attempts"]],
                         ["first", "root@[2001:db8::1]:1025", "ops@third:1026"])
        self.assertIn("timed out", result["gateway_attempts"][0]["error"])
        self.assertIn("non-live", result["gateway_attempts"][1]["error"])
        self.assertIsNone(result["gateway_attempts"][2]["error"])
        self.assertNotIn(private, output)
        targets = [("1024", "first", "/default.json"),
                   ("1025", "root@2001:db8::1", "/custom path.json"),
                   ("1026", "ops@third", "/default.json")]
        self.assertEqual(ssh.call_count, len(targets))
        for call, (port, target, path) in zip(ssh.call_args_list, targets):
            command = call.args[0]
            self.assertEqual(command[-5:-1], ["-p", port, target, "--"])
            self.assertEqual(shlex.split(command[-1]), ["cat", path])
            self.assertIn("ConnectTimeout=4", command)
            self.assertEqual(call.kwargs["timeout"], 9)

    def test_all_gateways_fail_without_updating_agents_file(self):
        original = "DSW: ssh root@10.0.0.1\n"
        self.agents.write_text(original)
        non_live = {"live": False, "hosts": {"DSW": {"status": "Running", "ip": "10.0.0.2"}}}
        private = "private response that should be suppressed"
        responses = [subprocess.CompletedProcess([], 255, "", private),
                     subprocess.CompletedProcess([], 0, private, ""),
                     subprocess.CompletedProcess([], 0, json.dumps(non_live), "")]
        with patch.object(dsw.subprocess, "run", side_effect=responses) as ssh:
            code, output, errors = run_cli(*self.args, "--gateway", "first,second,third")
        self.assertEqual((code, ssh.call_count), (1, 3))
        self.assertEqual(self.agents.read_text(), original)
        result = json.loads(output)
        self.assertIsNone(result["selected_gateway"])
        for attempt, expected in zip(result["gateway_attempts"],
                                     ("failed (exit 255)", "invalid endpoint JSON", "non-live")):
            self.assertIn(expected, attempt["error"])
        self.assertNotIn(private, output + errors)

    def test_gateway_fallback_skips_invalid_target_and_path_without_calling_ssh(self):
        self.agents.write_text("DSW: ssh root@10.0.0.1\n")
        response = subprocess.CompletedProcess([], 0, '{"hosts": {}}', "")
        with patch.object(dsw.subprocess, "run", return_value=response) as ssh:
            code, output, errors = run_cli(
                *self.args, "--gateway-port", "0", "--gateway",
                "user@-bad,host:65536,host,host:22=,good:22=/path=real.json")
        self.assertEqual((code, errors, ssh.call_count), (0, "", 1))
        result = json.loads(output)
        self.assertEqual(result["selected_gateway"], "good:22")
        self.assertEqual([item["error"] for item in result["gateway_attempts"]], [
            "Invalid SSH gateway", "Gateway port must be in 1..65535",
            "Gateway port must be in 1..65535", "Invalid remote endpoints path", None,
        ])
        self.assertEqual(shlex.split(ssh.call_args.args[0][-1]), ["cat", "/path=real.json"])


class SshProfileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = self.root / "ssh" / "dsw_hosts.conf"
        self.state = self.root / "local" / "dsw_ssh_sync_state.json"
        self.lock = self.state.with_name(self.state.name + ".lock")
        self.keys = self.root / "pinned 100%" / "dsw_known_hosts\\"
        self.keys.parent.mkdir()
        self.agents = self.root / "AGENTS.md"
        self.agents.write_text("Alpha: ssh root@10.0.0.10 # primary\n"
                               "Beta: ssh root@10.0.0.20\n"
                               "Other: ssh root@10.0.0.30\n")
        self.profile = self.root / "profile.json"
        self.endpoints = self.root / "endpoints.json"
        self.args = ("sync-agents-md", "--agents-file", str(self.agents), "--json",
                     "--ssh-profile", str(self.profile))
        self.local_args = (*self.args, "--endpoints-file", str(self.endpoints))
        self.observed_at = "2026-12-04T00:00:00Z"
        self.profile_data = {
            "version": 1, "ssh_config_path": str(self.config), "state_path": str(self.state),
            "known_hosts_path": str(self.keys),
            "instances": [
                {"instance_id": "dsw-beta", "label": "Beta", "slug": "dsw-beta", "user": "ops"},
                {"instance_id": "dsw-alpha", "label": "Alpha", "slug": "dsw-alpha", "user": "worker",
                 "allowed_ports": [22, 2222]},
            ],
        }
        self.profile.write_text(json.dumps(self.profile_data))
        self.hosts = {
            "Alpha": self.endpoint("dsw-alpha", "10.0.0.1", port=2222),
            "Beta": self.endpoint("dsw-beta", "10.0.0.2"),
            "Other": self.endpoint("dsw-other", "10.0.0.3"),
        }
        self.write_endpoints()
        self.alpha_key = self.key_line("dsw-alpha.pai-dsw.internal", 1)
        self.beta_key = self.key_line("dsw-beta.pai-dsw.internal", 2)
        self.keys.write_text(self.beta_key + self.alpha_key)

    def endpoint(self, instance_id, ip, *, port=22):
        return {"instance_id": instance_id, "user": "untrusted", "port": port,
                "status": "Running", "ip": "10.0.0.99",
                "ssh_observation": {"live": True, "status": "Running", "ip": ip,
                                    "observed_at": self.observed_at}}

    @staticmethod
    def key_line(alias, value):
        blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([value]) * 32
        return f"{alias} ssh-ed25519 {base64.b64encode(blob).decode()} test key\n"

    def write_endpoints(self):
        self.endpoints.write_text(json.dumps({"schema_version": 1, "hosts": self.hosts}))

    def sync(self, *args):
        code, stdout, stderr = run_cli(*self.local_args, *args)
        self.assertEqual((code, stderr), (0, ""))
        return json.loads(stdout)

    def blocks(self):
        return {host: lines for block in self.config.read_text().split("\n\n")[1:]
                for host, *lines in [block.splitlines()]}

    def test_initial_sync_creates_private_files_and_uses_only_profile_hosts(self):
        pin_stat = self.keys.stat()
        result = self.sync()
        report = result["ssh_sync"]
        self.assertTrue(report["ssh_config_changed"])
        self.assertTrue(report["state_changed"])
        self.assertTrue(result["updated"])
        self.assertEqual((report["active_count"], report["revoked_ips"]), (2, []))
        blob = base64.b64decode(self.alpha_key.split()[2])
        fingerprint = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
        self.assertEqual(report["instances"][0], {
            "instance_id": "dsw-alpha", "label": "Alpha", "slug": "dsw-alpha", "status": "active",
            "reason": None, "ip": "10.0.0.1", "port": 2222, "observed_at": self.observed_at,
            "host_key_alias": "dsw-alpha.pai-dsw.internal", "fingerprints": ["SHA256:" + fingerprint],
        })
        self.assertEqual(self.agents.read_text(), "Alpha: ssh worker@10.0.0.1 -p 2222  # primary\n"
                                                 "Beta: ssh ops@10.0.0.2\n"
                                                 "Other: ssh root@10.0.0.30\n")
        self.assertEqual(self.config.read_text().splitlines()[0], dsw.SSH_CONFIG_HEADER)
        self.assertEqual(json.loads(self.state.read_text()), {"issued_ips": ["10.0.0.1", "10.0.0.2"]})
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (self.config, self.state)],
                         [0o600, 0o600])
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        blocks = self.blocks()
        self.assertEqual(list(blocks), ["Host dsw-alpha", "Host dsw-beta", "Host 10.0.0.1", "Host 10.0.0.2"])
        self.assertEqual(blocks["Host dsw-alpha"][:3],
                         ["    HostName 10.0.0.1", "    User worker", "    Port 2222"])
        self.assertEqual(blocks["Host 10.0.0.1"], blocks["Host dsw-alpha"][3:])
        self.assertEqual(blocks["Host 10.0.0.2"], blocks["Host dsw-beta"][3:])
        self.assertEqual(self.keys.read_text(), self.beta_key + self.alpha_key)
        self.assertEqual(self.keys.stat().st_ino, pin_stat.st_ino)
        self.assertEqual(self.keys.stat().st_mtime_ns, pin_stat.st_mtime_ns)
        paths = (self.config, self.state, self.agents)
        inodes = [path.stat().st_ino for path in paths]
        result = self.sync()
        self.assertFalse(result["updated"])
        self.assertFalse(result["ssh_sync"]["ssh_config_changed"])
        self.assertFalse(result["ssh_sync"]["state_changed"])
        self.assertEqual([path.stat().st_ino for path in paths], inodes)

    def test_rotation_then_stopping_preserves_explicit_deny_blocks(self):
        first = self.sync()["ssh_sync"]
        self.hosts["Alpha"]["ssh_observation"]["ip"] = "10.0.0.5"
        self.write_endpoints()
        rotated = self.sync()["ssh_sync"]
        self.assertEqual((rotated["active_count"], rotated["revoked_ips"]), (2, ["10.0.0.1"]))
        self.assertEqual(rotated["instances"][0]["fingerprints"], first["instances"][0]["fingerprints"])
        self.assertIn("worker@10.0.0.5 -p 2222", self.agents.read_text())
        self.assertIn("    HostKeyAlias revoked-ip.pai-dsw.internal", self.blocks()["Host 10.0.0.1"])
        self.assertIn("    HostKeyAlias dsw-alpha.pai-dsw.internal", self.blocks()["Host 10.0.0.5"])
        self.assertEqual(json.loads(self.state.read_text())["issued_ips"], ["10.0.0.1", "10.0.0.2", "10.0.0.5"])
        for label in ("Alpha", "Beta"):
            self.hosts[label]["ssh_observation"]["status"] = "Stopped"
        self.write_endpoints()
        result = self.sync()
        report = result["ssh_sync"]
        self.assertFalse(result["updated"])
        self.assertEqual(report["active_count"], 0)
        self.assertEqual(report["revoked_ips"], ["10.0.0.1", "10.0.0.2", "10.0.0.5"])
        self.assertEqual([item["reason"] for item in report["instances"]], ["denied_not_running"] * 2)
        blocks = self.blocks()
        self.assertEqual(len(blocks), 5)
        self.assertIn("    HostKeyAlias revoked.dsw-alpha.pai-dsw.internal", blocks["Host dsw-alpha"])
        self.assertIn("    HostKeyAlias revoked.dsw-beta.pai-dsw.internal", blocks["Host dsw-beta"])
        self.assertTrue(all("    UserKnownHostsFile /dev/null" in block for block in blocks.values()))

    def test_stale_observations_never_fall_back_to_legacy_ip(self):
        self.hosts["Alpha"].pop("ssh_observation")
        self.hosts["Beta"]["ssh_observation"]["live"] = False
        self.write_endpoints()
        original = self.agents.read_bytes()
        report = self.sync()["ssh_sync"]
        self.assertEqual(report["active_count"], 0)
        self.assertEqual([item["reason"] for item in report["instances"]], ["denied_stale_observation"] * 2)
        self.assertEqual([item["ip"] for item in report["instances"]], [None, None])
        self.assertEqual(list(self.blocks()), ["Host dsw-alpha", "Host dsw-beta"])
        self.assertEqual(self.agents.read_bytes(), original)

    def test_missing_or_malformed_keys_deny_bindings(self):
        self.keys.unlink()
        report = self.sync()["ssh_sync"]
        self.assertEqual(report["active_count"], 0)
        self.assertEqual([item["reason"] for item in report["instances"]], ["denied_missing_key"] * 2)
        self.assertFalse(self.keys.exists())
        for key in ("", self.alpha_key.replace("ssh-ed25519", "ssh-rsa"),
                    self.alpha_key.replace(" ssh-ed25519", "\vssh-ed25519"),
                    self.alpha_key.replace(self.alpha_key.split()[2], "!!!!!"),
                    self.alpha_key.replace(self.alpha_key.split()[2], "AAAAC3NzaC1lZDI1NTE5"),
                    "@cert-authority " + self.alpha_key, "@revoked " + self.alpha_key,
                    self.alpha_key.replace("dsw-alpha", "dsw-alph*")):
            with self.subTest(key=key):
                self.keys.write_text(key + self.beta_key)
                report = self.sync()["ssh_sync"]
                self.assertEqual(report["active_count"], 1)
                self.assertEqual([item["reason"] for item in report["instances"]], ["denied_missing_key", None])
                self.assertEqual(self.keys.read_text(), key + self.beta_key)

    def test_missing_mismatched_or_unusable_endpoint_is_denied(self):
        for field, value, reason in (
            (None, None, "denied_missing_entry"),
            ("instance_id", "dsw-wrong", "denied_instance_mismatch"),
            ("instance_id", None, "denied_instance_mismatch"),
            ("port", True, "denied_port_not_allowed"),
            ("port", 2200, "denied_port_not_allowed"),
            ("ip", None, "denied_missing_ip"),
            ("ip", "10.0.0.1*", "denied_missing_ip"),
            ("observed_at", " ", "denied_stale_observation"),
        ):
            with self.subTest(field=field, value=value):
                entry = self.endpoint("dsw-alpha", "10.0.0.1", port=2222)
                if field in ("ip", "observed_at"):
                    entry["ssh_observation"][field] = value
                elif field is not None:
                    entry[field] = value
                self.hosts["Alpha"] = entry if field is not None else None
                self.write_endpoints()
                report = self.sync()["ssh_sync"]
                self.assertEqual([item["reason"] for item in report["instances"]], [reason, None])

    def test_conflicting_ips_and_invalid_inputs_leave_outputs_untouched(self):
        self.hosts["Beta"]["ssh_observation"]["ip"] = "10.0.0.1"
        self.write_endpoints()
        code, stdout, stderr = run_cli(*self.local_args)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("claim IP", stderr)
        self.assertFalse(self.lock.parent.exists())
        self.hosts["Beta"]["ssh_observation"]["ip"] = "10.0.0.2"
        self.write_endpoints()
        self.sync()
        paths = (self.config, self.state, self.agents, self.keys)
        before = [(path.read_bytes(), path.stat().st_ino) for path in paths]
        endpoints, profile = self.endpoints.read_text(), self.profile.read_text()
        for endpoint_json, profile_json, options, message in (
            (endpoints.replace('"ip": "10.0.0.2"', '"ip": "10.0.0.1"'), profile, (), "claim IP"),
            (endpoints.replace('"live": true', '"live": false, "live": true', 1), profile, (), "Invalid JSON"),
            (endpoints, profile.replace('"version": 1', '"version": 2, "version": 1'), (), "Invalid JSON"),
            (endpoints, profile, ("--include-non-running",), "cannot be used"),
            ("[]", profile, (), "hosts object"),
        ):
            with self.subTest(message=message, options=options):
                self.endpoints.write_text(endpoint_json)
                self.profile.write_text(profile_json)
                code, stdout, stderr = run_cli(*self.local_args, *options)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(message, stderr)
                self.assertEqual([(path.read_bytes(), path.stat().st_ino) for path in paths], before)

    def test_profile_validation_rejects_invalid_fields_and_protects_pin_path(self):
        for key, value in (("version", True), ("alias_suffix", ".Bad"), ("instances", []),
                           ("known_hosts_path", "/mnt/cpfs/dsw_known_hosts"),
                           ("known_hosts_path", "/tmp/\"invalid"), ("known_hosts_path", "/tmp/a\x7fb"),
                           ("ssh_config_path", str(self.keys)), ("state_path", str(self.keys)),
                           ("ssh_config_path", str(Path.home() / ".ssh" / "known_hosts"))):
            with self.subTest(key=key, value=value):
                self.profile.write_text(json.dumps({**self.profile_data, key: value}))
                self.assertEqual(run_cli(*self.local_args)[0], 1)
        first, second = self.profile_data["instances"]
        for key, value in (("instance_id", first["instance_id"]), ("label", first["label"]),
                           ("slug", first["slug"]), ("slug", "DSW-BETA"), ("user", "ops root"),
                           ("allowed_ports", [True]), ("allowed_ports", []), ("allowed_ports", [65536])):
            with self.subTest(key=key, value=value):
                self.profile.write_text(json.dumps({**self.profile_data,
                                                   "instances": [first, {**second, key: value}]}))
                self.assertEqual(run_cli(*self.local_args)[0], 1)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.lock.parent.exists())
        self.assertEqual(self.keys.read_text(), self.beta_key + self.alpha_key)

    def test_profile_gateway_uses_read_only_strict_trust_and_rejects_bad_responses(self):
        for status, body, message in ((255, "", "failed"), (0, '{"hosts": {}, "hosts": {}}', "invalid")):
            with self.subTest(status=status), patch.object(dsw.subprocess, "run", return_value=
                    subprocess.CompletedProcess([], status, body, "")) as ssh:
                code, stdout, stderr = run_cli(*self.args, "--gateway", "root@10.1.0.1")
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(message, stderr)
                command = ssh.call_args.args[0]
                for option in ("StrictHostKeyChecking=yes", "UpdateHostKeys=no", "CheckHostIP=no"):
                    self.assertIn(option, command)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.lock.parent.exists())

    def test_dry_run_does_not_create_output_files_or_directories(self):
        before = self.agents.read_bytes(), self.agents.stat().st_ino
        result = self.sync("--dry-run")
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["updated"])
        self.assertEqual(len(result["changes"]), 2)
        self.assertTrue(result["ssh_sync"]["ssh_config_changed"])
        self.assertTrue(result["ssh_sync"]["state_changed"])
        self.assertFalse(self.config.parent.exists())
        self.assertFalse(self.lock.parent.exists())
        self.assertEqual((self.agents.read_bytes(), self.agents.stat().st_ino), before)

    def test_interrupted_state_write_leaves_agents_untouched_and_recovers_issued_ip(self):
        before = self.agents.read_bytes()
        write_text = dsw.write_text

        def fail_state_write(path, content, mode):
            if path == self.state:
                raise OSError("state write failed")
            write_text(path, content, mode)

        with patch.object(dsw, "write_text", side_effect=fail_state_write):
            self.assertEqual(run_cli(*self.local_args)[0], 1)
        self.assertTrue(self.config.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.agents.read_bytes(), before)
        self.hosts["Alpha"]["ssh_observation"]["ip"] = "10.0.0.5"
        self.write_endpoints()
        self.assertEqual(self.sync()["ssh_sync"]["revoked_ips"], ["10.0.0.1"])

    @unittest.skipUnless(shutil.which("ssh"), "OpenSSH is not installed")
    def test_ssh_g_expands_alias_active_raw_ip_explicit_user_and_revoked_ip(self):
        self.sync()
        self.hosts["Alpha"]["ssh_observation"]["ip"] = "10.0.0.5"
        self.write_endpoints()
        self.sync()
        ssh_config = self.root / "ssh_config"
        ssh_config.write_text(f'Include "{self.config}"\nHost *\n    User fallback\n'
                              '    StrictHostKeyChecking ask\n'
                              '    KnownHostsCommand /usr/bin/false\n')
        for target, host, user, port, alias, key_file in (
            ("dsw-alpha", "10.0.0.5", "worker", "2222", "dsw-alpha", self.keys),
            ("10.0.0.5", "10.0.0.5", "fallback", "22", "dsw-alpha", self.keys),
            ("alice@10.0.0.5", "10.0.0.5", "alice", "22", "dsw-alpha", self.keys),
            ("10.0.0.1", "10.0.0.1", "fallback", "22", "revoked-ip", "/dev/null"),
        ):
            with self.subTest(target=target):
                run = subprocess.run(["ssh", "-G", "-T", "-F", str(ssh_config), target],
                                     capture_output=True, text=True, check=True, timeout=10)
                options = dict(line.split(" ", 1) for line in run.stdout.splitlines() if " " in line)
                expected = {"hostname": host, "user": user, "port": port,
                            "hostkeyalias": alias + ".pai-dsw.internal", "userknownhostsfile": str(key_file),
                            "globalknownhostsfile": "/dev/null"}
                for key, value in expected.items():
                    self.assertEqual(options[key], value, key)
                self.assertIn(options["stricthostkeychecking"], ("yes", "true"))
                self.assertIn(options.get("knownhostscommand"), (None, "none"))
                for key in ("checkhostip", "updatehostkeys", "verifyhostkeydns"):
                    self.assertIn(options[key], ("no", "false"), key)


class KeepaliveHelperTests(unittest.TestCase):
    def test_shell_syntax_fallback_copy_idempotence_and_missing_files(self):
        helper = SCRIPT.with_name("ensure_keepalive.sh")
        syntax = subprocess.run(["bash", "-n", str(helper)], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o755)

        with tempfile.TemporaryDirectory(prefix="dsw keepalive '") as temp:
            root = Path(temp)
            source, dest = root / "mount source.py", root / "local copy.py"
            alive, run_flag = root / "alive", root / "run"
            boot_log, log = root / "boot log", root / "keepalive log"
            python = root / "python link"
            python.symlink_to(sys.executable)
            env = {
                **os.environ, "PATH": "/usr/bin:/bin", "KEEPALIVE_SRC": str(source),
                "KEEPALIVE_DST": str(dest), "KEEPALIVE_PYTHON": str(python),
                "KEEPALIVE_BOOT_LOG": str(boot_log), "KEEPALIVE_LOG": str(log),
                "KEEPALIVE_DISABLE_TMUX": "1", "KEEPALIVE_WAIT_SECONDS": "0",
                "KEEPALIVE_VERIFY_SECONDS": "4", "KEEPALIVE_HEARTBEAT": "17",
                "FAKE_KEEPALIVE_ROOT": str(root),
            }

            def invoke():
                return subprocess.run([str(helper)], env=env, capture_output=True, text=True,
                                      timeout=15)

            missing = invoke()
            self.assertEqual(missing.returncode, 1)
            self.assertIn("source and local copy are missing", missing.stderr)
            self.assertIn("source and local copy are missing", boot_log.read_text())

            source.write_text(textwrap.dedent("""\
                import json
                import os
                import sys
                import time
                from pathlib import Path

                root = Path(os.environ["FAKE_KEEPALIVE_ROOT"])
                alive = root / "alive"
                if sys.argv[1:] == ["status", "--json"]:
                    print(json.dumps({"daemon_alive": alive.exists()}))
                elif sys.argv[1:] == ["serve", "--heartbeat-seconds", "17"]:
                    print("serving heartbeat=17", flush=True)
                    alive.write_text(str(os.getpid()))
                    try:
                        while (root / "run").exists():
                            time.sleep(0.05)
                    finally:
                        alive.unlink()
                else:
                    sys.exit(2)
                """))
            dest.write_text("# older local copy")
            run_flag.touch()
            try:
                started = invoke()
                self.assertEqual(started.returncode, 0, started.stderr)
                self.assertEqual(dest.read_bytes(), source.read_bytes())
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o755)
                orig_pid, orig_inode = alive.read_text(), dest.stat().st_ino
                source.unlink()
                again = invoke()
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertEqual((alive.read_text(), dest.stat().st_ino), (orig_pid, orig_inode))
                self.assertEqual(log.read_text(), "serving heartbeat=17\n")
                self.assertIn("[ensure_keepalive] already alive", boot_log.read_text())
            finally:
                run_flag.unlink(missing_ok=True)
                deadline = time.monotonic() + 2
                while alive.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
            self.assertFalse(alive.exists())


if __name__ == "__main__":
    unittest.main()
