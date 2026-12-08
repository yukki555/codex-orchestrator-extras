# Storage Audit

`storage-audit` 支持本地磁盘和 CPFS、Lustre、GPFS、NFS、CephFS 等共享存储的容量审计，可处理数百万至数千万条文件记录。扫描和转换只需要 Python 3.9+ 标准库。出报表还需要独立的 DuckDB CLI。扫描器只读取文件系统元数据，输出目录应位于扫描目标之外。

`bin/cpfs-audit` 和 `oss-report` 仍可在已有脚本中使用。

## 快速开始

```bash
export PATH="$HOME/.local/bin:$PATH"
scripts/install_tools.sh --dry-run
scripts/install_tools.sh --only duckdb
bin/storage-audit check --path /mnt/cpfs/project --json

bin/storage-audit quick /mnt/cpfs/project --tool python --depth 2 --top 20 --threads 16
bin/storage-audit walk /mnt/cpfs/project -o /data/audit/scan.csv.gz \
  --one-file-system --threads 16 --exclude '*/.cache' --exclude-file excludes.txt
bin/storage-audit report /data/audit/scan.csv.gz -o /data/audit/report \
  --depths 1,2,3 --cold-days 120 --cold-depth 2 --cold-min-mb 1024 --include-atime
```

- `quick --tool auto` 按 `dua → gdu → dust → python` 选择。四种引擎均接受线程限制。Python 和 gdu 将目录按深度分组，显示前 N 个目录。dust 使用自身的树形输出。dua 使用单层聚合，显示末尾最大的 N 项和总计。`--interactive` 在终端使用只读分页器。
- `walk` 写入 17 列 `pwalk --header` 兼容 CSV、`<output>.meta.json` 和默认启用的 `<output>.uid_map.json`。路径带 `.gz` 后缀或传入 `--gzip` 时启用压缩。`--no-uid-map` 可以关闭名称采集。
- `walk --engine auto` 优先使用可验证并发上限的 pwalk。通过 installer 编译的 pwalk 默认上限为 16，特定版本也可使用原生 `--threads`。若 pwalk 支持 `--one-file-system`，且当前挂载不是 `overlay`/`overlayfs`/`aufs`（这类叠加文件系统中普通文件与目录的 `st_dev` 不同），也不需要应用排除模式或跳过受阻的嵌套对象 FUSE 挂载点，walk 会将 `-x`/`--one-file-system` 转发给 pwalk。其余情况使用 Python walker。Python 按目录调度 worker，限制内存队列和打开的目录数，宽目录的待处理任务会溢出到临时文件。
- `--exclude` 支持绝对路径、相对路径前缀和 shell 风格 glob。单组件 glob 会匹配各层文件名。`--exclude-file` 每行读取一个模式。walker 跳过符号链接指向的内容，记录最多 50 条读取错误样例和总错误数。
- `quick --save-gdu-json /data/audit/scan.json.gz` 选用 gdu 并保存 v1 JSON。可用 `bin/storage-audit convert-gdu /data/audit/scan.json.gz -o /data/audit/scan.csv.gz` 转成 CSV，也可直接把 JSON 传给 `report`。导出中缺失的修改时间计入未知时间，含未知修改时间的目录不会进入冷目录清单。

## 报表口径

`report.md` 提供概览和各表预览。机器可读结果包括 `summary.json`、按目录深度与所有者分组的 CSV、时间与文件大小分布、扩展名、最大文件以及冷数据候选目录。用 `--now <Unix秒>` 可固定参考时间。报表会自动读取旁边的 UID 名称映射，也接受 `--uid-map /path/to/passwd` 或 JSON。

容量统计包含常规文件。磁盘容量使用 `st_blocks × 512`，缺少块数时使用 `st_size`。报表按 `(st_dev, inode)` 去重已知 inode，全局和每个目录桶分别去重。全局按路径字典序选择硬链接的代表条目，用于扩展名与最大文件统计。跨目录的硬链接可能在多个目录桶各计一次，目录桶比例使用全局去重后的磁盘容量作为分母。文件系统中的根层直属文件只计入全局及非目录维度，空目录计入目录总数。小文件阈值为 64 KiB。冷目录要求桶内所有常规文件都有已知 mtime，且最新 mtime 也达到指定年龄。访问时间受文件系统挂载策略影响。

## 挂载保护与对象存储清单

网络和并行文件系统的扫描线程最多 32，日常建议 8-16。检测到 ossfs、ossfs2、s3fs 等对象存储 FUSE 挂载时，`quick` 和 `walk` 默认返回退出码 3。POSIX 遍历会增加对象 API 请求量并可能触发限流。扫描上层目录时，`walk -x` 会跳过被保护的嵌套挂载。显式传入 `--allow-fuse-oss` 前请确认请求量与业务影响。

```bash
rclone ncdu --fast-list 'remote:bucket/prefix'
ossutil du 'oss://bucket/prefix/'  # ossutil 2.0
bin/storage-audit inventory-report inventory.csv.gz -o inventory-report --url-decode --depths 1,2
```

