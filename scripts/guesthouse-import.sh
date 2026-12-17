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
GH_VM=""
FETCH_DEPS=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --iso)     WIN_ISO="${2:?Hiányzó érték a --iso kapcsolóhoz}"; shift 2 ;;
        --gh-cmd)  GH_CMD="${2:?Hiányzó érték a --gh-cmd kapcsolóhoz}"; shift 2 ;;
        --gh-disk) GH_DISK="${2:?Hiányzó érték a --gh-disk kapcsolóhoz}"; shift 2 ;;
        --gh-vm) GH_VM="${2:?Hiányzó érték a --gh-vm kapcsolóhoz}"; shift 2 ;;
        --fetch-deps) FETCH_DEPS=1; shift ;;
        *) echo "Ismeretlen kapcsoló: $1" >&2; exit 1 ;;
    esac
done

[[ $EUID -eq 0 ]] || { echo "HIBA: Root jogosultság szükséges!" >&2; exit 1; }
if [[ -z "$GH_VM" ]]; then
    [[ -n "$WIN_ISO" && -f "$WIN_ISO" ]] || { echo "HIBA: Érvényes --iso útvonal (vagy --gh-vm <NÉV>) megadása kötelező!" >&2; exit 1; }
elif [[ -n "$WIN_ISO" && ! -f "$WIN_ISO" ]]; then
    echo "HIBA: A megadott --iso fájl nem létezik: ${WIN_ISO}" >&2; exit 1
fi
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
GH_USER_HOME=""
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    GH_USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6 || true)"
fi
for search_dir in "$SCRIPT_DIR" "$REPO_GUEST_DIR" "${REPO_GUEST_DIR}/publish" \
    "${GH_USER_HOME}/guesthouse" "${GH_USER_HOME}/.local/lib/guesthouse/current" "."; do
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

# AUTO_FETCH_GUEST_DEPS: opcionális zero-touch artifact letöltés & SymbiontGuestCore.exe cross-compile
if [[ "$FETCH_DEPS" -eq 1 ]]; then
    if [[ ! -f "${SETUP_STAGE}/SymbiontGuestCore.exe" && -f "${REPO_GUEST_DIR}/SymbiontGuestCore.csproj" ]] && command -v dotnet >/dev/null 2>&1; then
        echo "=== SymbiontGuestCore.exe automatikus fordítása (Linux -> win-x64) ==="
        dotnet publish "${REPO_GUEST_DIR}/SymbiontGuestCore.csproj" -c Release -r win-x64 --self-contained true -o "${REPO_GUEST_DIR}/publish"
        [[ -f "${REPO_GUEST_DIR}/publish/SymbiontGuestCore.exe" ]] && cp -f "${REPO_GUEST_DIR}/publish/SymbiontGuestCore.exe" "${SETUP_STAGE}/"
    fi
    if [[ ! -f "${SETUP_STAGE}/virtio-win-gt-x64.msi" ]] && command -v curl >/dev/null 2>&1; then
        echo "=== virtio-win-gt-x64.msi letöltése (Fedora stable) ==="
        curl -fL --retry 3 -o "${SETUP_STAGE}/virtio-win-gt-x64.msi" \
            "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win-gt-x64.msi"
    fi
    if ! compgen -G "${SETUP_STAGE}/winfsp-*.msi" >/dev/null 2>&1 && command -v curl >/dev/null 2>&1; then
        echo "=== Legfrissebb WinFsp MSI letöltése (GitHub Releases) ==="
        WINFSP_URL="$(curl -fsSL https://api.github.com/repos/winfsp/winfsp/releases/latest | python3 -c 'import json,sys; d=json.load(sys.stdin); print(next((a["browser_download_url"] for a in d.get("assets",[]) if a["name"].endswith(".msi")), ""))' || true)"
        if [[ -n "$WINFSP_URL" ]]; then
            curl -fL --retry 3 -o "${SETUP_STAGE}/$(basename "$WINFSP_URL")" "$WINFSP_URL"
        else
            echo "[WARN] WinFsp MSI URL nem kérdezhető le — másold be kézzel a ${SETUP_STAGE}/ mappába." >&2
        fi
    fi
fi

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

