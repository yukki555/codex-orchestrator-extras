<div align="center">

# Codex Orchestrator Extras

**Modular Companion Plugins, Cloud Batch Adapters, Cluster Ops & Storage Governance for [Codex Orchestrator](https://github.com/yukki555/codex-orchestrator)**

[![Compatible](https://img.shields.io/badge/codex--orchestrator-v4.5%2B-3B82F6?style=flat-square)](https://github.com/yukki555/codex-orchestrator)
[![Components](https://img.shields.io/badge/plugins%202%20%7C%20skills%202%20%7C%20ops%203-0F172A?style=flat-square)](#-component-matrix)
[![Installer](https://img.shields.io/badge/install-modular%20symlink%20CLI-10B981?style=flat-square)](#-installation-pick-what-you-need)
[![License](https://img.shields.io/badge/license-MIT-6366F1?style=flat-square)](./LICENSE)

**English** | [简体中文](./README_ZH.md)

[Why a Companion Suite](#why-a-companion-suite) | [Ecosystem Map](#ecosystem-integration-map) | [Component Matrix](#component-matrix) | [Installation](#installation-pick-what-you-need) | [Config Boundary](#configuration--secret-boundary) | [Verification](#verification--testing) | [Structure](#repository-structure)

</div>

---

## Why a Companion Suite?

[**Codex Orchestrator**](https://github.com/yukki555/codex-orchestrator) stays deliberately lean: **zero third-party Python dependencies**, cloud-agnostic scheduling, and single-plugin `git clone` installation.

In real daily research and multi-cluster GPU/PPU engineering, however, teams also need surrounding capabilities that do not belong in the core orchestration engine—bounded local file/data previewers, automated conversation curation for `/handoff` chains, cloud-specific batch adapters (Alibaba Cloud PAI DLC/DSW), dynamic IP/anti-reclaim daemons, SSH host registry helpers, and large-scale CPFS/POSIX/OSS storage auditing.

**`codex-orchestrator-extras`** gathers all of these companion tools into one modular monorepo with a single zero-dependency symlink installer (`install.sh`), so you can pick only the layers you need while keeping the core repository clean.

> [!NOTE]
> Every component works independently and is installed on demand via `./install.sh --profile <preset>` or `--only <list>`. No real cluster IPs, credentials, workspace IDs, or personal paths are stored in this repository.

---

## Ecosystem Integration Map

```mermaid
flowchart LR
    subgraph Local["Local Context & Session Hygiene"]
        LT["plugins/local-toolkit\nag-peek · local-reader"]
        CO["skills/conversation-organizer\nconv_curator · daily sidecar"]
    end

    CORE["codex-orchestrator (Core v4.5+)\nHooks · /impl · /dag · /dispatch · /handoff"]

    subgraph Cloud["Cloud Adapters, Cluster Ops & Storage"]
        PAI["skills/aliyun-pai\npai_ctl · pai_dlc_adapter"]
        WD["ops/dsw-watchdog + dsw-cpu-keepalive\nAuto-restart · IP sync · anti-reclaim"]
        SSH["ops/codex-ssh-manager\nInteractive SSH host registry"]
        SA["plugins/storage-audit\nCPFS/POSIX scan · DuckDB · ossfs2 archive"]
    end

    LT -->|"Pairs with codex-read-guard"| CORE
    CORE -->|"/handoff chains & transcripts"| CO
    CORE -->|"/dispatch batch_cli Protocol v1"| PAI
    WD -->|"Updates AGENTS.md & dsw_ssh_profile.json"| CORE
    SSH -->|"Manages ~/.ssh/config aliases"| CORE
    SA -.->|"Audits & archives cluster outputs"| Cloud
```

---

## Component Matrix

| Layer | Component | Type | Pairs With (`codex-orchestrator`) | Extra Dependencies | Docs |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Context Hygiene** | **`local-toolkit`** (`ag-peek`) | Antigravity Plugin + CLI | `codex-read-guard` — bounded code outlines, slices, search, and Parquet/CSV/JSONL previews | `rg`, `fd`, `duckdb`, `ast-grep` (optional) | [README](./plugins/local-toolkit/README.md) |
| **Session Lifecycle** | **`conversation-organizer`** | Antigravity Skill + Sidecar | `/handoff` — lossless title/tag curation, handoff-chain archival, and 24h work digests | Python 3.9+ stdlib | [README](./skills/conversation-organizer/README.md) |
| **Cloud Batch Adapter** | **`aliyun-pai`** (`pai_ctl`, `pai_dlc_adapter`) | Antigravity Skill + Adapter | `/dispatch` — Protocol v1 `batch_cli` adapter & zero-install remote PAI DSW/DLC control plane | Remote Aliyun PAI SDKs (local: stdlib) | [README](./skills/aliyun-pai/README.md) |
| **Cluster Stability** | **`dsw-watchdog`** | Daemon + `launchd` Sync | `/dispatch` & `remote-runner` — smart DSW auto-restart, pinned-key SSH config & `AGENTS.md` IP sync | Aliyun SDKs on gateway (local sync: stdlib) | [README](./ops/dsw-watchdog/README.md) |
| **Anti-Reclaim Daemon** | **`dsw-cpu-keepalive`** | Linux Daemon (`tmux`) | Keeps idle PAI DSW instances alive without touching PPU/GPU devices; auto-yields on load | Linux + Python 3.10+ stdlib | [README](./ops/dsw-cpu-keepalive/README.md) |
| **SSH Connectivity** | **`codex-ssh-manager`** | Zsh CLI Wizard | `/dispatch` & `remote-runner` — manages SSH host registry, backups, and `~/.ssh/config` entries | `zsh`, OpenSSH | [README](./ops/codex-ssh-manager/README.md) |
| **Storage Governance** | **`storage-audit`** (`cpfs-audit`) | Antigravity Plugin + CLI | Multi-server training artifacts — millions-scale POSIX/CPFS scan, DuckDB reports, OSS inventory, `ossfs2`-safe sharded archiving | Python 3.9+ stdlib; DuckDB CLI for reports | [README](./plugins/storage-audit/README.md) |

---

## Installation (Pick What You Need)

Clone the repository anywhere on disk (for example, `~/tools/codex-orchestrator-extras`):

```bash
git clone https://github.com/yukki555/codex-orchestrator-extras.git \
  ~/tools/codex-orchestrator-extras
cd ~/tools/codex-orchestrator-extras
```

Inspect all available components and preset bundles first:

```bash
./install.sh --list
```

### Option 1: Install by Preset Profile

| Profile | Included Components | Best For |
| :--- | :--- | :--- |
| **`local`** | `local-toolkit`, `conversation-organizer` | Solo local Antigravity + Codex engineering |
| **`cluster`** | `local` + `codex-ssh-manager`, `storage-audit` | Multi-server SSH GPU labs & shared POSIX/CPFS storage |
| **`pai`** / **`all`** | `cluster` + `aliyun-pai`, `dsw-watchdog`, `dsw-cpu-keepalive` | Full Alibaba Cloud PAI DSW + DLC hybrid stack |

```bash
# Preview changes without modifying the filesystem
./install.sh --profile local --dry-run

# Apply a preset profile (creates symlinks in ~/.gemini/config/{plugins,skills} and ~/.local/bin)
./install.sh --profile local
# or: ./install.sh --profile cluster
# or: ./install.sh --profile pai
```

### Option 2: Install Specific Components Only

```bash
./install.sh --only local-toolkit,storage-audit
./install.sh --only aliyun-pai,dsw-watchdog
```

### Uninstall & Custom Destinations

```bash
# Safely remove only symlinks that point into this repository
./install.sh --uninstall --profile all

# Override default install roots (useful for testing or custom layouts)
./install.sh --profile local \
  --plugins-dir ~/.gemini/config/plugins \
  --skills-dir ~/.gemini/config/skills \
  --bin-dir ~/.local/bin
```

> [!TIP]
> Make sure `~/.local/bin` is on your `PATH`. By default `install.sh` refuses to overwrite pre-existing non-matching files or directories; pass `--force` only when you intentionally want to replace them.

---

## Configuration & Secret Boundary

All runtime configuration, host inventories, SSH keys, and cloud credentials stay **outside** this repository. Use the sanitized templates under [`docs/examples/`](./docs/examples) as starting points:

| Component | Template in Repo | Recommended Local Path (Outside Git) |
| :--- | :--- | :--- |
| `aliyun-pai` | [`skills/aliyun-pai/examples/local-profiles-example.json`](./skills/aliyun-pai/examples/local-profiles-example.json) | `~/.config/aliyun-pai/profiles.json` (`chmod 600`) |
| `dsw-watchdog` (daemon) | [`docs/examples/dsw-watchdog.config.example.json`](./docs/examples/dsw-watchdog.config.example.json) | `/mnt/shared/_dsw_watchdog/config.json` (on gateway) |
| `dsw-watchdog` (SSH sync) | [`docs/examples/dsw-ssh-profile.example.json`](./docs/examples/dsw-ssh-profile.example.json) | `~/.config/codex-orchestrator/dsw_ssh_profile.json` |
| `dsw-watchdog` (`launchd`) | [`docs/examples/dsw-ip-sync.plist.example`](./docs/examples/dsw-ip-sync.plist.example) | `~/Library/LaunchAgents/com.example.dsw-ip-sync.plist` |
| `conversation-organizer` | [`docs/examples/daily-conversation-organizer.sidecar.example.json`](./docs/examples/daily-conversation-organizer.sidecar.example.json) | `~/.gemini/config/sidecars/daily-conversation-organizer/sidecar.json` |
| `codex-ssh-manager` | Managed interactively via CLI | `~/.codex-ssh/hosts.tsv` & `~/.ssh/config` |

---

## Verification & Testing

Every component ships with an offline standard-library unit test suite (plus repository-hygiene leak checks in `tests/test_install.py`):

```bash
# Installer & repo-hygiene checks
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v

# Individual component suites
(cd plugins/local-toolkit && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
(cd plugins/storage-audit && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
(cd skills/aliyun-pai && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s scripts -p 'test_*.py' -v)
(cd skills/conversation-organizer && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s scripts -p 'test_*.py' -v)
(cd ops/dsw-watchdog && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
(cd ops/dsw-cpu-keepalive && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v)
```

---

## Repository Structure

```text
codex-orchestrator-extras/
├── README.md                          # English overview (this file)
├── README_ZH.md                       # Chinese overview
├── LICENSE                            # MIT License
├── install.sh                         # Modular symlink installer (--profile / --only / --uninstall)
├── plugins/
│   ├── local-toolkit/                 # ag-peek CLI + local-reader skill + AGENTS.md rules
│   └── storage-audit/                 # storage-audit / cpfs-audit CLI + DuckDB SQL + ossfs2 archiver
├── skills/
│   ├── aliyun-pai/                    # pai_ctl.py + pai_dlc_adapter.py (batch_cli Protocol v1)
│   └── conversation-organizer/        # conv_curator.py + taxonomy + daily digest workflow
├── ops/
│   ├── codex-ssh-manager/             # Zsh SSH host registry & config wizard
│   ├── dsw-cpu-keepalive/             # Non-intrusive Linux CPU keepalive daemon
│   └── dsw-watchdog/                  # PAI DSW watchdog + pinned-key SSH/AGENTS.md IP sync
├── docs/examples/                     # Sanitized config, sidecar, and launchd templates
└── tests/
    └── test_install.py                # Installer conformance + secret/PII hygiene checks
```

---

## License

Released under the [MIT License](./LICENSE).
