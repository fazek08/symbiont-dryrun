import os, pathlib, signal, socket, struct, subprocess, sys, tempfile, time

viewer_bin = pathlib.Path("viewer/target/release/symbiont-wayland-viewer").resolve()
with tempfile.TemporaryDirectory(prefix="symbiont-wayland-wire-") as tmp:
    tdir = pathlib.Path(tmp)
    xdg_dir, run_dir = tdir / "xdg", tdir / "symbiont"
    gh_run = run_dir / "run"
    xdg_dir.mkdir(parents=True); gh_run.mkdir(parents=True)
    os.chmod(xdg_dir, 0o700)

    wenv = os.environ.copy()
    wenv["XDG_RUNTIME_DIR"] = str(xdg_dir)
    weston = subprocess.Popen(["weston", "--backend=headless-backend.so", "--socket=wayland-sym0", "--idle-time=0"], env=wenv)
    try:
        for _ in range(60):
            if (xdg_dir / "wayland-sym0").exists(): break
            time.sleep(0.05)
        assert (xdg_dir / "wayland-sym0").exists(), "Headless Weston wayland-sym0 socket nem jött létre!"

        venv = wenv.copy()
        venv["WAYLAND_DISPLAY"] = "wayland-sym0"
        venv["SYMBIONT_RUN_DIR"] = str(run_dir)
        daemon_proc = subprocess.Popen([sys.executable, "-c", "import os, runpy; os.chown = lambda *a, **k: None; runpy.run_path('daemon/symbiont-host-daemon.py', run_name='__main__')"], env=venv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for _ in range(80):
            if daemon_proc.poll() is not None:
                raise RuntimeError(f"symbiont-host-daemon.py leállt indításkor (rc={daemon_proc.returncode}):\n{daemon_proc.stdout.read()}")
            if (run_dir / "focus.sock").exists() and (run_dir / "guest-ctrl.sock").exists(): break
            time.sleep(0.05)
        assert (run_dir / "focus.sock").exists() and (run_dir / "guest-ctrl.sock").exists(), "daemon nem hozta létre focus.sock / guest-ctrl.sock socketeket!"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        srv.bind(str(gh_run / "frames.sock"))
        srv.listen(1)
        viewer = subprocess.Popen([str(viewer_bin)], env=venv)
        try:
            conn, _ = srv.accept()
            conn.settimeout(3.0)
            hello = conn.recv(256)
            magic, ver, kind, _hz, _nits, fmt_count, fourcc = struct.unpack_from("<4sHHIIHI", hello, 0)
            assert magic == b"GHFR" and ver == 2 and kind == 1
            assert fmt_count == 1, f"XR24-only megsértve: format_count={fmt_count}"
            assert fourcc == 0x34325258, f"Elvárt FOURCC_XR24, kapott: {hex(fourcc)}"
            cw = conn.recv(64)
            cw_m, cw_v, cw_k = struct.unpack_from("<4sHH", cw, 0)
            assert cw_m == b"GHFR" and cw_v == 2 and cw_k == 6, f"Elvárt GH_MSG_CURSOR_WANTED (6), kapott: {cw_k}"

            # GH_MSG_LIGHT (kind=5) + OPEN_HEAD ablaknyitás
            conn.send(struct.pack("<4sHHII", b"GHFR", 2, 5, 0, 0))
            viewer_sock = run_dir / "viewer.sock"
            for _ in range(40):
                if viewer_sock.exists():
                    break
                time.sleep(0.05)
            assert viewer_sock.exists(), "viewer.sock nem jött létre!"
            _sp = subprocess.run(["python3", "scripts/symbiont-spawn.sh", "photoshop", "1283", "721"], env=venv, capture_output=True, text=True)
            assert _sp.returncode == 0, f"symbiont-spawn.sh live (viewer+daemon) hiba: {_sp.stderr}"
            assert daemon_proc.poll() is None, "symbiont-host-daemon.py leállt a live SPAWN_HEAD után!"

            # GH_MSG_CURSOR_SHAPE (kind=7, 36B + SCM_RIGHTS memfd) & GH_MSG_CURSOR_MOVE (kind=8, 21B)
            cmfd = os.memfd_create("gh-cur-9a", 0)
            try:
                os.write(cmfd, bytes([0xFF] * (16 * 16 * 4)))
                cursor_shape = struct.pack("<4sHHIIIIIII", b"GHFR", 2, 7, 1, 16, 16, 16 * 4, 0, 0, 16 * 16 * 4)
                conn.sendmsg([cursor_shape], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", cmfd))])
            finally:
                os.close(cmfd)
            conn.send(struct.pack("<4sHHiiBI", b"GHFR", 2, 8, 120, 80, 1, 200))
            conn.send(struct.pack("<4sHHiiBI", b"GHFR", 2, 8, 120, 80, 0, 200))


            # GH_MSG_RING (kind=2, SCM_RIGHTS memfd) + GH_MSG_FRAME SDR & CICP ST.2084 PQ (transfer=16)
            mfd = os.memfd_create("gh-test-slot", 0)
            os.ftruncate(mfd, 64 * 64 * 4)
            try:
                ring_pkt = struct.pack("<4sHHIIQ", b"GHFR", 2, 2, 1, 1, 0)
                conn.sendmsg([ring_pkt], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", mfd))])
                frame_sdr = struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 1, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0)
                conn.send(frame_sdr)
                frame_pq = struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 2, 64, 64, 256, 0, 0x34325258, 0, 9, 16, 0, 1)
                conn.send(frame_pq)
            finally:
                os.close(mfd)
            releases = 0
            for _ in range(12):
                pkt = conn.recv(256)
                rm, rv, rk = struct.unpack_from("<4sHH", pkt, 0)
                if rm == b"GHFR" and rv == 2 and rk == 4:
                    releases += 1
                    if releases >= 2:
                        break
            assert releases >= 2, f"A viewer nem küldött vissza >=2 GH_MSG_RELEASE (kind=4) csomagot (kapott: {releases})!"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _vs2:
                _vs2.settimeout(2.0); _vs2.connect(str(viewer_sock)); _vs2.sendall(b"OPEN_HEAD 2 640 360 blender Blender\n")
            time.sleep(0.15)
            mfd2 = os.memfd_create("gh-test-slot2", 0); os.ftruncate(mfd2, 64 * 64 * 4)
            try:
                conn.sendmsg([struct.pack("<4sHHIIQ", b"GHFR", 2, 2, 2, 1, 0)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", mfd2))])
                conn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 2, 0, 1, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
            finally: os.close(mfd2)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _vs3:
                _vs3.settimeout(2.0); _vs3.connect(str(viewer_sock)); _vs3.sendall(b"CLOSE_HEAD 1\n")
            time.sleep(0.15)
            conn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 2, 0, 2, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
            rel2 = 0
            for _ in range(12):
                pkt2 = conn.recv(256)
                if len(pkt2) >= 12 and struct.unpack_from("<4sHHI", pkt2, 0) == (b"GHFR", 2, 4, 2):
                    rel2 += 1
                    if rel2 >= 2: break
            assert rel2 >= 2, f"Multi-head CLOSE_HEAD 1 után head 2 nem küldött RELEASE-t (rel2={rel2})!"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _vs4:
                _vs4.settimeout(2.0); _vs4.connect(str(viewer_sock)); _vs4.sendall(b"CLIPBOARD_SET aGVsbG8=\nCLIPBOARD_SET !!!bad_b64!!!\nOPEN_HEAD\nUNKNOWN_CMD 1 2\n")
            time.sleep(0.05)
            conn.send(b"GHFR\x02\x00"); conn.send(struct.pack("<4sHHI", b"GHFR", 2, 99, 0)); time.sleep(0.1)
            assert viewer.poll() is None
            conn.close()
            srv.settimeout(4.0)
            conn2, _ = srv.accept(); conn2.settimeout(2.0)
            h2 = conn2.recv(256); assert struct.unpack_from("<4sHH", h2, 0) == (b"GHFR", 2, 1), "Viewer reconnect után nem küldött új GH_MSG_HELLO-t!"
            conn2.close()
            import json as _j9
            for _fcmd in (b"FOCUS_OUT\n", b"FOCUS_IN\n"):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _fs9:
                    _fs9.settimeout(2.0); _fs9.connect(str(run_dir / "focus.sock")); _fs9.sendall(_fcmd)
                time.sleep(0.08)
            _sf9 = run_dir / "status.json"
            for _ in range(40):
                if _sf9.is_file(): break
                time.sleep(0.05)
            assert _sf9.is_file(), "Élő daemon nem hozta létre a status.json-t!"
            _st9 = _j9.loads(_sf9.read_text(encoding="utf-8"))
            assert _st9.get("state") == "STOPPED" and _st9.get("focused") is True and _st9.get("ram_target_mib") == 8192 and _st9.get("ram_max_mib") == 49152, f"Hibás élő status.json: {_st9}"
            print("OK Élő Wayland viewer GHFR v2 + multi-head + reconnect teszt zöld!")
        finally:
            viewer.send_signal(signal.SIGTERM); viewer.wait(timeout=3)
            daemon_proc.send_signal(signal.SIGTERM)
            try: _dout, _ = daemon_proc.communicate(timeout=3)
            except subprocess.TimeoutExpired: daemon_proc.kill(); _dout, _ = daemon_proc.communicate()
            assert "Traceback" not in _dout, f"symbiont-host-daemon.py hiba élő futásban:\n{_dout}"
            if srv: srv.close()
        # 9b. Live --desktop --srgb CLI mód teszt headless Westonen (GHFR v2 HELLO + RING + SDR FRAME -> RELEASE)
        (gh_run / "frames.sock").unlink(missing_ok=True)
        srv_srgb = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        srv_srgb.bind(str(gh_run / "frames.sock")); srv_srgb.listen(1); srv_srgb.settimeout(4.0)
        v_srgb = subprocess.Popen([str(viewer_bin), "--desktop", "--srgb"], env=venv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            c_sr, _ = srv_srgb.accept(); c_sr.settimeout(3.0)
            h_sr = c_sr.recv(256)
            assert struct.unpack_from("<4sHH", h_sr, 0) == (b"GHFR", 2, 1), "--desktop --srgb HELLO hiba!"
            c_sr.recv(64)
            mfd_sr = os.memfd_create("gh-srgb-slot", 0); os.ftruncate(mfd_sr, 64 * 64 * 4)
            try:
                c_sr.sendmsg([struct.pack("<4sHHIIQ", b"GHFR", 2, 2, 1, 1, 0)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", mfd_sr))])
                c_sr.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 1, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
            finally: os.close(mfd_sr)
            got_rel = False
            for _ in range(10):
                rp = c_sr.recv(256)
                if len(rp) >= 8 and struct.unpack_from("<4sHH", rp, 0) == (b"GHFR", 2, 4):
                    got_rel = True; break
            assert got_rel and v_srgb.poll() is None, "--desktop --srgb módban nem érkezett GH_MSG_RELEASE!"
            c_sr.close()
            print("OK Élő Wayland viewer --desktop --srgb + CLIPBOARD_SET teszt zöld!")
        finally:
            v_srgb.send_signal(signal.SIGTERM)
            try: _sout, _ = v_srgb.communicate(timeout=3)
            except subprocess.TimeoutExpired: v_srgb.kill(); _sout, _ = v_srgb.communicate()
            assert "panicked" not in _sout.lower(), f"--desktop --srgb panic:\n{_sout}"
            srv_srgb.close()
    finally:
        weston.send_signal(signal.SIGTERM); weston.wait(timeout=3)
# 9d. Élő Headless Sway Wayland E2E teszt a release symbiont-wayland-viewer binárison
# (Valódi Wayland focus -> focus.sock + pointer/button/keyboard/clipboard/resize(4B)/close -> AF_VSOCK 15001)
with tempfile.TemporaryDirectory(prefix="symbiont-sway-e2e-") as stmp:
    import shutil as _shsw, threading as _thsw
    assert _shsw.which("sway") and _shsw.which("swaymsg") and _shsw.which("wl-copy") and _shsw.which("wtype"), "sway/wl-copy/wtype hiányzik!"
    subprocess.run(["sudo", "modprobe", "vsock_loopback"], capture_output=True)
    has_vloop = pathlib.Path("/sys/module/vsock_loopback").exists()
    assert has_vloop, "vsock_loopback nem elérhető — a Sway E2E input/clipboard/resize/close teszt nem hagyható ki!"
    sdir = pathlib.Path(stmp)
    sxdg, srun = sdir / "xdg", sdir / "symbiont"
    sgh = srun / "run"
    sxdg.mkdir(parents=True); sgh.mkdir(parents=True)
    os.chmod(sxdg, 0o700)
    sconf = sdir / "sway.conf"
    sconf.write_text(
        "output HEADLESS-1 resolution 1920x1080\n"
        "default_border none\n"
        'for_window [app_id=".*"] floating enable, move position 0 0\n',
        encoding="utf-8",
    )
    sway_ipc = sxdg / "sway-ipc.sock"
    senv = os.environ.copy()
    senv.update({
        "XDG_RUNTIME_DIR": str(sxdg),
        "WLR_BACKENDS": "headless",
        "WLR_RENDERER": "pixman",
        "WLR_LIBINPUT_NO_DEVICES": "1",
        "SWAYSOCK": str(sway_ipc),
    })
    sway = subprocess.Popen(["sway", "-c", str(sconf)], env=senv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        wdisp = None
        for _ in range(100):
            if sway.poll() is not None:
                raise RuntimeError(f"Headless Sway leállt indításkor (rc={sway.returncode}):\n{sway.stdout.read()}")
            cands = sorted(p.name for p in sxdg.glob("wayland-*") if not p.name.endswith(".lock"))
            if sway_ipc.exists() and cands:
                wdisp = cands[0]
                break
            time.sleep(0.05)
        assert wdisp and sway_ipc.exists(), "Headless Sway wayland/IPC socket nem jött létre!"
        senv["WAYLAND_DISPLAY"] = wdisp
        senv["SYMBIONT_RUN_DIR"] = str(srun)
        senv["SYMBIONT_VSOCK_CID"] = "1"
        senv["SYMBIONT_VSOCK_INPUT_PORT"] = "15001"
        senv["SYMBIONT_ALLOW_SHM_FALLBACK"] = "1"

        # Headless Sway alapból 0 input eszközzel indul (seat capabilities=0):
        # regisztrálunk egy virtuális keyboardot (wtype) és virtuális pointert (zwlr_virtual_pointer_v1),
        # hogy a seat0 meghirdesse a KEYBOARD|POINTER capability-t még a viewer csatlakozása előtt!
        def _open_wl_virtual_pointer(sock_path):
            def _ws(s):
                b = s.encode("utf-8") + b"\x00"
                return struct.pack("<I", len(b)) + b + b"\x00" * ((4 - len(b) % 4) % 4)
            def _wm(oid, op, pay=b""):
                return struct.pack("<II", oid, ((8 + len(pay)) << 16) | op) + pay
            ws = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            ws.settimeout(2.0)
            ws.connect(str(sock_path))
            ws.sendall(_wm(1, 1, struct.pack("<I", 2)) + _wm(1, 0, struct.pack("<I", 3)))
            rb, vp_name, done = bytearray(), None, False
            while not done:
                ch = ws.recv(4096)
                if not ch:
                    break
                rb.extend(ch)
                while len(rb) >= 8:
                    oid, szop = struct.unpack_from("<II", rb, 0)
                    sz, op = szop >> 16, szop & 0xFFFF
                    if len(rb) < sz:
                        break
                    body = bytes(rb[8:sz]); del rb[:sz]
                    if oid == 2 and op == 0 and len(body) >= 12:
                        gname, slen = struct.unpack_from("<II", body, 0)
                        iface = body[8:8 + max(0, slen - 1)].decode("utf-8", errors="ignore")
                        if iface == "zwlr_virtual_pointer_manager_v1":
                            vp_name = gname
                    elif oid == 3 and op == 0:
                        done = True
            assert vp_name is not None, "Sway nem hirdette a zwlr_virtual_pointer_manager_v1 protokollt!"
            ws.sendall(
                _wm(2, 0, struct.pack("<I", vp_name) + _ws("zwlr_virtual_pointer_manager_v1") + struct.pack("<II", 1, 4))
                + _wm(4, 0, struct.pack("<II", 0, 5))
                + _wm(1, 0, struct.pack("<I", 6))
            )
            ws.settimeout(0.5)
            try:
                ws.recv(4096)
            except socket.timeout:
                pass
            return ws

        vp_wl_sock = _open_wl_virtual_pointer(sxdg / wdisp)
        kbd_hold = subprocess.Popen(["wtype", "-s", "20000", "a"], env=senv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        import json as _jsw_seat
        seat_caps = 0
        for _ in range(40):
            sr = subprocess.run(["swaymsg", "-t", "get_seats"], env=senv, capture_output=True, text=True)
            if sr.returncode == 0 and sr.stdout.strip():
                seats = _jsw_seat.loads(sr.stdout)
                if seats:
                    seat_caps = int(seats[0].get("capabilities", 0))
                    if (seat_caps & 3) == 3:
                        break
            time.sleep(0.05)
        assert (seat_caps & 3) == 3, f"Headless Sway seat0 capabilities nem tartalmazza a POINTER|KEYBOARD biteket: {seat_caps}"

        focus_events = []
        focus_stop = _thsw.Event()
        fsrv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        fsrv.bind(str(srun / "focus.sock")); fsrv.listen(4); fsrv.settimeout(0.2)
        def _focus_loop():
            while not focus_stop.is_set():
                try: c, _ = fsrv.accept()
                except socket.timeout: continue
                except OSError: break
                def _fcli(sock_c):
                    sock_c.settimeout(0.2)
                    buf_f = b""
                    try:
                        while not focus_stop.is_set():
                            try: ch = sock_c.recv(1024)
                            except socket.timeout: continue
                            if not ch: break
                            buf_f += ch
                            while b"\n" in buf_f:
                                ln, buf_f = buf_f.split(b"\n", 1)
                                if ln.strip():
                                    focus_events.append(ln.decode(errors="ignore").strip())
                    except OSError:
                        pass
                    finally:
                        sock_c.close()
                _thsw.Thread(target=_fcli, args=(c,), daemon=True).start()
        _thsw.Thread(target=_focus_loop, daemon=True).start()

        parsed_pkts = []
        vs_stop = _thsw.Event()
        vs_connected = _thsw.Event()
        vsrv = None
        if has_vloop:
            vsrv = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
            vsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            vsrv.bind((socket.VMADDR_CID_ANY, 15001)); vsrv.listen(4); vsrv.settimeout(0.2)
            def _vsock_loop():
                while not vs_stop.is_set():
                    try: c, _ = vsrv.accept()
                    except socket.timeout: continue
                    except OSError: break
                    vs_connected.set()
                    def _vcli(sc):
                        sc.settimeout(0.2)
                        raw = bytearray()
                        try:
                            while not vs_stop.is_set():
                                try: ch = sc.recv(4096)
                                except socket.timeout: continue
                                if not ch: break
                                raw.extend(ch)
                                while len(raw) >= 64:
                                    hdr = struct.unpack_from("<BBBBHHii5dQ", raw, 0)
                                    et, val = hdr[0], hdr[6]
                                    need = 64 + (val if et in (13, 14) and 0 < val < 1048576 else 0)
                                    if len(raw) < need:
                                        break
                                    pay = bytes(raw[64:need])
                                    del raw[:need]
                                    parsed_pkts.append((hdr, pay))
                        except OSError:
                            pass
                        finally:
                            sc.close()
                    _thsw.Thread(target=_vcli, args=(c,), daemon=True).start()
            _thsw.Thread(target=_vsock_loop, daemon=True).start()

        ssrv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        ssrv.bind(str(sgh / "frames.sock")); ssrv.listen(1); ssrv.settimeout(5.0)
        sview = subprocess.Popen([str(viewer_bin)], env=senv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        wl_clip = None
        try:
            sconn, _ = ssrv.accept(); sconn.settimeout(3.0)
            assert struct.unpack_from("<4sHH", sconn.recv(256), 0) == (b"GHFR", 2, 1)
            sconn.recv(64)
            sconn.send(struct.pack("<4sHHII", b"GHFR", 2, 5, 0, 0))
            svsock = srun / "viewer.sock"
            for _ in range(60):
                if svsock.exists(): break
                time.sleep(0.05)
            assert svsock.exists(), "Sway viewer.sock nem jött létre!"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _sc:
                _sc.settimeout(2.0); _sc.connect(str(svsock))
                _sc.sendall(b"OPEN_HEAD 1 640 360 adobe-photoshop Photoshop\n")
            time.sleep(0.15)
            smfd = os.memfd_create("sway-gh-slot", 0); os.ftruncate(smfd, 64 * 64 * 4)
            try:
                sconn.sendmsg([struct.pack("<4sHHIIQ", b"GHFR", 2, 2, 1, 1, 0)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", smfd))])
                sconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 1, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
            finally:
                os.close(smfd)
            # Sway a front-bufferként megtartja az 1. wl_shm buffert (nincs azonnali wl_buffer.release / GH_MSG_RELEASE)
            time.sleep(0.1)

            def _swaymsg(*args):
                return subprocess.run(["swaymsg", *args], env=senv, capture_output=True, text=True, check=True)

            def _find_ps_node(node):
                if node.get("app_id") == "adobe-photoshop":
                    return node
                for ch in node.get("nodes", []) + node.get("floating_nodes", []):
                    res = _find_ps_node(ch)
                    if res:
                        return res
                return None

            ps_node = None
            _seq_9d = 1
            for _it in range(100):
                if sview.poll() is not None:
                    raise RuntimeError(f"Sway viewer leállt mapelés előtt (rc={sview.returncode}):\n{sview.stdout.read()}")
                ps_node = _find_ps_node(_jsw_seat.loads(_swaymsg("-t", "get_tree").stdout))
                if ps_node is not None:
                    break
                if _it % 4 == 3:
                    _seq_9d += 1
                    try:
                        sconn.setblocking(False)
                        try:
                            while sconn.recv(256):
                                pass
                        except BlockingIOError:
                            pass
                        sconn.setblocking(True); sconn.settimeout(3.0)
                        sconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, _seq_9d, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
                    except OSError:
                        pass
                time.sleep(0.05)
            assert ps_node is not None, f"Sway nem mapelte a symbiont-wayland-viewer ablakot! (sview_rc={sview.poll()}, sway_rc={sway.poll()}, frames_sent={_seq_9d})"
            _swaymsg('[app_id="adobe-photoshop"] floating enable, move position 0 0, focus')
            for _ in range(40):
                if "FOCUS_IN" in focus_events: break
                time.sleep(0.05)
            assert "FOCUS_IN" in focus_events, f"Valódi Sway fókusz nem küldött FOCUS_IN-t: {focus_events}"

            # Ablak pontos középpontja a Sway fából (nem tippelt koordináta)
            ps_node = _find_ps_node(_jsw_seat.loads(_swaymsg("-t", "get_tree").stdout)) or ps_node
            rect = ps_node.get("rect", {"x": 0, "y": 0, "width": 640, "height": 360})
            cx = max(2, int(rect["x"] + max(4, rect["width"]) // 2))
            cy = max(2, int(rect["y"] + max(4, rect["height"]) // 2))

            def _vp_wm(oid, op, pay=b""):
                return struct.pack("<II", oid, ((8 + len(pay)) << 16) | op) + pay
            _vp_ts = [100]
            def _vp_move_abs(px, py):
                _vp_ts[0] += 10
                vp_wl_sock.sendall(
                    _vp_wm(5, 1, struct.pack("<IIIII", _vp_ts[0], int(px), int(py), 1920, 1080))
                    + _vp_wm(5, 4)
                )
            def _vp_btn(btn, state):
                _vp_ts[0] += 10
                vp_wl_sock.sendall(
                    _vp_wm(5, 2, struct.pack("<III", _vp_ts[0], int(btn), int(state)))
                    + _vp_wm(5, 4)
                )
            def _vp_move_rel(dx, dy):
                _vp_ts[0] += 10
                vp_wl_sock.sendall(
                    _vp_wm(5, 0, struct.pack("<Iii", _vp_ts[0], int(dx * 256), int(dy * 256)))
                    + _vp_wm(5, 4)
                )
            def _vp_scroll(axis_id, val_px):
                _vp_ts[0] += 10
                vp_wl_sock.sendall(
                    _vp_wm(5, 5, struct.pack("<I", 0))
                    + _vp_wm(5, 3, struct.pack("<IIi", _vp_ts[0], int(axis_id), int(val_px * 256)))
                    + _vp_wm(5, 4)
                )

            assert has_vloop, "vsock_loopback kötelező az élő Sway AF_VSOCK 15001 input-teszthez!"
            if has_vloop:
                # Lazy AF_VSOCK 15001 kapcsolat felébresztése (az első csomag elindítja a háttér connectet)
                for _w in range(40):
                    _vp_move_abs(cx + (_w % 2), cy)
                    if vs_connected.wait(timeout=0.1):
                        break
                assert vs_connected.is_set(), f"Viewer nem csatlakozott az AF_VSOCK 15001 szerverhez (rect={rect})!"
                time.sleep(0.15)
                parsed_pkts.clear()

                # 1. Valódi zwlr_virtual_pointer_v1 mozgatás (abs + rel) + bal kattintás (MouseMoveAbs + MouseButton)
                _vp_move_abs(cx + 5, cy + 5)
                time.sleep(0.05)
                _pre_rel_n = len(parsed_pkts)
                _vp_move_rel(12, -8)
                for _ in range(30):
                    if any(h[0] in (1, 2) for h, _ in parsed_pkts[_pre_rel_n:]):
                        break
                    time.sleep(0.05)
                assert any(h[0] in (1, 2) for h, _ in parsed_pkts[_pre_rel_n:]), "zwlr_virtual_pointer_v1 relatív motion nem generált pointer eseményt!"
                _vp_btn(0x110, 1)
                time.sleep(0.05)
                _vp_btn(0x110, 0)
                for _ in range(40):
                    if (
                        any(h[0] == 1 for h, _ in parsed_pkts)
                        and any(h[0] == 3 and h[4] == 0x110 and h[6] == 1 for h, _ in parsed_pkts)
                        and any(h[0] == 3 and h[4] == 0x110 and h[6] == 0 for h, _ in parsed_pkts)
                    ):
                        break
                    time.sleep(0.05)

                # 2. Valódi Wayland billentyűleütés (wtype -> KeyboardKey down + up)
                subprocess.run(["wtype", "a"], env=senv, check=True, timeout=5)
                for _ in range(40):
                    if (
                        any(h[0] == 5 and h[4] > 0 and h[6] == 1 for h, _ in parsed_pkts)
                        and any(h[0] == 5 and h[4] > 0 and h[6] == 0 for h, _ in parsed_pkts)
                    ):
                        break
                    time.sleep(0.05)

                # 2b. Valódi Wayland görgetés (zwlr_virtual_pointer_v1 axis -> MouseScroll type=4)
                _vp_scroll(0, 15)
                for _ in range(40):
                    if any(h[0] == 4 and (abs(h[8]) > 0.0 or abs(h[9]) > 0.0) for h, _ in parsed_pkts):
                        break
                    time.sleep(0.05)

                # 3. Valódi Wayland clipboard (Host->Guest: wl-copy -> ClipboardSync, Guest->Host: CLIPBOARD_SET -> wl-paste)
                wl_clip = subprocess.Popen(["wl-copy", "--foreground", "--type", "text/plain", "SymbiontSwayClip"], env=senv)
                time.sleep(0.2)
                _swaymsg('[app_id="adobe-photoshop"] focus')
                for _ in range(60):
                    if any(h[0] == 14 and p == b"SymbiontSwayClip" for h, p in parsed_pkts): break
                    time.sleep(0.05)
                wl_clip.terminate()
                try: wl_clip.wait(timeout=2)
                except subprocess.TimeoutExpired: wl_clip.kill(); wl_clip.wait()
                wl_clip = None
                # Friss wlroots input serial a viewernek a set_selection()-höz
                _vp_btn(0x110, 1); time.sleep(0.03); _vp_btn(0x110, 0); time.sleep(0.05)
                import base64 as _b64sw
                _g2h_b64 = _b64sw.b64encode(b"SymbiontGuestToHostClip").decode("ascii")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _sc_cl:
                    _sc_cl.settimeout(2.0); _sc_cl.connect(str(svsock))
                    _sc_cl.sendall(f"CLIPBOARD_SET {_g2h_b64}\n".encode("ascii"))
                time.sleep(0.15)
                _wp_out = ""
                for _ in range(20):
                    _wpr = subprocess.run(["wl-paste", "--no-newline", "--type", "text/plain"], env=senv, capture_output=True, text=True, timeout=3)
                    if _wpr.returncode == 0 and _wpr.stdout == "SymbiontGuestToHostClip":
                        _wp_out = _wpr.stdout
                        break
                    time.sleep(0.05)
                assert _wp_out == "SymbiontGuestToHostClip", f"Guest->Host CLIPBOARD_SET -> wl-paste hiba: {_wp_out!r}"

                # 4. Valódi Wayland átméretezés (803x601 -> 200ms debounce + 4B align -> 800x600)
                _swaymsg('[app_id="adobe-photoshop"] resize set width 803 px height 601 px')
                for _ in range(40):
                    if any(h[0] == 12 and h[8] == 800.0 and h[9] == 600.0 for h, _ in parsed_pkts): break
                    time.sleep(0.05)

                # 5. Valódi Wayland ablakbezárás (xdg_toplevel.close -> DisplayClose code=1)
                _swaymsg('[app_id="adobe-photoshop"] kill')
                for _ in range(40):
                    if any(h[0] == 15 and h[4] == 1 for h, _ in parsed_pkts): break
                    time.sleep(0.05)

                ets = [h[0] for h, _ in parsed_pkts]
                assert any(h[0] == 1 and h[1] == 1 and 0.0 <= h[8] <= 1.0 and 0.0 <= h[9] <= 1.0 for h, _ in parsed_pkts), f"Hiányzó/hibás MouseMoveAbs(1, head=1, 0..1) Sway-ből: {[(h[0], h[1], h[8], h[9]) for h, _ in parsed_pkts if h[0] == 1]}, rect={rect}"
                assert any(h[0] == 3 and h[4] == 0x110 and h[6] == 1 for h, _ in parsed_pkts) and any(h[0] == 3 and h[4] == 0x110 and h[6] == 0 for h, _ in parsed_pkts), f"Hiányzó MouseButton(3) down/up: {parsed_pkts}"
                assert any(h[0] == 5 and h[4] > 0 and h[6] == 1 for h, _ in parsed_pkts) and any(h[0] == 5 and h[4] > 0 and h[6] == 0 for h, _ in parsed_pkts), f"Hiányzó KeyboardKey(5) down/up: {parsed_pkts}"
                assert any(h[0] == 4 and (abs(h[8]) > 0.0 or abs(h[9]) > 0.0) for h, _ in parsed_pkts), f"Hiányzó MouseScroll(4) Sway-ből: {parsed_pkts}"
                assert any(h[0] == 14 and p == b"SymbiontSwayClip" for h, p in parsed_pkts), f"Hiányzó ClipboardSync(14): {parsed_pkts}"
                assert any(h[0] == 12 and h[8] == 800.0 and h[9] == 600.0 for h, _ in parsed_pkts), f"Hiányzó 4B-aligned DisplayResize(12, 800x600): {[(h[0], h[8], h[9]) for h, _ in parsed_pkts if h[0] == 12]}"
                assert any(h[0] == 15 and h[4] == 1 for h, _ in parsed_pkts), f"Hiányzó DisplayClose(15, code=1): {parsed_pkts}"

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _sc2:
                _sc2.settimeout(2.0); _sc2.connect(str(svsock))
                _sc2.sendall(b"CLOSE_HEAD 1\n")
            for _ in range(40):
                if "FOCUS_OUT" in focus_events: break
                time.sleep(0.05)
            assert "FOCUS_OUT" in focus_events, f"CLOSE_HEAD 1 után nem érkezett FOCUS_OUT: {focus_events}"
            print(f"OK [9d] Élő Headless Sway Wayland E2E (focus={focus_events}, AF_VSOCK csomagok={len(parsed_pkts)}) zöld!")
        finally:
            if wl_clip and wl_clip.poll() is None:
                wl_clip.terminate()
                try: wl_clip.wait(timeout=2)
                except subprocess.TimeoutExpired: wl_clip.kill(); wl_clip.wait()
            focus_stop.set(); vs_stop.set()
            sview.send_signal(signal.SIGTERM)
            try: svout, _ = sview.communicate(timeout=3)
            except subprocess.TimeoutExpired: sview.kill(); svout, _ = sview.communicate()
            assert "panicked" not in svout.lower(), f"Sway viewer panic:\n{svout}"
            fsrv.close(); ssrv.close()
            if vsrv: vsrv.close()
    finally:
        if "kbd_hold" in locals() and kbd_hold.poll() is None:
            kbd_hold.terminate()
            try: kbd_hold.wait(timeout=2)
            except subprocess.TimeoutExpired: kbd_hold.kill(); kbd_hold.wait()
        if "vp_wl_sock" in locals():
            try: vp_wl_sock.close()
            except OSError: pass
        sway.send_signal(signal.SIGTERM)
        try: sway.wait(timeout=3)
        except subprocess.TimeoutExpired: sway.kill(); sway.wait()
# 9e. Élő Python Mock Wayland Compositor E2E a release symbiont-wayland-viewer binárison
# (wp_color_management_v1 SDR+PQ + zwp_tablet_manager_v2 TabletFrame=16 + wl_data_device DnD=13 + zwp_relative_pointer_v1)
with tempfile.TemporaryDirectory(prefix="symbiont-mock-wl-") as mtmp:
    import array as _armw, collections as _colmw, select as _selmw, threading as _thmw
    mdir = pathlib.Path(mtmp)
    mxdg, mrun = mdir / "xdg", mdir / "symbiont"
    mgh = mrun / "run"
    mxdg.mkdir(parents=True); mgh.mkdir(parents=True)
    os.chmod(mxdg, 0o700)

    def _wstr(s):
        b = s.encode("utf-8") + b"\x00"
        return struct.pack("<I", len(b)) + b + b"\x00" * ((4 - len(b) % 4) % 4)
    def _wmsg(oid, op, pay=b""):
        return struct.pack("<II", oid, ((8 + len(pay)) << 16) | op) + pay
    def _rstr(body, off):
        slen = struct.unpack_from("<I", body, off)[0]
        s = body[off + 4:off + 4 + max(0, slen - 1)].decode("utf-8", errors="ignore")
        return s, off + 4 + ((slen + 3) & ~3)

    wl_sock_path = mxdg / "wayland-mock0"
    wl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    wl_srv.bind(str(wl_sock_path)); wl_srv.listen(2); wl_srv.settimeout(0.2)

    mw_stop = _thmw.Event()
    mw_lock = _thmw.Lock()
    mw_state = {
        "cli": None, "objs": {1: ("wl_display", 1)}, "xdg_to_surf": {},
        "pending_buf": {}, "pending_cb": {}, "active_surf": None,
        "pointer_id": None, "rel_ptr_id": None, "data_dev_id": None, "data_dev_ver": 3,
        "tablet_seat_id": None, "tablet_id": 0xFF000000, "tool_id": 0xFF000001,
        "cm_bound": False, "cm_creators": {}, "cm_desc_map": {}, "cm_created": [], "cm_set": [], "cm_ops": [], "output_id": None, "surf_to_xdg_tl": {}, "surfs": [], "acked": 0, "acked_xdg": set(), "destroyed_toplevels": set(), "unknown_ops": [],
        "cursor_sets": [], "kbd_inhibitors": 0, "vp_src": [], "vp_dst": [], "offer_payloads": {}, "dnd_receives": 0, "ts": 100,
    }
    mw_surf_ev = _thmw.Event()
    mw_surf2_ev = _thmw.Event()
    mw_dnd_ev = _thmw.Event()

    def _mw_send(data):
        with mw_lock:
            c = mw_state["cli"]
            if c:
                c.sendall(data)

    def _mw_loop():
        cli = None
        while not mw_stop.is_set():
            try:
                cli, _ = wl_srv.accept()
                break
            except socket.timeout:
                continue
            except OSError:
                return
        if not cli:
            return
        cli.setblocking(False)
        with mw_lock:
            mw_state["cli"] = cli
        buf = bytearray()
        fdq = _colmw.deque()
        globals_list = [
            (1, "wl_compositor", 5), (2, "wl_shm", 1), (3, "wl_output", 4),
            (4, "wl_seat", 7), (5, "xdg_wm_base", 2), (6, "wl_data_device_manager", 3),
            (7, "wp_viewporter", 1), (8, "zwp_relative_pointer_manager_v1", 1),
            (9, "zwp_tablet_manager_v2", 1), (10, "wp_color_manager_v1", 1),
            (11, "zwp_keyboard_shortcuts_inhibit_manager_v1", 1),
            (12, "wl_subcompositor", 1), (13, "zwp_pointer_constraints_v1", 1),
        ]
        try:
            while not mw_stop.is_set():
                r, _, _ = _selmw.select([cli], [], [], 0.05)
                if not r:
                    continue
                try:
                    chunk, anc, _, _ = cli.recvmsg(8192, socket.CMSG_SPACE(256))
                except OSError:
                    break
                for lv, tp, cd in anc:
                    if lv == socket.SOL_SOCKET and tp == socket.SCM_RIGHTS:
                        ar = _armw.array("i")
                        ar.frombytes(cd[:len(cd) - len(cd) % ar.itemsize])
                        fdq.extend(ar)
                if not chunk:
                    break
                buf.extend(chunk)
                out = bytearray()
                while len(buf) >= 8:
                    oid, szop = struct.unpack_from("<II", buf, 0)
                    sz, op = szop >> 16, szop & 0xFFFF
                    if sz < 8 or len(buf) < sz:
                        break
                    body = bytes(buf[8:sz]); del buf[:sz]
                    iface, ver = mw_state["objs"].get(oid, ("unknown", 1))
                    if iface == "wl_display":
                        if op == 0 and len(body) >= 4:
                            cb = struct.unpack_from("<I", body, 0)[0]
                            out += _wmsg(cb, 0, struct.pack("<I", 0)) + _wmsg(1, 1, struct.pack("<I", cb))
                        elif op == 1 and len(body) >= 4:
                            rid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][rid] = ("wl_registry", 1)
                            for gn, gi, gv in globals_list:
                                out += _wmsg(rid, 0, struct.pack("<I", gn) + _wstr(gi) + struct.pack("<I", gv))
                    elif iface == "wl_registry" and op == 0 and len(body) >= 12:
                        _gn = struct.unpack_from("<I", body, 0)[0]
                        gi, off = _rstr(body, 4)
                        gv, nid = struct.unpack_from("<II", body, off)
                        mw_state["objs"][nid] = (gi, gv)
                        if gi == "wl_shm":
                            out += _wmsg(nid, 0, struct.pack("<I", 0)) + _wmsg(nid, 0, struct.pack("<I", 1))
                        elif gi == "wl_output":
                            mw_state["output_id"] = nid
                            out += _wmsg(nid, 0, struct.pack("<iiiii", 0, 0, 500, 280, 0) + _wstr("Symbiont") + _wstr("Mock") + struct.pack("<i", 0))
                            out += _wmsg(nid, 1, struct.pack("<Iiii", 1, 1920, 1080, 60000))
                            if gv >= 2: out += _wmsg(nid, 3, struct.pack("<i", 1))
                            if gv >= 4: out += _wmsg(nid, 4, _wstr("MOCK-1")) + _wmsg(nid, 5, _wstr("Mock Output"))
                            if gv >= 2: out += _wmsg(nid, 2)
                        elif gi == "wl_seat":
                            out += _wmsg(nid, 0, struct.pack("<I", 3))
                            if gv >= 2: out += _wmsg(nid, 1, _wstr("seat0"))
                        elif gi == "wp_color_manager_v1":
                            mw_state["cm_bound"] = True
                            for _it in (0, 1, 2, 3, 4): out += _wmsg(nid, 0, struct.pack("<I", _it))
                            for _ft in (0, 1, 2, 3, 4, 5, 6, 7): out += _wmsg(nid, 1, struct.pack("<I", _ft))
                            for _tf in (1, 2, 5, 9, 10, 11, 13): out += _wmsg(nid, 2, struct.pack("<I", _tf))
                            for _pr in (1, 6, 9): out += _wmsg(nid, 3, struct.pack("<I", _pr))
                            out += _wmsg(nid, 4)
                    elif iface == "wl_compositor":
                        nid = struct.unpack_from("<I", body, 0)[0]
                        mw_state["objs"][nid] = ("wl_surface" if op == 0 else "wl_region", ver)
                    elif iface == "wl_shm" and op == 0:
                        nid = struct.unpack_from("<I", body, 0)[0]
                        mw_state["objs"][nid] = ("wl_shm_pool", 1)
                        if fdq:
                            try: os.close(fdq.popleft())
                            except OSError: pass
                    elif iface == "wl_shm_pool":
                        if op == 0:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("wl_buffer", 1)
                        elif op == 1:
                            out += _wmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "wl_surface":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            mw_state["pending_buf"][oid] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 3 and len(body) >= 4:
                            mw_state["pending_cb"][oid] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 6:
                            if oid in mw_state["surf_to_xdg_tl"] and mw_state["surf_to_xdg_tl"][oid][0] not in mw_state["acked_xdg"]:
                                _xid, _tlid = mw_state["surf_to_xdg_tl"][oid]
                                if mw_state.get("output_id"):
                                    out += _wmsg(oid, 0, struct.pack("<I", mw_state["output_id"]))
                                out += _wmsg(_tlid, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _wmsg(_xid, 0, struct.pack("<I", 2))
                            cb = mw_state["pending_cb"].pop(oid, None)
                            if cb:
                                mw_state["ts"] += 16
                                out += _wmsg(cb, 0, struct.pack("<I", mw_state["ts"])) + _wmsg(1, 1, struct.pack("<I", cb))
                            bf = mw_state["pending_buf"].pop(oid, None)
                            if bf:
                                out += _wmsg(bf, 0)
                    elif iface == "xdg_wm_base":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1: mw_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("xdg_positioner", ver)
                        elif op == 2 and len(body) >= 8:
                            nid, sid = struct.unpack_from("<II", body, 0)
                            mw_state["objs"][nid] = ("xdg_surface", ver)
                            mw_state["xdg_to_surf"][nid] = sid
                    elif iface == "xdg_surface":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("xdg_toplevel", ver)
                            mw_state["active_surf"] = mw_state["xdg_to_surf"].get(oid)
                            if mw_state["active_surf"] and mw_state["output_id"]:
                                out += _wmsg(mw_state["active_surf"], 0, struct.pack("<I", mw_state["output_id"]))
                            if mw_state["active_surf"]:
                                mw_state["surfs"].append(mw_state["active_surf"])
                                mw_state["surf_to_xdg_tl"][mw_state["active_surf"]] = (oid, nid)
                            out += _wmsg(nid, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _wmsg(oid, 0, struct.pack("<I", 1))
                            mw_surf_ev.set()
                            if len(mw_state["surfs"]) >= 2:
                                mw_surf2_ev.set()
                        elif op == 4:
                            mw_state["acked"] += 1
                            mw_state["acked_xdg"].add(oid)
                    elif iface == "wl_seat":
                        if op == 0 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("wl_pointer", ver)
                            mw_state["pointer_id"] = nid
                        elif op == 1 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("wl_keyboard", ver)
                            mw_state["kbd_id"] = nid
                        elif op == 3:
                            out += _wmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "wl_data_device_manager":
                        nid = struct.unpack_from("<I", body, 0)[0]
                        if op == 0: mw_state["objs"][nid] = ("wl_data_source", ver)
                        elif op == 1:
                            mw_state["objs"][nid] = ("wl_data_device", ver)
                            mw_state["data_dev_id"] = nid
                            mw_state["data_dev_ver"] = ver
                    elif iface == "wl_data_offer":
                        if op == 1 and fdq:
                            _rfd = fdq.popleft()
                            try:
                                os.write(_rfd, mw_state["offer_payloads"].get(oid, b""))
                            finally:
                                try: os.close(_rfd)
                                except OSError: pass
                            mw_state["dnd_receives"] += 1
                            mw_dnd_ev.set()
                        elif op == 2:
                            out += _wmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "zwp_relative_pointer_manager_v1":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("zwp_relative_pointer_v1", 1)
                            mw_state["rel_ptr_id"] = nid
                    elif iface == "zwp_tablet_manager_v2":
                        if op == 0 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("zwp_tablet_seat_v2", 1)
                            mw_state["tablet_seat_id"] = nid
                            tid, tlid = mw_state["tablet_id"], mw_state["tool_id"]
                            mw_state["objs"][tid] = ("zwp_tablet_v2", 1)
                            mw_state["objs"][tlid] = ("zwp_tablet_tool_v2", 1)
                            out += _wmsg(nid, 0, struct.pack("<I", tid))
                            out += _wmsg(tid, 0, _wstr("Huion Mock Pen")) + _wmsg(tid, 1, struct.pack("<II", 0x256C, 0x006D)) + _wmsg(tid, 3)
                            out += _wmsg(nid, 1, struct.pack("<I", tlid))
                            out += _wmsg(tlid, 0, struct.pack("<I", 0x140)) + _wmsg(tlid, 3, struct.pack("<I", 1)) + _wmsg(tlid, 3, struct.pack("<I", 2)) + _wmsg(tlid, 4)
                        elif op == 1:
                            out += _wmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "wp_color_manager_v1":
                        a0 = struct.unpack_from("<I", body, 0)[0] if len(body) >= 4 else None
                        a1 = struct.unpack_from("<I", body, 4)[0] if len(body) >= 8 else None
                        mw_state["cm_ops"].append(("mgr", op, a0, a1))
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op in (1, 2, 3, 4, 5, 6) and a0 is not None:
                            nid = a1 if (op in (1, 2, 3) and a1 is not None and a0 in mw_state["objs"] and a1 not in mw_state["objs"]) else a0
                            cmap = {1: "wp_color_management_output_v1", 2: "wp_color_management_surface_v1", 3: "wp_color_management_surface_feedback_v1", 4: "wp_image_description_creator_icc_v1", 5: "wp_image_description_creator_params_v1", 6: "wp_image_description_v1"}
                            mw_state["objs"][nid] = (cmap[op], 1)
                            if op == 5: mw_state["cm_creators"][nid] = {}
                            elif op == 6:
                                mw_state["cm_created"].append({"scrgb": True})
                                out += _wmsg(nid, 1, struct.pack("<I", len(mw_state["cm_created"])))
                    elif iface == "wp_image_description_creator_params_v1":
                        if op == 0 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("wp_image_description_v1", 1)
                            _cd = dict(mw_state["cm_creators"].pop(oid, {}))
                            mw_state["cm_desc_map"][nid] = _cd
                            mw_state["cm_created"].append(_cd)
                            out += _wmsg(nid, 1, struct.pack("<I", len(mw_state["cm_created"]))) + _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            mw_state["cm_creators"].setdefault(oid, {})["tf"] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 3 and len(body) >= 4:
                            mw_state["cm_creators"].setdefault(oid, {})["primaries"] = struct.unpack_from("<I", body, 0)[0]
                    elif iface == "wp_color_management_surface_v1":
                        mw_state["cm_ops"].append(("surf", op, len(body)))
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 8:
                            mw_state["cm_set"].append(struct.unpack_from("<II", body, 0))
                    elif iface == "wp_viewporter":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4: mw_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wp_viewport", 1)
                    elif iface == "wp_viewport":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 16:
                            _vx, _vy, _vw, _vh = struct.unpack_from("<iiii", body, 0)
                            mw_state["vp_src"].append((oid, _vx / 256.0, _vy / 256.0, _vw / 256.0, _vh / 256.0))
                        elif op == 2 and len(body) >= 8:
                            mw_state["vp_dst"].append((oid, *struct.unpack_from("<ii", body, 0)))
                    elif iface == "zwp_keyboard_shortcuts_inhibit_manager_v1":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("zwp_keyboard_shortcuts_inhibitor_v1", 1)
                            mw_state["kbd_inhibitors"] += 1
                            out += _wmsg(nid, 0)
                    elif iface == "wl_pointer" and op == 0 and len(body) >= 16:
                        mw_state["cursor_sets"].append(struct.unpack_from("<IIii", body, 0))
                    elif iface == "zwp_pointer_constraints_v1":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op in (1, 2) and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            mw_state["objs"][nid] = ("zwp_locked_pointer_v1" if op == 1 else "zwp_confined_pointer_v1", 1)
                            out += _wmsg(nid, 0)
                    elif iface == "wl_subcompositor":
                        if op == 0: out += _wmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4: mw_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_subsurface", 1)
                    elif (iface in ("wl_buffer", "wl_keyboard", "wp_viewport", "xdg_toplevel", "zwp_relative_pointer_v1", "wp_image_description_v1", "zwp_tablet_v2", "zwp_tablet_seat_v2", "wl_region", "wl_subsurface", "zwp_locked_pointer_v1", "zwp_confined_pointer_v1", "zwp_keyboard_shortcuts_inhibitor_v1") and op == 0) or (iface in ("wl_pointer", "zwp_tablet_tool_v2") and op == 1):
                        if iface == "xdg_toplevel" and op == 0:
                            mw_state["destroyed_toplevels"].add(oid)
                        out += _wmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "unknown":
                        mw_state["unknown_ops"].append((oid, op, len(body)))
                if out:
                    _mw_send(bytes(out))
        finally:
            while fdq:
                try: os.close(fdq.popleft())
                except OSError: pass
            try: cli.close()
            except OSError: pass

    mw_thr = _thmw.Thread(target=_mw_loop, daemon=True); mw_thr.start()
    mw_pkts, mw_vs_stop, mw_vs_conn = [], _thmw.Event(), _thmw.Event()
    mw_vsrv = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    mw_vsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    mw_vsrv.bind((socket.VMADDR_CID_ANY, 15011)); mw_vsrv.listen(4); mw_vsrv.settimeout(0.2)
    def _mw_vsock():
        while not mw_vs_stop.is_set():
            try: c, _ = mw_vsrv.accept()
            except socket.timeout: continue
            except OSError: break
            mw_vs_conn.set()
            def _vrc(sc):
                sc.settimeout(0.2); raw = bytearray()
                try:
                    while not mw_vs_stop.is_set():
                        try: ch = sc.recv(4096)
                        except socket.timeout: continue
                        if not ch: break
                        raw.extend(ch)
                        while len(raw) >= 64:
                            hdr = struct.unpack_from("<BBBBHHii5dQ", raw, 0)
                            et, val = hdr[0], hdr[6]
                            need = 64 + (val if et in (13, 14) and 0 < val < 1048576 else 0)
                            if len(raw) < need: break
                            pay = bytes(raw[64:need]); del raw[:need]
                            mw_pkts.append((hdr, pay))
                except OSError: pass
                finally: sc.close()
            _thmw.Thread(target=_vrc, args=(c,), daemon=True).start()
    _thmw.Thread(target=_mw_vsock, daemon=True).start()

    mw_fsrv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    mw_fsrv.bind(str(mgh / "frames.sock")); mw_fsrv.listen(1); mw_fsrv.settimeout(5.0)
    menv = os.environ.copy()
    menv.update({
        "XDG_RUNTIME_DIR": str(mxdg), "WAYLAND_DISPLAY": "wayland-mock0",
        "SYMBIONT_RUN_DIR": str(mrun), "SYMBIONT_VSOCK_CID": "1",
        "SYMBIONT_VSOCK_INPUT_PORT": "15011", "SYMBIONT_ALLOW_SHM_FALLBACK": "1", "RUST_LOG": "debug",
    })
    mview = subprocess.Popen([str(viewer_bin)], env=menv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        mconn, _ = mw_fsrv.accept(); mconn.settimeout(3.0)
        assert struct.unpack_from("<4sHH", mconn.recv(256), 0) == (b"GHFR", 2, 1)
        mconn.recv(64)
        mconn.send(struct.pack("<4sHHII", b"GHFR", 2, 5, 0, 0))
        mvsock = mrun / "viewer.sock"
        for _ in range(60):
            if mvsock.exists(): break
            time.sleep(0.05)
        assert mvsock.exists(), "Mock Wayland viewer.sock nem jött létre!"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _ms:
            _ms.settimeout(2.0); _ms.connect(str(mvsock))
            _ms.sendall(b"OPEN_HEAD 1 640 360 adobe-photoshop Photoshop\n")
        assert mw_surf_ev.wait(timeout=4.0), "Viewer nem hozta létre az xdg_toplevel ablakot a mock Wayland szerveren!"

        # 1. wp_color_management_v1: SDR (DisplayP3) -> CICP ST.2084 PQ (transfer=16) tényleges profilváltás
        mmfd = os.memfd_create("mw-gh-slot", 0); os.ftruncate(mmfd, 64 * 64 * 4)
        try:
            mconn.sendmsg([struct.pack("<4sHHIIQ", b"GHFR", 2, 2, 1, 1, 0)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", mmfd))])
            mconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 1, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
            for _ in range(40):
                if len(mw_state["cm_set"]) >= 1:
                    break
                time.sleep(0.05)
            mconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 2, 64, 64, 256, 0, 0x34325258, 0, 9, 16, 0, 1))
        finally:
            os.close(mmfd)
        for _ in range(40):
            if len({x[0] for x in mw_state["cm_set"]}) >= 2:
                break
            time.sleep(0.05)
        assert mw_state["cm_bound"], "Viewer nem bindolta a wp_color_manager_v1 protokollt!"
        _applied_descs = [mw_state["cm_desc_map"].get(x[0]) for x in mw_state["cm_set"]]
        assert _applied_descs and _applied_descs[0] == {"primaries": 9, "tf": 2}, f"9e SDR profil nem DisplayP3+Gamma22 (primaries=9, tf=2): applied={_applied_descs}, map={mw_state['cm_desc_map']}"
        assert _applied_descs[-1] == {"primaries": 6, "tf": 11}, f"9e CICP transfer=16 profil nem BT.2020+ST2084_PQ (primaries=6, tf=11): applied={_applied_descs}, map={mw_state['cm_desc_map']}"

        # 2. Lazy AF_VSOCK 15001 ébresztés wl_pointer.enter + motion-nel
        surf_id, ptr_id = mw_state["active_surf"], mw_state["pointer_id"]
        assert surf_id and ptr_id, f"Hiányzó surface/pointer ID: {surf_id}/{ptr_id}"
        _mw_send(_wmsg(ptr_id, 0, struct.pack("<IIii", 10, surf_id, 100 * 256, 100 * 256)) + _wmsg(ptr_id, 5))
        for _i in range(40):
            _mw_send(_wmsg(ptr_id, 2, struct.pack("<Iii", 110 + _i * 10, (101 + (_i % 2)) * 256, 100 * 256)) + _wmsg(ptr_id, 5))
            if mw_vs_conn.wait(timeout=0.1):
                break
        assert mw_vs_conn.is_set(), "Mock Wayland viewer nem csatlakozott az AF_VSOCK 15001 szerverhez!"
        time.sleep(0.1)
        mw_pkts.clear()

        # 2b. GH_MSG_CURSOR_SHAPE (36B + SCM_RIGHTS memfd) + CURSOR_MOVE (21B show + hide) -> valódi wl_pointer.set_cursor
        _cmfd = os.memfd_create("gh-cur-9e", 0)
        try:
            os.write(_cmfd, bytes([0xFF] * (16 * 16 * 4)))
            mconn.sendmsg(
                [struct.pack("<4sHHIIIIIII", b"GHFR", 2, 7, 1, 16, 16, 16 * 4, 3, 5, 16 * 16 * 4)],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", _cmfd))],
            )
        finally:
            os.close(_cmfd)
        mconn.send(struct.pack("<4sHHiiBI", b"GHFR", 2, 8, 100, 100, 1, 200))
        for _ in range(30):
            if any(cs[1] != 0 and cs[2] == 3 and cs[3] == 5 for cs in mw_state["cursor_sets"]):
                break
            time.sleep(0.05)
        mconn.send(struct.pack("<4sHHiiBI", b"GHFR", 2, 8, 100, 100, 0, 200))
        for _ in range(30):
            if any(cs[1] == 0 for cs in mw_state["cursor_sets"]):
                break
            time.sleep(0.05)
        assert any(cs[1] != 0 and cs[2] == 3 and cs[3] == 5 for cs in mw_state["cursor_sets"]), f"9e wl_pointer.set_cursor hotspot=(3,5) hiányzik: {mw_state['cursor_sets']}"
        assert any(cs[1] == 0 for cs in mw_state["cursor_sets"]), f"9e wl_pointer.set_cursor hide (surface=0) hiányzik: {mw_state['cursor_sets']}"

        # 2c. 200ms resize debounce coalescing (703x501 -> 30ms -> 803x601 => csak 800x600 megy ki!)
        _x1, _tl1 = mw_state["surf_to_xdg_tl"][surf_id]
        _pre_rsz = len(mw_pkts)
        _mw_send(_wmsg(_tl1, 0, struct.pack("<iiII", 703, 501, 4, 4)) + _wmsg(_x1, 0, struct.pack("<I", 10)))
        time.sleep(0.03)
        _mw_send(_wmsg(_tl1, 0, struct.pack("<iiII", 803, 601, 4, 4)) + _wmsg(_x1, 0, struct.pack("<I", 11)))
        for _ in range(40):
            if any(h[0] == 12 and h[1] == 1 and h[8] == 800.0 and h[9] == 600.0 for h, _ in mw_pkts[_pre_rsz:]):
                break
            time.sleep(0.05)
        _rsz_ev = [(h[1], h[8], h[9]) for h, _ in mw_pkts[_pre_rsz:] if h[0] == 12]
        assert (1, 800.0, 600.0) in _rsz_ev and (1, 700.0, 500.0) not in _rsz_ev, f"9e 200ms resize debounce coalescing hiba: {_rsz_ev}"
        _mw_send(_wmsg(_tl1, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _wmsg(_x1, 0, struct.pack("<I", 12)))
        time.sleep(0.25)

        # 3. zwp_tablet_manager_v2 -> Huion TabletFrame (et=16: pontos coords, pressure=0.75, tilt=-12/+20 + pen-up)
        assert mw_state["tablet_seat_id"], "Viewer nem bindolta a zwp_tablet_manager_v2 protokollt!"
        tid, tlid = mw_state["tablet_id"], mw_state["tool_id"]
        _pre_tab = len(mw_pkts)
        _mw_send(
            _wmsg(tlid, 6, struct.pack("<III", 20, tid, surf_id))
            + _wmsg(tlid, 10, struct.pack("<ii", 320 * 256, 180 * 256))
            + _wmsg(tlid, 11, struct.pack("<I", 49152))
            + _wmsg(tlid, 13, struct.pack("<ii", -12 * 256, 20 * 256))
            + _wmsg(tlid, 8, struct.pack("<I", 21))
            + _wmsg(tlid, 18, struct.pack("<I", 500))
        )
        for _ in range(40):
            if any(h[0] == 16 and h[10] > 0.5 for h, _ in mw_pkts[_pre_tab:]):
                break
            time.sleep(0.05)
        _mw_send(_wmsg(tlid, 9) + _wmsg(tlid, 7) + _wmsg(tlid, 18, struct.pack("<I", 516)))
        for _ in range(30):
            if any(h[0] == 16 and h[10] == 0.0 for h, _ in mw_pkts[_pre_tab:]):
                break
            time.sleep(0.05)
        _tab_pkts = [h for h, _ in mw_pkts[_pre_tab:] if h[0] == 16]
        assert any(
            abs(h[8] - 0.5) < 0.02 and abs(h[9] - 0.5) < 0.02
            and abs(h[10] - 0.75) < 0.02 and abs(h[11] - (-12.0)) < 0.2 and abs(h[12] - 20.0) < 0.2
            for h in _tab_pkts
        ), f"Hiányzó/pontatlan TabletFrame(16) down: {_tab_pkts}"
        assert any(h[10] == 0.0 for h in _tab_pkts), f"Hiányzó TabletFrame(16) pen-up (pressure=0): {_tab_pkts}"

        # 4. wl_data_device Drag & Drop: mind a 6 VirtIO-FS útvonal (U:..Z:) + /etc/passwd & traversal tiltás
        dd_id = mw_state["data_dev_id"]
        assert dd_id, "Viewer nem hozott létre wl_data_device objektumot!"
        _dnd_cases = (
            (0xFF000002, b"file:///nitro/creative_projects/Teszt%20Projekt/a.psd\r\n", rb"Z:\Teszt Projekt\a.psd"),
            (0xFF000003, b"file:///nitro/render_cache/clip.mov\r\n", rb"Y:\clip.mov"),
            (0xFF000004, b"file:///nitro/adobe_scratch/tmp.raw\r\n", rb"X:\tmp.raw"),
            (0xFF000005, b"file:///nitro/win_apps/Adobe/app.exe\r\n", rb"W:\Adobe\app.exe"),
            (0xFF000006, b"file:///pool/creative_assets/tex.exr\r\n", rb"V:\tex.exr"),
            (0xFF000007, b"file:///nitro/win_appdata_static/lut.cube\r\n", rb"U:\lut.cube"),
            (0xFF000008, b"file:///etc/passwd\r\n", None),
            (0xFF000009, b"file:///nitro/creative_projects/../../etc/passwd\r\n", None),
        )
        for _off_id, _uri_bytes, _ in _dnd_cases:
            mw_state["objs"][_off_id] = ("wl_data_offer", mw_state["data_dev_ver"])
            mw_state["offer_payloads"][_off_id] = _uri_bytes
            mw_dnd_ev.clear()
            _dmsg = _wmsg(dd_id, 0, struct.pack("<I", _off_id)) + _wmsg(_off_id, 0, _wstr("text/uri-list"))
            if mw_state["data_dev_ver"] >= 3:
                _dmsg += _wmsg(_off_id, 1, struct.pack("<I", 3)) + _wmsg(_off_id, 2, struct.pack("<I", 1))
            _dmsg += _wmsg(dd_id, 1, struct.pack("<IIiiI", 30 + (_off_id & 0xF), surf_id, 120 * 256, 90 * 256, _off_id))
            _mw_send(_dmsg)
            time.sleep(0.03)
            _mw_send(_wmsg(dd_id, 4))
            mw_dnd_ev.wait(timeout=2.0)
            _mw_send(_wmsg(dd_id, 2))
            time.sleep(0.08)
        _dnd_got = [p for h, p in mw_pkts if h[0] == 13]
        for _, _, _exp_win in _dnd_cases:
            if _exp_win is not None:
                assert _exp_win in _dnd_got, f"Hiányzó DragDropPath(13) fordítás ({_exp_win!r}): {_dnd_got}"
        assert not any(b"passwd" in p.lower() or b".." in p for p in _dnd_got), f"Megosztáson kívüli/traversal DnD kiszivárgott: {_dnd_got}"

        # 5. BTN_MIDDLE (0x112) -> zwp_pointer_constraints_v1::lock_pointer + zwp_relative_pointer_v1 -> MouseMoveRel (et=2)
        _mw_send(_wmsg(ptr_id, 3, struct.pack("<IIII", 40, 600, 0x112, 1)) + _wmsg(ptr_id, 5))
        for _ in range(40):
            if mw_state["rel_ptr_id"]:
                break
            time.sleep(0.05)
        assert mw_state["rel_ptr_id"], "BTN_MIDDLE (0x112) után a viewer nem nyitotta meg a zwp_relative_pointer_v1 objektumot!"
        _rp_id = mw_state["rel_ptr_id"]
        _mw_send(_wmsg(_rp_id, 0, struct.pack("<IIiiii", 0, 700000, int(14.5 * 256), int(-6.25 * 256), int(14.5 * 256), int(-6.25 * 256))))
        for _ in range(30):
            if any(h[0] == 2 for h, _ in mw_pkts):
                break
            time.sleep(0.05)
        assert any(h[0] == 2 and abs(h[8] - 14.5) < 0.2 and abs(h[9] + 6.25) < 0.2 for h, _ in mw_pkts), f"Hiányzó/hibás MouseMoveRel(2): {[(h[0], h[8], h[9]) for h, _ in mw_pkts if h[0] == 2]}"
        _mw_send(_wmsg(ptr_id, 3, struct.pack("<IIII", 41, 650, 0x112, 0)) + _wmsg(ptr_id, 5))
        time.sleep(0.05)
        # 6. Multi-head DisplayId=2 pointer routing (OPEN_HEAD 2 -> wl_pointer.enter(surf2) -> MouseMoveAbs display_id=2)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _ms2:
            _ms2.settimeout(2.0); _ms2.connect(str(mvsock))
            _ms2.sendall(b"OPEN_HEAD 2 640 360 blender Blender\n")
        assert mw_surf2_ev.wait(timeout=4.0), "9e viewer nem hozta létre a 2. head (DisplayId=2) xdg_toplevel ablakát!"
        surf2_id = mw_state["surfs"][1]
        _pre_h2 = len(mw_pkts)
        _mw_send(
            _wmsg(ptr_id, 1, struct.pack("<II", 50, surf_id))
            + _wmsg(ptr_id, 0, struct.pack("<IIii", 51, surf2_id, 160 * 256, 90 * 256))
            + _wmsg(ptr_id, 5)
            + _wmsg(ptr_id, 2, struct.pack("<Iii", 800, 200 * 256, 110 * 256))
            + _wmsg(ptr_id, 5)
        )
        for _ in range(40):
            if any(h[0] == 1 and h[1] == 2 for h, _ in mw_pkts[_pre_h2:]):
                break
            time.sleep(0.05)
        assert any(h[0] == 1 and h[1] == 2 for h, _ in mw_pkts[_pre_h2:]), f"9e multi-head DisplayId=2 pointer routing hiba: {[(h[0], h[1]) for h, _ in mw_pkts[_pre_h2:]]}"
        mconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 3, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
        time.sleep(0.1)
        assert len(mw_state["vp_dst"]) >= 1, f"9e wp_viewport.set_destination nem érkezett: {mw_state['vp_dst']}"
        # 7. CLOSE_HEAD 2 -> 2. xdg_toplevel destroy + pointer visszairányítás DisplayId=1-re
        tl2_id = mw_state["surf_to_xdg_tl"][surf2_id][1]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _ms_cl2:
            _ms_cl2.settimeout(2.0); _ms_cl2.connect(str(mvsock))
            _ms_cl2.sendall(b"CLOSE_HEAD 2\n")
        for _ in range(40):
            if tl2_id in mw_state["destroyed_toplevels"]:
                break
            time.sleep(0.05)
        assert tl2_id in mw_state["destroyed_toplevels"], f"9e CLOSE_HEAD 2 nem semmisítette meg a 2. xdg_toplevel-t ({tl2_id}): {mw_state['destroyed_toplevels']}"
        _pre_h1 = len(mw_pkts)
        _mw_send(
            _wmsg(ptr_id, 0, struct.pack("<IIii", 60, surf_id, 140 * 256, 80 * 256))
            + _wmsg(ptr_id, 5)
            + _wmsg(ptr_id, 2, struct.pack("<Iii", 850, 150 * 256, 85 * 256))
            + _wmsg(ptr_id, 5)
        )
        for _ in range(40):
            if any(h[0] == 1 and h[1] == 1 for h, _ in mw_pkts[_pre_h1:]):
                break
            time.sleep(0.05)
        for _ in range(30):
            if mw_state.get("kbd_id"):
                break
            time.sleep(0.05)
        assert mw_state.get("kbd_id"), "9e viewer nem kért wl_keyboard objektumot!"
        _km = (
            b'xkb_keymap {\n'
            b'  xkb_keycodes "min" { minimum = 8; maximum = 255; <ESC> = 9; };\n'
            b'  xkb_types "min" { type "ONE_LEVEL" { modifiers = none; }; };\n'
            b'  xkb_compatibility "min" { interpret Any { action = NoAction(); }; };\n'
            b'  xkb_symbols "min" { key <ESC> { [ Escape ] }; };\n'
            b'};\n\x00'
        )
        _km_fd = os.memfd_create("mock-keymap", 0)
        try:
            os.write(_km_fd, _km)
            with mw_lock:
                mw_state["cli"].sendmsg(
                    [_wmsg(mw_state["kbd_id"], 0, struct.pack("<II", 1, len(_km)))],
                    [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", _km_fd))],
                )
        finally:
            os.close(_km_fd)
        _mw_send(_wmsg(mw_state["kbd_id"], 1, struct.pack("<III", 900, mw_state["surfs"][0], 0)))
        for _ in range(30):
            if mw_state["kbd_inhibitors"] >= 1:
                break
            time.sleep(0.05)
        assert mw_state["kbd_inhibitors"] >= 1, f"9e zwp_keyboard_shortcuts_inhibitor_v1 nem aktiválódott: {mw_state['kbd_inhibitors']}"
        assert any(h[0] == 1 and h[1] == 1 for h, _ in mw_pkts[_pre_h1:]), f"9e CLOSE_HEAD 2 után a head 1 pointer routing megszakadt: {[(h[0], h[1]) for h, _ in mw_pkts[_pre_h1:]]}"
        print(f"OK [9e] Mock Wayland E2E zöld (color_created={mw_state['cm_created']}, color_set={len(mw_state['cm_set'])}, kbd_inhib={mw_state['kbd_inhibitors']}, tablet=OK, dnd=OK, head2_routing+close=OK, rel_ptr={bool(mw_state['rel_ptr_id'])})!")
    finally:
        mview.send_signal(signal.SIGTERM)
        try: mvout, _ = mview.communicate(timeout=3)
        except subprocess.TimeoutExpired: mview.kill(); mvout, _ = mview.communicate()
        mw_stop.set(); mw_vs_stop.set()
        if mvout.strip(): print("--- [9e viewer log] ---\n" + mvout[-2000:])
        assert "panicked" not in mvout.lower(), f"Mock Wayland viewer panic:\n{mvout}"
        mw_fsrv.close(); mw_vsrv.close(); wl_srv.close()
        mw_thr.join(timeout=2)
# 9f. Élő Mock Wayland zwp_linux_dmabuf_v1 import-út teszt (SYMBIONT_ALLOW_SHM_FALLBACK=0)
with tempfile.TemporaryDirectory(prefix="symbiont-mock-dmabuf-") as dtmp:
    import array as _ardm, collections as _coldm, select as _seldm, threading as _thdm
    ddir = pathlib.Path(dtmp)
    dxdg, drun = ddir / "xdg", ddir / "symbiont"
    dgh = drun / "run"
    dxdg.mkdir(parents=True); dgh.mkdir(parents=True)
    os.chmod(dxdg, 0o700)

    def _dwstr(s):
        b = s.encode("utf-8") + b"\x00"
        return struct.pack("<I", len(b)) + b + b"\x00" * ((4 - len(b) % 4) % 4)
    def _dwmsg(oid, op, pay=b""):
        return struct.pack("<II", oid, ((8 + len(pay)) << 16) | op) + pay
    def _drstr(body, off):
        slen = struct.unpack_from("<I", body, off)[0]
        s = body[off + 4:off + 4 + max(0, slen - 1)].decode("utf-8", errors="ignore")
        return s, off + 4 + ((slen + 3) & ~3)

    dwl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dwl_srv.bind(str(dxdg / "wayland-dmabuf0")); dwl_srv.listen(2); dwl_srv.settimeout(0.2)
    dm_stop = _thdm.Event()
    dm_surf_ev = _thdm.Event()
    dm_state = {
        "objs": {1: ("wl_display", 1)}, "xdg_to_surf": {}, "surf_to_xdg_tl": {},
        "pending_buf": {}, "pending_cb": {}, "acked": 0, "ts": 100, "srv_id": 0xFF000000,
        "dmabuf_bound": False, "dmabuf_adds": [], "dmabuf_created": [], "dmabuf_attached": 0,
        "dmabuf_buf_ids": set(), "shm_pools": 0,
    }

    def _dm_loop():
        cli = None
        while not dm_stop.is_set():
            try: cli, _ = dwl_srv.accept(); break
            except socket.timeout: continue
            except OSError: return
        if not cli: return
        cli.setblocking(False)
        buf, fdq = bytearray(), _coldm.deque()
        glist = [
            (1, "wl_compositor", 5), (2, "wl_shm", 1), (3, "wl_output", 4),
            (4, "wl_seat", 7), (5, "xdg_wm_base", 2), (6, "wp_viewporter", 1),
            (7, "zwp_linux_dmabuf_v1", 3), (8, "wl_subcompositor", 1),
        ]
        try:
            while not dm_stop.is_set():
                r, _, _ = _seldm.select([cli], [], [], 0.05)
                if not r: continue
                try: chunk, anc, _, _ = cli.recvmsg(8192, socket.CMSG_SPACE(256))
                except OSError: break
                for lv, tp, cd in anc:
                    if lv == socket.SOL_SOCKET and tp == socket.SCM_RIGHTS:
                        ar = _ardm.array("i"); ar.frombytes(cd[:len(cd) - len(cd) % ar.itemsize]); fdq.extend(ar)
                if not chunk: break
                buf.extend(chunk)
                out = bytearray()
                while len(buf) >= 8:
                    oid, szop = struct.unpack_from("<II", buf, 0)
                    sz, op = szop >> 16, szop & 0xFFFF
                    if sz < 8 or len(buf) < sz: break
                    body = bytes(buf[8:sz]); del buf[:sz]
                    iface, ver = dm_state["objs"].get(oid, ("unknown", 1))
                    if iface == "wl_display":
                        if op == 0 and len(body) >= 4:
                            cb = struct.unpack_from("<I", body, 0)[0]
                            out += _dwmsg(cb, 0, struct.pack("<I", 0)) + _dwmsg(1, 1, struct.pack("<I", cb))
                        elif op == 1 and len(body) >= 4:
                            rid = struct.unpack_from("<I", body, 0)[0]
                            dm_state["objs"][rid] = ("wl_registry", 1)
                            for gn, gi, gv in glist:
                                out += _dwmsg(rid, 0, struct.pack("<I", gn) + _dwstr(gi) + struct.pack("<I", gv))
                    elif iface == "wl_registry" and op == 0 and len(body) >= 12:
                        gi, off = _drstr(body, 4)
                        gv, nid = struct.unpack_from("<II", body, off)
                        dm_state["objs"][nid] = (gi, gv)
                        if gi == "wl_shm":
                            out += _dwmsg(nid, 0, struct.pack("<I", 0)) + _dwmsg(nid, 0, struct.pack("<I", 1))
                        elif gi == "wl_output":
                            out += _dwmsg(nid, 0, struct.pack("<iiiii", 0, 0, 500, 280, 0) + _dwstr("Symbiont") + _dwstr("DmaBuf") + struct.pack("<i", 0))
                            out += _dwmsg(nid, 1, struct.pack("<Iiii", 1, 1920, 1080, 60000))
                            if gv >= 2: out += _dwmsg(nid, 3, struct.pack("<i", 1)) + _dwmsg(nid, 2)
                        elif gi == "wl_seat":
                            out += _dwmsg(nid, 0, struct.pack("<I", 0))
                        elif gi == "zwp_linux_dmabuf_v1":
                            dm_state["dmabuf_bound"] = True
                            out += _dwmsg(nid, 0, struct.pack("<I", 0x34325258))
                            if gv >= 3:
                                out += _dwmsg(nid, 1, struct.pack("<III", 0x34325258, 0, 0))
                                out += _dwmsg(nid, 1, struct.pack("<III", 0x34325258, 0x03000000, 0x00000010))
                                out += _dwmsg(nid, 1, struct.pack("<III", 0x34325258, 0x03000000, 0x00000020))
                                out += _dwmsg(nid, 1, struct.pack("<III", 0x34325258, 0x00FFFFFF, 0xFFFFFFFF))
                    elif iface == "wl_compositor":
                        dm_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_surface" if op == 0 else "wl_region", ver)
                    elif iface == "wl_shm" and op == 0:
                        dm_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_shm_pool", 1)
                        dm_state["shm_pools"] += 1
                        if fdq:
                            try: os.close(fdq.popleft())
                            except OSError: pass
                    elif iface == "wl_shm_pool":
                        if op == 0: dm_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_buffer", 1)
                        elif op == 1: out += _dwmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "zwp_linux_dmabuf_v1":
                        if op == 0: out += _dwmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            dm_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("zwp_linux_buffer_params_v1", ver)
                    elif iface == "zwp_linux_buffer_params_v1":
                        if op == 0: out += _dwmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 20:
                            has_fd = bool(fdq)
                            if fdq:
                                try: os.close(fdq.popleft())
                                except OSError: pass
                            pidx, off_b, strd, mhi, mlo = struct.unpack_from("<IIIII", body, 0)
                            dm_state["dmabuf_adds"].append((has_fd, pidx, off_b, strd, mhi, mlo))
                        elif op == 2 and len(body) >= 16:
                            w, h, fmt, fl = struct.unpack_from("<iiII", body, 0)
                            bid = dm_state["srv_id"]; dm_state["srv_id"] += 1
                            dm_state["objs"][bid] = ("wl_buffer", 1)
                            dm_state["dmabuf_buf_ids"].add(bid)
                            dm_state["dmabuf_created"].append(("create", bid, w, h, fmt))
                            out += _dwmsg(oid, 0, struct.pack("<I", bid))
                        elif op == 3 and len(body) >= 20:
                            bid, w, h, fmt, fl = struct.unpack_from("<IiiII", body, 0)
                            dm_state["objs"][bid] = ("wl_buffer", 1)
                            dm_state["dmabuf_buf_ids"].add(bid)
                            dm_state["dmabuf_created"].append(("create_immed", bid, w, h, fmt))
                            if dm_state["dmabuf_adds"] and dm_state["dmabuf_adds"][-1][4:6] == (0x03000000, 0x00000020):
                                dm_state["dmabuf_reimport"] = dm_state.get("dmabuf_reimport", 0) + 1
                    elif iface == "wl_surface":
                        if op == 0: out += _dwmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            bid = struct.unpack_from("<I", body, 0)[0]
                            dm_state["pending_buf"][oid] = bid
                            if bid in dm_state["dmabuf_buf_ids"]:
                                dm_state["dmabuf_attached"] += 1
                        elif op == 3 and len(body) >= 4:
                            dm_state["pending_cb"][oid] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 6:
                            if oid in dm_state["surf_to_xdg_tl"] and dm_state["acked"] == 0:
                                _xid, _tlid = dm_state["surf_to_xdg_tl"][oid]
                                out += _dwmsg(_tlid, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _dwmsg(_xid, 0, struct.pack("<I", 2))
                            cb = dm_state["pending_cb"].pop(oid, None)
                            if cb:
                                dm_state["ts"] += 16
                                out += _dwmsg(cb, 0, struct.pack("<I", dm_state["ts"])) + _dwmsg(1, 1, struct.pack("<I", cb))
                            bf = dm_state["pending_buf"].pop(oid, None)
                            if bf: out += _dwmsg(bf, 0)
                    elif iface == "xdg_wm_base":
                        if op == 0: out += _dwmsg(1, 1, struct.pack("<I", oid))
                        elif op == 2 and len(body) >= 8:
                            nid, sid = struct.unpack_from("<II", body, 0)
                            dm_state["objs"][nid] = ("xdg_surface", ver)
                            dm_state["xdg_to_surf"][nid] = sid
                    elif iface == "xdg_surface":
                        if op == 0: out += _dwmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            dm_state["objs"][nid] = ("xdg_toplevel", ver)
                            sid = dm_state["xdg_to_surf"].get(oid)
                            if sid: dm_state["surf_to_xdg_tl"][sid] = (oid, nid)
                            out += _dwmsg(nid, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _dwmsg(oid, 0, struct.pack("<I", 1))
                            dm_surf_ev.set()
                        elif op == 4:
                            dm_state["acked"] += 1
                    elif iface == "wp_viewporter" and op == 1 and len(body) >= 4:
                        dm_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wp_viewport", 1)
                    elif iface in ("wl_buffer", "wp_viewport", "xdg_toplevel", "wl_region", "wl_subsurface") and op == 0:
                        out += _dwmsg(1, 1, struct.pack("<I", oid))
                if out: cli.sendall(bytes(out))
        finally:
            while fdq:
                try: os.close(fdq.popleft())
                except OSError: pass
            try: cli.close()
            except OSError: pass

    dm_thr = _thdm.Thread(target=_dm_loop, daemon=True); dm_thr.start()
    dm_fsrv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    dm_fsrv.bind(str(dgh / "frames.sock")); dm_fsrv.listen(1); dm_fsrv.settimeout(5.0)
    denv = os.environ.copy()
    denv.update({"XDG_RUNTIME_DIR": str(dxdg), "WAYLAND_DISPLAY": "wayland-dmabuf0", "SYMBIONT_RUN_DIR": str(drun), "SYMBIONT_ALLOW_SHM_FALLBACK": "0"})
    dview = subprocess.Popen([str(viewer_bin)], env=denv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        dconn, _ = dm_fsrv.accept(); dconn.settimeout(3.0)
        assert struct.unpack_from("<4sHH", dconn.recv(256), 0) == (b"GHFR", 2, 1)
        dconn.recv(64)
        dconn.send(struct.pack("<4sHHII", b"GHFR", 2, 5, 0, 0))
        dvsock = drun / "viewer.sock"
        for _ in range(60):
            if dvsock.exists(): break
            time.sleep(0.05)
        assert dvsock.exists(), "9f dmabuf viewer.sock nem jött létre!"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _ds:
            _ds.settimeout(2.0); _ds.connect(str(dvsock))
            _ds.sendall(b"OPEN_HEAD 1 640 360 adobe-photoshop Photoshop\n")
        assert dm_surf_ev.wait(timeout=4.0), "9f viewer nem hozta létre az ablakot!"
        dmfd0 = os.memfd_create("dmabuf-mock-s0", 0); os.ftruncate(dmfd0, 64 * 64 * 4)
        dmfd1 = os.memfd_create("dmabuf-mock-s1", 0); os.ftruncate(dmfd1, 64 * 64 * 4)
        rel_slots = set()
        try:
            dconn.sendmsg([struct.pack("<4sHHIIQ", b"GHFR", 2, 2, 1, 2, 64 * 64 * 4)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("ii", dmfd0, dmfd1))])
            dconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 1, 64, 64, 256, 0, 0x34325258, 0, 0, 0, 0, 0))
            for _ in range(12):
                rp = dconn.recv(256)
                if len(rp) >= 16 and struct.unpack_from("<4sHHII", rp, 0) == (b"GHFR", 2, 4, 1, 0):
                    rel_slots.add(0); break
            dconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 1, 2, 64, 64, 256, 0, 0x34325258, 0x0300000000000010, 0, 0, 0, 0))
            for _ in range(12):
                rp = dconn.recv(256)
                if len(rp) >= 16 and struct.unpack_from("<4sHHII", rp, 0) == (b"GHFR", 2, 4, 1, 1):
                    rel_slots.add(1); break
        finally:
            os.close(dmfd0); os.close(dmfd1)
        assert dm_state["dmabuf_bound"], "9f viewer nem bindolta a zwp_linux_dmabuf_v1 protokollt!"
        assert (True, 0, 0, 256, 0, 0) in dm_state["dmabuf_adds"], f"9f slot0 linear add hibás: {dm_state['dmabuf_adds']}"
        assert (True, 0, 0, 256, 0x03000000, 0x00000010) in dm_state["dmabuf_adds"], f"9f slot1 64-bit modifier hi/lo eltérés: {dm_state['dmabuf_adds']}"
        assert any(c[2:] == (64, 64, 0x34325258) for c in dm_state["dmabuf_created"]), f"9f dma-buf wl_buffer méret/formátum eltérés (elvárt 64x64 XR24): {dm_state['dmabuf_created']}"
        assert dm_state["dmabuf_attached"] >= 2 and rel_slots == {0, 1}, f"9f multi-slot dma-buf attach/release hiányos: attached={dm_state['dmabuf_attached']}, rel_slots={rel_slots}"
        assert dm_state["shm_pools"] == 0, f"9f SHM_FALLBACK=0 mellett tilos wl_shm_pool létrehozása: {dm_state['shm_pools']}"
        dconn.send(struct.pack("<4sHHIIQIIIQIQ4B", b"GHFR", 2, 3, 1, 0, 3, 64, 64, 256, 0, 0x34325258, 0x0300000000000020, 0, 0, 0, 0))
        for _ in range(30):
            if dm_state.get("dmabuf_reimport", 0) >= 1:
                break
            time.sleep(0.05)
        assert dm_state.get("dmabuf_reimport", 0) >= 1, f"9f modifier-váltásos create_immed re-import nem futott le: {dm_state['dmabuf_adds']}"
        assert dview.poll() is None, f"9f viewer összeomlott modifier-váltás után (rc={dview.returncode})"
        assert dm_state["shm_pools"] == 0, f"9f re-import után sem keletkezhet wl_shm_pool: {dm_state['shm_pools']}"
        print(f"OK [9f] Mock Wayland zwp_linux_dmabuf_v1 import-út (SHM_FALLBACK=0, negatív failed=OK, adds={len(dm_state['dmabuf_adds'])}, created={dm_state['dmabuf_created']}, attached={dm_state['dmabuf_attached']}) zöld!")
    finally:
        dview.send_signal(signal.SIGTERM)
        try: dvout, _ = dview.communicate(timeout=3)
        except subprocess.TimeoutExpired: dview.kill(); dvout, _ = dview.communicate()
        dm_stop.set()
        assert "panicked" not in dvout.lower(), f"9f dmabuf viewer panic:\n{dvout}"
        dm_fsrv.close(); dwl_srv.close(); dm_thr.join(timeout=2)
# 9g. Élő Mock Wayland --srgb + wp_color_management_v1 profil-ellenőrzés (sRGB primaries=1, tf=9 != DisplayP3)
with tempfile.TemporaryDirectory(prefix="symbiont-mock-srgb-") as srtmp:
    import array as _arsr, collections as _colsr, select as _selsr, threading as _thsr
    srdir = pathlib.Path(srtmp)
    srxdg, srrun = srdir / "xdg", srdir / "symbiont"
    srgh = srrun / "run"
    srxdg.mkdir(parents=True); srgh.mkdir(parents=True)
    os.chmod(srxdg, 0o700)

    def _swstr(s):
        b = s.encode("utf-8") + b"\x00"
        return struct.pack("<I", len(b)) + b + b"\x00" * ((4 - len(b) % 4) % 4)
    def _swmsg(oid, op, pay=b""):
        return struct.pack("<II", oid, ((8 + len(pay)) << 16) | op) + pay
    def _srstr(body, off):
        slen = struct.unpack_from("<I", body, off)[0]
        s = body[off + 4:off + 4 + max(0, slen - 1)].decode("utf-8", errors="ignore")
        return s, off + 4 + ((slen + 3) & ~3)

    swl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    swl_srv.bind(str(srxdg / "wayland-srgb0")); swl_srv.listen(2); swl_srv.settimeout(0.2)
    sr_stop, sr_surf_ev = _thsr.Event(), _thsr.Event()
    sr_state = {
        "objs": {1: ("wl_display", 1)}, "xdg_to_surf": {}, "surf_to_xdg_tl": {},
        "pending_buf": {}, "pending_cb": {}, "acked_xdg": set(), "ts": 100,
        "cm_creators": {}, "cm_desc_map": {}, "cm_set": [],
    }

    def _sr_loop():
        cli = None
        while not sr_stop.is_set():
            try: cli, _ = swl_srv.accept(); break
            except socket.timeout: continue
            except OSError: return
        if not cli: return
        cli.setblocking(False)
        buf, fdq = bytearray(), _colsr.deque()
        glist = [
            (1, "wl_compositor", 5), (2, "wl_shm", 1), (3, "wl_output", 4),
            (4, "wl_seat", 7), (5, "xdg_wm_base", 2), (6, "wp_viewporter", 1),
            (7, "wp_color_manager_v1", 1), (8, "wl_subcompositor", 1),
        ]
        try:
            while not sr_stop.is_set():
                r, _, _ = _selsr.select([cli], [], [], 0.05)
                if not r: continue
                try: chunk, anc, _, _ = cli.recvmsg(8192, socket.CMSG_SPACE(256))
                except OSError: break
                for lv, tp, cd in anc:
                    if lv == socket.SOL_SOCKET and tp == socket.SCM_RIGHTS:
                        ar = _arsr.array("i"); ar.frombytes(cd[:len(cd) - len(cd) % ar.itemsize]); fdq.extend(ar)
                if not chunk: break
                buf.extend(chunk)
                out = bytearray()
                while len(buf) >= 8:
                    oid, szop = struct.unpack_from("<II", buf, 0)
                    sz, op = szop >> 16, szop & 0xFFFF
                    if sz < 8 or len(buf) < sz: break
                    body = bytes(buf[8:sz]); del buf[:sz]
                    iface, ver = sr_state["objs"].get(oid, ("unknown", 1))
                    if iface == "wl_display":
                        if op == 0 and len(body) >= 4:
                            cb = struct.unpack_from("<I", body, 0)[0]
                            out += _swmsg(cb, 0, struct.pack("<I", 0)) + _swmsg(1, 1, struct.pack("<I", cb))
                        elif op == 1 and len(body) >= 4:
                            rid = struct.unpack_from("<I", body, 0)[0]
                            sr_state["objs"][rid] = ("wl_registry", 1)
                            for gn, gi, gv in glist:
                                out += _swmsg(rid, 0, struct.pack("<I", gn) + _swstr(gi) + struct.pack("<I", gv))
                    elif iface == "wl_registry" and op == 0 and len(body) >= 12:
                        gi, off = _srstr(body, 4)
                        gv, nid = struct.unpack_from("<II", body, off)
                        sr_state["objs"][nid] = (gi, gv)
                        if gi == "wl_shm":
                            out += _swmsg(nid, 0, struct.pack("<I", 0)) + _swmsg(nid, 0, struct.pack("<I", 1))
                        elif gi == "wl_output":
                            out += _swmsg(nid, 0, struct.pack("<iiiii", 0, 0, 500, 280, 0) + _swstr("Symbiont") + _swstr("sRGB") + struct.pack("<i", 0))
                            out += _swmsg(nid, 1, struct.pack("<Iiii", 1, 1920, 1080, 60000))
                            if gv >= 2: out += _swmsg(nid, 3, struct.pack("<i", 1)) + _swmsg(nid, 2)
                        elif gi == "wl_seat":
                            out += _swmsg(nid, 0, struct.pack("<I", 0))
                        elif gi == "wp_color_manager_v1":
                            for _it in (0, 1, 2, 3, 4): out += _swmsg(nid, 0, struct.pack("<I", _it))
                            for _ft in (0, 1, 2, 3, 4, 5, 6, 7): out += _swmsg(nid, 1, struct.pack("<I", _ft))
                            for _tf in (1, 2, 5, 9, 10, 11, 13): out += _swmsg(nid, 2, struct.pack("<I", _tf))
                            for _pr in (1, 6, 9): out += _swmsg(nid, 3, struct.pack("<I", _pr))
                            out += _swmsg(nid, 4)
                    elif iface == "wl_compositor":
                        sr_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_surface" if op == 0 else "wl_region", ver)
                    elif iface == "wl_shm" and op == 0:
                        sr_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_shm_pool", 1)
                        if fdq:
                            try: os.close(fdq.popleft())
                            except OSError: pass
                    elif iface == "wl_shm_pool":
                        if op == 0: sr_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wl_buffer", 1)
                        elif op == 1: out += _swmsg(1, 1, struct.pack("<I", oid))
                    elif iface == "wl_surface":
                        if op == 0: out += _swmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4: sr_state["pending_buf"][oid] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 3 and len(body) >= 4: sr_state["pending_cb"][oid] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 6:
                            if oid in sr_state["surf_to_xdg_tl"] and sr_state["surf_to_xdg_tl"][oid][0] not in sr_state["acked_xdg"]:
                                _xid, _tlid = sr_state["surf_to_xdg_tl"][oid]
                                out += _swmsg(_tlid, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _swmsg(_xid, 0, struct.pack("<I", 2))
                            cb = sr_state["pending_cb"].pop(oid, None)
                            if cb:
                                sr_state["ts"] += 16
                                out += _swmsg(cb, 0, struct.pack("<I", sr_state["ts"])) + _swmsg(1, 1, struct.pack("<I", cb))
                            bf = sr_state["pending_buf"].pop(oid, None)
                            if bf: out += _swmsg(bf, 0)
                    elif iface == "xdg_wm_base":
                        if op == 0: out += _swmsg(1, 1, struct.pack("<I", oid))
                        elif op == 2 and len(body) >= 8:
                            nid, sid = struct.unpack_from("<II", body, 0)
                            sr_state["objs"][nid] = ("xdg_surface", ver)
                            sr_state["xdg_to_surf"][nid] = sid
                    elif iface == "xdg_surface":
                        if op == 0: out += _swmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            sr_state["objs"][nid] = ("xdg_toplevel", ver)
                            sid = sr_state["xdg_to_surf"].get(oid)
                            if sid: sr_state["surf_to_xdg_tl"][sid] = (oid, nid)
                            out += _swmsg(nid, 0, struct.pack("<iiII", 640, 360, 4, 4)) + _swmsg(oid, 0, struct.pack("<I", 1))
                            sr_surf_ev.set()
                        elif op == 4:
                            sr_state["acked_xdg"].add(oid)
                    elif iface == "wp_color_manager_v1":
                        a0 = struct.unpack_from("<I", body, 0)[0] if len(body) >= 4 else None
                        a1 = struct.unpack_from("<I", body, 4)[0] if len(body) >= 8 else None
                        if op == 0: out += _swmsg(1, 1, struct.pack("<I", oid))
                        elif op in (1, 2, 3, 4, 5, 6) and a0 is not None:
                            nid = a1 if (op in (1, 2, 3) and a1 is not None and a0 in sr_state["objs"] and a1 not in sr_state["objs"]) else a0
                            cmap = {1: "wp_color_management_output_v1", 2: "wp_color_management_surface_v1", 3: "wp_color_management_surface_feedback_v1", 4: "wp_image_description_creator_icc_v1", 5: "wp_image_description_creator_params_v1", 6: "wp_image_description_v1"}
                            sr_state["objs"][nid] = (cmap[op], 1)
                            if op == 5: sr_state["cm_creators"][nid] = {}
                    elif iface == "wp_image_description_creator_params_v1":
                        if op == 0 and len(body) >= 4:
                            nid = struct.unpack_from("<I", body, 0)[0]
                            sr_state["objs"][nid] = ("wp_image_description_v1", 1)
                            sr_state["cm_desc_map"][nid] = dict(sr_state["cm_creators"].pop(oid, {}))
                            out += _swmsg(nid, 1, struct.pack("<I", len(sr_state["cm_desc_map"]))) + _swmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 4:
                            sr_state["cm_creators"].setdefault(oid, {})["tf"] = struct.unpack_from("<I", body, 0)[0]
                        elif op == 3 and len(body) >= 4:
                            sr_state["cm_creators"].setdefault(oid, {})["primaries"] = struct.unpack_from("<I", body, 0)[0]
                    elif iface == "wp_color_management_surface_v1":
                        if op == 0: out += _swmsg(1, 1, struct.pack("<I", oid))
                        elif op == 1 and len(body) >= 8:
                            sr_state["cm_set"].append(struct.unpack_from("<II", body, 0))
                    elif iface == "wp_viewporter" and op == 1 and len(body) >= 4:
                        sr_state["objs"][struct.unpack_from("<I", body, 0)[0]] = ("wp_viewport", 1)
                    elif iface in ("wl_buffer", "wp_viewport", "xdg_toplevel", "wp_image_description_v1", "wl_region", "wl_subsurface") and op == 0:
                        out += _swmsg(1, 1, struct.pack("<I", oid))
                if out: cli.sendall(bytes(out))
        finally:
            while fdq:
                try: os.close(fdq.popleft())
                except OSError: pass
            try: cli.close()
            except OSError: pass

    sr_thr = _thsr.Thread(target=_sr_loop, daemon=True); sr_thr.start()
    sr_fsrv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    sr_fsrv.bind(str(srgh / "frames.sock")); sr_fsrv.listen(1); sr_fsrv.settimeout(5.0)
    srenv = os.environ.copy()
    srenv.update({"XDG_RUNTIME_DIR": str(srxdg), "WAYLAND_DISPLAY": "wayland-srgb0", "SYMBIONT_RUN_DIR": str(srrun), "SYMBIONT_ALLOW_SHM_FALLBACK": "1"})
    srview = subprocess.Popen([str(viewer_bin), "--srgb"], env=srenv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        sconn_sr, _ = sr_fsrv.accept(); sconn_sr.settimeout(3.0)
        assert struct.unpack_from("<4sHH", sconn_sr.recv(256), 0) == (b"GHFR", 2, 1)
        sconn_sr.recv(64)
        sconn_sr.send(struct.pack("<4sHHII", b"GHFR", 2, 5, 0, 0))
        srvsock = srrun / "viewer.sock"
        for _ in range(60):
            if srvsock.exists(): break
            time.sleep(0.05)
        assert srvsock.exists(), "9g --srgb viewer.sock nem jött létre!"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as _ss:
            _ss.settimeout(2.0); _ss.connect(str(srvsock))
            _ss.sendall(b"OPEN_HEAD 1 640 360 adobe-photoshop Photoshop\n")
        assert sr_surf_ev.wait(timeout=4.0), "9g --srgb viewer nem hozta létre az ablakot!"
        for _ in range(40):
            if sr_state["cm_set"]: break
            time.sleep(0.05)
        assert sr_state["cm_set"], f"9g --srgb viewer nem állított wp_color_management_v1 profilt (descs={sr_state['cm_desc_map']})"
        _applied_desc = sr_state["cm_desc_map"].get(sr_state["cm_set"][0][0])
        assert _applied_desc == {"primaries": 1, "tf": 9}, f"9g --srgb módban sRGB (primaries=1, tf=9) kellett volna, kapott: {_applied_desc} (all={sr_state['cm_desc_map']})"
        print(f"OK [9g] Mock Wayland --srgb wp_color_management_v1 profil-ellenőrzés (applied={_applied_desc}) zöld!")
    finally:
        srview.send_signal(signal.SIGTERM)
        try: srvout, _ = srview.communicate(timeout=3)
        except subprocess.TimeoutExpired: srview.kill(); srvout, _ = srview.communicate()
        sr_stop.set()
        assert "panicked" not in srvout.lower(), f"9g --srgb viewer panic:\n{srvout}"
        sr_fsrv.close(); swl_srv.close(); sr_thr.join(timeout=2)
