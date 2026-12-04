#!/usr/bin/env python3
"""Reconcile Aliyun PAI DSW instances against their parent quota queue."""

import argparse
import base64
import binascii
import errno
import fcntl
import hashlib
import inspect
import ipaddress
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Optional


DEFAULT_DIR = os.environ.get("DSW_WATCHDOG_DIR", "/mnt/shared/_dsw_watchdog")
DEFAULT_CONFIG = DEFAULT_DIR + "/config.json"
GUARANTEED = "ForbiddenQuotaOverSold"
OVERSOLD = "AcceptQuotaOverSold"
RESTARTABLE = {"Stopped", "Failed"}
MODES = {"smart", "guaranteed_only", "restart_as_is"}
EVENT_LIMIT = 2 * 1024 * 1024
PROXIES = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "all_proxy", "ALL_PROXY")
SECRET_ENV = ("ALIBABA_CLOUD_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
              "ALIBABA_CLOUD_SECURITY_TOKEN", "ALIBABA_CLOUD_STS_TOKEN",
              "ALIBABA_CLOUD_CREDENTIALS_URI", "ALICLOUD_ACCESS_KEY",
              "ALICLOUD_SECRET_KEY", "ALICLOUD_SECURITY_TOKEN")
SECRET_KEY = re.compile(
    r"access[ _-]*key(?:[ _-]*(?:id|secret))?|(?:security|sts)[ _-]*token|"
    r"credentials?[ _-]*uri|authorization|bearer", re.IGNORECASE
)
SECRET_ASSIGNMENT = re.compile(
    r"[\"']?(?:" + SECRET_KEY.pattern + r")[\"']?\s*(?:=|:|\s)\s*"
    r'(?:Bearer\s+)?(?:"[^"]*"|\'[^\']*\'|[^\s,;\]}]+)', re.IGNORECASE
)
ACCESS_KEY = re.compile(r"\b(?:LTAI|STS\.)[A-Za-z0-9._=-]+", re.IGNORECASE)
SSH_USER = re.compile(r"[A-Za-z0-9_.-]+")
SSH_GATEWAY = re.compile(r"[A-Za-z0-9_.-]+")
SSH_INSTANCE_ID = re.compile(r"dsw-[a-z0-9]+")
SSH_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SSH_ALIAS_SUFFIX = re.compile(r"\.[a-z0-9][a-z0-9.-]{0,62}")
SSH_CONFIG_HEADER = "# Managed by dsw_watchdog.py sync-agents-md --ssh-profile; do not edit manually"
SSH_KEY_TYPES = {b"ssh-ed25519", b"ecdsa-sha2-nistp256", b"ssh-rsa"}
SSH_KEY_SEPARATOR = re.compile(rb"[ \t]+")
SSH_LINE = re.compile(
    r"(?P<prefix>(?P<label>[A-Za-z0-9_.-]+):\s+ssh\s+)"
    r"(?P<user>[A-Za-z0-9_.-]+)@(?P<ip>\S+)"
    r"(?P<port_part>\s+-p\s+(?P<port>\d+))?(?P<tail>.*)"
)


class WatchdogError(Exception):
    pass


class LockBusy(WatchdogError):
    pass


class GatewayFetchError(WatchdogError):
    def __init__(self, attempts):
        self.attempts = attempts
        if len(attempts) == 1:
            message = attempts[0]["error"]
        else:
            details = "\n".join(
                f"{attempt['gateway'] or 'Invalid gateway'}: {attempt['error']}"
                for attempt in attempts
            )
            message = f"All SSH gateways failed.\n{details}"
        super().__init__(message)


class CloudError(WatchdogError):
    def __init__(self, operation, reason="request failed", *, oversold_unsupported=False,
                 http_status=None, state_rejected=False):
        super().__init__(f"{operation}: {reason}")
        self.oversold_unsupported = oversold_unsupported
        self.http_status = http_status
        self.state_rejected = state_rejected


class Redactor:
    def __init__(self):
        self.values = []
        self.register(*(os.getenv(key) for key in SECRET_ENV))

    def register(self, *values):
        secrets = set(self.values)
        secrets.update(value for value in values if value)
        self.values = sorted(secrets, key=len, reverse=True)

    def clean(self, value):
        if isinstance(value, str):
            for secret in self.values:
                value = value.replace(secret, "[REDACTED]")
            return ACCESS_KEY.sub("[REDACTED]", SECRET_ASSIGNMENT.sub("[REDACTED]", value))
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, dict):
            return {self.clean(key): "[REDACTED]" if SECRET_KEY.search(key)
                    else self.clean(item) for key, item in value.items()}
        return value


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def read_json(path, default=None, *, object_pairs_hook=None):
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream, object_pairs_hook=object_pairs_hook)
    except FileNotFoundError:
        if default is not None:
            return default
        raise WatchdogError(f"Missing {path.name}") from None
    except (ValueError, RecursionError):
        raise WatchdogError(f"Invalid JSON in {path.name}") from None


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def atomic_text(path, *, mode=None):
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            yield stream
            stream.flush()
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def atomic_json(path, data):
    with atomic_text(path) as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def valid_port(value):
    return type(value) is int and 1 <= value <= 65535


def valid_ssh_user(value):
    return isinstance(value, str) and SSH_USER.fullmatch(value) is not None


def validated_ip(value):
    if not isinstance(value, str):
        return None
    _, scoped, scope = value.partition("%")
    if scoped and not SSH_USER.fullmatch(scope):
        return None
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return None
    return value


@contextmanager
def locked(path, *, blocking=True):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise LockBusy(f"Lock already held for {path.name}") from None
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Instance:
    id: str
    label: str
    mode: str = "smart"
    enabled: bool = True
    ssh_user: str = "root"
    ssh_port: int = 22
    on_start_command: Optional[str] = None


