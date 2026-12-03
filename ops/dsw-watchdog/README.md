# DSW Watchdog (`dsw_watchdog.py`)

`dsw_watchdog.py` monitors configured **Alibaba Cloud PAI DSW** instances over VPC endpoints, reconciles `Stopped` / `Failed` instances with quota-aware restart policies, publishes atomic `endpoints.json` snapshots, and syncs live dynamic VPC IPs to your local workspace `AGENTS.md` and pinned-host-key OpenSSH config for [`codex-orchestrator`](https://github.com/yukki555/codex-orchestrator) (`/dispatch` & `remote-runner`).

- **Local sync & unit tests**: Python 3.9+ standard library only.
- **Cloud daemon commands**: Load Alibaba Cloud SDKs lazily on demand.

## Gateway Deployment

Place `dsw_watchdog.py`, `ensure_keepalive.sh`, and your `config.json` in a shared directory (default `/mnt/shared/_dsw_watchdog`, override via `--config`, `DSW_WATCHDOG_CONFIG`, or `DSW_WATCHDOG_DIR`). Start from [`../../docs/examples/dsw-watchdog.config.example.json`](../../docs/examples/dsw-watchdog.config.example.json).

```bash
python3 -m pip install alibabacloud-credentials alibabacloud-tea-openapi \
  alibabacloud-tea-util alibabacloud-pai-dsw20220101 alibabacloud-paistudio20220112

cd /mnt/shared/_dsw_watchdog
./dsw_watchdog.py once --dry-run --json
tmux new-session -d -s dsw_watchdog 'exec python3 -u dsw_watchdog.py daemon'
./dsw_watchdog.py status --json
```

Credentials are resolved in order: `ALIBABA_CLOUD_ACCESS_KEY_ID` + `ALIBABA_CLOUD_ACCESS_KEY_SECRET` -> `ALIBABA_CLOUD_CREDENTIALS_URI` -> Aliyun CLI current profile (`~/.aliyun/config.json`, `ALIYUN_CLI_CONFIG_PATH`, or `aliyun_cli_config_path` in config) -> default Aliyun credential chain. Each SDK call uses a single attempt (10s connect / 15s read timeout) and bypasses proxy env vars during the call.

## Restart Policies

| Mode | Behavior for enabled, unpaused `Stopped` / `Failed` instances |
| :--- | :--- |
| **`smart`** (default) | Uses `ForbiddenQuotaOverSold` (guaranteed capacity) when `parent_quota_id` has zero `Enqueued` workloads; falls back to `AcceptQuotaOverSold` when queued workloads exist. |
| **`guaranteed_only`** | Starts only with `ForbiddenQuotaOverSold` when the parent queue is clear; waits (`waiting_parent_queue_clear`) otherwise. |
| **`restart_as_is`** | Preserves existing oversold type and ensures the configured `OnStart` command is applied when missing/changed. |

## Operator Commands

```bash
./dsw_watchdog.py status
./dsw_watchdog.py once --json
./dsw_watchdog.py pause Cluster-8GPU-A
./dsw_watchdog.py resume dsw-example-node-a
./dsw_watchdog.py switch-guaranteed Cluster-8GPU-A
```

Runtime files written atomically under `state_dir`: `status.json`, `endpoints.json`, `state.json`, `events.jsonl` (rotates at 2 MiB), `daemon.lock`, `daemon.pid`.

## Sync Local `AGENTS.md` & Pinned-Key SSH Config

`sync-agents-md` requires **Python 3.9+ stdlib only**. It updates matching `label: ssh user@ip [-p port]` lines in place while preserving comments, line endings, and file permissions.

```bash
# Dry-run against a local endpoints.json
python3 dsw_watchdog.py sync-agents-md \
  --endpoints-file /path/to/endpoints.json \
  --agents-file /path/to/workspace/AGENTS.md \
  --dry-run --json

# Pull endpoints.json over SSH from gateway & sync pinned SSH config
python3 dsw_watchdog.py sync-agents-md \
  --gateway root@198.51.100.10 \
  --remote-endpoints /mnt/shared/_dsw_watchdog/endpoints.json \
  --agents-file /path/to/workspace/AGENTS.md \
  --ssh-profile ~/.config/codex-orchestrator/dsw_ssh_profile.json
```

See the sanitized templates in `docs/examples/`:
- [`dsw-ssh-profile.example.json`](../../docs/examples/dsw-ssh-profile.example.json) — local SSH profile (`Include ~/.ssh/config.d/dsw_hosts.conf` at top of `~/.ssh/config`, enforcing `StrictHostKeyChecking yes` with pinned host keys in `dsw_known_hosts`).
- [`dsw-ip-sync.plist.example`](../../docs/examples/dsw-ip-sync.plist.example) — macOS `launchd` LaunchAgent template to sync every 120 seconds.

## Install & Verification

```bash
# From repo root (symlinks dsw-watchdog to ~/.local/bin/dsw-watchdog)
./install.sh --only dsw-watchdog

# Offline unit tests
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```
