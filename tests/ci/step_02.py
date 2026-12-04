import configparser, pathlib, re, sys, xml.etree.ElementTree as ET

errors = []

def read(p):
    f = pathlib.Path(p)
    if not f.is_file():
        errors.append(f"Hiányzó kötelező fájl: {p}")
        return ""
    return f.read_text(encoding="utf-8", errors="ignore")

# autounattend.xml
xml_txt = read("guest/autounattend.xml")
if xml_txt:
    ET.fromstring(xml_txt)
    for req in ("studiomilena", "BypassTPMCheck", "BypassSecureBootCheck", "BypassNRO", "guest-setup.ps1", "-AutoShutdown"):
        if req not in xml_txt:
            errors.append(f"guest/autounattend.xml hiányzó elem: {req}")

# MSR 0x1a4 & SMT testvérszál-szimmetria audit (16C/32T Haswell-EP: core c <-> c+16)
msr_txt = read("scripts/msr-init.sh")
m_comp = re.search(r'COMPUTE_CPUS=\(([^)]+)\)', msr_txt)
m_io = re.search(r'IO_CPUS=\(([^)]+)\)', msr_txt)
if not m_comp or not m_io:
    errors.append("msr-init.sh: hiányzó COMPUTE_CPUS vagy IO_CPUS tömb")
else:
    comp = {int(x) for x in m_comp.group(1).split()}
    io = {int(x) for x in m_io.group(1).split()}
    if comp & io or (comp | io) != set(range(32)):
        errors.append(f"msr-init.sh CPU partíció hibás: overlap={comp & io}, missing={set(range(32)) - (comp | io)}")
    if io != {14, 15, 30, 31}:
        errors.append(f"msr-init.sh IO_CPUS eltér az elvárttól (14,15,30,31): {sorted(io)}")
    for c in io:
        sib = c - 16 if c >= 16 else c + 16
        if sib not in io:
            errors.append(f"msr-init.sh SMT prefetcher aszimmetria: {c} és {sib}")

def parse_cpulist(spec):
    out = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = map(int, part.split("-", 1))
            out.update(range(a, b + 1))
        elif part.isdigit():
            out.add(int(part))
    return out

# Systemd unitok + CPU maszk szimmetria
for p in sorted(pathlib.Path("configs").glob("*")):
    if p.suffix in (".service", ".timer", ".socket"):
        raw = p.read_text(encoding="utf-8")
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.read_string(raw)
        if "Unit" not in cp:
            errors.append(f"{p}: hiányzik a [Unit] szekció")
        for m in re.finditer(r'^(?:AllowedCPUs|CPUAffinity)=([0-9,-]+)', raw, re.M):
            cpus = parse_cpulist(m.group(1))
            if cpus & {14, 15, 30, 31}:
                errors.append(f"{p}: service CPU maszk belenyúl a dedikált I/O magokba (14,15,30,31): {m.group(1)}")
            for c in cpus:
                sib = c - 16 if c >= 16 else c + 16
                if sib not in cpus:
                    errors.append(f"{p}: SMT aszimmetrikus CPU maszk ({c} párja {sib} hiányzik): {m.group(1)}")

comfy_svc = read("configs/comfyui.service")
if "--reserve-vram 1.5" not in comfy_svc or "WantedBy=default.target" not in comfy_svc:
    errors.append("configs/comfyui.service: hiányzik --reserve-vram 1.5 vagy user WantedBy=default.target")

comfy_sock = read("configs/symbiont-comfy-vsock.socket")
if "ListenStream=vsock::8188" not in comfy_sock:
    errors.append("configs/symbiont-comfy-vsock.socket: hiányzik ListenStream=vsock::8188")

# Kereszt-fájl VSOCK / ABI / NAT / Repo URL ellenőrzés
cs_txt = read("guest/SymbiontGuestCore.cs")
rs_txt = read("viewer/src/main.rs")
dm_txt = read("daemon/symbiont-host-daemon.py")
qm_txt = read("scripts/qemu-launch.py")
ih_txt = read("scripts/install-host.sh")
bs_txt = read("scripts/bootstrap.sh")

if "ruxnlabs/guesthouse" not in ih_txt:
    errors.append("scripts/install-host.sh nem a https://github.com/ruxnlabs/guesthouse.git repóra mutat")
if "-netdev" not in qm_txt or "virtio-net-pci" not in qm_txt:
    errors.append("scripts/qemu-launch.py: hiányzik a guest internet (-netdev user + virtio-net-pci)")
if "wd_vault" in bs_txt.lower():
    errors.append("scripts/bootstrap.sh még mindig tartalmazza a kizárt SATA SSD / wd_vault hivatkozást")

