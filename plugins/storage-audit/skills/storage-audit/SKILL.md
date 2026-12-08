---
name: storage-audit
description: >-
  Audit disk usage, cold data, and small-file pressure on local disks and large shared POSIX
  filesystems (CPFS, Lustre, GPFS, NFS, CephFS, NAS), analyze object-storage Inventory CSVs
  (Aliyun OSS / AWS S3), run ad-hoc DuckDB drill-downs on scan snapshots, and archive cold
  directories safely to FUSE object mounts (ossfs2, s3fs, gcsfuse) with local staging, fixed-size
  sharding, and SHA-256 readback verification. Use when the user asks to scan storage usage, find
  space hogs or cold/tiny-file directories, analyze OSS/S3 Inventory exports, or archive/migrate
  large POSIX trees onto FUSE-mounted object storage.
---

# Storage Audit

Standalone zero-dependency Python 3.9+ CLI (`storage-audit`, backward-compatible alias `cpfs-audit`) paired with `duckdb` CLI and optional compiled `pwalk` / `gdu` / `dua`.

Plugin root: two directories above this file (`bin/storage-audit`, `scripts/install_tools.sh`, `sql/`).

## Route by Task

| Need | Command / Action | Notes |
| :--- | :--- | :--- |
| Preflight mount & tool check | `storage-audit check --path <DIR> --json` | Detects object-FUSE blocks and network-FS 32-thread cap |
| Fast Top-N preview (sub-TiB / quick check) | `storage-audit quick <DIR> --depth 2 --top 20` | Auto-picks `dua` / `gdu` / `dust` / Python |
| Full large-scale POSIX / shared-FS scan | `storage-audit walk <DIR> --threads 16 -x -o <OUT>` | Uses verified-cap `pwalk` or bounded-queue Python `os.scandir` |
| Multi-dimensional DuckDB report | `storage-audit report <SCAN_CSV> --root <DIR> -o <OUT_DIR>` | Hardlink-deduped disk usage, depths, users, age, size buckets, ext, cold dirs |
| Object-storage Inventory report | `storage-audit inventory-report <INV.csv.gz> -o <OUT_DIR>` | Alias: `oss-report`; supports `--has-header`, `--columns`, `--url-decode` |
| Cold-data FUSE-safe archiving | `storage-audit archive <SRC> -o <DEST> --shard-size 4G --compress none\|pigz` | Stages in local `/tmp`, sequential single-write, SHA-256 readback, deletes stage |
| Independent archive integrity check | `storage-audit verify-archive <ARCHIVE_DIR> --json` | Re-hashes every shard against `MANIFEST.json` and `SHA256SUMS` |
| Record bidirectional mapping | `storage-audit record-mapping <ARCHIVE_DIR> --dest-uri <URI> --index-dir <DIR>` | Writes source-side `.MOVED_TO_OSS.md` tombstone + `ARCHIVE_INDEX.{jsonl,md}` with readback verify |
| Verified auto-purge of source | `storage-audit purge-verified <ARCHIVE_DIR> --yes-delete-source --index-dir <DIR>` | Deletes source ONLY after verify `ok: true` AND bidirectional mapping readback pass |

## Non-Negotiable Safety Guardrails

