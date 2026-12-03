#!/usr/bin/env bash
set -euo pipefail

components=(local-toolkit storage-audit aliyun-pai conversation-organizer
            codex-ssh-manager dsw-watchdog dsw-cpu-keepalive)
local_profile='local-toolkit conversation-organizer'
cluster_profile="$local_profile codex-ssh-manager storage-audit"
pai_profile="$cluster_profile aliyun-pai dsw-watchdog dsw-cpu-keepalive"

list_components() {
    printf 'Components:\n'
    printf '  %s\n' "${components[@]}"
    printf '\nProfiles:\n  local: %s\n  cluster: %s\n  pai: %s\n  all: %s\n' \
        "$local_profile" "$cluster_profile" "$pai_profile" "$pai_profile"
}

usage() {
    cat <<'EOF'
Usage: install.sh (--profile NAME | --only COMPONENT[,COMPONENT...]) [OPTIONS]
       install.sh --list | --help

  --profile NAME       Select a profile.
  --only COMPONENTS    Select a comma-separated list of components.
  --uninstall          Remove selected links into this repository.
  --dry-run            Print planned actions without changing the filesystem.
  --force              Replace or remove conflicting files, links, and empty directories.
  --plugins-dir PATH   Default: ${HOME}/.gemini/config/plugins
  --skills-dir PATH    Default: ${HOME}/.gemini/config/skills
  --bin-dir PATH       Default: ${HOME}/.local/bin
  --list               List components and profiles.
  -h, --help           Show this help.

EOF
    list_components
}

die() {
    printf 'install.sh: %s\n' "$1" >&2
    exit "${2:-1}"
}

absolute_path() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *)  printf '%s/%s\n' "$PWD" "$1" ;;
    esac
}

# Resolve existing ancestors physically and normalize directories that do not exist yet.
directory_path() {
    local path=${1%/} parent
    path=${path:-/}
    if [[ -d "$path" ]]; then
        (CDPATH= cd -P -- "$path" && pwd -P)
        return
    fi
    [[ ! -e "$path" && ! -L "$path" ]] || return 1
    parent=$(directory_path "${path%/*}") || return 1
    case "${path##*/}" in
        ''|.) printf '%s\n' "$parent" ;;
        ..)
            parent=${parent%/*}
            printf '%s\n' "${parent:-/}"
            ;;
        *) printf '%s/%s\n' "${parent%/}" "${path##*/}" ;;
    esac
}

resolve_target() {
    local path=$1 target parent leaf hops=0
    while [[ -L "$path" ]]; do
        (( hops < 40 )) || return 1
        hops=$((hops + 1))
        target=$(readlink "$path") || return 1
        case "$target" in
            /*) path=$target ;;
            *)  path="${path%/*}/$target" ;;
        esac
    done
    leaf=${path##*/}
    if [[ -d "$path" || -z "$leaf" || "$leaf" == . || "$leaf" == .. ]]; then
        directory_path "$path"
    else
        parent=$(directory_path "${path%/*}") || return 1
        printf '%s/%s\n' "${parent%/}" "$leaf"
    fi
}

points_into_repo() {
    local target
    target=$(resolve_target "$1") || return 1
    [[ "$target" == "$repo_dir" || "$target" == "$repo_dir/"* ]]
}