if [[ -n "$GH_VM" ]]; then
    echo "=== Guesthouse v0.21 flag-kinyerés: guesthouse-vm command ${GH_VM} ==="
    _run_gh_vm_command() {
        local gh_vm_bin="" uhome="" cand=""
        if command -v guesthouse-vm >/dev/null 2>&1; then
            gh_vm_bin="$(command -v guesthouse-vm)"
        elif [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
            uhome="$(getent passwd "$SUDO_USER" | cut -d: -f6 || true)"
            for cand in "${uhome}/.local/bin/guesthouse-vm" "${uhome}/.local/lib/guesthouse/current/guesthouse-vm"; do
                if [[ -x "$cand" ]]; then
                    gh_vm_bin="$cand"
                    break
                fi
            done
        fi
        [[ -n "$gh_vm_bin" ]] || return 127
        if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" && -z "${GUESTHOUSE_STORE:-}" ]]; then
            sudo -u "$SUDO_USER" -H env PATH="$PATH" "$gh_vm_bin" command "$GH_VM"
        else
            "$gh_vm_bin" command "$GH_VM"
        fi
    }

    GH_VM_SCRIPT=""
    if GH_VM_SCRIPT="$(_run_gh_vm_command)"; then
        if GH_VM_SCRIPT="$GH_VM_SCRIPT" python3 - "$FLAGS_JSON" <<'PY'
import json, os, re, shlex, sys

out_path = sys.argv[1]
raw = os.environ.get("GH_VM_SCRIPT", "")
joined = re.sub(r"\\\r?\n", " ", raw)

args = None
for line in joined.splitlines():
    s = line.strip()
    if not s or s.startswith("#"):
        continue
    try:
        toks = shlex.split(s, comments=True)
    except ValueError:
        continue
    for idx, tok in enumerate(toks):
        if os.path.basename(tok) == "qemu-system-x86_64":
            args = toks[idx:]
            break
    if args:
        break

if not args:
    sys.stderr.write("HIBA: Nem található qemu-system-x86_64 parancs a guesthouse-vm command kimenetében.\n")
    sys.exit(1)

keywords = ("vmbus", "dxgkrnl", "gpupv", "guesthouse", "frames.sock", "gpio", "iomem", "hv-timesync")
extracted = []
i = 0
while i < len(args):
    arg = args[i]
    if arg in ("-device", "-object", "-chardev", "-acpitable", "-global") and i + 1 < len(args):
        val = args[i + 1]
        low = val.lower()
        if any(k in low for k in keywords) and "id=ram0" not in low and "size=48g" not in low and "gpupv-ram" not in low:
            val = re.sub(r"[^=,\s]+/run(?:-\d+)?/(vgpu|global|render|frames)\.sock", r"/run/symbiont/run/\1.sock", val)
            if "id=gpio" in val:
                if "mem-path=" in val:
                    val = re.sub(r"mem-path=[^,]+", "mem-path=/proc/self/fd/12", val)
                else:
                    val = "memory-backend-file,id=gpio,size=64G,mem-path=/proc/self/fd/12,share=on"
            elif "id=gpg" in val:
                val = re.sub(r"\b(?:fd=\d+|path=[^,]+)", "path=/run/symbiont/run/global.sock", val)
                if "reconnect-ms=" not in val:
                    val += ",reconnect-ms=500"
            elif "id=gpv" in val:
                val = re.sub(r"\b(?:fd=\d+|path=[^,]+)", "path=/run/symbiont/run/vgpu.sock", val)
                if "reconnect-ms=" not in val:
                    val += ",reconnect-ms=500"
            extracted.extend([arg, val])
        i += 2
        continue
    i += 1

joined_ext = " ".join(extracted)
if "vmbus-bridge" not in joined_ext or "gpupv-" not in joined_ext:
    sys.stderr.write(f"HIBA: Hiányos GPU-PV flagek a guesthouse-vm command kimenetéből: {extracted}\n")
    sys.exit(1)

tmp_path = out_path + ".tmp"
with open(tmp_path, "w", encoding="utf-8") as out:
    json.dump(extracted, out, indent=2)
os.replace(tmp_path, out_path)
print(f"[OK] {len(extracted)//2} Guesthouse v0.21 QEMU paraméter elmentve (guesthouse-vm command): {out_path}")
PY
        then
            echo "=================================================================="
            echo " Guesthouse v0.21 flag-import kész! Indítsd a VM szolgáltatást:"
            echo "   sudo systemctl enable --now symbiont-vm.service"
            echo "=================================================================="
            exit 0
        fi
    fi

    if [[ -z "$GH_CMD" && -z "$WIN_ISO" ]]; then
        echo "HIBA: A 'guesthouse-vm command ${GH_VM}' sikertelen (telepítsd és indítsd el egyszer a VM-et a Guesthouse-ban, vagy adj meg --iso/--gh-cmd fallbacket)." >&2
        exit 1
    fi
    echo "[WARN] guesthouse-vm command sikertelen — visszalépés élő /proc/\$QEMU_PID/cmdline kinyerésre." >&2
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