@dataclass(frozen=True)
class Config:
    instances: tuple
    region_id: str = "cn-hangzhou"
    dsw_endpoint: str = "pai-dsw-vpc.cn-hangzhou.aliyuncs.com"
    paistudio_endpoint: str = "pai-vpc.cn-hangzhou.aliyuncs.com"
    parent_quota_id: Optional[str] = None
    dsw_quota_id: Optional[str] = None
    poll_interval_s: int = 90
    restart_cooldown_s: int = 240
    max_consecutive_errors: int = 5
    error_backoff_s: int = 600
    state_dir: Path = Path(DEFAULT_DIR)
    aliyun_cli_config_path: Optional[str] = None
    on_start_command: Optional[str] = None
    sdk_paths: tuple[str, ...] = ()

    @classmethod
    def load(cls, path):
        data = read_json(path)
        if not isinstance(data, dict) or not isinstance(data.get("instances"), list):
            raise WatchdogError("config.json must contain an instances array")
        sdk_paths = data.get("sdk_paths", [])
        if not isinstance(sdk_paths, list) or any(
                not isinstance(path, str) or not path.strip() or "\0" in path
                for path in sdk_paths):
            raise WatchdogError("sdk_paths must be a list of nonempty path strings")
        env_paths = os.getenv("DSW_WATCHDOG_SDK_PATHS")
        if env_paths:
            sdk_paths = env_paths.split(":")
            if any(not path.strip() or "\0" in path for path in sdk_paths):
                raise WatchdogError("DSW_WATCHDOG_SDK_PATHS must contain nonempty paths")
        try:
            instances = tuple(Instance(**item) for item in data["instances"])
            options = {key: value for key, value in data.items() if key != "instances"}
            options["sdk_paths"] = tuple(sdk_paths)
            if "state_dir" in options:
                if not isinstance(options["state_dir"], str) or not options["state_dir"]:
                    raise ValueError
                options["state_dir"] = Path(options["state_dir"]).expanduser()
            config = cls(instances, **options)
        except (TypeError, ValueError):
            raise WatchdogError("Invalid fields in config.json") from None

        names = {}
        for instance in instances:
            if (not isinstance(instance.id, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", instance.id)
                    or not isinstance(instance.label, str) or not instance.label.strip()
                    or not isinstance(instance.mode, str) or instance.mode not in MODES
                    or type(instance.enabled) is not bool or instance.id in names):
                raise WatchdogError("Invalid or duplicate instance configuration")
            if not valid_ssh_user(instance.ssh_user) or not valid_port(instance.ssh_port):
                raise WatchdogError("Invalid instance ssh_user or ssh_port")
            if instance.on_start_command is not None and not isinstance(
                    instance.on_start_command, str):
                raise WatchdogError("Instance on_start_command must be a string or null")
            for name in (instance.id, instance.label):
                if name in names and names[name] != instance.id:
                    raise WatchdogError("An instance label or ID is ambiguous")
                names[name] = instance.id

        for name in ("poll_interval_s", "restart_cooldown_s", "max_consecutive_errors",
                     "error_backoff_s"):
            value = getattr(config, name)
            minimum = 0 if name == "restart_cooldown_s" else 1
            if type(value) is not int or value < minimum:
                raise WatchdogError(f"{name} must be an integer >= {minimum}")
        quota_fields = tuple(name for name in ("parent_quota_id", "dsw_quota_id")
                             if name in options)
        for name in ("region_id", "dsw_endpoint", "paistudio_endpoint", *quota_fields):
            value = getattr(config, name)
            if not isinstance(value, str) or not value.strip():
                raise WatchdogError(f"{name} must be a nonempty string")
        cli_path = config.aliyun_cli_config_path
        if cli_path is not None and (not isinstance(cli_path, str) or not cli_path.strip()):
            raise WatchdogError("aliyun_cli_config_path must be a nonempty string")
        if config.on_start_command is not None and not isinstance(config.on_start_command, str):
            raise WatchdogError("on_start_command must be a string or null")
        return config

    def effective_on_start_command(self, instance: Instance) -> Optional[str]:
        command = instance.on_start_command
        if command is None:
            command = self.on_start_command
        return (command.strip() or None) if command is not None else None

    def resolve(self, name):
        for instance in self.instances:
            if name in (instance.id, instance.label):
                return instance
        raise WatchdogError("No configured instance matches that ID or label")


@contextmanager
def without_proxies():
    previous = {key: os.environ.pop(key) for key in PROXIES if key in os.environ}
    try:
        yield
    finally:
        os.environ.update(previous)


def normal_key(key):
    return key.replace("_", "").lower()


def field(data, *names):
    fields = {normal_key(key): value for key, value in data.items()}
    for name in names:
        value = fields.get(normal_key(name))
        if value is not None:
            return value
    return None


def as_mapping(value):
    if hasattr(value, "to_map"):
        value = value.to_map()
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise ValueError("Expected an API object")
    return value


def nested_field(data, *names):
    for name in names:
        try:
            data = field(as_mapping(data), name)
        except ValueError:
            return None
    return data


def request_rejected(status):
    return type(status) is int and 400 <= status < 500 and status not in (401, 403, 408, 429)


def call_cloud(operation, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except CloudError:
        raise
    except Exception as exc:
        # API messages can echo authorization headers and dynamically issued credentials.
        # Inspect them only to classify explicit rejections.
        code = re.sub(r"[^a-z]", "", str(getattr(exc, "code", "")).lower())
        message = str(getattr(exc, "message", exc)).lower()
        oversold = re.search(r"oversold[_ -]*type|over[_ -]*sold[_ -]*type", message)
        rejected = re.search(
            r"not supported|unsupported|cannot (?:be )?(?:changed?|modif(?:y|ied)|updated?)|"
            r"can not (?:be )?(?:changed?|modif(?:y|ied)|updated?)|"
            r"does not support|not (?:allowed|changeable|modifiable)|"
            r"forbidden to (?:change|modify|update)", message
        )
        explicitly_unsupported = "oversoldtype" in code and any(
            word in code for word in ("unsupported", "notsupport", "notchangeable",
                                      "cannotchange", "notmodifiable", "cannotmodify",
                                      "cannotupdate", "notallowed", "immutable")
        )
        raw_status = getattr(exc, "status_code", None)
        status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
        state_rejected = (
            operation == "UpdateInstance" and not isinstance(exc, OSError)
            and request_rejected(status)
            and (any(word in code for word in ("running", "status", "state", "notstopped",
                                               "mustbestopped"))
                 or re.search(r"\b(?:running|status|state|not stopped|must be stopped)\b",
                              message) is not None)
        )
        if (operation == "UpdateInstance" and not isinstance(exc, OSError)
                and (raw_status is None or (status is not None and 400 <= status < 500
                                            and status not in (408, 429)))
                and (explicitly_unsupported or (oversold and rejected))):
            raise CloudError(operation, "oversold_type change rejected",
                             oversold_unsupported=True, http_status=status,
                             state_rejected=state_rejected) from None
        reason = "request timed out" if isinstance(exc, TimeoutError) else "request failed"
        if status is not None:
            reason += f" (HTTP {status})"
        raise CloudError(operation, reason, http_status=status, state_rejected=state_rejected) \
            from None


class PaiDswClient:
    """Thin adapter for the two generated SDKs. Tests can inject the watchdog client."""

    def __init__(self, config):
        self.config = config
        self.redactor = Redactor()
        self._dsw = None

    def _cli_credentials(self):
        path = (self.config.aliyun_cli_config_path or os.getenv("ALIYUN_CLI_CONFIG_PATH")
                or "~/.aliyun/config.json")
        try:
            config = read_json(Path(path).expanduser(), {})
        except (OSError, RuntimeError, ValueError, WatchdogError):
            return None
        if not isinstance(config, dict):
            return None

        name = config.get("current") or config.get("current_profile") or "default"
        if not isinstance(name, str):
            return None
        profiles = config.get("profiles")
        if isinstance(profiles, list):
            profile = next((item for item in profiles
                            if isinstance(item, dict) and item.get("name") == name), None)
        elif isinstance(profiles, dict):
            profile = profiles.get(name)
        else:
            return None
        if not isinstance(profile, dict):
            return None

        secrets = {}
        for key in ("credentials_uri", "credentials_uri_path", "access_key_id",
                    "access_key_secret", "sts_token", "security_token"):
            value = profile.get(key)
            if isinstance(value, str) and value.strip():
                secrets[key] = value
        self.redactor.register(*secrets.values())

        uri = secrets.get("credentials_uri") or secrets.get("credentials_uri_path")
        if uri:
            return {"type": "credentials_uri", "credentials_uri": uri}
        key_id = secrets.get("access_key_id")
        key_secret = secrets.get("access_key_secret")
        if key_id and key_secret:
            token = secrets.get("sts_token") or secrets.get("security_token")
            settings = {"type": "sts" if token else "access_key",
                        "access_key_id": key_id, "access_key_secret": key_secret}
            if token:
                settings["security_token"] = token
            return settings
        return None

    def _connect(self):
        if self._dsw is not None:
            return
        sdk_paths = []
        for path in self.config.sdk_paths:
            expanded = os.path.expanduser(os.path.expandvars(path))
            if expanded and expanded not in sys.path and expanded not in sdk_paths:
                sdk_paths.append(expanded)
        sys.path[:0] = sdk_paths
        try:
            from alibabacloud_credentials import models as credential_models
            from alibabacloud_credentials.client import Client as CredentialClient
            from alibabacloud_pai_dsw20220101 import models as dsw_models
            from alibabacloud_pai_dsw20220101.client import Client as DswClient
            from alibabacloud_paistudio20220112 import models as studio_models
            from alibabacloud_paistudio20220112.client import Client as StudioClient
            from alibabacloud_tea_openapi.models import Config as OpenApiConfig
            from alibabacloud_tea_util.models import RuntimeOptions
        except ImportError:
            raise CloudError("Aliyun SDK", "required packages are unavailable") from None

        key_id = os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID")
        key_secret = os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        uri = os.getenv("ALIBABA_CLOUD_CREDENTIALS_URI")
        self.redactor.register(key_id, key_secret, uri)
        if key_id and key_secret:
            settings = {"type": "access_key", "access_key_id": key_id,
                        "access_key_secret": key_secret}
        elif uri:
            settings = {"type": "credentials_uri", "credentials_uri": uri}
        else:
            settings = self._cli_credentials()
        credential = (CredentialClient(credential_models.Config(**settings))
                      if settings else CredentialClient())

        studio = StudioClient(OpenApiConfig(credential=credential,
                              region_id=self.config.region_id,
                              endpoint=self.config.paistudio_endpoint))
        dsw = DswClient(OpenApiConfig(credential=credential, region_id=self.config.region_id,
                       endpoint=self.config.dsw_endpoint))
        self._studio, self._dsw = studio, dsw
        self._studio_models, self._dsw_models = studio_models, dsw_models
        self._runtime = RuntimeOptions

    @staticmethod
    def _invoke(method, *, empty_body=False, **values):
        # Generated SDK actions may carry an empty request or headers parameter.
        args = {}
        for name, parameter in inspect.signature(method).parameters.items():
            if name in values:
                args[name] = values[name]
            elif parameter.default is inspect.Parameter.empty:
                raise ValueError("Unsupported Aliyun SDK action signature")
        response = method(**args)
        status = getattr(response, "status_code", None)
        if status is not None and (type(status) is not int or not 200 <= status < 300):
            failure = ValueError("Aliyun returned an unsuccessful HTTP status")
            failure.status_code = status
            raise failure
        if empty_body and response.body is None and status is not None:
            return {}
        body = as_mapping(response.body)
        if field(body, "Success") is False:
            raise ValueError("Aliyun returned an unsuccessful response")
        return body

    def _runtime_options(self):
        return self._runtime(autoretry=False, max_attempts=1,
                             connect_timeout=10000, read_timeout=15000)

    def _dsw_call(self, operation, instance_id, **request_fields):
        with without_proxies():
            self._connect()
            method = getattr(self._dsw, operation + "_with_options")
            args = {"instance_id": instance_id, "headers": {},
                    "runtime": self._runtime_options()}
            if "request" in inspect.signature(method).parameters:
                model = "".join(part.title() for part in operation.split("_")) + "Request"
                args["request"] = getattr(self._dsw_models, model)(**request_fields)
            elif request_fields:
                raise ValueError("SDK action does not accept request fields")
            return self._invoke(method, empty_body=operation != "get_instance", **args)

    def get_instance(self, instance_id):
        body = self._dsw_call("get_instance", instance_id)
        instance = field(body, "Instance", "Data")
        return as_mapping(instance) if instance is not None else body

    def update_instance(self, instance_id, oversold_type=None, start_instance=True,
                        on_start_command=None):
        request_fields = {}
        if oversold_type is not None:
            request_fields["oversold_type"] = oversold_type
        if start_instance is not None:
            request_fields["start_instance"] = start_instance
        if on_start_command:
            with without_proxies():
                self._connect()
            on_start = self._dsw_models.UpdateInstanceRequestUserCommandOnStart(
                content=on_start_command)
            request_fields["user_command"] = self._dsw_models.UpdateInstanceRequestUserCommand(
                on_start=on_start)
        self._dsw_call("update_instance", instance_id, **request_fields)

    def start_instance(self, instance_id):
        self._dsw_call("start_instance", instance_id)

    def list_quota_workloads(self, quota_id, *, status):
        jobs = []
        page = 1
        token = None
        seen_tokens = set()
        with without_proxies():
            self._connect()
            method = self._studio.list_quota_workloads_with_options
            quota_in_path = "quota_id" in inspect.signature(method).parameters
            while True:
                request = self._studio_models.ListQuotaWorkloadsRequest(status=status)
                if not quota_in_path:
                    if not hasattr(request, "quota_id"):
                        raise ValueError("SDK action does not accept a quota ID")
                    request.quota_id = quota_id
                numbered = hasattr(request, "page_number") and hasattr(request, "page_size")
                if numbered:
                    request.page_number, request.page_size = page, 100
                if token is not None:
                    if not hasattr(request, "next_token") or token in seen_tokens:
                        raise ValueError("Invalid quota pagination token")
                    request.next_token = token
                    seen_tokens.add(token)
                body = self._invoke(method, quota_id=quota_id, headers={},
                                    request=request, runtime=self._runtime_options())
                data = field(body, "Data")
                if isinstance(data, Mapping):
                    body = data
                batch = field(body, "Workloads", "QuotaWorkloads", "Items")
                if batch is None and isinstance(data, list):
                    batch = data
                total = field(body, "TotalCount", "Total")
                if batch is None and type(total) is int and total == 0:
                    batch = []
                if (not isinstance(batch, list) or (total is not None
                        and (type(total) is not int or total < 0))):
                    raise ValueError("Invalid quota workload page")
                jobs.extend(as_mapping(job) for job in batch)
                token = field(body, "NextToken") or None
                if token is not None:
                    if not isinstance(token, str) or not batch:
                        raise ValueError("Invalid quota pagination token")
                elif total is not None:
                    if len(jobs) >= total:
                        return jobs
                    if not numbered or not batch:
                        raise ValueError("Incomplete quota workload response")
                elif not numbered or len(batch) < request.page_size:
                    return jobs
                page += 1
                if page > 1000:
                    raise ValueError("Quota pagination did not finish")


def pid_alive(pid_path):
    try:
        pid = read_json(pid_path).get("pid")
        if type(pid) is int and pid > 0:
            try:
                os.kill(pid, 0)
            except PermissionError:
                pass
            return pid
    except (WatchdogError, AttributeError, ProcessLookupError, OverflowError):
        pass
    return None


class Store:
    def __init__(self, path, redactor, clock):
        self.path, self.redactor, self.clock = path, redactor, clock
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state_path = path / "state.json"
        self.status_path = path / "status.json"
        self.endpoints_path = path / "endpoints.json"
        self.event_path = path / "events.jsonl"
        self.pid_path = path / "daemon.pid"
        self.daemon_lock = path / "daemon.lock"
        self.cycle_lock = path / "reconcile.lock"

    def pause_path(self, instance):
        return self.path / f"pause.{instance.id}"

    def pause_lock(self, instance):
        return locked(self.path / f"pause.{instance.id}.lock")

    def paused(self, instance):
        return self.pause_path(instance).exists()

    def set_paused(self, instance, paused):
        with self.pause_lock(instance):
            path = self.pause_path(instance)
            if paused:
                path.touch(mode=0o600, exist_ok=True)
            else:
                path.unlink(missing_ok=True)
            sync_directory(self.path)

    def active_pid(self):
        try:
            with locked(self.daemon_lock, blocking=False):
                return None
        except LockBusy:
            return pid_alive(self.pid_path)

    def load(self):
        state = read_json(self.state_path, {"instances": {}})
        if (not isinstance(state, dict) or not isinstance(state.get("instances"), dict)
                or any(not isinstance(value, dict) for value in state["instances"].values())):
            raise WatchdogError("Invalid structure in state.json")
        return state

    def save(self, state):
        # Reconciliation compares the exact observed command in memory.
        instances = {}
        for instance_id, entry in state["instances"].items():
            published = {key: self.redactor.clean(entry[key])
                         for key in ("vpc_ip", "ssh_user", "on_start_command") if key in entry}
            instances[instance_id] = {**entry, **published}
        atomic_json(self.state_path, {**state, "instances": instances})

    def write_status(self, status):
        atomic_json(self.status_path, self.redactor.clean(status))

    def write_endpoints(self, endpoints):
        atomic_json(self.endpoints_path, self.redactor.clean(endpoints))

    def event(self, event, instance=None, **details):
        record = {"at": utc(self.clock()), "event": event, **details}
        if instance is not None:
            record.update(instance_id=instance.id, label=instance.label)
        self.append_event(record)

    def append_event(self, record):
        payload = json.dumps(self.redactor.clean(record), ensure_ascii=False,
                             allow_nan=False).encode("utf-8") + b"\n"
        with self.event_path.open("a+b") as stream:
            size = stream.tell()
            if size:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    # A terminated writer may leave a partial last record.
                    while size:
                        offset = max(0, size - 4096)
                        stream.seek(offset)
                        tail = stream.read(size - offset)
                        newline = tail.rfind(b"\n")
                        if newline >= 0:
                            size = offset + newline + 1
                            break
                        size = offset
                    stream.truncate(size)
                    os.fsync(stream.fileno())
        if size and size + len(payload) > EVENT_LIMIT:
            os.replace(self.event_path, self.event_path.with_suffix(".jsonl.1"))
            sync_directory(self.path)
        with self.event_path.open("ab") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(self.path)

    def flush_window_event(self, state, *, recovering=False):
        pending = state.get("pending_window_event")
        if pending is None:
            return
        event_id = pending["event_id"]
        if not recovering or not self.has_event(event_id):
            self.append_event(pending)
        del state["pending_window_event"]
        self.save(state)

    def has_event(self, event_id):
        for path in (self.event_path, self.event_path.with_suffix(".jsonl.1")):
            try:
                with path.open("rb") as stream:
                    for line in stream:
                        if not line.endswith(b"\n") or event_id.encode("ascii") not in line:
                            continue
                        try:
                            if json.loads(line).get("event_id") == event_id:
                                return True
                        except (ValueError, AttributeError):
                            continue
            except FileNotFoundError:
                continue
        return False

    def status(self, config):
        status = read_json(self.status_path)
        pid = self.active_pid()
        status["daemon_alive"] = pid is not None
        status["daemon_pid"] = pid
        by_id = {instance.id: instance for instance in config.instances}
        for item in status["instances"]:
            if item["id"] in by_id:
                item["paused"] = self.paused(by_id[item["id"]])
        return status


JOB_FIELDS = {
    "id": ("JobId", "WorkloadId", "Id"),
    "name": ("JobName", "WorkloadName", "DisplayName", "Name"),
    "type": ("JobType", "WorkloadType", "Type"),
    "status": ("Status",),
    "created_at": ("GmtCreate", "CreateTime", "CreationTime"),
}


def endpoint_snapshot(instances, updated_at):
    hosts = {
        item["label"]: {
            "instance_id": item["id"], "label": item["label"],
            "user": item["ssh_user"], "ip": item["vpc_ip"],
            "port": item["ssh_port"], "status": item["status"],
            "oversold_type": item["oversold_type"],
            "ssh_observation": item["ssh_observation"],
            "updated_at": item.get("ip_updated_at") or updated_at,
        }
        for item in instances
    }
    return {"schema_version": 1, "updated_at": updated_at, "hosts": hosts}


class Watchdog:
    def __init__(self, config, client=None, *, clock=time.time, stop=None):
        self.config = config
        self.client = PaiDswClient(config) if client is None else client
        self.clock = clock
        self.stop = threading.Event() if stop is None else stop
        self.redactor = self.client.redactor if isinstance(self.client, PaiDswClient) else Redactor()

    @cached_property
    def store(self):
        return Store(self.config.state_dir, self.redactor, self.clock)

    def _queue(self):
        if self.config.parent_quota_id is None:
            raise CloudError("ListQuotaWorkloads", "set parent_quota_id in the watchdog config")
        raw = self.client.list_quota_workloads(self.config.parent_quota_id, status="Enqueued")
        if not isinstance(raw, list):
            raise ValueError("Invalid parent quota workload list")
        jobs = []
        for job in raw:
            job = as_mapping(job)
            jobs.append({key: value for key, names in JOB_FIELDS.items()
                         if isinstance(value := field(job, *names), (str, int))})
        return {"quota_id": self.config.parent_quota_id,
                "enqueued_count": len(jobs), "enqueued_jobs": self.redactor.clean(jobs)}

    def _instance_response(self, instance):
        return as_mapping(self.client.get_instance(instance.id))

    def _instance_details(self, data, status):
        oversold = field(data, "OversoldType")
        if not isinstance(status, str) or not status:
            raise ValueError("Instance response is missing Status")
        if oversold is not None and not isinstance(oversold, str):
            raise ValueError("Invalid OversoldType")
        resource = self.redactor.clean(field(data, "RequestedResource"))
        content = nested_field(data, "UserCommand", "OnStart", "Content")
        on_start = content if isinstance(content, str) and content else None
        command_id = field(data, "UserCommandId")
        command_id = self.redactor.clean(command_id) if isinstance(command_id, str) else None
        return oversold, resource, on_start, command_id

    def _observe(self, instance):
        data = self._instance_response(instance)
        status = field(data, "Status")
        oversold, resource, on_start, command_id = self._instance_details(data, status)
        vpc_ip = validated_ip(nested_field(data, "UserVpc", "Ip"))
        return status, oversold, resource, vpc_ip, on_start, command_id

    def _window(self, state, entry, instance, open_now):
        was_open = entry.get("guaranteed_window_open", False)
        if open_now == was_open:
            return
        entry["guaranteed_window_open"] = open_now
        if open_now:
            state["pending_window_event"] = {
                "at": utc(self.clock()), "event": "guaranteed_window_opened",
                "event_id": uuid.uuid4().hex, "instance_id": instance.id,
                "label": self.redactor.clean(instance.label),
            }
            self.store.save(state)
            self.store.flush_window_event(state)

    def _cooling_down(self, entry):
        last = entry.get("last_restart_ts")
        return last is not None and self.clock() < last + self.config.restart_cooldown_s

    def _start_as_is(self, instance, entry, desired_on_start):
        current = entry.get("on_start_command")
        # An ID alone means DSW has a command whose content we cannot compare.
        if (desired_on_start is not None and current != desired_on_start
                and (current is not None or not entry.get("user_command_id"))):
            try:
                call_cloud("UpdateInstance", self.client.update_instance, instance.id,
                           oversold_type=None, start_instance=True,
                           on_start_command=desired_on_start)
                return
            except CloudError as exc:
                # A timeout or server error may mean the instance was already started.
                if not (exc.state_rejected or exc.oversold_unsupported
                        or request_rejected(exc.http_status)):
                    raise
                if self.stop.is_set():
                    raise
                self.store.event("onstart_restart_fallback", instance, level="warning",
                                 error=str(exc))
        call_cloud("StartInstance", self.client.start_instance, instance.id)

    def _restart(self, state, entry, instance, oversold, *, dry_run, fallback=False):
        action = {None: "restart_as_is", GUARANTEED: "restart_guaranteed",
                  OVERSOLD: "restart_oversold"}[oversold]
        with self.store.pause_lock(instance):
            if self.store.paused(instance):
                return "paused"
            if self.stop.is_set():
                return "shutdown_requested"
            if self._cooling_down(entry):
                return "cooldown"
            if dry_run:
                return "dry_run_" + action

            # Persist the attempt before sending it. A crash or timeout is ambiguous.
            entry["last_restart_ts"] = self.clock()
            entry["last_action"] = "restart_requested"
            self.store.save(state)
            self.store.event("restart_requested", instance, action=action, oversold_type=oversold)
            if self.stop.is_set():
                return "shutdown_requested"
            desired = self.config.effective_on_start_command(instance)
            if oversold is None:
                self._start_as_is(instance, entry, desired)
            else:
                command = {"on_start_command": desired} if desired is not None else {}
                try:
                    call_cloud("UpdateInstance", self.client.update_instance, instance.id,
                               oversold, True, **command)
                except CloudError as exc:
                    if not (fallback and exc.oversold_unsupported and not self.stop.is_set()):
                        raise
                    self.store.event("oversold_type_fallback", instance, level="warning",
                                     message="UpdateInstance rejected the oversold_type change")
                    entry["last_restart_ts"] = self.clock()
                    self.store.save(state)
                    if self.stop.is_set():
                        return "shutdown_requested"
                    self._start_as_is(instance, entry, desired)
                    action = "restart_fallback_as_is"
            entry["restart_count"] = entry.get("restart_count", 0) + 1
            entry["last_action"] = action
            self.store.save(state)
            self.store.event("restart_succeeded", instance, action=action)
            return action

    def _action(self, state, entry, instance, status, parent, queue_error, *, dry_run):
        if status not in RESTARTABLE:
            return "observe"
        if not instance.enabled:
            return "disabled"
        if self.store.paused(instance):
            return "paused"
        if self._cooling_down(entry):
            return "cooldown"
        if instance.mode == "restart_as_is":
            oversold, fallback = None, False
        else:
            if queue_error is not None:
                raise queue_error
            blocked = parent["enqueued_count"] > 0
            if blocked and instance.mode == "guaranteed_only":
                return "waiting_parent_queue_clear"
            oversold = OVERSOLD if blocked else GUARANTEED
            fallback = instance.mode == "smart" and not blocked
        return self._restart(state, entry, instance, oversold, dry_run=dry_run, fallback=fallback)

    def _error(self, state, entry, instance, error, *, dry_run):
        entry["last_action"] = "error"
        entry["last_error"] = self.redactor.clean(str(error))
        if not dry_run:
            entry["consecutive_errors"] = entry.get("consecutive_errors", 0) + 1
            if entry["consecutive_errors"] >= self.config.max_consecutive_errors:
                entry["backoff_until"] = self.clock() + self.config.error_backoff_s
            self.store.save(state)
        self.store.event("error", instance, error=entry["last_error"])
        if not dry_run and "backoff_until" in entry:
            self.store.event("circuit_breaker_opened", instance,
                             consecutive_errors=entry["consecutive_errors"],
                             retry_at=utc(entry["backoff_until"]))

    def _reconcile(self, state, instance, parent, queue_error, *, dry_run):
        observed = state["instances"].setdefault(instance.id, {})
        observed.update(ssh_user=instance.ssh_user, ssh_port=instance.ssh_port)
        observed.setdefault("vpc_ip", None)
        observed.setdefault("on_start_command", None)
        observed.setdefault("user_command_id", None)
        entry = observed.copy() if dry_run else observed
        open_now = False
        ssh_observation = {"live": False, "status": None, "ip": None, "observed_at": None}
        if entry.get("backoff_until", 0) > self.clock():
            entry = {**entry, "last_action": "circuit_breaker_backoff"}
        else:
            previous = entry.get("status")
            try:
                data = call_cloud("GetInstance", self._instance_response, instance)
                status = field(data, "Status")
                vpc_ip = validated_ip(nested_field(data, "UserVpc", "Ip"))
                clean_status = self.redactor.clean(status) if isinstance(status, str) else None
                ssh_observation = {"live": True, "status": clean_status, "ip": vpc_ip,
                                   "observed_at": utc(self.clock())}
                oversold, resource, on_start, command_id = call_cloud(
                    "GetInstance", self._instance_details, data, status)
                previous_ip = validated_ip(entry.get("vpc_ip"))
                observation = {"status": clean_status,
                               "oversold_type": self.redactor.clean(oversold),
                               "requested_resource": resource,
                               "vpc_ip": vpc_ip if vpc_ip is not None else previous_ip,
                               "on_start_command": on_start, "user_command_id": command_id}
                if vpc_ip is not None:
                    observation["ip_updated_at"] = utc(self.clock())
                    if previous_ip is not None and previous_ip != vpc_ip:
                        self.store.event("endpoint_ip_changed", instance, previous_ip=previous_ip,
                                         ip=vpc_ip, port=instance.ssh_port, status=status)
                entry.update(observation)
                if dry_run:
                    observed.update(observation)
                if status != previous:
                    self.store.event("status_changed", instance, previous_status=previous,
                                     status=status)
                if instance.mode == "smart" and status == "Running" and oversold == OVERSOLD:
                    if queue_error is not None and instance.enabled:
                        raise queue_error
                    open_now = parent["enqueued_count"] == 0
                    if queue_error is None:
                        self._window(state, observed, instance, open_now)
                else:
                    self._window(state, observed, instance, False)
                action = self._action(state, entry, instance, status, parent, queue_error,
                                      dry_run=dry_run)
            except CloudError as exc:
                self._error(state, entry, instance, exc, dry_run=dry_run)
            else:
                if action in ("paused", "cooldown", "waiting_parent_queue_clear"):
                    self.store.event(action, instance)
                entry["last_action"] = action
                if not dry_run and action != "cooldown":
                    entry.update(last_error=None, consecutive_errors=0)
                    entry.pop("backoff_until", None)

        last_restart = entry.get("last_restart_ts")
        return {
            "id": instance.id, "label": instance.label, "mode": instance.mode,
            "enabled": instance.enabled, "paused": self.store.paused(instance),
            "status": entry.get("status"), "oversold_type": entry.get("oversold_type"),
            "requested_resource": entry.get("requested_resource"),
            "vpc_ip": entry.get("vpc_ip"), "ssh_user": instance.ssh_user,
            "ssh_port": instance.ssh_port, "on_start_command": entry.get("on_start_command"),
            "user_command_id": entry.get("user_command_id"),
            "last_action": entry.get("last_action"),
            "last_restart_at": utc(last_restart) if last_restart is not None else None,
            "restart_count": entry.get("restart_count", 0), "guaranteed_window_open": open_now,
            "consecutive_errors": entry.get("consecutive_errors", 0),
            "last_error": entry.get("last_error"),
            "ssh_observation": ssh_observation,
            "ip_updated_at": observed.get("ip_updated_at"),
        }

    def discover(self, *, publish_endpoints=False):
        lock = locked(self.store.cycle_lock) if publish_endpoints else nullcontext()
        with lock:
            instances, errors = [], []
            for instance in self.config.instances:
                status = ip = oversold = observed_at = None
                try:
                    data = call_cloud("GetInstance", self._instance_response, instance)
                    status = field(data, "Status")
                    if not isinstance(status, str) or not status:
                        status = None
                        raise CloudError("GetInstance", "Instance response is missing Status")
                except CloudError as exc:
                    errors.append({"instance_id": instance.id, "label": instance.label,
                                   "error": str(exc)})
                else:
                    ip = validated_ip(nested_field(data, "UserVpc", "Ip"))
                    oversold = field(data, "OversoldType")
                    observed_at = utc(self.clock())
                instances.append({
                    "id": instance.id, "label": instance.label, "ssh_user": instance.ssh_user,
                    "ssh_port": instance.ssh_port, "vpc_ip": ip, "status": status,
                    "oversold_type": oversold if isinstance(oversold, str) else None,
                    "ip_updated_at": observed_at if ip is not None else None,
                    "ssh_observation": {"live": observed_at is not None, "status": status,
                                        "ip": ip, "observed_at": observed_at},
                })
            snapshot = endpoint_snapshot(instances, utc(self.clock()))
            if publish_endpoints:
                self.store.write_endpoints(snapshot)
            return self.redactor.clean({**snapshot, "errors": errors})

    def tick(self, *, dry_run=False, daemon_pid=None):
        with locked(self.store.cycle_lock):
            state = self.store.load()
            self.store.flush_window_event(state, recovering=True)
            queue_error = None
            try:
                parent = call_cloud("ListQuotaWorkloads", self._queue)
            except CloudError as exc:
                queue_error = exc
                parent = {"quota_id": self.config.parent_quota_id,
                          "enqueued_count": None, "enqueued_jobs": None}
                self.store.event("parent_queue_error", error=str(exc))
            instances = []
            for instance in self.config.instances:
                if self.stop.is_set():
                    return None
                item = self._reconcile(state, instance, parent, queue_error, dry_run=dry_run)
                instances.append(item)
                self.store.save(state)
            if daemon_pid is None:
                daemon_pid = self.store.active_pid()
            updated_at = utc(self.clock())
            endpoints = None if dry_run else endpoint_snapshot(instances, updated_at)
            for item in instances:
                item.pop("ssh_observation")
                item.pop("ip_updated_at")
            status = self.redactor.clean({
                "updated_at": updated_at, "daemon_pid": daemon_pid,
                "daemon_alive": daemon_pid is not None, "dry_run": dry_run,
                "parent_quota": parent, "instances": instances,
            })
            self.store.write_status(status)
            if endpoints is not None:
                self.store.write_endpoints(endpoints)
            return status

    def switch_guaranteed(self, instance, *, force=False):
        with locked(self.store.cycle_lock):
            state = self.store.load()
            self.store.flush_window_event(state, recovering=True)
            if not instance.enabled or self.store.paused(instance):
                raise WatchdogError("switch-guaranteed requires an enabled, unpaused instance")
            entry = state["instances"].setdefault(instance.id, {})
            if entry.get("backoff_until", 0) > self.clock():
                raise WatchdogError("switch-guaranteed is blocked by the circuit breaker")
            try:
                status, *_ = call_cloud("GetInstance", self._observe, instance)
                if status not in RESTARTABLE:
                    raise WatchdogError("switch-guaranteed requires a Stopped or Failed instance")
                if not force:
                    parent = call_cloud("ListQuotaWorkloads", self._queue)
                    if parent["enqueued_count"]:
                        raise WatchdogError("Parent quota has Enqueued workloads")
                action = self._restart(state, entry, instance, GUARANTEED, dry_run=False)
            except CloudError as exc:
                self._error(state, entry, instance, exc, dry_run=False)
                raise
            if action != "restart_guaranteed":
                self.store.event(action, instance, source="switch-guaranteed")
                raise WatchdogError(f"switch-guaranteed skipped ({action})")
            entry.update(consecutive_errors=0, last_error=None, guaranteed_window_open=False)
            entry.pop("backoff_until", None)
            self.store.save(state)
            return action

    def configure_onstart(self, instances, *, dry_run=False, allow_running_rebuild=False):
        with locked(self.store.cycle_lock):
            return [self._configure_onstart(instance, dry_run=dry_run,
                                            allow_running_rebuild=allow_running_rebuild)
                    for instance in instances]

    def _configure_onstart(self, instance, *, dry_run, allow_running_rebuild):
        result = {"id": instance.id, "label": instance.label, "user_command_id": None}
        desired = self.config.effective_on_start_command(instance)
        if desired is None:
            return {**result, "action": "skipped_not_configured"}
        try:
            status, _, _, _, current, command_id = call_cloud("GetInstance", self._observe, instance)
        except CloudError as exc:
            return {**result, "action": "error", "error": str(exc)}
        result.update(status=status, user_command_id=command_id)
        if current == desired:
            return {**result, "action": "already_configured"}
        if status not in RESTARTABLE and not allow_running_rebuild:
            reason = ("instance is active; pass --allow-running-rebuild to apply immediately "
                      "(triggers pod rebuild)")
        elif dry_run:
            return {**result, "action": "dry_run_update_onstart"}
        else:
            try:
                call_cloud("UpdateInstance", self.client.update_instance, instance.id,
                           oversold_type=None, start_instance=False, on_start_command=desired)
            except CloudError as exc:
                if not (exc.state_rejected or
                        (status == "Running" and exc.http_status in (400, 409, 422))):
                    return {**result, "action": "error", "error": str(exc)}
                reason = str(exc)
            else:
                self.store.event("onstart_configured", instance, status=status)
                return {**result, "action": "updated"}
        if not dry_run:
            self.store.event("onstart_update_deferred", instance, status=status, reason=reason)
        return {**result, "action": "deferred_until_next_restart", "reason": reason}

    def daemon(self, *, dry_run=False):
        pid = os.getpid()
        with locked(self.store.daemon_lock, blocking=False):
            handlers = {}
            try:
                for signum in (signal.SIGTERM, signal.SIGINT):
                    handlers[signum] = signal.signal(signum, self._request_stop)
                atomic_json(self.store.pid_path, {"pid": pid, "started_at": utc(self.clock())})
                while not self.stop.is_set():
                    self.tick(dry_run=dry_run, daemon_pid=pid)
                    self.stop.wait(self.config.poll_interval_s)
            finally:
                try:
                    self.store.pid_path.unlink(missing_ok=True)
                    sync_directory(self.store.path)
                    with locked(self.store.cycle_lock):
                        if self.store.status_path.exists():
                            status = read_json(self.store.status_path)
                            status.update(daemon_alive=False, daemon_pid=None)
                            self.store.write_status(status)
                finally:
                    for signum, handler in handlers.items():
                        signal.signal(signum, handler)

    def _request_stop(self, _signum, _frame):
        self.stop.set()


def show_status(status, as_json):
    if as_json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return
    parent = status["parent_quota"]
    queued = parent["enqueued_count"]
    daemon = f"PID {status['daemon_pid']}" if status["daemon_alive"] else "inactive"
    print(f"{status['updated_at']}  daemon={daemon}  parent={parent['quota_id']}  "
          f"enqueued={queued if queued is not None else 'unknown'}")
    rows = [("INSTANCE", "STATUS", "OVERSOLD TYPE", "ACTION", "RESTARTS", "WINDOW")]
    for item in status["instances"]:
        action = "paused" if item["paused"] else item["last_action"]
        rows.append((item["label"], item["status"] or "-", item["oversold_type"] or "-",
                     action or "-", str(item["restart_count"]),
                     "open" if item["guaranteed_window_open"] else "-"))
    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def parse_gateway(target, default_port):
    user, at, host = target.rpartition("@")
    if at and (not valid_ssh_user(user) or target.startswith("-")):
        raise WatchdogError("Invalid SSH gateway")
    separator, port = "", ""
    if host.startswith("["):
        match = re.fullmatch(r"\[([^\]]+)\](:([^:]*))?", host)
        if match is None or ":" not in match[1] or not validated_ip(match[1]):
            raise WatchdogError("Invalid SSH gateway")
        host, separator, port = match[1], match[2], match[3]
    elif host.count(":") > 1:
        if not validated_ip(host):
            raise WatchdogError("Invalid SSH gateway")
    else:
        host, separator, port = host.partition(":")
        if host.startswith("-") or not SSH_GATEWAY.fullmatch(host):
            raise WatchdogError("Invalid SSH gateway")
    if separator and not re.fullmatch(r"[0-9]{1,5}", port):
        raise WatchdogError("Gateway port must be in 1..65535")
    port = int(port) if separator else default_port
    if not valid_port(port):
        raise WatchdogError("Gateway port must be in 1..65535")
    return user + at + host, port


def fetch_remote_endpoints(target, port, remote_path, *, ssh_timeout, profile_mode):
    if not remote_path.strip() or remote_path.startswith("-") or "\0" in remote_path:
        raise WatchdogError("Invalid remote endpoints path")
    command = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={ssh_timeout}"]
    if profile_mode:
        command += ["-o", "StrictHostKeyChecking=yes", "-o", "CheckHostIP=no",
                    "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no"]
    else:
        command += ["-o", "StrictHostKeyChecking=accept-new"]
    command += ["-p", str(port), target, "--", f"cat {shlex.quote(remote_path)}"]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=ssh_timeout + 5)
    except subprocess.TimeoutExpired:
        raise WatchdogError("Endpoint fetch over SSH timed out") from None
    except OSError:
        raise WatchdogError("Could not run SSH to fetch endpoints") from None
    except UnicodeError:
        raise WatchdogError("SSH gateway returned invalid endpoint JSON") from None
    if result.returncode:
        raise WatchdogError(f"Endpoint fetch over SSH failed (exit {result.returncode})")
    try:
        endpoints = json.loads(result.stdout, object_pairs_hook=(
            unique_json_object if profile_mode else None))
    except (ValueError, RecursionError):
        raise WatchdogError("SSH gateway returned invalid endpoint JSON") from None
    hosts = endpoint_hosts(endpoints)
    if endpoints.get("live") is False or (hosts and all(
            isinstance(entry, dict) and isinstance(entry.get("ssh_observation"), dict)
            and entry["ssh_observation"].get("live") is False for entry in hosts.values())):
        raise WatchdogError("SSH gateway returned non-live endpoint JSON")
    return endpoints


def fetch_endpoints(args):
    profile_mode = getattr(args, "ssh_profile", None) is not None
    if args.endpoints_file is not None:
        return read_json(Path(args.endpoints_file).expanduser(), object_pairs_hook=(
            unique_json_object if profile_mode else None)), None, []
    if type(args.ssh_timeout) is not int or not 1 <= args.ssh_timeout <= 120:
        raise WatchdogError("SSH timeout must be in 1..120 seconds")
    attempts = []
    for group in args.gateway:
        for spec in group.split(","):
            target, separator, remote_path = spec.partition("=")
            target = target.strip(" \t")
            attempt = {"gateway": None, "error": None}
            attempts.append(attempt)
            try:
                ssh_target, port = parse_gateway(target, args.gateway_port)
                attempt["gateway"] = target
                endpoints = fetch_remote_endpoints(
                    ssh_target, port, remote_path if separator else args.remote_endpoints,
                    ssh_timeout=args.ssh_timeout, profile_mode=profile_mode)
            except WatchdogError as exc:
                attempt["error"] = str(exc)
            else:
                return endpoints, target, attempts
    raise GatewayFetchError(attempts)


def endpoint_hosts(endpoints):
    if not isinstance(endpoints, dict) or not isinstance(endpoints.get("hosts"), dict):
        raise WatchdogError("Endpoint JSON must contain a hosts object")
    return endpoints["hosts"]


def validate_hosts(endpoints, *, include_non_running):
    hosts, skipped = {}, []
    for label, entry in endpoint_hosts(endpoints).items():
        if not isinstance(entry, dict):
            reason = "invalid_entry"
        elif not include_non_running and entry.get("status") != "Running":
            reason = "not_running"
        elif entry.get("ip") in (None, ""):
            reason = "missing_ip"
        elif (ip := validated_ip(entry["ip"])) is None:
            reason = "invalid_ip"
        elif not valid_port(port := entry.get("port", 22)):
            reason = "invalid_port"
        elif "user" in entry and not valid_ssh_user(entry["user"]):
            reason = "invalid_user"
        else:
            hosts[label] = (entry.get("user"), ip, port)
            continue
        skipped.append({"label": label, "reason": reason})
    return hosts, skipped


@dataclass(frozen=True)
class SshProfileInstance:
    instance_id: str
    label: str
    slug: str
    user: str
    allowed_ports: tuple


def profile_path(value, name):
    def safe(path):
        return all(char.isprintable() and char not in "\"'" for char in path)

    if not isinstance(value, str) or not value.strip() or not safe(value):
        raise WatchdogError(f"Invalid SSH profile {name}")
    try:
        expanded = Path(value).expanduser().absolute()
        resolved = expanded.resolve()
    except RuntimeError:
        raise WatchdogError(f"Invalid SSH profile {name}") from None
    if not safe(str(resolved)):
        raise WatchdogError(f"Invalid SSH profile {name}")
    if name == "known_hosts_path":
        cpfs = Path("/mnt/cpfs")
        if expanded.is_relative_to(cpfs) or resolved.is_relative_to(cpfs.resolve()):
            raise WatchdogError("SSH profile known_hosts_path must be local")
        if "${" in str(resolved):
            raise WatchdogError("SSH profile known_hosts_path cannot contain SSH environment tokens")
    return resolved


@dataclass(frozen=True)
class SshProfile:
    config_path: Path
    known_hosts_path: Path
    state_path: Path
    alias_suffix: str
    instances: tuple

    @classmethod
    def load(cls, path):
        data = read_json(path, object_pairs_hook=unique_json_object)
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1):
            raise WatchdogError("SSH profile version must be the integer 1")
        suffix = data.get("alias_suffix", ".pai-dsw.internal")
        if not isinstance(suffix, str) or not SSH_ALIAS_SUFFIX.fullmatch(suffix):
            raise WatchdogError("Invalid SSH profile alias_suffix")
        entries = data.get("instances")
        if not isinstance(entries, list) or not entries:
            raise WatchdogError("SSH profile instances must be a non-empty list")
        instances, ids, labels, slugs = [], set(), set(), set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise WatchdogError("Invalid SSH profile instance")
            instance_id, label, slug, user = (entry.get(key) for key in
                                               ("instance_id", "label", "slug", "user"))
            ports = entry.get("allowed_ports", [22])
            if not isinstance(instance_id, str) or not SSH_INSTANCE_ID.fullmatch(instance_id):
                raise WatchdogError("Invalid SSH profile instance_id")
            if not isinstance(label, str) or not label.strip():
                raise WatchdogError("Invalid SSH profile label")
            if not isinstance(slug, str) or not SSH_SLUG.fullmatch(slug):
                raise WatchdogError("Invalid SSH profile slug")
            if not valid_ssh_user(user):
                raise WatchdogError("Invalid SSH profile user")
            if not isinstance(ports, list) or not ports or not all(map(valid_port, ports)):
                raise WatchdogError("Invalid SSH profile allowed_ports")
            if instance_id in ids or label in labels or slug.casefold() in slugs:
                raise WatchdogError("SSH profile instance IDs, labels, and slugs must be unique")
            ids.add(instance_id)
            labels.add(label)
            slugs.add(slug.casefold())
            instances.append(SshProfileInstance(instance_id, label, slug, user, tuple(ports)))
        config_path = profile_path(data.get("ssh_config_path"), "ssh_config_path")
        known_hosts_path = profile_path(data.get("known_hosts_path"), "known_hosts_path")
        state_path = profile_path(data.get("state_path"), "state_path")
        return cls(config_path, known_hosts_path, state_path, suffix,
                   tuple(sorted(instances, key=lambda instance: instance.slug)))


