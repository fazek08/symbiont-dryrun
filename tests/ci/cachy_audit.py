import configparser, os, pathlib, re, shutil, subprocess, tempfile

bs = pathlib.Path("/src/scripts/bootstrap.sh").read_text(encoding="utf-8")

# 1. pacman-conf IgnorePkg validáció valódi CachyOS-repós pacman.conf ellen
m_ign = re.search(r"IgnorePkg\s*=\s*([^\x27\n]+)", bs)
assert m_ign, "bootstrap.sh: IgnorePkg nem található!"
pc = pathlib.Path("/etc/pacman.conf").read_text(encoding="utf-8")
pc_mod = re.sub(r"(?m)^\[options\]$", "[options]\nIgnorePkg = " + m_ign.group(1).strip(), pc, count=1)
pc_tmp = pathlib.Path("/tmp/test-pacman.conf")
pc_tmp.write_text(pc_mod, encoding="utf-8")
ign_out = subprocess.check_output(["pacman-conf", "--config", str(pc_tmp), "IgnorePkg"], text=True).split()
for req in ("nvidia-open-dkms", "nvidia-utils", "opencl-nvidia", "lib32-nvidia-utils"):
    assert req in ign_out, f"CachyOS pacman-conf IgnorePkg hiányzó csomag: {req} -> {ign_out}"
print(f"OK [CachyOS-1] pacman-conf IgnorePkg validálva: {ign_out}")

# 2. Valódi zram-generator futtatása a bootstrap.sh sablonján (konténer-detektálás kikerülésével)
with tempfile.TemporaryDirectory() as td:
    tdir = pathlib.Path(td)
    m_zg = re.search(r"printf\s+\x27([^\x27]+)\x27[^\n]*zram-generator\.conf", bs)
    assert m_zg, "bootstrap.sh: zram-generator.conf printf sablon nem található!"
    sh_gen = f"NVME0_BY_ID=/dev/disk/by-id/nvme-KingSpec_0; NVME1_BY_ID=/dev/disk/by-id/nvme-KingSpec_1; printf \x27{m_zg.group(1)}\x27 \"$NVME0_BY_ID\" \"$NVME1_BY_ID\""
    zg_txt = subprocess.check_output(["bash", "-c", sh_gen], text=True)
    pathlib.Path("/etc/systemd/zram-generator.conf").write_text(zg_txt, encoding="utf-8")
    zout = tdir / "zgen"; zout.mkdir()
    zbin = tdir / "zbin"; zbin.mkdir()
    sdv_shim = zbin / "systemd-detect-virt"
    sdv_shim.write_text('#!/usr/bin/env bash\n[[ "$*" == *--quiet* || "$*" == *-q* ]] || echo none\nexit 1\n', encoding="utf-8")
    sdv_shim.chmod(0o755)
    zenv = os.environ.copy()
    zenv["PATH"] = f"{zbin}:{zenv['PATH']}"
    zenv["SYSTEMD_LOG_LEVEL"] = "debug"
    sdv_real = pathlib.Path("/usr/bin/systemd-detect-virt")
    sdv_bak = tdir / "systemd-detect-virt.real"
    swapped = False
    try:
        res_zg = subprocess.run(["/usr/lib/systemd/system-generators/zram-generator", str(zout), str(zout), str(zout)], env=zenv, capture_output=True, text=True)
        if res_zg.returncode == 0 and not (zout / "dev-zram0.swap").is_file() and sdv_real.exists():
            shutil.copy2(sdv_real, sdv_bak)
            shutil.copy2(sdv_shim, sdv_real)
            swapped = True
            res_zg = subprocess.run(["/usr/lib/systemd/system-generators/zram-generator", str(zout), str(zout), str(zout)], env=zenv, capture_output=True, text=True)
    finally:
        if swapped and sdv_bak.exists():
            shutil.copy2(sdv_bak, sdv_real)
    assert res_zg.returncode == 0, f"zram-generator hiba (rc={res_zg.returncode}):\n--- conf ---\n{zg_txt}\n--- stdout ---\n{res_zg.stdout}\n--- stderr ---\n{res_zg.stderr}"
    gen_files = sorted(str(p.relative_to(zout)) for p in zout.rglob("*"))
    for fn in ("dev-zram0.swap", "dev-zram1.swap", "systemd-zram-setup@zram0.service.d/bindings.conf", "systemd-zram-setup@zram1.service.d/bindings.conf"):
        assert (zout / fn).is_file(), f"CachyOS zram-generator nem hozta létre: {fn}\nfiles={gen_files}\nstderr={res_zg.stderr}"
    s0 = (zout / "dev-zram0.swap").read_text(encoding="utf-8")
    assert "Priority=32767" in s0 and "systemd-zram-setup@zram0.service" in s0, s0
    b0 = (zout / "systemd-zram-setup@zram0.service.d/bindings.conf").read_text(encoding="utf-8")
    assert "KingSpec_0" in b0, b0
    print(f"OK [CachyOS-2] Valódi systemd-zram-generator (zram0+zram1 swap + writeback bindings) zöld: {gen_files}")

