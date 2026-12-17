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
            daemon.last_expansion_time = 0.0
            daemon.guest_free_bytes = 4 * 1024**3
            daemon._reset_stage3_watchdog()
            _orig_s3_int, _orig_s3_qc = mod.STAGE3_WATCHDOG_INTERVAL_SEC, mod.STAGE3_QUIET_CHECKS
            mod.STAGE3_WATCHDOG_INTERVAL_SEC, mod.STAGE3_QUIET_CHECKS = 0.0, 1
            try:
                daemon.unfocused_since = time.monotonic() - 905.0
                await stage_fn()
                assert daemon.stage3_done, f"Stage 3 (900s) nem futott le! reason={daemon._stage3_watchdog_reason}"
            finally:
                mod.STAGE3_WATCHDOG_INTERVAL_SEC, mod.STAGE3_QUIET_CHECKS = _orig_s3_int, _orig_s3_qc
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
        _orig_eq_dir = mod.EXPORT_QUEUE_DIR
        _orig_s3_int, _orig_s3_qc = mod.STAGE3_WATCHDOG_INTERVAL_SEC, mod.STAGE3_QUIET_CHECKS
        _orig_s3_mode = os.environ.get("SYMBIONT_STAGE3_MODE")
        mod.EXPORT_QUEUE_DIR = _eq_dir
        mod.STAGE3_WATCHDOG_INTERVAL_SEC, mod.STAGE3_QUIET_CHECKS = 0.0, 1
        os.environ["SYMBIONT_STAGE3_MODE"] = "s3"
        try:
            daemon.focused = False
            daemon.stage1_done = True
            daemon.stage2_done = True
            daemon.stage3_done = False
            daemon.last_expansion_time = 0.0
            daemon.guest_free_bytes = 4 * 1024**3
            daemon._reset_stage3_watchdog()
            daemon.unfocused_since = time.monotonic() - 950.0
            guest_ctrls.clear()
            await daemon.lifecycle_tick()
            assert daemon.stage3_done is False and "SLEEP_S3" not in guest_ctrls, "Nem üres export_queue mellett lefutott a Stage 3 S3!"
            (_eq_dir / "active.mov").unlink()
            await daemon.lifecycle_tick()
            assert daemon.stage3_done is True and "SLEEP_S3" in guest_ctrls, f"Üres export_queue mellett sem futott le a Stage 3 S3! reason={daemon._stage3_watchdog_reason}"
        finally:
            mod.EXPORT_QUEUE_DIR = _orig_eq_dir
            mod.STAGE3_WATCHDOG_INTERVAL_SEC, mod.STAGE3_QUIET_CHECKS = _orig_s3_int, _orig_s3_qc
            if _orig_s3_mode is None:
                os.environ.pop("SYMBIONT_STAGE3_MODE", None)
            else:
                os.environ["SYMBIONT_STAGE3_MODE"] = _orig_s3_mode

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
                try: w.close()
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

            _mw1.close()
            try: await _mw1.wait_closed()
            except Exception: pass
            for _w in _qmp_w1:
                try: _w.close()
                except Exception: pass
            _qmp_srv1.close()
            if hasattr(_qmp_srv1, "abort_clients"):
                _qmp_srv1.abort_clients()
            await asyncio.wait_for(_qmp_srv1.wait_closed(), timeout=2.0)
            for _ in range(30):
                if not d7.mem_connected:
                    break
                await asyncio.sleep(0.05)
            assert not d7.mem_connected, "5003 kliens szakadás után mem_connected True maradt!"

            _qmp_srv2 = await _mk_qmp_srv(_qmp_b2, _qmp_w2)
            _r_direct = await d7.qmp_cmd({"execute": "balloon", "arguments": {"value": mod.BASE_RAM_BYTES + mod.STEP_BYTES}})
            assert _r_direct == {"return": {}} and len(_qmp_b2) == 1, f"QMP szakadás utáni 1. parancs elveszett: res={_r_direct}, b2={_qmp_b2}"

            d7.last_expansion_time = 0.0
            _mr2, _mw2 = await _send_mem(256 * 1024**2)
            for _ in range(40):
                if len(_qmp_b2) >= 2:
                    break
                await asyncio.sleep(0.05)
            assert d7.mem_connected and len(_qmp_b2) >= 2 and _qmp_b2[-1] > _qmp_b2[0], f"5003 reconnect utáni 64Hz expand sikertelen: b2={_qmp_b2}"
            _mw2.close()

            await asyncio.wait_for(d7.send_guest_ctrl("POST_DROP"), timeout=3.0)
            for _ in range(30):
                if "OPEN_HEAD 9 1920 1080 app-rec RecApp" in _fwd_rx:
                    break
                await asyncio.sleep(0.05)
            assert (1, "PRE_DROP") in _ctrl_msgs and (2, "POST_DROP") in _ctrl_msgs, f"5002 reconnect üzenetek hibásak: {_ctrl_msgs}"
            assert "OPEN_HEAD 9 1920 1080 app-rec RecApp" in _fwd_rx, f"5002 reconnect utáni viewer továbbítás hiányzik: {_fwd_rx}"
            print(f"OK [7G] Élő QMP crash/restart + AF_VSOCK 5002/5003 reconnect + 64Hz scaler helyreállás (b1={_qmp_b1}, b2={_qmp_b2}) zöld!", flush=True)
        finally:
            d7.running = False
            for _w in (*_mem_w, d7.qmp_writer, d7.vsock_ctrl_writer, *_qmp_w1, *_qmp_w2):
                if _w is not None:
                    try: _w.close()
                    except Exception: pass
            for _ds in list(d7._servers):
                _ds.close()
                if hasattr(_ds, "abort_clients"):
                    _ds.abort_clients()
            for t in (_mem_t, _scl_t, d7.vsock_ctrl_reader_task):
                if t and not t.done():
                    t.cancel()
                    try: await asyncio.wait_for(t, timeout=2.0)
                    except (asyncio.CancelledError, Exception): pass
            for _srv in (_srv_ctrl, _qmp_srv1, _qmp_srv2):
                if _srv is not None:
                    _srv.close()
                    if hasattr(_srv, "abort_clients"):
                        _srv.abort_clients()
                    try: await asyncio.wait_for(_srv.wait_closed(), timeout=2.0)
                    except Exception: pass
            mod.QMP_SOCK, mod.RUN_DIR, mod.STATUS_FILE, mod.GUEST_CID, mod.VSOCK_PORT_CTRL, mod.VSOCK_PORT_MEM = _orig