1. **Never walk object-storage FUSE mounts** (`ossfs`, `ossfs2`, `s3fs`, `goofys`, `gcsfuse`, `cosfs`). `storage-audit` blocks them with exit code `3`. Analyze object buckets via cloud Inventory exports (`storage-audit inventory-report`).
2. **Cap concurrency on shared/network storage** (`cpfs`, `fuse.aliyun-alinas-efc`, `lustre`, `gpfs`, `nfs`, `ceph`, `eflo`). Default to `--threads 16` (hard-capped at `32`) and run under `nice -n 10` (plus `ionice -c 3` if supported).
3. **Never write scan artifacts or staging shards inside the scanned tree or onto object-FUSE temp paths.** Keep scan CSVs and archive staging dirs on fast local disk (e.g. `/tmp`) with ample free space (at least `2x` shard size for archiving; ~250 B/file for uncompressed scan CSV).
4. **Never write random-seek files, symlinks, or millions of tiny files directly onto `ossfs2` / `s3fs`.** Always stream-pack through `storage-audit archive` into sequential multi-GiB shards.
5. **Strictly read-only until verified AND bidirectionally mapped.** Never delete any source directory unless `verify-archive` passes (`"ok": true`) AND bidirectional mapping records (reverse `MANIFEST.json` + forward `.MOVED_TO_OSS.md` tombstone and/or `ARCHIVE_INDEX.{jsonl,md}`) are written and readback-verified. Always execute verified deletion through `storage-audit purge-verified --yes-delete-source` (never raw `rm -rf`).

## Standard Workflows

### 1. Remote Large-Scale Audit (Multi-TiB / Multi-Million Files)

1. **Preflight**: Verify tools (`storage-audit`, `duckdb`, `pwalk`), mount type, and local `/tmp` free space on the target host. If `pwalk`/`duckdb` are missing, run `scripts/install_tools.sh --only duckdb,pwalk --pwalk-threads 16` (see [Operations Playbook](./references/operations-playbook.md) for offline/slow-GitHub fallback).
2. **Launch-Verify-Return**: For scans expected to take more than ~2 minutes, launch detached with `nohup nice -n 10` writing to `/tmp/storage_audit_<date>/`, record PID and command, verify active worker progress after ~10s, then let it run cleanly without tight polling.
3. **Report & Pull Back Lightweight Bundle**: Run `storage-audit report <scan.csv> --root <DIR> --depths 1,2,3 --cold-days 90 --cold-depth 2 -o <out>/report`. Keep the large `scan.csv` on the remote host's local disk for 10-30s ad-hoc DuckDB SQL drill-downs, and pull only the compact `report/` directory (`report.md`, `summary.json`, `*.csv`) locally.

### 2. Cold-Data FUSE-Safe Archiving

1. **Dry-run preflight**: Run `storage-audit archive <SRC> -o <DEST> --shard-size 4G --compress <mode> --dry-run --json` to verify source/dest isolation, local stage free space, and write+readback capability on `<DEST>`.
   - Use `--compress none --shard-size 4G` for already-compressed or binary ML/media trees (`.pt`, `.mp4`, `.npy`, `.safetensors`, `.parquet`).
   - Use `--compress pigz --pigz-threads 16 --shard-size 4G` for text, JSON, logs, source trees, or millions of tiny metadata files.
2. **Execute**: Run detached (`nohup nice -n 10`) for multi-hour multi-TiB archives. Each shard is staged locally, written sequentially once to `<DEST>`, verified via SHA-256 readback, and immediately unlinked from local staging before the next shard begins.
3. **Verify, Map, and Purge**: Run `storage-audit verify-archive <DEST> --json > verify.json` and confirm `"ok": true`. Then run `storage-audit record-mapping` (to retain source with bidirectional mapping) or `storage-audit purge-verified <DEST> --verify-json verify.json --dest-uri <URI> --index-dir <OSS_INDEX_DIR> --index-dir <SRC_INDEX_DIR> --yes-delete-source --json` (which verifies the receipt, writes and readback-verifies the `.MOVED_TO_OSS.md` tombstone + central `ARCHIVE_INDEX.{jsonl,md}` ledgers, removes the source tree in bounded parallel workers, and marks the records `deleted`).

## Reference Manuals

- Full CLI flags, 17-column CSV schema, ad-hoc DuckDB SQL drill-down recipes, and Inventory columns: [cli-and-sql.md](./references/cli-and-sql.md)
- Production 100 TiB lessons (`pwalk` dual-`MAXTHRDS` build & `<defunct>` main thread, mount types, LVR monitoring, archiving throughput benchmarks, parallel cleanup): [operations-playbook.md](./references/operations-playbook.md)
