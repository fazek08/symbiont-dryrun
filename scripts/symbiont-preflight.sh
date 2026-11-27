#!/usr/bin/env bash
set -uo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - Read-Only Pre-Flight Audit (CachyOS Host)
# Futtasd a VM első éles indítása előtt (teljes MSR/PCIe checkhez: sudo).
# ==============================================================================

PASS=0
WARN=0
FAIL=0

if [[ -t 1 ]]; then
    C_OK='\033[0;32m'
    C_WARN='\033[0;33m'
    C_FAIL='\033[0;31m'
    C_HEAD='\033[1;36m'
    C_RST='\033[0m'
else
    C_OK=''; C_WARN=''; C_FAIL=''; C_HEAD=''; C_RST=''
fi

ok()   { PASS=$((PASS + 1)); printf "${C_OK}[PASS]${C_RST} %s\n" "$1"; }
warn() { WARN=$((WARN + 1)); printf "${C_WARN}[WARN]${C_RST} %s\n" "$1"; }
fail() { FAIL=$((FAIL + 1)); printf "${C_FAIL}[FAIL]${C_RST} %s\n" "$1"; }
hdr()  { printf "\n${C_HEAD}=== %s ===${C_RST}\n" "$1"; }

read_sys() {
    local p="$1"
    [[ -r "$p" ]] && tr -d '\n' < "$p" 2>/dev/null || echo ""
}

# ------------------------------------------------------------------------------
hdr "1. Kernel, Boot Paraméterek & KVM"
# ------------------------------------------------------------------------------
KREL="$(uname -r)"
if [[ "$KREL" == *cachyos* ]]; then
    ok "CachyOS kernel aktív: ${KREL}"
else
    warn "Nem CachyOS kernel fut: ${KREL}"
fi

CMDLINE="$(read_sys /proc/cmdline)"
for flag in pcie_aspm=off intel_iommu=on iommu=pt split_lock_detect=off tsc=reliable clocksource=tsc transparent_hugepage=madvise; do
    if grep -qw -- "$flag" <<<"$CMDLINE"; then
        ok "cmdline: ${flag}"
    else
        fail "Hiányzó boot paraméter: ${flag}"
    fi
done

for mod in zfs kvm_intel vhost_vsock nvidia; do
    if [[ -d "/sys/module/${mod}" ]]; then
        ok "Kernel modul betöltve: ${mod}"
    else
        fail "Kernel modul NINCS betöltve: ${mod}"
    fi
done

KSM_RUN="$(read_sys /sys/kernel/mm/ksm/run)"
if [[ "$KSM_RUN" == "0" ]]; then
    ok "KSM kikapcsolva (run=0)"
else
    fail "KSM állapota nem 0 (${KSM_RUN:-ismeretlen}) — THP-törés kockázat"
fi

THP_EN="$(read_sys /sys/kernel/mm/transparent_hugepage/enabled)"
if [[ "$THP_EN" == *"[madvise]"* ]]; then
    ok "THP mód: madvise"
else
    warn "THP mód nem madvise: ${THP_EN:-ismeretlen}"
fi

check_kvm_param() {
    local name="$1" expected="$2"
    local val
    val="$(read_sys "/sys/module/kvm_intel/parameters/${name}")"
    [[ -z "$val" ]] && val="$(read_sys "/sys/module/kvm/parameters/${name}")"
    if [[ "$val" == "$expected" ]]; then
        ok "KVM ${name}=${val}"
    else
        warn "KVM ${name}=${val:-?} (elvárt: ${expected})"
    fi
}
check_kvm_param nested N
check_kvm_param enable_apicv Y
check_kvm_param ple_gap 0
check_kvm_param ple_window 0
check_kvm_param ignore_msrs Y

# ------------------------------------------------------------------------------
hdr "2. CPU Topológia, MSR & PCIe"
# ------------------------------------------------------------------------------
THREADS="$(nproc 2>/dev/null || echo 0)"
if [[ "$THREADS" -eq 32 ]]; then
    ok "CPU szálak: 32 (Xeon E5-2698B v3 16C/32T)"
else
    warn "CPU szálak száma: ${THREADS} (elvárt: 32)"
fi

if [[ "${EUID:-$(id -u)}" -eq 0 ]] && command -v rdmsr >/dev/null 2>&1; then
    UNCORE="$(rdmsr -p 0 0x620 2>/dev/null || echo "")"
    if [[ "${UNCORE,,}" == "1e1e" ]]; then
        ok "MSR 0x620 Uncore lock: 0x${UNCORE} (3.0 GHz)"
    else
        warn "MSR 0x620 = 0x${UNCORE:-?} (elvárt: 0x1e1e — symbiont-msr.service fut?)"
    fi

    PF_R0="$(rdmsr -p 0 0x1a4 2>/dev/null || echo "")"
    PF_IO="$(rdmsr -p 14 0x1a4 2>/dev/null || echo "")"
    if [[ "${PF_R0,,}" == "0" && "${PF_IO,,}" == "2" ]]; then
        ok "MSR 0x1a4 aszimmetrikus prefetcher: CPU0=0x0, CPU14=0x2"
    else
        warn "MSR 0x1a4 eltérés: CPU0=0x${PF_R0:-?}, CPU14=0x${PF_IO:-?} (elvárt: 0x0 / 0x2)"
    fi
