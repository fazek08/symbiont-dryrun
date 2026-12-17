#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - UNIFIED HOST INSTALLER (CachyOS Post-Reboot)
# Egyetlen parancsban elvégzi:
#   1. Guesthouse 0.6.1+ fordítás és telepítés (natív TU104, patch nélkül)
#   2. Rust Wayland Viewer natív release fordítás és telepítés
#   3. Összes host szkript, démon, systemd unit, desktop fájl és NUT/backup konfig
#   4. Összes háttér-szolgáltatás, timer és VSOCK socket engedélyezése
#   5. symbiont-preflight.sh ellenőrzés
#   6. Opcionálisan (--win-iso) a zero-touch Windows 11 LTSC telepítés és VM indítás
# ==============================================================================

[[ $EUID -eq 0 ]] || { echo "HIBA: Root jogosultság szükséges (futtasd sudo-val)!" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

SYMB_USER="${SUDO_USER:-$(id -nu 1000 2>/dev/null || echo developer)}"
SYMB_UID="$(id -u "$SYMB_USER")"
SYMB_GID="$(id -g "$SYMB_USER")"
SYMB_HOME="$(getent passwd "$SYMB_USER" | cut -d: -f6)"
[[ -n "$SYMB_HOME" ]] || SYMB_HOME="/home/${SYMB_USER}"

SKIP_GH=0
SKIP_VIEWER=0
WIN_ISO=""
GH_CMD=""
GH_DISK=""
GH_VM=""
FETCH_DEPS=0
SETUP_UPS=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-guesthouse) SKIP_GH=1; shift ;;
        --skip-viewer)     SKIP_VIEWER=1; shift ;;
        --win-iso)         WIN_ISO="${2:?Hiányzó érték a --win-iso kapcsolóhoz}"; shift 2 ;;
        --gh-cmd)          GH_CMD="${2:?Hiányzó érték a --gh-cmd kapcsolóhoz}"; shift 2 ;;
        --gh-disk)         GH_DISK="${2:?Hiányzó érték a --gh-disk kapcsolóhoz}"; shift 2 ;;
        --gh-vm)           GH_VM="${2:?Hiányzó érték a --gh-vm kapcsolóhoz}"; shift 2 ;;
        --fetch-deps)      FETCH_DEPS=1; shift ;;
        --setup-ups)       SETUP_UPS=1; shift ;;
        -h|--help)
            cat << 'USAGE'
Használat: sudo ./scripts/install-host.sh [opciók]
  --skip-guesthouse    Kihagyja a guesthouse-daemon fordítását (ha már telepítve van)
  --skip-viewer        Kihagyja a symbiont-wayland-viewer fordítását
  --win-iso <útvonal>  Preflight után azonnal elindítja a zero-touch Windows telepítést és a VM-et
  --gh-cmd <parancs>   Továbbadva a guesthouse-import.sh-nak
  --gh-disk <útvonal>  Továbbadva a guesthouse-import.sh-nak
  --gh-vm <név>        Guesthouse v0.21 VM név flag-importhoz (guesthouse-import.sh)
  --fetch-deps         VirtIO-Win, WinFsp és SymbiontGuestCore.exe automatikus letöltése/fordítása
  --setup-ups          NUT standalone + usbhid-ups (MGE/Eaton) automatikus konfigurálása
USAGE
            exit 0
            ;;
        *) echo "Ismeretlen kapcsoló: $1" >&2; exit 1 ;;
    esac
done

run_as_user() {
    sudo -u "$SYMB_USER" -H env \
        HOME="$SYMB_HOME" \
        USER="$SYMB_USER" \
        XDG_RUNTIME_DIR="/run/user/${SYMB_UID}" \
        "$@"
}

echo "=================================================================="
echo " SYMBIONT V6 GUESTHOUSE - EGYSÉGES HOST TELEPÍTŐ (${SYMB_USER})   "
echo "=================================================================="

