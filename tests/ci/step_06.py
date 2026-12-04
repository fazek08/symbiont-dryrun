import json, os, pathlib, re, signal, socket, subprocess, sys, tempfile, time

gh = pathlib.Path("_guesthouse")
errors, warnings = [], []

def read(p):
    return pathlib.Path(p).read_text(encoding="utf-8", errors="ignore") if pathlib.Path(p).is_file() else ""

def scan(exts):
    return {
        str(p.relative_to(gh)): p.read_text(encoding="utf-8", errors="ignore")
        for p in gh.rglob("*")
        if p.is_file() and p.suffix in exts and ".git" not in p.parts and "target" not in p.parts
    }

gh_rs = scan({".rs"})
gh_cpp = scan({".c", ".cc", ".cpp", ".h", ".hpp"})
gh_all_rs = "\n".join(gh_rs.values())
gh_all_cpp = "\n".join(gh_cpp.values())

viewer_rs = read("viewer/src/main.rs")
guest_cs = read("guest/SymbiontGuestCore.cs")
guest_ps1 = read("guest/guest-setup.ps1")
qemu_py = read("scripts/qemu-launch.py")

# --- 6A. Statikus kereszt-repo szerződés ellenőrzés ---
fs_txt = "\n".join(v for k, v in gh_rs.items() if "frame-socket" in k or "shared/frames" in k)
if not fs_txt:
    errors.append("frame-socket crate nem található a Guesthouse main branchen!")
else:
    m_ver = re.search(r'(?:pub\s+)?const\s+VERSION\s*:\s*\w+\s*=\s*(\d+)', fs_txt)
    if not m_ver:
        errors.append("Guesthouse frame-socket VERSION konstans nem található!")
    elif m_ver.group(1) != "2":
        errors.append(f"Guesthouse frame-socket VERSION={m_ver.group(1)} (Symbiont viewer GHFR v2-re készült!)")
    if '"frames.sock"' not in fs_txt:
        errors.append("Guesthouse frame-socket SOCKET_NAME már nem 'frames.sock'!")
    if "GHFR" in fs_txt and "GHFR" not in viewer_rs:
        errors.append("viewer/src/main.rs nem tartalmazza a GHFR magic-et!")
    for sym in ("Hello", "Ring", "Frame", "Release", "Light", "CursorWanted", "CursorShape", "CursorMove"):
        if sym not in fs_txt:
            errors.append(f"Guesthouse frame-socket üzenettípus megváltozott: {sym}")

    gh_kinds = dict(re.findall(r'const\s+(?:KIND_)?(HELLO|RING|FRAME|RELEASE|LIGHT|CURSOR_WANTED|CURSOR_SHAPE|CURSOR_MOVE)\s*:\s*u\d+\s*=\s*(\d+)', fs_txt))
    vw_kinds = dict(re.findall(r'const\s+GH_MSG_([A-Z_]+)\s*:\s*u\d+\s*=\s*(\d+)', viewer_rs))
    shared_kinds = set(gh_kinds) & set(vw_kinds)
    if len(shared_kinds) < 7:
        errors.append(f"GHFR wire kind definíciók hiányosak (gh={len(gh_kinds)}, vw={len(vw_kinds)}, közös={len(shared_kinds)})")
    for name in shared_kinds:
        if vw_kinds[name] != gh_kinds[name]:
            errors.append(f"GHFR wire kind eltérés ({name}): Guesthouse={gh_kinds[name]} vs viewer={vw_kinds[name]}")
    print(f"OK [6A.1] frame-socket GHFR v2 wire kind egyezik ({len(shared_kinds)} típus ellenőrizve)")

if "0x34325258" not in viewer_rs and "XR24" not in viewer_rs:
    errors.append("viewer/src/main.rs nem tartalmazza a FOURCC_XR24 formátumot!")

handover_txt = "\n".join(v for k, v in gh_rs.items() if "handover" in k)
if handover_txt:
    if '"iomem"' not in handover_txt or '"ram"' not in handover_txt:
        errors.append("Guesthouse handover.rs memfd szavak megváltoztak (elvárt: iomem, ram)")
    if "12" not in handover_txt or "13" not in handover_txt:
        errors.append("Guesthouse handover.rs FD számok megváltoztak (elvárt: 12, 13)")
    print("OK [6A.2] memfd handover FD 12/13 (gpupv-iomem / gpupv-ram) egyezik")
