#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - Safe Rolling Update Wrapper
# - Pre-update ZFS snapshotok (ZFSBootMenu 10 mp-es rollback védelem)
# - Szabadon rolloló ZFS-branch kernel + pinned nvidia-open-dkms ellenőrzés
# ==============================================================================

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "HIBA: Root jogosultság szükséges (futtasd sudo-val)!" >&2
    exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
SNAP_TAG="pre-upd-${STAMP}"

echo "[1/3] Pre-update ZFS snapshotok létrehozása (@${SNAP_TAG})..."
for ds in nitro/root/cachyos nitro/vm_os; do
    if zfs list -H "$ds" >/dev/null 2>&1; then
        zfs snapshot "${ds}@${SNAP_TAG}"
        echo "  [OK] ${ds}@${SNAP_TAG}"
    else
        echo "  [FIGYELEM] Hiányzó dataset: ${ds}" >&2
    fi
done

echo ""
echo "[2/3] Rendszerfrissítés futtatása (pacman -Syu)..."
pacman -Syu "$@"

echo ""
echo "[3/3] NVIDIA DKMS és kernel-kompatibilitás ellenőrzése..."
ERR=0

# Legfrissebb telepített CachyOS kernel felderítése
LATEST_KVER="$(find /usr/lib/modules -maxdepth 1 -mindepth 1 -type d -printf '%T@ %f\n' 2>/dev/null | sort -nr | awk 'NR==1{print $2}')"
RUNNING_KVER="$(uname -r)"

if command -v dkms >/dev/null 2>&1; then
    DKMS_OUT="$(dkms status 2>/dev/null || true)"
    for kver in "$RUNNING_KVER" "$LATEST_KVER"; do
        [[ -n "$kver" ]] || continue
        if ! grep -Eq "nvidia.*${kver}.*installed" <<<"$DKMS_OUT"; then
            echo "  [HIBA] Nincs telepített NVIDIA DKMS modul a(z) ${kver} kernelhez!" >&2
            ERR=1
        else
            echo "  [OK] NVIDIA DKMS modul kész: ${kver}"
        fi
    done
else
    echo "  [FIGYELEM] A dkms parancs nem található — ellenőrizd az nvidia-open-dkms telepítését!" >&2
    ERR=1
fi

if [[ -r /sys/module/nvidia/version ]]; then
    NV_VER="$(cat /sys/module/nvidia/version)"
    if [[ ! "$NV_VER" =~ ^(615|620)\. ]]; then
        echo "  [FIGYELEM] Aktív NVIDIA verzió (${NV_VER}) nem 615/620 branch — a guesthouse-daemon elutasíthatja az indulást!" >&2
    else
        echo "  [OK] Aktív NVIDIA branch rendben: ${NV_VER}"
    fi
fi

if [[ "$ERR" -ne 0 ]]; then
    echo "" >&2
    echo "==================================================================" >&2
    echo " FIGYELEM: DKMS/NVIDIA hiba észlelve! NE indítsd újra vakon!      " >&2
    echo " Rollback ZFSBootMenu-ból vagy: zfs rollback nitro/root/cachyos@${SNAP_TAG}" >&2
    echo "==================================================================" >&2
    exit 1
fi

echo ""
echo "[OK] Frissítés sikeres. Rollback pont: @${SNAP_TAG}"
