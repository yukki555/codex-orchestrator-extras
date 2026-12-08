#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'HELP'
Usage: scripts/install_tools.sh [--dry-run] [--only duckdb,gdu,dua,dust,pwalk] [--pwalk-threads N]

Install selected command-line tools into INSTALL_DIR (default ~/.local/bin).
The default installs duckdb, gdu, dua and dust. Select pwalk explicitly to build it.
HELP
}

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

choices=duckdb,gdu,dua,dust
pwalk_threads=16
dry_run=false
while (($#)); do
    case "$1" in
        --dry-run) dry_run=true; shift ;;
        --only)
            (($# >= 2)) || die "--only requires a comma-separated list."
            choices=$2; shift 2 ;;
        --pwalk-threads)
            (($# >= 2)) || die "--pwalk-threads requires a positive integer."
            pwalk_threads=$2; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown option $1" ;;
    esac
done

[[ "$pwalk_threads" =~ ^[0-9]{1,9}$ ]] && ((10#$pwalk_threads > 0)) ||
    die "--pwalk-threads requires a positive integer."
pwalk_threads=$((10#$pwalk_threads))
[[ "$choices" =~ ^[a-z]+(,[a-z]+)*$ ]] || die "--only requires a comma-separated list of tool names."
IFS=, read -r -a selected <<< "$choices"
for tool in "${selected[@]}"; do
    case "$tool" in duckdb|gdu|dua|dust|pwalk) ;; *) die "Unknown tool $tool" ;; esac
done

system=$(uname -s)
machine=$(uname -m)
case "$system" in Linux|Darwin) ;; *) die "Unsupported operating system $system" ;; esac
case "$machine" in
    x86_64) arch=amd64; rust_arch=x86_64 ;;
    aarch64|arm64) arch=arm64; rust_arch=aarch64 ;;
    *) die "Unsupported CPU architecture $machine" ;;
esac
install_dir=${INSTALL_DIR:-"$HOME/.local/bin"}
printf 'Platform %s/%s; destination %s\n' "$system" "$arch" "$install_dir"
if "$dry_run"; then
    for tool in "${selected[@]}"; do
        if [[ "$tool" == pwalk ]]; then
            printf 'Would compile pwalk with MAXTHRDS=%s\n' "$pwalk_threads"
        else
            printf 'Would install %s from a matching GitHub release archive\n' "$tool"
        fi
    done
    exit 0
fi

command -v python3 >/dev/null || die "Python 3 is required to read release metadata and archives."
mkdir -p "$install_dir"
stage=$(mktemp -d "$install_dir/.storage-audit-install.XXXXXX")
trap 'rm -rf "$stage"' EXIT

download_binary() {
    local tool=$1 repo asset
    case "$tool" in
        duckdb) repo=duckdb/duckdb ;;
        gdu) repo=dundee/gdu ;;
        dua) repo=Byron/dua-cli ;;
        dust) repo=bootandy/dust ;;
    esac
    command -v curl >/dev/null || die "curl is required for binary downloads."
    curl -fsSL --retry 3 "https://api.github.com/repos/$repo/releases/latest" -o "$stage/release.json"
    asset=$(python3 - "$stage/release.json" "$tool" "$system" "$arch" "$rust_arch" <<'PY'
import json
import re
import sys

metadata, tool, system, arch, rust_arch = sys.argv[1:]
with open(metadata, encoding="utf-8") as stream:
    assets = json.load(stream)["assets"]
if tool == "duckdb":
    patterns = ([f"duckdb-cli-linux-{arch}.tar.gz", f"duckdb_cli-linux-{arch}.zip",
                 f"duckdb-cli-linux-{arch}-musl.tar.gz"] if system == "Linux" else
                ["duckdb-cli-osx-universal.tar.gz", "duckdb_cli-osx-universal.zip",
                 f"duckdb-cli-osx-{arch}.tar.gz", f"duckdb_cli-osx-{arch}.zip"])
    patterns = [re.escape(name) for name in patterns]
elif tool == "gdu":
    patterns = [rf"gdu_{system.lower()}_{arch}\.t(?:gz|ar\.gz)"]
else:
    base = rf"{tool}-(?:v[^/]+-)?"
    targets = ([f"{rust_arch}-unknown-linux-musl", f"{rust_arch}-unknown-linux-gnu"]
               if system == "Linux" else [f"{rust_arch}-apple-darwin", "universal-apple-darwin"])
    patterns = [base + re.escape(target) + r"\.t(?:gz|ar\.gz)" for target in targets]

for pattern in patterns:
    for asset in assets:
        if re.fullmatch(pattern, asset["name"]):
            print(asset["browser_download_url"])
            sys.exit(0)
sys.exit(f"No matching {tool} release asset for {system}/{arch}.")
PY
    )
    curl -fsSL --retry 3 "$asset" -o "$stage/archive"
    python3 - "$stage/archive" "$stage/$tool" "$tool" "$system" "$arch" <<'PY'
