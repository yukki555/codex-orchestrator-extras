SET VARIABLE input_csv = 'scan.csv.gz';
SET VARIABLE scan_root = NULL;
SET VARIABLE now_epoch = CAST(epoch(now()) AS BIGINT);

-- Report setup
SET TimeZone = 'UTC';

CREATE TEMP TABLE cpfs_entries AS
SELECT inode, "directory-depth" AS depth, filename, lower(coalesce(fileExtension, '')) AS extension,
       uid AS uid, coalesce(st_dev, 0) AS device, st_mode AS mode,
       coalesce(st_size, 0)::HUGEINT AS apparent_bytes,
       coalesce(st_blocks::HUGEINT * 512, st_size, 0)::HUGEINT AS disk_bytes,
       CASE WHEN coalesce(getvariable('zero_is_unknown'), false) THEN nullif(st_atime, 0)
            ELSE st_atime END AS atime,
       CASE WHEN coalesce(getvariable('zero_is_unknown'), false) THEN nullif(st_mtime, 0)
            ELSE st_mtime END AS mtime
FROM read_csv(
    getvariable('input_csv'), header=true, auto_detect=false, delim=',',
    compression=coalesce(getvariable('input_compression'), 'auto'),
    columns={
        'inode': 'UBIGINT', 'parent-inode': 'UBIGINT', 'directory-depth': 'INTEGER',
        'filename': 'VARCHAR', 'fileExtension': 'VARCHAR', 'UID': 'UBIGINT', 'GID': 'UBIGINT',
        'st_size': 'BIGINT', 'st_dev': 'UBIGINT', 'st_blocks': 'BIGINT', 'st_nlink': 'UBIGINT',
        'st_mode': 'VARCHAR', 'st_atime': 'BIGINT', 'st_mtime': 'BIGINT', 'st_ctime': 'BIGINT',
        'pw_fcount': 'BIGINT', 'pw_dirsum': 'HUGEINT'
    }
);

CREATE TEMP TABLE cpfs_settings AS
WITH inferred AS (
    SELECT min(filename) FILTER (WHERE depth = 0 AND starts_with(mode, '004')) AS root
    FROM cpfs_entries
)
SELECT coalesce(nullif(rtrim(coalesce(getvariable('scan_root'), root), '/'), ''), '/') AS scan_root,
       getvariable('now_epoch') AS now_epoch,
       coalesce(getvariable('cold_days'), 90) AS cold_days,
       getvariable('now_epoch') - coalesce(getvariable('cold_days'), 90)::BIGINT * 86400 AS cold_epoch
FROM inferred;

CREATE TEMP TABLE cpfs_files AS
SELECT inode, filename, extension, uid, device, apparent_bytes, disk_bytes, atime, mtime,
       string_split(
           CASE
               WHEN scan_root = '.' AND NOT starts_with(filename, './') THEN filename
               WHEN starts_with(filename, rtrim(scan_root, '/') || '/') THEN
                   substr(filename, length(rtrim(scan_root, '/')) + 2)
           END, '/'
       ) AS path_parts
FROM cpfs_entries CROSS JOIN cpfs_settings WHERE starts_with(mode, '010');

CREATE TEMP TABLE cpfs_unique AS
SELECT * EXCLUDE (path_parts) FROM cpfs_files WHERE coalesce(inode, 0) = 0
UNION ALL
SELECT * EXCLUDE (path_parts) FROM cpfs_files WHERE inode > 0
QUALIFY row_number() OVER (PARTITION BY device, inode ORDER BY filename) = 1;

CREATE TEMP TABLE uid_names (uid UBIGINT, username VARCHAR);

CREATE TEMP MACRO pct(part, total) AS coalesce(100.0 * part / nullif(total, 0), 0.0);
CREATE TEMP MACRO age_index(timestamp_epoch, reference_epoch) AS CASE
    WHEN timestamp_epoch > reference_epoch - 7 * 86400 THEN 1
    WHEN timestamp_epoch > reference_epoch - 30 * 86400 THEN 2
    WHEN timestamp_epoch > reference_epoch - 90 * 86400 THEN 3
    WHEN timestamp_epoch > reference_epoch - 180 * 86400 THEN 4
    WHEN timestamp_epoch >= reference_epoch - 365 * 86400 THEN 5
    ELSE 6
END;

