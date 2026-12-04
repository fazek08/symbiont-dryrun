import os, pathlib, signal, socket, subprocess, tempfile, time

with tempfile.TemporaryDirectory(prefix="symbiont-nvenc-spawn-") as tmp:
    tdir = pathlib.Path(tmp)
    fake_bin = tdir / "bin"
    fake_bin.mkdir()
    log_file = tdir / "ffmpeg.log"

    nvsmi = fake_bin / "nvidia-smi"
    vram_f = tdir / "vram.txt"; vram_f.write_text("4096", encoding="utf-8")
    nvsmi.write_text(f"#!/usr/bin/env bash\ncat {vram_f}\n", encoding="utf-8")
    nvsmi.chmod(0o755)

    real_ffmpeg = "/usr/bin/ffmpeg"
    real_ffprobe = "/usr/bin/ffprobe"
    assert pathlib.Path(real_ffmpeg).is_file() and pathlib.Path(real_ffprobe).is_file(), "Valódi ffmpeg/ffprobe hiányzik!"

    fix_dir = tdir / "fixtures"
    fix_dir.mkdir()
    # Valódi 1-frame ProRes 422 HQ (bt709), ProRes 4444 alpha, ProRes 4444 no-alpha, DNxHR HQX MXF
    gen_specs = [
        ("edit_422.mov", ["-f", "lavfi", "-i", "color=c=blue:s=320x180:d=0.04:r=25", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.04", "-vf", "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709", "-c:v", "prores_ks", "-profile:v", "hq", "-pix_fmt", "yuv422p10le", "-c:a", "aac", "-b:a", "128k", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv", "-bsf:v", "prores_metadata=color_primaries=bt709:color_trc=bt709:colorspace=bt709", "-movflags", "+write_colr"], ("yuv422p10le",)),
        ("logo_alpha.mov", ["-f", "lavfi", "-i", "color=c=red@0.5:s=320x180:d=0.04:r=25,format=yuva444p10le", "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"], ("yuva444p10le", "yuva444p12le")),
        ("grade_444.mov", ["-f", "lavfi", "-i", "color=c=green:s=320x180:d=0.04:r=25,format=yuv444p10le", "-c:v", "prores_ks", "-profile:v", "4444", "-alpha_bits", "0", "-pix_fmt", "yuv444p10le"], ("yuv444p10le", "yuv444p12le")),
        ("camera_clip.mxf", ["-f", "lavfi", "-i", "color=c=yellow:s=1920x1080:d=0.04:r=25", "-c:v", "dnxhd", "-profile:v", "dnxhr_hqx", "-pix_fmt", "yuv422p10le", "-f", "mxf"], ("yuv422p10le",)),
    ]
    for fname, args, exp_pix in gen_specs:
        out_p = fix_dir / fname
        subprocess.run([real_ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args, str(out_p)], check=True)
        probe = subprocess.check_output(
            [real_ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=pix_fmt", "-of", "default=noprint_wrappers=1:nokey=1", str(out_p)],
            text=True,
        ).strip()
        assert probe in exp_pix, f"Fixture {fname} pix_fmt eltérés: {probe} not in {exp_pix}"
        if fname == "edit_422.mov":
            cprobe = subprocess.check_output(
                [real_ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_primaries,color_transfer,color_space,color_range", "-of", "default=noprint_wrappers=1", str(out_p)],
                text=True,
            )
            for ctag in ("color_primaries=bt709", "color_transfer=bt709", "color_space=bt709"):
                assert ctag in cprobe, f"edit_422.mov fixture ffprobe color-tag hiányzik ({ctag}):\n{cprobe}"

    # Valódi /usr/bin/ffmpeg (hevc_nvenc -> libx265 10-bit) transzkódoló wrapper: nincs dummy MP4_OK!
    ffmpeg = fake_bin / "ffmpeg"
    ffmpeg.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        f"with open({str(log_file)!r}, 'a', encoding='utf-8') as lf:\n"
        "    lf.write(' '.join(args) + '\\n')\n"
        "if any('fail_422' in a for a in args):\n"
        "    sys.exit(1)\n"
        "real, i = [], 0\n"
        "while i < len(args):\n"
        "    tk = args[i]\n"
        "    if tk == '-c:v' and i + 1 < len(args) and args[i + 1] == 'hevc_nvenc':\n"
        "        real.extend(['-c:v', 'libx265', '-preset', 'ultrafast', '-x265-params', 'log-level=error', '-crf', '28']); i += 2\n"
        "    elif tk in ('-preset', '-tune', '-profile:v', '-cq', '-spatial-aq', '-temporal-aq', '-b_ref_mode') and i + 1 < len(args):\n"
        "        i += 2\n"
        "    elif tk == '-pix_fmt' and i + 1 < len(args):\n"
        "        real.extend(['-pix_fmt', 'yuv420p10le' if args[i + 1] == 'p010le' else args[i + 1]]); i += 2\n"
        "    else:\n"
        "        real.append(tk); i += 1\n"
        "sys.exit(subprocess.run(['/usr/bin/ffmpeg', *real]).returncode)\n",
        encoding="utf-8",
    )
    ffmpeg.chmod(0o755)

    import shutil as _sh4
    qdir = pathlib.Path("/nitro/render_cache/export_queue")
    fdir = pathlib.Path("/nitro/creative_projects/Exports")
    adir = fdir / "Alpha_Masters"
    qdir.mkdir(parents=True, exist_ok=True)
    fdir.mkdir(parents=True, exist_ok=True)

    locked_mov = qdir / "writing_in_progress.mov"
    locked_fh = open(locked_mov, "wb")
    locked_fh.write((fix_dir / "edit_422.mov").read_bytes())
    locked_fh.flush()

    alpha_mov = qdir / "logo_alpha.mov"
    std_mov = qdir / "edit_422.mov"
    hq444_mov = qdir / "grade_444.mov"
    sp_mov = qdir / "Kliens Vágás 01.mov"
    mxf_clip = qdir / "camera_clip.mxf"
    corrupt_mov = qdir / "corrupt_probe.mov"

    _sh4.copy2(fix_dir / "logo_alpha.mov", alpha_mov)
    _sh4.copy2(fix_dir / "edit_422.mov", std_mov)
    _sh4.copy2(fix_dir / "grade_444.mov", hq444_mov)
    _sh4.copy2(fix_dir / "edit_422.mov", sp_mov)
    _sh4.copy2(fix_dir / "camera_clip.mxf", mxf_clip)
    corrupt_mov.write_bytes(b"NOT_A_VALID_MEDIA_STREAM")
    zero_mov = qdir / "empty_clip.mov"
    zero_mov.write_bytes(b"")

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    watcher = subprocess.Popen(["bash", "scripts/symbiont-nvenc-watcher.sh"], env=env)
    try:
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            if (
                (adir / "logo_alpha.mov").is_file()
                and (fdir / "edit_422_master.mp4").is_file()
                and (fdir / "grade_444_master.mp4").is_file()
                and (fdir / "Kliens Vágás 01_master.mp4").is_file()
                and (fdir / "camera_clip_master.mp4").is_file()
                and (qdir / "failed" / "corrupt_probe.mov").is_file()
                and (qdir / "failed" / "empty_clip.mov").is_file()
            ):
                break
            time.sleep(0.3)
        assert (adir / "logo_alpha.mov").is_file(), "Alpha master nem került át az Alpha_Masters mappába!"
        assert (fdir / "edit_422_master.mp4").is_file(), "Standard ProRes 422 nem transzkódolódott!"
        assert (fdir / "grade_444_master.mp4").is_file(), "ProRes 4444 (no-alpha) nem transzkódolódott!"
        assert (fdir / "Kliens Vágás 01_master.mp4").is_file(), "Szóközös/ékezetes .mov nem transzkódolódott!"
        assert (fdir / "camera_clip_master.mp4").is_file(), "DNxHR HQX .mxf nem transzkódolódott!"
        assert (qdir / "failed" / "corrupt_probe.mov").is_file(), "Korrupt .mov nem került a failed/ mappába valódi ffprobe után!"
        assert locked_mov.is_file(), "A még írás alatt álló (nyitott FD-s) .mov fájlt korán elvitte a watcher!"
        ff_args = log_file.read_text(encoding="utf-8")
        ff_lines = ff_args.splitlines()
        assert any(
            "edit_422.mov" in ln and "-profile:v main10" in ln
            and "-color_primaries bt709" in ln and "-color_trc bt709" in ln
            and "-colorspace bt709" in ln
            for ln in ff_lines
        ), f"edit_422 main10 vagy bt709 color-tag hiányzik: {ff_args}"
        assert any("grade_444.mov" in ln and "-profile:v rext" in ln for ln in ff_lines), f"grade_444 nem rext: {ff_args}"
        assert any("Kliens Vágás 01.mov" in ln and "-profile:v main10" in ln for ln in ff_lines), f"Kliens Vágás 01 nem main10: {ff_args}"
        assert any("camera_clip.mxf" in ln and "-profile:v main10" in ln and "-color_range tv" in ln for ln in ff_lines), f"camera_clip.mxf main10 vagy color_range tv hiányzik: {ff_args}"
        assert not any("logo_alpha.mov" in ln for ln in ff_lines), f"Alpha master nem mehet ffmpeg-re: {ff_args}"
        assert (qdir / "failed" / "empty_clip.mov").is_file(), "0-bájtos .mov nem került a failed/ mappába!"
        assert not any("corrupt_probe.mov" in ln for ln in ff_lines), f"Korrupt klip nem érheti el az ffmpeg-et: {ff_args}"
        assert not any("empty_clip.mov" in ln for ln in ff_lines), f"0-bájtos klip nem érheti el az ffmpeg-et: {ff_args}"
        assert "-map 0:a?" in ff_args, f"nullglob megette a 0:a? flaget: {ff_args}"
        # Közvetlen ffprobe a watcher által atomian előállított VALÓDI 10-bites HEVC MP4 kimeneteken!
        for _out_mp4, _exp_pix10, _check_bt709 in (
            (fdir / "edit_422_master.mp4", "yuv420p10le", True),
            (fdir / "grade_444_master.mp4", "yuv444p10le", False),
            (fdir / "camera_clip_master.mp4", "yuv420p10le", False),
        ):
            _rp = subprocess.check_output(
                [real_ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,codec_tag_string,pix_fmt,color_primaries,color_transfer,color_space", "-of", "default=noprint_wrappers=1", str(_out_mp4)],
                text=True,
            )
            assert "codec_name=hevc" in _rp and "codec_tag_string=hvc1" in _rp and f"pix_fmt={_exp_pix10}" in _rp, f"Valódi MP4 ffprobe hiba ({_out_mp4.name}):\n{_rp}"
            if _check_bt709:
                for _ct in ("color_primaries=bt709", "color_transfer=bt709", "color_space=bt709"):
                    assert _ct in _rp, f"Valódi MP4 bt709 color-tag elveszett ({_ct}):\n{_rp}"
                _ap = subprocess.check_output(
                    [real_ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1", str(_out_mp4)],
                    text=True,
                ).strip()
                assert _ap, f"Valódi MP4 hangsáv elveszett (-map 0:a? hiba) ({_out_mp4.name})!"
        for _done_src in (alpha_mov, std_mov, hq444_mov, sp_mov, mxf_clip, corrupt_mov):
            assert not _done_src.exists(), f"Feldolgozott forrás még a queue-ban maradt: {_done_src}"
        fm = qdir / "fail_422.mov"; _sh4.copy2(fix_dir / "edit_422.mov", fm); dl = time.monotonic() + 45.0
        while time.monotonic() < dl and "fail_422.mov" not in log_file.read_text(encoding="utf-8"): time.sleep(0.2)
        assert "fail_422.mov" in log_file.read_text(encoding="utf-8"), f"watcher_rc={watcher.poll()} log={log_file.read_text(encoding='utf-8')}"; time.sleep(0.3)
        assert (qdir / "failed" / "fail_422.mov").is_file() and not (fdir / "fail_422_master.mp4").exists()
        vram_f.write_text("128", encoding="utf-8"); lm = qdir / "lowvram_422.mov"; _sh4.copy2(fix_dir / "edit_422.mov", lm); time.sleep(9.0)
        assert lm.is_file() and not (fdir / "lowvram_422_master.mp4").exists() and "lowvram_422.mov" not in log_file.read_text(encoding="utf-8")
        vram_f.write_text("4096", encoding="utf-8"); dl2 = time.monotonic() + 20.0
        while time.monotonic() < dl2 and not (fdir / "lowvram_422_master.mp4").is_file(): time.sleep(0.2)
        assert (fdir / "lowvram_422_master.mp4").is_file(), "VRAM felszabadulas utan nem indult el a lowvram_422!"
        # Fájlnév-ütközés védelem: már létező _master.mp4 és Alpha_Masters/*.mov esetén időbélyeges fájlnév
        _sh4.copy2(fix_dir / "edit_422.mov", qdir / "edit_422.mov")
        _sh4.copy2(fix_dir / "logo_alpha.mov", qdir / "logo_alpha.mov")
        _dl_col = time.monotonic() + 45.0
        while time.monotonic() < _dl_col:
            if list(fdir.glob("edit_422_master_*.mp4")) and list(adir.glob("logo_alpha_*.mov")):
                break
            time.sleep(0.3)
        _col_mp4 = list(fdir.glob("edit_422_master_*.mp4"))
        _col_alp = list(adir.glob("logo_alpha_*.mov"))
        assert _col_mp4 and (fdir / "edit_422_master.mp4").is_file(), f"MP4 névütközés felülírta vagy nem mentette időbélyeggel: {_col_mp4}"
        assert _col_alp and (adir / "logo_alpha.mov").is_file(), f"Alpha névütközés felülírta vagy nem mentette időbélyeggel: {_col_alp}"
        for _cp in (*_col_mp4, *_col_alp): _cp.unlink(missing_ok=True)
        import fcntl as _fl4
        with open("/run/symbiont-nvenc.lock", "r+b") as _lf4:
            try:
                _fl4.flock(_lf4.fileno(), _fl4.LOCK_EX | _fl4.LOCK_NB)
                raise AssertionError("symbiont-nvenc-watcher.sh nem tartja az exkluzív flock-ot a /run/symbiont-nvenc.lock fájlon!")
            except BlockingIOError:
                pass
        _w2 = subprocess.Popen(["bash", "scripts/symbiont-nvenc-watcher.sh"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert "-n" in pathlib.Path("scripts/symbiont-nvenc-watcher.sh").read_text(encoding="utf-8"), "symbiont-nvenc-watcher.sh: kötelező a flock -n!"
            assert _w2.wait(timeout=5) is not None, "2. nvenc-watcher példány nem lépett ki azonnal flock -n mellett!"
        finally:
            if _w2.poll() is None:
                _w2.send_signal(signal.SIGTERM)
                try: _w2.wait(timeout=3)
                except subprocess.TimeoutExpired: _w2.kill(); _w2.wait()
        for p in (fm, lm, qdir / "failed" / "fail_422.mov", qdir / "failed" / "corrupt_probe.mov", qdir / "failed" / "empty_clip.mov", fdir / "lowvram_422_master.mp4"): p.unlink(missing_ok=True)
    finally:
        locked_fh.close()
        watcher.send_signal(signal.SIGTERM)
        watcher.wait(timeout=10)
        for p in (locked_mov, adir / "logo_alpha.mov", fdir / "edit_422_master.mp4", fdir / "grade_444_master.mp4", fdir / "Kliens Vágás 01_master.mp4", fdir / "camera_clip_master.mp4"):
            p.unlink(missing_ok=True)

    # symbiont-spawn.sh socket + 4-byte align (custom & preset ág)
    run_dir = tdir / "run"
    run_dir.mkdir()
    ctrl_sock = run_dir / "guest-ctrl.sock"
    view_sock = run_dir / "viewer.sock"

    def serve_once(sp):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.listen(4)
        return s

    s_ctrl = serve_once(ctrl_sock)
    s_view = serve_once(view_sock)
    try:
        sp_env = os.environ.copy()
        sp_env["SYMBIONT_RUN_DIR"] = str(run_dir)

        def run_spawn(argv):
            res = subprocess.run(["python3", "scripts/symbiont-spawn.sh", *argv], env=sp_env, capture_output=True, text=True)
            assert res.returncode == 0, res.stderr
            out = []
            for srv in (s_view, s_ctrl):
                srv.settimeout(2.0)
                c, _ = srv.accept()
                out.append(c.recv(512).decode().strip())
                c.close()
            return out

        v1, c1 = run_spawn(["custom", "4", "1923", "1081", r"C:\Program Files\Blender\blender.exe", "blender", "Blender Studio"])
        assert v1 == "OPEN_HEAD 4 1920 1080 blender Blender Studio", f"Hibás OPEN_HEAD: {v1}"
        assert c1 == r"SPAWN_HEAD 4 1920 1080 C:\Program Files\Blender\blender.exe", f"Hibás SPAWN_HEAD: {c1}"

        v2, c2 = run_spawn(["photoshop", "2563", "1441"])
        assert v2 == "OPEN_HEAD 1 2560 1440 adobe-photoshop Adobe Photoshop (Symbiont)", f"Hibás preset OPEN_HEAD: {v2}"
        assert c2 == r"SPAWN_HEAD 1 2560 1440 W:\Adobe Photoshop 2026\Photoshop.exe", f"Hibás preset SPAWN_HEAD: {c2}"
        for _bad_argv in ([], ["ismeretlen_preset_xyz"]): 
            _br = subprocess.run(["python3", "scripts/symbiont-spawn.sh", *_bad_argv], env=sp_env, capture_output=True, text=True)
            assert _br.returncode != 0 and "Traceback" not in _br.stderr, f"symbiont-spawn.sh hibás negatív kezelés ({_bad_argv}): rc={_br.returncode}, err={_br.stderr}"
    finally:
        s_ctrl.close()
        s_view.close()
    _dead_env = os.environ.copy(); _dead_env["SYMBIONT_RUN_DIR"] = str(tdir / "no_such_run_dir")
    _dead_r = subprocess.run(["python3", "scripts/symbiont-spawn.sh", "photoshop", "1280", "720"], env=_dead_env, capture_output=True, text=True)
    assert _dead_r.returncode != 0 and "Traceback" not in _dead_r.stderr, f"symbiont-spawn.sh hiányzó socketnél tracebacket vagy rc=0-t adott: rc={_dead_r.returncode}, err={_dead_r.stderr}"

st_dir = pathlib.Path(tempfile.mkdtemp(prefix="symbiont-status-"))
(st_dir / "status.json").write_text('{"state":"ACTIVE","focused":true,"ram_target_mib":12288,"ram_max_mib":49152,"guest_free_mib":4096,"mem_connected":true,"ctrl_connected":true,"updated_at":1795700000}', encoding="utf-8")
st_env = os.environ.copy(); st_env["SYMBIONT_RUN_DIR"] = str(st_dir)
st_res = subprocess.run(["bash", "scripts/symbiont-status.sh"], env=st_env, capture_output=True, text=True)
assert st_res.returncode == 0, f"symbiont-status.sh hiba (rc={st_res.returncode}): {st_res.stderr}"
assert "ACTIVE" in st_res.stdout.upper() and "12/48G" in st_res.stdout, f"symbiont-status.sh kompakt kimenet hibás: {st_res.stdout!r}"
st_full = subprocess.run(["bash", "scripts/symbiont-status.sh", "--full"], env=st_env, capture_output=True, text=True)
assert st_full.returncode == 0, f"symbiont-status.sh --full hiba: {st_full.stderr}"
assert "VM State       : ACTIVE (vsock ctrl=true, mem=true)" in st_full.stdout, f"--full VM State hibás: {st_full.stdout!r}"
assert "Guest RAM      : 12 / 48 GiB (Free: 4.0 GiB)" in st_full.stdout, f"--full Guest RAM hibás: {st_full.stdout!r}"
(st_dir / "status.json").write_text('{\n  "state": "S3_SLEEP",\n  "ram_target_mib": 8192,\n  "ram_max_mib": 49152,\n  "guest_free_mib": 2048\n}\n', encoding="utf-8")
st_ml = subprocess.run(["bash", "scripts/symbiont-status.sh"], env=st_env, capture_output=True, text=True)
assert st_ml.returncode == 0 and "VM: S3_SLEEP | 8/48G" in st_ml.stdout, f"Többsoros JSON parse hiba: {st_ml.stdout!r}"
(st_dir / "status.json").unlink(); r_m = subprocess.run(["bash","scripts/symbiont-status.sh"], env=st_env, capture_output=True, text=True)
assert r_m.returncode == 0 and r_m.stdout.strip(), f"symbiont-status.sh hiányzó JSON fallback hiba (rc={r_m.returncode}): {r_m.stdout!r} {r_m.stderr!r}"
for _bad in ("unbound variable", "traceback", "parse error", "jq: error", "syntax error"): assert _bad not in (r_m.stdout + r_m.stderr).lower()
(st_dir / "status.json").write_text("{bad", encoding="utf-8"); r_b = subprocess.run(["bash","scripts/symbiont-status.sh"], env=st_env, capture_output=True, text=True)
assert r_b.returncode == 0 and r_b.stdout.strip(), f"symbiont-status.sh korrupt JSON fallback hiba (rc={r_b.returncode}): {r_b.stdout!r} {r_b.stderr!r}"
for _bad in ("unbound variable", "traceback", "parse error", "jq: error", "syntax error"): assert _bad not in (r_b.stdout + r_b.stderr).lower()
import shutil as _sh; _sh.rmtree(st_dir, ignore_errors=True)
print("OK symbiont-nvenc-watcher.sh (FD lock + Alpha + main10/rext) & symbiont-spawn.sh (custom + preset + 4B align) zöld!")
