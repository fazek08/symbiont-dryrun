#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - Off-Site 3-2-1 Mentés (rclone + atomikus ZFS snapshot)
# Konfiguráció: /etc/symbiont/offsite-backup.conf
#   RCLONE_REMOTE="gdrive_crypt:symbiont-v6"
#   BWLIMIT="10M"
# ==============================================================================

CONF_FILE="/etc/symbiont/offsite-backup.conf"
LOCK_FILE="/run/symbiont-offsite-backup.lock"
SYMB_UID="${SYMB_UID:-1000}"
SYMB_USER="$(id -nu "$SYMB_UID" 2>/dev/null || echo developer)"

RCLONE_REMOTE=""
BWLIMIT=""
RCLONE_BWLIMIT=""
RCLONE_CONFIG="${RCLONE_CONFIG:-}"
# shellcheck source=/dev/null
[[ -r "$CONF_FILE" ]] && source "$CONF_FILE"
BWLIMIT="${BWLIMIT:-${RCLONE_BWLIMIT:-10M}}"
if [[ -z "$RCLONE_CONFIG" && ! -r "/root/.config/rclone/rclone.conf" ]]; then
    SYMB_HOME="$(getent passwd "$SYMB_USER" | cut -d: -f6 || true)"
    if [[ -n "$SYMB_HOME" && -r "${SYMB_HOME}/.config/rclone/rclone.conf" ]]; then
        export RCLONE_CONFIG="${SYMB_HOME}/.config/rclone/rclone.conf"
    fi
fi

if [[ -z "$RCLONE_REMOTE" ]]; then
    logger -t symbiont-offsite "RCLONE_REMOTE nincs beállítva (${CONF_FILE}) — mentés kihagyva."
    exit 0
fi

command -v rclone >/dev/null 2>&1 || { echo "HIBA: rclone nincs telepítve!" >&2; exit 1; }

exec 9>"$LOCK_FILE"
flock -n 9 || { logger -t symbiont-offsite "Már fut egy off-site mentés, kihagyva."; exit 0; }

SNAP_NAME="offsite-tmp"
PROJ_DS="nitro/creative_projects"
SNAP_CREATED=0

cleanup() {
    if [[ "$SNAP_CREATED" -eq 1 ]]; then
        zfs destroy "${PROJ_DS}@${SNAP_NAME}" 2>/dev/null || true
    fi
}
trap cleanup EXIT

notify_err() {
    local msg="$1"
    logger -t symbiont-offsite -p user.err "$msg"
    local dbus_addr="unix:path=/run/user/${SYMB_UID}/bus"
    if [[ -S "/run/user/${SYMB_UID}/bus" ]] && command -v notify-send >/dev/null 2>&1; then
        if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
            su -s /bin/sh "$SYMB_USER" -c "DBUS_SESSION_BUS_ADDRESS='${dbus_addr}' notify-send -u critical -i dialog-warning 'Symbiont Off-Site Mentés Hiba' \"\$1\"" _ "$msg" 2>/dev/null || true
        else
            DBUS_SESSION_BUS_ADDRESS="$dbus_addr" notify-send -u critical -i dialog-warning "Symbiont Off-Site Mentés Hiba" "$msg" 2>/dev/null || true
        fi
    fi
}

RCLONE_OPTS=(
    --fast-list
    --transfers=2
    --checkers=4
    --bwlimit="$BWLIMIT"
    --exclude=".DS_Store"
    --exclude="Thumbs.db"
    --exclude="*.tmp"
    --exclude="*.archived"
)

# 1. ZPAQ archívumok mentése (pool/vault_zpaq)
if [[ -d "/pool/vault_zpaq" ]]; then
    if ! rclone copy "/pool/vault_zpaq" "${RCLONE_REMOTE}/vault_zpaq" "${RCLONE_OPTS[@]}"; then
        notify_err "Sikertelen rclone mentés: /pool/vault_zpaq -> ${RCLONE_REMOTE}/vault_zpaq"
        exit 1
    fi
fi

# 2. Aktív projektek atomikus snapshot-alapú szinkronja (nitro/creative_projects)
if zfs list -H "$PROJ_DS" >/dev/null 2>&1; then
    zfs destroy "${PROJ_DS}@${SNAP_NAME}" 2>/dev/null || true
    zfs snapshot "${PROJ_DS}@${SNAP_NAME}"
    SNAP_CREATED=1

    SNAP_DIR="/nitro/creative_projects/.zfs/snapshot/${SNAP_NAME}"
    if ! rclone sync "$SNAP_DIR" "${RCLONE_REMOTE}/creative_projects" "${RCLONE_OPTS[@]}"; then
        notify_err "Sikertelen rclone szinkron: ${PROJ_DS} -> ${RCLONE_REMOTE}/creative_projects"
        exit 1
    fi
fi

logger -t symbiont-offsite "Off-site mentés sikeresen lefutott (${RCLONE_REMOTE})."