for port in ("5001", "5002", "5003", "8188"):
    if port not in cs_txt:
        errors.append(f"SymbiontGuestCore.cs nem tartalmazza a {port} VSOCK portot")
for port in ("5002", "5003", "8188"):
    if port not in dm_txt:
        errors.append(f"symbiont-host-daemon.py nem tartalmazza a {port} portot")

# InputEventType egyezés C# <-> Rust
cs_enum = dict(re.findall(r'\b(MouseMoveAbs|MouseMoveRel|MouseButton|MouseScroll|KeyboardKey|DisplayResize|DragDropPath|ClipboardSync|DisplayClose|TabletFrame)\s*=\s*(\d+)', cs_txt))
rs_enum = dict(re.findall(r'\b(MouseMoveAbs|MouseMoveRel|MouseButton|MouseScroll|KeyboardKey|DisplayResize|DragDropPath|ClipboardSync|DisplayClose|TabletFrame)\s*=\s*(\d+)', rs_txt))
if len(cs_enum) < 10:
    errors.append(f"SymbiontGuestCore.cs InputEventType hiányos: {cs_enum}")
for k, v in cs_enum.items():
    if k not in rs_enum:
        errors.append(f"InputEventType.{k} hiányzik a Rust kódból (C#={v})")
    elif rs_enum[k] != v:
        errors.append(f"InputEventType.{k} eltérés: C#={v} vs Rust={rs_enum[k]}")

if "~3" not in cs_txt or "PT_PEN" not in cs_txt or "1024.0" not in cs_txt:
    errors.append("SymbiontGuestCore.cs: hiányzik a 4-byte display alignment (~3) vagy a PT_PEN (1024) nyomás-skálázás")

# C# InputPacket 64B & Pack=1
if not re.search(r"Pack\s*=\s*1", cs_txt) or not re.search(r"repr\(C", rs_txt):
    errors.append("InputPacket packed struktúra jelölő hiányzik (Pack=1 / repr(C, packed))")

# bootstrap.sh datasetenkénti (soronkénti) ZFS + IgnorePkg + kernel/ZFS/ZRAM invariánsok
bs_lines = bs_txt.splitlines()
for ds in ("nitro/win_apps", "nitro/win_appdata_static", "nitro/adobe_scratch", "nitro/render_cache", "nitro/creative_projects", "pool/creative_assets"):
    ds_lines = [ln for ln in bs_lines if "zfs create" in ln and ds in ln]
    if not ds_lines:
        errors.append(f"bootstrap.sh: hiányzó zfs create sor: {ds}")
    elif not any("casesensitivity=insensitive" in ln and "normalization=formD" in ln for ln in ds_lines):
        errors.append(f"bootstrap.sh: {ds} létrehozásából hiányzik a casesensitivity=insensitive vagy normalization=formD")
if "IgnorePkg" not in bs_txt or "nvidia-utils" not in bs_txt or "linux-cachyos-zfs" not in bs_txt:
    errors.append("bootstrap.sh: hiányzó pacman.conf IgnorePkg / nvidia-utils / linux-cachyos-zfs pin")
for kflag in ("split_lock_detect=off", "intel_iommu=on", "iommu=pt", "tsc=reliable", "clocksource=tsc", "pcie_aspm=off", "transparent_hugepage=madvise", "zswap.enabled=0", "msr.allow_writes=on", "nvidia_drm.modeset=1"):
    if kflag not in bs_txt:
        errors.append(f"bootstrap.sh: hiányzó kernel cmdline paraméter: {kflag}")
for zopt in ("spl_taskq_thread_dynamic=0", "zfs_arc_max=", "zfs_arc_min=", "zfs_arc_sys_free="):
    if zopt not in bs_txt:
        errors.append(f"bootstrap.sh: hiányzó ZFS/SPL modprobe opció: {zopt}")
idx_max_max = bs_txt.find("zfs_dirty_data_max_max=")
idx_max = bs_txt.find("zfs_dirty_data_max=")
if idx_max_max == -1 or idx_max == -1 or idx_max_max > idx_max:
    errors.append("bootstrap.sh: zfs_dirty_data_max_max kötelező és meg kell előznie a zfs_dirty_data_max opciót")
if "recomp_algorithm" not in bs_txt or "writeback-device" not in bs_txt or "zram-generator.conf" not in bs_txt:
    errors.append("bootstrap.sh: hiányzó 2-tier ZRAM recomp_algorithm drop-in vagy zram-generator.conf writeback")

# msr-init.sh 0x620, 0x1a4, MaxReadReq=1024B (CAP_EXP+0x8.w=0x3100:0x7100)
for tok in ("0x620", "0x1e1e", "0x1a4"):
    if tok not in msr_txt:
        errors.append(f"msr-init.sh: hiányzó kötelező MSR konstans: {tok}")