对象存储清单默认按 OSS Inventory 格式读取无表头的八列 `Bucket,Key,Size,LastModifiedDate,ETag,StorageClass,IsMultipartUploaded,EncryptionStatus`。有表头时传入 `--has-header`。自定义列序用 `--columns` 声明，至少包含 Bucket、Key、Size、LastModifiedDate 和 StorageClass。仅在对象 Key 使用百分号编码时开启 `--url-decode`。报表按 Bucket 和前缀聚合对象逻辑容量，提供存储类型、时间、扩展名和最大对象明细。

## 流式归档与恢复

```bash
src=/mnt/cpfs/project
dest=/mnt/oss_research/cpfs-archive/project
bin/storage-audit archive "$src" -o "$dest" --shard-size 4G --compress gzip --dry-run
bin/storage-audit archive "$src" -o "$dest" --shard-size 4G --compress gzip
bin/storage-audit verify-archive "$dest" --json > verify.json
bin/storage-audit record-mapping "$dest" --verify-json verify.json \
  --dest-uri "oss://bucket/cpfs-archive/project" --index-dir /mnt/oss_data/cpfs-archive --index-dir /mnt/cpfs --json
bin/storage-audit purge-verified "$dest" --verify-json verify.json \
  --dest-uri "oss://bucket/cpfs-archive/project" --index-dir /mnt/oss_data/cpfs-archive --index-dir /mnt/cpfs \
  --yes-delete-source --json
```

`record-mapping` 在源目录旁写入 `<原目录名>.MOVED_TO_OSS.md` 存根，并在指定的 `--index-dir` 维护 `ARCHIVE_INDEX.jsonl` 与 `ARCHIVE_INDEX.md`（对 FUSE 对象挂载采用单次顺序写入加全量回读校验，对 POSIX 采用原子替换加回读校验）。`purge-verified` 仅在归档复核通过且双向映射全部落盘并回读验证成功后，才以有界并发线程清理源目录，随后将存根与索引更新为 `deleted`。

`archive` 把一个 tar 数据流拆成连续分片。默认不压缩，`--compress gzip` 启用 gzip，`--compress pigz` 使用已安装的 pigz，默认 16 个线程，可用 `--pigz-threads` 调整。分片上限默认 4 GiB，`K/M/G/T` 和 `KiB/MiB/GiB/TiB` 均按 1024 换算。

每次只在本地磁盘暂存一个分片，将它顺序写入 ossfs2 等目标挂载，回读核对字节数和 SHA-256 后立即删除暂存文件。默认暂存于系统临时目录下的 `storage-audit-archive-stage`，可用 `--stage-dir` 指定本地磁盘。归档启动时要求至少预留分片上限加 64 MiB。分片结束后，在内存中依次暂存 `SHA256SUMS` 和 `MANIFEST.json`，各写入并回读一次。源、目标和暂存路径不能重叠，暂存路径禁止使用对象存储 FUSE 挂载。

`--dry-run` 报告归档参数、空间和挂载信息，并创建、回读校验和删除一个目标探测文件。`--no-verify` 跳过归档时的回读，仍生成校验清单。`verify-archive` 核对两份清单，并顺序回读所有分片，成功退出 0，失败退出 1 并报告具体文件。两条命令均支持 `--json`。

校验成功后，在归档目录执行 `MANIFEST.json` 的 `restore_cmd`，把 `/path/to/restore` 改为已创建的恢复目录。分片须按归档顺序拼接，再解压和提取。中断可能留下分片，`--force` 会清除旧归档文件再重新写入。若进程被强制终止并留下 `.cpfs_archive.lock`，确认目标没有活跃写入后再移除锁文件。

## DSW 与定时审计

将仓库复制到 DSW 实例，在实例本地运行 CLI。安装器支持 Linux x86_64/arm64 和 macOS，将工具写入 `${INSTALL_DIR:-$HOME/.local/bin}`。可用 `--only duckdb,gdu,dua,dust` 选择预编译工具，用 `--only pwalk --pwalk-threads 16` 从源码构建 pwalk。安装无需 sudo，也无需更改 pip 或 Conda 环境。

```bash
AUDIT_ROOT=/mnt/cpfs/project AUDIT_OUTPUT=/data/audits \
  bash scripts/remote_audit_example.sh
```

示例使用 `nice` 和可用时的 `ionice`，避免同一输出目录下的批任务重叠。每次扫描写入独立的带日期目录。cron 环境需提供包含 Python 和 DuckDB 的 `PATH`。在扫描主机上采集 UID/GID，给压缩 CSV 及 DuckDB 临时数据预留本地空间，并按审计保留周期管理输出。先用 `check` 确认挂载，再根据共享元数据服务负载安排扫描时段。

## 独立 SQL 与测试

编辑 `sql/posix_report.sql` 或 `sql/object_inventory_report.sql` 顶部的三个变量。POSIX 模板的 `scan_root = NULL` 会从深度 0 的目录推断根路径。对象存储清单模板的第二个变量定义无表头清单的列类型，可调整列顺序。模板使用 DuckDB 1.1 起支持的 `SET VARIABLE`。

```bash
duckdb -bail < sql/posix_report.sql
duckdb -bail < sql/object_inventory_report.sql
python3 -m unittest discover -s tests -v
```

测试默认从 `PATH` 选择 DuckDB CLI。也可设置 `CPFS_AUDIT_TEST_DUCKDB` 指定二进制路径。
