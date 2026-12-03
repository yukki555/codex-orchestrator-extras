# Codex SSH Manager (`codex-ssh-manager`)

An interactive **Zsh** wizard for registering, backing up, and maintaining SSH host aliases in `~/.ssh/config`. Built to keep multi-server SSH configurations clean for [`codex-orchestrator`](https://github.com/yukki555/codex-orchestrator)'s `/dispatch` scheduler and `remote-runner` subagent.

## Features

- Interactive add/edit/list/remove workflow for SSH host entries
- Automatic timestamped backups before mutating `~/.ssh/config`
- Registry state stored cleanly outside Git in `~/.codex-ssh/hosts.tsv` (override via `CODEX_SSH_HOME`, `CODEX_SSH_CONFIG`, `CODEX_SSH_DIR`)

## Prerequisites

- `zsh` and OpenSSH (`ssh`)

## Install

From the repository root:

```bash
./install.sh --only codex-ssh-manager
```

This symlinks `ops/codex-ssh-manager/codex-ssh-manager` to `~/.local/bin/codex-ssh-manager`.

## Quick Start

```bash
# Launch the interactive SSH host management wizard
codex-ssh-manager

# Syntax check
zsh -n ~/.local/bin/codex-ssh-manager
```

## Configuration Boundary

All host records and config backups live under `~/.codex-ssh/` (`hosts.tsv`, `backups/`) and `~/.ssh/config`. Never commit those local state files to Git.
