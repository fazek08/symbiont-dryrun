#!/usr/bin/env bash
set -euo pipefail

LOCKFILE="/run/symbiont-tiering-gc.lock"
exec 202>"$LOCKFILE"
flock -n 202 || exit 0

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - 80% WATERMARK & 30-DAY ZPAQ IDLE MICRO-BATCH ARCHIVER
# ==============================================================================

PROJECTS_DIR="/nitro/creative_projects"
DOWNLOADS_DIR="/nitro/downloads"
COLD_DOWNLOADS_DIR="/pool/cold_downloads"
VAULT_ARCHIVE="/pool/vault_zpaq/projects.zpaq"

if pgrep -x 'ffmpeg|blender|resolve' >/dev/null 2>&1; then
    exit 0
fi

gpu_util=""
for busy_node in /sys/class/drm/card*/device/gpu_busy_percent; do
    if [[ -r "$busy_node" ]]; then
        gpu_util="$(tr -d ' \n' < "$busy_node" 2>/dev/null || true)"
        break
    fi
done
if [[ -z "$gpu_util" ]] && command -v nvidia-smi >/dev/null 2>&1; then
    gpu_util="$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -d ' ' || echo 0)"
fi
if [[ "$gpu_util" =~ ^[0-9]+$ && "$gpu_util" -ge 25 ]]; then
    exit 0
fi

# Mount-namespace független (st_dev, st_ino) nyitott fájlleíró ellenőrzés (virtiofsd pivot_root kompatibilis)
has_open_files() {
    [[ -e "$1" ]] || return 1
    python3 - "$1" << 'PY'
import os, stat, sys

root = sys.argv[1]
try:
    root_st = os.lstat(root)
except OSError:
    sys.exit(1)

target_inodes = {(root_st.st_dev, root_st.st_ino)}
if stat.S_ISDIR(root_st.st_mode):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
                target_inodes.add((st.st_dev, st.st_ino))
            except OSError:
                pass

for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    fd_dir = f"/proc/{pid}/fd"
    try:
        for fd in os.listdir(fd_dir):
            try:
                st = os.stat(os.path.join(fd_dir, fd))
                if (st.st_dev, st.st_ino) in target_inodes:
                    sys.exit(0)
            except OSError:
                pass
    except OSError:
        pass
sys.exit(1)
PY
}

max_tree_mtime() {
    find "$1" -printf '%T@\n' 2>/dev/null | sort -n | tail -n 1 || echo "0"
}

NITRO_CAP="$(zpool list -H -o cap nitro | tr -d '%')"
if [[ "$NITRO_CAP" -ge 80 ]]; then
    mkdir -p "$COLD_DOWNLOADS_DIR"
    find "$DOWNLOADS_DIR" -mindepth 1 -maxdepth 1 -mtime +1 -print0 | while IFS= read -r -d '' item; do
        has_open_files "$item" && continue
        rsync -a --remove-source-files "$item" "$COLD_DOWNLOADS_DIR/" || true
        find "$item" -type d -empty -delete 2>/dev/null || true
    done
    NITRO_CAP="$(zpool list -H -o cap nitro | tr -d '%')"
    if [[ "$NITRO_CAP" -ge 80 && -d "/nitro/render_cache" ]]; then
        find "/nitro/render_cache" -mindepth 1 -maxdepth 1 ! -name "export_queue" -mtime +7 -print0 | while IFS= read -r -d '' cache_item; do
            has_open_files "$cache_item" && continue
            rm -rf "$cache_item" || true
        done
    fi
    zpool trim nitro || true
fi

mkdir -p "$(dirname "$VAULT_ARCHIVE")"

while IFS= read -r -d '' proj_dir; do
    proj_name="$(basename "$proj_dir")"

    [[ "$proj_name" == *_ACTIVE ]] && continue
    [[ "$proj_name" == "Desktop" || "$proj_name" == "Documents" || "$proj_name" == "Downloads" || "$proj_name" == "Exports" ]] && continue
    [[ -f "${proj_dir}/.keep" ]] && continue

    if find "$proj_dir" -mtime -30 -print -quit | grep -q .; then
        continue
    fi

    has_open_files "$proj_dir" && continue
    pre_mtime="$(max_tree_mtime "$proj_dir")"

    if (cd "$PROJECTS_DIR" && zpaqfranz a "$VAULT_ARCHIVE" "$proj_name" -m1 -b1024 -t12); then
        if has_open_files "$proj_dir"; then
            continue
        fi
        post_mtime="$(max_tree_mtime "$proj_dir")"
        if [[ "$post_mtime" != "$pre_mtime" ]]; then
            continue
        fi

        rm -rf "$proj_dir"
        cat > "${PROJECTS_DIR}/${proj_name}.archived" <<EOF
SYMBIONT_ZPAQ_STUB
ARCHIVE=${VAULT_ARCHIVE}
PROJECT=${proj_name}
ARCHIVED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
EOF
        chown 1000:1000 "$VAULT_ARCHIVE" "${PROJECTS_DIR}/${proj_name}.archived" 2>/dev/null || true

        NITRO_CAP="$(zpool list -H -o cap nitro | tr -d '%')"
        [[ "$NITRO_CAP" -lt 75 ]] && break
    fi

done < <(find "$PROJECTS_DIR" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\0' | sort -z -n | cut -z -d' ' -f2-)

mkdir -p "/var/cache"
for pool_pair in "nitro:/nitro/creative_projects" "pool:/pool/creative_assets"; do
    pool_name="${pool_pair%%:*}"
    dedup_root="${pool_pair#*:}"
    hash_db="/var/cache/symbiont_brt_${pool_name}.hash"
    [ -d "$dedup_root" ] || continue
    if [ -f "$hash_db" ] && [ "$(stat -c%s "$hash_db" 2>/dev/null || echo 0)" -gt 268435456 ]; then
        rm -f "$hash_db"
    fi
    dedup_targets=()
    for target_dir in "$dedup_root"/*/; do
        [ -d "$target_dir" ] || continue
        target_dir="${target_dir%/}"
        find "$target_dir" -type f -newermt "24 hours ago" -print -quit | grep -q . || continue
        has_open_files "$target_dir" && continue
        dedup_targets+=("$target_dir")
    done
    if [ "${#dedup_targets[@]}" -ne 0 ]; then
        duperemove -r -d \
            -b 1048576 \
            --dedupe-options=same,partial \
            --lookup-extents=no \
            --hashfile="$hash_db" \
            "${dedup_targets[@]}" >/dev/null 2>&1 || true
    fi
done
