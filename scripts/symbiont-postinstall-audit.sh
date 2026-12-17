#!/usr/bin/env bash
set -euo pipefail

# Symbiont V6.0 Guesthouse — Bare-Metal Cutover & Post-Install Audit
# Használat: sudo scripts/symbiont-postinstall-audit.sh
# Sandbox teszthez: SYMBIONT_AUDIT_ROOT=/tmp/... SYMBIONT_RUN_DIR=/tmp/...

ROOT="${SYMBIONT_AUDIT_ROOT:-}"
RUN_DIR="${SYMBIONT_RUN_DIR:-/run/symbiont}"
PASS=0
WARN=0
FAIL=0

ok()   { PASS=$((PASS + 1)); printf '[PASS] %s\n' "$1"; }
warn() { WARN=$((WARN + 1)); printf '[WARN] %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf '[FAIL] %s\n' "$1" >&2; }

read_val() {
  local f="${ROOT}$1"
  if [[ -r "$f" ]]; then
    tr -d '\r\n' < "$f"
    return 0
  fi
  return 1
}

hex_eq() {
  local raw="${1#0x}"
  raw="${raw#0X}"
  raw="$(printf '%s' "$raw" | tr -d '[:space:]')"
  [[ "$raw" =~ ^[0-9a-fA-F]+$ ]] || return 1
  (( 16#$raw == $2 ))
}

printf '=== Symbiont V6.0 Guesthouse Bare-Metal Cutover Audit ===\n'

# 1. Kernel, cmdline, KVM & pacman IgnorePkg
KREL="$(uname -r)"
if [[ "$KREL" == *cachyos-zfs* ]]; then
  ok "Kernel: ${KREL}"
else
  fail "Kernel nem linux-cachyos-zfs: ${KREL}"
fi

CMDLINE=""
if [[ -r "${ROOT}/proc/cmdline" ]]; then
  CMDLINE="$(cat "${ROOT}/proc/cmdline")"
fi
MISSING_KFLAGS=()
for kf in split_lock_detect=off intel_iommu=on iommu=pt tsc=reliable clocksource=tsc \
          pcie_aspm=off transparent_hugepage=madvise zswap.enabled=0 msr.allow_writes=on nvidia_drm.modeset=1; do
  if [[ "$CMDLINE" != *"$kf"* ]]; then
    MISSING_KFLAGS+=("$kf")
  fi
done
if (( ${#MISSING_KFLAGS[@]} == 0 )); then
  ok "Kernel cmdline minden kötelező paramétere aktív"
else
  fail "Hiányzó kernel cmdline paraméterek: ${MISSING_KFLAGS[*]}"
fi

if KSM="$(read_val /sys/kernel/mm/ksm/run)"; then
  if [[ "$KSM" == "0" ]]; then ok "KSM tiltva (0)"; else fail "KSM aktív (${KSM}), 0 kötelező"; fi
else
  warn "KSM sysfs nem olvasható (/sys/kernel/mm/ksm/run)"
fi

for kv in "/sys/module/kvm_intel/parameters/nested:N:0" \
          "/sys/module/kvm_intel/parameters/ple_gap:0:0" \
          "/sys/module/kvm_intel/parameters/enable_apicv:Y:1" \
          "/sys/module/kvm/parameters/ignore_msrs:Y:1"; do
  IFS=':' read -r kpath exp1 exp2 <<< "$kv"
  if kval="$(read_val "$kpath")"; then
    if [[ "$kval" == "$exp1" || "$kval" == "$exp2" ]]; then
      ok "KVM $(basename "$kpath")=${kval}"
    else
      fail "KVM $(basename "$kpath")=${kval} (elvárt: ${exp1}/${exp2})"
    fi
  else
    warn "KVM paraméter nem olvasható: ${kpath}"
  fi
done

if [[ -r "${ROOT}/etc/pacman.conf" ]] && grep -Eq '^[[:space:]]*IgnorePkg[[:space:]]*=.*nvidia-utils' "${ROOT}/etc/pacman.conf" && grep -Eq '^[[:space:]]*IgnorePkg[[:space:]]*=.*linux-cachyos-zfs' "${ROOT}/etc/pacman.conf"; then
  ok "pacman.conf IgnorePkg pin aktív (linux-cachyos-zfs + nvidia-utils)"
else
  fail "pacman.conf IgnorePkg pin hiányos"
fi

# 2. GPU-PV & NVIDIA 615/620 driver-kapu
if NV_VER="$(read_val /sys/module/nvidia/version)"; then
  if [[ "$NV_VER" =~ ^(615|620)\. ]]; then
    ok "NVIDIA host driver branch gate OK: ${NV_VER}"
  else
    fail "NVIDIA host driver (${NV_VER}) nem a 615/620 branch-en van!"
  fi
else
  fail "NVIDIA kernel modul nincs betöltve (/sys/module/nvidia/version)"
fi

if pgrep -f guesthouse-daemon >/dev/null 2>&1; then
  ok "guesthouse-daemon fut"
  if [[ -S "${RUN_DIR}/run/frames.sock" ]]; then
    ok "Guesthouse frames.sock aktív (${RUN_DIR}/run/frames.sock)"
  else
    warn "guesthouse-daemon fut, de ${RUN_DIR}/run/frames.sock még nincs nyitva"
  fi
else
  warn "guesthouse-daemon jelenleg nem fut (VM leállítva?)"
fi

# 3. Haswell-EP MSR 0x620 / 0x1a4, PCIe MaxReadReq & IRQ-szigetelés
if command -v rdmsr >/dev/null 2>&1; then
  UNCORE="$(rdmsr 0x620 2>/dev/null || true)"
  if hex_eq "$UNCORE" 0x1e1e; then
    ok "MSR 0x620 Uncore Ring-Bus lock OK (0x1e1e)"
  else
    fail "MSR 0x620 hibás: '${UNCORE}' (elvárt: 0x1e1e)"
  fi

  BAD_MSR=()
  for c in {0..13} {16..29}; do
    v="$(rdmsr -p "$c" 0x1a4 2>/dev/null || true)"
    if ! hex_eq "$v" 0; then BAD_MSR+=("cpu${c}=${v:-err}"); fi
  done
  for c in 14 15 30 31; do
    v="$(rdmsr -p "$c" 0x1a4 2>/dev/null || true)"
    if ! hex_eq "$v" 2; then BAD_MSR+=("cpu${c}=${v:-err}"); fi
  done
  if (( ${#BAD_MSR[@]} == 0 )); then
    ok "MSR 0x1a4 aszimmetrikus prefetcher + SMT szimmetria OK (Compute=0x0, IO=0x2)"
  else
    fail "MSR 0x1a4 eltérés: ${BAD_MSR[*]}"
  fi
else
  fail "rdmsr bináris hiányzik (msr-tools)"
fi

if command -v lspci >/dev/null 2>&1; then
  if lspci -vv 2>/dev/null | grep -q 'MaxReadReq 1024 bytes'; then
    ok "PCIe MaxReadReq 1024B aktív"
  else
    fail "PCIe MaxReadReq 1024B nem látható lspci -vv kimenetben"
  fi
fi

if [[ -r "${ROOT}/proc/interrupts" ]]; then
  IRQ_ERR=()
  for dev_cpu in "nvme:30" "mpt3sas:31"; do
    IFS=':' read -r dpat ecpu <<< "$dev_cpu"
    while IFS= read -r irq; do
      [[ -n "$irq" ]] || continue
      aff="$(read_val "/proc/irq/${irq}/smp_affinity_list" || true)"
      if [[ -n "$aff" && "$aff" != "$ecpu" ]]; then
        IRQ_ERR+=("${dpat}:irq${irq}=${aff}!=cpu${ecpu}")
      fi
    done < <( (grep -i "$dpat" "${ROOT}/proc/interrupts" || true) | awk -F: '{gsub(/ /,"",$1); print $1}' )
  done
  if (( ${#IRQ_ERR[@]} == 0 )); then
    ok "NVMe (CPU 30) & LSI SAS 3008 (CPU 31) IRQ-affinitás rendben"
  else
    fail "IRQ-affinitás eltérés: ${IRQ_ERR[*]}"
  fi
fi

# 4. Host daemon, fókusz & sub-slice izoláció
if systemctl is-active --quiet symbiont-host-daemon.service; then
  ok "symbiont-host-daemon.service aktív"
else
  fail "symbiont-host-daemon.service nem fut"
fi

ALLOWED="$(systemctl show -p AllowedCPUs --value app.slice 2>/dev/null || true)"
if [[ "$ALLOWED" == "8-13,24-29" || "$ALLOWED" == "0-13,16-29" ]]; then
  ok "app.slice AllowedCPUs izoláció OK (${ALLOWED})"
elif [[ -z "$ALLOWED" ]]; then
  warn "app.slice AllowedCPUs nincs beállítva (nincs aktív user session?)"
else
  fail "app.slice AllowedCPUs nem egyezik az elvárttal (8-13,24-29 vagy 0-13,16-29): ${ALLOWED}"
fi

C6_NODE="/sys/devices/system/cpu/cpu0/cpuidle/state3/disable"
for _st in /sys/devices/system/cpu/cpu0/cpuidle/state*; do
  if [[ -r "${_st}/name" ]] && grep -qi "C6" "${_st}/name" 2>/dev/null; then
    C6_NODE="${_st}/disable"
    break
  fi
done
if C6_VAL="$(read_val "$C6_NODE")"; then
  ok "Ring 0 C6 vezérlő elérhető (${C6_NODE}=${C6_VAL})"
else
  warn "Ring 0 cpuidle C6 vezérlő nem elérhető (${C6_NODE})"
fi

# 5. ZFS tároló, Special VDEV & SAS diszkek
ZHEALTH="$(zpool status -x 2>&1 || true)"
if [[ "$ZHEALTH" == *"all pools are healthy"* ]]; then
  ok "ZFS poolok egészségesek"
else
  fail "ZFS pool hiba: ${ZHEALTH}"
fi

for zp in nitro pool; do
  if zpool list -v -H "$zp" 2>/dev/null | grep -q 'special'; then
    ok "ZFS ${zp} NVMe Special VDEV jelen van"
  else
    fail "ZFS ${zp} Special VDEV hiányzik!"
  fi
  sync_v="$(zfs get -H -o value sync "$zp" 2>/dev/null || true)"
  logb_v="$(zfs get -H -o value logbias "$zp" 2>/dev/null || true)"
  if [[ "$sync_v" == "disabled" && "$logb_v" == "throughput" ]]; then
    ok "ZFS ${zp} async profil OK (sync=disabled, logbias=throughput)"
  else
    fail "ZFS ${zp} async profil hibás (sync=${sync_v}, logbias=${logb_v})"
  fi
done

NCAP="$(zpool list -H -o cap nitro 2>/dev/null | tr -d '%[:space:]' || echo 100)"
PCAP="$(zpool list -H -o cap pool 2>/dev/null | tr -d '%[:space:]' || echo 100)"
if [[ "$NCAP" =~ ^[0-9]+$ ]] && (( NCAP < 80 )); then ok "nitro telítettség OK (${NCAP}%)"; else fail "nitro telítettség >=80% (${NCAP}%)"; fi
if [[ "$PCAP" =~ ^[0-9]+$ ]] && (( PCAP < 85 )); then ok "pool telítettség OK (${PCAP}%)"; else fail "pool telítettség >=85% (${PCAP}%)"; fi

for ds in nitro/creative_projects nitro/win_apps; do
  cs="$(zfs get -H -o value casesensitivity "$ds" 2>/dev/null || true)"
  nm="$(zfs get -H -o value normalization "$ds" 2>/dev/null || true)"
  if [[ "$cs" == "insensitive" && "$nm" == "formD" ]]; then
    ok "ZFS ${ds} (insensitive + formD) OK"
  else
    fail "ZFS ${ds} hibás: casesensitivity=${cs}, normalization=${nm}"
  fi
done

BK_PC="$(zfs get -H -o value primarycache pool/backup_nitro 2>/dev/null || true)"
if [[ "$BK_PC" == "metadata" ]]; then
  ok "pool/backup_nitro primarycache=metadata OK"
else
  fail "pool/backup_nitro primarycache=${BK_PC} (elvárt: metadata)"
fi

if command -v lsblk >/dev/null 2>&1 && command -v sdparm >/dev/null 2>&1; then
  SAS_BAD=()
  while IFS=' ' read -r dev rota sz; do
    [[ "$rota" == "1" && "$sz" =~ ^[0-9]+$ ]] || continue
    if (( sz > 800000000000 && sz < 1000000000000 )); then
      wce="$(sdparm --get=WCE "$dev" 2>/dev/null || true)"
      rcd="$(sdparm --get=RCD "$dev" 2>/dev/null || true)"
      if [[ "$wce" != *"WCE"*"1"* || "$rcd" != *"RCD"*"0"* ]]; then
        SAS_BAD+=("${dev}(WCE/RCD)")
      fi
      bname="$(basename "$dev")"
      sched="$(read_val "/sys/block/${bname}/queue/scheduler" || true)"
      if [[ -n "$sched" && "$sched" != *"[none]"* ]]; then
        SAS_BAD+=("${dev}(sched=${sched})")
      fi
    fi
  done < <(lsblk -dpno NAME,ROTA,SIZE -b 2>/dev/null || true)
  if (( ${#SAS_BAD[@]} == 0 )); then
    ok "SAS HDD-k (WCE=1, RCD=0, scheduler=none) rendben"
  else
    fail "SAS HDD eltérés: ${SAS_BAD[*]}"
  fi
fi

# 6. In-kernel 2-tier ZRAM (zram0..5)
ZRAM_BAD=()
SWAPS_TXT=""
[[ -r "${ROOT}/proc/swaps" ]] && SWAPS_TXT="$(cat "${ROOT}/proc/swaps")"
for i in 0 1 2 3; do
  ca="$(read_val "/sys/block/zram${i}/comp_algorithm" || true)"
  ra="$(read_val "/sys/block/zram${i}/recomp_algorithm" || true)"
  dsz="$(read_val "/sys/block/zram${i}/disksize" || true)"
  if [[ "$ca" != *"[lz4]"* ]]; then ZRAM_BAD+=("zram${i}:comp=${ca:-missing}"); fi
  if [[ "$ra" != *"zstd"* ]]; then ZRAM_BAD+=("zram${i}:recomp=${ra:-missing}"); fi
  if (( i <= 1 )); then
    if [[ "$SWAPS_TXT" != *"/dev/zram${i}"* ]]; then ZRAM_BAD+=("zram${i}:not-swap"); fi
    bdev="$(read_val "/sys/block/zram${i}/backing_dev" || true)"
    if [[ -z "$bdev" || "$bdev" == "none" ]]; then ZRAM_BAD+=("zram${i}:no-writeback"); fi
  else
    if [[ "$dsz" != "10737418240" ]]; then ZRAM_BAD+=("zram${i}:size=${dsz:-0}"); fi
    rah="$(read_val "/sys/block/zram${i}/queue/read_ahead_kb" || true)"
    if [[ -n "$rah" && "$rah" != "0" ]]; then ZRAM_BAD+=("zram${i}:ra=${rah}"); fi
  fi
done
if (( ${#ZRAM_BAD[@]} == 0 )); then
  ok "In-kernel 2-tier ZRAM zram0..3 (lz4->zstd, writeback, 2x10G guest) OK"
else
  fail "ZRAM eltérés: ${ZRAM_BAD[*]}"
fi

# 7. VirtIO-FS, timerek & NUT UPS
if systemctl is-active --quiet symbiont-vm.service; then
  VFS_CNT="$(pgrep -fc virtiofsd 2>/dev/null || echo 0)"
  if [[ "$VFS_CNT" =~ ^[0-9]+$ ]] && (( VFS_CNT >= 6 )); then
    ok "VirtIO-FS példányszám OK (${VFS_CNT}/6)"
  else
    fail "VirtIO-FS hiányos aktív VM mellett: ${VFS_CNT}/6"
  fi
else
  warn "symbiont-vm.service jelenleg nem fut (VirtIO-FS példányszám kihagyva)"
fi

for unit in symbiont-zfs-sync.timer symbiont-tiering-gc.timer symbiont-zfs-maint.timer symbiont-health.timer symbiont-nvenc-watcher.service; do
  if systemctl is-active --quiet "$unit"; then
    ok "Unit aktív: ${unit}"
  else
    fail "Unit nem aktív: ${unit}"
  fi
done

if command -v upsc >/dev/null 2>&1; then
  UPS_NAME="$(upsc -l 2>/dev/null | head -n1 || true)"
  if [[ -n "$UPS_NAME" ]]; then
    UPS_ST="$(upsc "$UPS_NAME" ups.status 2>/dev/null || true)"
    if [[ "$UPS_ST" == *"OL"* ]]; then
      ok "NUT UPS (${UPS_NAME}) online: ${UPS_ST}"
    else
      fail "NUT UPS (${UPS_NAME}) nem OL állapotú: ${UPS_ST}"
    fi
  else
    warn "NUT upsc elérhető, de nincs regisztrált UPS (upsc -l üres)"
  fi
else
  warn "NUT upsc nem található"
fi

printf '=== Összegzés: PASS=%d WARN=%d FAIL=%d ===\n' "$PASS" "$WARN" "$FAIL"
(( FAIL == 0 ))
