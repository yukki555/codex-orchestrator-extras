# Local Toolkit (`ag-peek` + `local-reader`)

A bounded, read-only local inspection plugin for **Google Antigravity** designed to pair directly with [`codex-orchestrator`](https://github.com/yukki555/codex-orchestrator)'s `codex-read-guard` hook. It compresses large source files, directory trees, JSON/YAML configs, and Parquet/CSV/JSONL tables into compact, token-bounded previews (`<= 160` lines, `<= 9,000` UTF-8 bytes).

## Pairs With `codex-orchestrator`

- Complements `codex-read-guard` (`> 20 KiB` read limit) by offering deterministic `outline`, `slice`, `symbol`, `map`, `search`, and `data` previews instead of full-file reads.
- Bundles always-on routing guidance in [`rules/AGENTS.md`](./rules/AGENTS.md) and deep recovery instructions in [`skills/local-reader/SKILL.md`](./skills/local-reader/SKILL.md).

## Prerequisites

- **Python 3.9+** (standard library core)
- Optional accelerators on `PATH` (auto-detected when available): `rg` (ripgrep), `fd`, `duckdb`, `ast-grep`, `ctags` / tree-sitter backends, `scc`, `pdftotext`

## Install

From the repository root:

```bash
./install.sh --only local-toolkit
```

This symlinks the plugin to `~/.gemini/config/plugins/local-toolkit` and `bin/ag-peek` to `~/.local/bin/ag-peek`.

## Quick Start

```bash
# Ranked symbol outlines across multiple files (up to 16 at once)
ag-peek outline path/to/a.py path/to/b.py

# Bounded 1-based inclusive line slice
ag-peek slice path/to/file.py 40:90

# Locate a symbol definition
ag-peek symbol path/to/file.py MyClass

# Directory tree overview
ag-peek map ./src --depth 3

# Broad bounded text search
ag-peek search 'PATTERN' ./src -t py

# Quick Parquet / CSV / JSONL schema, head, or row count
ag-peek data ./dataset.parquet schema
```

## Verification

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```