asyncio.run(asyncio.wait_for(_test_7g_reconnect(), timeout=30.0))
# 7H. Stage 2/3 DOCK_RAM_BYTES (4 GiB) + pre-stop watchdog + QMP stop/cont + S3/S4 fallback teszt
async def _test_stage3_watchdog_and_qmp_stop():
    import importlib.util as _ilu, json as _json, os as _os, pathlib as _pl, tempfile as _tf, time as _time
    _spec = _ilu.spec_from_file_location("dm_s3_wd", str(_pl.Path("daemon/symbiont-host-daemon.py")))
    _dm = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_dm)

    with _tf.TemporaryDirectory(prefix="symbiont-s3wd-") as _td:
        _tdir = _pl.Path(_td)
        _eq = _tdir / "export_queue"; _eq.mkdir()
        _dm.RUN_DIR = _tdir
        _dm.QMP_SOCK = _tdir / "qmp.sock"; _dm.QMP_SOCK.write_text("", encoding="utf-8")
        _dm.STATUS_FILE = _tdir / "status.json"
        _dm.EXPORT_QUEUE_DIR = _eq
        _dm.STAGE3_WATCHDOG_INTERVAL_SEC = 0.0
        _dm.STAGE3_QUIET_CHECKS = 2

        d = _dm.SymbiontHostDaemon()
        qmp_calls, ctrl_calls = [], []
        async def _fake_qmp(payload):
            qmp_calls.append(payload)
            if payload.get("execute") == "query-balloon":
                return {"return": {"actual": d.target_ram_bytes}}
            return {"return": {}}
        async def _fake_ctrl(cmd):
            ctrl_calls.append(cmd)
        d.qmp_cmd = _fake_qmp
        d.send_guest_ctrl = _fake_ctrl
        d.set_ring0_c6_disable = lambda _b: None
        d.set_compute_slices_cpus = lambda _s: None
        d._recompress_idle_zram = lambda: None
        async def _noop_comfy():
            return None
        d._release_comfy_vram_if_idle = _noop_comfy

        # 0) Aktív módban 8 GiB padló, HOLLOW (Stage 2) alatt 4 GiB DOCK_RAM_BYTES padló
        d.focused = True
        await d.set_balloon_bytes(_dm.DOCK_RAM_BYTES)
        assert d.target_ram_bytes == _dm.BASE_RAM_BYTES, d.target_ram_bytes
        d.focused = False; d.stage1_done = True; d.stage2_done = True
        d.pre_hollow_ram_bytes = 12 * 1024**3
        await d.set_balloon_bytes(_dm.DOCK_RAM_BYTES)
        assert d.target_ram_bytes == _dm.DOCK_RAM_BYTES == 4 * 1024**3, d.target_ram_bytes

        # 1) export_queue nem üres -> stop blokkolva
        (_eq / "job.mov").write_bytes(b"prores")
        d.unfocused_since = _time.monotonic() - 950.0
        await d.lifecycle_tick()
        assert not d.stage3_done and d._stage3_watchdog_reason == "export_queue_nonempty", (d.stage3_done, d._stage3_watchdog_reason)
        assert not any(c.get("execute") == "stop" for c in qmp_calls), qmp_calls
        (_eq / "job.mov").unlink()

        # 2) Friss RAM-bővítés -> stop blokkolva
        d.last_expansion_time = _time.monotonic()
        await d.lifecycle_tick()
        assert not d.stage3_done and d._stage3_watchdog_reason == "recent_ram_expansion", d._stage3_watchdog_reason
        d.last_expansion_time = 0.0

        # 3) QEMU CPU, GPU-PV, VirtIO-FS I/O blokkolás -> 2 csendes minta -> 4 GiB dock + QMP stop!
        hz = max(1, _os.sysconf("SC_CLK_TCK"))
        _samples = iter([
            {101: ("qemu", 100, 0), 102: ("guesthouse", 10, 0), 103: ("virtiofsd", 0, 0)},
            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10, 0), 103: ("virtiofsd", 0, 0)},
            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 0)},
            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 8 * 1024 * 1024)},
            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 8 * 1024 * 1024)},
            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 8 * 1024 * 1024)},
        ])
        d._sample_vm_proc_activity = lambda: next(_samples)
        d._reset_stage3_watchdog()
        await d.lifecycle_tick()
        assert not d.stage3_done and d._stage3_watchdog_reason == "watchdog_baseline"
        d._stage3_last_sample_ts -= 1.0
        await d.lifecycle_tick()
        assert not d.stage3_done and (d._stage3_watchdog_reason or "").startswith("qemu_cpu_busy"), d._stage3_watchdog_reason
        d._stage3_last_sample_ts -= 1.0
        await d.lifecycle_tick()
        assert not d.stage3_done and (d._stage3_watchdog_reason or "").startswith("gpupv_busy"), d._stage3_watchdog_reason
        d._stage3_last_sample_ts -= 1.0
        await d.lifecycle_tick()
        assert not d.stage3_done and (d._stage3_watchdog_reason or "").startswith("vm_io_busy"), d._stage3_watchdog_reason
        d._stage3_last_sample_ts -= 1.0
        await d.lifecycle_tick()
        assert not d.stage3_done and d._stage3_watchdog_reason == "quiet_confirm(1/2)", d._stage3_watchdog_reason
        d._stage3_last_sample_ts -= 1.0
        await d.lifecycle_tick()
        assert d.stage3_done and d._stage3_paused, (d.stage3_done, d._stage3_paused)
        assert d.target_ram_bytes == _dm.DOCK_RAM_BYTES, d.target_ram_bytes
        assert any(c.get("execute") == "stop" for c in qmp_calls), qmp_calls
        assert "SLEEP_S3" not in ctrl_calls, ctrl_calls
        st = _json.loads(_dm.STATUS_FILE.read_text(encoding="utf-8"))
        assert st["state"] == "PAUSED" and st["stage3_mode"] == "qmp_stop" and st["ram_target_mib"] == 4096, st

        # 4) FOCUS_IN -> QMP cont + azonnali visszaállítás pre_hollow_ram_bytes (12 GiB, >= 8 GiB)!
        qmp_calls.clear()
        await d.on_focus_in()
        assert not d.stage3_done and not d._stage3_paused
        assert d.target_ram_bytes == 12 * 1024**3, d.target_ram_bytes
        assert any(c.get("execute") == "cont" for c in qmp_calls), qmp_calls
        assert not any(c.get("execute") == "system_wakeup" for c in qmp_calls), qmp_calls

        # 5) Daemon graceful_shutdown paused VM mellett -> QMP cont
        d.stage3_done = True; d._stage3_paused = True; qmp_calls.clear()
        await d.graceful_shutdown()
        assert any(c.get("execute") == "cont" for c in qmp_calls) and not d._stage3_paused and not d.stage3_done
        d.running = True

        # 6) SYMBIONT_STAGE3_MODE=s3 opció (legacy ACPI S3)
        _os.environ["SYMBIONT_STAGE3_MODE"] = "s3"
        try:
            qmp_calls.clear(); ctrl_calls.clear()
            d._sample_vm_proc_activity = lambda: {}
            await d.on_focus_out()
            d.stage1_done = True; d.stage2_done = True; d.pre_hollow_ram_bytes = _dm.BASE_RAM_BYTES; d.last_expansion_time = 0.0
            d.unfocused_since = _time.monotonic() - 950.0
            await d.lifecycle_tick()
            await d.lifecycle_tick()
            assert d.stage3_done and not d._stage3_paused and "SLEEP_S3" in ctrl_calls
            await d.on_focus_in()
            assert d.target_ram_bytes == _dm.BASE_RAM_BYTES
            assert any(c.get("execute") == "system_wakeup" for c in qmp_calls)
        finally:
            _os.environ.pop("SYMBIONT_STAGE3_MODE", None)

    ql_src = _pl.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
    assert 'if st == "paused":' in ql_src and '{"execute": "cont"}' in ql_src, "qemu-launch.py paused->cont hiányzik!"
    assert "SYMBIONT_ENABLE_S4" in ql_src, "qemu-launch.py SYMBIONT_ENABLE_S4 hiányzik!"
    print("OK [7H] DOCK_RAM_BYTES (4 GiB) + pre-stop watchdog + QMP stop/cont + S3/S4 flagek zöld!")