if "setpci" not in msr_txt or "CAP_EXP+0x8.w=0x3100:0x7100" not in msr_txt:
    errors.append("msr-init.sh: hiányzó setpci CAP_EXP+0x8.w=0x3100:0x7100 (MRRS=1024B) beállítás")
vm_svc = read("configs/symbiont-vm.service")
m_tstop = re.search(r"(?m)^TimeoutStopSec\s*=\s*(\d+)(min|m|s)?\b", vm_svc)
if not m_tstop:
    errors.append("configs/symbiont-vm.service: hiányzó TimeoutStopSec (kötelező >= 100s az S4+ZFS synchez)")
else:
    _tsec = int(m_tstop.group(1)) * (60 if m_tstop.group(2) in ("m", "min") else 1)
    if _tsec < 100:
        errors.append(f"configs/symbiont-vm.service: TimeoutStopSec={_tsec}s < 100s (S4 timeout 90s + ZFS sync!)")

# guesthouse-import.sh driver branch gate
ghi_txt = read("scripts/guesthouse-import.sh")
if ghi_txt and not ("615" in ghi_txt and "620" in ghi_txt):
    errors.append("guesthouse-import.sh: hiányzik a 615 és 620 host driver branch gate ellenőrzés")

# VirtIO-FS 6-tag, WinFsp 0-timeout & szelektív KeepFileCache kereszt-szerződés
ps1_txt = read("guest/guest-setup.ps1")
for _req_ps1 in ("KeepFileCache", "VirtioFsNoCache", "VirtioFsCached", "FileInfoTimeout", "DirInfoTimeout", "VolumeInfoTimeout"):
    if _req_ps1 not in ps1_txt:
        errors.append(f"guest-setup.ps1: hiányzó kötelező WinFsp beállítás: {_req_ps1}")
if "--uid-map" not in qm_txt or "--gid-map" not in qm_txt or "--announce-submounts" not in qm_txt:
    errors.append("scripts/qemu-launch.py: hiányzik a virtiofsd --uid-map / --gid-map / --announce-submounts beállítás")
all_cfg = bs_txt + "\n" + "\n".join(c.read_text(encoding="utf-8", errors="ignore") for c in pathlib.Path("configs").glob("*") if c.is_file())
for kopt in ("nested=0", "ple_gap=0", "enable_apicv=1", "ignore_msrs=1", "zfs_vdev_max_active=64"):
    if kopt not in all_cfg: errors.append(f"bootstrap.sh / configs: hiányzó KVM/ZFS invariáns: {kopt}")
if "ksm" not in all_cfg.lower(): errors.append("bootstrap.sh / configs: hiányzó KSM=0 letiltás")

# Nem-systemd konfigok (udev rules, zram-generator)
import subprocess as _sp
for rule in pathlib.Path("configs").glob("*.rules"):
    r = _sp.run(["udevadm", "verify", str(rule)], capture_output=True, text=True)
    if r.returncode != 0:
        errors.append(f"udevadm verify hiba ({rule}): {r.stderr.strip()}")
for zcfg in pathlib.Path("configs").glob("*zram*.conf"):
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.read(zcfg, encoding="utf-8")
    if not cp.sections():
        errors.append(f"{zcfg}: üres vagy érvénytelen INI konfig")

# Rust InputPacket 64B compile-time assert jelenlét
if "WriteUInt64LittleEndian" not in cs_txt or "unpack(\"<Q\"" not in dm_txt:
    errors.append("5003 mem ABI eltérés: C# WriteUInt64LittleEndian <-> Python struct.unpack(<Q) kötelező!")
if "size_of::<InputPacket>()" not in rs_txt:
    errors.append("viewer/src/main.rs: hiányzik a size_of::<InputPacket>() == 64 ellenőrzés")
for sf in sorted(pathlib.Path("scripts").glob("*.sh")):
    stxt = sf.read_text(encoding="utf-8", errors="ignore")
    for m_pg in re.finditer(r'pgrep\b[^\n;|&]*-x\s+[\'"]?([A-Za-z0-9_.-]+)', stxt):
        if len(m_pg.group(1)) > 15:
            errors.append(f"{sf}: pgrep -x '{m_pg.group(1)}' > 15 karakter (Linux TASK_COMM_LEN levágja, 0 találat!)")

if errors:
    for e in errors:
        print(f"::error::{e}")
    sys.exit(1)
print("OK Minden Symbiont statikus, MSR/SMT, ZFS/VirtIO-FS és ABI ellenőrzés zöld!")