def valid_ssh_key_blob(key_type, blob):
    fields = []
    while blob and len(fields) < 3:
        size = int.from_bytes(blob[:4], "big")
        if len(blob) < 4 + size:
            return False
        fields.append(blob[4:4 + size])
        blob = blob[4 + size:]
    if blob or not fields or fields[0] != key_type:
        return False
    material = fields[1:]
    if key_type == b"ssh-ed25519":
        return len(material) == 1 and len(material[0]) == 32
    if key_type == b"ecdsa-sha2-nistp256":
        if len(material) != 2 or material[0] != b"nistp256":
            return False
        point = material[1]
        return ((len(point) == 65 and point[0] == 4)
                or (len(point) == 33 and point[0] in (2, 3)))
    # RSA encodes the public exponent and modulus as positive mpints.
    return len(material) == 2 and all(part and part[0] < 128 and any(part) for part in material)


def pinned_fingerprints(path, aliases):
    fingerprints = {alias.encode("ascii"): set() for alias in aliases}
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return {}
    with stream:
        for line in stream:
            fields = SSH_KEY_SEPARATOR.split(line.strip(b" \t\r\n"), maxsplit=3)
            # Exact aliases exclude markers, patterns, hashed hosts, and lists of hosts.
            if len(fields) < 3 or fields[0] not in fingerprints or fields[1] not in SSH_KEY_TYPES:
                continue
            alias, key_type, encoded = fields[:3]
            try:
                blob = base64.b64decode(encoded, validate=True)
            except binascii.Error:
                continue
            if valid_ssh_key_blob(key_type, blob):
                digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
                fingerprints[alias].add(f"SHA256:{digest}")
    return {alias.decode("ascii"): sorted(keys) for alias, keys in fingerprints.items()}


