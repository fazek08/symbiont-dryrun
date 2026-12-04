import importlib.util, os, pathlib, socket, subprocess, sys, tempfile, time

qspec = importlib.util.spec_from_file_location("qemu_launch", "scripts/qemu-launch.py")
ql = importlib.util.module_from_spec(qspec)
qspec.loader.exec_module(ql)

assert ql.detect_window_base() in (1 << 36, 1 << 40)
_orig_ql_path = ql.Path
with tempfile.TemporaryDirectory(prefix="symbiont-dwb-") as _dwb_t:
    _ci = pathlib.Path(_dwb_t) / "cpuinfo"
    ql.Path = lambda arg: _ci if str(arg) == "/proc/cpuinfo" else _orig_ql_path(arg)
    try:
        _ci.write_text("address sizes\t: 46 bits physical, 48 bits virtual\n", encoding="utf-8")
        assert ql.detect_window_base() == (1 << 40)
        _ci.write_text("address sizes\t: 39 bits physical, 48 bits virtual\n", encoding="utf-8")
        assert ql.detect_window_base() == (1 << 36)
    finally:
        ql.Path = _orig_ql_path
_ign_p = subprocess.Popen(
    [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('READY', flush=True); time.sleep(30)"],
    stdout=subprocess.PIPE, text=True,
)
assert _ign_p.stdout.readline().strip() == "READY"
ql.stop_proc(_ign_p, timeout=0.3)
assert _ign_p.poll() == -9, f"stop_proc() nem eszkalált SIGKILL-re (rc={_ign_p.poll()})"

gpupv_args = ql.load_gpupv_flags()
assert any("vmbus-bridge" in a for a in gpupv_args)
assert any("id=gpio" in a and "fd/12" in a for a in gpupv_args)
assert any("gpupv-global" in a and "iomem=gpio" in a for a in gpupv_args)
assert any("gpupv-render" in a for a in gpupv_args)

with tempfile.TemporaryDirectory(prefix="symbiont-qemu-dry-") as qtmp:
    tdir = pathlib.Path(qtmp)
    ovmf_code = "/usr/share/OVMF/OVMF_CODE_4M.fd" if os.path.exists("/usr/share/OVMF/OVMF_CODE_4M.fd") else "/usr/share/OVMF/OVMF_CODE.fd"
    ovmf_vars_tpl = "/usr/share/OVMF/OVMF_VARS_4M.fd" if os.path.exists("/usr/share/OVMF/OVMF_VARS_4M.fd") else "/usr/share/OVMF/OVMF_VARS.fd"
    ovmf_vars = tdir / "OVMF_VARS.fd"
    ovmf_vars.write_bytes(pathlib.Path(ovmf_vars_tpl).read_bytes())

    raw_os = tdir / "win11_ltsc.raw"
    zram2 = tdir / "zram2.raw"
    zram3 = tdir / "zram3.raw"
    for img in (raw_os, zram2, zram3):
        with open(img, "wb") as f:
            f.truncate(64 * 1024 * 1024)

    # 1. Valós prod parancs-generálás auditja (minden prod flag ellenőrzése)
    prod_mounts = [
        (i, t, t, f"/tmp/{t}", [], 1024)
        for i, t in enumerate(("render_cache", "creative_projects", "creative_assets", "adobe_scratch", "win_apps", "win_static"))
    ]
    prod_cmd = ql.build_qemu_cmd(
        ovmf_code=ovmf_code, ovmf_vars=ovmf_vars, raw_disk=raw_os,
        mounts=prod_mounts, gpupv_flags=gpupv_args,
    )
    for _, _st, _ft, _, _, _ in prod_mounts:
        assert f"vhost-user-fs-pci,chardev=chr-{_st},tag={_ft},queue-size=1024" in " ".join(prod_cmd), f"Hiányzó mount flag: {_ft}"
    prod_joined = " ".join(prod_cmd)
    for req_flag in (
        "accel=kvm", "-no-shutdown", "pci-hole64-size=256G",
        "free-page-reporting=on,deflate-on-oom=on", "hv-tlbflush-ext",
        "hv-reenlightenment", "kvm=off", "vhost-vsock-pci,id=vsock0,guest-cid=3",
        "ich9-intel-hda", "hda-output,audiodev=sound", "qmp-lifecycle.sock",
    ):
        assert req_flag in prod_joined, f"Hiányzó prod QEMU flag a build_qemu_cmd()-ból: {req_flag}"

    # 2. Élő TCG dry-run ugyanazzal a build_qemu_cmd() függvénnyel
    fd_ram = os.memfd_create("gpupv-ram", 0)
    os.ftruncate(fd_ram, 512 * 1024 * 1024)
    os.dup2(fd_ram, 13)
    os.set_inheritable(13, True)
    if fd_ram != 13:
        os.close(fd_ram)

    qmp1, qmp2 = tdir / "qmp.sock", tdir / "qmp-lifecycle.sock"
    qemu_cmd = ql.build_qemu_cmd(
        ovmf_code=ovmf_code, ovmf_vars=ovmf_vars, raw_disk=raw_os,
        mounts=[], gpupv_flags=[], run_dir=tdir, vm_dir=tdir,
        qemu_bin="qemu-system-x86_64", bios_dir="",
        accel="tcg", kernel_irqchip="off",
        cpu="max,hv-relaxed,hv-vapic,hv-spinlocks=0x1fff,hv-vpindex,hv-runtime,hv-time,hv-synic,hv-stimer,hv-stimer-direct,hv-frequencies,hv-reset,hv-ipi,hv-tlbflush,hv-tlbflush-ext,hv-reenlightenment,hv-emsr-bitmap,hv-xmm-input,kvm=off",
        smp="4,sockets=1,dies=1,cores=2,threads=2", mem="512M",
        aio="threads", zram2=str(zram2), zram3=str(zram3),
        audiodev="none,id=sound", include_vsock=False,
        extra_args=["-S", "-display", "none"],
    )

    proc = subprocess.Popen(qemu_cmd, pass_fds=(13,), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                print(f"::error::QEMU CLI dry-run elutasította az argumentumokat:\n{out}")
                sys.exit(1)
            if qmp1.exists() and qmp2.exists():
                break
            time.sleep(0.05)
        else:
            sys.exit(1)

        buf = bytearray()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3.0)
        s.connect(str(qmp2))
        ql.qmp_recv(s, buf)
        assert "return" in ql.qmp_exec(s, buf, {"execute": "qmp_capabilities"})
        assert ql.qmp_exec(s, buf, {"execute": "query-status"})["return"]["status"] == "prelaunch"
        pci_devs = [d for b in ql.qmp_exec(s, buf, {"execute": "query-pci"})["return"] for d in b.get("devices", [])]
        virtio_cnt = sum(1 for d in pci_devs if d.get("id", {}).get("vendor") == 0x1af4)
        assert virtio_cnt >= 5, f"Elvárt >=5 VirtIO PCI eszköz, kapott: {virtio_cnt}"
        _q_cpus = ql.qmp_exec(s, buf, {"execute": "query-cpus-fast"})["return"]
        assert len(_q_cpus) == 4
        _q_iots = ql.qmp_exec(s, buf, {"execute": "query-iothreads"})["return"]
        iots = {x["id"] for x in _q_iots}
        assert {"iothread-sas", "iothread-scratch", "iothread-nvme"}.issubset(iots)
        for _entry in (*_q_cpus, *_q_iots):
            _tid = int(_entry["thread-id"])
            os.sched_setaffinity(_tid, {0})
            assert os.sched_getaffinity(_tid) == {0}, f"QEMU TID={_tid} pinning hiba!"
        import asyncio as _aio
        _prev_rd = os.environ.get("SYMBIONT_RUN_DIR")
        os.environ["SYMBIONT_RUN_DIR"] = str(tdir)
        _dspec = importlib.util.spec_from_file_location("symbiont_host_daemon_live", "daemon/symbiont-host-daemon.py")
        _dmod = importlib.util.module_from_spec(_dspec); _dspec.loader.exec_module(_dmod)
        async def _live_qmp():
            _d = _dmod.SymbiontHostDaemon()
            _d.set_ring0_c6_disable = lambda _: None; _d.set_compute_slices_cpus = lambda _: None
            assert await _d.connect_qmp() is True, "Daemon connect_qmp() sikertelen valodi QEMU-n!"
            _dmod.BASE_RAM_BYTES, _dmod.STEP_BYTES = 256 * 1024**2, 64 * 1024**2
            await _d.set_balloon_bytes(256 * 1024**2, wait_ack=False)
            if getattr(_d, "qmp_writer", None): _d.qmp_writer.close()
        try: _aio.run(_aio.wait_for(_live_qmp(), timeout=5.0))
        finally:
            if _prev_rd is None: os.environ.pop("SYMBIONT_RUN_DIR", None)
            else: os.environ["SYMBIONT_RUN_DIR"] = _prev_rd
        assert "actual" in ql.qmp_exec(s, buf, {"execute": "query-balloon"})["return"]
        ql.qmp_exec(s, buf, {"execute": "quit"})
        s.close()
        proc.wait(timeout=5)
        import ast as _ast8
        _q_ast = _ast8.parse(pathlib.Path("scripts/qemu-launch.py").read_text(encoding="utf-8"))
        _core_expr = next(
            st.value for n in _ast8.walk(_q_ast) if isinstance(n, _ast8.For)
            for st in n.body if isinstance(st, _ast8.Assign)
            and any(isinstance(t, _ast8.Name) and t.id == "core" for t in st.targets)
        )
        vcpu_cores = [eval(compile(_ast8.Expression(_core_expr), "<qemu-launch>", "eval"), {"idx": i}) for i in range(16)]
        assert set(vcpu_cores) == (set(range(0, 8)) | set(range(16, 24))) and len(vcpu_cores) == 16, f"Hibás Ring 0 vCPU pinning: {vcpu_cores}"
        for _p in range(0, 16, 2):
            assert vcpu_cores[_p + 1] == vcpu_cores[_p] + 16, f"Aszimmetrikus SMT vCPU pár ({_p}/{_p+1}): {vcpu_cores[_p]}/{vcpu_cores[_p+1]}"
        assert set(ql.RING1_COMPUTE) == (set(range(8, 14)) | set(range(24, 30))), f"Hibás RING1_COMPUTE: {ql.RING1_COMPUTE}"
        assert not (set(vcpu_cores) & set(ql.RING1_COMPUTE)), f"Ring 0 / RING1_COMPUTE átfedés: {ql.RING1_COMPUTE}"
        assert {"iothread-sas", "iothread-scratch", "iothread-nvme"}.issubset(ql.IOTHREAD_CORES), f"Hiányzó IOThread pinning: {ql.IOTHREAD_CORES}"
        for _iot_name, _iot_set in ql.IOTHREAD_CORES.items():
            assert not (set(vcpu_cores) & set(_iot_set)), f"IOThread {_iot_name} belenyúl Ring 0-ba: {_iot_set}"
        print("OK Valós build_qemu_cmd() + QEMU CLI topológia + QMP handshake + Ring 0/1/IOThread pinning validálva!")

    finally:
        if proc.poll() is None:
            proc.kill(); proc.wait()
        try: os.close(13)
        except OSError: pass

    # 3. Futásidejű S4/SIGTERM lifecycle teszt (S3 wakeup -> PREPARE_S4 -> balloon 8G -> HIBERNATE_NOW -> ZFS sync + timeout fallback)
    import json, threading

    def run_s4_scenario(trigger_timeout: bool, missing_ctrl: bool = False):
        sdir = tdir / ("s4_noctrl" if missing_ctrl else ("s4_timeout" if trigger_timeout else "s4_graceful"))
        sdir.mkdir()
        sync_log = sdir / "sync.log"
        sync_sh = sdir / "mock-zfs-sync.sh"
        sync_sh.write_text(f'#!/usr/bin/env bash\necho SYNCED >> "{sync_log}"\n', encoding="utf-8")
        sync_sh.chmod(0o755)

        guest_lines, qmp_cmds, state_calls = [], [], []
        ctrl_srv = None
        if not missing_ctrl:
            ctrl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            ctrl_srv.bind(str(sdir / "guest-ctrl.sock"))
            ctrl_srv.listen(4)
        qmp_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        qmp_srv.bind(str(sdir / "qmp-life.sock"))
        qmp_srv.listen(1)

        class FakeQemu:
            rc = None
            def poll(self): return self.rc
            def wait(self, timeout=None):
                self.rc = 0
                return 0

        fq = FakeQemu()
        hib_event = threading.Event()

        def ctrl_worker():
            ctrl_srv.settimeout(3.0)
            while len(guest_lines) < 2:
                try: c, _ = ctrl_srv.accept()
                except socket.timeout: break
                with c:
                    ln = c.recv(256).decode().strip()
                    guest_lines.append(ln)
                    if ln == "HIBERNATE_NOW": hib_event.set()

        def qmp_worker():
            c, _ = qmp_srv.accept()
            c.settimeout(0.05)
            with c:
                buf_q = b""
                t_end = time.monotonic() + 5.0
                while time.monotonic() < t_end:
                    if not trigger_timeout and hib_event.is_set():
                        hib_event.clear()
                        c.sendall(b'{"event": "SHUTDOWN"}\n')
                    try: chunk = c.recv(4096)
                    except socket.timeout: continue
                    if not chunk: break
                    buf_q += chunk
                    while b"\n" in buf_q:
                        raw, buf_q = buf_q.split(b"\n", 1)
                        if not raw.strip(): continue
                        cmd = json.loads(raw.decode())
                        ex = cmd.get("execute")
                        qmp_cmds.append(ex)
                        if ex == "query-status":
                            c.sendall(b'{"return": {"status": "suspended"}}\n')
                        elif ex == "query-balloon":
                            c.sendall(json.dumps({"return": {"actual": 8 * 1024**3}}).encode() + b"\n")
                        elif ex == "system_powerdown":
                            c.sendall(b'{"return": {}}\n{"event": "SHUTDOWN"}\n')
                        elif ex == "quit":
                            c.sendall(b'{"return": {}}\n')
                            fq.rc = 0
                            return
                        else:
                            c.sendall(b'{"return": {}}\n')
                    if not trigger_timeout and hib_event.is_set():
                        hib_event.clear()
                        c.sendall(b'{"event": "SHUTDOWN"}\n')

        t_ctrl = threading.Thread(target=ctrl_worker, daemon=True) if ctrl_srv else None
        t_qmp = threading.Thread(target=qmp_worker, daemon=True)
        if t_ctrl: t_ctrl.start()
        t_qmp.start()

        cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cli.connect(str(sdir / "qmp-life.sock"))
        try:
            import signal as _sig
            _stop = {"v": False}
            _prev_sig = _sig.getsignal(_sig.SIGTERM)
            _sig.signal(_sig.SIGTERM, lambda *_: _stop.__setitem__("v", True))
            threading.Timer(0.15, lambda: os.kill(os.getpid(), _sig.SIGTERM)).start()
            try:
                rc = ql.run_lifecycle_loop(
                    fq, cli, bytearray(), lambda: _stop["v"],
                run_dir=sdir, s4_timeout=1.5, sync_script=str(sync_sh),
                on_save_s4=lambda: state_calls.append("save"),
                    on_clear_s4=lambda: state_calls.append("clear"),
                )
            finally:
                _sig.signal(_sig.SIGTERM, _prev_sig)
        finally:
            cli.close(); qmp_srv.close()
            if ctrl_srv: ctrl_srv.close()
            if t_ctrl: t_ctrl.join(timeout=2.0)
            t_qmp.join(timeout=2.0)

        assert rc == 0
        if not missing_ctrl:
            assert guest_lines == ["PREPARE_S4", "HIBERNATE_NOW"], f"Hibás guest S4 szekvencia: {guest_lines}"
            assert "system_wakeup" in qmp_cmds and "balloon" in qmp_cmds and "quit" in qmp_cmds, f"Hibás QMP szekvencia: {qmp_cmds}"
        else:
            assert "system_wakeup" in qmp_cmds and "system_powerdown" in qmp_cmds and "quit" in qmp_cmds, f"Hibás no-ctrl QMP fallback: {qmp_cmds}"
        assert sync_log.read_text(encoding="utf-8").strip() == "SYNCED"
        if trigger_timeout or missing_ctrl:
            assert "system_powerdown" in qmp_cmds
            assert state_calls == ["clear"], f"Timeout/no-ctrl esetén clear_zram_s4_state kellett volna: {state_calls}"
        else:
            assert "system_powerdown" not in qmp_cmds
            assert state_calls == ["save"], f"Sikeres S4-nél save_zram_s4_state kellett volna: {state_calls}"

    run_s4_scenario(trigger_timeout=False)
    run_s4_scenario(trigger_timeout=True)
    run_s4_scenario(trigger_timeout=True, missing_ctrl=True)
    print("OK Futásidejű S4/SIGTERM lifecycle (S3 wakeup + 8G balloon + ZFS sync + timeout fallback) zöld!")

