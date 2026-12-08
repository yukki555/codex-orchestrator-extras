# Large-Scale Operations Playbook

Field-verified lessons from auditing a 100 TiB / 48.7M-inode Aliyun CPFS volume and archiving cold directories onto `ossfs2`.

## 1. Mount Guard and Concurrency Rules

`storage_audit/mount_guard.py` resolves the longest matching mount point from `/proc/mounts` (Linux) or `mount` (macOS):
- **Hard-blocked object-FUSE filesystems** (exit code `3` unless explicitly overridden): `ossfs`, `ossfs2`, `fuse.ossfs`, `fuse.ossfs2`, `s3fs`, `fuse.s3fs`, `goofys`, `gcsfuse`, `cosfs`. Walking millions of keys over FUSE triggers metadata throttling and high API cost; use cloud Inventory exports with `inventory-report` instead.
- **Throttled network/shared filesystems** (capped at `32` threads, recommended `16`): `cpfs`, `bmcpfs`, `fuse.aliyun-alinas-efc`, `aliyun-alinas-efc`, `alinas`, `fuse.alinas`, `lustre`, `gpfs`, `nfs`, `nfs4`, `ceph`, `fuse.ceph`, `eflo`.
- Always pass `--one-file-system` (`-x`) on full-volume scans so nested mounts (such as `/mnt/oss_*` mounted beneath a parent tree) are never traversed.

## 2. Remote Deployment and `pwalk` Build Quirks

1. **Zero `pip` install**: Copy the `storage-audit` plugin directory (or `rsync`/`tar` over SSH) to the remote host and symlink `bin/storage-audit` (and optionally `bin/cpfs-audit`) into `~/.local/bin`.
2. **Installing helper binaries**:
   ```bash
   scripts/install_tools.sh --only duckdb,gdu,dua,pwalk --pwalk-threads 16
   ```
   - If the remote host has slow or blocked GitHub access, clone `fizwit/filesystem-reporting-tools` (~38 KiB) locally and stream the tarball over SSH before compiling.
3. **`pwalk` compilation details** (handled automatically by `install_tools.sh`):
   - Upstream defines `MAXTHRDS` in **both** `pwalk.h` and `pwalk.c`. Patching only `pwalk.c` causes a `tdslot` conflicting-type compile error.
   - Must compile with `-DPWALK -pthread` and link `pwalk.c version.c exclude.c fileProcess.c changeOwn.c`.
   - `install_tools.sh` writes `<bin>/pwalk.storage-audit-threads` (`<threads> <sha256>`). `storage-audit walk` verifies this stamp (and also accepts legacy `pwalk.cpfs-audit-threads`) before trusting `pwalk` under `--engine auto`.
4. **`pwalk` runtime quirk**:
   - In `ps`, `pwalk`'s main thread appears as `[pwalk] <defunct>` (`ZNl`) because `pwalk.c` exits the main thread via `pthread_exit(NULL)` while worker threads continue scanning. Check thread activity with `ps -L -p <PID>` and monitor CSV byte growth rather than assuming it hung.
   - Always pass `--root <SCAN_ROOT>` to `storage-audit report` when reading raw `pwalk` CSV output.

## 3. Production Benchmark Reference (100 TiB CPFS)

On an 88-core Linux host with 2.2 TiB local `/tmp` scanning a 100 TiB CPFS (`fuse.aliyun-alinas-efc`) containing 41.86M regular files + 6.04M dirs:
- **Walk (`pwalk`, `MAXTHRDS=16`, `nice -n 10`)**: `28m 58s` (`~28,000 entries/sec`), `0` errors, `12.05 GB` uncompressed CSV.
- **DuckDB v2.0.1 full multi-dimensional report**: `51 s` (all depth/user/age/size/extension/top-file/cold-dir CSVs + `report.md` + `summary.json`, total pulled bundle `~3.1 MiB`).
- **Containerized clusters note**: When containers run as `UID 0 (root)`, `by_user.csv` collapses to `root`; rely on `by_depth_1.csv` / `by_depth_2.csv` as the true ownership axis.

## 4. Launch-Verify-Return Pattern for Long Remote Jobs

For full-volume scans or multi-TiB archives:
1. Check `df -h /tmp` (local staging/CSV space) and ensure no competing audit holds the lock.
2. Launch detached (`nohup nice -n 10 ... > run.log 2>&1 &`), record PID and start timestamp.
3. Verify after ~10-15s that the PID is alive and output bytes are growing (or `MANIFEST.json` / first shard is progressing).
4. Report live status cleanly and avoid tight polling loops. When complete, verify exit codes (`walk_rc=0`, `report_rc=0` or `verify-archive` `"ok": true`) before pulling back lightweight summary artifacts.

## 5. FUSE-Safe Cold Archiving Guidelines

Why stage-and-shard instead of `cp -a` / `rsync` directly onto `ossfs2` / `s3fs`:
- Object-FUSE mounts reject or break on random seeks, symlinks, hardlinks, and high-QPS tiny-file metadata writes.
- `storage-audit archive` streams `tar` (optionally through `pigz`/`gzip`) into a bounded local `/tmp` shard, publishes that shard to the FUSE target in a single sequential write, reads it back to verify SHA-256 against the local digest, and immediately deletes the local staged shard.

Measured live performance (`CPFS -> /mnt/oss_research` via `ossfs2`):
- **Uncompressed binary/ML tree** (`--compress none --shard-size 2G` or `4G`): `~130 MiB/s` end-to-end (`~460 GiB/hour`), per-shard publish + SHA-256 readback `~400 MiB/s`; independent `verify-archive` `~1.1 GiB/s`.
- **Small-file / text / JSON tree** (`--compress pigz --pigz-threads 16 --shard-size 4G`): `~3x+` size reduction and eliminates millions of tiny objects on OSS.

Restore from sharded archive:
```bash
# Uncompressed shards (.tar.partNNNN)
cat /mnt/oss_research/archive/my_dir/archive.tar.part* | tar -xf - -C /restore/target

# Gzip/pigz compressed shards (.tar.gz.partNNNN)
cat /mnt/oss_research/archive/my_dir/archive.tar.gz.part* | tar -xzf - -C /restore/target
```

## 6. Bidirectional Mapping and Post-Archive Source Cleanup

- Always maintain bidirectional path records between source storage and object-storage archives:
  - **Reverse (OSS -> Source)**: `<ARCHIVE_DIR>/MANIFEST.json` records `source_path`, shard list, and `restore_cmd`.
  - **Forward (Source -> OSS)**: `<source_parent>/<source_name>.MOVED_TO_OSS.md` tombstone stub + central `ARCHIVE_INDEX.jsonl` and `ARCHIVE_INDEX.md` ledgers (stored in both the OSS archive root and the source volume root).
  - Writes targeting `ossfs2` / `s3fs` automatically use single sequential write + full SHA-256 readback (never `os.replace`); POSIX targets use atomic rename + readback.
- Use `storage-audit purge-verified <ARCHIVE_DIR> --yes-delete-source --index-dir ...` for verified source cleanup:
  - Enforces hard gates: valid `verify-archive` (`"ok": true`), live manifest/SHA256SUMS/shard-size consistency, non-mountpoint/non-symlink/non-overlapping source path, and readback-verified bidirectional mapping written BEFORE any deletion begins.
  - Deletes top-level subtrees with bounded parallel workers (`--workers 8` default), avoiding single-threaded `rm -rf` stalls on multi-million-file trees, then updates the tombstone and all `ARCHIVE_INDEX.{jsonl,md}` ledgers to `source_status: "deleted"` with timestamp.
