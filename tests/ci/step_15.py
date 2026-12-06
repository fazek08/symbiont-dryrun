import asyncio, http.server, importlib.util, json, os, pathlib, subprocess, sys, tempfile, threading

tmp = pathlib.Path(tempfile.mkdtemp(prefix="symbiont-daemon-test-"))
os.environ["SYMBIONT_RUN_DIR"] = str(tmp)

spec = importlib.util.spec_from_file_location("symbiont_host_daemon", "daemon/symbiont-host-daemon.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# 7A. XDG .desktop escaping + desktop-file-validate teszt
esc = mod._escape_xdg_exec_arg('C:\\Program Files\\Adobe\\"Test" $100% `id`')
assert '\\"' in esc and "\\$" in esc and "\\`" in esc and "%%" in esc, f"Hibás XDG escape: {esc}"
df = tmp / "test-photoshop.desktop"
df.write_text(
    "[Desktop Entry]\nType=Application\nName=Adobe Photoshop\n"
    f'Exec=/usr/local/bin/symbiont-spawn.sh photoshop "{esc}"\nCategories=Graphics;\n',
    encoding="utf-8",
)
subprocess.run(["desktop-file-validate", str(df)], check=True)

# 7B. Mock ComfyUI HTTP szerver (/queue + /free)
comfy_state = {"busy": True, "free_calls": 0, "last_body": None, "mode": "ok"}

class MockComfyHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        if self.path == "/queue":
            if comfy_state["mode"] == "http500":
                self.send_response(500); self.end_headers(); self.wfile.write(b"Internal Server Error"); return
            if comfy_state["mode"] == "bad_json":
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b"{corrupt_json"); return
            body = json.dumps({
                "queue_running": [["job1"]] if comfy_state["busy"] else [],
                "queue_pending": []
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def do_POST(self):
        if self.path == "/free":
            ln = int(self.headers.get("Content-Length", "0"))
            comfy_state["last_body"] = json.loads(self.rfile.read(ln).decode())
            comfy_state["free_calls"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(404)
            self.end_headers()

httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockComfyHandler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
mod.COMFY_API_URL = f"http://127.0.0.1:{port}"
mod.COMFY_FREE_COOLDOWN_SEC = 0.3

# 7C. Asyncio Mock QMP + Mock Viewer + Daemon tesztek
async def run_tests():
    qmp_state = {"actual": mod.BASE_RAM_BYTES, "commands": []}
    viewer_cmds = []

    async def qmp_handler(reader, writer):
        try:
            writer.write(b'{"QMP": {"version": {"qemu": {"major": 9}}}}\n')
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    break
                cmd = json.loads(line.decode())
                ex = cmd.get("execute")
                qmp_state["commands"].append(cmd)
                if ex == "qmp_capabilities":
                    writer.write(b'{"return": {}}\n')
                elif ex == "query-balloon":
                    writer.write(json.dumps({"event": "BALLOON_CHANGE", "data": {"actual": qmp_state["actual"]}}).encode() + b"\n")
                    writer.write(json.dumps({"return": {"actual": qmp_state["actual"]}}).encode() + b"\n")
                elif ex == "balloon":
                    if not qmp_state.get("stall_balloon"):
                        qmp_state["actual"] = int(cmd["arguments"]["value"])
                    writer.write(json.dumps({"event": "BALLOON_CHANGE", "data": {"actual": qmp_state["actual"]}}).encode() + b"\n")
                    writer.write(b'{"return": {}}\n')
                else:
                    writer.write(b'{"return": {}}\n')
                await writer.drain()
        finally:
            writer.close()

    async def viewer_handler(reader, writer):
        line = await reader.readline()
        if line:
            viewer_cmds.append(line.decode().strip())
        writer.close()
        await writer.wait_closed()

    qmp_srv = await asyncio.start_unix_server(qmp_handler, path=str(mod.QMP_SOCK))
    viewer_srv = await asyncio.start_unix_server(viewer_handler, path=str(mod.VIEWER_SOCK))

    _sys_tmp = tmp / "fake_sys_cg"
    for _c in range(32):
        _st3 = _sys_tmp / f"sys/devices/system/cpu/cpu{_c}/cpuidle/state3"
        _st3.mkdir(parents=True, exist_ok=True)
        (_st3 / "disable").write_text("0", encoding="utf-8")
    _cg_u = _sys_tmp / "sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service"
    for _sl in ("app.slice", "background.slice", "session.slice"):
        (_cg_u / _sl).mkdir(parents=True, exist_ok=True)
        (_cg_u / _sl / "cpuset.cpus").write_text("0-31", encoding="utf-8")
    _orig_dm_path = mod.Path
    mod.Path = lambda arg: (_sys_tmp / str(arg).lstrip("/")) if str(arg).startswith(("/sys/devices/system/cpu", "/sys/fs/cgroup")) else _orig_dm_path(arg)
    try:
        mod.SymbiontHostDaemon.set_ring0_c6_disable(True)
        for _c in (*range(0, 8), *range(16, 24)):
            assert (_sys_tmp / f"sys/devices/system/cpu/cpu{_c}/cpuidle/state3/disable").read_text() == "1", f"Ring 0 CPU {_c} C6 nincs tiltva!"
        for _c in (*range(8, 16), *range(24, 32)):
            assert (_sys_tmp / f"sys/devices/system/cpu/cpu{_c}/cpuidle/state3/disable").read_text() == "0", f"Ring 1 CPU {_c} C6 nem módosítható!"
        mod.SymbiontHostDaemon.set_ring0_c6_disable(False)
        assert (_sys_tmp / "sys/devices/system/cpu/cpu0/cpuidle/state3/disable").read_text() == "0"
        mod.SymbiontHostDaemon.set_compute_slices_cpus("8-13,24-29")
        assert (_cg_u / "app.slice/cpuset.cpus").read_text() == "8-13,24-29"
        assert (_cg_u / "background.slice/cpuset.cpus").read_text() == "8-13,24-29"
        assert (_cg_u / "session.slice/cpuset.cpus").read_text() == "0-31", "session.slice nem korlátozható!"
    finally:
        mod.Path = _orig_dm_path
    daemon = mod.SymbiontHostDaemon()
    c6_calls, cpu_calls = [], []
    def _real_c6(d):
        c6_calls.append(bool(d))
        _p0 = mod.Path
        mod.Path = lambda arg: (_sys_tmp / str(arg).lstrip("/")) if str(arg).startswith("/sys/devices/system/cpu") else _p0(arg)
        try: mod.SymbiontHostDaemon.set_ring0_c6_disable(d)
        finally: mod.Path = _p0
    def _real_cpu(c):
        cpu_calls.append(str(c))
        _p0 = mod.Path
        mod.Path = lambda arg: (_sys_tmp / str(arg).lstrip("/")) if str(arg).startswith("/sys/fs/cgroup") else _p0(arg)
        try: mod.SymbiontHostDaemon.set_compute_slices_cpus(c)
        finally: mod.Path = _p0
    daemon.set_ring0_c6_disable = _real_c6
    daemon.set_compute_slices_cpus = _real_cpu

    try:
        # 1. QMP late-start, connect, EOF reconnect & 128 MiB THP balloon clamp
        _orig_qmp = mod.QMP_SOCK; mod.QMP_SOCK = tmp / "missing-qmp.sock"
        assert await daemon.connect_qmp() is False
        mod.QMP_SOCK = _orig_qmp
        assert await daemon.connect_qmp() is True
        if getattr(daemon, "qmp_writer", None): daemon.qmp_writer.close()
        await asyncio.sleep(0.05)
        assert await daemon.connect_qmp() is True
        assert daemon.target_ram_bytes == mod.BASE_RAM_BYTES

        await daemon.set_balloon_bytes(10 * 1024**3 + 77 * 1024**2, wait_ack=True)
        assert daemon.target_ram_bytes % mod.STEP_BYTES == 0
        assert daemon.target_ram_bytes == 10 * 1024**3
        assert qmp_state["actual"] == 10 * 1024**3

        await daemon.set_balloon_bytes(99 * 1024**3, wait_ack=True)
        assert daemon.target_ram_bytes == mod.MAX_RAM_BYTES
        await daemon.set_balloon_bytes(1 * 1024**3, wait_ack=True)
        assert daemon.target_ram_bytes == mod.BASE_RAM_BYTES
        qmp_state["stall_balloon"] = True
        try:
            await asyncio.wait_for(daemon.set_balloon_bytes(8 * 1024**3, wait_ack=True), timeout=8.0)
        finally:
            qmp_state["stall_balloon"] = False
        assert qmp_state["actual"] == mod.BASE_RAM_BYTES, "Stalled QMP balloon mégis frissült!"
        await daemon.set_balloon_bytes(mod.BASE_RAM_BYTES, wait_ack=True)

        # 2. ComfyUI busy guard + Ring 0 C6 lock & 6C/12T slice assert
        comfy_state["busy"] = True
        await daemon.on_focus_in()
        await asyncio.sleep(0.15)
        assert comfy_state["free_calls"] == 0, "ComfyUI /free lefutott aktív várólista mellett!"
        assert c6_calls and c6_calls[-1] is True, f"FOCUS_IN nem tiltotta le Ring 0 C6-ot: {c6_calls}"
        assert cpu_calls and "8-13" in cpu_calls[-1], f"FOCUS_IN nem szűkítette app.slice-t 8-13,24-29-re: {cpu_calls}"

        # 3. ComfyUI idle free: FOCUS_OUT -> cooldown -> FOCUS_IN -> POST /free
        await daemon.on_focus_out()
        await asyncio.sleep(0.35)
        comfy_state["busy"] = False
        await daemon.on_focus_in()
        await asyncio.sleep(0.15)
        assert comfy_state["free_calls"] == 1, f"Elvárt 1 /free hívás, kapott: {comfy_state['free_calls']}"
        assert comfy_state["last_body"] == {"unload_models": True, "free_memory": True}
        # 3a. Cooldown védelem: gyors ismételt FOCUS_OUT->FOCUS_IN cooldownon belül nem hívhat 2. /free-t
        await daemon.on_focus_out()
        await daemon.on_focus_in()
        await asyncio.sleep(0.05)
        assert comfy_state["free_calls"] == 1, f"ComfyUI /free cooldown megsértve: {comfy_state['free_calls']}"

        # 3b. ComfyUI unreachable (connection refused) must not block FOCUS_IN / C6 / slice pinning
        import socket as _sk3
        with _sk3.socket(_sk3.AF_INET, _sk3.SOCK_STREAM) as _ts:
            _ts.bind(("127.0.0.1", 0)); _closed_port = _ts.getsockname()[1]
        _orig_comfy = mod.COMFY_API_URL
        mod.COMFY_API_URL = f"http://127.0.0.1:{_closed_port}"
        try:
            await daemon.on_focus_out()
            await asyncio.sleep(0.35)
            c6_calls.clear(); cpu_calls.clear()
            await daemon.on_focus_in()
            await asyncio.sleep(0.15)
            assert daemon.focused is True and c6_calls and c6_calls[-1] is True and cpu_calls and "8-13" in cpu_calls[-1], "ComfyUI hiba blokkolta a FOCUS_IN láncot!"
        finally:
            mod.COMFY_API_URL = _orig_comfy
        for _bad_mode in ("http500", "bad_json"):
            comfy_state["mode"] = _bad_mode
            try:
                await daemon.on_focus_out()
                await asyncio.sleep(0.35)
                c6_calls.clear(); cpu_calls.clear()
                await daemon.on_focus_in()
                await asyncio.sleep(0.15)
                assert daemon.focused is True and c6_calls and c6_calls[-1] is True and cpu_calls and "8-13" in cpu_calls[-1], f"ComfyUI {_bad_mode} blokkolta a FOCUS_IN láncot!"
            finally:
                comfy_state["mode"] = "ok"

        # 4. S3 sleep -> FOCUS_IN system_wakeup + status.json
        await daemon.on_focus_out()
        daemon.stage3_done = True
        daemon._write_status()
        st = json.loads(mod.STATUS_FILE.read_text(encoding="utf-8"))
        assert st["state"] == "S3_SLEEP" and st["ram_max_mib"] == 49152

        await daemon.on_focus_in()
        assert any(c.get("execute") == "system_wakeup" for c in qmp_state["commands"])
        st2 = json.loads(mod.STATUS_FILE.read_text(encoding="utf-8"))
        assert st2["state"] == "ACTIVE"

        # 4b. Élő focus.sock protokoll teszt (FOCUS_OUT / FOCUS_IN -> handle_focus_client)
        focus_srv = await asyncio.start_unix_server(daemon.handle_focus_client, path=str(mod.FOCUS_SOCK))
        try:
            _fr, _fw = await asyncio.open_unix_connection(str(mod.FOCUS_SOCK))
            _fw.write(b"FOCUS_OUT\n"); await _fw.drain(); await asyncio.sleep(0.08)
            assert daemon.focused is False, "focus.sock FOCUS_OUT hiba!"
            _fw.write(b"FOCUS_IN\n"); await _fw.drain(); await asyncio.sleep(0.08)
            assert daemon.focused is True, "focus.sock FOCUS_IN hiba!"
            _fw.close(); await _fw.wait_closed()
        finally:
            focus_srv.close()

        # 5. Viewer socket forwarding
        await daemon.forward_to_viewer("OPEN_HEAD 1 2560 1440 adobe-photoshop Photoshop")
        await asyncio.sleep(0.05)
        assert viewer_cmds and viewer_cmds[-1].startswith("OPEN_HEAD 1 2560 1440")
        # 5b. _compute_zram_pressure (/proc/meminfo + arcstats) — az 5002 _vsock_ctrl_reader alább valódi AF_VSOCK-on fut
        import builtins as _bi7
        _zp_dir = tmp / "fake_proc"
        (_zp_dir / "proc/spl/kstat/zfs").mkdir(parents=True, exist_ok=True)
        _orig_open7, _orig_path7 = _bi7.open, mod.Path
        _bi7.open = lambda f, *a, **kw: _orig_open7(_zp_dir / "proc/meminfo", *a, **kw) if str(f) == "/proc/meminfo" else _orig_open7(f, *a, **kw)
        mod.Path = lambda arg: (_zp_dir / str(arg).lstrip("/")) if str(arg).startswith("/proc/spl/kstat/zfs") else _orig_path7(arg)
        try:
            (_zp_dir / "proc/meminfo").write_text("MemTotal:       131072000 kB\nMemAvailable:     524288 kB\n", encoding="utf-8")
            (_zp_dir / "proc/spl/kstat/zfs/arcstats").write_text("c_min 4 17179869184\nsize 4 17179869184\n", encoding="utf-8")
            assert daemon._compute_zram_pressure() is True, "_compute_zram_pressure() nem jelzett alacsony RAM mellett!"
            (_zp_dir / "proc/meminfo").write_text("MemTotal:       131072000 kB\nMemAvailable:   67108864 kB\n", encoding="utf-8")
            (_zp_dir / "proc/spl/kstat/zfs/arcstats").write_text("c_min 4 17179869184\nsize 4 34359738368\n", encoding="utf-8")
            assert daemon._compute_zram_pressure() is False, "_compute_zram_pressure() fals riasztást adott 64 GiB szabad RAM mellett!"
        finally:
            _bi7.open, mod.Path = _orig_open7, _orig_path7
        assert pathlib.Path("/proc/spl/kstat/zfs/arcstats").is_file(), "Valódi /proc/spl/kstat/zfs/arcstats hiányzik (zfs modul nincs betöltve)!"
        _real_zp = daemon._compute_zram_pressure()
        assert isinstance(_real_zp, bool), f"Valódi kernel _compute_zram_pressure() nem bool: {_real_zp!r}"
        print(f"OK [7C.arcstats] Valódi /proc/meminfo + /proc/spl/kstat/zfs/arcstats -> _compute_zram_pressure()={_real_zp}")

        # 6. 64 Hz scaler + élő AF_VSOCK 5002/5003 (0 StreamReader mock)
        import socket as _sk, struct as _st
        subprocess.run(["sudo", "modprobe", "vsock_loopback"], capture_output=True)
        _orig_mp = mod.VSOCK_PORT_MEM; mod.VSOCK_PORT_MEM = 15003
        _vs_task = None
        try:
            _vs_task = asyncio.create_task(daemon.start_vsock_mem_server())
            await asyncio.sleep(0.15)
            _cli = _sk.socket(_sk.AF_VSOCK, _sk.SOCK_STREAM); _cli.settimeout(1.5)
            try:
                _cli.connect((1, 15003))
                daemon.mem_event.clear()
                _cli.sendall(_st.pack("<Q", 888 * 1024**2))
                await asyncio.sleep(0.1)
                assert daemon.mem_connected is True and daemon.guest_free_bytes == 888 * 1024**2 and daemon.mem_event.is_set()
                _cli.close()
                await asyncio.sleep(0.15)
                assert daemon.mem_connected is False, "5003 EOF után daemon.mem_connected nem állt False-ra!"
                # Csonka (<8B) EOF valódi AF_VSOCK-on nem ronthatja el a guest_free_bytes értéket
                _cli_tr = _sk.socket(_sk.AF_VSOCK, _sk.SOCK_STREAM); _cli_tr.settimeout(1.5)
                _cli_tr.connect((1, 15003)); _cli_tr.sendall(b"\x01\x02\x03\x04\x05"); _cli_tr.close()
                await asyncio.sleep(0.1)
                assert daemon.guest_free_bytes == 888 * 1024**2, f"Élő AF_VSOCK csonka (<8B) EOF módosította guest_free_bytes-ot: {daemon.guest_free_bytes}"
                _cli = _sk.socket(_sk.AF_VSOCK, _sk.SOCK_STREAM); _cli.settimeout(1.5)
                _cli.connect((1, 15003))
                daemon.mem_event.clear()
                _cli.sendall(_st.pack("<Q", 999 * 1024**2))
                await asyncio.sleep(0.1)
                assert daemon.mem_connected is True and daemon.guest_free_bytes == 999 * 1024**2 and daemon.mem_event.is_set(), "5003 újracsatlakozás sikertelen!"
                print("OK [7C] Élő AF_VSOCK vsock_loopback (CID 1:15003) <Q telemetria + csonka EOF + disconnect/reconnect zöld!")
                _ctrl_rx = []
                async def _mock_guest_5002(_r5, _w5):
                    try:
                        _ln5 = await asyncio.wait_for(_r5.readline(), timeout=2.0)
                        if _ln5:
                            _ctrl_rx.append(_ln5.decode().strip())
                            _w5.write(b"\n   \nOPEN_HEAD\nUNKNOWN_CTRL 1 2\nOPEN_HEAD 7 1280 720 test-app TestApp\nCLOSE_HEAD 2\nCLIPBOARD_HOST aGk=\n")
                            await _w5.drain()
                    finally:
                        _w5.close()
                        try: await _w5.wait_closed()
                        except Exception: pass
                _s5002 = _sk.socket(_sk.AF_VSOCK, _sk.SOCK_STREAM)
                _s5002.setsockopt(_sk.SOL_SOCKET, _sk.SO_REUSEADDR, 1)
                _s5002.bind((_sk.VMADDR_CID_ANY, 15002)); _s5002.listen(4); _s5002.setblocking(False)
                _srv5002 = await asyncio.start_server(_mock_guest_5002, sock=_s5002)
                _orig_gcid, _orig_cp = mod.GUEST_CID, mod.VSOCK_PORT_CTRL
                mod.GUEST_CID, mod.VSOCK_PORT_CTRL = 1, 15002
                try:
                    await asyncio.wait_for(daemon.send_guest_ctrl("WAKE_ACTIVE"), timeout=3.0)
                    await asyncio.sleep(0.15)
                    assert "WAKE_ACTIVE" in _ctrl_rx, f"5002 AF_VSOCK send_guest_ctrl nem érkezett meg: {_ctrl_rx}"
                    assert any("OPEN_HEAD 7 1280 720" in _vc for _vc in viewer_cmds), f"5002 AF_VSOCK reader OPEN_HEAD hiba: {viewer_cmds}"
                    assert any(_vc == "CLOSE_HEAD 2" for _vc in viewer_cmds), f"5002 AF_VSOCK reader CLOSE_HEAD hiba: {viewer_cmds}"
                    assert any(_vc == "CLIPBOARD_SET aGk=" for _vc in viewer_cmds), f"5002 AF_VSOCK reader CLIPBOARD_HOST hiba: {viewer_cmds}"
                    # 1. guest-kapcsolat bontása után a 2. send_guest_ctrl()-nek automatikusan újra kell csatlakoznia!
                    await asyncio.wait_for(daemon.send_guest_ctrl("FOCUS_HEAD 1"), timeout=3.0)
                    await asyncio.sleep(0.15)
                    assert "FOCUS_HEAD 1" in _ctrl_rx, f"5002 AF_VSOCK send_guest_ctrl reconnect sikertelen: {_ctrl_rx}"
                    print("OK [7C] Élő AF_VSOCK vsock_loopback (CID 1:15002) kétirányú send_guest_ctrl <-> _vsock_ctrl_reader + reconnect zöld!")
                finally:
                    mod.GUEST_CID, mod.VSOCK_PORT_CTRL = _orig_gcid, _orig_cp
                    if getattr(daemon, "vsock_ctrl_reader_task", None) and not daemon.vsock_ctrl_reader_task.done():
                        daemon.vsock_ctrl_reader_task.cancel()
                        try: await daemon.vsock_ctrl_reader_task
                        except (asyncio.CancelledError, Exception): pass
                    if getattr(daemon, "vsock_ctrl_writer", None):
                        daemon.vsock_ctrl_writer.close()
                        daemon.vsock_ctrl_writer = None
                    _srv5002.close()
                    await _srv5002.wait_closed()
                _proxyd = next((x for x in ("/usr/lib/systemd/systemd-socket-proxyd", "/lib/systemd/systemd-socket-proxyd") if os.path.exists(x)), None)
                assert _proxyd, "Hiányzó systemd-socket-proxyd!"
                _sd_dir = pathlib.Path("/run/systemd/system")
                _sd_sock_d = _sd_dir / "symbiont-comfy-vsock.socket.d"
                _sd_svc_d = _sd_dir / "symbiont-comfy-vsock.service.d"
                subprocess.run(["sudo", "mkdir", "-p", str(_sd_sock_d), str(_sd_svc_d)], check=True)
                subprocess.run(["sudo", "cp", "configs/symbiont-comfy-vsock.socket", "configs/symbiont-comfy-vsock.service", str(_sd_dir) + "/"], check=True)
                subprocess.run(["sudo", "tee", str(_sd_sock_d / "ci.conf")], input="[Socket]\nListenStream=\nListenStream=vsock::18188\n", text=True, check=True, stdout=subprocess.DEVNULL)
                subprocess.run(["sudo", "tee", str(_sd_svc_d / "ci.conf")], input=f"[Service]\nExecStart=\nExecStart={_proxyd} --exit-idle-time=300 127.0.0.1:{port}\n", text=True, check=True, stdout=subprocess.DEVNULL)
                subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)
                subprocess.run(["sudo", "systemctl", "stop", "symbiont-comfy-vsock.service", "symbiont-comfy-vsock.socket"], check=False)
                try:
                    subprocess.run(["sudo", "systemctl", "start", "symbiont-comfy-vsock.socket"], check=True)
                    assert subprocess.run(["systemctl", "is-active", "-q", "symbiont-comfy-vsock.socket"]).returncode == 0, "symbiont-comfy-vsock.socket nem aktív!"
                    assert subprocess.run(["systemctl", "is-active", "-q", "symbiont-comfy-vsock.service"]).returncode != 0, "symbiont-comfy-vsock.service már kérés előtt futott!"
                    _vc = _sk.socket(_sk.AF_VSOCK, _sk.SOCK_STREAM); _vc.settimeout(3.0)
                    _vc.connect((1, 18188))
                    _vc.sendall(b"GET /queue HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                    _resp = b""
                    while True:
                        _ch = _vc.recv(4096)
                        if not _ch: break
                        _resp += _ch
                    _vc.close()
                    assert b"200 OK" in _resp and b"queue_running" in _resp, f"Valódi systemd AF_VSOCK ComfyUI proxy hiba: {_resp!r}"
                    assert subprocess.run(["systemctl", "is-active", "-q", "symbiont-comfy-vsock.service"]).returncode == 0, "systemd socket-aktiválás nem indította el a symbiont-comfy-vsock.service-t!"
                    print("OK [7C] Valódi PID 1 systemd socket-aktiválás (symbiont-comfy-vsock.socket -> service -> ComfyUI /queue) zöld!")
                finally:
                    subprocess.run(["sudo", "systemctl", "stop", "symbiont-comfy-vsock.service", "symbiont-comfy-vsock.socket"], check=False)
                    subprocess.run(["sudo", "rm", "-rf", str(_sd_dir / "symbiont-comfy-vsock.socket"), str(_sd_dir / "symbiont-comfy-vsock.service"), str(_sd_sock_d), str(_sd_svc_d)], check=False)
                    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False)
            except OSError as _ve:
                raise AssertionError(f"Élő AF_VSOCK (5002/5003/18188) vsock_loopback teszt elhasalt (modul={pathlib.Path('/sys/module/vsock_loopback').exists()}): {_ve}") from _ve
            finally:
                _cli.close()
        finally:
            mod.VSOCK_PORT_MEM = _orig_mp
            if _vs_task:
                _vs_task.cancel()
                try: await _vs_task
                except (asyncio.CancelledError, OSError): pass
        daemon.mem_connected = True
        daemon.guest_free_bytes = 512 * 1024**2
        scaler_task = asyncio.create_task(daemon.scaler_loop())
        daemon.mem_event.set()
        await asyncio.sleep(0.15)
        expanded = daemon.target_ram_bytes
        assert expanded > mod.BASE_RAM_BYTES
        assert expanded % mod.STEP_BYTES == 0

        daemon.guest_free_bytes = 6 * 1024**3
        daemon.mem_event.set()
        await asyncio.sleep(0.1)
        assert daemon.target_ram_bytes == expanded, "Hiszterézis előtt zsugorította a balloont!"
        daemon.last_expansion_time -= 16.0
        daemon.mem_event.set()
        await asyncio.sleep(0.15)
        assert daemon.target_ram_bytes < expanded, "15s hiszterézis után sem zsugorította a balloont!"
        # (Valódi kernel /sys/block/zram0..1 writeback-gate teszt a 7F lépésben fut 0 mockkal)

        scaler_task.cancel()
        try:
            await scaler_task
        except asyncio.CancelledError:
            pass

        # 7. Valós Stage 1 -> 2 -> 3 életciklus + pre_hollow_ram_bytes visszaállítás
        import inspect as _insp, time
        assert hasattr(daemon, "pre_hollow_ram_bytes"), "Hiányzik a pre_hollow_ram_bytes mező!"
        daemon.focused = False
        daemon.stage1_done = daemon.stage2_done = daemon.stage3_done = False
        daemon.target_ram_bytes = 16 * 1024**3
        daemon.pre_hollow_ram_bytes = 16 * 1024**3
        guest_ctrls = []
        async def _cap_ctrl(cmd): guest_ctrls.append(str(cmd))
        daemon.send_guest_ctrl = _cap_ctrl
        stage_fn = next(
            getattr(daemon, n) for n in dir(daemon)
            if not n.startswith("__") and callable(getattr(daemon, n))
            and "idle_sec >= 60.0" in (_insp.getsource(getattr(daemon, n)) if _insp.ismethod(getattr(daemon, n)) else "")
        )
        is_loop = "while " in _insp.getsource(stage_fn)
        async def _w(fn, lim=3.0):
            dl = time.monotonic() + lim
            while not fn(): assert time.monotonic() < dl, "Stage timeout!"; await asyncio.sleep(0.05)
        if is_loop:
            daemon.unfocused_since = time.monotonic() - 2.0
            st_task = asyncio.create_task(stage_fn())
            await _w(lambda: daemon.stage1_done); assert not daemon.stage2_done
            daemon.unfocused_since = time.monotonic() - 65.0
            await _w(lambda: daemon.stage2_done); assert not daemon.stage3_done
            daemon.unfocused_since = time.monotonic() - 905.0
            await _w(lambda: daemon.stage3_done)
            st_task.cancel()
            try: await st_task
            except asyncio.CancelledError: pass
        else:
            daemon.unfocused_since = time.monotonic() - 2.0
            await stage_fn()
            assert daemon.stage1_done and not daemon.stage2_done, "Stage 1 (1s) nem futott le!"
            daemon.unfocused_since = time.monotonic() - 65.0
            await stage_fn()
            assert daemon.stage2_done and not daemon.stage3_done, "Stage 2 (60s Hollow Tile) nem futott le!"
            daemon.unfocused_since = time.monotonic() - 905.0
            await stage_fn()
            assert daemon.stage3_done, "Stage 3 (900s S3) nem futott le!"
        assert c6_calls[-1] is False and cpu_calls[-1] == "0-13,16-29", f"Stage 1 mellékhatás hibás: c6={c6_calls[-1]}, cpu={cpu_calls[-1]}"
        assert "HOLLOW_TILE" in guest_ctrls, f"Stage 2 nem küldött HOLLOW_TILE-t: {guest_ctrls}"
        await daemon.on_focus_in()
        assert not daemon.stage1_done and not daemon.stage2_done and not daemon.stage3_done, "FOCUS_IN nem törölte a Stage flageket!"
        await asyncio.sleep(0.05)
        assert "WAKE_ACTIVE" in guest_ctrls and c6_calls[-1] is True and cpu_calls[-1] == "8-13,24-29", "FOCUS_IN mellékhatás hibás!"
        assert daemon.target_ram_bytes >= 16 * 1024**3, "Stage 2 után a FOCUS_IN nem állította vissza a pre_hollow_ram_bytes értéket!"
        # 7b. Stage 3 export_queue blokkolás + _focus_epoch abort race (Stage 2 sleep közbeni FOCUS_IN)
        _eq_root = tmp / "fake_eq"
        _eq_dir = _eq_root / "nitro/render_cache/export_queue"
        _eq_dir.mkdir(parents=True, exist_ok=True)
        (_eq_dir / "active.mov").write_bytes(b"MOV")
        _orig_p_eq = mod.Path
        mod.Path = lambda arg: (_eq_root / str(arg).lstrip("/")) if str(arg).startswith("/nitro/render_cache") else _orig_p_eq(arg)
        try:
            daemon.focused = False
            daemon.stage1_done = True
            daemon.stage2_done = True
            daemon.stage3_done = False
            daemon.unfocused_since = time.monotonic() - 950.0
            guest_ctrls.clear()
            await daemon.lifecycle_tick()
            assert daemon.stage3_done is False and "SLEEP_S3" not in guest_ctrls, "Nem üres export_queue mellett lefutott a Stage 3 S3!"
            (_eq_dir / "active.mov").unlink()
            await daemon.lifecycle_tick()
            assert daemon.stage3_done is True and "SLEEP_S3" in guest_ctrls, "Üres export_queue mellett sem futott le a Stage 3 S3!"
        finally:
            mod.Path = _orig_p_eq

        daemon.focused = False
        daemon.stage1_done = True
        daemon.stage2_done = False
        daemon.stage3_done = False
        daemon.mem_connected = True
        daemon.target_ram_bytes = 16 * 1024**3
        daemon.pre_hollow_ram_bytes = 16 * 1024**3
        daemon.guest_free_bytes = 10 * 1024**3
        daemon.unfocused_since = time.monotonic() - 65.0
        _race_task = asyncio.create_task(daemon.lifecycle_tick())
        await asyncio.sleep(0.05)
        await daemon.on_focus_in()
        await _race_task
        assert daemon.focused is True and daemon.stage2_done is False and daemon.target_ram_bytes == 16 * 1024**3, f"Stage 2 _focus_epoch race: focused={daemon.focused}, s2={daemon.stage2_done}, ram={daemon.target_ram_bytes}"

        # 7c. handle_ctrl_client (SPAWN_HEAD wake Stage 2/3-ból + PREPARE_S4 -> stage3_done)
        ctrl_srv = await asyncio.start_unix_server(daemon.handle_ctrl_client, path=str(mod.GUEST_CTRL_SOCK))
        try:
            daemon.focused = False
            daemon.stage2_done = True
            daemon.stage3_done = False
            guest_ctrls.clear()
            _cr, _cw = await asyncio.open_unix_connection(str(mod.GUEST_CTRL_SOCK))
            _cw.write(b"SPAWN_HEAD 1 2560 1440 W:\\Adobe\\Photoshop.exe\n")
            await _cw.drain()
            await _w(lambda: (not daemon.stage2_done) and any("SPAWN_HEAD 1 2560 1440" in c for c in guest_ctrls), lim=3.0)
            _cw.write(b"PREPARE_S4\n")
            await _cw.drain()
            await _w(lambda: daemon.stage3_done and ("PREPARE_S4" in guest_ctrls), lim=3.0)
            _cw.close(); await _cw.wait_closed()
        finally:
            ctrl_srv.close()

        # 7d. sync_windows_apps() (.desktop generálás + ikon + elavult elemek törlése)
        _sa_root = tmp / "fake_sync_apps"
        _sa_stage = _sa_root / "nitro/win_appdata_static/SymbiontIcons"
        _sa_home = _sa_root / "home/dev"
        _sa_apps = _sa_home / ".local/share/applications"
        _sa_icons = _sa_home / ".local/share/icons/hicolor/256x256/apps"
        for _d in (_sa_stage, _sa_apps, _sa_icons):
            _d.mkdir(parents=True, exist_ok=True)
        (_sa_stage / "ps.png").write_bytes(b"\x89PNG\r\n\x1a\nMOCK")
        (_sa_stage / "apps.json").write_text(json.dumps([
            {"slug": "ps", "name": 'Photoshop "Pro" $100%', "displayId": 10, "exec": r"C:\Program Files\Adobe\PS.exe"}
        ]), encoding="utf-8")
        (_sa_apps / "symbiont-win-stale.desktop").write_text("[Desktop Entry]\n", encoding="utf-8")
        (_sa_icons / "symbiont-win-stale.png").write_bytes(b"OLD")
        _orig_p_sa, _orig_pw_sa, _orig_sp_sa = mod.Path, mod.pwd.getpwuid, mod.subprocess.run
        class _FakePw:
            pw_dir = str(_sa_home)
            pw_gid = os.getgid()
        mod.Path = lambda arg: (_sa_root / str(arg).lstrip("/")) if str(arg).startswith("/nitro/win_appdata_static") else _orig_p_sa(arg)
        mod.pwd.getpwuid = lambda _uid: _FakePw()
        import shutil as _sh7d
        _udd_calls = []
        def _sp_sa(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "update-desktop-database":
                _r = _orig_sp_sa(cmd, *a, **kw)
                assert _r.returncode == 0, f"Valódi update-desktop-database hiba: rc={_r.returncode}"
                _udd_calls.append(cmd)
                return _r
            if isinstance(cmd, (list, tuple)) and cmd and _sh7d.which(str(cmd[0])):
                return _orig_sp_sa(cmd, *a, **kw)
            return subprocess.CompletedProcess(cmd, 0)
        mod.subprocess.run = _sp_sa
        mod.SymbiontHostDaemon._last_manifest_mtime = 0.0
        try:
            mod.SymbiontHostDaemon.sync_windows_apps()
        finally:
            mod.Path, mod.pwd.getpwuid, mod.subprocess.run = _orig_p_sa, _orig_pw_sa, _orig_sp_sa
        assert _udd_calls, "sync_windows_apps() nem hívta meg a valódi update-desktop-database parancsot!"
        _gen_df = _sa_apps / "symbiont-win-ps.desktop"
        assert _gen_df.is_file() and (_sa_icons / "symbiont-win-ps.png").is_file(), "sync_windows_apps() nem generálta a .desktop/.png fájlokat!"
        assert not (_sa_apps / "symbiont-win-stale.desktop").exists() and not (_sa_icons / "symbiont-win-stale.png").exists(), "sync_windows_apps() nem törölte a stale elemeket!"
        subprocess.run(["desktop-file-validate", str(_gen_df)], check=True)

        # 7d.2 graceful_shutdown(): Ring 0 C6 visszakapcsolás, 14C/28T cgroup visszaállítás, socket takarítás
        daemon.set_ring0_c6_disable(True)
        daemon.set_compute_slices_cpus("8-13,24-29")
        for _skp in (mod.FOCUS_SOCK, mod.GUEST_CTRL_SOCK):
            if not _skp.exists():
                _skp.write_text("", encoding="utf-8")
        await daemon.graceful_shutdown()
        assert daemon.running is False, "graceful_shutdown() nem állította False-ra daemon.running-ot!"
        assert (_sys_tmp / "sys/devices/system/cpu/cpu0/cpuidle/state3/disable").read_text() == "0", "graceful_shutdown() nem oldotta fel Ring 0 C6-ot!"
        assert (_cg_u / "app.slice/cpuset.cpus").read_text() == "0-13,16-29", "graceful_shutdown() nem állította vissza app.slice cpuset-et!"
        assert (_cg_u / "background.slice/cpuset.cpus").read_text() == "0-13,16-29", "graceful_shutdown() nem állította vissza background.slice cpuset-et!"
        assert not mod.FOCUS_SOCK.exists() and not mod.GUEST_CTRL_SOCK.exists(), "graceful_shutdown() nem takarította a socketeket!"

        ql_s4_src = pathlib.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
        for req_s4 in ("PREPARE_S4", "HIBERNATE_NOW", "system_powerdown"):
            assert req_s4 in ql_s4_src, f"Hiányzó S4 shutdown elem a qemu-launch.py-ból: {req_s4}"

    finally:
        if getattr(daemon, "qmp_writer", None):
            daemon.qmp_writer.close()
        for srv in (qmp_srv, viewer_srv):
            if srv: srv.close()
            if hasattr(srv, "close_clients"):
                srv.close_clients()
        httpd.shutdown()
    print("OK Minden symbiont-host-daemon.py runtime asyncio teszt zöld!")

asyncio.run(asyncio.wait_for(run_tests(), timeout=30.0))

# 7E. Élő PID 1 systemd indítási smoke teszt a valódi configs/symbiont-host-daemon.service uniton
_sd_run = tmp / "pid1_daemon_run"
_sd_run.mkdir(parents=True, exist_ok=True)
_sd_sys = pathlib.Path("/run/systemd/system")
_sd_d_ov = _sd_sys / "symbiont-host-daemon.service.d"
_repo_dm = pathlib.Path("daemon/symbiont-host-daemon.py").resolve()
subprocess.run(["sudo", "mkdir", "-p", str(_sd_d_ov)], check=True)
subprocess.run(["sudo", "cp", "configs/symbiont-host-daemon.service", str(_sd_sys / "symbiont-host-daemon.service")], check=True)
subprocess.run(
    ["sudo", "tee", str(_sd_d_ov / "ci.conf")],
    input=f"[Service]\nCPUAffinity=\nAllowedCPUs=\nEnvironment=SYMBIONT_RUN_DIR={_sd_run}\nExecStart=\nExecStart=/usr/bin/python3 {_repo_dm}\n",
    text=True, check=True, stdout=subprocess.DEVNULL,
)
subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)
subprocess.run(["sudo", "systemctl", "stop", "symbiont-host-daemon.service"], check=False)
try:
    import time as _t7e
    subprocess.run(["sudo", "systemctl", "start", "symbiont-host-daemon.service"], check=True)
    for _ in range(60):
        if subprocess.run(["sudo", "test", "-S", str(_sd_run / "focus.sock"), "-a", "-S", str(_sd_run / "guest-ctrl.sock")]).returncode == 0:
            break
        _t7e.sleep(0.05)
    assert subprocess.run(["systemctl", "is-active", "-q", "symbiont-host-daemon.service"]).returncode == 0, (
        subprocess.run(["sudo", "journalctl", "-u", "symbiont-host-daemon.service", "-n", "30", "--no-pager"], capture_output=True, text=True).stdout
    )
    assert subprocess.run(["sudo", "test", "-S", str(_sd_run / "focus.sock"), "-a", "-S", str(_sd_run / "guest-ctrl.sock")]).returncode == 0, "PID 1 symbiont-host-daemon.service nem hozta létre a socketeket!"
    _p7e_script = tmp / "probe_7e.py"
    _p7e_script.write_text(
        "import json, pathlib, socket, sys, time\n"
        "rd = pathlib.Path(sys.argv[1])\n"
        "for cmd in (b'FOCUS_OUT\\n', b'FOCUS_IN\\n'):\n"
        "    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:\n"
        "        s.settimeout(2.0); s.connect(str(rd / 'focus.sock')); s.sendall(cmd)\n"
        "    time.sleep(0.08)\n"
        "sf = rd / 'status.json'\n"
        "for _ in range(40):\n"
        "    if sf.is_file(): break\n"
        "    time.sleep(0.05)\n"
        "assert sf.is_file(), 'PID 1 daemon nem írta ki a status.json-t!'\n"
        "d = json.loads(sf.read_text(encoding='utf-8'))\n"
        "assert d.get('state') == 'STOPPED' and d.get('focused') is True and d.get('ram_target_mib') == 8192 and d.get('ram_max_mib') == 49152, d\n",
        encoding="utf-8",
    )
    _p7e = subprocess.run(["sudo", "python3", str(_p7e_script), str(_sd_run)], capture_output=True, text=True)
    assert _p7e.returncode == 0, f"PID 1 7E FOCUS_IN -> status.json próba hiba:\n{_p7e.stdout}\n{_p7e.stderr}"
    print("OK [7E] Élő PID 1 systemd symbiont-host-daemon.service start + socket + FOCUS_IN/status.json + clean stop zöld!")
finally:
    subprocess.run(["sudo", "systemctl", "stop", "symbiont-host-daemon.service"], check=False)
    subprocess.run(["sudo", "rm", "-rf", str(_sd_sys / "symbiont-host-daemon.service"), str(_sd_d_ov)], check=False)
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False)

# 7F. Valódi kernel /sys/block/zram0..1 writeback-gate teszt (0 sysfs mock!)
_p7f = tmp / "probe_7f_zram_wb.py"
_p7f.write_text(
    "import asyncio, importlib.util, os, pathlib, subprocess, sys, tempfile, time\n"
    "assert pathlib.Path('/sys/block/zram0/backing_dev').exists(), '7F: /sys/block/zram0/backing_dev nem elérhető a runner kernelben!'\n"
    "td = pathlib.Path(tempfile.mkdtemp(prefix='symbiont-7f-wb-'))\n"
    "os.environ['SYMBIONT_RUN_DIR'] = str(td)\n"
    "spec = importlib.util.spec_from_file_location('dm7f', sys.argv[1])\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "loops = []\n"
    "def _reset():\n"
    "    subprocess.run(['udevadm', 'settle', '--timeout=5'], check=False)\n"
    "    for i in (0, 1):\n"
    "        rp = pathlib.Path(f'/sys/block/zram{i}/reset')\n"
    "        for _ in range(30):\n"
    "            try: rp.write_text('1', encoding='utf-8'); break\n"
    "            except OSError: time.sleep(0.1)\n"
    "try:\n"
    "    _reset()\n"
    "    for i in (0, 1):\n"
    "        img = td / f'wb{i}.img'; img.write_bytes(b''); os.truncate(img, 16 * 1024**2)\n"
    "        lo = subprocess.check_output(['losetup', '--find', '--show', str(img)], text=True).strip()\n"
    "        loops.append(lo)\n"
    "        pathlib.Path(f'/sys/block/zram{i}/backing_dev').write_text(lo, encoding='utf-8')\n"
    "        rcp = pathlib.Path(f'/sys/block/zram{i}/recomp_algorithm')\n"
    "        if rcp.exists(): rcp.write_text('algo=zstd priority=1', encoding='utf-8')\n"
    "        pathlib.Path(f'/sys/block/zram{i}/comp_algorithm').write_text('lz4', encoding='utf-8')\n"
    "        pathlib.Path(f'/sys/block/zram{i}/disksize').write_text('16777216', encoding='utf-8')\n"
    "    async def _run():\n"
    "        d = m.SymbiontHostDaemon()\n"
    "        d._compute_zram_pressure = lambda: True\n"
    "        d._last_idle_wb_ts = 0.0\n"
    "        await d.update_zram_writeback_gate()\n"
    "        assert d._last_allow_wb is True\n"
    "        for i in (0, 1):\n"
    "            assert pathlib.Path(f'/sys/block/zram{i}/writeback_limit_enable').read_text().strip() == '1'\n"
    "            assert int(pathlib.Path(f'/sys/block/zram{i}/writeback_limit').read_text().strip()) == 65536\n"
    "        d._compute_zram_pressure = lambda: False\n"
    "        await d.update_zram_writeback_gate()\n"
    "        assert d._last_allow_wb is False\n"
    "        for i in (0, 1):\n"
    "            assert int(pathlib.Path(f'/sys/block/zram{i}/writeback_limit').read_text().strip()) == 0\n"
    "        m.SymbiontHostDaemon._recompress_idle_zram()\n"
    "    asyncio.run(_run())\n"
    "    print('OK [7F] Valódi kernel /sys/block/zram0..1 writeback-gate (backing_dev + limit 65536 <-> 0) zöld!')\n"
    "finally:\n"
    "    _reset()\n"
    "    for lo in loops: subprocess.run(['losetup', '-d', lo], check=False)\n",
    encoding="utf-8",
)
_r7f = subprocess.run(["sudo", "python3", str(_p7f), str(_repo_dm)], capture_output=True, text=True)
assert _r7f.returncode == 0, f"7F valódi kernel ZRAM writeback-gate hiba:\n{_r7f.stdout}\n{_r7f.stderr}"
print(_r7f.stdout.strip())

# 7G. Élő QMP + AF_VSOCK 5002/5003 crash/reconnect & 64 Hz scaler helyreállási teszt
async def _test_7g_reconnect():
    import json as _j7g, socket as _sk7g, struct as _st7g
    with tempfile.TemporaryDirectory(prefix="symbiont-7g-") as _td7g:
        _p7g = pathlib.Path(_td7g)
        _orig = (mod.QMP_SOCK, mod.RUN_DIR, mod.STATUS_FILE, mod.GUEST_CID, mod.VSOCK_PORT_CTRL, mod.VSOCK_PORT_MEM)
        mod.QMP_SOCK = _p7g / "qmp.sock"
        mod.RUN_DIR = _p7g / "run"; mod.RUN_DIR.mkdir()
        mod.STATUS_FILE = mod.RUN_DIR / "status.json"
        mod.GUEST_CID = 1
        mod.VSOCK_PORT_CTRL = 15012
        mod.VSOCK_PORT_MEM = 15013

        _qmp_b1, _qmp_b2, _qmp_w1, _qmp_w2, _mem_w = [], [], [], [], []
        async def _mk_qmp_srv(bucket, writers_ref):
            async def _h(r, w):
                writers_ref.append(w)
                w.write(b'{"QMP": {"version": {"qemu": {"major": 9}}}}\n')
                await w.drain()
                try:
                    while True:
                        ln = await r.readline()
                        if not ln:
                            break
                        req = _j7g.loads(ln.decode())
                        ex = req.get("execute")
                        if ex == "query-balloon":
                            w.write((_j7g.dumps({"return": {"actual": mod.BASE_RAM_BYTES}}) + "\n").encode())
                        elif ex == "balloon":
                            bucket.append(int(req["arguments"]["value"]))
                            w.write(b'{"return": {}}\n')
                        else:
                            w.write(b'{"return": {}}\n')
                        await w.drain()
                except Exception:
                    pass
                finally:
                    try: w.close()
                    except Exception: pass
            if mod.QMP_SOCK.exists():
                mod.QMP_SOCK.unlink()
            return await asyncio.start_unix_server(_h, path=str(mod.QMP_SOCK))

        _ctrl_msgs, _ctrl_n = [], [0]
        async def _ctrl_h(r, w):
            _ctrl_n[0] += 1
            ep = _ctrl_n[0]
            try:
                ln = await asyncio.wait_for(r.readline(), timeout=2.0)
                if ln:
                    _ctrl_msgs.append((ep, ln.decode().strip()))
                if ep >= 2:
                    w.write(b"OPEN_HEAD 9 1920 1080 app-rec RecApp\n")
                    await w.drain()
                    await asyncio.sleep(0.15)
            finally:
                try: w.close(); await w.wait_closed()
                except Exception: pass

        _s_ctrl = _sk7g.socket(_sk7g.AF_VSOCK, _sk7g.SOCK_STREAM)
        _s_ctrl.setsockopt(_sk7g.SOL_SOCKET, _sk7g.SO_REUSEADDR, 1)
        _s_ctrl.bind((_sk7g.VMADDR_CID_ANY, 15012)); _s_ctrl.listen(4); _s_ctrl.setblocking(False)
        _srv_ctrl = await asyncio.start_server(_ctrl_h, sock=_s_ctrl)
        _qmp_srv1 = await _mk_qmp_srv(_qmp_b1, _qmp_w1)
        _qmp_srv2 = None

        d7 = mod.SymbiontHostDaemon()
        d7.running = True
        _fwd_rx = []
        async def _cap_fwd(msg): _fwd_rx.append(msg)
        d7.forward_to_viewer = _cap_fwd

        _mem_t = asyncio.create_task(d7.start_vsock_mem_server())
        _scl_t = asyncio.create_task(d7.scaler_loop())
        await asyncio.sleep(0.08)

        async def _send_mem(free_b):
            s = _sk7g.socket(_sk7g.AF_VSOCK, _sk7g.SOCK_STREAM)
            s.setblocking(False)
            await asyncio.get_running_loop().sock_connect(s, (1, 15013))
            r, w = await asyncio.open_connection(sock=s)
            _mem_w.append(w)
            w.write(_st7g.pack("<Q", free_b))
            await w.drain()
            return r, w

        try:
            # 1. Epoch 1: élő AF_VSOCK 5002 + 5003 + QMP balloon expand
            await asyncio.wait_for(d7.send_guest_ctrl("PRE_DROP"), timeout=3.0)
            for _ in range(30):
                if d7.vsock_ctrl_writer is None:
                    break
                await asyncio.sleep(0.05)
            assert d7.vsock_ctrl_writer is None, "5002 EOF után nem nullázódott a vsock_ctrl_writer!"

            _mr1, _mw1 = await _send_mem(256 * 1024**2)
            for _ in range(40):
                if _qmp_b1:
                    break
                await asyncio.sleep(0.05)
            assert d7.mem_connected and _qmp_b1 and _qmp_b1[-1] > mod.BASE_RAM_BYTES, f"Epoch 1 expand sikertelen: b1={_qmp_b1}"

            # 2. Kettős crash: 5003 kliens szakad + QMP szerver 1 leáll és újraindul
            _mw1.close()
            try: await _mw1.wait_closed()
            except Exception: pass
            for _w in _qmp_w1:
                try: _w.close()
                except Exception: pass
            _qmp_srv1.close(); await _qmp_srv1.wait_closed()
            for _ in range(30):
                if not d7.mem_connected:
                    break
                await asyncio.sleep(0.05)
            assert not d7.mem_connected, "5003 kliens szakadás után mem_connected True maradt!"

            _qmp_srv2 = await _mk_qmp_srv(_qmp_b2, _qmp_w2)

            # Közvetlen QMP hívás a régi, megszakadt kapcsolaton -> 1x retry-val NEM veszhet el!
            _r_direct = await d7.qmp_cmd({"execute": "balloon", "arguments": {"value": mod.BASE_RAM_BYTES + mod.STEP_BYTES}})
            assert _r_direct == {"return": {}} and len(_qmp_b2) == 1, f"QMP szakadás utáni 1. parancs elveszett: res={_r_direct}, b2={_qmp_b2}"

            # 3. Epoch 2: 5003 újracsatlakozás -> 64 Hz scaler azonnal expandál az új QMP szerveren
            d7.last_expansion_time = 0.0
            _mr2, _mw2 = await _send_mem(256 * 1024**2)
            for _ in range(40):
                if len(_qmp_b2) >= 2:
                    break
                await asyncio.sleep(0.05)
            assert d7.mem_connected and len(_qmp_b2) >= 2 and _qmp_b2[-1] > _qmp_b2[0], f"5003 reconnect utáni 64Hz expand sikertelen: b2={_qmp_b2}"
            _mw2.close()

            # 4. 5002 újracsatlakozás + kétirányú viewer továbbítás
            await asyncio.wait_for(d7.send_guest_ctrl("POST_DROP"), timeout=3.0)
            for _ in range(30):
                if "OPEN_HEAD 9 1920 1080 app-rec RecApp" in _fwd_rx:
                    break
                await asyncio.sleep(0.05)
            assert (1, "PRE_DROP") in _ctrl_msgs and (2, "POST_DROP") in _ctrl_msgs, f"5002 reconnect üzenetek hibásak: {_ctrl_msgs}"
            assert "OPEN_HEAD 9 1920 1080 app-rec RecApp" in _fwd_rx, f"5002 reconnect utáni viewer továbbítás hiányzik: {_fwd_rx}"
            print(f"OK [7G] Élő QMP crash/restart + AF_VSOCK 5002/5003 reconnect + 64Hz scaler helyreállás (b1={_qmp_b1}, b2={_qmp_b2}) zöld!")
        finally:
            d7.running = False
            for _w in (*_mem_w, d7.qmp_writer, d7.vsock_ctrl_writer, *_qmp_w1, *_qmp_w2):
                if _w is not None:
                    try: _w.close()
                    except Exception: pass
            for t in (_mem_t, _scl_t, d7.vsock_ctrl_reader_task):
                if t and not t.done():
                    t.cancel()
                    try: await t
                    except (asyncio.CancelledError, Exception): pass
            for _srv in (_srv_ctrl, _qmp_srv1, _qmp_srv2):
                if _srv is not None:
                    _srv.close()
                    if hasattr(_srv, "abort_clients"):
                        _srv.abort_clients()
                    await _srv.wait_closed()
            mod.QMP_SOCK, mod.RUN_DIR, mod.STATUS_FILE, mod.GUEST_CID, mod.VSOCK_PORT_CTRL, mod.VSOCK_PORT_MEM = _orig

asyncio.run(asyncio.wait_for(_test_7g_reconnect(), timeout=30.0))
