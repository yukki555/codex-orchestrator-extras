# Local Toolkit Routing

- Use bounded `read_file` for edit lines or tiny text/JSON/YAML (`<=4 KiB`); use `research` subagent for multi-file exploration.
- For large files (`>200` lines or `>20 KiB`), code outlines, or quick Parquet/CSV/JSONL previews, use `ag-peek outline/slice/symbol/map/data` (no full-file `cat`).
- For SQL filtering/aggregation on Parquet/CSV/JSONL, combine schema, count, and queries in one `duckdb :memory:` call instead of separate `ag-peek data` calls.
- Batch `ag-peek outline f1 f2 ...` (`<=16`); omit `--all` for ranked declarations (`omitted_high_priority=no` confirms Tier 0–2 fit; re-scan on `yes`/`unknown`). Add `--depth 2 --values` for large non-sensitive JSON/YAML scalars.
- Use `ag-peek search '<pattern>' [paths]` (`-t`/`-g`, positive globs first) for broad searches; `rg -n` / `rg -c` for narrow lookups/counts; `ast-grep -p '<pattern>' --lang <lang> <path>` for structural counts; `fd` to list files.
- Parallelize independent reads/commands; never chain `ag-peek` previews with `&&`. Opt in to `rtk <cmd>` for noisy output, but run tests/builds/exit-code-sensitive commands directly.
- Load `local-reader` only for PDF/DOCX/RTF, custom limits/flags, leading-dash paths, or truncation/timeout recovery.