else
    warn "MSR ellenőrzés kihagyva (root + msr-tools/rdmsr szükséges)"
fi

if [[ "${EUID:-$(id -u)}" -eq 0 ]] && command -v lspci >/dev/null 2>&1; then
    for dev_pat in "RTX 2080" "SAS3008"; do
        bdf="$(lspci | grep -i "$dev_pat" | awk '{print $1}' | head -n1 || true)"
        if [[ -n "$bdf" ]]; then
            mrrs="$(lspci -vv -s "$bdf" 2>/dev/null | grep -oE 'MaxReadReq [0-9]+ bytes' | head -n1 || true)"
            if [[ "$mrrs" == "MaxReadReq 1024 bytes" ]]; then
                ok "PCIe ${dev_pat} (${bdf}): ${mrrs}"
            else
                warn "PCIe ${dev_pat} (${bdf}): ${mrrs:-ismeretlen} (elvárt: MaxReadReq 1024 bytes)"
            fi
        else
            warn "PCIe eszköz nem található lspci-ben: ${dev_pat}"
        fi
    done
else
    warn "PCIe MRRS ellenőrzés kihagyva (root + pciutils/lspci szükséges)"
fi

# ------------------------------------------------------------------------------
hdr "3. NVIDIA GPU-PV Gate & Szükséges Binárisok"
# ------------------------------------------------------------------------------
NV_VER="$(read_sys /sys/module/nvidia/version)"
if [[ "$NV_VER" =~ ^(615|620)\. ]]; then
    ok "Host NVIDIA verzió kompatibilis a Guesthouse gate-tel: ${NV_VER}"
else
    fail "Host NVIDIA verzió (${NV_VER:-hiányzik}) NEM 615/620 branch — a guesthouse-daemon el fogja utasítani az indulást!"
fi

NV_LIC="$(modinfo -F license nvidia 2>/dev/null || echo "")"
if [[ "$NV_LIC" == *MIT* || "$NV_LIC" == *GPL* ]]; then
    ok "NVIDIA Open Kernel Module aktív (${NV_LIC})"
else
    fail "Nem nvidia-open modul van betöltve (license: ${NV_LIC:-ismeretlen})"
fi

if [[ -r /etc/pacman.conf ]] && grep -Eq '^\s*IgnorePkg\s*=.*nvidia' /etc/pacman.conf; then
    ok "pacman.conf IgnorePkg védi az NVIDIA csomagokat"
else
    warn "pacman.conf IgnorePkg-ben nincs NVIDIA pin — egy pacman -Syu eltörheti a 615/620 gate-et"
fi

for bin in qemu-system-x86_64 virtiofsd guesthouse-daemon symbiont-wayland-viewer zpaqfranz rclone sdparm; do
    if command -v "$bin" >/dev/null 2>&1 || [[ -x "/usr/local/bin/${bin}" ]]; then
        ok "Bináris elérhető: ${bin}"
    else
        fail "Hiányzó bináris: ${bin}"
    fi
done

# ------------------------------------------------------------------------------
hdr "4. ZFS Geometria, Immutable Flagek & Tuning"
# ------------------------------------------------------------------------------
if command -v zpool >/dev/null 2>&1; then
    for p in nitro pool; do
        health="$(zpool list -H -o health "$p" 2>/dev/null || echo "MISSING")"
        cap="$(zpool list -H -o cap "$p" 2>/dev/null || echo "?")"
        if [[ "$health" == "ONLINE" ]]; then
            ok "ZFS pool '${p}': ONLINE (${cap})"
        else
            fail "ZFS pool '${p}' állapota: ${health}"
        fi

        for prop_exp in "sync:disabled" "logbias:throughput"; do
            prop="${prop_exp%%:*}"
            exp="${prop_exp##*:}"
            val="$(zfs get -H -o value "$prop" "$p" 2>/dev/null || echo "?")"
            if [[ "$val" == "$exp" ]]; then
                ok "${p} ${prop}=${val}"
            else
                warn "${p} ${prop}=${val} (elvárt: ${exp})"
            fi
        done
    done

    # Utólag nem módosítható case-insensitive + formD flagek
    for ds in nitro/win_apps nitro/adobe_scratch nitro/creative_projects; do
        if zfs list -H "$ds" >/dev/null 2>&1; then
            cs="$(zfs get -H -o value casesensitivity "$ds" 2>/dev/null || echo "?")"
            nf="$(zfs get -H -o value normalization "$ds" 2>/dev/null || echo "?")"
            if [[ "$cs" == "insensitive" && "$nf" == "formD" ]]; then
                ok "${ds}: casesensitivity=insensitive, normalization=formD"
            else
                fail "${ds}: casesensitivity=${cs}, normalization=${nf} (elvárt: insensitive / formD — utólag nem módosítható!)"
            fi
        else
            fail "Hiányzó ZFS dataset: ${ds}"
        fi
    done

    # Special VDEV small blocks kontroll (NVMe TBW védelem)
    for ds_exp in \
        "nitro/root/cachyos:128K" \
        "nitro/vm_os:64K" \
        "nitro/win_apps:128K" \
        "nitro/adobe_scratch:0" \
        "nitro/render_cache:0" \
        "nitro/creative_projects:128K" \
        "pool:0"; do
        ds="${ds_exp%%:*}"
        exp="${ds_exp##*:}"
        if zfs list -H "$ds" >/dev/null 2>&1; then
            val="$(zfs get -H -o value special_small_blocks "$ds" 2>/dev/null || echo "?")"
            if [[ "$val" == "$exp" ]]; then
                ok "${ds} special_small_blocks=${val}"
            else
                warn "${ds} special_small_blocks=${val} (elvárt: ${exp})"
            fi
        fi
    done

    if [[ -f /nitro/vm_os/win11_ltsc.raw ]]; then
        ok "Windows VM lemezkép megvan: /nitro/vm_os/win11_ltsc.raw"
    else
        warn "Hiányzik a VM lemezkép: /nitro/vm_os/win11_ltsc.raw (telepítés előtt normális)"
    fi
