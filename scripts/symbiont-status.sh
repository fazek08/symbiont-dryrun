#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - Állapotjelentő CLI & Plasma 6 Widget kimenet
# Használat:
#   symbiont-status.sh           -> 1 soros Plasma 6 Command Output widget mód
#   symbiont-status.sh --full    -> Részletes CLI állapotjelentés
# ==============================================================================

STATUS_JSON="${SYMBIONT_RUN_DIR:-/run/symbiont}/status.json"
MODE="${1:---compact}"

read_json_val() {
    local key="$1"
    [[ -r "$STATUS_JSON" ]] || return 0
    awk -v k="$key" '
    { buf = buf " " $0 }
    END {
        pat = "\"" k "\"[ \t]*:[ \t]*(\"[^\"]*\"|-?[0-9]+(\\.[0-9]+)?|true|false|null)"
        if (match(buf, pat)) {
            m = substr(buf, RSTART, RLENGTH)
            sub(/^[^:]*:[ \t]*/, "", m)
            gsub(/^"|"$/, "", m)
            print m
        }
    }' "$STATUS_JSON"
}

VM_STATE="$(read_json_val state)"
RAM_TGT_MIB="$(read_json_val ram_target_mib)"
RAM_MAX_MIB="$(read_json_val ram_max_mib)"
GUEST_FREE_MIB="$(read_json_val guest_free_mib)"
MEM_CONN="$(read_json_val mem_connected)"
CTRL_CONN="$(read_json_val ctrl_connected)"

[[ -n "$VM_STATE" ]] || VM_STATE="OFFLINE"
[[ "$RAM_TGT_MIB" =~ ^[0-9]+$ ]] || RAM_TGT_MIB=0
[[ "$RAM_MAX_MIB" =~ ^[0-9]+$ ]] || RAM_MAX_MIB=49152
[[ "$GUEST_FREE_MIB" =~ ^[0-9]+$ ]] || GUEST_FREE_MIB=0
RAM_TGT_G=$(( ${RAM_TGT_MIB:-0} / 1024 ))
RAM_MAX_G=$(( ${RAM_MAX_MIB:-49152} / 1024 ))
GUEST_FREE_G="$(awk -v m="${GUEST_FREE_MIB:-0}" 'BEGIN { printf "%.1f", m / 1024.0 }')"

NITRO_CAP="$(zpool list -H -o cap nitro 2>/dev/null || echo "N/A")"
POOL_CAP="$(zpool list -H -o cap pool 2>/dev/null || echo "N/A")"
NVENC_ACTIVE=0
pgrep -f "hevc_nvenc" >/dev/null 2>&1 && NVENC_ACTIVE=1

if [[ "$MODE" != "--full" ]]; then
    OUT="VM: ${VM_STATE} | ${RAM_TGT_G}/${RAM_MAX_G}G | Nitro ${NITRO_CAP}"
    [[ "$NVENC_ACTIVE" -eq 1 ]] && OUT="${OUT} | NVENC"
    echo "$OUT"
    exit 0
fi

svc_state() {
    systemctl is-active "$1" 2>/dev/null || echo "inactive"
}

VFS_COUNT="$(pgrep -cx virtiofsd 2>/dev/null || echo 0)"
GH_RUNNING="stopped"
pgrep -f '(^|/)guesthouse-daemon( |$)' >/dev/null 2>&1 && GH_RUNNING="running"
LAST_SYNC="$(systemctl show -p ExecMainExitTimestamp --value symbiont-zfs-sync.service 2>/dev/null || echo "n/a")"

cat <<EOF
=== Symbiont V6 Guesthouse Status ===
VM State       : ${VM_STATE} (vsock ctrl=${CTRL_CONN:-false}, mem=${MEM_CONN:-false})
Guest RAM      : ${RAM_TGT_G} / ${RAM_MAX_G} GiB (Free: ${GUEST_FREE_G} GiB)
Services       : vm=$(svc_state symbiont-vm.service) | daemon=$(svc_state symbiont-host-daemon.service) | nvenc=$(svc_state symbiont-nvenc-watcher.service)
Daemons        : guesthouse=${GH_RUNNING} | virtiofsd=${VFS_COUNT}/6 | nvenc_active=${NVENC_ACTIVE}
ZFS Capacity   : nitro=${NITRO_CAP} | pool=${POOL_CAP}
Last ZFS Sync  : ${LAST_SYNC}
EOF
