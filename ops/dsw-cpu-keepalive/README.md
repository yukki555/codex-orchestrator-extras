# DSW CPU Keepalive (`dsw_cpu_keepalive.py`)

`dsw_cpu_keepalive.py` runs idle-priority CPU workers on Linux using **Python 3.10+ and the standard library** to prevent Alibaba Cloud PAI DSW idle auto-shutdown without touching accelerator devices. It monitors PPU compute applications via `ppu-smi` and device references via `/proc/*/fd` symlink metadata, and immediately yields whenever real training or external CPU load begins.

## Quick Start

```bash
# Start the daemon in tmux on the DSW host
python3 -u dsw_cpu_keepalive.py serve --heartbeat-seconds 60

# Optional zero-race wrapper: pauses keepalive before launching training and resumes after exit
python3 dsw_cpu_keepalive.py run -- python3 train.py --epochs 20

# Check live status
python3 dsw_cpu_keepalive.py status
python3 dsw_cpu_keepalive.py status --json
```

All commands default to `/tmp/dsw-cpu-keepalive-<uid>` (override with `--lock-dir PATH` before `run` arguments). Keep the script in `/root` and locks/status in `/tmp` (never on shared network mounts).

## Default Behavior

| Serve Option | Default Behavior |
| :--- | :--- |
| `--target-cpu-pct`, `--workers` | Targets 15% of CPUs in the daemon's affinity mask (e.g., 14 workers on 88 CPUs). `--workers` overrides the calculation. |
| `--poll-interval` | Waits 2 seconds between checks (plus up to `ppu-smi` timeout). |
| `--external-cpu-pause-pct`, `--cpu-pause-samples` | Pauses after 2 consecutive valid samples at or above 12% external CPU (excluding daemon and its children). |
| `--external-cpu-resume-pct`, `--cooldown-seconds` | Resumes after 60 continuous seconds of clear PPU/training checks and external CPU at or below 8%. |
| `--ppu-smi`, `--ppu-smi-timeout` | Searches explicit path, `PATH`, `/usr/local/PPU_SDK/ppu-smi/bin/ppu-smi`, then `/usr/local/PPU_SDK/bin/ppu-smi` (3s timeout). |
| `--heartbeat-seconds`, `--stop-timeout` | Refreshes `status.json` every 300s and on state changes; worker shutdown sends `SIGTERM`, escalates to `SIGKILL` after 3s. |

PPU activity, telemetry errors, `/dev/alixpu_ppu*` FD holders, and `run` training locks all trigger immediate pause. Pass `--no-require-ppu-smi` if running on non-PPU hosts, or `--no-scan-proc-fd` to disable `/proc/*/fd` scanning.

## Persistent `tmux` Deployment (Example)

```bash
# Health check (expect daemon_alive=true, state=active when idle or paused during training)
ssh root@<DSW_HOST_IP> -p 22 'python3 /root/dsw_cpu_keepalive.py status --json'

# Launch persistent tmux session
ssh root@<DSW_HOST_IP> -p 22 "tmux new-session -d -s cpu_keepalive \"bash -lc 'exec python3 -u /root/dsw_cpu_keepalive.py serve --heartbeat-seconds 60'\" && tmux pipe-pane -t cpu_keepalive 'cat >> /root/dsw_cpu_keepalive.log'"
```

When paired with [`ops/dsw-watchdog`](../dsw-watchdog/README.md), `ensure_keepalive.sh` automatically restores this daemon via DSW `OnStart` after instance restarts.

> [!NOTE]
> Verify in your cloud console that `SCHED_IDLE` CPU usage is reflected in the platform's idle utilization metric. If your exporter ignores `SCHED_IDLE`, switch workers to `nice(19)` or adjust the idle policy.

## Verification

```bash
python3 -m py_compile dsw_cpu_keepalive.py tests/test_dsw_cpu_keepalive.py
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```
