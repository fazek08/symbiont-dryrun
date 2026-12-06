import configparser, os, pathlib, shutil, socket, subprocess, sys, tempfile, time, xml.etree.ElementTree as ET
import importlib.util

# 1. XML & Systemd unit ellenőrzés
for xf in ("guest/autounattend.xml", "configs/symbiont-archived.xml"):
    ET.parse(xf)
# 1b. KDE .desktop Service Menu + NUT upsmon-symbiont.conf inline ellenőrzés
dcp = configparser.ConfigParser(interpolation=None, strict=False)
dcp.read("configs/symbiont-restore.desktop", encoding="utf-8")
assert dcp.get("Desktop Entry", "Type") == "Service"
assert "application/x-symbiont-archived" in dcp.get("Desktop Entry", "MimeType")
act = dcp.get("Desktop Entry", "Actions").strip(";").split(";")[0]
exec_val = dcp.get(f"Desktop Action {act}", "Exec")
assert "/usr/local/bin/symbiont-restore-archive.sh" in exec_val
b_inner = exec_val.split("bash -c '", 1)[1].rsplit("' _ ", 1)[0]
subprocess.run(["bash", "-n"], input=b_inner, text=True, check=True)
with tempfile.TemporaryDirectory(prefix="symbiont-desktop-") as _dtmp:
    _dp = pathlib.Path(_dtmp)
    _dbin, _dlog = _dp / "bin", _dp / "calls.log"
    _dbin.mkdir()
    _stub_f = _dp / "My Project 2026.archived"; _stub_f.write_text("stub", encoding="utf-8")
    _kd = _dbin / "kdialog"
    _kd.write_text(f'#!/usr/bin/env bash\necho "kdialog $*" >> "{_dlog}"\n[[ "$*" == *--yesno* ]] && exit "${{KD_YESNO_RC:-0}}"\nexit 0\n', encoding="utf-8"); _kd.chmod(0o755)
    _rs = _dp / "fake_restore.sh"
    _rs.write_text(f'#!/usr/bin/env bash\necho "restore $1" >> "{_dlog}"\nexit "${{RESTORE_RC:-0}}"\n', encoding="utf-8"); _rs.chmod(0o755)
    _b_run = b_inner.replace("/usr/local/bin/symbiont-restore-archive.sh", str(_rs))
    _denv = {**os.environ, "PATH": f"{_dbin}:{os.environ['PATH']}"}
    # (a) Cancel -> nem hív restore-t
    _r_c = subprocess.run(["bash", "-c", _b_run, "_", str(_stub_f)], env={**_denv, "KD_YESNO_RC": "1"}, check=False)
    assert _r_c.returncode == 1, f".desktop Cancel rc={_r_c.returncode}"
    _dl1 = _dlog.read_text(encoding="utf-8")
    assert "kdialog --title Symbiont ZPAQ --yesno" in _dl1 and "restore " not in _dl1, f".desktop Cancel ág hibás:\n{_dl1}"
    # (b) OK + restore siker -> --passivepopup pontos szóközös projektnévvel
    _dlog.unlink()
    subprocess.run(["bash", "-c", _b_run, "_", str(_stub_f)], env={**_denv, "KD_YESNO_RC": "0", "RESTORE_RC": "0"}, check=True)
    _dl2 = _dlog.read_text(encoding="utf-8")
    assert f"restore {_stub_f}" in _dl2 and "kdialog --passivepopup Visszaállítva: My Project 2026 4" in _dl2, f".desktop OK ág hibás:\n{_dl2}"
    # (c) OK + restore hiba -> --error pontos projektnévvel
    _dlog.unlink()
    subprocess.run(["bash", "-c", _b_run, "_", str(_stub_f)], env={**_denv, "KD_YESNO_RC": "0", "RESTORE_RC": "1"}, check=True)
    _dl3 = _dlog.read_text(encoding="utf-8")
    assert f"restore {_stub_f}" in _dl3 and "kdialog --error Visszaállítási hiba: My Project 2026" in _dl3, f".desktop error ág hibás:\n{_dl3}"

ups_kv = {}
for raw in pathlib.Path("configs/upsmon-symbiont.conf").read_text(encoding="utf-8").splitlines():
    ln = raw.strip()
    if not ln or ln.startswith("#"):
        continue
    k, v = ln.split(None, 1)
    ups_kv[k] = v.strip()
assert ups_kv.get("SHUTDOWNCMD") == '"/usr/local/bin/symbiont-ups-shutdown.sh"', ups_kv
for num_k in ("FINALDELAY", "HOSTSYNC", "POLLFREQ", "POLLFREQALERT", "RBWARNTIME", "NOCOMMWARNTIME"):
    assert int(ups_kv[num_k]) > 0, f"Érvénytelen NUT paraméter: {num_k}"
print("OK: configs/symbiont-restore.desktop & configs/upsmon-symbiont.conf validálva!")
cfg_dir = pathlib.Path("configs")
services = {f.stem for f in cfg_dir.glob("*.service")}
_timer_files = list(cfg_dir.glob("*.timer"))
assert _timer_files, "Nem található egyetlen .timer unit sem a config könyvtárban!"
for tf in _timer_files:
    assert tf.stem in services, f"Hiányzó service a timerhez: {tf.name}"
for uf in list(cfg_dir.glob("*.service")) + list(cfg_dir.glob("*.timer")) + list(cfg_dir.glob("*.socket")):
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.read(uf, encoding="utf-8")
    assert "Unit" in cp, f"Hiányzó [Unit] szekció: {uf.name}"
    ih_txt = pathlib.Path("scripts/install-host.sh").read_text(encoding="utf-8") + "\n" + pathlib.Path("scripts/guesthouse-import.sh").read_text(encoding="utf-8")
    if uf.suffix == ".service" and "Service" in cp and "ExecStart" in cp["Service"]:
        for raw_cmd in cp["Service"]["ExecStart"].splitlines():
            tok = raw_cmd.strip().lstrip("-+@!").split()[0]
            if tok.startswith(("/usr/local/", "/opt/")):
                if tok.startswith("/usr/local/bin/"): assert pathlib.Path(tok).is_file() and not pathlib.Path(tok).is_symlink(), f"install-host.sh nem telepítette valódi fájlként a {uf.name} ExecStart binárisát: {tok}"
                else: bname = pathlib.Path(tok).name; assert tok in ih_txt or bname in ih_txt, f"Nem telepített ExecStart ({tok}) a {uf.name} unitban!"
print("OK XML + systemd unitok validálva")

# (Upstream Guesthouse szerződés-audit a guesthouse-upstream 6A lépésben fut)