asyncio.run(_test_stage3_watchdog_and_qmp_stop())
# 7I. 6-rétegű watchdog teszt (Xid safe-mode, sd_notify, GUEST_PANICKED, post-cont HB, VRAM >90%, ZFS/hő, pvpanic/virtiofsd)
async def _test_full_watchdogs_24():
    import importlib.util as _ilu, json as _json, os as _os, pathlib as _pl, socket as _sock, tempfile as _tf, time as _time
    _spec = _ilu.spec_from_file_location("dm_wd24", str(_pl.Path("daemon/symbiont-host-daemon.py")))
    _dm = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_dm)

    with _tf.TemporaryDirectory(prefix="symbiont-wd24-") as _td:
        _tdir = _pl.Path(_td)
        _dm.RUN_DIR = _tdir
        _dm.QMP_SOCK = _tdir / "qmp.sock"; _dm.QMP_SOCK.write_text("", encoding="utf-8")
        _dm.STATUS_FILE = _tdir / "status.json"
        _dm.PANIC_FLAG_FILE = _tdir / "guest-panicked"
        _dm.VRAM_CHECK_INTERVAL_SEC = 0.0
        _dm.HEALTH_CHECK_INTERVAL_SEC = 0.0
        _dm.ALERT_COOLDOWN_SEC = 0.0

        # 2) systemd sd_notify UNIX DGRAM teszt
        _nsock_path = str(_tdir / "notify.sock")
        _srv = _sock.socket(_sock.AF_UNIX, _sock.SOCK_DGRAM)
        _srv.bind(_nsock_path)
        _srv.settimeout(1.0)
        _os.environ["NOTIFY_SOCKET"] = _nsock_path
        try:
            assert _dm._sd_notify("READY=1") is True
            assert _srv.recv(64) == b"READY=1"
        finally:
            _srv.close()
            _os.environ.pop("NOTIFY_SOCKET", None)

        d = _dm.SymbiontHostDaemon()
        qmp_calls, ctrl_calls = [], []
        async def _fake_qmp(payload):
            qmp_calls.append(payload)
            return {"return": {}}
        async def _fake_ctrl(cmd):
            ctrl_calls.append(cmd)
        d.qmp_cmd = _fake_qmp
        d.send_guest_ctrl = _fake_ctrl
        d._recompress_idle_zram = lambda: None
        d._sample_zfs_and_thermals = lambda: []
        d._query_vram_usage_pct = lambda: 40.0

        # 1) NVRM: Xid -> safe-mode latch + paused VM cont + RAM >= 8 GiB
        d._stage3_paused = True; d.stage3_done = True; d.target_ram_bytes = 4 * 1024**3
        d._poll_kmsg_xid_lines = lambda: ["NVRM: Xid (PCI:0000:01:00): 31, pid=1234"]
        await d._run_watchdogs_tick()
        assert d._safe_mode_xid is True and not d._stage3_paused and d.target_ram_bytes == _dm.BASE_RAM_BYTES
        assert any(c.get("execute") == "cont" for c in qmp_calls), qmp_calls
        d._poll_kmsg_xid_lines = lambda: []
        d._safe_mode_xid = False

        # 4) GUEST_PANICKED -> panic flag fájl + alert
        await d._handle_guest_panicked("GUEST_PANICKED")
        assert d._guest_panicked is True and _dm.PANIC_FLAG_FILE.exists()
        d._guest_panicked = False

        # 4b) Post-cont heartbeat timeout
        d._post_cont_deadline = _time.monotonic() - 1.0
        d.mem_connected = False
        await d._run_watchdogs_tick()
        assert "post_cont_hb" in d._watchdog_alerts

        # 5) VRAM >90% -> korai HOLLOW_TILE (60s előtt!)
        d.focused = False; d.stage2_done = False; ctrl_calls.clear()
        d._query_vram_usage_pct = lambda: 93.5
        await d._run_watchdogs_tick()
        assert d.stage2_done is True and "HOLLOW_TILE" in ctrl_calls

        # 6) ZFS + X99/SAS hő-watchdog (fake hwmon)
        _hm = _tdir / "hwmon"; (_hm / "hwmon0").mkdir(parents=True); (_hm / "hwmon1").mkdir(parents=True)
        (_hm / "hwmon0/name").write_text("coretemp\n", encoding="utf-8")
        (_hm / "hwmon0/temp1_input").write_text("88000\n", encoding="utf-8")
        (_hm / "hwmon1/name").write_text("drivetemp\n", encoding="utf-8")
        (_hm / "hwmon1/temp1_input").write_text("58000\n", encoding="utf-8")
        _os.environ["SYMBIONT_HWMON_ROOT"] = str(_hm)
        try:
            issues = _dm.SymbiontHostDaemon._sample_zfs_and_thermals()
            keys = {k for k, _, _ in issues}
            assert "thermal_cpu" in keys and "thermal_hdd" in keys, issues
        finally:
            _os.environ.pop("SYMBIONT_HWMON_ROOT", None)

    ql_src = _pl.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
    assert '"pvpanic"' in ql_src and "guest-panicked" in ql_src, "qemu-launch.py pvpanic / guest-panicked hiányzik!"
    assert "virtiofsd_watchdog" in ql_src, "qemu-launch.py virtiofsd watchdog hiányzik!"
    svc_p = _pl.Path("configs/symbiont-host-daemon.service")
    if svc_p.is_file():
        svc_src = svc_p.read_text(encoding="utf-8")
        assert "Type=notify" in svc_src and "WatchdogSec=30s" in svc_src, "systemd WatchdogSec=30s hiányzik!"
    print("OK [7I] Mind a 6 watchdog (Xid, sd_notify, virtiofsd, pvpanic/HB, VRAM >90%, ZFS/hő) zöld!")