else
    fail "zpool parancs nem található"
fi

# ------------------------------------------------------------------------------
hdr "5. 2-Tier ZRAM (lz4 -> zstd-1)"
# ------------------------------------------------------------------------------
for idx in 0 1 2 3 4 5; do
    dev="/dev/zram${idx}"
    if [[ -b "$dev" ]]; then
        algo="$(read_sys "/sys/block/zram${idx}/comp_algorithm" | grep -oE '\[[^]]+\]' || echo "?")"
        recomp="$(read_sys "/sys/block/zram${idx}/recomp_algorithm")"
        size_mb=$(( $(read_sys "/sys/block/zram${idx}/disksize" || echo 0) / 1048576 ))
        if [[ "$size_mb" -gt 0 ]]; then
            ok "zram${idx}: ${size_mb} MiB, algo=${algo}, recomp=${recomp:-nincs}"
        else
            fail "zram${idx} létezik, de disksize=0"
        fi
    else
        if (( idx <= 3 )); then
            fail "Hiányzó ZRAM eszköz: ${dev}"
        else
            warn "Hiányzó ZRAM eszköz: ${dev} (ellenőrizd a 40 GiB Guest ZRAM kiosztást)"
        fi
    fi
done

# ------------------------------------------------------------------------------
hdr "6. Systemd Unitok, UPS & Off-Site Mentés"
# ------------------------------------------------------------------------------
for unit in symbiont-msr.service symbiont-host-daemon.service symbiont-zfs-sync.timer symbiont-health.timer symbiont-zfs-maint.timer; do
    state="$(systemctl is-enabled "$unit" 2>/dev/null || echo "not-found")"
    if [[ "$state" == "enabled" || "$state" == "static" ]]; then
        ok "systemd ${unit}: ${state}"
    else
        warn "systemd ${unit}: ${state}"
    fi
done

if systemctl is-active --quiet nut-monitor.service 2>/dev/null || systemctl is-active --quiet upsmon.service 2>/dev/null; then
    ok "NUT UPS monitor aktív (sync=disabled védelem rendben)"
else
    warn "NUT UPS monitor NEM aktív — sync=disabled mellett áramszünet ellen kötelező!"
fi

if [[ -r /etc/symbiont/offsite-backup.conf ]] && grep -Eq '^\s*RCLONE_REMOTE="[^"]+"' /etc/symbiont/offsite-backup.conf; then
    ok "Off-site backup konfigurálva (/etc/symbiont/offsite-backup.conf)"
else
    warn "Off-site backup még nincs beállítva (/etc/symbiont/offsite-backup.conf)"
fi

# ------------------------------------------------------------------------------
printf "\n${C_HEAD}=== ÖSSZESÍTÉS ===${C_RST}\n"
printf "  PASS: %d | WARN: %d | FAIL: %d\n" "$PASS" "$WARN" "$FAIL"
if (( FAIL > 0 )); then
    printf "${C_FAIL}Eredmény: SIKERTELEN — javítsd a [FAIL] pontokat a VM indítása előtt!${C_RST}\n"
    exit 1
elif (( WARN > 0 )); then
    printf "${C_WARN}Eredmény: INDÍTHATÓ FIGYELMEZTETÉSEKKEL — nézd át a [WARN] sorokat.${C_RST}\n"
    exit 0
else
    printf "${C_OK}Eredmény: 100%% TISZTA — mehet a VM indítás!${C_RST}\n"
    exit 0
fi
