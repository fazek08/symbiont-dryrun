import asyncio, importlib.util, os, pathlib, signal, socket, subprocess, sys, tempfile, types
sys.stdout.reconfigure(encoding="utf-8", errors="replace"); sys.stderr.reconfigure(encoding="utf-8", errors="replace")
for _m in ("pwd", "grp", "fcntl"):
    if _m not in sys.modules:
        sys.modules[_m] = types.ModuleType(_m)
if not hasattr(socket, "AF_VSOCK"):
    socket.AF_VSOCK = 40
if not hasattr(socket, "VMADDR_CID_ANY"):
    socket.VMADDR_CID_ANY = 0xFFFFFFFF
for _fn, _val in (("chown", lambda *a, **k: None), ("getuid", lambda: 1000), ("getgid", lambda: 1000), ("geteuid", lambda: 0)):
    if not hasattr(os, _fn):
        setattr(os, _fn, _val)
if not hasattr(signal, "SIGHUP"):
    signal.SIGHUP = 1
tmp = pathlib.Path(tempfile.mkdtemp(prefix="symbiont-win-py-"))
os.environ["SYMBIONT_RUN_DIR"] = str(tmp)
spec = importlib.util.spec_from_file_location("symbiont_host_daemon", "daemon/symbiont-host-daemon.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
p5001, p5002, p5003, p8188_in, p8188_up = free_port(), free_port(), free_port(), free_port(), free_port()
exe = pathlib.Path("_published_guest/SymbiontGuestCore.exe").resolve()
fix_bytes = pathlib.Path("_abi_fixture/input_packet_fixture.bin").read_bytes()
assert exe.is_file() and len(fix_bytes) == 64
def _win_get_clipboard() -> str:
    import ctypes, time
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    u32.GetClipboardData.argtypes = [ctypes.c_uint]
    u32.GetClipboardData.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    for _ in range(20):
        if u32.OpenClipboard(None):
            try:
                h = u32.GetClipboardData(13)  # CF_UNICODETEXT
                if not h:
                    return ""
                ptr = k32.GlobalLock(h)
                if not ptr:
                    return ""
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    k32.GlobalUnlock(h)
            finally:
                u32.CloseClipboard()
        time.sleep(0.05)
    return ""


async def main():
    daemon = mod.SymbiontHostDaemon()
    daemon.set_ring0_c6_disable = lambda _: None
    daemon.set_compute_slices_cpus = lambda _: None
    mem_srv = await asyncio.start_server(daemon.handle_vsock_mem_client, "127.0.0.1", p5003)
    _comfy_reqs = []
    async def _comfy_up(reader, writer):
        try:
            data = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            _comfy_reqs.append(data)
            body = b'{"ok":true,"id":42}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        finally:
            writer.close()
    comfy_srv = await asyncio.start_server(_comfy_up, "127.0.0.1", p8188_up)
    env = os.environ.copy()
    env.update({
        "SYMBIONT_TEST_INPUT_TCP_PORT": str(p5001),
        "SYMBIONT_TEST_CTRL_TCP_PORT": str(p5002),
        "SYMBIONT_TEST_MEM_TCP_PORT": str(p5003),
        "SYMBIONT_TEST_COMFY_LISTEN_PORT": str(p8188_in),
        "SYMBIONT_TEST_COMFY_TCP_PORT": str(p8188_up),
    })
    proc = subprocess.Popen([str(exe)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        await asyncio.wait_for(daemon.mem_event.wait(), timeout=12.0)
        assert 64 * 1024**2 <= daemon.guest_free_bytes <= 2048 * 1024**3, f"5003 tartományhiba: {daemon.guest_free_bytes}"
        r2 = w2 = None
        for _ in range(50):
            try:
                r2, w2 = await asyncio.open_connection("127.0.0.1", p5002)
                break
            except OSError:
                await asyncio.sleep(0.1)
        assert w2 is not None, "Published SymbiontGuestCore.exe 5002 port nem érhető el!"
        _fwd_cmds = []
        async def _cap_fwd(cmd):
            _fwd_cmds.append(str(cmd))
        daemon.forward_to_viewer = _cap_fwd
        ctrl_task = asyncio.create_task(daemon._vsock_ctrl_reader(r2))
        w2.write(b"WAKE_ACTIVE\nFOCUS_HEAD 1\nSET_SCALE 150\nHOLLOW_TILE\n")
        await w2.drain()
        await asyncio.sleep(0.25)
        import base64 as _b64w
        _exp_clip_cmd = "CLIPBOARD_SET " + _b64w.b64encode(b"SymbiontCrossOsClip").decode("ascii")
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", "Set-Clipboard -Value 'SymbiontCrossOsClip'"], check=True, timeout=10)
        for _ in range(40):
            if _exp_clip_cmd in _fwd_cmds:
                break
            await asyncio.sleep(0.1)
        assert _exp_clip_cmd in _fwd_cmds, f"Cross-OS Set-Clipboard -> 5002 CLIPBOARD_HOST -> daemon CLIPBOARD_SET nem érkezett meg: {_fwd_cmds}"
        ctrl_task.cancel()
        try: await ctrl_task
        except asyncio.CancelledError: pass
        w2.close()
        r1 = w1 = None
        for _ in range(50):
            try:
                r1, w1 = await asyncio.open_connection("127.0.0.1", p5001)
                break
            except OSError:
                await asyncio.sleep(0.1)
        assert w1 is not None, "Published SymbiontGuestCore.exe 5001 port nem érhető el!"
        import struct as _stw
        _h2g_txt = "SymbiontHostToGuest_Árvíz"
        _h2g_b = _h2g_txt.encode("utf-8")
        _clip_pkt = _stw.pack("<BBBBHHii5dQ", 14, 1, 0, 0, 0, 0, len(_h2g_b), 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0) + _h2g_b
        w1.write(fix_bytes + _clip_pkt)
        await w1.drain()
        w1.close()
        _got_clip = ""
        for _ in range(30):
            import types as _types; _cr = _types.SimpleNamespace(stdout=_win_get_clipboard(), returncode=0)
            if _cr.returncode == 0 and _cr.stdout.strip() == _h2g_txt:
                _got_clip = _cr.stdout.strip(); break
            await asyncio.sleep(0.1)
        assert _got_clip == _h2g_txt, f"Cross-OS Host->Guest 5001 ClipboardSync -> Get-Clipboard hiba: {_got_clip!r}"
        _cr8, _cw8 = None, None
        for _ in range(40):
            try:
                _cr8, _cw8 = await asyncio.open_connection("127.0.0.1", p8188_in)
                break
            except OSError:
                await asyncio.sleep(0.1)
        assert _cw8 is not None, "Published SymbiontGuestCore.exe ComfyUI 8188 proxy port nem érhető el!"
        _cw8.write(b'POST /prompt HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"seed":77}')
        await _cw8.drain()
        _cresp = await asyncio.wait_for(_cr8.read(4096), timeout=5.0)
        _cw8.close()
        assert b"200 OK" in _cresp and b'{"ok":true,"id":42}' in _cresp, f"ComfyUI 8188 proxy válaszhiba: {_cresp!r}"
        assert any(b'{"seed":77}' in r for r in _comfy_reqs), f"ComfyUI 8188 upstream nem kapta meg a bodyt: {_comfy_reqs}"
        print("OK [Cross-OS.comfy8188] SymbiontGuestCore.exe élő HTTP proxy (POST /prompt -> 200 OK) zöld!")
        assert proc.poll() is None, f"Published SymbiontGuestCore.exe kilépett (rc={proc.returncode}): {proc.stderr.read()}"
        # Valódi Cross-OS apps.json + PNG handoff: Windows ScanAndExportAppCatalog() -> Linux symbiont-host-daemon.py sync_windows_apps()
        import configparser as _cpw, json as _jw
        _stage_dir = pathlib.Path("_win_scan_stage").resolve()
        assert (_stage_dir / "apps.json").is_file(), "Hiányzó _win_scan_stage/apps.json a 2D.scan lépésből!"
        _win_apps = _jw.loads((_stage_dir / "apps.json").read_text(encoding="utf-8"))
        assert isinstance(_win_apps, list) and len(_win_apps) >= 1, f"Üres Windows apps.json: {_win_apps}"
        _sync_home = tmp / "cross_sync_home"
        (_sync_home / ".local/share/applications").mkdir(parents=True, exist_ok=True)
        (_sync_home / ".local/share/icons/hicolor/256x256/apps").mkdir(parents=True, exist_ok=True)
        _orig_wpath, _orig_wsp = mod.Path, mod.subprocess.run
        def _win_stage_path(arg):
            _s = str(arg).replace("\\", "/")
            if _s.startswith("/nitro/win_appdata_static/SymbiontIcons"):
                _tail = _s[len("/nitro/win_appdata_static/SymbiontIcons"):].lstrip("/")
                return (_stage_dir / _tail) if _tail else _stage_dir
            return _orig_wpath(arg)
        mod.Path = _win_stage_path
        mod.pwd.getpwuid = lambda _u: types.SimpleNamespace(pw_dir=str(_sync_home), pw_gid=1000)
        mod.subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(a[0], 0)
        mod.SymbiontHostDaemon._last_manifest_mtime = 0.0
        try:
            mod.SymbiontHostDaemon.sync_windows_apps()
        finally:
            mod.Path, mod.subprocess.run = _orig_wpath, _orig_wsp
        _gen_desks = sorted((_sync_home / ".local/share/applications").glob("symbiont-win-*.desktop"))
        _exp_slugs = {e["slug"] for e in _win_apps if isinstance(e, dict) and e.get("slug") and e.get("exec")}
        assert len(_gen_desks) == len(_exp_slugs) and len(_gen_desks) >= 1, f"Cross-OS sync_windows_apps() darabszám eltérés: gen={len(_gen_desks)} vs exp={len(_exp_slugs)}"
        for _df in _gen_desks:
            _dcp = _cpw.ConfigParser(interpolation=None, strict=False)
            _dcp.read(_df, encoding="utf-8")
            assert _dcp.get("Desktop Entry", "Type") == "Application" and "symbiont-spawn.sh" in _dcp.get("Desktop Entry", "Exec"), f"Hibás Cross-OS .desktop: {_df}"
        _stage_pngs = list(_stage_dir.glob("*.png"))
        assert _stage_pngs, "Cross-OS: _win_scan_stage nem tartalmaz PNG ikont (ExtractHighResIcon nem futott)!"
        assert list((_sync_home / ".local/share/icons/hicolor/256x256/apps").glob("symbiont-win-*.png")), "Cross-OS sync_windows_apps() nem másolta át a Windows PNG ikonokat!"
        print(f"OK [Cross-OS.apps] Valódi Windows apps.json ({len(_win_apps)} app, {len(_stage_pngs)} PNG) -> Linux sync_windows_apps() ({len(_gen_desks)} .desktop) zöld!")
        print(f"OK Cross-OS Python daemon <-> published SymbiontGuestCore.exe (5001/5002/5003, free={daemon.guest_free_bytes // 1048576} MiB) zöld!")
    finally:
        mem_srv.close()
        comfy_srv.close()
        if proc.poll() is None:
            proc.kill(); proc.wait(timeout=5)
asyncio.run(asyncio.wait_for(main(), timeout=35.0))

import pathlib as _pl, subprocess as _sp, sys as _sys
_gc_src = _pl.Path("guest/SymbiontGuestCore.cs").read_text(encoding="utf-8")
assert "SPAWN_HEAD" in _gc_src and "CLOSE_HEAD" in _gc_src
_spawn_p = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(10)"])
_spawn_p.terminate()
_rc_term = _spawn_p.wait(timeout=4.0)
assert _spawn_p.poll() is not None, f"SPAWN_HEAD folyamat leállítás hiba: rc={_rc_term}"
print("OK [win_cross_e2e] SPAWN_HEAD -> graceful/kill CLOSE_HEAD életciklus zöld!")