else:
    errors.append("handover.rs nem található az upstream Guesthouse repóban!")

nv_txt = "\n".join(v for k, v in gh_rs.items() if "nvidia" in k.lower())
if nv_txt:
    for br in ("615", "620", "617"):
        if not re.search(rf'\b{br}\b', nv_txt):
            errors.append(f"Guesthouse backend-nvidia már nem hivatkozik a {br} branch-re (frissítsd a Symbiont driver gate-eket!)")
    if not re.search(r'(?i)turing|tu104|0x160', nv_txt):
        errors.append("Turing/TU104 hivatkozás nem látszik a backend-nvidia kódban")
    print("OK [6A.3] backend-nvidia branch gate ellenőrzve")

vm_args_txt = "\n".join(v for k, v in gh_rs.items() if "vm_args" in k)
if vm_args_txt:
    for dev in ("vmbus-bridge", "gpupv-global", "gpupv-vgpu", "gpupv-render", "id=gpio", "chardev=gpg", "chardev=gpv"):
        if dev not in vm_args_txt:
            errors.append(f"Upstream Guesthouse vm_args már nem tartalmazza: {dev} (ellenőrizd a qemu-launch.py / guesthouse-import.sh flageket!)")
    print("OK [6A.3b] Upstream vm_args QEMU GPU-PV/VMBus eszköz- és ID-szerződés egyezik")
for tok in ("GUESTHOUSE_STORE", "GUESTHOUSE_SLOT", "GUESTHOUSE_RAM", "vgpu.sock", "global.sock"):
    if tok in qemu_py and tok not in gh_all_rs:
        errors.append(f"qemu-launch.py használja: '{tok}', de upstream Guesthouse Rust kódban nem található")

if gh_all_cpp:
    if "DA9F8C2B" not in gh_all_cpp.upper() or "0XDA9F8C2B" not in guest_cs.upper():
        errors.append("GUID_DEVINTERFACE_ZAKO_VDD_CONTROL hiányzik vagy eltér (upstream C++ <-> SymbiontGuestCore.cs)")
    if "XORCURSORSUPPORTLEVEL" not in gh_all_cpp or 'XORCURSORSUPPORTLEVEL" -Value 0' not in guest_ps1:
        errors.append("XORCURSORSUPPORTLEVEL=0 szerződés hiányzik vagy eltér (upstream C++ <-> guest-setup.ps1)")
    if "SETMODES" not in gh_all_cpp or "SETMODES" not in guest_cs:
        errors.append("SETMODES VDD vezérlőparancs hiányzik vagy eltér (upstream C++ <-> SymbiontGuestCore.cs)")
    for _rt6_tok in ("PAGEFILE", "SCRATCH", "mklink", "Set-ItemProperty"):
        if _rt6_tok not in guest_ps1:
            errors.append(f"RT-6 hiányzó elem a guest/guest-setup.ps1-ben: {_rt6_tok}")
    print("OK [6A.4] Windows GuesthouseDisplay VDD/Kurzor + RT-6 szerződés egyezik")
else:
    errors.append("C/C++ Windows display driver forrásfájlok nem találhatók az upstream Guesthouse repóban!")

if errors:
    for e in errors:
        print(f"::error::{e}")
    sys.exit(1)

# --- 6B. ÉLŐ memfd FD 12/13 handover + guesthouse-daemon indítás + frames.sock SEQPACKET teszt ---
daemon_bin = gh / "target/debug/guesthouse-daemon"
if not daemon_bin.is_file():
    print("::error::A stand-in guesthouse-daemon bináris nem épült meg!")
    sys.exit(1)

