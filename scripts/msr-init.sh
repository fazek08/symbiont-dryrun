#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - MSR, PCIE MRRS, SAS WCE & MSI-X IRQ TUNER (AUDITÁLT)
# Xeon E5-2698B v3 (16C/32T Haswell-EP)
# ==============================================================================

if [[ $EUID -ne 0 ]]; then
    echo "HIBA: Ezt a szkriptet rootként kell futtatni!"
    exit 1
fi

modprobe msr 2>/dev/null || true

# 1. Uncore Ring-Bus rögzítése 3.0 GHz-re (MSR 0x620 = 0x1e1e)
echo "=== [1/5] Uncore Ring-Bus rögzítése 3.0 GHz-re (MSR 0x620) ==="
wrmsr -a 0x620 0x1e1e
echo "Uncore rögzítve: $(rdmsr -p 0 0x620)"

# 2. Aszimmetrikus L2 Prefetcher beállítás (MSR 0x1a4)
# Compute (0-13, 16-29): 0x0 (minden prefetcher aktív)
# I/O (14, 15, 30, 31): 0x2 (csak Adjacent Cache-Line Prefetch tiltva)
echo "=== [2/5] Aszimmetrikus L2 Prefetcher regiszterek beállítása ==="
COMPUTE_CPUS=(0 1 2 3 4 5 6 7 8 9 10 11 12 13 16 17 18 19 20 21 22 23 24 25 26 27 28 29)
for cpu in "${COMPUTE_CPUS[@]}"; do
    wrmsr -p "$cpu" 0x1a4 0x0
done

IO_CPUS=(14 15 30 31)
for cpu in "${IO_CPUS[@]}"; do
    wrmsr -p "$cpu" 0x1a4 0x2
done
echo "MSR 0x1a4 aszimmetrikus profil alkalmazva (Compute=0x0, I/O=0x2)."

# 3. PCIe MaxReadReq = 1024B (0x3000) & Extended Tag (0x0100)
# Célpontok: RTX 2080 (10de::0300), LSI SAS 3008 (1000:), NVMe (::0108), Root Ports (::0604)
echo "=== [3/5] PCIe MaxReadReq=1024B és Extended Tag rögzítése ==="
if command -v setpci >/dev/null 2>&1; then
    for bdf in $(lspci -D -d 10de::0300 | awk '{print $1}') \
               $(lspci -D -d 1000: | awk '{print $1}') \
               $(lspci -D -d ::0108 | awk '{print $1}') \
               $(lspci -D -d ::0604 | awk '{print $1}'); do
        setpci -s "$bdf" CAP_EXP+0x8.w=0x3100:0x7100 2>/dev/null || true
    done
fi

# 4. SAS HDD Write Cache Enable (WCE=1) & Read Cache Disable (RCD=0) + Scheduler none
echo "=== [4/5] SAS HDD WCE=1 / RCD=0 és I/O ütemező rögzítése ==="
for dev in $(lsblk -dpno NAME,TYPE,ROTA,SIZE -b | awk '$2=="disk" && $3=="1" && $4 >= 800*1024^3 && $4 <= 950*1024^3 {print $1}'); do
    base=$(basename "$dev")
    [[ -f "/sys/block/${base}/queue/scheduler" ]] && echo "none" > "/sys/block/${base}/queue/scheduler" 2>/dev/null || true
    if command -v sdparm >/dev/null 2>&1; then
        wce_val="$(sdparm --get=WCE "$dev" 2>/dev/null | awk '/WCE/{print $2}' || true)"
        rcd_val="$(sdparm --get=RCD "$dev" 2>/dev/null | awk '/RCD/{print $2}' || true)"
        if [[ "$wce_val" != "1" || "$rcd_val" != "0" ]]; then
            sdparm --set=WCE --clear=RCD --save "$dev" >/dev/null 2>&1 || true
        fi
    fi
done

# 5. MSI-X Hardware IRQ Affinitás (NVMe -> CPU 30, LSI SAS 3008 -> CPU 31)
echo "=== [5/5] MSI-X IRQ Affinitás rögzítése (NVMe=30, SAS=31) ==="
systemctl disable --now irqbalance 2>/dev/null || true

pinned_irq=0
managed_irq=0
for irq in $(grep -i "nvme" /proc/interrupts | awk -F':' '{print $1}' | tr -d ' '); do
    if [[ -f "/proc/irq/${irq}/smp_affinity_list" ]]; then
        if echo "30" > "/proc/irq/${irq}/smp_affinity_list" 2>/dev/null; then
            pinned_irq=$((pinned_irq + 1))
        else
            managed_irq=$((managed_irq + 1))
        fi
    fi
done

for irq in $(grep -i -E "mpt3sas|mptsas" /proc/interrupts | awk -F':' '{print $1}' | tr -d ' '); do
    if [[ -f "/proc/irq/${irq}/smp_affinity_list" ]]; then
        if echo "31" > "/proc/irq/${irq}/smp_affinity_list" 2>/dev/null; then
            pinned_irq=$((pinned_irq + 1))
        else
            managed_irq=$((managed_irq + 1))
        fi
    fi
done
echo "IRQ affinitás eredmény: ${pinned_irq} rögzítve, ${managed_irq} kernel-managed (IRQD_AFFINITY_MANAGED)."

echo "Hardver- és IRQ-inicializálás sikeresen befejeződött."