# ------------------------------------------------------------------------------
echo -e "\n=== [1/6] Guesthouse 0.6.1+ (Natív RTX 2080 / TU104) ==="
# ------------------------------------------------------------------------------
GH_SRC_DIR="${SYMB_HOME}/guesthouse"
if [[ "$SKIP_GH" -eq 1 && -x /usr/local/bin/guesthouse-daemon ]]; then
    echo "[SKIP] /usr/local/bin/guesthouse-daemon már telepítve."
else
    if [[ ! -d "${GH_SRC_DIR}/.git" ]]; then
        run_as_user git clone --depth 1 https://github.com/ruxnlabs/guesthouse.git "$GH_SRC_DIR"
    else
        run_as_user git -C "$GH_SRC_DIR" pull --ff-only || true
    fi
    run_as_user cargo build --release -p guesthouse-daemon --features nvidia --manifest-path "${GH_SRC_DIR}/Cargo.toml"
    install -m 0755 "${GH_SRC_DIR}/target/release/guesthouse-daemon" /usr/local/bin/guesthouse-daemon
    echo "[OK] /usr/local/bin/guesthouse-daemon telepítve."
fi
# Guesthouse patchelt QEMU automatikus felderítése és symlinkelése (/usr/local/bin)
if [[ ! -x /usr/local/bin/qemu-system-x86_64 ]]; then
    for _qcand in \
        "${SYMB_HOME}/.local/lib/guesthouse/current/qemu/build/qemu-system-x86_64" \
        "${GH_SRC_DIR}/qemu/build/qemu-system-x86_64"; do
        if [[ -x "$_qcand" ]]; then
            ln -sf "$_qcand" /usr/local/bin/qemu-system-x86_64
            echo "[OK] Guesthouse QEMU symlinkelve: /usr/local/bin/qemu-system-x86_64 -> ${_qcand}"
            break
        fi
    done
fi
if [[ ! -x /usr/local/bin/guesthouse-vm ]]; then
    for _vcand in \
        "${SYMB_HOME}/.local/bin/guesthouse-vm" \
        "${SYMB_HOME}/.local/lib/guesthouse/current/guesthouse-vm"; do
        if [[ -x "$_vcand" ]]; then
            ln -sf "$_vcand" /usr/local/bin/guesthouse-vm
            echo "[OK] guesthouse-vm symlinkelve: /usr/local/bin/guesthouse-vm -> ${_vcand}"
            break
        fi
    done
fi

# ------------------------------------------------------------------------------
echo -e "\n=== [2/6] Natív Rust Wayland Viewer Fordítása ==="
# ------------------------------------------------------------------------------
if [[ "$SKIP_VIEWER" -eq 1 && -x /usr/local/bin/symbiont-wayland-viewer ]]; then
    echo "[SKIP] /usr/local/bin/symbiont-wayland-viewer már telepítve."
else
    [[ -f "${REPO_DIR}/viewer/Cargo.toml" ]] || { echo "HIBA: Hiányzik a ${REPO_DIR}/viewer/Cargo.toml!" >&2; exit 1; }
    run_as_user cargo build --release --manifest-path "${REPO_DIR}/viewer/Cargo.toml"
    install -m 0755 "${REPO_DIR}/viewer/target/release/symbiont-wayland-viewer" /usr/local/bin/symbiont-wayland-viewer
    echo "[OK] /usr/local/bin/symbiont-wayland-viewer telepítve."
fi

