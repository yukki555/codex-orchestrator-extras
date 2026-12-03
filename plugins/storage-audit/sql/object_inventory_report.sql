SET VARIABLE input_csv = 'inventory.csv.gz';
SET VARIABLE inventory_columns = {'Bucket': 'VARCHAR', 'Key': 'VARCHAR', 'Size': 'VARCHAR', 'LastModifiedDate': 'VARCHAR', 'ETag': 'VARCHAR', 'StorageClass': 'VARCHAR', 'IsMultipartUploaded': 'VARCHAR', 'EncryptionStatus': 'VARCHAR'};
SET VARIABLE now_epoch = CAST(epoch(now()) AS BIGINT);

-- Inventory source
CREATE TEMP VIEW inventory_source AS
SELECT * FROM read_csv(getvariable('input_csv'), header=false, auto_detect=false,
                       delim=',', columns=getvariable('inventory_columns'));

-- Report setup
SET TimeZone = 'UTC';

CREATE TEMP MACRO pct(part, total) AS coalesce(100.0 * part / nullif(total, 0), 0.0);

CREATE TEMP TABLE oss_objects AS
SELECT "Bucket" AS bucket, "Key" AS object_key, "Size"::UBIGINT::HUGEINT AS object_bytes,
       coalesce(nullif(trim("StorageClass"), ''), '<unknown>') AS storage_class,
       try_cast("LastModifiedDate" AS TIMESTAMPTZ) AS last_modified,
       string_split("Key", '/') AS parts
FROM inventory_source
WHERE "Bucket" IS NOT NULL AND "Key" IS NOT NULL;

CREATE TEMP TABLE oss_settings AS
SELECT getvariable('now_epoch') AS now_epoch, coalesce(getvariable('cold_days'), 90) AS cold_days,
       getvariable('now_epoch') - coalesce(getvariable('cold_days'), 90)::BIGINT * 86400 AS cold_epoch;

CREATE TEMP VIEW oss_summary AS
SELECT count(bucket) AS total_objects, count(DISTINCT bucket) AS total_buckets,
       coalesce(sum(object_bytes), 0) AS total_bytes, any_value(now_epoch) AS now,
       any_value(cold_days) AS cold_days,
       count(*) FILTER (WHERE epoch(last_modified) <= cold_epoch) AS cold_objects,
       coalesce(sum(object_bytes) FILTER (WHERE epoch(last_modified) <= cold_epoch), 0) AS cold_bytes,
       pct(sum(object_bytes) FILTER (WHERE epoch(last_modified) <= cold_epoch), sum(object_bytes)) AS cold_pct,
       count(bucket) FILTER (WHERE last_modified IS NULL) AS unknown_mtime_objects
FROM oss_settings LEFT JOIN oss_objects ON true
GROUP BY now_epoch, cold_days;

CREATE TEMP MACRO oss_prefix(bucket_depth) AS TABLE
WITH prefixes AS (
    SELECT bucket, array_to_string(list_slice(parts, 1, bucket_depth), '/') || '/' AS prefix,
           object_bytes, last_modified
    FROM oss_objects WHERE len(parts) > bucket_depth
)
SELECT bucket, prefix, count(*) AS object_count, sum(object_bytes) AS total_bytes,
       pct(sum(object_bytes), (SELECT sum(object_bytes) FROM oss_objects)) AS pct_of_bytes,
       coalesce(sum(object_bytes) FILTER (WHERE epoch(last_modified) <= cold_epoch), 0) AS cold_bytes
FROM prefixes CROSS JOIN oss_settings GROUP BY bucket, prefix;

CREATE TEMP VIEW oss_classes AS
SELECT storage_class, count(*) AS object_count, sum(object_bytes) AS total_bytes,
       pct(sum(object_bytes), (SELECT sum(object_bytes) FROM oss_objects)) AS pct_of_bytes,
       coalesce(sum(object_bytes) FILTER (WHERE epoch(last_modified) <= cold_epoch), 0) AS cold_bytes
FROM oss_objects CROSS JOIN oss_settings GROUP BY storage_class;

CREATE TEMP VIEW oss_age AS
WITH labels AS (
    SELECT * FROM (VALUES (1, '<7d'), (2, '7-30d'), (3, '30-90d'),
                         (4, '90-180d'), (5, '180-365d'), (6, '>365d')) AS t(ord, age_bucket)
), classified AS (
    SELECT CASE WHEN last_modified > to_timestamp(now_epoch - 7 * 86400) THEN 1
                WHEN last_modified > to_timestamp(now_epoch - 30 * 86400) THEN 2
                WHEN last_modified > to_timestamp(now_epoch - 90 * 86400) THEN 3
                WHEN last_modified > to_timestamp(now_epoch - 180 * 86400) THEN 4
                WHEN last_modified >= to_timestamp(now_epoch - 365 * 86400) THEN 5
                ELSE 6 END AS ord, object_bytes
    FROM oss_objects CROSS JOIN oss_settings WHERE last_modified IS NOT NULL
), totals AS (
    SELECT ord, count(*) AS object_count, sum(object_bytes) AS total_bytes FROM classified GROUP BY ord
)
SELECT age_bucket AS bucket, coalesce(object_count, 0) AS object_count, coalesce(total_bytes, 0) AS total_bytes,
       pct(total_bytes, (SELECT sum(object_bytes) FROM oss_objects)) AS pct_of_bytes
FROM labels LEFT JOIN totals USING (ord) ORDER BY ord;

CREATE TEMP VIEW oss_extensions AS
SELECT coalesce(nullif(lower(regexp_extract(list_extract(parts, -1), '^.*[^.].*\.([^.]+)$', 1)), ''), '<no_ext>') AS extension,
       count(*) AS object_count, sum(object_bytes) AS total_bytes,
       pct(sum(object_bytes), (SELECT sum(object_bytes) FROM oss_objects)) AS pct_of_bytes
FROM oss_objects GROUP BY 1;

CREATE TEMP VIEW oss_largest AS
SELECT bucket, object_key AS key, object_bytes AS total_bytes, storage_class,
       strftime(last_modified, '%Y-%m-%dT%H:%M:%S.%gZ') AS last_modified_iso
FROM oss_objects;

-- Standalone queries
SELECT * FROM oss_summary;
SELECT * FROM oss_prefix(1) ORDER BY total_bytes DESC, bucket, prefix;
SELECT * FROM oss_prefix(2) ORDER BY total_bytes DESC, bucket, prefix;
SELECT * FROM oss_classes ORDER BY total_bytes DESC, storage_class;
SELECT * FROM oss_age;
SELECT * FROM oss_extensions ORDER BY total_bytes DESC, extension LIMIT 20;
SELECT * FROM oss_largest ORDER BY total_bytes DESC, bucket, key LIMIT 20;