# 3. Élő virtiofsd + QEMU vhost-user-fs-pci handshake (mind a 6 tag)
vfsd = shutil.which("virtiofsd") or "/usr/libexec/virtiofsd"
qspec = importlib.util.spec_from_file_location("qemu_launch", "scripts/qemu-launch.py")
ql = importlib.util.module_from_spec(qspec); qspec.loader.exec_module(ql)
with tempfile.TemporaryDirectory(prefix="symbiont-vfsd-") as tmp:
    tdir = pathlib.Path(tmp)
    fd_ram = os.memfd_create("gpupv-ram", 0)
    os.ftruncate(fd_ram, 256 * 1024 * 1024)
    os.dup2(fd_ram, 13); os.set_inheritable(13, True)
    if fd_ram != 13: os.close(fd_ram)
    procs, vfs_args = [], []
    try:
        ql.RUN_DIR, ql.VIRTIOFSD_BIN, ql.SYMB_UID, ql.SYMB_GID = tdir, vfsd, os.getuid(), os.getgid()
        import ast as _ast
        _ql_tree = _ast.parse(pathlib.Path("scripts/qemu-launch.py").read_text(encoding="utf-8"))
        _m_node = next(n for n in _ast.walk(_ql_tree) if isinstance(n, _ast.List) and len(n.elts) == 6 and "render_cache" in _ast.unparse(n) and "creative_projects" in _ast.unparse(n))
        _real_mounts = eval(compile(_ast.Expression(_m_node), "<ql>", "eval"), {"SYMB_UID": os.getuid(), "SYMB_GID": os.getgid()})
        live_mounts, vfs_procs = [], []
        for _core, sock_tag, fs_tag, _path, ex, _thr in _real_mounts:
            sdir = tdir / f"dir-{fs_tag}"; sdir.mkdir()
            sock = tdir / f"virtiofs-{sock_tag}.sock"
            p_vfs = ql.spawn_virtiofsd(0, sock_tag, str(sdir), ex, threads=2)
            procs.append(p_vfs); vfs_procs.append(p_vfs)
            for _ in range(40):
                if sock.exists(): break
                time.sleep(0.05)
            assert sock.exists() and p_vfs.poll() is None, f"spawn_virtiofsd fail ({fs_tag}, rc={p_vfs.poll()})"
            assert os.sched_getaffinity(p_vfs.pid) == {0}, f"spawn_virtiofsd CPU affinitás hiba ({fs_tag}): {os.sched_getaffinity(p_vfs.pid)}"
            live_mounts.append((_core, sock_tag, fs_tag, str(sdir), ex, 1024))
        ovmf_c = "/usr/share/OVMF/OVMF_CODE_4M.fd" if os.path.exists("/usr/share/OVMF/OVMF_CODE_4M.fd") else "/usr/share/OVMF/OVMF_CODE.fd"
        ovmf_v = tdir / "OVMF_VARS.fd"; ovmf_v.write_bytes(pathlib.Path("/usr/share/OVMF/OVMF_VARS_4M.fd" if os.path.exists("/usr/share/OVMF/OVMF_VARS_4M.fd") else "/usr/share/OVMF/OVMF_VARS.fd").read_bytes())
        raw_os, z2, z3 = tdir / "os.raw", tdir / "z2.raw", tdir / "z3.raw"
        for im in (raw_os, z2, z3): open(im, "wb").truncate(64 * 1024 * 1024)
        qmp = tdir / "qmp.sock"
        cmd = ql.build_qemu_cmd(ovmf_code=ovmf_c, ovmf_vars=ovmf_v, raw_disk=raw_os, mounts=live_mounts, gpupv_flags=[], run_dir=tdir, vm_dir=tdir, qemu_bin="qemu-system-x86_64", bios_dir="", accel="tcg", kernel_irqchip="off", cpu="max", smp="2,sockets=1,dies=1,cores=1,threads=2", mem="256M", aio="threads", zram2=str(z2), zram3=str(z3), audiodev="none,id=sound", include_vsock=False, extra_args=["-S", "-display", "none"])
        qp = subprocess.Popen(cmd, pass_fds=(13,), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        procs.append(qp)
        for _ in range(100):
            if qp.poll() is not None:
                sys.exit(f"QEMU + virtiofsd hiba:\n{qp.stdout.read()}")
            if qmp.exists(): break
            time.sleep(0.05)
        buf = bytearray()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5.0); s.connect(str(qmp))
            ql.qmp_recv(s, buf)
            assert "return" in ql.qmp_exec(s, buf, {"execute": "qmp_capabilities"})
            assert ql.qmp_exec(s, buf, {"execute": "query-status"})["return"]["status"] == "prelaunch"
            pci_devs = [d for b in ql.qmp_exec(s, buf, {"execute": "query-pci"})["return"] for d in b.get("devices", [])]
            virtio_cnt = sum(1 for d in pci_devs if d.get("id", {}).get("vendor") == 0x1af4)
            assert virtio_cnt >= 11, f"Elvárt >=11 VirtIO PCI eszköz (6x virtiofs + blk/balloon/net), kapott: {virtio_cnt}"
            assert len(vfs_procs) == 6 and all(p.poll() is None for p in vfs_procs), f"Valamelyik virtiofsd leállt QEMU handshake közben: {[p.poll() for p in vfs_procs]}"
            ql.qmp_exec(s, buf, {"execute": "quit"})
        qp.wait(timeout=5)
        print("OK Élő 6x virtiofsd + QEMU vhost-user-fs-pci handshake validálva!")
        _bad_vfs = ql.spawn_virtiofsd(0, "bad_missing", str(tdir / "does_not_exist"), [], threads=1)
        _bad_rc = _bad_vfs.wait(timeout=3)
        assert _bad_rc != 0 and not (tdir / "virtiofs-bad_missing.sock").exists(), f"spawn_virtiofsd nem hibázott hiányzó mappánál (rc={_bad_rc})!"

        # 3b. qemu-launch.py main() részleges-hiba teardown teszt (5. virtiofsd hiba -> 0 árva folyamat)
        with tempfile.TemporaryDirectory(prefix="symbiont-ql-teardown-") as _td_tmp:
            _td_root = pathlib.Path(_td_tmp)
            for _sd in ("run/run", "home/.local/share/guesthouse/setup", "nitro/vm_os", "nitro/render_cache", "nitro/creative_projects", "nitro/adobe_scratch", "nitro/win_apps", "nitro/win_appdata_static", "pool/creative_assets", "etc/symbiont", "edk2"):
                (_td_root / _sd).mkdir(parents=True, exist_ok=True)
            (_td_root / "home/.local/share/guesthouse/setup/setup.json").write_text('{"version":1}', encoding="utf-8")
            (_td_root / "nitro/vm_os/win11_ltsc.raw").write_bytes(b"RAW")
            (_td_root / "nitro/vm_os/OVMF_VARS.4m.fd").write_bytes(b"VARS")
            (_td_root / "edk2/OVMF_CODE.4m.fd").write_bytes(b"CODE")
            (_td_root / "edk2/OVMF_VARS.4m.fd").write_bytes(b"VARS")
            (_td_root / "etc/symbiont/gpupv-flags.json").write_text("[]", encoding="utf-8")
            _ql_src_td = pathlib.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
            for _old_p, _new_p in (
                ("/run/symbiont", str(_td_root / "run")),
                ("/nitro/", str(_td_root / "nitro") + "/"),
                ("/pool/", str(_td_root / "pool") + "/"),
                ("/etc/symbiont", str(_td_root / "etc/symbiont")),
                ("/usr/share/edk2/x64", str(_td_root / "edk2")),
            ):
                _ql_src_td = _ql_src_td.replace(_old_p, _new_p)
            _ql_td_file = _td_root / "qemu_launch_teardown.py"
            _ql_td_file.write_text(_ql_src_td, encoding="utf-8")
            import pwd as _pwd_td
            _orig_getpwuid = _pwd_td.getpwuid
            class _FakePwTd:
                pw_name = "symbiont"
                pw_uid = os.getuid()
                pw_gid = os.getgid()
                pw_dir = str(_td_root / "home")
            _pwd_td.getpwuid = lambda _u: _FakePwTd()
            try:
                _td_spec = importlib.util.spec_from_file_location("qemu_launch_td", str(_ql_td_file))
                _ql_td = importlib.util.module_from_spec(_td_spec)
                _td_spec.loader.exec_module(_ql_td)
                assert hasattr(_ql_td, "main"), "qemu-launch.py: hiányzik a main() belépési pont!"
                if True:
                    for _k, _v in list(vars(_ql_td).items()):
                        if isinstance(_v, pathlib.Path) and ".local/share/guesthouse" in str(_v):
                            setattr(_ql_td, _k, _td_root / "home/.local/share/guesthouse")
                    _td_procs = []
                    _vfs_calls = [0]
                    def _fake_gh(*_a, **_kw):
                        (_td_root / "run/run/vgpu.sock").write_text("", encoding="utf-8")
                        (_td_root / "run/run/global.sock").write_text("", encoding="utf-8")
                        _p = subprocess.Popen(["sleep", "60"])
                        _td_procs.append(("guesthouse", _p))
                        return _p
                    _ql_td.VIRTIOFSD_BIN = vfsd
                    _ql_td.SYMB_UID, _ql_td.SYMB_GID = os.getuid(), os.getgid()
                    _orig_spawn_td = _ql_td.spawn_virtiofsd
                    def _real_vfs_fail5(_core, _tag, _sdir, _ex, threads=4):
                        _vfs_calls[0] += 1
                        if _vfs_calls[0] == 5:
                            raise RuntimeError("CI_INJECTED_5TH_VIRTIOFSD_FAIL")
                        if _orig_euid is not None:
                            os.geteuid = _orig_euid
                        try:
                            _p = _orig_spawn_td(0, _tag, _sdir, _ex, threads=1)
                        finally:
                            os.geteuid = lambda: 0
                        _td_procs.append((f"virtiofsd-{_tag}", _p))
                        return _p
                    _ql_td.ensure_zram_disks = lambda: None
                    _ql_td.load_gpupv_flags = lambda: []
                    _ql_td.start_guesthouse_daemon = _fake_gh
                    _ql_td.spawn_virtiofsd = _real_vfs_fail5
                    _orig_euid = getattr(os, "geteuid", None)
                    _orig_chown_td = os.chown
                    _orig_aff_td = os.sched_setaffinity
                    os.geteuid = lambda: 0
                    os.chown = lambda *a, **k: None
                    os.sched_setaffinity = lambda *a, **k: None
                    _td_err = None
                    _td_rc = None
                    try:
                        _td_rc = _ql_td.main()
                    except (Exception, SystemExit) as _exc:
                        _td_err = _exc
                    finally:
                        if _orig_euid is not None:
                            os.geteuid = _orig_euid
                        os.chown = _orig_chown_td
                        os.sched_setaffinity = _orig_aff_td
                        for _nm, _p in _td_procs:
                            if _p.poll() is None:
                                try: _p.wait(timeout=2.0)
                                except subprocess.TimeoutExpired: pass
                        _leaked = [(_nm, _p.pid) for _nm, _p in _td_procs if _p.poll() is None]
                        for _, _p in _td_procs:
                            if _p.poll() is None:
                                _p.kill(); _p.wait()
                    assert _td_err is not None or (_td_rc not in (None, 0)), f"qemu-launch.py main() nem hibázott (rc={_td_rc})!"
                    assert _vfs_calls[0] == 5, f"qemu-launch.py main() nem jutott el az 5. virtiofsd hívásig (calls={_vfs_calls[0]}, rc={_td_rc}, err={_td_err!r})!"
                    assert not _leaked, f"qemu-launch.py main() részleges hiba után árva folyamatok maradtak: {_leaked}"
                    print(f"OK [3b] qemu-launch.py main() részleges-hiba teardown ({len(_td_procs)} előző folyamat tisztán leállítva, 0 árva) zöld!")
            finally:
                _pwd_td.getpwuid = _orig_getpwuid

        # 4. Valódi Linux micro-guest boot (KVM auto-detect / TCG): 6x virtiofsd + live QMP balloon + virtio-blk io_uring/fstrim + virtio-net + vhost-vsock
        _krel = os.uname().release
        _vmlinuz = pathlib.Path(f"/boot/vmlinuz-{_krel}")
        _mod_ok = False
        if _vmlinuz.is_file():
            _bi_path = pathlib.Path(f"/lib/modules/{_krel}/modules.builtin")
            _bi_txt = _bi_path.read_text(encoding="utf-8", errors="ignore") if _bi_path.is_file() else ""
            _dep = subprocess.run(["modprobe", "--show-depends", "-S", _krel, "virtiofs"], capture_output=True, text=True)
            _mod_ok = ("virtiofs" in _bi_txt) or (_dep.returncode == 0)
        if _vmlinuz.is_file() and _mod_ok and shutil.which("busybox"):
            import threading as _th13
            mg_dir = tdir / "microguest"; mg_dir.mkdir()
            kcopy = mg_dir / "vmlinuz"
            subprocess.run(["sudo", "cp", str(_vmlinuz), str(kcopy)], check=True)
            subprocess.run(["sudo", "chmod", "0644", str(kcopy)], check=True)
            iroo = mg_dir / "initroot"
            for _d in ("bin", "sbin", "proc", "sys", "dev", "mnt", "mnt/vda", "mods"):
                (iroo / _d).mkdir(parents=True, exist_ok=True)
            shutil.copy2(shutil.which("busybox"), iroo / "bin/busybox")
            (iroo / "bin/busybox").chmod(0o755)

            # Statikus AF_VSOCK VM->host kliens (CID 2:15055) ha vhost_vsock elérhető
            subprocess.run(["sudo", "modprobe", "vhost_vsock"], check=False, stderr=subprocess.DEVNULL)
            if os.path.exists("/dev/vhost-vsock"):
                subprocess.run(["sudo", "chmod", "0666", "/dev/vhost-vsock"], check=False)
            use_vsock = os.path.exists("/dev/vhost-vsock") and os.access("/dev/vhost-vsock", os.R_OK | os.W_OK)
            if use_vsock:
                vs_c = mg_dir / "vsock_probe.c"
                vs_c.write_text(
                    "#include <stdio.h>\n#include <stdlib.h>\n#include <stdint.h>\n#include <string.h>\n#include <unistd.h>\n"
                    "#include <sys/socket.h>\n#include <sys/time.h>\n#include <linux/vm_sockets.h>\n"
                    "int main(int argc, char** argv){\n"
                    "  unsigned int port = (argc > 1) ? (unsigned int)atoi(argv[1]) : 15055u;\n"
                    '  int fd=socket(AF_VSOCK,SOCK_STREAM,0); if(fd<0){perror("sock");return 1;}\n'
                    "  struct timeval tv; tv.tv_sec=6; tv.tv_usec=0; setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof(tv));\n"
                    "  struct sockaddr_vm a; memset(&a,0,sizeof(a)); a.svm_family=AF_VSOCK; a.svm_cid=2; a.svm_port=port;\n"
                    '  if(connect(fd,(struct sockaddr*)&a,sizeof(a))<0){perror("conn");return 2;}\n'
                    "  if(argc > 2){\n"
                    "    uint64_t val = strtoull(argv[2], NULL, 10);\n"
                    "    if(write(fd,&val,8)!=8) return 3;\n"
                    "    if(argc > 5){\n"
                    "      for(int i=0;i<200 && access(argv[3],F_OK)!=0;i++) usleep(50000);\n"
                    "      uint64_t val2 = strtoull(argv[4], NULL, 10);\n"
                    "      if(write(fd,&val2,8)!=8) return 5;\n"
                    "      for(int i=0;i<200 && access(argv[5],F_OK)!=0;i++) usleep(50000);\n"
                    "      close(fd); return 0;\n"
                    "    }\n"
                    "    char b[8]; ssize_t _r=read(fd,b,sizeof(b)); (void)_r; close(fd); return 0;\n"
                    "  }\n"
                    '  const char* m="SYMBIONT_VHOST_VSOCK_OK\\n"; if(write(fd,m,strlen(m))<0)return 3;\n'
                    '  char buf[32]={0}; ssize_t n=read(fd,buf,sizeof(buf)-1);\n'
                    '  close(fd); return (n>0 && strstr(buf,"PONG"))?0:4;\n}\n',
                    encoding="utf-8",
                )
                r_cc = subprocess.run(["gcc", "-static", "-O2", str(vs_c), "-o", str(iroo / "bin/vsock_probe")], capture_output=True, text=True)
                assert r_cc.returncode == 0, f"vsock_probe.c fordítási hiba:\n{r_cc.stderr}"

            fl_c = mg_dir / "flock_probe.c"
            fl_c.write_text(
                "#include <fcntl.h>\n#include <sys/file.h>\n#include <errno.h>\n#include <stdio.h>\n"
                "int main(int argc, char** argv){\n"
                "  if(argc<2) return 2;\n"
                "  int f1=open(argv[1], O_RDWR|O_CREAT, 0644); if(f1<0){perror(\"open1\"); return 3;}\n"
                "  if(flock(f1, LOCK_EX|LOCK_NB)<0){perror(\"lock1\"); return 4;}\n"
                "  int f2=open(argv[1], O_RDWR); if(f2<0){perror(\"open2\"); return 5;}\n"
                "  if(flock(f2, LOCK_EX|LOCK_NB)<0 && (errno==EWOULDBLOCK || errno==EAGAIN)) return 0;\n"
                "  return 1;\n}\n",
                encoding="utf-8",
            )
            r_fl = subprocess.run(["gcc", "-static", "-O2", str(fl_c), "-o", str(iroo / "bin/flock_probe")], capture_output=True, text=True)
            assert r_fl.returncode == 0, f"flock_probe.c fordítási hiba:\n{r_fl.stderr}"

            if os.path.exists("/dev/kvm"):
                subprocess.run(["sudo", "chmod", "0666", "/dev/kvm"], check=False)
            use_kvm = os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)
            mg_accel, mg_cpu = ("kvm", "host") if use_kvm else ("tcg", "max")
            print(f"Info [micro-guest] accel={mg_accel}, vhost_vsock={use_vsock}")
            if os.environ.get("GITHUB_ACTIONS") == "true":
                assert use_kvm, "GitHub CI runneren a /dev/kvm kötelező (nincs csendes TCG fallback)!"
            if use_kvm:
                assert use_vsock, "KVM runneren a /dev/vhost-vsock kötelező (nincs csendes fallback)!"

            _insmod_lines = []
            for _mname in ("virtio_pci", "virtio_blk", "virtio_net", "virtio_balloon", "fuse", "virtiofs", "ext4", "vmw_vsock_virtio_transport"):
                _dr = subprocess.run(["modprobe", "--show-depends", "-S", _krel, _mname], capture_output=True, text=True)
                for _ln in _dr.stdout.splitlines():
                    if _ln.startswith("insmod "):
                        _mp = pathlib.Path(_ln.split()[1])
                        _dst_ko = iroo / "mods" / (_mp.stem if _mp.suffix in (".zst", ".gz", ".xz") else _mp.name)
                        if not _dst_ko.exists():
                            if _mp.suffix == ".zst":
                                with open(_dst_ko, "wb") as _ko_f: subprocess.run(["zstd", "-dc", str(_mp)], stdout=_ko_f, check=True)
                            elif _mp.suffix == ".gz":
                                with open(_dst_ko, "wb") as _ko_f: subprocess.run(["gzip", "-dc", str(_mp)], stdout=_ko_f, check=True)
                            elif _mp.suffix == ".xz":
                                with open(_dst_ko, "wb") as _ko_f: subprocess.run(["xz", "-dc", str(_mp)], stdout=_ko_f, check=True)
                            else:
                                shutil.copy2(_mp, _dst_ko)
                        _cmd_ins = f"/bin/busybox insmod /mods/{_dst_ko.name} 2>/dev/null || true"
                        if _cmd_ins not in _insmod_lines:
                            _insmod_lines.append(_cmd_ins)

            _tags = [x[2] for x in _real_mounts]
            _init_sh = [
                "#!/bin/busybox sh",
                "set -e",
                "/bin/busybox mount -t proc proc /proc",
                "/bin/busybox mount -t sysfs sysfs /sys",
                "/bin/busybox mount -t devtmpfs devtmpfs /dev 2>/dev/null || true",
                *_insmod_lines,
                "for t in " + " ".join(_tags) + "; do",
                "  /bin/busybox mkdir -p /mnt/$t",
                "  /bin/busybox mount -t virtiofs $t /mnt/$t",
                '  if [ "$t" = "creative_projects" ]; then CVAL=$(/bin/busybox cat /mnt/$t/casecheck.psd); [ "$CVAL" = "HOST_CASE_OK" ] || { echo "CASE_FAIL:$CVAL"; /bin/busybox poweroff -f; }; NFD_V=$(/bin/busybox cat /mnt/$t/Mile\u0301na.psd); [ "$NFD_V" = "HOST_NORM_OK" ] || { echo "NORM_FAIL:$NFD_V"; /bin/busybox poweroff -f; }; /bin/flock_probe /mnt/$t/flock_probe.txt || { echo "FLOCK_FAIL:$?"; /bin/busybox poweroff -f; }; SVAL=$(/bin/busybox cat /mnt/$t/sub/sub_host.txt); [ "$SVAL" = "HOST_SUBMOUNT_OK" ] || { echo "SUBMOUNT_READ_FAIL:$SVAL"; /bin/busybox poweroff -f; }; D1=$(/bin/busybox stat -c %d /mnt/$t/host_probe.txt); D2=$(/bin/busybox stat -c %d /mnt/$t/sub/sub_host.txt); [ "$D1" != "$D2" ] || { echo "SUBMOUNT_DEV_COLLISION:$D1=$D2"; /bin/busybox poweroff -f; }; echo "GUEST_SUBMOUNT_OK" > /mnt/$t/sub/sub_guest.txt; echo SYMBIONT_MG_SUBMOUNT_OK; echo SYMBIONT_MG_NORM_FLOCK_OK; fi',
                "  VAL=$(/bin/busybox cat /mnt/$t/host_probe.txt)",
                '  [ "$VAL" = "HOST_$t" ] || { echo "MISMATCH_$t:$VAL"; /bin/busybox poweroff -f; }',
                '  echo "GUEST_$t" > /mnt/$t/guest_write.txt',
                "done",
                "/bin/busybox mount -t ext4 /dev/vda /mnt/vda",
                "/bin/busybox rm -f /mnt/vda/trim_payload.bin",
                "/bin/busybox sync",
                "/bin/busybox fstrim /mnt/vda",
                "/bin/busybox umount /mnt/vda",
                "echo SYMBIONT_MG_FSTRIM_OK",
                "/bin/busybox ip link set lo up",
                "/bin/busybox ip link set eth0 up",
                "/bin/busybox ip addr add 10.0.2.15/24 dev eth0",
                "/bin/busybox ping -c 1 -W 3 10.0.2.2 >/dev/null",
                "echo SYMBIONT_MG_NET_OK",
                *(["/bin/vsock_probe && echo SYMBIONT_MG_VSOCK_OK"] if use_vsock else []),
                "echo SYMBIONT_MG_READY",
                "i=0; while [ ! -f /mnt/render_cache/host_shrink_done ] && [ $i -lt 300 ]; do /bin/busybox sleep 0.1; i=$((i+1)); done",
                "[ -f /mnt/render_cache/host_shrink_done ] || { echo SHRINK_SYNC_TIMEOUT; /bin/busybox poweroff -f; }",
                *(["/bin/vsock_probe 15053 100663296 /mnt/render_cache/host_expand_done 369098752 /mnt/render_cache/host_balloon_done && echo SYMBIONT_MG_DAEMON_MEM_SENT"] if use_vsock else []),
                "i=0; while [ ! -f /mnt/render_cache/host_balloon_done ] && [ $i -lt 300 ]; do /bin/busybox sleep 0.1; i=$((i+1)); done",
                "[ -f /mnt/render_cache/host_balloon_done ] || { echo BALLOON_SYNC_TIMEOUT; /bin/busybox poweroff -f; }",
                "i=0; while [ ! -f /mnt/render_cache/host_s4_trigger ] && [ $i -lt 300 ]; do /bin/busybox sleep 0.1; i=$((i+1)); done",
                "[ -f /mnt/render_cache/host_s4_trigger ] || { echo S4_SYNC_TIMEOUT; /bin/busybox poweroff -f; }",
                "echo SYMBIONT_MICROGUEST_6X_VIRTIOFS_OK",
                "/bin/busybox poweroff -f",
            ]
            _init_f = iroo / "init"
            _init_f.write_text("\n".join(_init_sh) + "\n", encoding="utf-8")
            _init_f.chmod(0o755)
            initrd_gz = mg_dir / "initrd.cpio.gz"
            _cpio = subprocess.run("find . | cpio -H newc -o --quiet | gzip -1", shell=True, cwd=str(iroo), capture_output=True, check=True)
            initrd_gz.write_bytes(_cpio.stdout)

            # VirtIO-BLK tesztlemez (ext4 + 8 MiB random fájl a discard=unmap/fstrim méréshez)
            mg_vda = mg_dir / "mg_vda.raw"
            with open(mg_vda, "wb") as _f:
                _f.truncate(64 * 1024 * 1024)
            subprocess.run(["mkfs.ext4", "-q", "-F", str(mg_vda)], check=True)
            _vda_mnt = mg_dir / "vda_seed"; _vda_mnt.mkdir()
            subprocess.run(["sudo", "mount", "-o", "loop", str(mg_vda), str(_vda_mnt)], check=True)
            try:
                subprocess.run(["sudo", "dd", "if=/dev/urandom", f"of={_vda_mnt}/trim_payload.bin", "bs=1M", "count=8", "status=none"], check=True)
                subprocess.run(["sync"], check=True)
            finally:
                subprocess.run(["sudo", "umount", str(_vda_mnt)], check=True)
            vda_blocks_before = mg_vda.stat().st_blocks

            mg_cache, mg_aio = "none", "io_uring"
            try:
                _od_fd = os.open(str(mg_vda), os.O_RDONLY | os.O_DIRECT)
                os.close(_od_fd)
            except OSError as _e_od:
                raise AssertionError(f"O_DIRECT (cache=none, aio=io_uring) nem támogatott ({mg_vda}): {_e_od}")

            mg_procs, mg_vfs_args, _mg_lo = [], [], None
            mg_fd_ram = os.memfd_create("gpupv-mg-ram", 0)
            os.ftruncate(mg_fd_ram, 512 * 1024 * 1024)
            os.set_inheritable(mg_fd_ram, True)
            vs_srv, vs_rx = None, []
            if use_vsock:
                vs_srv = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
                vs_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                vs_srv.bind((socket.VMADDR_CID_ANY, 15055)); vs_srv.listen(2); vs_srv.settimeout(30.0)
                def _vs_worker():
                    try:
                        c, _ = vs_srv.accept(); c.settimeout(5.0)
                        with c:
                            vs_rx.append(c.recv(128).decode(errors="ignore").strip())
                            c.sendall(b"PONG\n")
                    except OSError:
                        pass
                _th13.Thread(target=_vs_worker, daemon=True).start()

            try:
                _mg_zimg = mg_dir / "mgzfs.img"
                _mg_zimg.write_bytes(b""); os.truncate(_mg_zimg, 128 * 1024 * 1024)
                _mg_lo = subprocess.check_output(["sudo", "losetup", "--find", "--show", str(_mg_zimg)], text=True).strip()
                _mg_cp = mg_dir / "share-creative_projects"; _mg_cp.mkdir()
                subprocess.run(["sudo", "zpool", "create", "-f", "-o", "ashift=12", "-m", "none", "mgzfs", _mg_lo], check=True)
                subprocess.run(["sudo", "zfs", "create", "-o", "casesensitivity=insensitive", "-o", "normalization=formD", "-o", f"mountpoint={_mg_cp}", "mgzfs/cp"], check=True)
                subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", str(_mg_cp)], check=True)
                (_mg_cp / "CaseCheck.PSD").write_text("HOST_CASE_OK\n", encoding="utf-8")
                (_mg_cp / "Mil\u00e9na.psd").write_text("HOST_NORM_OK\n", encoding="utf-8")
                _mg_cp_sub = _mg_cp / "sub"; _mg_cp_sub.mkdir()
                subprocess.run(["sudo", "zfs", "create", "-o", f"mountpoint={_mg_cp_sub}", "mgzfs/cp/sub"], check=True)
                subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", str(_mg_cp_sub)], check=True)
                (_mg_cp_sub / "sub_host.txt").write_text("HOST_SUBMOUNT_OK\n", encoding="utf-8")
                (_mg_cp / "flock_probe.txt").write_text("LOCK_PROBE\n", encoding="utf-8")
                for _core, sock_tag, fs_tag, _path, ex, _thr in _real_mounts:
                    sdir = mg_dir / f"share-{fs_tag}"; sdir.mkdir(exist_ok=True)
                    (sdir / "host_probe.txt").write_text(f"HOST_{fs_tag}\n", encoding="utf-8")
                    sock = mg_dir / f"virtiofs-{sock_tag}.sock"
                    ql.RUN_DIR = mg_dir
                    pv = ql.spawn_virtiofsd(0, sock_tag, str(sdir), ex, threads=2)
                    mg_procs.append(pv)
                    for _ in range(40):
                        if sock.exists(): break
                        time.sleep(0.05)
                    assert sock.exists() and pv.poll() is None, f"micro-guest virtiofsd fail: {fs_tag}"
                    mg_vfs_args.extend(["-chardev", f"socket,id=mg-{sock_tag},path={sock}", "-device", f"vhost-user-fs-pci,chardev=mg-{sock_tag},tag={fs_tag},queue-size=1024"])

                mg_qmp = mg_dir / "mg-qmp.sock"
                mg_qmp_obs = mg_dir / "mg-qmp-obs.sock"
                mg_cmd = [
                    "qemu-system-x86_64",
                    "-machine", f"q35,accel={mg_accel},memory-backend=ram0",
                    "-cpu", mg_cpu, "-smp", "2", "-m", "512M",
                    "-object", f"memory-backend-file,id=ram0,mem-path=/proc/self/fd/{mg_fd_ram},size=512M,share=on",
                    "-object", "iothread,id=iothread-nvme",
                    "-drive", f"file={mg_vda},format=raw,if=none,id=d0,cache={mg_cache},aio={mg_aio},discard=unmap",
                    "-device", "virtio-blk-pci,drive=d0,iothread=iothread-nvme",
                    "-device", "virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on",
                    "-netdev", "user,id=net0", "-device", "virtio-net-pci,netdev=net0",
                    *(["-device", "vhost-vsock-pci,id=vsock0,guest-cid=3"] if use_vsock else []),
                    "-qmp", f"unix:{mg_qmp},server=on,wait=off",
                    "-qmp", f"unix:{mg_qmp_obs},server=on,wait=off",
                    "-kernel", str(kcopy), "-initrd", str(initrd_gz),
                    "-append", "console=ttyS0 panic=1 quiet rdinit=/init",
                    "-serial", "stdio", "-display", "none", "-no-reboot", "-no-shutdown", *mg_vfs_args,
                ]
                mg_p = subprocess.Popen(mg_cmd, pass_fds=(mg_fd_ram,), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                mg_out_lines = []
                ready_ev = _th13.Event()
                def _read_mg():
                    for ln in mg_p.stdout:
                        mg_out_lines.append(ln)
                        if "SYMBIONT_MG_READY" in ln:
                            ready_ev.set()
                rt_mg = _th13.Thread(target=_read_mg, daemon=True); rt_mg.start()
                try:
                    assert ready_ev.wait(timeout=75.0), f"Micro-guest nem érte el a READY állapotot:\n{''.join(mg_out_lines[-60:])}"
                    import asyncio as _aio_mg
                    _prev_mg_rd = os.environ.get("SYMBIONT_RUN_DIR")
                    os.environ["SYMBIONT_RUN_DIR"] = str(mg_dir)
                    _dspec_mg = importlib.util.spec_from_file_location("symbiont_host_daemon_mg", "daemon/symbiont-host-daemon.py")
                    _dmod_mg = importlib.util.module_from_spec(_dspec_mg); _dspec_mg.loader.exec_module(_dmod_mg)
                    _dmod_mg.QMP_SOCK = mg_qmp
                    _dmod_mg.VSOCK_PORT_MEM = 15053
                    _dmod_mg.BASE_RAM_BYTES = 320 * 1024 * 1024
                    _dmod_mg.MAX_RAM_BYTES = 512 * 1024 * 1024
                    _dmod_mg.STEP_BYTES = 32 * 1024 * 1024
                    _dmod_mg.LOW_FREE_TRIGGER = 160 * 1024 * 1024
                    _dmod_mg.TARGET_CUSHION = 224 * 1024 * 1024
                    _dmod_mg.SHRINK_TRIGGER = 288 * 1024 * 1024
                    _dmod_mg.SHRINK_HYSTERESIS_SEC = 0.3
                    _dmod_mg.EXPAND_COOLDOWN_SEC = 0.05

                    _mbuf = bytearray()
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _qs:
                        _qs.settimeout(5.0); _qs.connect(str(mg_qmp_obs))
                        ql.qmp_recv(_qs, _mbuf)
                        assert "return" in ql.qmp_exec(_qs, _mbuf, {"execute": "qmp_capabilities"})
                        b0 = ql.qmp_exec(_qs, _mbuf, {"execute": "query-balloon"})["return"]["actual"]

                        async def _run_live_daemon_mg():
                            dm = _dmod_mg.SymbiontHostDaemon()
                            dm.set_ring0_c6_disable = lambda _: None
                            dm.set_compute_slices_cpus = lambda _: None
                            assert await dm.connect_qmp() is True, "SYMBIONT_DAEMON_LIVE_MICROGUEST: daemon.connect_qmp() sikertelen!"
                            dm.target_ram_bytes = 512 * 1024 * 1024
                            await dm.set_balloon_bytes(320 * 1024 * 1024, wait_ack=False)
                            b_low = b0
                            for _ in range(80):
                                b_low = ql.qmp_exec(_qs, _mbuf, {"execute": "query-balloon"})["return"]["actual"]
                                if b_low <= 368 * 1024 * 1024:
                                    break
                                await _aio_mg.sleep(0.1)
                            assert b_low <= 368 * 1024 * 1024, f"Élő guest virtio-balloon nem zsugorodott (b0={b0}, b_low={b_low})"

                            vs_task = _aio_mg.create_task(dm.start_vsock_mem_server()) if use_vsock else None
                            sc_task = _aio_mg.create_task(dm.scaler_loop())
                            try:
                                await _aio_mg.sleep(0.1)
                                (mg_dir / "share-render_cache" / "host_shrink_done").write_text("OK\n", encoding="utf-8")
                                if not use_vsock:
                                    dm.mem_connected = True
                                    dm.guest_free_bytes = 96 * 1024 * 1024
                                    dm.mem_event.set()
                                b_hi = b_low
                                for _ in range(100):
                                    b_hi = ql.qmp_exec(_qs, _mbuf, {"execute": "query-balloon"})["return"]["actual"]
                                    if dm.target_ram_bytes >= 448 * 1024 * 1024 and b_hi >= 432 * 1024 * 1024:
                                        break
                                    await _aio_mg.sleep(0.1)
                                assert dm.target_ram_bytes >= 448 * 1024 * 1024 and b_hi >= 432 * 1024 * 1024, (
                                    f"SYMBIONT_DAEMON_LIVE_MICROGUEST: 64Hz scaler_loop nem növelte vissza a live guest RAM-ot "
                                    f"(guest_free={dm.guest_free_bytes}, target={dm.target_ram_bytes}, b_hi={b_hi})"
                                )
                                target_hi = dm.target_ram_bytes
                                await _aio_mg.sleep(0.35)
                                (mg_dir / "share-render_cache" / "host_expand_done").write_text("OK\n", encoding="utf-8")
                                if not use_vsock:
                                    dm.guest_free_bytes = 352 * 1024 * 1024
                                    dm.mem_event.set()
                                b_shrunk = b_hi
                                for _ in range(100):
                                    b_shrunk = ql.qmp_exec(_qs, _mbuf, {"execute": "query-balloon"})["return"]["actual"]
                                    if dm.target_ram_bytes <= target_hi - 32 * 1024 * 1024 and b_shrunk <= b_hi - 16 * 1024 * 1024:
                                        break
                                    await _aio_mg.sleep(0.1)
                                assert dm.target_ram_bytes <= target_hi - 32 * 1024 * 1024 and b_shrunk <= b_hi - 16 * 1024 * 1024, (
                                    f"SYMBIONT_DAEMON_LIVE_MICROGUEST: 64Hz scaler_loop nem zsugorította vissza a live guest RAM-ot "
                                    f"(guest_free={dm.guest_free_bytes}, target={dm.target_ram_bytes}/{target_hi}, b_shrunk={b_shrunk}/{b_hi})"
                                )
                                (mg_dir / "share-render_cache" / "host_balloon_done").write_text("OK\n", encoding="utf-8")
                                print(f"OK [micro-guest] SYMBIONT_DAEMON_LIVE_MICROGUEST (daemon 64Hz expand+shrink + vhost-vsock={use_vsock}): {b0//1048576}M -> {b_low//1048576}M -> {b_hi//1048576}M -> {b_shrunk//1048576}M")
                            finally:
                                for _tk in (sc_task, vs_task):
                                    if _tk:
                                        _tk.cancel()
                                        try: await _tk
                                        except (_aio_mg.CancelledError, OSError): pass
                                if getattr(dm, "qmp_writer", None):
                                    dm.qmp_writer.close()

                        try:
                            _aio_mg.run(_aio_mg.wait_for(_run_live_daemon_mg(), timeout=30.0))
                        finally:
                            if _prev_mg_rd is None: os.environ.pop("SYMBIONT_RUN_DIR", None)
                            else: os.environ["SYMBIONT_RUN_DIR"] = _prev_mg_rd
                        (mg_dir / "share-render_cache" / "host_balloon_done").write_text("OK\n", encoding="utf-8")
                        # Valódi ql.run_lifecycle_loop() a valódi futó QEMU micro-guesten (-no-shutdown + valós QMP SHUTDOWN + quit!)
                        import signal as _sig_mg
                        _mg_sync_log = mg_dir / "mg_sync.log"
                        _mg_sync_sh = mg_dir / "mg_sync.sh"
                        _mg_sync_sh.write_text(f'#!/usr/bin/env bash\necho SYNCED >> "{_mg_sync_log}"\n', encoding="utf-8")
                        _mg_sync_sh.chmod(0o755)
                        _mg_ctrl_lines, _mg_s4_states = [], []
                        _mg_ctrl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        _mg_ctrl_srv.bind(str(mg_dir / "guest-ctrl.sock")); _mg_ctrl_srv.listen(4); _mg_ctrl_srv.settimeout(10.0)
                        def _mg_ctrl_worker():
                            try:
                                while len(_mg_ctrl_lines) < 2:
                                    try: _cc, _ = _mg_ctrl_srv.accept()
                                    except socket.timeout: break
                                    except OSError: break
                                    with _cc:
                                        _ln = _cc.recv(256).decode(errors="ignore").strip()
                                        _mg_ctrl_lines.append(_ln)
                                        if _ln == "HIBERNATE_NOW":
                                            (mg_dir / "share-render_cache" / "host_s4_trigger").write_text("OK\n", encoding="utf-8")
                            finally:
                                try: _mg_ctrl_srv.close()
                                except OSError: pass
                        _mg_cthr = _th13.Thread(target=_mg_ctrl_worker, daemon=True); _mg_cthr.start()
                        _mg_stop = {"v": False}
                        _mg_prev_sig = _sig_mg.getsignal(_sig_mg.SIGTERM)
                        _sig_mg.signal(_sig_mg.SIGTERM, lambda *_: _mg_stop.__setitem__("v", True))
                        _th13.Timer(0.15, lambda: os.kill(os.getpid(), _sig_mg.SIGTERM)).start()
                        try:
                            _mg_lc_rc = ql.run_lifecycle_loop(
                                mg_p, _qs, _mbuf, lambda: _mg_stop["v"],
                                run_dir=mg_dir, s4_timeout=20.0, sync_script=str(_mg_sync_sh),
                                on_save_s4=lambda: _mg_s4_states.append("save"),
                                on_clear_s4=lambda: _mg_s4_states.append("clear"),
                            )
                        finally:
                            _sig_mg.signal(_sig_mg.SIGTERM, _mg_prev_sig)
                            (mg_dir / "share-render_cache" / "host_s4_trigger").write_text("OK\n", encoding="utf-8")
                            try: _mg_ctrl_srv.close()
                            except OSError: pass
                            _mg_cthr.join(timeout=3.0)
                        assert _mg_lc_rc == 0 and mg_p.poll() == 0, f"Valódi QEMU run_lifecycle_loop hiba: lc_rc={_mg_lc_rc}, qemu_rc={mg_p.poll()}"
                        assert _mg_ctrl_lines == ["PREPARE_S4", "HIBERNATE_NOW"], f"Valódi QEMU S4 guest-ctrl sorrend hiba: {_mg_ctrl_lines}"
                        assert _mg_s4_states == ["save"], f"Valódi QEMU -no-shutdown nem adott időben SHUTDOWN QMP eventet: {_mg_s4_states}"
                        assert _mg_sync_log.read_text(encoding="utf-8").strip() == "SYNCED", "Valódi QEMU lifecycle nem hívta a ZFS syncet!"
                        print("OK [micro-guest.lifecycle] Valódi QEMU (-no-shutdown) + ql.run_lifecycle_loop() (SIGTERM -> PREPARE_S4 -> HIBERNATE_NOW -> valós QMP SHUTDOWN -> save + sync + quit) zöld!")
                    rt_mg.join(timeout=5)
                finally:
                    (mg_dir / "share-render_cache" / "host_balloon_done").write_text("OK\n", encoding="utf-8")
                    (mg_dir / "share-render_cache" / "host_s4_trigger").write_text("OK\n", encoding="utf-8")
                    if mg_p.poll() is None:
                        mg_p.kill(); mg_p.wait()
                mg_out = "".join(mg_out_lines)
                for marker in ("SYMBIONT_MG_SUBMOUNT_OK", "SYMBIONT_MG_NORM_FLOCK_OK", "SYMBIONT_MG_FSTRIM_OK", "SYMBIONT_MG_NET_OK", "SYMBIONT_MICROGUEST_6X_VIRTIOFS_OK"):
                    assert marker in mg_out, f"Micro-guest hiányzó marker ({marker}):\n{mg_out[-2500:]}"
                if use_vsock:
                    assert "SYMBIONT_MG_VSOCK_OK" in mg_out and "SYMBIONT_VHOST_VSOCK_OK" in vs_rx, f"vhost-vsock-pci próba hiba: rx={vs_rx}\n{mg_out[-1500:]}"
                vda_blocks_after = mg_vda.stat().st_blocks
                assert vda_blocks_after < vda_blocks_before - 4096, f"virtio-blk discard=unmap/fstrim nem szabadított fel blokkot: {vda_blocks_before} -> {vda_blocks_after}"
                for _core, sock_tag, fs_tag, _path, ex, _thr in _real_mounts:
                    gw = mg_dir / f"share-{fs_tag}" / "guest_write.txt"
                    assert gw.is_file() and gw.read_text(encoding="utf-8").strip() == f"GUEST_{fs_tag}", f"Micro-guest írás hiányzik: {fs_tag}"
                    st_gw = gw.stat()
                    assert st_gw.st_uid == os.getuid() and st_gw.st_gid == os.getgid(), f"UID/GID mapping eltérés ({fs_tag}): {st_gw.st_uid}:{st_gw.st_gid}"
                _sgw = _mg_cp / "sub" / "sub_guest.txt"
                assert _sgw.is_file() and _sgw.read_text(encoding="utf-8").strip() == "GUEST_SUBMOUNT_OK", f"Submount guest írás hiányzik: {_sgw}"
                _st_sgw = _sgw.stat()
                assert _st_sgw.st_uid == os.getuid() and _st_sgw.st_gid == os.getgid(), f"Submount UID/GID eltérés: {_st_sgw.st_uid}:{_st_sgw.st_gid}"
                print(f"OK Valódi Linux micro-guest ({mg_accel}, aio={mg_aio}, fstrim {vda_blocks_before}->{vda_blocks_after} blk, 6x virtiofsd + ZFS submount + net + balloon + vsock={use_vsock}) zöld!")
            finally:
                ql.RUN_DIR = tdir
                try: os.close(mg_fd_ram)
                except OSError: pass
                if vs_srv:
                    try: vs_srv.close()
                    except OSError: pass
                for pr in mg_procs:
                    if pr.poll() is None: pr.kill(); pr.wait()
                if "_mg_lock_fh" in locals():
                    try: _mg_lock_fh.close()
                    except OSError: pass
                subprocess.run(["sudo", "zpool", "destroy", "-f", "mgzfs"], check=False)
                if _mg_lo: subprocess.run(["sudo", "losetup", "-d", _mg_lo], check=False)
        else:
            raise AssertionError(f"QEMU micro-guest nem indítható (vmlinuz={_vmlinuz.is_file()}, virtiofs_mod={_mod_ok})")
    finally:
        for pr in procs:
            if pr.poll() is None: pr.kill(); pr.wait()
        try: os.close(13)
        except OSError: pass