def evaluate_ssh_instance(instance, entry, alias, fingerprints):
    obs = entry.get("ssh_observation") if isinstance(entry, dict) else None
    if not isinstance(obs, dict) or obs.get("live") is not True:
        obs = {}
    ip = validated_ip(obs.get("ip"))
    observed_at = obs.get("observed_at")
    if not isinstance(observed_at, str) or not observed_at.strip():
        observed_at = None
    port = entry.get("port") if isinstance(entry, dict) else None
    port = port if valid_port(port) else None
    if not isinstance(entry, dict):
        reason = "denied_missing_entry"
    elif entry.get("instance_id") != instance.instance_id:
        reason = "denied_instance_mismatch"
    elif observed_at is None:
        reason = "denied_stale_observation"
    elif obs.get("status") != "Running":
        reason = "denied_not_running"
    elif ip is None:
        reason = "denied_missing_ip"
    elif port not in instance.allowed_ports:
        reason = "denied_port_not_allowed"
    elif not fingerprints:
        reason = "denied_missing_key"
    else:
        reason = None
    return {"instance_id": instance.instance_id, "label": instance.label, "slug": instance.slug,
            "status": "denied" if reason else "active", "reason": reason, "ip": ip, "port": port,
            "observed_at": observed_at, "host_key_alias": f"revoked.{alias}" if reason else alias,
            "fingerprints": fingerprints}


