# CLI, Schema, and Ad-Hoc DuckDB SQL Reference

## Entrypoints

- Primary CLI: `storage-audit` (`<plugin>/bin/storage-audit`)
- Backward-compatible alias: `cpfs-audit` (`<plugin>/bin/cpfs-audit`)
- Zero third-party Python packages required (Python 3.9+ stdlib only); `report` and `inventory-report` drive the standalone `duckdb` CLI binary via `subprocess.run(..., shell=False)`.

## Subcommands

### `check`
```bash
storage-audit check --path /mnt/cpfs --json
```
Reports installed external tools (`duckdb`, `pwalk`, `gdu`, `dua`, `dust`, `pigz`), verified `pwalk` compile thread cap, and the resolved mount entry (`fstype`, `mountpoint`, `network`, `blocked`).

### `quick`
```bash
storage-audit quick /path/to/dir --depth 2 --top 20 [--tool auto|dua|gdu|dust|python] [--threads 16] [--save-gdu-json out.json]
```
Fast Top-N directory summary. Enforces mount guard and thread cap on network filesystems.

### `walk`
```bash
storage-audit walk /mnt/cpfs --threads 16 --one-file-system --capture-uid-map -o /tmp/audit/scan.csv.gz
```
Streams a 17-column `pwalk --header` compatible CSV (or `.csv.gz`) plus `.meta.json` and `.uid_map.json` sidecars.
- `--engine auto|pwalk|python` (`auto` uses `pwalk` only when its compile-time thread limit is verified via `.storage-audit-threads` / `.cpfs-audit-threads` or `--threads` flag).
- `--exclude <PATTERN>` (repeatable) / `--exclude-file <FILE>`.
- Note: Passing `--exclude` forces the Python bounded-queue `os.scandir` engine unless running raw `pwalk` directly.

### `convert-gdu`
```bash
storage-audit convert-gdu export.json.gz -o scan.csv.gz
```
Converts `gdu` / `ncdu` v1 JSON exports into the same 17-column CSV schema.

### `report`
```bash
storage-audit report /tmp/audit/scan.csv --root /mnt/cpfs --depths 1,2,3 --top 30 --cold-days 90 --cold-depth 2 --cold-min-mb 1024 -o /tmp/audit/report
```
- **Always pass `--root <SCAN_ROOT>` when reporting on a raw `pwalk` CSV**, because upstream `pwalk` emits `directory-depth=0` for direct children of the root and auto-inference may pick a child directory instead of the true root.
- Outputs in `<OUT_DIR>`: `report.md`, `summary.json`, `by_depth_<N>.csv`, `by_user.csv`, `by_age.csv`, `by_size_bucket.csv`, `by_extension.csv`, `top_files.csv`, `cold_heavy_dirs.csv` (and optional `by_atime.csv` with `--include-atime`).

### `inventory-report` (alias: `oss-report`)
```bash
storage-audit inventory-report inventory.csv.gz --depths 1,2 --cold-days 90 --url-decode -o /tmp/oss_report
```
Default headerless column order matches Aliyun OSS Inventory CSV (`Bucket,Key,Size,LastModifiedDate,ETag,StorageClass,IsMultipartUploaded,EncryptionStatus`). Use `--has-header` or `--columns Bucket,Key,Size,LastModifiedDate,StorageClass` for custom OSS / AWS S3 / GCS Inventory exports.

