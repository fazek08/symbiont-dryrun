#!/usr/bin/env bash
set -euo pipefail

# Host NVIDIA driver branch gate (615 / 620 <-> guest 617 WDDM)
if command -v nvidia-smi >/dev/null 2>&1; then
  HOST_DRV_RAW="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null || true)"
  HOST_DRV_MAJOR="${HOST_DRV_RAW%%.*}"
  if [[ -n "${HOST_DRV_MAJOR}" ]]; then
    case "${HOST_DRV_MAJOR}" in
      615|620) ;;
      *) echo "ERROR: Nem támogatott host NVIDIA driver branch (${HOST_DRV_MAJOR}); 615 vagy 620 szükséges." >&2; exit 1 ;;
    esac
  fi
fi


# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - ZERO-TOUCH WINDOWS TELEPÍTÉS & QEMU FLAG EXPORT
# ==============================================================================

VM_DIR="/nitro/vm_os"
TARGET_RAW="${VM_DIR}/win11_ltsc.raw"
SETUP_STAGE="/nitro/win_apps/SymbiontSetup"
SETUP_ISO="${VM_DIR}/symbiont-setup.iso"
FLAGS_JSON="/etc/symbiont/gpupv-flags.json"

WIN_ISO=""
GH_CMD=""
GH_DISK=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --iso)     WIN_ISO="${2:?Hiányzó érték a --iso kapcsolóhoz}"; shift 2 ;;
        --gh-cmd)  GH_CMD="${2:?Hiányzó érték a --gh-cmd kapcsolóhoz}"; shift 2 ;;
        --gh-disk) GH_DISK="${2:?Hiányzó érték a --gh-disk kapcsolóhoz}"; shift 2 ;;
        *) echo "Ismeretlen kapcsoló: $1" >&2; exit 1 ;;
    esac
done

[[ $EUID -eq 0 ]] || { echo "HIBA: Root jogosultság szükséges!" >&2; exit 1; }
[[ -n "$WIN_ISO" && -f "$WIN_ISO" ]] || { echo "HIBA: Érvényes --iso útvonal megadása kötelező!" >&2; exit 1; }
export WIN_ISO

mkdir -p "$VM_DIR" "$SETUP_STAGE" "$(dirname "$FLAGS_JSON")"
[[ -f "$TARGET_RAW" ]] || truncate -s 64G "$TARGET_RAW"

if [[ ! -f "${VM_DIR}/OVMF_VARS.fd" ]]; then
    if [[ -f /usr/share/edk2/x64/OVMF_VARS.4m.fd ]]; then
        cp /usr/share/edk2/x64/OVMF_VARS.4m.fd "${VM_DIR}/OVMF_VARS.fd"
    else
        cp /usr/share/edk2/x64/OVMF_VARS.fd "${VM_DIR}/OVMF_VARS.fd"
    fi
fi

if [[ -n "$GH_DISK" && "$GH_DISK" != "$TARGET_RAW" ]]; then
    mkdir -p "$(dirname "$GH_DISK")"
    rm -f "$GH_DISK"
    ln -s "$TARGET_RAW" "$GH_DISK"
    echo "[OK] Guesthouse lemez átirányítva: ${GH_DISK} -> ${TARGET_RAW}"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_GUEST_DIR="$(cd "${SCRIPT_DIR}/.." 2>/dev/null && pwd)/guest"

shopt -s nullglob
for search_dir in "$SCRIPT_DIR" "$REPO_GUEST_DIR" "."; do
    [[ -d "$search_dir" ]] || continue
    for artifact in \
        autounattend.xml \
        guest-setup.ps1 \
        SymbiontGuestCore.exe \
        virtio-win-gt-x64.msi \
        winfsp-*.msi \
        *617*.exe \
        GuesthouseDisplay.inf \
        GuesthouseDisplay.dll \
        GuesthouseDisplay.cat \
        *.cer; do
        for match in "${search_dir}"/${artifact}; do
            [[ -f "$match" ]] && cp -f "$match" "${SETUP_STAGE}/"
        done
    done
    if [[ -d "${search_dir}/nvidia" ]]; then
        cp -rf "${search_dir}/nvidia" "${SETUP_STAGE}/"
    fi
done
shopt -u nullglob