CREATE TEMP MACRO cpfs_age(use_atime) AS TABLE
WITH labels AS (
    SELECT * FROM (VALUES (1, '<7d'), (2, '7-30d'), (3, '30-90d'),
                         (4, '90-180d'), (5, '180-365d'), (6, '>365d')) AS t(ord, bucket)
), timestamped AS (
    SELECT CASE WHEN use_atime THEN atime ELSE mtime END AS entry_time, apparent_bytes, disk_bytes
    FROM cpfs_unique
), totals AS (
    SELECT age_index(entry_time, now_epoch) AS ord, count(*) AS file_count,
           sum(apparent_bytes) AS apparent_bytes, sum(disk_bytes) AS disk_bytes
    FROM timestamped CROSS JOIN cpfs_settings WHERE entry_time IS NOT NULL GROUP BY ord
)
SELECT bucket, coalesce(file_count, 0) AS file_count, coalesce(apparent_bytes, 0) AS apparent_bytes,
       coalesce(disk_bytes, 0) AS disk_bytes, pct(disk_bytes, (SELECT sum(disk_bytes) FROM cpfs_unique)) AS pct_of_disk
FROM labels LEFT JOIN totals USING (ord) ORDER BY ord;

CREATE TEMP VIEW cpfs_summary AS
WITH entries AS (
    SELECT count(*) FILTER (WHERE starts_with(mode, '004')) AS total_directories,
           count(*) FILTER (WHERE starts_with(mode, '012')) AS symlinks,
           count(*) FILTER (WHERE NOT starts_with(mode, '004') AND NOT starts_with(mode, '010')
                            AND NOT starts_with(mode, '012')) AS special_entries
    FROM cpfs_entries
), raw AS (
    SELECT count(*) AS total_regular_files, coalesce(sum(apparent_bytes), 0) AS raw_apparent_bytes,
           coalesce(sum(disk_bytes), 0) AS raw_disk_bytes FROM cpfs_files
), unique_totals AS (
    SELECT count(*) AS unique_inodes, coalesce(sum(apparent_bytes), 0) AS apparent_bytes,
           coalesce(sum(disk_bytes), 0) AS disk_bytes,
           count(*) FILTER (WHERE apparent_bytes < 65536) AS small_files_count,
           count(*) FILTER (WHERE mtime <= cold_epoch) AS cold_files_count,
           count(*) FILTER (WHERE mtime IS NULL) AS unknown_mtime_files,
           coalesce(sum(disk_bytes) FILTER (WHERE mtime <= cold_epoch), 0) AS cold_bytes
    FROM cpfs_unique CROSS JOIN cpfs_settings
)
SELECT scan_root, now_epoch AS now, cold_days, total_regular_files, unique_inodes,
       total_regular_files - unique_inodes AS hardlink_duplicate_entries,
       raw_disk_bytes - disk_bytes AS hardlink_saved_bytes,
       raw_apparent_bytes - apparent_bytes AS hardlink_saved_apparent_bytes,
       total_directories, symlinks, special_entries, raw_apparent_bytes, raw_disk_bytes,
       apparent_bytes, disk_bytes, coalesce(disk_bytes / nullif(apparent_bytes, 0), 0.0) AS block_amplification_ratio,
       small_files_count, pct(small_files_count, unique_inodes) AS small_file_pct,
       cold_files_count, cold_bytes, pct(cold_bytes, disk_bytes) AS cold_pct, unknown_mtime_files
FROM entries CROSS JOIN raw CROSS JOIN unique_totals CROSS JOIN cpfs_settings;

CREATE TEMP MACRO cpfs_directory(bucket_depth) AS TABLE
WITH bucketed AS (
    SELECT inode, device, filename, apparent_bytes, disk_bytes, mtime,
           array_to_string(list_slice(path_parts, 1, bucket_depth), '/') AS bucket
    FROM cpfs_files WHERE len(path_parts) > bucket_depth
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY bucket, device, inode ORDER BY filename) AS inode_rank
    FROM bucketed WHERE inode > 0 AND bucket <> ''
    UNION ALL
    SELECT *, 1 AS inode_rank FROM bucketed WHERE coalesce(inode, 0) = 0 AND bucket <> ''
), totals AS (
    SELECT bucket, count(*) AS file_count, count(*) FILTER (WHERE inode_rank = 1) AS unique_inodes,
           sum(apparent_bytes) FILTER (WHERE inode_rank = 1) AS apparent_bytes,
           sum(disk_bytes) FILTER (WHERE inode_rank = 1) AS disk_bytes,
           count(*) FILTER (WHERE inode_rank = 1 AND apparent_bytes < 65536) AS small_files_count,
           min(mtime) AS oldest_mtime, max(mtime) AS newest_mtime, count(mtime) AS known_mtime
    FROM ranked GROUP BY bucket
)
SELECT CASE WHEN scan_root = '.' THEN bucket ELSE rtrim(scan_root, '/') || '/' || bucket END AS dir_path,
       file_count, unique_inodes, apparent_bytes, disk_bytes,
       pct(disk_bytes, (SELECT sum(disk_bytes) FROM cpfs_unique)) AS pct_of_disk,
       apparent_bytes / unique_inodes AS avg_file_bytes, pct(small_files_count, unique_inodes) AS small_file_pct,
       oldest_mtime, newest_mtime, known_mtime
FROM totals CROSS JOIN cpfs_settings;

