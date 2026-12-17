#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - ZFS Karbantartás (Scrub / NVMe Trim / @pre-upd rotáció)
# - Heti zpool trim nitro (NVMe Special VDEV 0.05 ms késleltetés megőrzése)
# - Havi eltolt zpool scrub (nitro és pool között min. 10 nap szünet)
# - @pre-upd-* snapshot rotáció (utolsó 5 db megőrzése datasetenként)
# ==============================================================================

STATE_DIR="/var/lib/symbiont"
KEEP_PRE_UPD="${KEEP_PRE_UPD:-5}"
NOW_EPOCH="$(date +%s)"

mkdir -p "$STATE_DIR"

pool_busy() {
    local pool="$1"
    zpool status "$pool" 2>/dev/null | grep -Eq "scrub in progress|resilver in progress|trimming"
}

days_since() {
    local f="$1"
    if [[ ! -r "$f" ]]; then
        echo 999
        return
    fi
    local prev
    prev="$(cat "$f" 2>/dev/null || echo 0)"
    [[ "$prev" =~ ^[0-9]+$ ]] || { echo 999; return; }
    echo $(( (NOW_EPOCH - prev) / 86400 ))
}

# 1. @pre-upd-* snapshot rotáció (utolsó KEEP_PRE_UPD db megőrzése)
for ds in nitro/root/cachyos nitro/vm_os; do
    if zfs list -H "$ds" >/dev/null 2>&1; then
        mapfile -t snaps < <(zfs list -H -t snapshot -o name -s creation "$ds" 2>/dev/null | grep "@pre-upd-" || true)
        total="${#snaps[@]}"
        if (( total > KEEP_PRE_UPD )); then
            del_count=$(( total - KEEP_PRE_UPD ))
            for (( i=0; i<del_count; i++ )); do
                zfs destroy "${snaps[$i]}" 2>/dev/null || true
                logger -t symbiont-zfs-maint "Régi pre-update snapshot törölve: ${snaps[$i]}"
            done
        fi
    fi
done

# 2. Heti NVMe Special VDEV TRIM a nitro poolon
NITRO_TRIM_FILE="${STATE_DIR}/last_trim_nitro"
if (( $(days_since "$NITRO_TRIM_FILE") >= 7 )); then
    if ! pool_busy nitro; then
        if zpool trim -w nitro 2>/dev/null; then
            echo "$NOW_EPOCH" > "$NITRO_TRIM_FILE"
            logger -t symbiont-zfs-maint "Heti zpool trim nitro elindítva."
        fi
    fi
fi

# 3. Havi eltolt scrub (nitro és pool nem fut egyszerre, min. 10 nap eltérés)
NITRO_SCRUB_FILE="${STATE_DIR}/last_scrub_nitro"
POOL_SCRUB_FILE="${STATE_DIR}/last_scrub_pool"

NITRO_AGE="$(days_since "$NITRO_SCRUB_FILE")"
POOL_AGE="$(days_since "$POOL_SCRUB_FILE")"

if ! pool_busy nitro && ! pool_busy pool; then
    if (( NITRO_AGE >= 28 )); then
        if zpool scrub nitro 2>/dev/null; then
            echo "$NOW_EPOCH" > "$NITRO_SCRUB_FILE"
            logger -t symbiont-zfs-maint "Havi zpool scrub nitro elindítva."
        fi
    elif (( POOL_AGE >= 28 && NITRO_AGE >= 10 )); then
        if zpool scrub pool 2>/dev/null; then
            echo "$NOW_EPOCH" > "$POOL_SCRUB_FILE"
            logger -t symbiont-zfs-maint "Havi zpool scrub pool elindítva."
        fi
    fi
fi