directory_is_empty() (
    shopt -s dotglob nullglob
    set -- "$1"/*
    (( $# == 0 ))
)

contains_component() {
    local wanted=$1 candidate
    shift
    for candidate; do
        if [[ "$candidate" == "$wanted" ]]; then
            return 0
        fi
    done
    return 1
}

selection=
uninstall=false
dry_run=false
force=false
plugins_dir=
skills_dir=
bin_dir=

while (( $# > 0 )); do
    case "$1" in
        --list) list_components; exit 0 ;;
        -h|--help) usage; exit 0 ;;
        --profile|--only|--plugins-dir|--skills-dir|--bin-dir)
            [[ -n ${2:-} && "$2" != --* ]] || die "$1 requires a value." 2
            case "$1" in
                --profile|--only)
                    [[ -z "$selection" ]] || die 'Specify one of --profile and --only once.' 2
                    selection=$2
                    selector=$1
                    ;;
                --plugins-dir) plugins_dir=$2 ;;
                --skills-dir) skills_dir=$2 ;;
                --bin-dir) bin_dir=$2 ;;
            esac
            shift
            ;;
        --uninstall) uninstall=true ;;
        --dry-run) dry_run=true ;;
        --force) force=true ;;
        *) die "Unknown option: $1. See --help." 2 ;;
    esac
    shift
done

if [[ -z "$selection" ]]; then
    usage >&2
    exit 2
fi
if [[ "$selector" == --profile ]]; then
    case "$selection" in
        local) selection=$local_profile ;;
        cluster) selection=$cluster_profile ;;
        pai|all) selection=$pai_profile ;;
        *) die "Unknown profile: $selection." 2 ;;
    esac
    IFS=' ' read -r -a selected <<< "$selection"
else
    case "$selection" in
        ,*|*,|*,,*|*$'\n'*) die '--only requires a comma-separated list of component names.' 2 ;;
    esac
    IFS=, read -r -a selected <<< "$selection"
    for component in "${selected[@]}"; do
        contains_component "$component" "${components[@]}" || die "Unknown component: $component." 2
    done
fi

installer=$(resolve_target "$(absolute_path "${BASH_SOURCE[0]}")")
repo_dir=${installer%/*}
plugins_dir=${plugins_dir:-"$HOME/.gemini/config/plugins"}
skills_dir=${skills_dir:-"$HOME/.gemini/config/skills"}
bin_dir=${bin_dir:-"$HOME/.local/bin"}

sources=()
destinations=()
actions=()
link_count=0

add_link() {
    local source="$repo_dir/$1" parent destination previous index
    parent=$(directory_path "$(absolute_path "$2")") || die "Invalid destination directory: $2."
    destination="${parent%/}/$3"
    for (( index = 0; index < link_count; index++ )); do
        previous=${destinations[index]}
        case "$destination" in
            "$previous"|"$previous/"*) die "Selected destinations overlap: $destination and $previous." ;;
        esac
        case "$previous" in
            "$destination/"*) die "Selected destinations overlap: $destination and $previous." ;;
        esac
    done
    sources[link_count]=$source
    destinations[link_count]=$destination
    link_count=$((link_count + 1))
}

for component in "${components[@]}"; do
    contains_component "$component" "${selected[@]}" || continue
    case "$component" in
        local-toolkit)
            add_link plugins/local-toolkit "$plugins_dir" local-toolkit
            add_link plugins/local-toolkit/bin/ag-peek "$bin_dir" ag-peek
            ;;
        storage-audit)
            add_link plugins/storage-audit "$plugins_dir" storage-audit
            add_link plugins/storage-audit/bin/storage-audit "$bin_dir" storage-audit
            add_link plugins/storage-audit/bin/cpfs-audit "$bin_dir" cpfs-audit
            ;;
        aliyun-pai|conversation-organizer)
            add_link "skills/$component" "$skills_dir" "$component"
            ;;
        codex-ssh-manager)
            add_link ops/codex-ssh-manager/codex-ssh-manager "$bin_dir" codex-ssh-manager
            ;;
        dsw-watchdog)
            add_link ops/dsw-watchdog/dsw_watchdog.py "$bin_dir" dsw-watchdog
            ;;
        dsw-cpu-keepalive)
            add_link ops/dsw-cpu-keepalive/dsw_cpu_keepalive.py "$bin_dir" dsw-cpu-keepalive
            ;;
    esac
done

plan_link() {
    local source=$1 destination=$2
    if ! "$uninstall"; then
        [[ -e "$source" ]] || die "Missing link target: $source."
        [[ -d "$source" || -x "$source" ]] || die "Link target is not executable: $source."
        if [[ -L "$destination" && "$(readlink "$destination")" == "$source" ]]; then
            printf 'ok\n'
            return
        fi
    fi

    if [[ ! -L "$destination" && ! -e "$destination" ]]; then
        if "$uninstall"; then
            printf 'skip\n'
        else
            printf 'link\n'
        fi
        return
    fi
    if "$uninstall" && [[ -L "$destination" ]] && points_into_repo "$destination"; then
        printf 'remove\n'
        return
    fi
    if ! "$force"; then
        if "$uninstall"; then
            printf 'skip\n'
            return
        fi
        die "Destination already exists: $destination. Use --force to replace it."
    fi
    if [[ ! -L "$destination" && "$destination" -ef "$source" ]]; then
        die "Destination is a repository source: $destination."
    fi
    if [[ ! -L "$destination" && -d "$destination" ]] && ! directory_is_empty "$destination"; then
        die "Destination is a non-empty directory: $destination."
    fi
    if "$uninstall"; then
        printf 'remove\n'
    else
        printf 'replace\n'
    fi
}

remove_destination() {
    if [[ ! -L "$1" && -d "$1" ]]; then
        rmdir -- "$1"
    else
        rm -f -- "$1"
    fi
}

# Check the entire selection before making changes.
for (( index = 0; index < link_count; index++ )); do
    actions[index]=$(plan_link "${sources[index]}" "${destinations[index]}")
done
for (( index = 0; index < link_count; index++ )); do
    source=${sources[index]}
    destination=${destinations[index]}
    action=${actions[index]}
    case "$action" in
        link|replace) printf '[%s] %s -> %s\n' "$action" "$destination" "$source" ;;
        *) printf '[%s] %s\n' "$action" "$destination" ;;
    esac
    if "$dry_run"; then
        continue
    fi
    case "$action" in
        remove)
            if "$force"; then
                remove_destination "$destination"
            elif [[ -L "$destination" ]] && points_into_repo "$destination"; then
                rm -f -- "$destination"
            fi
            ;;
        link|replace)
            mkdir -p -- "${destination%/*}/"
            if [[ "$action" == replace ]]; then
                remove_destination "$destination"
            fi
            ln -sn -- "$source" "$destination"
            ;;
    esac
done
