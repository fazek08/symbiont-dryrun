#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - Néma Health-Check (systemd timer)
# Csak hiba esetén naplóz és küld kritikus Plasma értesítést.
# ==============================================================================

SYMB_UID="${SYMB_UID:-1000}"
SYMB_USER="$(id -nu "$SYMB_UID" 2>/dev/null || echo developer)"
ERRORS=()

# 1. ZFS pool állapot
ZPOOL_HEALTH="$(zpool status -x 2>/dev/null || echo "zpool hiba")"
if [[ "$ZPOOL_HEALTH" != "all pools are healthy" ]]; then
    ERRORS+=("ZFS állapot: ${ZPOOL_HEALTH}")
fi

# 2. ZFS kapacitás küszöbök (nitro > 80%, pool > 85%)
NITRO_CAP="$(zpool list -H -o cap nitro 2>/dev/null | tr -d '%' || echo 0)"
POOL_CAP="$(zpool list -H -o cap pool 2>/dev/null | tr -d '%' || echo 0)"
if [[ "$NITRO_CAP" =~ ^[0-9]+$ ]] && (( NITRO_CAP > 80 )); then
    ERRORS+=("nitro telítettség kritikus: ${NITRO_CAP}%")
fi
if [[ "$POOL_CAP" =~ ^[0-9]+$ ]] && (( POOL_CAP > 85 )); then
    ERRORS+=("pool telítettség kritikus: ${POOL_CAP}%")
fi

# 3. ZFS sync frissesség (>15 perc, ha a timer aktív)
if systemctl is-active --quiet symbiont-zfs-sync.timer 2>/dev/null; then
    LAST_US="$(systemctl show -p ExecMainExitTimestampMonotonic --value symbiont-zfs-sync.service 2>/dev/null || echo 0)"
    NOW_US="$(awk '{printf "%.0f", $1 * 1000000}' /proc/uptime)"
    if [[ "$LAST_US" =~ ^[0-9]+$ ]] && (( LAST_US > 0 )); then
        AGE_SEC=$(( (NOW_US - LAST_US) / 1000000 ))
        if (( AGE_SEC > 900 )); then
            ERRORS+=("symbiont-zfs-sync elmaradt (${AGE_SEC}s óta)")
        fi
    fi
fi

# 4. ZRAM eszközök (zram0..3)
for idx in 0 1 2 3; do
    if [[ ! -b "/dev/zram${idx}" ]]; then
        ERRORS+=("Hiányzó ZRAM eszköz: /dev/zram${idx}")
    fi
done

# 5. Futó VM háttérfolyamatok ellenőrzése
if systemctl is-active --quiet symbiont-vm.service 2>/dev/null; then
    VFS_COUNT="$(pgrep -cx virtiofsd 2>/dev/null || echo 0)"
    if (( VFS_COUNT < 6 )); then
        ERRORS+=("virtiofsd hiányos: ${VFS_COUNT}/6")
    fi
    if ! pgrep -f '(^|/)guesthouse-daemon( |$)' >/dev/null 2>&1; then
        ERRORS+=("guesthouse-daemon nem fut aktív VM mellett")
    fi
fi

# 6. Árva S4 ZRAM .tmp fájlok
if compgen -G "/nitro/vm_os/zram_s4_state/*.tmp" >/dev/null 2>&1; then
    ERRORS+=("Árva S4 ZRAM .tmp fájl a /nitro/vm_os/zram_s4_state/ mappában")
fi

# Néma kilépés, ha minden rendben
if (( ${#ERRORS[@]} == 0 )); then
    exit 0
fi

MSG="$(printf '• %s\n' "${ERRORS[@]}")"
logger -t symbiont-health -p user.err "Symbiont health-check hiba: ${ERRORS[*]}"

# Kritikus Plasma értesítés küldése a felhasználó sessionjébe
DBUS_ADDR="unix:path=/run/user/${SYMB_UID}/bus"
if [[ -S "/run/user/${SYMB_UID}/bus" ]] && command -v notify-send >/dev/null 2>&1; then
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        su -s /bin/sh "$SYMB_USER" -c "DBUS_SESSION_BUS_ADDRESS='${DBUS_ADDR}' notify-send -u critical -i dialog-warning 'Symbiont Health Hiba' \"\$1\"" _ "$MSG" 2>/dev/null || true
    else
        DBUS_SESSION_BUS_ADDRESS="$DBUS_ADDR" notify-send -u critical -i dialog-warning "Symbiont Health Hiba" "$MSG" 2>/dev/null || true
    fi
fi

echo "$MSG" >&2
exit 1