asyncio.run(_test_full_watchdogs_24())
# 7J. Patch 25 teszt: ZRAM idle jelölés, QMP GUEST_PANICKED, SAS hőmérséklet, run() READY=1, mklink /D + UTF-8 BOM
async def _test_patch25_fixes():
    import importlib.util as _ilu, json as _json, os as _os, pathlib as _pl, tempfile as _tf
    _spec = _ilu.spec_from_file_location("dm_p25", str(_pl.Path("daemon/symbiont-host-daemon.py")))
    _dm = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_dm)

    with _tf.TemporaryDirectory(prefix="symbiont-p25-") as _td:
        _tdir = _pl.Path(_td)
        _dm.RUN_DIR = _tdir
        _dm.STATUS_FILE = _tdir / "status.json"
        _dm.PANIC_FLAG_FILE = _tdir / "guest-panicked"
        _dm.ALERT_COOLDOWN_SEC = 0.0

        # 1) _mark_zram_idle() valóban "all"-t ír a zram idle fájlba
        _zroot = _tdir / "sys_block"
        for _i in (0, 1, 2, 3):
            (_zroot / f"zram{_i}").mkdir(parents=True)
            (_zroot / f"zram{_i}" / "idle").write_text("", encoding="utf-8")
        _os.environ["SYMBIONT_ZRAM_SYS_ROOT"] = str(_zroot)
        try:
            _dm.SymbiontHostDaemon._mark_zram_idle()
            for _i in (0, 1, 2, 3):
                assert (_zroot / f"zram{_i}" / "idle").read_text(encoding="utf-8") == "all"
        finally:
            _os.environ.pop("SYMBIONT_ZRAM_SYS_ROOT", None)

        # 2) _qmp_raw_exec() elkapja a GUEST_PANICKED eseményt
        d = _dm.SymbiontHostDaemon()
        class _FakeReader:
            def __init__(self, lines): self._lines = list(lines)
            async def readline(self): return self._lines.pop(0) if self._lines else b""
        class _FakeWriter:
            def write(self, _b): pass
            async def drain(self): pass
            def close(self): pass
        d.qmp_reader = _FakeReader([
            b'{"event": "GUEST_PANICKED", "data": {"action": "pause"}}\n',
            b'{"return": {}}\n',
        ])
        d.qmp_writer = _FakeWriter()
        res = await d._qmp_raw_exec({"execute": "query-status"})
        await asyncio.sleep(0.02)
        assert "return" in res and d._guest_panicked is True and _dm.PANIC_FLAG_FILE.exists()

        # 3) SAS hőmérséklet parszolás (smartctl / sg_logs formátum)
        t_c = _dm.SymbiontHostDaemon._parse_sas_temp_c("Current Drive Temperature:     58 C\nDrive Trip Temperature: 65 C\n")
        assert t_c == 58.0, t_c

    d_src = _pl.Path("daemon/symbiont-host-daemon.py").read_text(encoding="utf-8")
    assert '_sd_notify("READY=1")' in d_src[d_src.index("async def run("):], "run() READY=1 hiányzik!"
    assert "DBUS_SESSION_BUS_ADDRESS" in d_src, "notify-send user D-Bus hiányzik!"
    gs_p = _pl.Path("guest/guest-setup.ps1")
    if gs_p.is_file():
        gs_raw = gs_p.read_bytes()
        assert gs_raw.startswith(b"\xef\xbb\xbf"), "guest-setup.ps1 UTF-8 BOM elveszett!"
        gs_txt = gs_raw.decode("utf-8-sig")
        assert "mklink /D" in gs_txt and "mklink /J" not in gs_txt, "guest-setup.ps1 még mklink /J-t használ!"
    ql_src = _pl.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
    assert "GUEST_PANICKED" in ql_src, "qemu-launch.py GUEST_PANICKED kezelés hiányzik!"
    print("OK [7J] Patch 25 (ZRAM idle, QMP GUEST_PANICKED, SAS temp, run READY=1, user D-Bus, mklink /D) zöld!")