def ssh_host_block(host, alias, known_hosts, *options):
    return "\n".join([f"Host {host}", *(f"    {option}" for option in options),
                      f"    HostKeyAlias {alias}", f"    UserKnownHostsFile {known_hosts}",
                      "    GlobalKnownHostsFile /dev/null", "    KnownHostsCommand none",
                      "    StrictHostKeyChecking yes",
                      "    CheckHostIP no", "    UpdateHostKeys no", "    VerifyHostKeyDNS no", ""])


def render_ssh_config(profile, instances, revoked_ips):
    known_hosts = str(profile.known_hosts_path).replace("\\", "\\\\").replace("%", "%%")
    if " " in known_hosts:
        known_hosts = f'"{known_hosts}"'
    aliases, raw_ips = [], {}
    for instance, item in zip(profile.instances, instances):
        alias = item["host_key_alias"]
        if item["status"] == "active":
            ip, port = item["ip"], item["port"]
            hostname = ip.replace("%", "%%")  # HostName expands OpenSSH tokens.
            aliases.append(ssh_host_block(instance.slug, alias, known_hosts,
                                          f"HostName {hostname}", f"User {instance.user}",
                                          f"Port {port}"))
            raw_ips[ip] = ssh_host_block(ip, alias, known_hosts)
        else:
            aliases.append(ssh_host_block(instance.slug, alias, "/dev/null"))
    deny_ips = [ssh_host_block(ip, f"revoked-ip{profile.alias_suffix}", "/dev/null")
                for ip in revoked_ips]
    blocks = [*aliases, *(raw_ips[ip] for ip in sorted(raw_ips)), *deny_ips]
    return "\n".join([SSH_CONFIG_HEADER, "", *blocks])


