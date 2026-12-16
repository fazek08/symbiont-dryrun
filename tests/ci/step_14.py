import importlib.util, json, pathlib, re, subprocess, tempfile

imp = pathlib.Path("scripts/guesthouse-import.sh").read_text(encoding="utf-8")
m = re.search(r"python3 - \"\$QEMU_PID\" \"\$FLAGS_JSON\" << \x27PY\x27\n(.*?)\nPY", imp, re.S)
assert m, "guesthouse-import.sh: hiányzik az inline QEMU flag-kinyerő!"
if True:
    with tempfile.TemporaryDirectory(prefix="symbiont-import-test-") as tmp:
        tdir = pathlib.Path(tmp)
        fake_cmd = tdir / "cmdline"
        out_json = tdir / "gpupv-flags.json"
        fake_args = [
            "qemu-system-x86_64",
            "-object", "memory-backend-file,id=gpio,size=64G,mem-path=/dev/shm/gpupv-iomem,share=on",
            "-chardev", "socket,id=gpg,fd=20",
            "-chardev", "socket,id=gpv,fd=21",
            "-device", "vmbus-bridge",
            "-device", "gpupv-global,chardev=gpg,iomem=gpio",
            "-device", "gpupv-render,chardev=gpv",
        ]
        fake_cmd.write_bytes(b"\0".join(a.encode() for a in fake_args) + b"\0")
        code = m.group(1).replace('f"/proc/{pid}/cmdline"', repr(str(fake_cmd)))
        res = subprocess.run(["python3", "-c", code, "99999", str(out_json)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        flags = json.loads(out_json.read_text(encoding="utf-8"))
        assert any("mem-path=/proc/self/fd/12" in x for x in flags), flags
        assert any("/run/symbiont/run/global.sock" in x for x in flags), flags
        assert any("/run/symbiont/run/vgpu.sock" in x for x in flags), flags
        qspec = importlib.util.spec_from_file_location("qemu_launch", "scripts/qemu-launch.py")
        ql = importlib.util.module_from_spec(qspec)
        qspec.loader.exec_module(ql)
        ql.FLAGS_JSON = out_json
        assert ql.load_gpupv_flags() == flags
        print("OK guesthouse-import.sh flag-kinyerő -> gpupv-flags.json -> qemu-launch.py zöld!")

        # Teljes guesthouse-import.sh bash wrapper runtime tesztek (580 FAIL, hiányzó --iso FAIL, teljes E2E PASS)
        import os as _os4, sys as _sys4
        gbin = tdir / "gh_bin"; gbin.mkdir()
        groot = tdir / "gh_root"
        for _d in ("vm_os", "stage", "etc", "repo/scripts", "repo/guest"):
            (groot / _d).mkdir(parents=True)
        for _gf in ("autounattend.xml", "guest-setup.ps1"):
            (groot / "repo/guest" / _gf).write_bytes((pathlib.Path("guest") / _gf).read_bytes())
        ovmf_f = groot / "OVMF_VARS.4m.fd"; ovmf_f.write_bytes(b"OVMF")
        win_iso = groot / "win11.iso"; win_iso.write_bytes(b"ISO")
        gh_disk = groot / "gh_disk_link/disk.raw"
        gh_sb = imp.replace('VM_DIR="/nitro/vm_os"', f'VM_DIR="{groot}/vm_os"')
        gh_sb = gh_sb.replace('SETUP_STAGE="/nitro/win_apps/SymbiontSetup"', f'SETUP_STAGE="{groot}/stage"')
        gh_sb = gh_sb.replace('FLAGS_JSON="/etc/symbiont/gpupv-flags.json"', f'FLAGS_JSON="{groot}/etc/gpupv-flags.json"')
        gh_sb = gh_sb.replace('/usr/share/edk2/x64/OVMF_VARS.4m.fd', str(ovmf_f))
        gh_sb = gh_sb.replace('truncate -s 64G', 'truncate -s 1M')
        gh_file = groot / "repo/scripts/guesthouse-import.sh"
        gh_file.write_text(gh_sb, encoding="utf-8"); gh_file.chmod(0o755)
        def _mk_g(name, body):
            f = gbin / name; f.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8"); f.chmod(0o755)
        gpath = f"{gbin}:{_os4.environ['PATH']}"
        _mk_g("nvidia-smi", "echo 580.12")
        r_nv = subprocess.run(["sudo", "env", f"PATH={gpath}", "bash", str(gh_file), "--iso", str(win_iso)], capture_output=True, text=True)
        assert r_nv.returncode != 0 and "580" in r_nv.stderr, f"guesthouse-import 580 gate hiba: {r_nv.stderr}"
        _mk_g("nvidia-smi", "echo 615.88")
        r_ni = subprocess.run(["sudo", "env", f"PATH={gpath}", "bash", str(gh_file)], capture_output=True, text=True)
        assert r_ni.returncode != 0 and "--iso" in r_ni.stderr, f"guesthouse-import --iso gate hiba: {r_ni.stderr}"
        # Valódi mkisofs (genisoimage) -> valódi ISO9660+Joliet image + loop-mount ellenőrzés
        fq = gbin / "qemu-system-x86_64"; fq.symlink_to(_sys4.executable)
        gcmd = f'{fq} -c "import time; time.sleep(1.2)" -object memory-backend-file,id=gpio,size=64G,mem-path=/dev/shm/gpupv-iomem,share=on -chardev socket,id=gpg,fd=20 -chardev socket,id=gpv,fd=21 -device vmbus-bridge -device gpupv-global,chardev=gpg,iomem=gpio -device gpupv-render,chardev=gpv'
        r_ok = subprocess.run(["sudo", "env", f"PATH={gpath}", "bash", str(gh_file), "--iso", str(win_iso), "--gh-disk", str(gh_disk), "--gh-cmd", gcmd], capture_output=True, text=True, timeout=20)
        assert r_ok.returncode == 0, f"guesthouse-import E2E hiba:\n{r_ok.stdout}\n{r_ok.stderr}"
        assert gh_disk.is_symlink() and gh_disk.resolve() == (groot / "vm_os/win11_ltsc.raw").resolve()
        iso_p = groot / "vm_os/symbiont-setup.iso"
        assert (groot / "stage/autounattend.xml").is_file() and (groot / "stage/guest-setup.ps1").is_file() and iso_p.is_file()
        iso_lbl = subprocess.check_output(["blkid", "-s", "LABEL", "-o", "value", str(iso_p)], text=True).strip()
        assert iso_lbl == "SYMB_SETUP", f"Valódi symbiont-setup.iso label eltérés: {iso_lbl!r}"
        iso_mnt = groot / "iso_mnt"; iso_mnt.mkdir()
        subprocess.run(["sudo", "mount", "-o", "loop,ro", str(iso_p), str(iso_mnt)], check=True)
        try:
            assert (iso_mnt / "autounattend.xml").read_bytes() == pathlib.Path("guest/autounattend.xml").read_bytes(), "ISO autounattend.xml tartalom eltérés!"
            assert (iso_mnt / "guest-setup.ps1").read_bytes() == pathlib.Path("guest/guest-setup.ps1").read_bytes(), "ISO guest-setup.ps1 tartalom eltérés (Joliet/BOM hiba)!"
        finally:
            subprocess.run(["sudo", "umount", str(iso_mnt)], check=False)
        ef = json.loads((groot / "etc/gpupv-flags.json").read_text(encoding="utf-8"))
        assert any("mem-path=/proc/self/fd/12" in x for x in ef) and any("/run/symbiont/run/vgpu.sock" in x for x in ef), ef
        # --gh-vm <NAME> (Guesthouse v0.21 `guesthouse-vm command`) + fallback runtime teszt
        _ghvm_body = "\n".join([
            "cat <<'GH_EOF'",
            "#!/usr/bin/env bash",
            "mkdir -p /run/user/1000/guesthouse/run",
            "GUESTHOUSE_RAM=16G GUESTHOUSE_RAM_FILE=/dev/shm/gpupv-ram.standalone GUESTHOUSE_WINDOW_FILE=/dev/shm/gpupv-window.standalone guesthouse-daemon &",
            "/home/test/.local/lib/guesthouse/current/qemu/build/qemu-system-x86_64 \\",
            "  -machine q35,smm=on,memory-backend=ram0 \\",
            "  -object memory-backend-file,id=ram0,size=16G,mem-path=/dev/shm/gpupv-ram.standalone,share=on \\",
            "  -device vmbus-bridge,mmio-base=0x10000000000,mmio-size=0x1000000000 \\",
            "  -device hv-timesync \\",
            "  -chardev socket,id=gpg,path=/run/user/1000/guesthouse/run-1/global.sock,reconnect-ms=500 \\",
            "  -object memory-backend-file,id=gpio,size=64G,mem-path=/dev/shm/gpupv-window.standalone,share=on \\",
            "  -device gpupv-global,chardev=gpg,instanceid=711dad3a-73ce-468b-90a9-ede6906841b2,iomem=gpio,iomem-base=0x10000000000 \\",
            "  -chardev socket,id=gpv,path=/run/user/1000/guesthouse/run-1/vgpu.sock \\",
            "  -device gpupv-vgpu,chardev=gpv,instanceid=7a1e2f30-4c55-4d6e-9f10-0123456789ab \\",
            "  -device gpupv-render,channel=7a1e2f30-4c55-4d6e-9f10-0123456789ab,hostcaps=1,version=43",
            "GH_EOF",
        ])
        _mk_g("guesthouse-vm", _ghvm_body)
        (groot / "etc/gpupv-flags.json").unlink(missing_ok=True)
        r_ghvm = subprocess.run(["sudo", "env", f"PATH={gpath}", "bash", str(gh_file), "--gh-vm", "win11"], capture_output=True, text=True, timeout=15)
        assert r_ghvm.returncode == 0, f"guesthouse-import --gh-vm E2E hiba:\n{r_ghvm.stdout}\n{r_ghvm.stderr}"
        ef_vm = json.loads((groot / "etc/gpupv-flags.json").read_text(encoding="utf-8"))
        ef_vm_s = " ".join(ef_vm)
        assert "vmbus-bridge,mmio-base=0x10000000000,mmio-size=0x1000000000" in ef_vm, ef_vm
        assert "hv-timesync" in ef_vm, ef_vm
        assert any("id=gpio" in x and "mem-path=/proc/self/fd/12" in x for x in ef_vm), ef_vm
        assert any("id=gpg" in x and "path=/run/symbiont/run/global.sock" in x and x.count("reconnect-ms=") == 1 for x in ef_vm), ef_vm
        assert any("id=gpv" in x and "path=/run/symbiont/run/vgpu.sock,reconnect-ms=500" in x for x in ef_vm), ef_vm
        assert any("gpupv-render" in x and "hostcaps=1,version=43" in x for x in ef_vm), ef_vm
        assert "id=ram0" not in ef_vm_s and "gpupv-ram" not in ef_vm_s, f"ram0 szivárgott a gpupv-flags.json-ba: {ef_vm}"
        _mk_g("guesthouse-vm", 'echo "machine not installed" >&2; exit 1')
        r_ghvm_fail = subprocess.run(["sudo", "env", f"PATH={gpath}", "bash", str(gh_file), "--gh-vm", "win11"], capture_output=True, text=True, timeout=15)
        assert r_ghvm_fail.returncode != 0, "Hibázó guesthouse-vm command (--iso/--gh-cmd nélkül) nem térhet vissza 0-val!"
        r_ghvm_fb = subprocess.run(["sudo", "env", f"PATH={gpath}", "bash", str(gh_file), "--gh-vm", "win11", "--iso", str(win_iso), "--gh-cmd", gcmd], capture_output=True, text=True, timeout=20)
        assert r_ghvm_fb.returncode == 0 and "visszalépés" in r_ghvm_fb.stderr, f"guesthouse-vm -> /proc/cmdline fallback hiba:\n{r_ghvm_fb.stdout}\n{r_ghvm_fb.stderr}"
        print("OK guesthouse-import.sh --gh-vm (guesthouse-vm command v0.21 + fail + cmdline fallback) zöld!")
        print("OK guesthouse-import.sh teljes bash wrapper (580 FAIL + --iso FAIL + E2E pgrep/ISO/symlink) zöld!")
        subprocess.run(["sudo", "rm", "-rf", str(groot)], check=False)


assert pathlib.Path("scripts/symbiont-preflight.sh").is_file(), "Hiányzó scripts/symbiont-preflight.sh!"
pf = subprocess.run(["bash", "scripts/symbiont-preflight.sh"], capture_output=True, text=True)
comb = (pf.stdout + pf.stderr).lower()
for bad in ("unbound variable", "syntax error", "unexpected eof"):
    assert bad not in comb, f"symbiont-preflight.sh hiba ({bad}): {pf.stdout}{pf.stderr}"
assert pf.returncode != 0, f"symbiont-preflight.sh nem jelzett hibát csupasz runneren (rc=0)!\n{pf.stdout}{pf.stderr}"
assert any(k in comb for k in ("fail", "hiba", "hiányz", "error", "nem ", "kritikus", "✗", "[!]")), f"symbiont-preflight.sh FAIL kimenete üres:\n{pf.stdout}{pf.stderr}"
print(f"OK symbiont-preflight.sh FAIL-ág teszt zöld (rc={pf.returncode})!")
with tempfile.TemporaryDirectory(prefix="symbiont-pf-pass-") as _ptmp:
    import importlib.util as _ilu_pf, json as _j_pf, os as _ospf, socket as _sk_pf, threading as _th_pf
    pdir = pathlib.Path(_ptmp) / "root"; pbin = pathlib.Path(_ptmp) / "bin"; prun = pathlib.Path(_ptmp) / "run"
    pbin.mkdir(parents=True); prun.mkdir(parents=True)
    for _d in (
        "proc", "etc/symbiont", "etc/nut", "nitro/vm_os", "dev/cpu/0", "dev/dri",
        "sys/kernel/mm/ksm", "sys/kernel/mm/transparent_hugepage",
        "sys/module/zfs/parameters", "sys/module/kvm_intel/parameters",
        "sys/module/kvm/parameters", "sys/module/vhost_vsock", "sys/module/nvidia",
        "sys/devices/system/cpu/cpu0/cpufreq", "sys/devices/pci0/sas_host/end_device-0:0", "sys/block/sda",
    ):
        (pdir / _d).mkdir(parents=True, exist_ok=True)
    (pdir / "proc/cmdline").write_text("pcie_aspm=off intel_iommu=on iommu=pt split_lock_detect=off tsc=reliable clocksource=tsc transparent_hugepage=madvise\n", encoding="utf-8")
    (pdir / "sys/kernel/mm/ksm/run").write_text("0\n", encoding="utf-8")
    (pdir / "sys/kernel/mm/transparent_hugepage/enabled").write_text("always [madvise] never\n", encoding="utf-8")
    (pdir / "sys/module/kvm_intel/parameters/nested").write_text("N\n", encoding="utf-8")
    (pdir / "sys/module/kvm_intel/parameters/enable_apicv").write_text("Y\n", encoding="utf-8")
    (pdir / "sys/module/kvm_intel/parameters/ple_gap").write_text("0\n", encoding="utf-8")
    (pdir / "sys/module/kvm_intel/parameters/ple_window").write_text("0\n", encoding="utf-8")
    (pdir / "sys/module/kvm/parameters/ignore_msrs").write_text("Y\n", encoding="utf-8")
    (pdir / "sys/module/nvidia/version").write_text("615.88\n", encoding="utf-8")
    (pdir / "sys/module/zfs/parameters/zfs_arc_max").write_text(str(16 * 1024**3) + "\n", encoding="utf-8")
    (pdir / "sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").write_text("3200000\n", encoding="utf-8")
    (pdir / "sys/block/sda/device").symlink_to(pdir / "sys/devices/pci0/sas_host/end_device-0:0")
    (pdir / "dev/cpu/0/msr").write_bytes(b"")
    (pdir / "dev/dri/renderD128").write_bytes(b"")
    (pdir / "etc/hostid").write_bytes(b"\xde\xad\xbe\xef")
    (pdir / "etc/nut/upsmon.conf").write_text("MONITOR mge@localhost 1 monuser pass master\n", encoding="utf-8")
    (pdir / "etc/pacman.conf").write_text("[options]\nIgnorePkg = linux-cachyos-zfs nvidia-open-dkms nvidia-utils\n", encoding="utf-8")
    (pdir / "etc/symbiont/offsite-backup.conf").write_text('RCLONE_REMOTE="gdrive_crypt:symbiont-v6"\n', encoding="utf-8")
    (pdir / "nitro/vm_os/win11_ltsc.raw").write_bytes(b"RAW")
    for _i in range(4):
        (pdir / f"dev/zram{_i}").write_text("", encoding="utf-8")
        _zb = pdir / f"sys/block/zram{_i}"; _zb.mkdir(parents=True, exist_ok=True)
        (_zb / "comp_algorithm").write_text("[lz4] zstd\n", encoding="utf-8")
        (_zb / "recomp_algorithm").write_text("algo=zstd priority=1\n", encoding="utf-8")
        (_zb / "disksize").write_text("17179869184\n", encoding="utf-8")
        if _i <= 1:
            (_zb / "backing_dev").write_text(f"/dev/nvme{_i}n1p3\n", encoding="utf-8")
    def _mk_pf(name, body):
        f = pbin / name; f.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8"); f.chmod(0o755)
    _mk_pf("uname", "echo 6.12.0-cachyos-zfs")
    _mk_pf("nproc", "echo 32")
    _mk_pf("rdmsr", 'if [[ "$*" == *"0x620"* ]]; then echo 1e1e; elif [[ "$*" == *"-p 14"* ]]; then echo 2; else echo 0; fi')
    _mk_pf("lspci", 'if [[ "$1" == "-vv" ]]; then echo "DevCtl: MaxReadReq 1024 bytes"; else printf "01:00.0 VGA RTX 2080\n02:00.0 SAS SAS3008\n"; fi')
    _mk_pf("modinfo", 'echo "Dual MIT/GPL"')
    _mk_pf("nvidia-smi", 'echo "GPU 0: NVIDIA GeForce RTX 2080 (UUID: GPU-test)"')
    _mk_pf("sdparm", 'echo "  WCE         1  [cha: y, def:  1, sav:  1]"')
    _mk_pf("upsc", 'if [[ "$1" == "-l" ]]; then echo mge; else echo OL; fi')
    _mk_pf("zpool", 'case "$1" in list) if [[ "$*" == *health* ]]; then echo ONLINE; else echo 40%; fi ;; get) echo 12 ;; status) printf "  pool: $2\n state: ONLINE\n\t$2 ONLINE 0 0 0\n\tspecial\n\t  mirror-1 ONLINE 0 0 0\n" ;; esac')
    _mk_pf("zfs", 'if [[ "$1" == "list" ]]; then exit 0; fi; case "$*" in *"sync "*) echo disabled;; *"logbias "*) echo throughput;; *"casesensitivity "*) echo insensitive;; *"normalization "*) echo formD;; *"special_small_blocks nitro/root/cachyos"*|*"special_small_blocks nitro/win_apps"*|*"special_small_blocks nitro/creative_projects"*) echo 128K;; *"special_small_blocks nitro/vm_os"*) echo 64K;; *"special_small_blocks"*) echo 0;; esac')
    _mk_pf("systemctl", 'case "$1" in is-enabled) echo enabled ;; is-active) [[ "$2" == "--quiet" ]] || echo active; exit 0 ;; *) exit 0 ;; esac')
    _mk_pf("pgrep", 'if [[ "$1" == "-cx" && "$2" == "virtiofsd" ]]; then echo 6; exit 0; fi; exit 0')
    for _b in ("qemu-system-x86_64", "virtiofsd", "guesthouse-daemon", "symbiont-wayland-viewer", "zpaqfranz", "rclone"):
        _mk_pf(_b, "exit 0")
    pf_sb = pathlib.Path("scripts/symbiont-preflight.sh").read_text(encoding="utf-8")
    pf_sb = pf_sb.replace("/proc/cmdline", str(pdir / "proc/cmdline")).replace("/sys/", str(pdir / "sys") + "/")
    pf_sb = pf_sb.replace("/etc/pacman.conf", str(pdir / "etc/pacman.conf")).replace("/etc/symbiont/offsite-backup.conf", str(pdir / "etc/symbiont/offsite-backup.conf"))
    pf_sb = pf_sb.replace("/etc/hostid", str(pdir / "etc/hostid")).replace("/etc/nut/upsmon.conf", str(pdir / "etc/nut/upsmon.conf"))
    pf_sb = pf_sb.replace("/dev/cpu/0/msr", str(pdir / "dev/cpu/0/msr")).replace("/dev/dri/renderD*", str(pdir / "dev/dri/renderD*"))
    pf_sb = pf_sb.replace("/nitro/vm_os/win11_ltsc.raw", str(pdir / "nitro/vm_os/win11_ltsc.raw")).replace("/run/symbiont", str(prun))
    pf_sb = pf_sb.replace('dev="/dev/zram${idx}"', 'dev="' + str(pdir) + '/dev/zram${idx}"').replace('[[ -b "$dev" ]]', '[[ -e "$dev" ]]')
    pf_f = pathlib.Path(_ptmp) / "preflight_pass.sh"; pf_f.write_text(pf_sb, encoding="utf-8"); pf_f.chmod(0o755)
    r_pfok = subprocess.run(["sudo", "env", f"PATH={pbin}:{_ospf.environ['PATH']}", "bash", str(pf_f)], capture_output=True, text=True)
    assert r_pfok.returncode == 0 and "WARN: 0 | FAIL: 0" in r_pfok.stdout and "100% TISZTA" in r_pfok.stdout, f"symbiont-preflight.sh PASS-ág hiba (rc={r_pfok.returncode}):\n{r_pfok.stdout}\n{r_pfok.stderr}"
    for _fname, _sev, _fpath, _bad_v, _good_v in (
        ("ksm_on", "FAIL", pdir / "sys/kernel/mm/ksm/run", "1\n", "0\n"),
        ("nv_580", "FAIL", pdir / "sys/module/nvidia/version", "580.12\n", "615.88\n"),
        ("zram_no_wb", "FAIL", pdir / "sys/block/zram0/backing_dev", "none\n", "/dev/nvme0n1p3\n"),
        ("kvm_nested", "WARN", pdir / "sys/module/kvm_intel/parameters/nested", "Y\n", "N\n"),
        ("no_ignorepkg", "WARN", pdir / "etc/pacman.conf", "[options]\n", "[options]\nIgnorePkg = linux-cachyos-zfs nvidia-open-dkms nvidia-utils\n"),
    ):
        _fpath.write_text(_bad_v, encoding="utf-8")
        try:
            _r1f = subprocess.run(["sudo", "env", f"PATH={pbin}:{_ospf.environ['PATH']}", "bash", str(pf_f)], capture_output=True, text=True)
            if _sev == "FAIL":
                assert _r1f.returncode != 0 and "FAIL: 1" in _r1f.stdout, f"preflight 1-FAIL ({_fname}) nem bukott el (rc={_r1f.returncode}):\n{_r1f.stdout}"
            else:
                assert _r1f.returncode == 0 and "[WARN]" in _r1f.stdout and "WARN: 1 | FAIL: 0" in _r1f.stdout and "100% TISZTA" not in _r1f.stdout, f"preflight 1-WARN ({_fname}) hibás:\n{_r1f.stdout}"
        finally:
            _fpath.write_text(_good_v, encoding="utf-8")

    # --live smoke: valódi SymbiontHostDaemon._write_status() séma + valódi UNIX QMP szerver
    _dm_spec = _ilu_pf.spec_from_file_location("symbiont_dm_pf", "daemon/symbiont-host-daemon.py")
    _dm_mod = _ilu_pf.module_from_spec(_dm_spec); _dm_spec.loader.exec_module(_dm_mod)
    _dm_mod.STATUS_FILE = prun / "status.json"
    _dm_inst = _dm_mod.SymbiontHostDaemon()
    _dm_inst.mem_connected = True
    _dm_inst.vsock_ctrl_writer = type("_W", (), {"is_closing": lambda self: False})()
    _dm_inst._write_status()

    _aux_socks = []
    for _sn in ("focus.sock", "guest-ctrl.sock"):
        _s = _sk_pf.socket(_sk_pf.AF_UNIX, _sk_pf.SOCK_STREAM); _s.bind(str(prun / _sn)); _s.listen(1)
        _aux_socks.append(_s)
    _qstop = _th_pf.Event()
    _qsrv = _sk_pf.socket(_sk_pf.AF_UNIX, _sk_pf.SOCK_STREAM); _qsrv.bind(str(prun / "qmp.sock")); _qsrv.listen(4); _qsrv.settimeout(0.2)
    def _qmp_loop():
        while not _qstop.is_set():
            try: conn, _ = _qsrv.accept()
            except _sk_pf.timeout: continue
            except OSError: break
            with conn:
                f = conn.makefile("rwb", buffering=0)
                f.write(b'{"QMP":{"version":{"qemu":{"major":9}}}}\n')
                for raw in f:
                    ex = _j_pf.loads(raw.decode()).get("execute")
                    if ex == "query-status": f.write(b'{"return":{"status":"running"}}\n')
                    elif ex == "query-balloon": f.write(b'{"return":{"actual":8589934592}}\n')
                    else: f.write(b'{"return":{}}\n')
    _qt = _th_pf.Thread(target=_qmp_loop, daemon=True); _qt.start()
    try:
        r_live = subprocess.run(["sudo", "env", f"PATH={pbin}:{_ospf.environ['PATH']}", "bash", str(pf_f), "--live"], capture_output=True, text=True)
        assert r_live.returncode == 0 and "WARN: 0 | FAIL: 0" in r_live.stdout and "Élő QMP ping" in r_live.stdout and "Daemon status.json" in r_live.stdout, f"preflight --live PASS hiba (rc={r_live.returncode}):\n{r_live.stdout}\n{r_live.stderr}"
        _dm_inst.mem_connected = False; _dm_inst._write_status()
        r_lfail = subprocess.run(["sudo", "env", f"PATH={pbin}:{_ospf.environ['PATH']}", "bash", str(pf_f), "--live"], capture_output=True, text=True)
        assert r_lfail.returncode != 0 and "FAIL: 1" in r_lfail.stdout and "mem_connected=False" in r_lfail.stdout, f"preflight --live FAIL-ág hiba (rc={r_lfail.returncode}):\n{r_lfail.stdout}"
    finally:
        _qstop.set(); _qsrv.close(); _qt.join(timeout=2.0)
        for _s in _aux_socks: _s.close()
    print("OK symbiont-preflight.sh PASS + 5x 1-hibás FAIL mátrix + --live (valódi _write_status + QMP) zöld!")

assert pathlib.Path("scripts/symbiont-update.sh").is_file(), "Hiányzó scripts/symbiont-update.sh!"
upd = pathlib.Path("scripts/symbiont-update.sh").read_text(encoding="utf-8")
assert "zfs snapshot" in upd and "pre-upd" in upd, "symbiont-update.sh: hiányzik a @pre-upd ZFS snapshot!"
assert re.search(r"\b615\b", upd) and re.search(r"\b620\b", upd), "symbiont-update.sh: kötelező a 615 ÉS 620 NVIDIA branch gate!"
print("OK symbiont-update.sh guard audit zöld!")
