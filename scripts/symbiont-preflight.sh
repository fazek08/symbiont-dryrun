#!/usr/bin/env bash
set -uo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - Read-Only Pre-Flight & Live Smoke Audit (CachyOS Host)
# Használat:
#   sudo ./symbiont-preflight.sh          # Pre-flight (VM indítás előtt)
#   sudo ./symbiont-preflight.sh --live   # Pre-flight + élő VM/GPU-PV/QMP smoke
# ==============================================================================

LIVE_MODE=0
for arg in "$@"; do
    case "$arg" in
        --live) LIVE_MODE=1 ;;
        -h|--help)
            printf 'Használat: %s [--live]\n' "$0"
            printf '  --live  Élő VM, GPU-PV, QMP, AF_VSOCK és Viewer post-deploy smoke futtatása\n'
            exit 0
            ;;
        *)
            printf 'Ismeretlen argumentum: %s\n' "$arg" >&2
            exit 2
            ;;
    esac
done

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

ok()   { PASS=$((PASS + 1)); printf '%b[PASS]%b %s\n' "$C_OK" "$C_RST" "$1"; }
warn() { WARN=$((WARN + 1)); printf '%b[WARN]%b %s\n' "$C_WARN" "$C_RST" "$1"; }
fail() { FAIL=$((FAIL + 1)); printf '%b[FAIL]%b %s\n' "$C_FAIL" "$C_RST" "$1"; }
hdr()  { printf '\n%b=== %s ===%b\n' "$C_HEAD" "$1" "$C_RST"; }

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
hdr "2. CPU Topológia, MSR, PCIe & SAS"
# ------------------------------------------------------------------------------
THREADS="$(nproc 2>/dev/null || echo 0)"
if [[ "$THREADS" -eq 32 ]]; then
    ok "CPU szálak: 32 (Xeon E5-2698B v3 16C/32T)"
else
    warn "CPU szálak száma: ${THREADS} (elvárt: 32)"
fi

CPU_KHZ="$(read_sys /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq)"
if [[ "$CPU_KHZ" =~ ^[0-9]+$ ]] && (( CPU_KHZ > 0 )); then
    ok "CPU0 aktuális órajel: $(( CPU_KHZ / 1000 )) MHz"
fi

if [[ "${EUID:-$(id -u)}" -eq 0 ]] && command -v rdmsr >/dev/null 2>&1; then
    if [[ ! -e /dev/cpu/0/msr ]]; then
        fail "MSR eszköz (/dev/cpu/0/msr) hiányzik — msr kernelmodul nincs betöltve"
    else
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

if [[ "${EUID:-$(id -u)}" -eq 0 ]] && command -v sdparm >/dev/null 2>&1; then
    sas_cnt=0
    sas_bad=0
    for bdev in /sys/block/sd*; do
        [[ -d "$bdev" ]] || continue
        dpath="$(readlink -f "${bdev}/device" 2>/dev/null || true)"
        [[ "$dpath" == *sas* || "$dpath" == *end_device* ]] || continue
        sas_cnt=$((sas_cnt + 1))
        bname="${bdev##*/}"
        wce="$(sdparm -q --get=WCE "/dev/${bname}" 2>/dev/null | awk '/WCE/{print $2; exit}' || true)"
        if [[ "$wce" != "1" ]]; then
            sas_bad=$((sas_bad + 1))
            warn "SAS /dev/${bname} WCE=${wce:-?} (elvárt: 1)"
        fi
    done
    if (( sas_cnt > 0 && sas_bad == 0 )); then
        ok "SAS meghajtók (${sas_cnt} db): WCE=1 minden lemezen"
    elif (( sas_cnt == 0 )); then
        warn "SAS meghajtó nem detektálható /sys/block/sd* alatt"
    fi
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

render_nodes=(/dev/dri/renderD*)
if [[ -e "${render_nodes[0]}" ]]; then
    ok "DRM render node elérhető: ${render_nodes[*]}"
else
    fail "Hiányzik a /dev/dri/renderD* eszköz (GPU DRM nem inicializálódott)"
fi