def private_file(path):
    try:
        return stat.S_IMODE(path.stat().st_mode) == 0o600
    except FileNotFoundError:
        return False


def write_text(path, content, mode):
    with atomic_text(path, mode=mode) as stream:
        stream.write(content)


def sync_ssh_profile(args, profile, endpoints, profile_file):
    entries = endpoint_hosts(endpoints)
    agents_path = Path(args.agents_file).expanduser().resolve(strict=True)
    lock_path = profile.state_path.with_name(profile.state_path.name + ".lock")
    outputs = {profile.config_path, profile.state_path, lock_path.resolve(), agents_path}
    inputs = {profile.known_hosts_path, profile_file.resolve(),
              (Path.home() / ".ssh" / "known_hosts").resolve()}
    if args.endpoints_file is not None:
        inputs.add(Path(args.endpoints_file).expanduser().resolve())
    if len(outputs) != 4 or outputs & inputs:
        raise WatchdogError("SSH profile sync requires distinct input and output paths")

    aliases = [instance.instance_id + profile.alias_suffix for instance in profile.instances]
    keys = pinned_fingerprints(profile.known_hosts_path, aliases)
    instances, hosts, skipped, active_ips = [], {}, [], set()
    addresses = set()
    for instance, alias in zip(profile.instances, aliases):
        item = evaluate_ssh_instance(instance, entries.get(instance.label), alias, keys.get(alias, []))
        instances.append(item)
        if item["reason"] is not None:
            skipped.append({"label": instance.label, "reason": item["reason"]})
            continue
        ip = item["ip"]
        address = ipaddress.ip_address(ip.lower())
        if address in addresses:
            raise WatchdogError(f"Multiple active SSH profile instances claim IP {ip}")
        addresses.add(address)
        hosts[instance.label] = (instance.user, ip, item["port"])
        active_ips.add(ip)

    if not args.dry_run:
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with nullcontext() if args.dry_run else locked(lock_path):
        state = read_json(profile.state_path, {"issued_ips": []}, object_pairs_hook=unique_json_object)
        issued = state.get("issued_ips") if isinstance(state, dict) else None
        if not isinstance(issued, list) or any(validated_ip(ip) is None for ip in issued):
            raise WatchdogError("Invalid SSH sync state issued_ips")
        try:
            with profile.config_path.open(encoding="utf-8", newline="") as stream:
                previous_config = stream.read()
        except FileNotFoundError:
            previous_config = ""
        issued_ips = set(issued)
        if previous_config.startswith(SSH_CONFIG_HEADER + "\n"):
            # Recover IPs published by a run interrupted between config and state replacement.
            for line in previous_config.splitlines():
                if line.startswith("Host ") and (ip := validated_ip(line[5:])) is not None:
                    issued_ips.add(ip)
        revoked_ips = sorted(issued_ips - active_ips)
        config = render_ssh_config(profile, instances, revoked_ips)
        new_state = {"issued_ips": sorted(issued_ips | active_ips)}
        ssh_config_changed = config != previous_config or not private_file(profile.config_path)
        state_changed = new_state != state or not private_file(profile.state_path)
        with update_agents_md(args, hosts, skipped) as result:
            if not args.dry_run:
                if ssh_config_changed:
                    profile.config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    write_text(profile.config_path, config, 0o600)
                if state_changed:
                    write_text(profile.state_path, json.dumps(new_state) + "\n", 0o600)
        result["ssh_sync"] = {"ssh_config_changed": ssh_config_changed, "state_changed": state_changed,
                              "active_count": len(hosts), "revoked_ips": revoked_ips,
                              "instances": instances}
        return result