# 3. recomp.conf drop-in INI validáció
m_rc = re.search(r"printf\s+\x27([^\x27]*(?:\x27\\\x27\x27[^\x27]*)*)\x27\s*>\s*\"\$\{TARGET\}/etc/systemd/system/systemd-zram-setup@\.service\.d/recomp\.conf\"", bs)
assert m_rc, "bootstrap.sh: recomp.conf sablon nem található!"
rc_txt = subprocess.check_output(["bash", "-c", f"printf \x27{m_rc.group(1)}\x27"], text=True)
cp = configparser.ConfigParser(interpolation=None, strict=False)
cp.read_string(rc_txt)
_esp = cp["Service"].get("ExecStartPre", "")
assert "Service" in cp and "recomp_algorithm" in _esp, rc_txt
_m_sh = re.search(r"-c\s+[\x27\"](.+)[\x27\"]\s*$", _esp)
if _m_sh:
    subprocess.run(["bash", "-n"], input=_m_sh.group(1), text=True, check=True)
print("OK [CachyOS-3] systemd-zram-setup@.service.d/recomp.conf + ExecStartPre bash -n validálva!")

# 4. systemd-analyze verify minden configs/* unitra
sys_dir = pathlib.Path("/run/systemd/system"); usr_dir = pathlib.Path("/etc/systemd/user")
sys_dir.mkdir(parents=True, exist_ok=True); usr_dir.mkdir(parents=True, exist_ok=True)
bins, user_units = set(), []
for p in sorted(pathlib.Path("/src/configs").glob("*")):
    if p.suffix not in (".service", ".timer", ".socket"):
        continue
    raw = p.read_text(encoding="utf-8")
    for m in re.findall(r"ExecStart(?:Pre|Post)?=-?(?:/bin/bash\s+)?(/[^\s\"]+)", raw.replace("%h", "/root").replace("%u", "root")):
        bins.add(m)
    if "WantedBy=default.target" in raw:
        (usr_dir / p.name).write_text(raw, encoding="utf-8")
        user_units.append(p.name)
    else:
        (sys_dir / p.name).write_text(raw, encoding="utf-8")
for b in sorted(bins):
    bp = pathlib.Path(b)
    if not bp.exists():
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.symlink_to("/usr/bin/true")
xdg_rt = pathlib.Path("/tmp/xdg-rt")
xdg_rt.mkdir(mode=0o700, exist_ok=True)
pathlib.Path("/root/ComfyUI").mkdir(parents=True, exist_ok=True)
sa_env = {**os.environ, "XDG_RUNTIME_DIR": str(xdg_rt), "HOME": "/root", "USER": "root"}
for p in sorted(pathlib.Path("/src/configs").glob("*")):
    if p.suffix not in (".service", ".timer", ".socket"):
        continue
    if p.name in user_units:
        subprocess.run(["systemd-analyze", "--user", "verify", str(usr_dir / p.name)], env=sa_env, check=True)
    else:
        subprocess.run(["systemd-analyze", "verify", str(sys_dir / p.name)], env=sa_env, check=True)
for p in sorted(pathlib.Path("/src/configs").glob("*.timer")):
    for _cal in re.findall(r"^OnCalendar=(.+)$", p.read_text(encoding="utf-8"), re.M):
        subprocess.run(["systemd-analyze", "calendar", _cal.strip()], check=True, stdout=subprocess.DEVNULL)
print("OK [CachyOS-4] systemd-analyze verify + timer OnCalendar minden unitra zöld!")