if command -v nvidia-smi >/dev/null 2>&1; then
    nv_gpu="$(nvidia-smi -L 2>/dev/null | head -n1 || true)"
    if [[ -n "$nv_gpu" ]]; then
        ok "nvidia-smi GPU inicializálva: ${nv_gpu}"
    else
        fail "nvidia-smi sikertelen (RmInitAdapter / driver init hiba!)"
    fi
else
    fail "nvidia-smi parancs nem található"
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
if [[ -r /etc/hostid ]] && [[ "$(wc -c < /etc/hostid)" -eq 4 ]]; then
    ok "/etc/hostid érvényes (4 bájt)"
else
    fail "/etc/hostid hiányzik vagy nem 4 bájt (zgenhostid szükséges!)"
fi

ARC_MAX="$(read_sys /sys/module/zfs/parameters/zfs_arc_max)"
if [[ "$ARC_MAX" =~ ^[0-9]+$ ]] && (( ARC_MAX > 0 )); then
    ok "zfs_arc_max: $(( ARC_MAX / 1073741824 )) GiB"
else
    warn "zfs_arc_max nincs korlátozva (${ARC_MAX:-0})"
fi

if command -v zpool >/dev/null 2>&1; then
    for p in nitro pool; do
        health="$(zpool list -H -o health "$p" 2>/dev/null || echo "MISSING")"
        cap="$(zpool list -H -o cap "$p" 2>/dev/null || echo "?")"
        if [[ "$health" == "ONLINE" ]]; then
            ok "ZFS pool '${p}': ONLINE (${cap})"
        else
            fail "ZFS pool '${p}' állapota: ${health}"
        fi

        if [[ "$health" != "MISSING" ]]; then
            err_cnt="$(zpool status -p "$p" 2>/dev/null | awk '/ONLINE|DEGRADED|FAULTED/{if ($3+0 > 0 || $4+0 > 0 || $5+0 > 0) c++} END{print c+0}')"
            if [[ "$err_cnt" -eq 0 ]]; then
                ok "ZFS pool '${p}': 0 READ/WRITE/CKSUM hiba"
            else
                fail "ZFS pool '${p}': ${err_cnt} vdev-en nem-0 READ/WRITE/CKSUM hiba!"
            fi
        fi

        ashift="$(zpool get -H -o value ashift "$p" 2>/dev/null || echo "?")"
        if [[ "$ashift" == "12" ]]; then
            ok "${p} ashift=12"
        else
            warn "${p} ashift=${ashift} (elvárt: 12)"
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

    if zpool status nitro 2>/dev/null | grep -Eq '^[[:space:]]+special\b'; then
        ok "nitro: Special VDEV jelen van"
    else
        fail "nitro: Special VDEV hiányzik a topológiából!"
    fi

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
        else
            fail "Hiányzó ZFS dataset: ${ds}"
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
for idx in 0 1 2 3; do
    dev="/dev/zram${idx}"
    if [[ -b "$dev" ]]; then
        algo="$(read_sys "/sys/block/zram${idx}/comp_algorithm" | grep -oE '\[[^]]+\]' || echo "?")"
        recomp="$(read_sys "/sys/block/zram${idx}/recomp_algorithm")"
        raw_sz="$(read_sys "/sys/block/zram${idx}/disksize")"
        [[ "$raw_sz" =~ ^[0-9]+$ ]] || raw_sz=0
        size_mb=$(( raw_sz / 1048576 ))
        if (( size_mb > 0 )); then
            if [[ "$algo" == "[lz4]" && "$recomp" == *zstd* ]]; then
                ok "zram${idx}: ${size_mb} MiB, algo=${algo}, recomp=${recomp}"
            else
                warn "zram${idx}: ${size_mb} MiB, algo=${algo}, recomp=${recomp:-nincs} (elvárt: [lz4] + zstd)"
            fi
            if (( idx <= 1 )); then
                bdev_z="$(read_sys "/sys/block/zram${idx}/backing_dev")"
                if [[ -n "$bdev_z" && "$bdev_z" != "none" ]]; then
                    ok "zram${idx} backing_dev: ${bdev_z}"
                else
                    fail "zram${idx} backing_dev hiányzik (2-tier writeback nem működik!)"
                fi
            fi
        else
            fail "zram${idx} létezik, de disksize=0"
        fi
    else
        fail "Hiányzó ZRAM eszköz: ${dev}"
    fi
