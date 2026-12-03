---
name: local-reader
description: Use for PDF, DOCX, or RTF text extraction, non-default ag-peek limits or timeouts, leading-dash paths, or recovering from truncated or timed-out previews.
---

# Local Reader

Use `ag-peek` from PATH or the plugin's `bin/ag-peek`.

| Task | Command |
| --- | --- |
| Read inclusive 1-based lines | `ag-peek slice <path> 40:90` or `ag-peek slice <path> --lines 40:90` |
| Outline up to 16 files | `ag-peek outline f1 f2 ...` (ranked by default; `--all` for raw order; `--depth 2 --values` for large non-sensitive JSON/YAML scalars) |
| Locate a definition | `ag-peek symbol <path> <name>` (`context_fallback` = approximate range) |
| Map a directory | `ag-peek map <path> --depth 3` (`--hidden` for dotfiles, `--stats` for `scc`) |
| Preview data | `ag-peek data <path> schema\|head\|count` (quick preview; exact col names for `--cols`) |
| Query data with SQL | Combine schema, count, and queries in one `duckdb :memory:` call instead of separate `ag-peek data` calls. |
| Count structural matches | `ast-grep -p '<pattern>' --lang <lang> <path>` |
| Search broad text | `ag-peek search '<pattern>' <path> [-t <lang>] [-g <glob>]` (bounded matches + counts; positive globs first) |
| Narrow search / counts | `rg -n -- '<pattern>' <file>` or `rg -c -- '<pattern>' <path>` |
| List files | `fd --max-depth 3 --extension <ext>` |
| Inspect or extract PDF | `pdfinfo <path>` or `pdftotext -f 1 -l 2 <path> -` |
| Extract DOCX/RTF | `/usr/bin/textutil -convert txt -stdout <path>` |

## Limits and recovery

- Quote paths. For a leading dash, use `--` or prefix the path with `./`.
- Output caps include headers and footers: 160 lines, 240 Unicode characters per line, and 9,000 UTF-8 bytes. Batch outlines or run independent previews in parallel. Never chain with `&&`.
- Search shows all matches if they fit, or a bounded sample and per-file counts. Summaries report `counts=complete|partial`. `partial_errors=true` flags a backend error with matches.
- Ranked outlines show selected tags in source order. `omitted_high_priority=no` confirms all captured Tier 0–2 declarations fit. `yes` means some were dropped. `unknown` means capture hit a limit. Re-scan for top-level declarations on `yes` or `unknown`. Use `symbol`, `slice`, or search for omitted lower-priority symbols.
- JSON `--values` opts in to scalar literals up to 64 ASCII bytes. Omit it on potentially sensitive files. Use bounded `read_file` for exact code or tiny config values.
- `--timeout <seconds>` sets the backend and whole-batch deadline (default 10s). Exit codes are 0 for ok/truncated, 1 for backend/parse error, 2 for invalid arguments/input, and 124 for timeout.
- Opt in to `rtk <cmd>` only for noisy human review. Run tests, builds, and exit-code-sensitive commands directly.
