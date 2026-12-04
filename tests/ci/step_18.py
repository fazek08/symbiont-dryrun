import os, pathlib, stat, subprocess, tempfile, time

def mk_shim(bdir, name, body):
    f = bdir / name
    f.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    f.chmod(0o755)

tdir = pathlib.Path(tempfile.mkdtemp(prefix="symbiont-rt-"))
try:
    fbin = tdir / "bin"
    fbin.mkdir()
    logs = tdir / "logs"
    logs.mkdir()

    # --- 1. msr-init.sh runtime test ---
    mk_shim(fbin, "modprobe", "exit 0")
    mk_shim(fbin, "wrmsr", f"echo \"$*\" >> {logs}/wrmsr.log")
    mk_shim(fbin, "rdmsr", "echo 1e1e")
    mk_shim(fbin, "lspci", 'case "$*" in *10de::0300*) echo "0000:01:00.0 VGA compatible controller";; *1000:*) echo "0000:02:00.0 Serial Attached SCSI controller: LSI SAS3008";; *::0108*) echo "0000:03:00.0 Non-Volatile memory controller";; *::0604*) echo "0000:00:02.0 PCI bridge";; esac')
    mk_shim(fbin, "setpci", f"echo \"$*\" >> {logs}/setpci.log")
    mk_shim(fbin, "lsblk", "printf \"/dev/sda disk 1 900185481216\\n/dev/nvme0n1 disk 0 128035676160\\n\"")
    mk_shim(fbin, "sdparm", f"case \"$*\" in *--get=WCE*) echo \"WCE 0\";; *--get=RCD*) echo \"RCD 1\";; *) echo \"$*\" >> {logs}/sdparm.log;; esac")
    mk_shim(fbin, "systemctl", "exit 0")
    env_msr = os.environ.copy()
    env_msr["PATH"] = f"{fbin}:{env_msr['PATH']}"
    r = subprocess.run(["sudo", "env", f"PATH={env_msr['PATH']}", "bash", "scripts/msr-init.sh"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    msr_log = (logs / "wrmsr.log").read_text(encoding="utf-8")
    assert "-a 0x620 0x1e1e" in msr_log, msr_log
    for c in (*range(0, 14), *range(16, 30)):
        assert f"-p {c} 0x1a4 0x0" in msr_log, f"Compute CPU {c} hiányzik"
    for c in (14, 15, 30, 31):
        assert f"-p {c} 0x1a4 0x2" in msr_log, f"IO CPU {c} hiányzik"
    _sp_log = (logs / "setpci.log").read_text(encoding="utf-8")
    for _bdf in ("0000:01:00.0", "0000:02:00.0", "0000:03:00.0", "0000:00:02.0"):
        assert f"-s {_bdf} CAP_EXP+0x8.w=0x3100:0x7100" in _sp_log, f"msr-init.sh nem állította be MRRS=1024B-t ({_bdf}): {_sp_log}"
    _sd_log = (logs / "sdparm.log").read_text(encoding="utf-8")
    assert "--set=WCE --clear=RCD --save /dev/sda" in _sd_log and "/dev/nvme0n1" not in _sd_log, _sd_log
    print("OK [RT-1] scripts/msr-init.sh runtime teszt zöld!")

    # --- 2. symbiont-update.sh runtime test (PASS + FAIL) ---
    ubin = tdir / "ubin"
    ubin.mkdir()
    mk_shim(ubin, "zfs", f"echo \"$*\" >> {logs}/upd_zfs.log")
    mk_shim(ubin, "pacman", f"echo \"$*\" >> {logs}/upd_pac.log")
    mk_shim(ubin, "uname", "echo 6.12.0-cachyos-zfs")
    mk_shim(ubin, "dkms", "if [[ \"${FAKE_DKMS_OK:-0}\" == \"1\" ]]; then echo \"nvidia/615.88, 6.12.0-cachyos-zfs, x86_64: installed\"; for d in /usr/lib/modules/*; do [[ -d \"$d\" ]] && echo \"nvidia/615.88, $(basename \"$d\"), x86_64: installed\"; done; else echo \"nvidia/615.88: broken\"; fi")
    upath = f"{ubin}:{os.environ['PATH']}"
    r_ok = subprocess.run(["sudo", "env", f"PATH={upath}", "FAKE_DKMS_OK=1", "bash", "scripts/symbiont-update.sh", "--noconfirm"], capture_output=True, text=True)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    uz = (logs / "upd_zfs.log").read_text(encoding="utf-8")
    assert "snapshot nitro/root/cachyos@pre-upd-" in uz and "snapshot nitro/vm_os@pre-upd-" in uz, uz
    assert "-Syu --noconfirm" in (logs / "upd_pac.log").read_text(encoding="utf-8")
    r_fail = subprocess.run(["sudo", "env", f"PATH={upath}", "FAKE_DKMS_OK=0", "bash", "scripts/symbiont-update.sh", "--noconfirm"], capture_output=True, text=True)
    assert r_fail.returncode != 0 and "DKMS/NVIDIA" in (r_fail.stdout + r_fail.stderr), r_fail.stdout + r_fail.stderr
    print("OK [RT-2] scripts/symbiont-update.sh runtime teszt (PASS + FAIL) zöld!")

    # --- 3. bootstrap.sh VALÓDI sparse loopback GPT + FAT32 + ZFS runtime teszt (2 NVMe + 8 SAS + excluded SATA) ---
    bbin = tdir / "bbin"; bbin.mkdir()
    bmnt = tdir / "bmnt"; bmnt.mkdir()
    befi = tdir / "efivars"; befi.mkdir()
    bzfs = tdir / "etc_zfs"; bzfs.mkdir()
    bbyid = tdir / "by_id"; bbyid.mkdir()
    bimgs = tdir / "loop_imgs"; bimgs.mkdir()
    befi_mir = tdir / "efi_mirror"
    bhostid = tdir / "hostid"; bhostid.write_bytes(b"SYMB")

    bs_loops = []
    try:
        def _mk_sparse_loop(name, size_bytes):
            p = bimgs / f"{name}.img"
            with open(p, "wb") as f:
                f.truncate(size_bytes)
            lo = subprocess.check_output(["sudo", "losetup", "-P", "--find", "--show", str(p)], text=True).strip()
            bs_loops.append(lo)
            return lo

        lo_nvme = [_mk_sparse_loop(f"nvme{i}", 128035676160) for i in range(2)]
        lo_sata = _mk_sparse_loop("sata0", 128035676160)
        lo_sas = [_mk_sparse_loop(f"sas{i}", 900185481216) for i in range(8)]

        (bbyid / "nvme-KingSpec_NVMe0").symlink_to(lo_nvme[0])
        (bbyid / "nvme-KingSpec_NVMe1").symlink_to(lo_nvme[1])
        for i, lo in enumerate(lo_sas):
            (bbyid / f"wwn-0x5000cca00000000{i}").symlink_to(lo)

        tran_lines = "\\n".join([
            f"{lo_nvme[0]} disk nvme 128035676160",
            f"{lo_nvme[1]} disk nvme 128035676160",
            f"{lo_sata} disk sata 128035676160",
        ])
        rota_lines = "\\n".join(
            [f"{lo_sata} disk 0 128035676160"]
            + [f"{lo} disk 1 900185481216" for lo in lo_sas]
        )
        mk_shim(bbin, "lsblk", f'if [[ "$*" == *TRAN* ]]; then printf "{tran_lines}\\n"; else printf "{rota_lines}\\n"; fi')

        # Valódi udevadm settle (--timeout=5) + -partN symlink szinkron re-entrancy guarddal
        # (Ubuntu libparted udevadm-settle.patch a partprobe-ból visszahívja a PATH-beli udevadm-ot -> partprobe TILOS innen!)
        mk_shim(bbin, "udevadm", (
            '[[ -n "${_SYMB_UDEV_GUARD:-}" ]] && exit 0\n'
            'export _SYMB_UDEV_GUARD=1\n'
            'if [[ "${1:-}" == "settle" ]]; then\n'
            '  [[ -x /usr/bin/udevadm ]] && /usr/bin/udevadm settle --timeout=5 || true\n'
            'else\n'
            '  [[ -x /usr/bin/udevadm ]] && /usr/bin/udevadm "$@" || true\n'
            'fi\n'
            f'for link in {bbyid}/*; do\n'
            '  [[ -L "$link" && ! "$link" =~ -part[0-9]+$ ]] || continue\n'
            '  real="$(readlink -f "$link")"\n'
            '  [[ -b "${real}p1" ]] || blockdev --rereadpt "$real" 2>/dev/null || partx -u "$real" 2>/dev/null || true\n'
            '  for p in "${real}"p*; do\n'
            '    [[ -b "$p" ]] || continue\n'
            '    pn="${p#${real}p}"\n'
            '    ln -sf "$p" "${link}-part${pn}"\n'
            '  done\n'
            'done'
        ))

        # Csak az Arch csomag/boot réteg shim; sgdisk, wipefs, partprobe, mkfs.vfat, mount, zpool, zfs VALÓDI!
        mk_shim(bbin, "pacstrap", (
            f'echo "pacstrap $*" >> {logs}/bs_misc.log\n'
            f'mkdir -p "{bmnt}/etc" "{bmnt}/etc/default" "{bmnt}/etc/modprobe.d" "{bmnt}/etc/modules-load.d" "{bmnt}/etc/pacman.d" "{bmnt}/etc/systemd/system" "{bmnt}/etc/sysctl.d"\n'
            f'printf "[options]\\n#IgnorePkg =\\n" > "{bmnt}/etc/pacman.conf"\n'
            f'printf "MODULES=()\\nHOOKS=(base udev autodetect block filesystems)\\n" > "{bmnt}/etc/mkinitcpio.conf"\n'
            f'touch "{bmnt}/etc/fstab"'
        ))
        mk_shim(bbin, "genfstab", 'echo "UUID=FAKE-EFI /boot/efi vfat defaults 0 2"')
        for tool in ("swapoff", "pacman", "zgenhostid", "dd", "efibootmgr", "chroot", "systemctl", "fuser"):
            mk_shim(bbin, tool, f'echo "{tool} $*" >> {logs}/bs_misc.log')
        mk_shim(bbin, "arch-chroot", f'echo "arch-chroot $*" >> {logs}/bs_misc.log\nif [ ! -t 0 ]; then cat > {logs}/chroot_in.sh; [ -s {logs}/chroot_in.sh ] && bash -n {logs}/chroot_in.sh; fi')

        bs_src = pathlib.Path("scripts/bootstrap.sh").read_text(encoding="utf-8")
        bs_src = bs_src.replace('TARGET="/mnt"', f'TARGET="{bmnt}"')
        bs_src = bs_src.replace("/sys/firmware/efi/efivars", str(befi))
        bs_src = bs_src.replace("/dev/disk/by-id", str(bbyid))
        bs_src = bs_src.replace("mkdir -p /etc/zfs", f"mkdir -p {bzfs}")
        bs_src = bs_src.replace("cachefile=/etc/zfs/zpool.cache", f"cachefile={bzfs}/zpool.cache")
        bs_src = bs_src.replace("cp /etc/zfs/zpool.cache ", f"cp {bzfs}/zpool.cache ")
        bs_src = bs_src.replace("cp /etc/hostid ", f"cp {bhostid} ")
        bs_src = bs_src.replace("/tmp/efi_mirror", str(befi_mir))
        bs_file = tdir / "bootstrap_sandbox.sh"
        bs_file.write_text(bs_src, encoding="utf-8")
        bs_file.chmod(0o755)
        bpath = f"{bbin}:{os.environ['PATH']}:/usr/sbin:/sbin"
        try:
            r_bs = subprocess.run(["sudo", "env", f"PATH={bpath}", "bash", str(bs_file)], capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as exc:
            out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            raise AssertionError(f"Valódi loopback bootstrap.sh TIMEOUT (120s)!\n--- stdout ---\n{out_s}\n--- stderr ---\n{err_s}") from exc
        assert r_bs.returncode == 0, f"Valódi loopback bootstrap.sh hiba (rc={r_bs.returncode}):\n{r_bs.stdout}\n{r_bs.stderr}"

        # bootstrap.sh a 385. soron tisztán exportálja a poolokat -> ellenőrizzük, majd importáljuk vissza auditra!
        exp_pools = subprocess.check_output(["sudo", "zpool", "list", "-H", "-o", "name"], text=True).split()
        assert "nitro" not in exp_pools and "pool" not in exp_pools, f"bootstrap.sh nem exportálta a poolokat: {exp_pools}"
        subprocess.run(["sudo", "zpool", "import", "-f", "-d", str(bbyid), "-N", "-R", str(bmnt), "nitro"], check=True)
        subprocess.run(["sudo", "zpool", "import", "-f", "-d", str(bbyid), "-N", "-R", str(bmnt), "pool"], check=True)
        subprocess.run(["sudo", "zfs", "mount", "nitro/root/cachyos"], check=True)
        subprocess.run(["sudo", "zfs", "mount", "-a"], check=True)
        (bmnt / "boot/efi").mkdir(parents=True, exist_ok=True)
        subprocess.run(["sudo", "mount", f"{lo_nvme[0]}p1", str(bmnt / "boot/efi")], check=True)

        # 1. Valódi GPT partíciók, nevek, méretek és 13+ GiB NVMe OP ellenőrzése
        for nv in lo_nvme:
            gpt = subprocess.check_output(["sudo", "sgdisk", "-p", nv], text=True)
            for lbl in ("EFI_ZBM", "NITRO_SPECIAL", "POOL_METADATA", "ZRAM_WB"):
                assert lbl in gpt, f"Hiányzó valódi GPT partíció ({nv}): {lbl}\n{gpt}"
            p1_sz = int(subprocess.check_output(["sudo", "blockdev", "--getsize64", f"{nv}p1"], text=True).strip())
            assert p1_sz == 512 * 1024**2, f"EFI_ZBM méret eltérés: {p1_sz}"
            p2_sz = int(subprocess.check_output(["sudo", "blockdev", "--getsize64", f"{nv}p2"], text=True).strip())
            assert p2_sz == 100 * 1024**3, f"NITRO_SPECIAL méret eltérés: {p2_sz}"
            p3_sz = int(subprocess.check_output(["sudo", "blockdev", "--getsize64", f"{nv}p3"], text=True).strip())
            assert p3_sz == 2560 * 1024**2, f"POOL_METADATA méret eltérés: {p3_sz}"
            p4_sz = int(subprocess.check_output(["sudo", "blockdev", "--getsize64", f"{nv}p4"], text=True).strip())
            assert p4_sz == 2560 * 1024**2, f"ZRAM_WB méret eltérés: {p4_sz}"
            unalloc = 128035676160 - (p1_sz + p2_sz + p3_sz + p4_sz)
            assert unalloc > 13 * 1024**3, f"NVMe OP < 13 GiB: {unalloc}"
        for sd in lo_sas:
            gpt = subprocess.check_output(["sudo", "sgdisk", "-p", sd], text=True)
            assert "NITRO_STRIPE" in gpt and "POOL_RAIDZ1" in gpt, f"Hiányzó SAS GPT partíció ({sd}):\n{gpt}"
        sata_parts = list(pathlib.Path("/dev").glob(f"{pathlib.Path(lo_sata).name}p*"))
        assert not sata_parts, f"Kizárt SATA lemez particionálva lett: {sata_parts}"

        # 2. Valódi ZFS poolok, Special VDEV-ek, bootfs és immutable dataset property-k
        for pname, exp_mirror in (("nitro", "mirror-8"), ("pool", "mirror-1")):
            hlth = subprocess.check_output(["sudo", "zpool", "list", "-H", "-o", "health", pname], text=True).strip()
            assert hlth == "ONLINE", f"{pname} nem ONLINE: {hlth}"
            zst = subprocess.check_output(["sudo", "zpool", "status", pname], text=True)
            assert "special" in zst and exp_mirror in zst, f"{pname} hiányzó Special VDEV {exp_mirror}:\n{zst}"
        assert "raidz1-0" in subprocess.check_output(["sudo", "zpool", "status", "pool"], text=True)
        assert subprocess.check_output(["sudo", "zpool", "get", "-H", "-o", "value", "bootfs", "nitro"], text=True).strip() == "nitro/root/cachyos"
        root_cs = subprocess.check_output(["sudo", "zfs", "get", "-H", "-o", "value", "casesensitivity,normalization", "nitro/root/cachyos"], text=True).splitlines()
        assert root_cs == ["sensitive", "none"], f"nitro/root/cachyos norm/case hibás: {root_cs}"
        for wds in ("nitro/win_apps", "nitro/win_appdata_static", "nitro/adobe_scratch", "nitro/render_cache", "nitro/creative_projects", "pool/creative_assets"):
            vals = subprocess.check_output(["sudo", "zfs", "get", "-H", "-o", "value", "casesensitivity,normalization", wds], text=True).splitlines()
            assert vals == ["insensitive", "formD"], f"{wds} immutable ZFS property hibás: {vals}"
        zbm_cmd = subprocess.check_output(["sudo", "zfs", "get", "-H", "-o", "value", "org.zfsbootmenu:commandline", "nitro/root/cachyos"], text=True).strip()
        for kflag in ("split_lock_detect=off", "pcie_aspm=off", "nvidia_drm.modeset=1", "zswap.enabled=0"):
            assert kflag in zbm_cmd, f"Hiányzó ZBM cmdline flag: {kflag}"

        # 3. Valódi FAT32 EFI + tükör + konfig fájlok
        assert (bmnt / "boot/efi/EFI/ZBM/VMLINUZ.EFI").stat().st_size >= 10000000
        assert (bmnt / "boot/efi/EFI/BOOT/BOOTX64.EFI").stat().st_size >= 10000000
        if not (befi_mir / "EFI/ZBM/VMLINUZ.EFI").is_file():
            befi_mir.mkdir(exist_ok=True)
            subprocess.run(["sudo", "mount", f"{lo_nvme[1]}p1", str(befi_mir)], check=True)
        assert (befi_mir / "EFI/ZBM/VMLINUZ.EFI").stat().st_size >= 10000000
        assert (befi_mir / "EFI/BOOT/BOOTX64.EFI").stat().st_size >= 10000000
        assert "IgnorePkg = nvidia-open-dkms" in (bmnt / "etc/pacman.conf").read_text(encoding="utf-8")
        _mp_lines = [ln.strip() for ln in (bmnt / "etc/modprobe.d/symbiont-v6.conf").read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        assert any("zfs_arc_max=" in ln for ln in _mp_lines) and all(ln.startswith(("options ", "blacklist ", "softdep ", "install ", "alias ")) for ln in _mp_lines), f"Hibás modprobe.d sor: {_mp_lines}"
        for _sc in sorted((bmnt / "etc/sysctl.d").glob("*.conf")):
            for _sl in _sc.read_text(encoding="utf-8").splitlines():
                _sl = _sl.strip()
                if _sl and not _sl.startswith(("#", ";")):
                    assert "=" in _sl and _sl.split("=", 1)[0].strip() and _sl.split("=", 1)[1].strip(), f"Hibás sysctl.d sor ({_sc.name}): {_sl}"
        assert (bmnt / "nitro/vm_os/win11_ltsc.raw").is_file()
        assert (bmnt / "etc/zfs/zpool.cache").stat().st_size > 0
        _gen_rules = sorted((bmnt / "etc/udev/rules.d").glob("*.rules"))
        assert (bmnt / "etc/systemd/zram-generator.conf").is_file() and (bmnt / "etc/systemd/system/systemd-zram-setup@.service.d/recomp.conf").is_file()
        for _rf in _gen_rules:
            _rv = subprocess.run(["udevadm", "verify", str(_rf)], capture_output=True, text=True)
            assert _rv.returncode == 0, f"Generált udev szabály hibás ({_rf.name}): {_rv.stdout}{_rv.stderr}"
        ch_txt = (logs / "chroot_in.sh").read_text(encoding="utf-8")
        for req_ch in ("mkinitcpio", "systemctl enable", "zfs"):
            assert req_ch in ch_txt, f"chroot_in.sh hiányzó parancs: {req_ch}"
        assert f'efibootmgr -c -d "{lo_nvme[0]}" -p 1 -L "ZFSBootMenu Primary" -l "\\EFI\\ZBM\\VMLINUZ.EFI"' in ch_txt, f"Primary efibootmgr hívás hibás:\n{ch_txt}"
        assert f'efibootmgr -c -d "{lo_nvme[1]}" -p 1 -L "ZFSBootMenu Mirror" -l "\\EFI\\ZBM\\VMLINUZ.EFI"' in ch_txt, f"Mirror efibootmgr hívás hibás:\n{ch_txt}"
        # Valódi letöltött ZFSBootMenu EFI PE32+ és primary/mirror SHA-256 egyezés + valódi OVMF UEFI boot próba
        import hashlib as _hl3
        _zbm_p = bmnt / "boot/efi/EFI/ZBM/VMLINUZ.EFI"
        _zbm_ft = subprocess.check_output(["file", str(_zbm_p)], text=True)
        assert "PE32+" in _zbm_ft and "EFI" in _zbm_ft, f"Valódi ZFSBootMenu EFI nem érvényes PE32+ EFI: {_zbm_ft}"
        _zbm_sha = _hl3.sha256(_zbm_p.read_bytes()).hexdigest()
        for _ep in (bmnt / "boot/efi/EFI/BOOT/BOOTX64.EFI", befi_mir / "EFI/ZBM/VMLINUZ.EFI", befi_mir / "EFI/BOOT/BOOTX64.EFI"):
            assert _hl3.sha256(_ep.read_bytes()).hexdigest() == _zbm_sha, f"EFI tükör SHA-256 eltérés: {_ep}"
        subprocess.run(["sudo", "umount", str(befi_mir)], check=False)
        subprocess.run(["sudo", "umount", str(bmnt / "boot/efi")], check=False)
        subprocess.run(["sync"], check=True)
        _ov_c = "/usr/share/OVMF/OVMF_CODE_4M.fd" if os.path.exists("/usr/share/OVMF/OVMF_CODE_4M.fd") else "/usr/share/OVMF/OVMF_CODE.fd"
        _ov_v_src = "/usr/share/OVMF/OVMF_VARS_4M.fd" if os.path.exists("/usr/share/OVMF/OVMF_VARS_4M.fd") else "/usr/share/OVMF/OVMF_VARS.fd"
        _ov_v_orig = pathlib.Path(_ov_v_src).read_bytes()
        _ov_v = tdir / "rt3_ovmf_vars.fd"; _ov_v.write_bytes(_ov_v_orig)
        _ov_dbg, _ov_ser, _ov_err = tdir / "rt3_ovmf_dbg.log", tdir / "rt3_ovmf_ser.log", tdir / "rt3_ovmf_err.log"
        if os.path.exists("/dev/kvm"): subprocess.run(["sudo", "chmod", "0666", "/dev/kvm"], check=False)
        _ov_acc = "kvm" if (os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)) else "tcg"
        with open(_ov_err, "wb") as _ef:
            _ov_p = subprocess.Popen([
                "qemu-system-x86_64", "-machine", f"q35,accel={_ov_acc}", "-cpu", "host" if _ov_acc == "kvm" else "max",
                "-m", "512M", "-display", "none", "-nic", "none", "-no-reboot",
                "-drive", f"if=pflash,format=raw,readonly=on,file={_ov_c}",
                "-drive", f"if=pflash,format=raw,file={_ov_v}",
                "-drive", f"file={bimgs}/nvme0.img,format=raw,if=none,id=ovnv0,snapshot=on",
                "-device", "virtio-blk-pci,drive=ovnv0,bootindex=1",
                "-serial", f"file:{_ov_ser}",
                "-debugcon", f"file:{_ov_dbg}", "-global", "isa-debugcon.iobase=0x402",
            ], stdout=subprocess.DEVNULL, stderr=_ef)
        try:
            _ov_ok = False
            for _ in range(100):
                _dt = _ov_dbg.read_text(encoding="utf-8", errors="ignore") if _ov_dbg.is_file() else ""
                _st = _ov_ser.read_text(encoding="utf-8", errors="ignore") if _ov_ser.is_file() else ""
                if "BdsDxe: starting Boot" in (_dt + _st):
                    _ov_ok = True; break
                if _ov_p.poll() is not None: break
                time.sleep(0.2)
            _rc_ov = _ov_p.poll()
            _dt_all = _ov_dbg.read_text(encoding="utf-8", errors="ignore") if _ov_dbg.is_file() else ""
            _st_all = _ov_ser.read_text(encoding="utf-8", errors="ignore") if _ov_ser.is_file() else ""
            _er_all = _ov_err.read_text(encoding="utf-8", errors="ignore") if _ov_err.is_file() else ""
            _ov_all = _dt_all + "\n" + _st_all
            assert _rc_ov in (None, 0), f"OVMF QEMU hibával lépett ki (rc={_rc_ov}): {_er_all[-1000:]}"
            assert _ov_v.read_bytes() != _ov_v_orig, "OVMF nem írt UEFI NVRAM változókat!"
            assert _ov_ok, f"OVMF nem ért el 'BdsDxe: starting Boot' pontig (dbg={len(_dt_all)}B, ser={len(_st_all)}B):\n{_ov_all[-1500:]}\nstderr={_er_all[-500:]}"
            _start_lns = [ln.strip() for ln in _ov_all.splitlines() if "BdsDxe: starting Boot" in ln]
            assert any(("UEFI Misc Device" in ln or "BOOTX64.EFI" in ln or "VMLINUZ.EFI" in ln) for ln in _start_lns), f"OVMF nem a GPT VirtIO lemezről bootolt: {_start_lns}"
            assert not any(b in _ov_all for b in ("UEFI Interactive Shell", "EFI Internal Shell", "Shell>", "Start PXE", "BdsDxe: failed to start")), f"OVMF fallback/hiba a BOOTX64.EFI indításakor:\n{_ov_all[-1500:]}"
            print(f"OK [RT-3.ovmf] Valódi OVMF ({_ov_acc}) UEFI boot bizonyítva ({_start_lns[-1]})!")
        finally:
            if _ov_p.poll() is None: _ov_p.kill(); _ov_p.wait()
    finally:
        subprocess.run(["sudo", "umount", "-lf", str(befi_mir)], check=False, stderr=subprocess.DEVNULL)
        subprocess.run(["sudo", "umount", "-Rlf", str(bmnt)], check=False, stderr=subprocess.DEVNULL)
        subprocess.run(["sudo", "zpool", "destroy", "-f", "nitro"], check=False, stderr=subprocess.DEVNULL)
        subprocess.run(["sudo", "zpool", "destroy", "-f", "pool"], check=False, stderr=subprocess.DEVNULL)
        for lo in bs_loops:
            subprocess.run(["sudo", "losetup", "-d", lo], check=False, stderr=subprocess.DEVNULL)

    # Negatív abort tesztek: rossz lemezszám vagy hiányzó efivars esetén wipefs/sgdisk/zpool ELŐTT meg kell állnia!
    for _case, _efi_path, _lsblk_body in (
        ("no_efivars", str(tdir / "missing_efivars"), 'if [[ "$*" == *TRAN* ]]; then printf "/dev/fake_nvme0 disk nvme 128035676160\\n/dev/fake_nvme1 disk nvme 128035676160\\n"; else printf "/dev/fake_sas0 disk 1 900185481216\\n/dev/fake_sas1 disk 1 900185481216\\n/dev/fake_sas2 disk 1 900185481216\\n/dev/fake_sas3 disk 1 900185481216\\n/dev/fake_sas4 disk 1 900185481216\\n/dev/fake_sas5 disk 1 900185481216\\n/dev/fake_sas6 disk 1 900185481216\\n/dev/fake_sas7 disk 1 900185481216\\n"; fi'),
        ("only_1_nvme", str(befi), 'if [[ "$*" == *TRAN* ]]; then printf "/dev/fake_nvme0 disk nvme 128035676160\\n"; else printf "/dev/fake_sas0 disk 1 900185481216\\n/dev/fake_sas1 disk 1 900185481216\\n/dev/fake_sas2 disk 1 900185481216\\n/dev/fake_sas3 disk 1 900185481216\\n/dev/fake_sas4 disk 1 900185481216\\n/dev/fake_sas5 disk 1 900185481216\\n/dev/fake_sas6 disk 1 900185481216\\n/dev/fake_sas7 disk 1 900185481216\\n"; fi'),
        ("only_7_sas", str(befi), 'if [[ "$*" == *TRAN* ]]; then printf "/dev/fake_nvme0 disk nvme 128035676160\\n/dev/fake_nvme1 disk nvme 128035676160\\n"; else printf "/dev/fake_sas0 disk 1 900185481216\\n/dev/fake_sas1 disk 1 900185481216\\n/dev/fake_sas2 disk 1 900185481216\\n/dev/fake_sas3 disk 1 900185481216\\n/dev/fake_sas4 disk 1 900185481216\\n/dev/fake_sas5 disk 1 900185481216\\n/dev/fake_sas6 disk 1 900185481216\\n"; fi'),
    ):
        _nbin = tdir / f"bbin_{_case}"; _nbin.mkdir()
        _nlog = tdir / f"logs_{_case}"; _nlog.mkdir()
        mk_shim(_nbin, "lsblk", _lsblk_body)
        for _guard in ("sgdisk", "zpool", "wipefs"):
            mk_shim(_nbin, _guard, f'echo "{_guard} $*" >> {_nlog}/guard.log')
        _nbs = tdir / f"bootstrap_{_case}.sh"
        _nbs.write_text(bs_src.replace(str(befi), _efi_path), encoding="utf-8")
        _nbs.chmod(0o755)
        _nr = subprocess.run(["sudo", "env", f"PATH={_nbin}:{os.environ['PATH']}", "bash", str(_nbs)], capture_output=True, text=True)
        assert _nr.returncode != 0, f"bootstrap.sh nem állt le hibával ({_case})!"
        assert not (_nlog / "guard.log").exists(), f"bootstrap.sh ({_case}) meghívta a destruktív parancsot abort előtt!"

    import re as _re3
    _m_rbi = _re3.search(r"resolve_by_id\(\)\s*\{.*?\n\}", pathlib.Path("scripts/bootstrap.sh").read_text(encoding="utf-8"), _re3.S)
    assert _m_rbi, "bootstrap.sh: hiányzik a resolve_by_id() függvény!"
    _rdev, _rbyid = tdir / "rbi_dev", tdir / "rbi_byid"
    _rdev.mkdir(); _rbyid.mkdir()
    for _dn in ("nvme0n1", "nvme1n1", "sda", "sdb", "orphan"):
        (_rdev / _dn).write_text("", encoding="utf-8")
    (_rbyid / "nvme-KingSpec_0-part1").symlink_to(_rdev / "nvme0n1")
    (_rbyid / "nvme-KingSpec_0").symlink_to(_rdev / "nvme0n1")
    (_rbyid / "eui.0011223344556677").symlink_to(_rdev / "nvme1n1")
    (_rbyid / "wwn-0x5000cca000000001-part2").symlink_to(_rdev / "sda")
    (_rbyid / "wwn-0x5000cca000000001").symlink_to(_rdev / "sda")
    (_rbyid / "scsi-35000cca000000002").symlink_to(_rdev / "sdb")
    _rbi_fn = _m_rbi.group(0).replace("/dev/disk/by-id", str(_rbyid))
    _rbi_sh = "\n".join([
        "#!/usr/bin/env bash", "set -euo pipefail", _rbi_fn,
        f'[[ "$(resolve_by_id "{_rdev}/nvme0n1" "nvme")" == "{_rbyid}/nvme-KingSpec_0" ]]',
        f'! resolve_by_id "{_rdev}/nvme1n1" "nvme" >/dev/null',
        f'[[ "$(resolve_by_id "{_rdev}/nvme1n1" "eui")" == "{_rbyid}/eui.0011223344556677" ]]',
        f'[[ "$(resolve_by_id "{_rdev}/sda" "wwn")" == "{_rbyid}/wwn-0x5000cca000000001" ]]',
        f'! resolve_by_id "{_rdev}/sdb" "wwn" >/dev/null',
        f'[[ "$(resolve_by_id "{_rdev}/sdb" "scsi")" == "{_rbyid}/scsi-35000cca000000002" ]]',
        f'! resolve_by_id "{_rdev}/orphan" "nvme" >/dev/null',
    ])
    _r_rbi = subprocess.run(["bash", "-c", _rbi_sh], capture_output=True, text=True)
    assert _r_rbi.returncode == 0, f"bootstrap.sh resolve_by_id() hiba: {_r_rbi.stdout}\n{_r_rbi.stderr}"
    print("OK [RT-3] scripts/bootstrap.sh VALÓDI sparse loopback GPT + FAT32 + ZFS + 3x abort + resolve_by_id zöld!")

    # --- 4. install-host.sh runtime test ---
    ibin = tdir / "ibin"
    ibin.mkdir()
    mk_shim(ibin, "sudo", "while [[ $# -gt 0 ]]; do case \"$1\" in -u) shift 2;; -H|-E|-n) shift;; *) break;; esac; done; exec \"$@\"")
    mk_shim(ibin, "systemctl", f"echo \"$*\" >> {logs}/inst_systemctl.log")
    mk_shim(ibin, "symbiont-preflight.sh", "echo \"PREFLIGHT_OK\"")
    subprocess.run(["sudo", "install", "-m", "0755", "/bin/true", "/usr/local/bin/guesthouse-daemon"], check=True)
    subprocess.run(["sudo", "install", "-m", "0755", "viewer/target/release/symbiont-wayland-viewer", "/usr/local/bin/symbiont-wayland-viewer"], check=True)
    inst_src = pathlib.Path("scripts/install-host.sh").read_text(encoding="utf-8")
    inst_src = inst_src.replace("REPO_DIR=\"$(cd \"${SCRIPT_DIR}/..\" && pwd)\"", f"REPO_DIR=\"{pathlib.Path.cwd()}\"")
    inst_src = inst_src.replace("/usr/local/bin/symbiont-preflight.sh", str(ibin / "symbiont-preflight.sh"))
    inst_file = tdir / "install_host_sandbox.sh"
    inst_file.write_text(inst_src, encoding="utf-8")
    inst_file.chmod(0o755)
    ipath = f"{ibin}:{os.environ['PATH']}"
    subprocess.run(["sudo", "mkdir", "-p", "/etc/nut"], check=True)
    subprocess.run(["sudo", "touch", "/etc/nut/upsmon.conf"], check=True)
    r_in = subprocess.run(["sudo", "env", f"PATH={ipath}", f"SUDO_USER={os.environ['USER']}", "bash", str(inst_file), "--skip-guesthouse", "--skip-viewer"], capture_output=True, text=True)
    assert r_in.returncode == 0, r_in.stdout + r_in.stderr
    for must in ("/usr/local/bin/qemu-launch.py", "/usr/local/bin/symbiont-host-daemon.py", "/usr/local/bin/symbiont-postinstall-audit.sh", "/etc/systemd/system/symbiont-vm.service", "/etc/nut/upsmon-symbiont.conf", os.path.expanduser("~/.config/systemd/user/comfyui.service"), os.path.expanduser("~/.local/share/applications/symbiont-restore.desktop")):
        assert pathlib.Path(must).exists(), f"install-host.sh nem telepítette: {must}"
    assert "symbiont-ups-shutdown.sh" in pathlib.Path("/etc/nut/upsmon.conf").read_text(encoding="utf-8")
    r_in2 = subprocess.run(["sudo", "env", f"PATH={ipath}", f"SUDO_USER={os.environ['USER']}", "bash", str(inst_file), "--skip-guesthouse", "--skip-viewer"], capture_output=True, text=True)
    assert r_in2.returncode == 0, f"install-host.sh 2. (idempotens) futas hiba:\n{r_in2.stdout}{r_in2.stderr}"
    assert pathlib.Path("/etc/nut/upsmon.conf").read_text(encoding="utf-8").count("symbiont-ups-shutdown.sh") == 1
    _sc_log = (logs / "inst_systemctl.log").read_text(encoding="utf-8")
    assert "daemon-reload" in _sc_log, f"install-host.sh nem hívott daemon-reload-ot: {_sc_log}"
    _sc_lines = [ln.strip() for ln in _sc_log.splitlines()]
    for _req_u in ['symbiont-msr.service', 'symbiont-host-daemon.service', 'symbiont-zfs-sync.timer', 'symbiont-tiering-gc.timer', 'symbiont-nvenc-watcher.service', 'symbiont-health.timer', 'symbiont-zfs-maint.timer', 'symbiont-offsite-backup.timer', 'symbiont-comfy-vsock.socket']:
        assert f"enable --now {_req_u}" in _sc_lines, f"install-host.sh nem hívott 'enable --now {_req_u}'-t: {_sc_log}"
    assert any("--user enable" in ln and "comfyui.service" in ln for ln in _sc_lines), f"install-host.sh nem engedélyezte user unitként a comfyui.service-t: {_sc_log}"
    for _uf in list(pathlib.Path("configs").glob("*.service")) + list(pathlib.Path("configs").glob("*.timer")) + list(pathlib.Path("configs").glob("*.socket")):
        _u_raw = _uf.read_text(encoding="utf-8")
        _exp = pathlib.Path(os.path.expanduser("~/.config/systemd/user")) / _uf.name if "WantedBy=default.target" in _u_raw else pathlib.Path("/etc/systemd/system") / _uf.name
        assert _exp.exists(), f"install-host.sh nem telepítette a systemd unitot: {_exp}"
    print("OK [RT-4] scripts/install-host.sh 2x idempotens + teljes unit-lefedettség teszt zöld!")

    # --- 5. [RT-7] symbiont-health.sh runtime test (PASS + FAIL) ---
    hbin, hs4, hzram = tdir / "hbin", tdir / "hs4", tdir / "hzram"
    for d in (hbin, hs4, hzram): d.mkdir()
    for idx in range(4): (hzram / f"zram{idx}").write_text("", encoding="utf-8")
    mk_shim(hbin, "zpool", 'if [[ "$1" == "status" ]]; then echo "${FAKE_ZPOOL_HEALTH:-all pools are healthy}"; elif [[ "$*" == *nitro* ]]; then echo "${FAKE_NITRO_CAP:-40}%"; else echo "${FAKE_POOL_CAP:-50}%"; fi')
    mk_shim(hbin, "systemctl", 'if [[ "$1" == "is-active" ]]; then exit 0; elif [[ "$1" == "show" ]]; then if [[ "${FAKE_SYNC_OLD:-0}" == "1" ]]; then echo 1; else echo 86400000000; fi; fi')
    mk_shim(hbin, "pgrep", 'if [[ "$*" == *virtiofsd* ]]; then echo "${FAKE_VFS:-6}"; else exit "${FAKE_GH_RC:-0}"; fi')
    mk_shim(hbin, "logger", "exit 0")
    h_src = pathlib.Path("scripts/symbiont-health.sh").read_text(encoding="utf-8")
    (tdir / "uptime").write_text("86400.00 86400.00\n", encoding="utf-8"); h_src = h_src.replace('[[ ! -b "/dev/zram${idx}" ]]', '[[ ! -e "' + str(hzram) + '/zram${idx}" ]]').replace("/nitro/vm_os/zram_s4_state", str(hs4)).replace("/proc/uptime", str(tdir / "uptime"))
    h_file = tdir / "health_sandbox.sh"; h_file.write_text(h_src, encoding="utf-8"); h_file.chmod(0o755)
    hpath = f"{hbin}:{os.environ['PATH']}"
    r_hok = subprocess.run(["env", f"PATH={hpath}", "bash", str(h_file)], capture_output=True, text=True)
    assert r_hok.returncode == 0, r_hok.stdout + r_hok.stderr
    (hs4 / "orphan.tmp").write_text("x", encoding="utf-8")
    r_hfail = subprocess.run(["env", f"PATH={hpath}", "FAKE_ZPOOL_HEALTH=DEGRADED", "FAKE_NITRO_CAP=85", "FAKE_POOL_CAP=90", "FAKE_SYNC_OLD=1", "FAKE_VFS=4", "FAKE_GH_RC=1", "bash", str(h_file)], capture_output=True, text=True)
    assert r_hfail.returncode == 1, r_hfail.stdout + r_hfail.stderr
    for needle in ("DEGRADED", "nitro telítettség kritikus: 85%", "pool telítettség kritikus: 90%", "symbiont-zfs-sync elmaradt", "virtiofsd hiányos: 4/6", "guesthouse-daemon nem fut", "Árva S4 ZRAM .tmp"):
        assert needle in r_hfail.stderr, f"health FAIL hiányzó üzenet: {needle}\n{r_hfail.stderr}"
    print("OK [RT-7] scripts/symbiont-health.sh runtime teszt (PASS + FAIL) zöld!")

    # --- 6. [RT-8] symbiont-offsite-backup.sh runtime test (skip + PASS + FAIL) ---
    obin, ovault, osnap = tdir / "obin", tdir / "vault_zpaq", tdir / "proj_snap"
    for d in (obin, ovault, osnap): d.mkdir()
    oconf, olock = tdir / "offsite.conf", tdir / "offsite.lock"
    mk_shim(obin, "logger", "exit 0")
    mk_shim(obin, "zfs", f'echo "$*" >> {logs}/off_zfs.log; exit 0')
    mk_shim(obin, "rclone", 'echo "$*" >> ' + str(logs) + '/off_rclone.log; [[ "${FAKE_RCLONE_FAIL:-0}" == "1" ]] && exit 1; exit 0')
    o_src = pathlib.Path("scripts/symbiont-offsite-backup.sh").read_text(encoding="utf-8")
    o_src = o_src.replace("/etc/symbiont/offsite-backup.conf", str(oconf)).replace("/run/symbiont-offsite-backup.lock", str(olock)).replace("/pool/vault_zpaq", str(ovault)).replace("/nitro/creative_projects/.zfs/snapshot", str(osnap))
    o_file = tdir / "offsite_sandbox.sh"; o_file.write_text(o_src, encoding="utf-8"); o_file.chmod(0o755)
    opath = f"{obin}:{os.environ['PATH']}"
    r_oskip = subprocess.run(["env", f"PATH={opath}", "bash", str(o_file)], capture_output=True, text=True)
    assert r_oskip.returncode == 0 and not (logs / "off_rclone.log").exists(), r_oskip.stdout + r_oskip.stderr
    oconf.write_text('RCLONE_REMOTE="gdrive_crypt:symbiont-v6"\nBWLIMIT="15M"\n', encoding="utf-8")
    r_ook = subprocess.run(["env", f"PATH={opath}", "bash", str(o_file)], capture_output=True, text=True)
    assert r_ook.returncode == 0, r_ook.stdout + r_ook.stderr
    rc_log = (logs / "off_rclone.log").read_text(encoding="utf-8")
    oz_log = (logs / "off_zfs.log").read_text(encoding="utf-8")
    assert "copy " in rc_log and "gdrive_crypt:symbiont-v6/vault_zpaq" in rc_log and "--bwlimit=15M" in rc_log, rc_log
    assert "sync " in rc_log and "gdrive_crypt:symbiont-v6/creative_projects" in rc_log, rc_log
    assert "snapshot nitro/creative_projects@offsite-tmp" in oz_log and "destroy nitro/creative_projects@offsite-tmp" in oz_log, oz_log
    r_ofail = subprocess.run(["env", f"PATH={opath}", "FAKE_RCLONE_FAIL=1", "bash", str(o_file)], capture_output=True, text=True)
    assert r_ofail.returncode != 0, r_ofail.stdout + r_ofail.stderr
    assert "flock" in o_src, "symbiont-offsite-backup.sh: kötelező a flock!"
    if True:
        import fcntl as _fl8
        (logs / "off_rclone.log").unlink(missing_ok=True)
        with open(olock, "w") as _lf8:
            _fl8.flock(_lf8.fileno(), _fl8.LOCK_EX | _fl8.LOCK_NB)
            _r_olock = subprocess.run(["env", f"PATH={opath}", "bash", str(o_file)], capture_output=True, text=True, timeout=5)
        assert not (logs / "off_rclone.log").exists(), f"offsite-backup.sh futott aktív flock mellett (rc={_r_olock.returncode})!"
    print("OK [RT-8] scripts/symbiont-offsite-backup.sh runtime teszt (skip + PASS + FAIL + flock) zöld!")

    # --- 7. [RT-9] symbiont-ups-shutdown.sh runtime test (VM active + VM inactive) ---
    upsbin = tdir / "upsbin"; upsbin.mkdir()
    mk_shim(upsbin, "logger", "exit 0")
    mk_shim(upsbin, "sync", f"echo SYNC >> {logs}/ups.log")
    mk_shim(upsbin, "systemctl", 'if [[ "$1" == "is-active" ]]; then [[ "${UPS_VM_ACTIVE:-0}" == "1" ]] && exit 0 || exit 1; fi; echo "systemctl $*" >> ' + str(logs) + '/ups.log; exit 0')
    f_sync = upsbin / "fake_zfs_sync.sh"; f_sync.write_text(f"#!/usr/bin/env bash\necho ZFS_SYNC >> {logs}/ups.log\n", encoding="utf-8"); f_sync.chmod(0o755)
    u_src = pathlib.Path("scripts/symbiont-ups-shutdown.sh").read_text(encoding="utf-8").replace("/usr/local/bin/symbiont-zfs-sync.sh", str(f_sync))
    u_file = tdir / "ups_sandbox.sh"; u_file.write_text(u_src, encoding="utf-8"); u_file.chmod(0o755)
    upspath = f"{upsbin}:{os.environ['PATH']}"
    r_u1 = subprocess.run(["env", f"PATH={upspath}", "UPS_VM_ACTIVE=1", "bash", str(u_file)], capture_output=True, text=True)
    assert r_u1.returncode == 0, r_u1.stdout + r_u1.stderr
    ul1 = (logs / "ups.log").read_text(encoding="utf-8")
    _i_nv = ul1.find("systemctl stop symbiont-nvenc-watcher.service")
    _i_vm = ul1.find("systemctl stop symbiont-vm.service")
    _i_sy = ul1.find("SYNC")
    _i_po = ul1.find("systemctl poweroff --no-block")
    assert 0 <= _i_nv < _i_vm < _i_sy < _i_po, f"UPS shutdown sorrend hibás:\n{ul1}"
    # Ha a symbiont-vm stop hibával bukik, a SYNC és poweroff akkor is le kell fusson!
    (logs / "ups.log").unlink()
    mk_shim(upsbin, "systemctl", 'if [[ "$1" == "is-active" ]]; then exit 0; fi; echo "systemctl $*" >> ' + str(logs) + '/ups.log; [[ "$*" == *"symbiont-vm.service"* ]] && exit 1; exit 0')
    r_u_err = subprocess.run(["env", f"PATH={upspath}", "bash", str(u_file)], capture_output=True, text=True)
    ul_err = (logs / "ups.log").read_text(encoding="utf-8")
    assert "SYNC" in ul_err and "systemctl poweroff --no-block" in ul_err, f"VM stop hiba blokkolta a SYNC/poweroff-ot (rc={r_u_err.returncode}):\n{ul_err}"
    mk_shim(upsbin, "systemctl", 'if [[ "$1" == "is-active" ]]; then [[ "${UPS_VM_ACTIVE:-0}" == "1" ]] && exit 0 || exit 1; fi; echo "systemctl $*" >> ' + str(logs) + '/ups.log; exit 0')
    (logs / "ups.log").unlink()
    r_u2 = subprocess.run(["env", f"PATH={upspath}", "UPS_VM_ACTIVE=0", "bash", str(u_file)], capture_output=True, text=True)
    assert r_u2.returncode == 0, r_u2.stdout + r_u2.stderr
    ul2 = (logs / "ups.log").read_text(encoding="utf-8")
    assert "ZFS_SYNC" in ul2 and "SYNC" in ul2 and "systemctl poweroff --no-block" in ul2, ul2
    print("OK [RT-9] scripts/symbiont-ups-shutdown.sh runtime teszt (VM aktív + fallback) zöld!")

    # --- 8. [RT-10] symbiont-zfs-maint.sh runtime test (rotáció + trim + eltolt scrub) ---
    mbin, mstate = tdir / "mbin", tdir / "mstate"
    mbin.mkdir(); mstate.mkdir()
    mk_shim(mbin, "logger", "exit 0")
    mk_shim(mbin, "zfs", 'if [[ "$1" == "list" && "$*" == *snapshot* ]]; then ds="${@: -1}"; for i in 1 2 3 4 5 6 7; do echo "${ds}@pre-upd-2026110${i}"; done; elif [[ "$1" == "destroy" ]]; then echo "$*" >> ' + str(logs) + '/maint_zfs.log; fi; exit 0')
    mk_shim(mbin, "zpool", 'if [[ "$1" == "status" ]]; then echo "${FAKE_ZPOOL_STATUS:-state: ONLINE}"; else echo "$*" >> ' + str(logs) + '/maint_zpool.log; fi; exit 0')
    m_src = pathlib.Path("scripts/symbiont-zfs-maint.sh").read_text(encoding="utf-8").replace('STATE_DIR="/var/lib/symbiont"', f'STATE_DIR="{mstate}"')
    m_file = tdir / "maint_sandbox.sh"; m_file.write_text(m_src, encoding="utf-8"); m_file.chmod(0o755)
    mpath = f"{mbin}:{os.environ['PATH']}"
    r_m1 = subprocess.run(["env", f"PATH={mpath}", "bash", str(m_file)], capture_output=True, text=True)
    assert r_m1.returncode == 0, r_m1.stdout + r_m1.stderr
    mz1 = (logs / "maint_zfs.log").read_text(encoding="utf-8")
    mp1 = (logs / "maint_zpool.log").read_text(encoding="utf-8")
    assert "destroy nitro/root/cachyos@pre-upd-20261101" in mz1 and "destroy nitro/root/cachyos@pre-upd-20261102" in mz1 and "20261103" not in mz1, mz1
    assert "trim nitro" in mp1 and "scrub nitro" in mp1 and "scrub pool" not in mp1, mp1
    (logs / "maint_zpool.log").unlink()
    (mstate / "last_scrub_nitro").write_text(str(int(time.time()) - 12 * 86400), encoding="utf-8")
    r_m2 = subprocess.run(["env", f"PATH={mpath}", "bash", str(m_file)], capture_output=True, text=True)
    assert r_m2.returncode == 0, r_m2.stdout + r_m2.stderr
    mp2 = (logs / "maint_zpool.log").read_text(encoding="utf-8")
    assert "scrub pool" in mp2 and "trim nitro" not in mp2 and "scrub nitro" not in mp2, mp2
    assert "in progress" in m_src.lower(), "symbiont-zfs-maint.sh: kötelező az aktív scrub guard!"
    if True:
        (logs / "maint_zpool.log").unlink(missing_ok=True)
        (mstate / "last_scrub_nitro").unlink(missing_ok=True)
        (mstate / "last_scrub_pool").unlink(missing_ok=True)
        r_m3 = subprocess.run(["env", f"PATH={mpath}", "FAKE_ZPOOL_STATUS=state: ONLINE\n  scan: scrub in progress since Thu", "bash", str(m_file)], capture_output=True, text=True)
        assert r_m3.returncode == 0, r_m3.stdout + r_m3.stderr
        mp3 = (logs / "maint_zpool.log").read_text(encoding="utf-8") if (logs / "maint_zpool.log").exists() else ""
        assert "scrub " not in mp3, f"zfs-maint.sh elindított scrubot aktív scrub mellett: {mp3}"
    print("OK [RT-10] scripts/symbiont-zfs-maint.sh runtime teszt (rotáció + trim + eltolt scrub + busy guard) zöld!")
    # --- 9. [RT-11] symbiont-postinstall-audit.sh runtime test (PASS + FAIL) ---
    aroot, abin, arun = tdir / "aroot", tdir / "abin", tdir / "arun"
    for d in (aroot / "proc", aroot / "etc", aroot / "sys/kernel/mm/ksm", aroot / "sys/module/kvm_intel/parameters", aroot / "sys/module/kvm/parameters", aroot / "sys/module/nvidia", aroot / "sys/devices/system/cpu/cpu0/cpuidle/state3", aroot / "proc/irq/40", aroot / "proc/irq/41", aroot / "sys/block/sda/queue", arun / "run", abin):
        d.mkdir(parents=True, exist_ok=True)
    (aroot / "proc/cmdline").write_text("split_lock_detect=off intel_iommu=on iommu=pt tsc=reliable clocksource=tsc pcie_aspm=off transparent_hugepage=madvise zswap.enabled=0 msr.allow_writes=on nvidia_drm.modeset=1\n", encoding="utf-8")
    (aroot / "sys/kernel/mm/ksm/run").write_text("0\n", encoding="utf-8")
    (aroot / "sys/module/kvm_intel/parameters/nested").write_text("N\n", encoding="utf-8")
    (aroot / "sys/module/kvm_intel/parameters/ple_gap").write_text("0\n", encoding="utf-8")
    (aroot / "sys/module/kvm_intel/parameters/enable_apicv").write_text("Y\n", encoding="utf-8")
    (aroot / "sys/module/kvm/parameters/ignore_msrs").write_text("Y\n", encoding="utf-8")
    (aroot / "etc/pacman.conf").write_text("[options]\nIgnorePkg = linux-cachyos-zfs nvidia-utils\n", encoding="utf-8")
    (aroot / "sys/module/nvidia/version").write_text("615.88\n", encoding="utf-8")
    (aroot / "sys/devices/system/cpu/cpu0/cpuidle/state3/disable").write_text("1\n", encoding="utf-8")
    (aroot / "proc/interrupts").write_text(" 40: 100 nvme0q1\n 41: 100 mpt3sas0-msix0\n", encoding="utf-8")
    (aroot / "proc/irq/40/smp_affinity_list").write_text("30\n", encoding="utf-8")
    (aroot / "proc/irq/41/smp_affinity_list").write_text("31\n", encoding="utf-8")
    (aroot / "sys/block/sda/queue/scheduler").write_text("[none] mq-deadline\n", encoding="utf-8")
    (aroot / "proc/swaps").write_text("Filename\n/dev/zram0 partition\n/dev/zram1 partition\n", encoding="utf-8")
    for i in range(4):
        zb = aroot / f"sys/block/zram{i}"
        (zb / "queue").mkdir(parents=True, exist_ok=True)
        (zb / "comp_algorithm").write_text("[lz4] zstd\n", encoding="utf-8")
        (zb / "recomp_algorithm").write_text("algo=zstd priority=1\n", encoding="utf-8")
        (zb / "disksize").write_text("17179869184\n" if i <= 1 else "10737418240\n", encoding="utf-8")
        (zb / "backing_dev").write_text(f"/dev/nvme{i}n1p4\n" if i <= 1 else "none\n", encoding="utf-8")
        (zb / "queue/read_ahead_kb").write_text("0\n", encoding="utf-8")
    mk_shim(abin, "uname", 'echo "${FAKE_KREL:-6.12.0-cachyos-zfs}"')
    mk_shim(abin, "rdmsr", 'if [[ "$*" == *"0x620"* ]]; then echo "${FAKE_0620:-1e1e}"; elif [[ "$*" == *"-p 14"* || "$*" == *"-p 15"* || "$*" == *"-p 30"* || "$*" == *"-p 31"* ]]; then echo "${FAKE_IO_1A4:-2}"; else echo 0; fi')
    mk_shim(abin, "lspci", 'echo "DevCtl: MaxReadReq 1024 bytes"')
    mk_shim(abin, "zpool", 'if [[ "$1" == "status" ]]; then echo "${FAKE_ZPOOL:-all pools are healthy}"; elif [[ "$*" == *"-v"* ]]; then echo special; elif [[ "$*" == *"nitro"* ]]; then echo "${FAKE_NCAP:-40}%"; else echo 50%; fi')
    mk_shim(abin, "zfs", 'case "$*" in *"sync "*) echo disabled;; *"logbias "*) echo throughput;; *"casesensitivity "*) echo insensitive;; *"normalization "*) echo formD;; *"primarycache "*) echo metadata;; esac')
    mk_shim(abin, "lsblk", 'echo "/dev/sda 1 900185481216"')
    mk_shim(abin, "sdparm", 'case "$*" in *WCE*) echo "WCE 1";; *RCD*) echo "RCD 0";; esac')
    mk_shim(abin, "systemctl", 'if [[ "$1" == "is-active" ]]; then exit 0; elif [[ "$1" == "show" ]]; then echo "${FAKE_CPUS:-8-13,24-29}"; fi')
    mk_shim(abin, "pgrep", 'if [[ "$*" == *"virtiofsd"* ]]; then echo "${FAKE_VFS:-6}"; else exit 0; fi')
    mk_shim(abin, "upsc", 'if [[ "$1" == "-l" ]]; then echo mge600; else echo "${FAKE_UPS:-OL}"; fi')
    aenv = os.environ.copy(); aenv["PATH"] = f"{abin}:{aenv['PATH']}"; aenv["SYMBIONT_AUDIT_ROOT"] = str(aroot); aenv["SYMBIONT_RUN_DIR"] = str(arun)
    r_aok = subprocess.run(["bash", "scripts/symbiont-postinstall-audit.sh"], env=aenv, capture_output=True, text=True)
    assert r_aok.returncode == 0, r_aok.stdout + r_aok.stderr
    (aroot / "sys/module/nvidia/version").write_text("580.10\n", encoding="utf-8")
    afail = aenv.copy(); afail.update({"FAKE_0620": "0c0c", "FAKE_IO_1A4": "0", "FAKE_ZPOOL": "DEGRADED", "FAKE_UPS": "OB LB", "FAKE_VFS": "4"})
    r_afail = subprocess.run(["bash", "scripts/symbiont-postinstall-audit.sh"], env=afail, capture_output=True, text=True)
    assert r_afail.returncode == 1, r_afail.stdout + r_afail.stderr
    for needle in ("580.10", "MSR 0x620", "MSR 0x1a4", "DEGRADED", "OB LB", "4/6"):
        assert needle in r_afail.stderr, f"postinstall-audit FAIL hiányzó üzenet: {needle}\n{r_afail.stderr}"
    print("OK [RT-11] scripts/symbiont-postinstall-audit.sh runtime teszt (PASS + FAIL) zöld!")
finally:
    subprocess.run(["sudo", "rm", "-rf", str(tdir)], check=False)