@contextmanager
def update_agents_md(args, hosts, skipped):
    """Plan Markdown changes and apply them after the caller commits SSH protection."""
    agents_file = Path(args.agents_file).expanduser()
    path = agents_file.resolve(strict=True)
    with path.open(encoding="utf-8", newline="") as stream:
        mode = stat.S_IMODE(os.fstat(stream.fileno()).st_mode)
        lines = stream.readlines()

    changes, unchanged, matched = [], [], set()
    for index, original in enumerate(lines):
        line = original.rstrip("\r\n")
        match = SSH_LINE.fullmatch(line)
        if match is None or match["label"] not in hosts:
            continue
        label = match["label"]
        matched.add(label)
        new_user, new_ip, new_port = hosts[label]
        old_user, old_ip = match["user"], match["ip"]
        old_port = int(match["port"]) if match["port"] is not None else 22
        new_user = new_user if new_user is not None else old_user
        if (old_user, old_ip, old_port) == (new_user, new_ip, new_port):
            unchanged.append(label)
            continue

        old_endpoint = f"{old_user}@{old_ip}{match['port_part'] or ''}"
        port_part = f" -p {new_port}" if match["port_part"] or new_port != 22 else ""
        new_endpoint = f"{new_user}@{new_ip}{port_part}"
        tail = match["tail"]
        comment = re.fullmatch(r"(\s+)(#.*)", tail)
        if comment:
            space, content = comment.groups()
            tail = " " * max(2, len(space) + len(old_endpoint) - len(new_endpoint)) + content
        lines[index] = match["prefix"] + new_endpoint + tail + original[len(line):]
        changes.append({"label": label, "old_user": old_user, "old_ip": old_ip,
                        "old_port": old_port, "new_user": new_user, "new_ip": new_ip,
                        "new_port": new_port})

    skipped.extend({"label": label, "reason": "no_matching_line"}
                   for label in hosts if label not in matched)
    updated = bool(changes) and not args.dry_run
    yield {"updated": updated, "dry_run": args.dry_run, "agents_file": str(agents_file),
           "changes": changes, "unchanged": unchanged, "skipped": skipped}
    if updated:
        write_text(path, "".join(lines), mode)