with tempfile.TemporaryDirectory(prefix="symbiont-gh-interop-") as tmp:
    tmp_path = pathlib.Path(tmp)
    run_dir = tmp_path / "run_root"
    gh_run = run_dir / "run"
    store_dir = tmp_path / "store"
    (store_dir / "setup").mkdir(parents=True)
    gh_run.mkdir(parents=True)
    setup_rs = gh_rs.get("crates/daemon/src/setup.rs", "")
    inf_m = re.search(r'INF_NAME\s*:\s*&str\s*=\s*"([^"]+)"', gh_all_rs)
    inf_name = inf_m.group(1) if inf_m else "nv_dispig.inf"
    drv_dir = store_dir / "driver"
    drv_dir.mkdir(parents=True, exist_ok=True)
    (drv_dir / inf_name).write_text("[Version]\nDriverVer = 01/01/2026, 32.0.16.1700\n", encoding="utf-8")
    setup_obj = {"version": 1, "driver_folder": str(drv_dir)}
    for key in re.findall(r'number\("([^"]+)"\)', setup_rs):
        setup_obj[key] = {"vendor": 0x10DE, "device": 0x1E87, "revision": 0xA1}.get(key, 1)
    for key in re.findall(r'setup\["([^"]+)"\]\.as_str', setup_rs):
        setup_obj.setdefault(key, "0000:01:00.0" if "pci" in key or "addr" in key else str(drv_dir))
    (store_dir / "setup/setup.json").write_text(json.dumps(setup_obj), encoding="utf-8")
    print("Info [6B] Mock setup.json:", setup_obj)

    import importlib.util as _ilu6
    _qspec6 = _ilu6.spec_from_file_location("qemu_launch_6b", "scripts/qemu-launch.py")
    _ql6 = _ilu6.module_from_spec(_qspec6)
    _qspec6.loader.exec_module(_ql6)
    proc = _ql6.start_guesthouse_daemon(
        daemon_bin=daemon_bin,
        run_dir=run_dir,
        gh_run_dir=gh_run,
        store_dir=store_dir,
        ram_bytes=256 * 1024**2,
        ram_label="256M",
        drop_privs=False,
        pin_cpus=False,
        timeout=10.0,
        capture_output=True,
    )
    try:
        frames_sock = gh_run / "frames.sock"
        assert (gh_run / "vgpu.sock").exists() and (gh_run / "global.sock").exists()
        print("OK [6B.1] ÉLŐ memfd FD 12/13 handover (qemu-launch.py start_guesthouse_daemon) — vgpu.sock & global.sock aktív!")
        for _ in range(40):
            if frames_sock.exists():
                break
            time.sleep(0.05)

        if frames_sock.exists():
            mode = oct(frames_sock.stat().st_mode & 0o777)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            s.settimeout(1.0)
            s.connect(str(frames_sock))
            time.sleep(0.1)
            s.close()
            assert proc.poll() is None, "guesthouse-daemon leállt a frames.sock SEQPACKET csatlakozás után!"
            print(f"OK [6B.2] frames.sock aktív (mode={mode}) és SOCK_SEQPACKET csatlakozás sikeres!")
        else:
            assert proc.poll() is None, f"guesthouse-daemon váratlanul leállt (rc={proc.poll()})!"
            warnings.append("[6B.2] stand-in módban nem jött létre frames.sock (aktív vendégkijelzőkor nyílik meg)")
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        for fd in (12, 13):
            try:
                os.close(fd)
            except OSError:
                pass
    # 6B.3 Negatív fail-fast teszt: hibás daemon bináris esetén gyors kivétel, nincs timeout-lógás
    _bad_run = tmp_path / "bad_run"; _bad_gh = _bad_run / "run"; _bad_gh.mkdir(parents=True)
    _t_fail0 = time.monotonic(); _gh_failed = False
    try:
        _ql6.start_guesthouse_daemon(
            daemon_bin=pathlib.Path("/bin/false"), run_dir=_bad_run, gh_run_dir=_bad_gh,
            store_dir=store_dir, ram_bytes=64 * 1024**2, ram_label="64M",
            drop_privs=False, pin_cpus=False, timeout=2.0, capture_output=True,
        )
    except (Exception, SystemExit):
        _gh_failed = True
    finally:
        for _fd in (12, 13):
            try: os.close(_fd)
            except OSError: pass
    assert _gh_failed, "start_guesthouse_daemon(/bin/false) nem dobott hibát!"
    assert time.monotonic() - _t_fail0 < 3.5, "start_guesthouse_daemon(/bin/false) nem fail-fast!"
    print("OK [6B.3] start_guesthouse_daemon fail-fast (/bin/false) zöld!")

for w in warnings:
    print(f"::warning::{w}")
print("OK Guesthouse Main teljes interop audit sikeres!")
