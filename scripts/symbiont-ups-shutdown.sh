#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - NUT UPS Vészleállító Szkript (sync=disabled védelem)
# NUT /etc/nut/upsmon.conf: SHUTDOWNCMD "/usr/local/bin/symbiont-ups-shutdown.sh"
# ==============================================================================

SYMB_UID="${SYMB_UID:-1000}"
SYMB_USER="$(id -nu "$SYMB_UID" 2>/dev/null || echo developer)"
VM_STOP_TIMEOUT="${VM_STOP_TIMEOUT:-110}"

logger -t symbiont-ups -p user.crit "UPS vészleállítás elindítva (VM S4 + ZFS sync, limit: ${VM_STOP_TIMEOUT}s)..."

DBUS_ADDR="unix:path=/run/user/${SYMB_UID}/bus"
if [[ -S "/run/user/${SYMB_UID}/bus" ]] && command -v notify-send >/dev/null 2>&1; then
    su -s /bin/sh "$SYMB_USER" -c "DBUS_SESSION_BUS_ADDRESS='${DBUS_ADDR}' notify-send -u critical -i battery-caution 'UPS Vészleállítás' 'Áramszünet! VM hibernálás és ZFS szinkron folyamatban...'" 2>/dev/null || true
fi

# 1. Háttér I/O terhelés leállítása, hogy a VM S4 + ZFS sync kapja a teljes sávszélességet
systemctl stop symbiont-nvenc-watcher.service symbiont-tiering-gc.service symbiont-offsite-backup.service 2>/dev/null || true

# 2. VM szabályos leállítása (qemu-launch.py: PREPARE_S4 -> HIBERNATE_NOW -> ZRAM snap -> zfs-sync)
if systemctl is-active --quiet symbiont-vm.service 2>/dev/null; then
    timeout "$VM_STOP_TIMEOUT" systemctl stop symbiont-vm.service || true
fi
if [[ -x /usr/local/bin/symbiont-zfs-sync.sh ]]; then
    timeout 45 /usr/local/bin/symbiont-zfs-sync.sh || true
fi

# 3. Kernel és ZFS dirty bufferek kiírása, majd leállítás
sync
exec systemctl poweroff --no-block