def sync_agents_md(args):
    profile = None
    if (profile_arg := getattr(args, "ssh_profile", None)) is not None:
        if args.include_non_running:
            raise WatchdogError("--include-non-running cannot be used with --ssh-profile")
        profile_file = Path(profile_arg).expanduser()
        profile = SshProfile.load(profile_file)
    endpoints, selected, attempts = fetch_endpoints(args)
    source = {"selected_gateway": selected, "gateway_attempts": attempts}
    if profile is not None:
        result = sync_ssh_profile(args, profile, endpoints, profile_file)
        return {**result, **source}
    hosts, skipped = validate_hosts(endpoints, include_non_running=args.include_non_running)
    with update_agents_md(args, hosts, skipped) as result:
        return {**result, **source}


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=argparse.SUPPRESS, metavar="PATH")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("once", "daemon", "status", "pause", "resume", "switch-guaranteed",
                    "configure-onstart", "discover"):
        sub = commands.add_parser(command)
        sub.add_argument("--config", default=argparse.SUPPRESS, metavar="PATH")
        if command in ("once", "daemon", "configure-onstart"):
            sub.add_argument("--dry-run", action="store_true")
        if command in ("once", "status", "configure-onstart", "discover"):
            sub.add_argument("--json", action="store_true")
        if command == "discover":
            sub.add_argument("--publish-endpoints", action="store_true")
        if command in ("pause", "resume", "switch-guaranteed"):
            sub.add_argument("id_or_label")
        if command == "configure-onstart":
            sub.add_argument("id_or_label", nargs="?")
            sub.add_argument("--allow-running-rebuild", action="store_true",
                             help="allow updating active instances and triggering a pod rebuild")
        if command == "switch-guaranteed":
            sub.add_argument("--force", action="store_true", help="skip the parent queue check")
    sync = commands.add_parser("sync-agents-md")
    source = sync.add_mutually_exclusive_group(required=True)
    source.add_argument("--endpoints-file", metavar="PATH")
    source.add_argument("--gateway", action="append", metavar="TARGET[=PATH]",
                        help="SSH gateway targets in order, repeatable and comma-separated")
    sync.add_argument("--gateway-port", type=int, default=22)
    sync.add_argument("--remote-endpoints", default=DEFAULT_DIR + "/endpoints.json", metavar="PATH")
    sync.add_argument("--ssh-timeout", type=int, default=15)
    sync.add_argument("--agents-file", required=True, metavar="PATH")
    sync.add_argument("--ssh-profile", metavar="PATH",
                      help="synchronize local SSH configuration using pinned instance host keys")
    sync.add_argument("--include-non-running", action="store_true")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def main(argv=None, *, client=None):
    args = arguments(argv)
    redactor = Redactor()
    try:
        if args.command == "sync-agents-md":
            result = redactor.clean(sync_agents_md(args))
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                prefix = "Dry run: " if args.dry_run else ""
                if "ssh_sync" in result:
                    sync = result["ssh_sync"]
                    print(f"{prefix}SSH sync has {sync['active_count']} active instances and "
                          f"{len(sync['revoked_ips'])} revoked IPs "
                          f"(config changed: {sync['ssh_config_changed']}, "
                          f"state changed: {sync['state_changed']})")
                    for item in sync["instances"]:
                        if item["reason"] is not None:
                            print(f"{item['label']}: {item['reason']}")
                if result["changes"]:
                    for item in result["changes"]:
                        print(f"{prefix}{item['label']}: {item['old_ip']}:{item['old_port']} -> "
                              f"{item['new_ip']}:{item['new_port']}")
                else:
                    print("AGENTS.md already up to date")
            return 0
        config_path = getattr(args, "config", None) or os.getenv("DSW_WATCHDOG_CONFIG")
        config = Config.load(Path(config_path or DEFAULT_CONFIG).expanduser())
        watchdog = Watchdog(config, client)
        redactor = watchdog.redactor
        if args.command == "daemon":
            watchdog.daemon(dry_run=args.dry_run)
        elif args.command == "once":
            show_status(watchdog.tick(dry_run=args.dry_run), args.json)
        elif args.command == "status":
            show_status(watchdog.store.status(config), args.json)
        elif args.command == "discover":
            result = watchdog.discover(publish_endpoints=args.publish_endpoints)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                for host in result["hosts"].values():
                    print(f"{host['label']} ({host['instance_id']})  "
                          f"{host['status'] or '-'}  {host['ip'] or '-'}")
                for item in result["errors"]:
                    print(f"{item['label']}: {item['error']}", file=sys.stderr)
            return int(bool(result["errors"]))
        elif args.command == "configure-onstart":
            instances = ((config.resolve(args.id_or_label),) if args.id_or_label is not None
                         else [instance for instance in config.instances if instance.enabled])
            results = watchdog.configure_onstart(
                instances, dry_run=args.dry_run, allow_running_rebuild=args.allow_running_rebuild)
            exit_code = int(any(item["action"] == "error" for item in results))
            results = redactor.clean(results)
            if args.json:
                print(json.dumps({"dry_run": args.dry_run, "instances": results},
                                 ensure_ascii=False, indent=2))
            else:
                for item in results:
                    detail = item.get("error") or item.get("reason")
                    suffix = f" ({detail})" if detail else ""
                    print(f"{item['label']} ({item['id']})  {item['action']}{suffix}")
            return exit_code
        else:
            instance = config.resolve(args.id_or_label)
            if args.command == "switch-guaranteed":
                action = watchdog.switch_guaranteed(instance, force=args.force)
            else:
                watchdog.store.set_paused(instance, args.command == "pause")
                action = "paused" if args.command == "pause" else "resumed"
            print(redactor.clean(f"{instance.label} ({instance.id})  {action}"))
        return 0
    except GatewayFetchError as exc:
        if args.json and len(exc.attempts) > 1:
            print(json.dumps(redactor.clean({"selected_gateway": None,
                                            "gateway_attempts": exc.attempts}),
                             ensure_ascii=False, indent=2))
        print(redactor.clean(str(exc)), file=sys.stderr)
        return 1
    except WatchdogError as exc:
        print(redactor.clean(str(exc)), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        reason = errno.errorcode.get(exc.errno, "I/O error") if isinstance(exc, OSError) \
            else "invalid local data"
        print(f"Watchdog could not complete the command ({reason})", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
