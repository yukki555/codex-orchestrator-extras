#!/usr/bin/env bash
set -euo pipefail

# Set AUDIT_ROOT and AUDIT_OUTPUT in DSW or the cron job. Cron should also set PATH.
root=${AUDIT_ROOT-${CPFS_ROOT:-}}
: "${root:?Set AUDIT_ROOT to the directory to audit.}"
base=${AUDIT_OUTPUT:-"$HOME/storage-audits"}
threads=${AUDIT_THREADS:-16}
toolkit=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
audit=${STORAGE_AUDIT_BIN:-${CPFS_AUDIT_BIN:-"$toolkit/bin/storage-audit"}}

# Keep audit artifacts off the scanned tree, including when a symlink points into it.
python3 - "$root" "$base" <<'PY'
import os
import sys

root, output = map(os.path.realpath, sys.argv[1:])
if os.path.commonpath([root, output]) == root:
    sys.exit("AUDIT_OUTPUT must be outside AUDIT_ROOT.")
PY

umask 077
mkdir -p "$base"
lock="$base/.audit-lock"
if ! mkdir "$lock"; then
    printf 'Cannot acquire audit lock %s\n' "$lock" >&2
    exit 75
fi
trap 'rmdir "$lock"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

dir=$(mktemp -d "$base/$(date -u +%Y%m%dT%H%M%SZ).XXXXXX")
priority=(nice -n 10)
if command -v ionice >/dev/null && ionice -c 3 true 2>/dev/null; then
    priority+=(ionice -c 3)
fi

"$audit" check --path "$root" --json > "$dir/check.json"
# Capture UID/GID names on the scanning host. -x keeps the audit on the starting device.
"${priority[@]}" "$audit" walk "$root" --threads "$threads" --one-file-system \
    --capture-uid-map -o "$dir/scan.csv.gz"
"${priority[@]}" "$audit" report "$dir/scan.csv.gz" --depths 1,2,3 \
    --cold-days 90 --cold-depth 2 -o "$dir/report"
printf 'Completed audit in %s\n' "$dir"

# Set retention according to capacity and policy. Review old audit output before removal.
# After a forced stop, verify no audit is running before removing a stale lock directory.