asyncio.run(_test_patch25_fixes())
# 7K. Patch 26 teszt: dinamikus C6 cpuidle keresés, determinisztikus NTFS serial (zram2..3), Q:\Temp prioritás + UTF-8 BOM
def _test_patch26_fixes():
    import importlib.util as _ilu, pathlib as _pl, struct as _st, tempfile as _tf
    _spec_d = _ilu.spec_from_file_location("dm_p26", str(_pl.Path("daemon/symbiont-host-daemon.py")))
    _dm = _ilu.module_from_spec(_spec_d); _spec_d.loader.exec_module(_dm)

    _spec_q = _ilu.spec_from_file_location("ql_p26", str(_pl.Path("scripts/qemu-launch.py")))
    _ql = _ilu.module_from_spec(_spec_q); _spec_q.loader.exec_module(_ql)

    with _tf.TemporaryDirectory(prefix="symbiont-p26-") as _td:
        _tdir = _pl.Path(_td)

        # 1) C6 dinamikus keresés: C3 tiltva -> C6 a state2-n van (state3 nincs)
        _orig_p = _dm.Path
        for _c in (0, 1):
            _s2 = _tdir / f"sys/devices/system/cpu/cpu{_c}/cpuidle/state2"
            _s2.mkdir(parents=True)
            (_s2 / "name").write_text("C6-HSW\n", encoding="utf-8")
            (_s2 / "disable").write_text("0", encoding="utf-8")
        _dm.Path = lambda arg: (_tdir / str(arg).lstrip("/")) if str(arg).startswith("/sys/devices/system/cpu") else _orig_p(arg)
        try:
            _dm.SymbiontHostDaemon.set_ring0_c6_disable(True)
            assert (_tdir / "sys/devices/system/cpu/cpu0/cpuidle/state2/disable").read_text() == "1"
            _dm.SymbiontHostDaemon.set_ring0_c6_disable(False)
            assert (_tdir / "sys/devices/system/cpu/cpu0/cpuidle/state2/disable").read_text() == "0"
        finally:
            _dm.Path = _orig_p

        # 2) Determinisztikus NTFS Volume Serial (primary + backup boot sector)
        _img = _tdir / "fake_zram2.img"
        _hdr = bytearray(512)
        _hdr[0:11] = b"\xeb\x52\x90NTFS    "
        _st.pack_into("<H", _hdr, 0x0B, 512)   # bytes/sector
        _st.pack_into("<Q", _hdr, 0x28, 7)     # total_sectors -> backup at sector 7
        _buf = bytearray(_hdr) + bytearray(512 * 6) + bytearray(_hdr)
        _img.write_bytes(_buf)
        _ql._stamp_ntfs_serial(str(_img), 2)
        _out = _img.read_bytes()
        _expected = b"SYMBZRM2"
        assert _out[0x48:0x50] == _expected, f"Primary serial hibás: {_out[0x48:0x50]!r}"
        assert _out[7 * 512 + 0x48:7 * 512 + 0x50] == _expected, "Backup boot sector serial hibás!"

    # 3) guest-setup.ps1: UTF-8 BOM + Q:\Temp létrehozás és prioritás P:\Temp előtt
    _gs = _pl.Path("guest/guest-setup.ps1")
    if _gs.is_file():
        _raw = _gs.read_bytes()
        assert _raw.startswith(b"\xef\xbb\xbf"), "guest-setup.ps1 UTF-8 BOM elveszett!"
        _txt = _raw.decode("utf-8-sig")
        assert 'Q:\\Temp' in _txt, "guest-setup.ps1 nem állítja be a Q:\\Temp-et!"
        assert _txt.index('Q:\\Temp') < _txt.index('P:\\Temp', _txt.index('$tempTarget')), "Q:\\Temp nincs P:\\Temp előtt!"

    print("OK [7K] Patch 26 (dinamikus C6 state, determinisztikus NTFS serial, Q:\\Temp prioritás) zöld!")