# ------------------------------------------------------------------------------
echo -e "\n=== [3/6] Szkriptek, Démon, Systemd Unitok és Konfigurációk ==="
# ------------------------------------------------------------------------------
shopt -s nullglob
for f in "${REPO_DIR}"/scripts/*.sh "${REPO_DIR}"/scripts/*.py "${REPO_DIR}"/daemon/*.py; do
    install -m 0755 "$f" "/usr/local/bin/$(basename "$f")"
done

for u in "${REPO_DIR}"/configs/*.service "${REPO_DIR}"/configs/*.timer "${REPO_DIR}"/configs/*.socket; do
    base="$(basename "$u")"
    [[ "$base" == "comfyui.service" ]] && continue
    install -m 0644 "$u" "/etc/systemd/system/${base}"
done
rm -f /etc/systemd/system/comfyui.service

if [[ -f "${REPO_DIR}/configs/comfyui.service" ]]; then
    install -d -m 0755 -o "$SYMB_USER" -g "$SYMB_GID" "${SYMB_HOME}/.config/systemd/user"
    install -m 0644 -o "$SYMB_USER" -g "$SYMB_GID" "${REPO_DIR}/configs/comfyui.service" "${SYMB_HOME}/.config/systemd/user/comfyui.service"
fi

if [[ -f "${REPO_DIR}/configs/symbiont-restore.desktop" ]]; then
    install -d -m 0755 -o "$SYMB_USER" -g "$SYMB_GID" "${SYMB_HOME}/.local/share/kio/servicemenus"
    install -m 0755 -o "$SYMB_USER" -g "$SYMB_GID" "${REPO_DIR}/configs/symbiont-restore.desktop" "${SYMB_HOME}/.local/share/kio/servicemenus/symbiont-restore.desktop"
    rm -f "${SYMB_HOME}/.local/share/applications/symbiont-restore.desktop"
fi

if [[ -f "${REPO_DIR}/configs/symbiont-archived.xml" ]]; then
    install -d -m 0755 -o "$SYMB_USER" -g "$SYMB_GID" "${SYMB_HOME}/.local/share/mime/packages"
    install -m 0644 -o "$SYMB_USER" -g "$SYMB_GID" "${REPO_DIR}/configs/symbiont-archived.xml" "${SYMB_HOME}/.local/share/mime/packages/symbiont-archived.xml"
    run_as_user update-mime-database "${SYMB_HOME}/.local/share/mime" 2>/dev/null || true
fi

install -d -m 0755 /etc/symbiont
if [[ ! -f /etc/symbiont/offsite-backup.conf ]]; then
    cat << 'EOF' > /etc/symbiont/offsite-backup.conf
# Symbiont V6 3-2-1 Off-Site Rclone konfiguráció
# Állítsd be a titkosított rclone remote nevét (pl. "gdrive_crypt:symbiont-v6"):
RCLONE_REMOTE=""
BWLIMIT="10M"
EOF
    chmod 0600 /etc/symbiont/offsite-backup.conf
fi

if [[ -d /etc/nut && -f "${REPO_DIR}/configs/upsmon-symbiont.conf" ]]; then
    install -m 0640 -o root -g nut "${REPO_DIR}/configs/upsmon-symbiont.conf" /etc/nut/upsmon-symbiont.conf 2>/dev/null || \
        install -m 0644 "${REPO_DIR}/configs/upsmon-symbiont.conf" /etc/nut/upsmon-symbiont.conf
    if [[ -f /etc/nut/upsmon.conf ]] && ! grep -q "symbiont-ups-shutdown.sh" /etc/nut/upsmon.conf; then
        printf '\n# Symbiont V6 S4 + ZFS atomikus vészleállítás\nSHUTDOWNCMD "/usr/local/bin/symbiont-ups-shutdown.sh"\n' >> /etc/nut/upsmon.conf
    fi
    if [[ "$SETUP_UPS" -eq 1 ]] || (command -v lsusb >/dev/null 2>&1 && lsusb 2>/dev/null | grep -qi "0463:"); then
        if [[ ! -f /etc/nut/nut.conf ]] || ! grep -Eq "^MODE=" /etc/nut/nut.conf; then
            echo "MODE=standalone" > /etc/nut/nut.conf
        fi
        if [[ ! -f /etc/nut/ups.conf ]] || ! grep -q "^\[symbiont-ups\]" /etc/nut/ups.conf; then
            cat << 'UPS_EOF' >> /etc/nut/ups.conf

[symbiont-ups]
    driver = usbhid-ups
    port = auto
    desc = "Symbiont V6 UPS"
    override.battery.charge.low = 25
    override.battery.runtime.low = 300
UPS_EOF
        fi
        if [[ ! -f /etc/nut/upsd.users ]] || ! grep -q "^\[monuser\]" /etc/nut/upsd.users; then
            cat << 'USR_EOF' >> /etc/nut/upsd.users

[monuser]
    password = symbiont-nut-local
    upsmon primary
USR_EOF
            chmod 0640 /etc/nut/upsd.users
            chown root:nut /etc/nut/upsd.users 2>/dev/null || true
        fi
        if ! grep -q "MONITOR symbiont-ups@localhost" /etc/nut/upsmon.conf 2>/dev/null; then
            printf '\nMONITOR symbiont-ups@localhost 1 monuser symbiont-nut-local primary\nFINALDELAY 5\nHOSTSYNC 15\n' >> /etc/nut/upsmon.conf
        fi
        systemctl enable --now nut-server.service nut-monitor.service 2>/dev/null || true
        echo "[OK] NUT UPS (symbiont-ups / usbhid-ups) automatikusan konfigurálva és elindítva."
    fi
fi
shopt -u nullglob
echo "[OK] Binárisok (/usr/local/bin), unitok (/etc/systemd/system) és konfigok telepítve."

# ------------------------------------------------------------------------------
echo -e "\n=== [4/6] Systemd Szolgáltatások és Timerek Engedélyezése ==="
# ------------------------------------------------------------------------------
systemctl daemon-reload

HOST_UNITS=(
    symbiont-msr.service
    symbiont-host-daemon.service
    symbiont-zfs-sync.timer
    symbiont-tiering-gc.timer
    symbiont-nvenc-watcher.service
    symbiont-health.timer
    symbiont-zfs-maint.timer
    symbiont-offsite-backup.timer
    symbiont-comfy-vsock.socket
)

for unit in "${HOST_UNITS[@]}"; do
    if [[ -f "/etc/systemd/system/${unit}" ]]; then
        systemctl enable --now "$unit"
        echo "  -> Engedélyezve és elindítva: ${unit}"
    fi
done

if [[ -f "${SYMB_HOME}/.config/systemd/user/comfyui.service" && -d "/run/user/${SYMB_UID}" ]]; then
    run_as_user systemctl --user daemon-reload || true
    if [[ -x "${SYMB_HOME}/ComfyUI/.venv/bin/python" ]]; then
        run_as_user systemctl --user enable --now comfyui.service || true
        echo "  -> User unit engedélyezve és elindítva: comfyui.service"
    else
        run_as_user systemctl --user enable comfyui.service || true
        echo "  -> User unit engedélyezve: comfyui.service (a ~/ComfyUI/.venv létrehozása után indul)"
    fi
fi

# ------------------------------------------------------------------------------
echo -e "\n=== [5/6] Pre-Flight Hardver és Rendszer Audit ==="
# ------------------------------------------------------------------------------
/usr/local/bin/symbiont-preflight.sh

# ------------------------------------------------------------------------------
echo -e "\n=== [6/6] Következő Lépés / Zero-Touch Windows Telepítés ==="
# ------------------------------------------------------------------------------
if [[ -n "$WIN_ISO" || -n "$GH_VM" ]]; then
    IMPORT_ARGS=()
    [[ -n "$WIN_ISO" ]] && IMPORT_ARGS+=(--iso "$WIN_ISO")
    [[ -n "$GH_CMD" ]] && IMPORT_ARGS+=(--gh-cmd "$GH_CMD")
    [[ -n "$GH_DISK" ]] && IMPORT_ARGS+=(--gh-disk "$GH_DISK")
    [[ -n "$GH_VM" ]] && IMPORT_ARGS+=(--gh-vm "$GH_VM")
    [[ "$FETCH_DEPS" -eq 1 ]] && IMPORT_ARGS+=(--fetch-deps)
    /usr/local/bin/guesthouse-import.sh "${IMPORT_ARGS[@]}"
    systemctl enable --now symbiont-vm.service
    echo "[OK] symbiont-vm.service elindítva! Nyisd meg az asztalt: symbiont-wayland-viewer --desktop"
else
    echo "Host réteg 100%-ban telepítve és aktív."
    echo "Következő parancs a zero-touch Windows 11 LTSC telepítéshez:"
    echo "  sudo /usr/local/bin/guesthouse-import.sh --iso /útvonal/win11_ltsc.iso"
fi
