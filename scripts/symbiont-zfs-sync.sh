#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - CONTINUOUS ZFS SNAPSHOT REPLICATION (5-MIN / S4)
# ==============================================================================

LOCKFILE="/run/symbiont-zfs-sync.lock"
exec 200>"$LOCKFILE"

flock -w 120 200 || exit 0

DATASETS=(
    "nitro/creative_projects"
    "nitro/root/cachyos"
    "nitro/vm_os"
)

BACKUP_ROOT="pool/backup_nitro"
KEEP_SRC_SNAPSHOTS=6     # NVMe Special VDEV kímélése (30 perc helyi előzmény)
KEEP_DST_SNAPSHOTS=288   # 24 órás gördülő történet a paritásvédett pool-on
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

zfs list -H -o name "$BACKUP_ROOT" >/dev/null 2>&1 || zfs create -o primarycache=metadata -o recordsize=1M -o compression=zstd-3 "$BACKUP_ROOT"

for ds in "${DATASETS[@]}"; do
    sub="${ds#nitro/}"
    target="${BACKUP_ROOT}/${sub}"
    snap="${ds}@auto-${STAMP}"

    parent_ds="${target%/*}"
    if [[ "$parent_ds" != "$target" ]]; then
        zfs list -H -o name "$parent_ds" >/dev/null 2>&1 || zfs create -p -o canmount=off "$parent_ds"
    fi

    src_snaps="$(zfs list -H -t snapshot -o name -s creation "$ds" 2>/dev/null | awk -F@ '/@auto-/{print $2}' || true)"
    dst_snaps="$(zfs list -H -t snapshot -o name -s creation "$target" 2>/dev/null | awk -F@ '/@auto-/{print $2}' || true)"
    last_common="$(comm -12 <(printf '%s\n' "$src_snaps" | sort) <(printf '%s\n' "$dst_snaps" | sort) | tail -n 1 || true)"

    target_exists="$(zfs list -H -o name "$target" 2>/dev/null || true)"
    if [[ -n "$target_exists" && -n "$last_common" && "$(zfs get -Hpo value written "$ds" 2>/dev/null || echo 1)" -eq 0 ]]; then
        continue
    fi
    zfs snapshot "$snap"

    if [[ -n "$last_common" ]]; then
        zfs send -c -I "${ds}@${last_common}" "$snap" | zfs receive -u -F -o canmount=noauto "$target"
    else
        zfs send -c "$snap" | zfs receive -u -F -o canmount=noauto "$target"
    fi

    for pair in "${ds}:${src_snaps}:${KEEP_SRC_SNAPSHOTS}" "${target}:${dst_snaps}:${KEEP_DST_SNAPSHOTS}"; do
        pool_ds="${pair%%:*}"
        rest="${pair#*:}"
        prev_snaps="${rest%:*}"
        keep_n="${rest##*:}"
        all_snaps="$(printf '%s\n%s\n' "$prev_snaps" "auto-${STAMP}" | sed '/^$/d')"
        old_list="$(printf '%s\n' "$all_snaps" | head -n "-${keep_n}" | paste -sd, - || true)"
        if [[ -n "$old_list" ]]; then
            zfs destroy "${pool_ds}@${old_list}" || true
        fi
    done
done