# 5. 100% pacstrap csomagnév-audit élő [cachyos] + [core] + [extra] repók ellen (NULLA kihagyott csomag!)
m_ps = re.search(r"pacstrap\s+-K\s+\"\$TARGET\"\s+\\\n((?:[^\n]+\\\n)*[^\n]+)", bs)
assert m_ps, "bootstrap.sh: pacstrap blokk nem található!"
pkgs = [tok for tok in re.sub(r"\\\n", " ", m_ps.group(1)).split() if tok and not tok.startswith("-")]
cachy_core = {"linux-cachyos", "linux-cachyos-headers", "linux-cachyos-zfs", "zfs-utils", "cachyos-keyring"}
missing_core, missing_other = [], []
for pkg in sorted(set(pkgs) | cachy_core):
    if subprocess.run(["pacman", "-Si", pkg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        (missing_core if pkg in cachy_core else missing_other).append(pkg)
assert not missing_core, f"Kritikus CachyOS kernel/ZFS csomag hiányzik az élő [cachyos] repóból: {missing_core}"
assert not missing_other, f"Hiányzó pacstrap csomag az élő [cachyos]+[core]+[extra] repókból: {missing_other}"
print(f"OK [CachyOS-5] Mind a {len(pkgs)} pacstrap csomag (beleértve linux-cachyos-zfs + zfs-utils) létezik az élő [cachyos]+[core]+[extra] repókban!")

# 5b. Valódi bootstrap.sh mkinitcpio.conf sed transzformáció & hook-ellenőrzés (systemd -> udev+zfs & sd-zfs ág)
m_mk = re.search(r"# MKINITCPIO:.*?\nfi\n", bs, re.S)
assert m_mk, "bootstrap.sh: MKINITCPIO sed blokk nem található!"
for _mk_case, _has_sdzfs in (("udev_fallback", False), ("sd_zfs", True)):
    with tempfile.TemporaryDirectory() as _mkt:
        _mk_root = pathlib.Path(_mkt)
        (_mk_root / "etc").mkdir(parents=True)
        shutil.copy2("/etc/mkinitcpio.conf", _mk_root / "etc/mkinitcpio.conf")
        if _has_sdzfs:
            (_mk_root / "usr/lib/initcpio/install").mkdir(parents=True)
            (_mk_root / "usr/lib/initcpio/install/sd-zfs").write_text("", encoding="utf-8")
        _mk_sh = f'TARGET="{_mk_root}"\n' + m_mk.group(0)
        subprocess.run(["bash", "-euo", "pipefail", "-c", _mk_sh], check=True)
        _out_mk = subprocess.check_output(
            ["bash", "-euo", "pipefail", "-c", 'source "$1"; echo "MODS=${MODULES[*]}"; echo "HOOKS=${HOOKS[*]}"', "_", str(_mk_root / "etc/mkinitcpio.conf")],
            text=True,
        )
        _mods = next(l.split("=", 1)[1].split() for l in _out_mk.splitlines() if l.startswith("MODS="))
        _hooks = next(l.split("=", 1)[1].split() for l in _out_mk.splitlines() if l.startswith("HOOKS="))
        for _rm in ("mpt3sas", "nvme", "nvidia", "nvidia_modeset", "nvidia_uvm", "nvidia_drm"):
            assert _rm in _mods, f"mkinitcpio ({_mk_case}) hiányzó early module: {_rm} -> {_mods}"
        assert "fsck" not in _hooks, f"mkinitcpio ({_mk_case}) fsck hook nem törlődött: {_hooks}"
        _exp_zh = "sd-zfs" if _has_sdzfs else "zfs"
        if not _has_sdzfs:
            assert "udev" in _hooks and "systemd" not in _hooks, f"mkinitcpio (udev_fallback) systemd+zfs ütközés: {_hooks}"
        assert _exp_zh in _hooks and _hooks.index("block") < _hooks.index(_exp_zh), f"mkinitcpio ({_mk_case}) hibás ZFS hook sorrend: {_hooks}"
        for _hk in _hooks:
            assert (pathlib.Path("/usr/lib/initcpio/install") / _hk).is_file() or (_mk_root / "usr/lib/initcpio/install" / _hk).is_file(), f"Nem létező Arch/CachyOS mkinitcpio hook: {_hk}"
print("OK [CachyOS-5b] Valódi bootstrap.sh mkinitcpio.conf sed + early modules + hook-paritás (udev+zfs & sd-zfs) zöld!")

# 5d. Valódi CachyOS mkinitcpio initramfs-build + lsinitcpio audit (linux-cachyos + zfs + nvidia-open + hostid)
if not pathlib.Path("/etc/hostid").exists():
    subprocess.run(["zgenhostid", "-f", "0xdeadbeef"], check=True)
_kvers = [p.name for p in pathlib.Path("/usr/lib/modules").iterdir() if (p / "pkgbase").is_file()]
assert len(_kvers) == 1 and "cachyos" in _kvers[0], f"Váratlan telepített kernel verziók: {_kvers}"
_kver = _kvers[0]
with tempfile.TemporaryDirectory(prefix="symbiont-initramfs-") as _itd:
    _iroot = pathlib.Path(_itd)
    (_iroot / "etc").mkdir(parents=True)
    (_iroot / "usr/lib").mkdir(parents=True)
    shutil.copy2("/etc/mkinitcpio.conf", _iroot / "etc/mkinitcpio.conf")
    (_iroot / "usr/lib/initcpio").symlink_to("/usr/lib/initcpio")
    subprocess.run(["bash", "-euo", "pipefail", "-c", f'TARGET="{_iroot}"\n' + m_mk.group(0)], check=True)
    _img = _iroot / "initramfs-cachyos.img"
    _mk_res = subprocess.run(
        ["mkinitcpio", "-k", _kver, "-c", str(_iroot / "etc/mkinitcpio.conf"), "-S", "autodetect", "-g", str(_img)],
        capture_output=True, text=True,
    )
    assert _mk_res.returncode == 0, f"Valódi mkinitcpio build hiba (rc={_mk_res.returncode}):\n{_mk_res.stdout}\n{_mk_res.stderr}"
    assert "==> ERROR:" not in (_mk_res.stdout + _mk_res.stderr), f"mkinitcpio ERROR kimenetben:\n{_mk_res.stdout}\n{_mk_res.stderr}"
    assert _img.stat().st_size > 10 * 1024 * 1024, f"Túl kicsi initramfs ({_img.stat().st_size} B)!"
    _lsi = subprocess.check_output(["lsinitcpio", str(_img)], text=True)
    for _kmod in ("mpt3sas", "nvme", "nvidia", "nvidia_modeset", "nvidia_uvm", "nvidia_drm", "zfs", "spl"):
        _pat = re.compile(rf"(?:^|/){_kmod.replace('_', '[_-]')}\.ko(?:\.\w+)?$", re.M)
        assert _pat.search(_lsi), f"Valódi initramfs-ből hiányzik a(z) {_kmod} kernelmodul!"
    for _ib in ("usr/bin/zfs", "usr/bin/zpool", "etc/hostid"):
        assert re.search(rf"(?:^|/){re.escape(_ib)}$", _lsi, re.M), f"Valódi initramfs-ből hiányzik: {_ib}"
    print(f"OK [CachyOS-5d] Valódi mkinitcpio build ({_kver}, {_img.stat().st_size // (1024*1024)} MB) + lsinitcpio (ZFS + 6 early mod + hostid) zöld!")

# 5c. bootstrap.sh chroot systemctl enable unitnevek valódi CachyOS/Arch csomag-ellenőrzése
m_en = re.search(r"(?m)^systemctl\s+enable\s+(.+)$", bs)
assert m_en, "bootstrap.sh: systemctl enable sor nem található!"
en_units = [u if "." in u else f"{u}.service" for u in m_en.group(1).split() if not u.startswith("-")]
missing_units = []
need_fdb = False
for u in en_units:
    if (pathlib.Path("/usr/lib/systemd/system") / u).exists():
        continue
    need_fdb = True
if need_fdb:
    subprocess.run(["pacman", "-Fy"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for u in en_units:
        if (pathlib.Path("/usr/lib/systemd/system") / u).exists():
            continue
        fl = subprocess.run(["pacman", "-F", f"usr/lib/systemd/system/{u}"], capture_output=True, text=True)
        if fl.returncode != 0 or u not in fl.stdout:
            missing_units.append(u)
assert not missing_units, f"bootstrap.sh nem létező systemd unitot engedélyez az élő CachyOS/Arch repóban: {missing_units}"
print(f"OK [CachyOS-5c] bootstrap.sh chroot systemctl enable unitok léteznek az élő repóban: {en_units}")

# 6. Élő CachyOS/Arch nvidia-utils & linux-cachyos-zfs verzió-jelentés a 615/620 Guesthouse gate-hez
nv_info = subprocess.check_output(["pacman", "-Si", "nvidia-utils"], text=True)
zfs_info = subprocess.check_output(["pacman", "-Si", "linux-cachyos-zfs"], text=True)
nv_m = re.search(r"^Version\s*:\s*(\S+)", nv_info, re.M)
zfs_m = re.search(r"^Version\s*:\s*(\S+)", zfs_info, re.M)
nv_v = nv_m.group(1) if nv_m else "?"
zfs_v = zfs_m.group(1) if zfs_m else "?"
print(f"Info [CachyOS-6] Élő repó verziók: linux-cachyos-zfs={zfs_v}, nvidia-utils={nv_v}")
if not re.match(r"^(615|620)\.", nv_v):
    print(f"::warning::Élő CachyOS nvidia-utils ({nv_v}) eltér a Guesthouse 615/620 branchtől — élesben az IgnorePkg + archive pin kötelező!")

# 7. Tranzitív pacstrap csomag-zártsági és hardcoded CachyOS útvonal-audit (pacman -Si + pacman -Fl)
if not need_fdb:
    subprocess.run(["pacman", "-Fy"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

_all_si = subprocess.check_output(["pacman", "-Si"], text=True)
_deps_map, _prov_map = {}, {}
for _blk in _all_si.split("\n\n"):
    _nm = re.search(r"^Name\s*:\s*(\S+)", _blk, re.M)
    if not _nm:
        continue
    _name = _nm.group(1)
    _dm = re.search(r"^Depends On\s*:\s*(.+)", _blk, re.M)
    _pm = re.search(r"^Provides\s*:\s*(.+)", _blk, re.M)
    _deps = [] if (not _dm or _dm.group(1).strip() == "None") else [re.split(r"[<>=]", t)[0] for t in _dm.group(1).split()]
    _deps_map.setdefault(_name, _deps)
    _prov_map.setdefault(_name, _name)
    if _pm and _pm.group(1).strip() != "None":
        for _pt in _pm.group(1).split():
            _prov_map.setdefault(re.split(r"[<>=]", _pt)[0], _name)

_closure, _queue = set(), list(pkgs)
while _queue:
    _cur = _queue.pop()
    _real = _prov_map.get(_cur, _cur)
    if _real in _closure or _real not in _deps_map:
        continue
    _closure.add(_real)
    _queue.extend(_deps_map[_real])

_fl_out = subprocess.check_output(["pacman", "-Fl", *sorted(_closure)], text=True)
_pkg_files = {ln.split(" ", 1)[1] for ln in _fl_out.splitlines() if " " in ln}

# Hardcoded útvonalak (qemu-launch.py + systemd unitok)
_req_paths = [
    "usr/lib/virtiofsd",
    "usr/share/edk2/x64/OVMF_CODE.4m.fd",
    "usr/share/edk2/x64/OVMF_VARS.4m.fd",
    "usr/lib/systemd/systemd-socket-proxyd",
]
_miss_paths = [rp for rp in _req_paths if rp not in _pkg_files]
assert not _miss_paths, f"Hardcoded CachyOS fájlútvonal hiányzik a pacstrap tranzitív lezárásából: {_miss_paths}"

# Minden éles host script/unit által hívott rendszer-bináris
_req_bins = [
    "rdmsr", "wrmsr", "sdparm", "setpci", "lspci", "lsblk",
    "inotifywait", "sg_logs", "smartctl", "rsync", "rclone", "fuser", "ffmpeg",
    "upsc", "upsmon", "mkfs.ntfs", "mkisofs", "kdialog", "notify-send",
    "update-desktop-database", "gtk-update-icon-cache", "update-mime-database",
    "zstd", "efibootmgr", "python3", "cargo", "clang", "git", "curl", "zsh", "sudo", "zfs", "zpool",
]
_miss_bins = [b for b in _req_bins if f"usr/bin/{b}" not in _pkg_files]
assert not _miss_bins, f"Éles script által hívott bináris hiányzik a bootstrap.sh pacstrap listából: {_miss_bins}"
print(f"OK [CachyOS-7] pacstrap tranzitív zártság ({len(_closure)} csomag): {len(_req_paths)} hardcoded útvonal + {len(_req_bins)} CLI bináris mind megvan!")
