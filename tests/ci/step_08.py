import os, pathlib, signal, socket, subprocess, sys, tempfile, time

ff_bin = pathlib.Path("_guesthouse/target/debug/examples/fake_frames").resolve()
viewer_bin = pathlib.Path("viewer/target/release/symbiont-wayland-viewer").resolve()
assert ff_bin.is_file(), f"Hiányzó fake_frames bináris: {ff_bin}"
assert viewer_bin.is_file(), f"Hiányzó viewer bináris: {viewer_bin}"

with tempfile.TemporaryDirectory(prefix="symbiont-upstream-wire-") as tmp:
    tdir = pathlib.Path(tmp)
    xdg_dir, run_dir = tdir / "xdg", tdir / "symbiont"
    gh_run = run_dir / "run"
    xdg_dir.mkdir(parents=True); gh_run.mkdir(parents=True)
    os.chmod(xdg_dir, 0o700)

    wenv = os.environ.copy()
    wenv["XDG_RUNTIME_DIR"] = str(xdg_dir)
    weston = subprocess.Popen(["weston", "--backend=headless-backend.so", "--socket=wayland-gh0", "--idle-time=0"], env=wenv)
    try:
        for _ in range(60):
            if (xdg_dir / "wayland-gh0").exists(): break
            time.sleep(0.05)

        gh_real = tdir / "gh_real"; gh_real.mkdir()
        ff = subprocess.Popen([str(ff_bin), str(gh_real), "30"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            frames_sock = gh_real / "frames.sock"
            for _ in range(100):
                if ff.poll() is not None:
                    raise RuntimeError(f"fake_frames leállt indításkor: {ff.stdout.read() if ff.stdout else ''}")
                if frames_sock.exists(): break
                time.sleep(0.05)
            assert frames_sock.exists(), "upstream fake_frames nem hozta létre a frames.sock-ot!"
            import array, select, struct, threading
            px_stop, f2v, v2f = threading.Event(), {}, {}
            px_srv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            px_srv.bind(str(gh_run / "frames.sock")); px_srv.listen(2); px_srv.settimeout(0.2)
            def _proxy():
                cli = up = None
                try:
                    while not px_stop.is_set():
                        try: cli, _ = px_srv.accept(); break
                        except socket.timeout: continue
                    if not cli: return
                    up = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                    up.connect(str(frames_sock))
                    while not px_stop.is_set():
                        r, _, _ = select.select([cli, up], [], [], 0.1)
                        for sk in r:
                            data, anc, _, _ = sk.recvmsg(262144, socket.CMSG_SPACE(256))
                            fds = []
                            for lv, tp, cd in anc:
                                if lv == socket.SOL_SOCKET and tp == socket.SCM_RIGHTS:
                                    ar = array.array("i"); ar.frombytes(cd[:len(cd) - len(cd) % ar.itemsize]); fds.extend(ar)
                            try:
                                if not data: return
                                if len(data) >= 8 and data[:4] == b"GHFR":
                                    k = struct.unpack_from("<H", data, 6)[0]
                                    d = v2f if sk is cli else f2v; d[k] = d.get(k, 0) + 1
                                (up if sk is cli else cli).sendmsg([data], anc)
                            finally:
                                for fd in fds:
                                    try: os.close(fd)
                                    except OSError: pass
                except OSError:
                    pass
                finally:
                    for sk in (cli, up):
                        if sk:
                            try: sk.close()
                            except OSError: pass
            px_thr = threading.Thread(target=_proxy, daemon=True); px_thr.start()

            venv = wenv.copy()
            venv["WAYLAND_DISPLAY"] = "wayland-gh0"
            venv["SYMBIONT_RUN_DIR"] = str(run_dir); venv["RUST_LOG"] = "debug"
            viewer = subprocess.Popen([str(viewer_bin)], env=venv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                vsock = run_dir / "viewer.sock"
                for _ in range(60):
                    if viewer.poll() is not None:
                        raise RuntimeError(f"viewer leállt upstream fake_frames-en: {viewer.stdout.read() if viewer.stdout else ''}")
                    if vsock.exists(): break
                    time.sleep(0.05)
                assert vsock.exists(), "viewer.sock nem jött létre!"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as vs:
                    vs.settimeout(2.0)
                    vs.connect(str(vsock))
                    vs.sendall(b"OPEN_HEAD 1 640 360 adobe-photoshop Photoshop\n")
                time.sleep(1.0)
                assert v2f.get(1, 0) >= 1 and f2v.get(2, 0) >= 1 and f2v.get(3, 0) >= 3 and v2f.get(4, 0) >= 3, f"Hiányos GHFR v2 wire forgalom: f2v={f2v}, v2f={v2f}"
                print(f"Info [fake_frames wire] f2v={f2v}, v2f={v2f}")
                assert ff.poll() is None, "upstream fake_frames leállt élő frame-küldés közben!"
                assert viewer.poll() is None, "symbiont-wayland-viewer leállt upstream fake_frames élő forgalom közben!"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as vs:
                    vs.settimeout(2.0); vs.connect(str(vsock)); vs.sendall(b"CLOSE_HEAD 1\n")
                time.sleep(0.2)
                assert viewer.poll() in (None, 0), f"viewer hibával állt le CLOSE_HEAD 1 után (rc={viewer.poll()})!"
                print("OK Élő upstream Guesthouse fake_frames (30 FPS GHFR v2 Ring+Frame) <-> symbiont-wayland-viewer zöld!")
            finally:
                viewer.send_signal(signal.SIGTERM)
                try:
                    vout, _ = viewer.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    viewer.kill(); vout, _ = viewer.communicate()
                assert "panicked" not in vout.lower(), f"viewer panic upstream forgalmon:\n{vout}"
        finally:
            px_stop.set(); px_srv.close(); px_thr.join(timeout=2)
            ff.send_signal(signal.SIGTERM)
            try: ff.wait(timeout=3)
            except subprocess.TimeoutExpired: ff.kill(); ff.wait()
    finally:
        weston.send_signal(signal.SIGTERM)
        try: weston.wait(timeout=3)
        except subprocess.TimeoutExpired: weston.kill(); weston.wait()