### `archive` and `verify-archive`
```bash
# Dry-run preflight
storage-audit archive /mnt/cpfs/cold_dir -o /mnt/oss_research/archive/cold_dir --shard-size 4G --compress none --dry-run --json

# Run archive
storage-audit archive /mnt/cpfs/cold_dir -o /mnt/oss_research/archive/cold_dir --shard-size 4G --compress none --stage-dir /tmp

# Verify independently
storage-audit verify-archive /mnt/oss_research/archive/cold_dir --json > verify.json

# Record bidirectional mapping only (keep source)
storage-audit record-mapping /mnt/oss_research/archive/cold_dir \
  --verify-json verify.json \
  --dest-uri oss://bucket/archive/cold_dir \
  --index-dir /mnt/oss_research/archive \
  --index-dir /mnt/cpfs --json

# Verify + write bidirectional mapping + purge source automatically
storage-audit purge-verified /mnt/oss_research/archive/cold_dir \
  --verify-json verify.json \
  --dest-uri oss://bucket/archive/cold_dir \
  --index-dir /mnt/oss_research/archive \
  --index-dir /mnt/cpfs \
  --yes-delete-source --workers 8 --json
```
Options:
- `archive`: `--shard-size` (default `4G`), `--compress none|pigz|gzip` (default `none`), `--pigz-threads` (default `16`), `--stage-dir`, `--dest-uri`, `--index-dir` (repeatable), `--write-tombstone`, `--dry-run`, `--no-verify`, `--force`, `--json`.
- `record-mapping`: `--dest-uri`, `--index-dir` (repeatable), `--tombstone PATH` / `--no-tombstone`, `--verify-json FILE`, `--skip-verify`, `--source-status retained|deleted`, `--json`.
- `purge-verified`: `--yes-delete-source` (required unless `--dry-run`), `--dest-uri`, `--index-dir` (repeatable), `--tombstone PATH` / `--no-tombstone`, `--verify-json FILE`, `--workers N` (default `8`), `--dry-run`, `--json`.

## 17-Column Scan CSV Schema

Columns emitted by `walk` / `pwalk --header`:
`inode, parent-inode, directory-depth, filename, fileExtension, UID, GID, st_size, st_dev, st_blocks, st_nlink, st_mode, st_atime, st_mtime, st_ctime, pw_fcount, pw_dirsum`

Key accounting semantics:
- Regular files: `st_mode` starts with `10` (octal `S_IFREG`, e.g. `0100644`); directories start with `04`; symlinks start with `12`.
- Disk usage per inode: `st_blocks * 512` bytes.
- Hardlink deduplication: group or `DISTINCT ON (st_dev, inode)` so multi-linked files are only counted once in volume totals.

## Ad-Hoc DuckDB SQL Drill-Downs

When a large `scan.csv` (or `scan.csv.gz`) is cached on a host, run fast targeted queries without rescanning:

```bash
duckdb :memory: -c "
WITH files AS (
  SELECT
    filename,
    fileExtension AS ext,
    CAST(st_blocks AS BIGINT) * 512 AS disk_bytes,
    CAST(st_mtime AS BIGINT) AS mtime,
    ROW_NUMBER() OVER (PARTITION BY st_dev, inode ORDER BY filename) AS rn
  FROM read_csv('/tmp/audit/scan.csv', header=true, ignore_errors=true)
  WHERE substr(lpad(CAST(st_mode AS VARCHAR), 6, '0'), 1, 2) = '10'
)
SELECT
  split_part(replace(filename, '/mnt/cpfs/', ''), '/', 1) AS top_dir,
  count(*) AS files,
  round(sum(disk_bytes) / power(1024, 4), 2) AS tib
FROM files
WHERE rn = 1 AND lower(filename) LIKE '%cache%'
GROUP BY 1
ORDER BY tib DESC
LIMIT 20;
"
```

Useful quick slices:
- **Find inode-heavy tiny-file dirs**: filter `st_size < 65536`, group by depth-2 prefix, order by `count(*) DESC`.
- **Find stale checkpoints**: filter `ext IN ('pt','pth','ckpt','safetensors','distcp')` and `mtime < epoch(now()) - 90*86400`.
- **Compare apparent vs disk usage (block amplification)**: `sum(st_blocks * 512) / nullif(sum(st_size), 0)` to expose sparse files or 4 KiB+ block waste on tiny files.