done

# ------------------------------------------------------------------------------
hdr "6. Systemd Unitok, UPS & Off-Site Mentés"
# ------------------------------------------------------------------------------
for unit in symbiont-msr.service symbiont-host-daemon.service symbiont-comfy-vsock.socket symbiont-zfs-sync.timer symbiont-health.timer symbiont-zfs-maint.timer; do
    en_state="$(systemctl is-enabled "$unit" 2>/dev/null || echo "not-found")"
    act_state="$(systemctl is-active "$unit" 2>/dev/null || echo "inactive")"
    if [[ "$en_state" != "enabled" && "$en_state" != "static" ]]; then
        warn "systemd ${unit}: enabled=${en_state}, active=${act_state}"
    elif [[ "$act_state" == "active" ]]; then
        ok "systemd ${unit}: ${en_state}/${act_state}"
    elif [[ "$unit" == "symbiont-msr.service" ]] && [[ "$(systemctl show -p Result --value "$unit" 2>/dev/null || true)" == "success" ]]; then
        ok "systemd ${unit}: ${en_state}/oneshot-success"
    elif [[ "$unit" == "symbiont-host-daemon.service" || "$unit" == "symbiont-comfy-vsock.socket" ]]; then
        fail "systemd ${unit}: ${en_state}, de NEM aktív (${act_state})"
    else
        warn "systemd ${unit}: ${en_state}, de active=${act_state}"
    fi
done

if systemctl is-active --quiet nut-monitor.service 2>/dev/null || systemctl is-active --quiet upsmon.service 2>/dev/null; then
    ok "NUT UPS monitor aktív (sync=disabled védelem rendben)"
    if command -v upsc >/dev/null 2>&1; then
        ups_name=""
        if [[ -r /etc/nut/upsmon.conf ]]; then
            ups_name="$(awk '/^[[:space:]]*MONITOR[[:space:]]+/{print $2; exit}' /etc/nut/upsmon.conf 2>/dev/null || true)"
        fi
        [[ -z "$ups_name" ]] && ups_name="$(upsc -l 2>/dev/null | head -n1 || true)"
        if [[ -n "$ups_name" ]]; then
            ups_st="$(upsc "$ups_name" ups.status 2>/dev/null || true)"
            if [[ "$ups_st" == *OL* ]]; then
                ok "NUT upsc (${ups_name}): ups.status=${ups_st}"
            else
                fail "NUT upsc (${ups_name}) hibás / DATA STALE: '${ups_st:-nincs válasz}'"
            fi
        else
            warn "NUT upsc: nincs detektálható UPS név az upsmon.conf-ban"
        fi
    fi
else
    warn "NUT UPS monitor NEM aktív — sync=disabled mellett áramszünet ellen kötelező!"
fi

if [[ -r /etc/symbiont/offsite-backup.conf ]] && grep -Eq '^\s*RCLONE_REMOTE="[^"]+"' /etc/symbiont/offsite-backup.conf; then
    ok "Off-site backup konfigurálva (/etc/symbiont/offsite-backup.conf)"
else
    warn "Off-site backup még nincs beállítva (/etc/symbiont/offsite-backup.conf)"
fi

