# Local Toolkit Routing

- Read known ranges with `StartLine`/`EndLine` (normally `<=200` lines). For unfamiliar or multi-file inspection, start with a batched `ag-peek outline` or scoped `rg -n`, then read only matched symbols or ranges. Never reconstruct a file through successive slices. Stop when the requested claims are supported.
- Use `ag-peek` where it beats native reads (no full-file `cat`): `outline` (`<=16` files), `symbol`, `map`, `data` (Parquet/CSV/JSONL preview), or `slice` (clipped shell preview).
- For Parquet/CSV/JSONL SQL, combine schema, count, and queries in one `duckdb :memory:` call instead of multiple `ag-peek data` calls.
- Batch `ag-peek outline f1 f2 ...` (`<=16`); omit `--all` for ranked tags (`omitted_high_priority=no` means Tier 0–2 fit; re-scan on `yes`/`unknown`). Add `--depth 2 --values` for non-sensitive JSON/YAML scalars.
- Use `ag-peek search '<pattern>' [paths]` (`-t`/`-g`, positive globs first) for broad searches; `rg -n`/`rg -c` for narrow lookups; `ast-grep -p '<pattern>' --lang <lang> <path>` for structural counts; `fd` for file lists.
- Run independent previews separately when each result is needed; `cd <dir> &&` setup is ok. Opt in to `rtk <cmd>` for noisy output; run tests/builds directly.
- Load `local-reader` only for PDF/DOCX/RTF, custom limits/flags, leading-dash paths, or truncation/timeout recovery.