_test_patch26_fixes()
# 7L. Patch 27 teszt: qemu-launch virtiofsd_watchdog bekötés, SAS realpath dedup, watchdog wait_for védelem, audit dinamikus C6
async def _test_patch27_fixes():
    import importlib.util as _ilu, os as _os, pathlib as _pl, re as _re, tempfile as _tf, time as _time

    # 1) qemu-launch.py: virtiofsd_procs= átadva a hívási oldalon is (nem csak default paraméter)
    _ql_src = _pl.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
    assert "virtiofsd_procs=" in _ql_src, "qemu-launch.py nem tartalmazza a virtiofsd_procs= hívást!"
    _non_def_hits = [ln for ln in _ql_src.splitlines() if "virtiofsd_procs=" in ln and "virtiofsd_procs=None" not in ln]
    assert len(_non_def_hits) >= 1, "virtiofsd_procs nincs átadva a fő ciklus hívásakor!"

    # 2) daemon: _run_watchdogs_tick nem akadhat el lassú _sample_zfs_and_thermals miatt (wait_for timeout)
    _spec_d = _ilu.spec_from_file_location("dm_p27", str(_pl.Path("daemon/symbiont-host-daemon.py")))
    _dm = _ilu.module_from_spec(_spec_d); _spec_d.loader.exec_module(_dm)
    _d_src = _pl.Path("daemon/symbiont-host-daemon.py").read_text(encoding="utf-8")
    assert "realpath" in _d_src, "SAS /dev/disk/by-id realpath deduplikáció hiányzik!"
    assert "asyncio.wait_for(" in _d_src and "_sample_zfs_and_thermals" in _d_src, "wait_for védelem hiányzik a health checkről!"

    _d = _dm.SymbiontHostDaemon()
    _d._last_health_check_ts = 0.0
    _d._poll_kmsg_xid_lines = lambda: []
    async def _noop_vram(): pass
    _d._check_vram_pressure = _noop_vram
    _d._sample_zfs_and_thermals = staticmethod(lambda: (_time.sleep(0.5), [])[1])
    _orig_ht = getattr(_dm, "HEALTH_CHECK_TIMEOUT_SEC", 12.0)
    _dm.HEALTH_CHECK_TIMEOUT_SEC = 0.05
    try:
        _t0 = _time.monotonic()
        await _d._run_watchdogs_tick()
        assert (_time.monotonic() - _t0) < 0.4, "_run_watchdogs_tick nem szakította meg a lassú health checket!"
    finally:
        _dm.HEALTH_CHECK_TIMEOUT_SEC = _orig_ht

    # 3) symbiont-postinstall-audit.sh: dinamikus C6 keresés (nem csak state3)
    _aud = _pl.Path("scripts/symbiont-postinstall-audit.sh")
    if _aud.is_file():
        _atxt = _aud.read_text(encoding="utf-8")
        assert "/cpuidle/state*" in _atxt and "C6" in _atxt, "symbiont-postinstall-audit.sh még hardkódolt state3-at használ!"

    print("OK [7L] Patch 27 (virtiofsd_procs hívás, SAS realpath dedup, watchdog wait_for, audit dinamikus C6) zöld!")

asyncio.run(_test_patch27_fixes())