import posixpath
import shutil
import sys
import tarfile
import zipfile

archive, output, tool, system, arch = sys.argv[1:]
names = {tool, f"gdu_{system.lower()}_{arch}"} if tool == "gdu" else {tool}
if zipfile.is_zipfile(archive):
    with zipfile.ZipFile(archive) as package:
        matches = [item for item in package.infolist()
                   if not item.is_dir() and posixpath.basename(item.filename) in names]
        if len(matches) != 1:
            sys.exit(f"Expected one {tool} executable in the release archive.")
        with package.open(matches[0]) as src, open(output, "wb") as dst:
            shutil.copyfileobj(src, dst)
else:
    with tarfile.open(archive) as package:
        matches = [item for item in package if item.isfile() and posixpath.basename(item.name) in names]
        if len(matches) != 1:
            sys.exit(f"Expected one {tool} executable in the release archive.")
        with package.extractfile(matches[0]) as src, open(output, "wb") as dst:
            shutil.copyfileobj(src, dst)
PY
}

build_pwalk() {
    command -v git >/dev/null && command -v cc >/dev/null || die "Building pwalk requires git and cc."
    git clone --depth 1 https://github.com/fizwit/filesystem-reporting-tools.git "$stage/source"
    local source src_dir extra
    local -a c_files
    source=$(python3 - "$stage/source" "$pwalk_threads" <<'PY'
from pathlib import Path
import re
import subprocess
import sys

repo, limit = sys.argv[1:]
tracked = subprocess.run(["git", "-C", repo, "ls-files", "-z"], check=True,
                         capture_output=True, text=True, shell=False).stdout.split("\0")
pattern = r"(?m)^([ \t]*#[ \t]*define[ \t]+MAXTHRDS[ \t]+)[0-9]+\b"
files = [Path(repo, name) for name in tracked if Path(name).name in ("pwalk.c", "pwalk.h")]
sources = [path for path in files if path.name == "pwalk.c"]
if len(sources) != 1:
    sys.exit("Expected one pwalk.c in the source repository.")
matches = 0
for path in files:
    patched, count = re.subn(pattern, lambda match: match[1] + limit, path.read_text())
    if count:
        path.write_text(patched)
        matches += count
if not matches:
    sys.exit("Expected a numeric MAXTHRDS definition in pwalk.c or pwalk.h.")
print(sources[0])
PY
    )
    src_dir=$(dirname "$source")
    c_files=("$source")
    for extra in version.c exclude.c fileProcess.c changeOwn.c; do
        [[ -f "$src_dir/$extra" ]] && c_files+=("$src_dir/$extra")
    done
    cc -O2 -DPW_MAXTHRDS="$pwalk_threads" -DPWALK -pthread "${c_files[@]}" -o "$stage/pwalk"
    python3 - "$stage/pwalk" "$pwalk_threads" <<'PY' > "$stage/pwalk.storage-audit-threads"
import hashlib
from pathlib import Path
import sys

print(sys.argv[2], hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())
PY
}

done_tools=,
for tool in "${selected[@]}"; do
    [[ "$done_tools" == *",$tool,"* ]] && continue
    if [[ "$tool" == pwalk ]]; then
        build_pwalk
        mv -f "$stage/pwalk.storage-audit-threads" "$install_dir/pwalk.storage-audit-threads"
    else
        download_binary "$tool"
    fi
    chmod 755 "$stage/$tool"
    mv -f "$stage/$tool" "$install_dir/$tool"
    done_tools+="$tool,"
    printf 'Installed %s\n' "$install_dir/$tool"
done
printf 'Add %s to PATH if it is not already present.\n' "$install_dir"