CREATE TEMP VIEW cpfs_users AS
SELECT u.uid, coalesce(n.username, u.uid::VARCHAR, 'unknown') AS username, count(*) AS file_count,
       sum(apparent_bytes) AS apparent_bytes, sum(disk_bytes) AS disk_bytes,
       pct(sum(disk_bytes), (SELECT sum(disk_bytes) FROM cpfs_unique)) AS pct_of_disk,
       coalesce(sum(disk_bytes) FILTER (WHERE mtime <= cold_epoch), 0) AS cold_bytes,
       pct(sum(disk_bytes) FILTER (WHERE mtime <= cold_epoch), sum(disk_bytes)) AS cold_pct
FROM cpfs_unique u LEFT JOIN uid_names n ON u.uid = n.uid CROSS JOIN cpfs_settings
GROUP BY u.uid, n.username;

CREATE TEMP VIEW cpfs_sizes AS
WITH labels AS (
    SELECT * FROM (VALUES (1, '0 B'), (2, '1 B - 4 KiB'), (3, '4 KiB - 64 KiB'),
                         (4, '64 KiB - 1 MiB'), (5, '1 MiB - 100 MiB'),
                         (6, '100 MiB - 1 GiB'), (7, '>= 1 GiB')) AS t(ord, bucket)
), classified AS (
    SELECT CASE WHEN apparent_bytes = 0 THEN 1 WHEN apparent_bytes < 4096 THEN 2
                WHEN apparent_bytes < 65536 THEN 3 WHEN apparent_bytes < 1048576 THEN 4
                WHEN apparent_bytes < 104857600 THEN 5 WHEN apparent_bytes < 1073741824 THEN 6
                ELSE 7 END AS ord, apparent_bytes, disk_bytes
    FROM cpfs_unique
), totals AS (
    SELECT ord, count(*) AS file_count, sum(apparent_bytes) AS apparent_bytes, sum(disk_bytes) AS disk_bytes
    FROM classified GROUP BY ord
)
SELECT bucket, coalesce(file_count, 0) AS file_count,
       pct(file_count, (SELECT count(*) FROM cpfs_unique)) AS count_pct,
       coalesce(apparent_bytes, 0) AS apparent_bytes, coalesce(disk_bytes, 0) AS disk_bytes,
       pct(disk_bytes, (SELECT sum(disk_bytes) FROM cpfs_unique)) AS pct_of_disk,
       coalesce(disk_bytes / nullif(apparent_bytes, 0), 0.0) AS block_overhead_ratio
FROM labels LEFT JOIN totals USING (ord) ORDER BY ord;

CREATE TEMP VIEW cpfs_extensions AS
SELECT coalesce(nullif(extension, ''), '<no_ext>') AS extension, count(*) AS file_count,
       sum(apparent_bytes) AS apparent_bytes, sum(disk_bytes) AS disk_bytes,
       pct(sum(disk_bytes), (SELECT sum(disk_bytes) FROM cpfs_unique)) AS pct_of_disk
FROM cpfs_unique GROUP BY 1;

CREATE TEMP VIEW cpfs_largest AS
SELECT u.filename, u.uid, coalesce(n.username, u.uid::VARCHAR, 'unknown') AS username,
       u.apparent_bytes, u.disk_bytes,
       strftime(to_timestamp(u.mtime), '%Y-%m-%dT%H:%M:%SZ') AS mtime_iso
FROM cpfs_unique u LEFT JOIN uid_names n ON u.uid = n.uid;

CREATE TEMP MACRO cpfs_cold(bucket_depth, min_bytes) AS TABLE
SELECT d.* EXCLUDE (known_mtime)
FROM cpfs_directory(bucket_depth) d CROSS JOIN cpfs_settings
WHERE known_mtime = file_count AND newest_mtime <= cold_epoch AND disk_bytes >= min_bytes;

-- Standalone queries
SELECT * FROM cpfs_summary;
SELECT * EXCLUDE (known_mtime) FROM cpfs_directory(1) ORDER BY disk_bytes DESC, dir_path;
SELECT * EXCLUDE (known_mtime) FROM cpfs_directory(2) ORDER BY disk_bytes DESC, dir_path;
SELECT * EXCLUDE (known_mtime) FROM cpfs_directory(3) ORDER BY disk_bytes DESC, dir_path;
SELECT * FROM cpfs_users ORDER BY disk_bytes DESC, uid;
SELECT * FROM cpfs_age(false);
SELECT * FROM cpfs_sizes;
SELECT * FROM cpfs_extensions ORDER BY disk_bytes DESC, extension LIMIT 20;
SELECT * FROM cpfs_largest ORDER BY disk_bytes DESC, apparent_bytes DESC, filename LIMIT 20;
SELECT * FROM cpfs_cold(2, 0) ORDER BY disk_bytes DESC, dir_path;