# ------------------------------------------------------------------------------
if (( LIVE_MODE == 1 )); then
    hdr "7. Élő Post-Deploy Smoke (--live: VM, GPU-PV, QMP, AF_VSOCK, Viewer)"

    for proc in qemu-system-x86_64 guesthouse-daemon symbiont-wayland-viewer; do
        if pgrep -x "$proc" >/dev/null 2>&1 || pgrep -f "$proc" >/dev/null 2>&1; then
            ok "Élő folyamat fut: ${proc}"
        else
            fail "Élő folyamat NEM fut: ${proc}"
        fi
    done

    vfs_cnt="$(pgrep -cx virtiofsd 2>/dev/null || echo 0)"
    if (( vfs_cnt >= 6 )); then
        ok "virtiofsd példányok: ${vfs_cnt} db"
    elif (( vfs_cnt > 0 )); then
        warn "virtiofsd példányok: ${vfs_cnt} db (elvárt: >=6 share)"
    else
        fail "Egyetlen virtiofsd sem fut (0 db)"
    fi

    for sock in /run/symbiont/qmp.sock /run/symbiont/focus.sock /run/symbiont/guest-ctrl.sock; do
        if [[ -S "$sock" ]]; then
            ok "Runtime socket él: ${sock}"
        else
            fail "Hiányzó runtime socket: ${sock}"
        fi
    done

    if [[ -r /run/symbiont/status.json ]] && command -v python3 >/dev/null 2>&1; then
        if st_out="$(python3 - <<'PY_ST' 2>&1
import json, pathlib, time
p = pathlib.Path("/run/symbiont/status.json")
age = time.time() - p.stat().st_mtime
d = json.loads(p.read_text(encoding="utf-8"))
assert age < 120, f"status.json elavult ({age:.0f}s)"
upd = int(d.get("updated_at", 0))
assert abs(time.time() - upd) < 120, f"updated_at elavult ({upd})"
assert d.get("mem_connected") is True, f"AF_VSOCK mem_connected={d.get('mem_connected')}"
assert d.get("ctrl_connected") is True, f"AF_VSOCK ctrl_connected={d.get('ctrl_connected')}"
tr = int(d.get("ram_target_mib", 0))
assert tr > 0, f"ram_target_mib={tr}"
print(f"state={d.get('state')} age={age:.1f}s mem=True ctrl=True target={tr} MiB")
PY_ST
        )"; then
            ok "Daemon status.json & AF_VSOCK telemetria: ${st_out}"
        else
            fail "Daemon status.json hiba: ${st_out}"
        fi
    else
        fail "Hiányzik / nem olvasható: /run/symbiont/status.json"
    fi

    if [[ -S /run/symbiont/qmp.sock ]] && command -v python3 >/dev/null 2>&1; then
        if qmp_out="$(python3 - <<'PY_QMP' 2>&1
import json, socket
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(3.0)
s.connect("/run/symbiont/qmp.sock")
f = s.makefile("rwb", buffering=0)
def rd():
    while True:
        ln = f.readline()
        assert ln, "QMP EOF"
        o = json.loads(ln.decode())
        if "QMP" in o or "return" in o or "error" in o:
            return o
assert "QMP" in rd(), "QMP greeting hiba"
f.write(b'{"execute":"qmp_capabilities"}\n'); assert "return" in rd()
f.write(b'{"execute":"query-status"}\n'); st = rd().get("return", {}).get("status")
f.write(b'{"execute":"query-balloon"}\n'); bal = int(rd().get("return", {}).get("actual", 0))
s.close()
assert st == "running", f"VM status={st}"
assert bal > 0, f"balloon actual={bal}"
print(f"status={st} balloon={bal // (1024**2)} MiB")
PY_QMP
        )"; then
            ok "Élő QMP ping (read-only): ${qmp_out}"
        else
            fail "Élő QMP ping sikertelen: ${qmp_out}"
        fi
    fi
fi

# ------------------------------------------------------------------------------
printf '\n%b=== ÖSSZESÍTÉS ===%b\n' "$C_HEAD" "$C_RST"
printf '  PASS: %d | WARN: %d | FAIL: %d\n' "$PASS" "$WARN" "$FAIL"
if (( FAIL > 0 )); then
    printf '%bEredmény: SIKERTELEN — javítsd a [FAIL] pontokat!%b\n' "$C_FAIL" "$C_RST"
    exit 1
elif (( WARN > 0 )); then
    printf '%bEredmény: INDÍTHATÓ FIGYELMEZTETÉSEKKEL — nézd át a [WARN] sorokat.%b\n' "$C_WARN" "$C_RST"
    exit 0
else
    printf '%bEredmény: 100%% TISZTA!%b\n' "$C_OK" "$C_RST"
    exit 0
fi