if command -v mkisofs >/dev/null 2>&1; then
    mkisofs -quiet -J -R -V "SYMB_SETUP" -o "$SETUP_ISO" "$SETUP_STAGE"
    export SYMB_SETUP_ISO="$SETUP_ISO"
    echo "[OK] Zero-touch telepítő ISO elkészült: ${SETUP_ISO}"
    if [[ -f "${SETUP_STAGE}/autounattend.xml" ]]; then
        echo "[OK] autounattend.xml a gyökérben — a Windows telepítés és a guest-setup.ps1 automatikusan lefut."
    else
        echo "[WARN] autounattend.xml nem található — a Windows telepítés kézi beavatkozást igényel."
    fi
fi

GH_WRAPPER_PID=""
if [[ -z "$GH_CMD" ]]; then
    echo "Nincs --gh-cmd megadva. Indítsd el a Guesthouse telepítőt (csatold a ${SETUP_ISO} CD-t is), a szkript várja a QEMU folyamatot..."
else
    echo "=== Guesthouse telepítő indítása ==="
    bash -c "$GH_CMD" &
    GH_WRAPPER_PID=$!
fi

echo "Várakozás a Guesthouse által indított QEMU példányra..."
QEMU_PID=""
for _ in {1..120}; do
    for candidate in $(pgrep -f 'qemu-system-x86_64' 2>/dev/null || true); do
        [[ "$candidate" == "$$" ]] && continue
        [[ "$(tr '\0' '\n' < "/proc/${candidate}/cmdline" 2>/dev/null | head -n1)" == *qemu-system-x86_64 ]] || continue
        if tr '\0' ' ' < "/proc/${candidate}/cmdline" 2>/dev/null | grep -Eiq 'dxgkrnl|vmbus|guesthouse|frames\.sock'; then
            QEMU_PID="$candidate"
            break
        fi
    done
    [[ -n "$QEMU_PID" ]] && break
    sleep 0.5
done

[[ -n "$QEMU_PID" ]] || { echo "HIBA: Nem található futó Guesthouse QEMU folyamat (60 mp timeout)." >&2; exit 1; }

python3 - "$QEMU_PID" "$FLAGS_JSON" << 'PY'
import json, re, sys

pid, out_path = sys.argv[1], sys.argv[2]
with open(f"/proc/{pid}/cmdline", "rb") as f:
    args = [a.decode("utf-8", errors="ignore") for a in f.read().split(b"\0") if a]

keywords = ("vmbus", "dxgkrnl", "gpupv", "guesthouse", "frames.sock", "gpio", "iomem", "hv-timesync", "id=gpg", "id=gpv")
extracted = []
i = 0
while i < len(args):
    arg = args[i]
    if arg in ("-device", "-object", "-chardev", "-acpitable", "-global") and i + 1 < len(args):
        val = args[i + 1]
        low = val.lower()
        if any(k in low for k in keywords) and "id=ram0" not in low and "size=48g" not in low:
            val = re.sub(r"[^=,\s]+/run/(vgpu|global|render|frames)\.sock", r"/run/symbiont/run/\1.sock", val)
            if "id=gpio" in val:
                val = "memory-backend-file,id=gpio,size=64G,mem-path=/proc/self/fd/12,share=on"
            elif "id=gpg" in val and "fd=" in val:
                val = re.sub(r"\bfd=\d+", "path=/run/symbiont/run/global.sock,reconnect-ms=500", val)
            elif "id=gpv" in val and "fd=" in val:
                val = re.sub(r"\bfd=\d+", "path=/run/symbiont/run/vgpu.sock,reconnect-ms=500", val)
            extracted.extend([arg, val])
        i += 2
        continue
    i += 1

with open(out_path, "w", encoding="utf-8") as out:
    json.dump(extracted, out, indent=2)
print(f"[OK] {len(extracted)//2} Guesthouse QEMU paraméter elmentve: {out_path}")
PY

echo "=== Várakozás a zero-touch Windows telepítés és automatikus leállás befejezésére ==="
while kill -0 "$QEMU_PID" 2>/dev/null; do
    sleep 1
done
[[ -n "$GH_WRAPPER_PID" ]] && wait "$GH_WRAPPER_PID" 2>/dev/null || true

echo "=================================================================="
echo " Zero-touch Windows telepítés kész!"
echo " Indítsd a produkciós VM szolgáltatást:"
echo "   sudo systemctl enable --now symbiont-vm.service"
echo "   symbiont-wayland-viewer --desktop"
echo "=================================================================="
