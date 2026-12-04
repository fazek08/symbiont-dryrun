import importlib.util, pathlib, re, subprocess, tempfile
with tempfile.TemporaryDirectory(prefix="symbiont-real-zram-s4-") as td:
    tdir = pathlib.Path(td)
    qsrc = pathlib.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")
    # 64 MiB disksize CI-ben a gyors zstd mentéshez, minden más (sysfs, /dev/zram2..3, mkfs.ntfs, zstd) 100% VALÓDI!
    qsrc = re.sub(r"\b10737418240\b|10\s*\*\s*1024\s*\*\*\s*3|10\s*\*\s*1024\s*\*\s*1024\s*\*\s*1024|10\s*<<\s*30", "67108864", qsrc)
    assert "67108864" in qsrc, "qemu-launch.py 10 GiB ZRAM konstans nem található!"
    qmod_p = tdir / "ql_real_zram.py"
    qmod_p.write_text(qsrc, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("ql_real_zram", str(qmod_p))
    ql = importlib.util.module_from_spec(spec); spec.loader.exec_module(ql)
    ql.ZRAM_SNAP_DIR = tdir / "snap"
    def _reset_guest_zram():
        import time as _tz
        subprocess.run(["udevadm", "settle", "--timeout=5"], check=False)
        for idx in ql.ZRAM_LABELS:
            rp = pathlib.Path(f"/sys/block/zram{idx}/reset")
            for _ in range(30):
                try:
                    rp.write_text("1", encoding="utf-8")
                    break
                except OSError:
                    _tz.sleep(0.1)
            else:
                rp.write_text("1", encoding="utf-8")
    try:
        _reset_guest_zram()
        ql.ensure_zram_disks()
        for idx, lbl in ql.ZRAM_LABELS.items():
            assert pathlib.Path(f"/sys/block/zram{idx}/disksize").read_text().strip() == "67108864"
            assert "[lz4]" in pathlib.Path(f"/sys/block/zram{idx}/comp_algorithm").read_text()
            assert pathlib.Path(f"/sys/block/zram{idx}/queue/read_ahead_kb").read_text().strip() == "0"
            fs_t = subprocess.check_output(["blkid", "-p", "-s", "TYPE", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            fs_l = subprocess.check_output(["blkid", "-p", "-s", "LABEL", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            assert fs_t == "ntfs" and fs_l == lbl, f"Valódi zram{idx} NTFS hiba: type={fs_t}, label={fs_l} (elvárt {lbl})"
        # Valódi S4 zstd mentés -> kernel reset -> valódi S4 visszaállítás
        ql.save_zram_s4_state()
        for idx in ql.ZRAM_LABELS:
            assert (ql.ZRAM_SNAP_DIR / f"zram{idx}.img.zst").is_file()
        _reset_guest_zram()
        ql.ensure_zram_disks()
        for idx, lbl in ql.ZRAM_LABELS.items():
            assert not (ql.ZRAM_SNAP_DIR / f"zram{idx}.img.zst").exists()
            fs_t = subprocess.check_output(["blkid", "-p", "-s", "TYPE", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            fs_l = subprocess.check_output(["blkid", "-p", "-s", "LABEL", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            assert fs_t == "ntfs" and fs_l == lbl, f"Valódi zram{idx} S4 restore után NTFS hiba: {fs_t}/{fs_l}"
        # Valódi részleges S4 snapshot (1 db .zst + félkész .tmp) -> takarítás + tiszta mkfs.ntfs fallback
        _zkeys = sorted(ql.ZRAM_LABELS.keys())
        ql.ZRAM_SNAP_DIR.mkdir(parents=True, exist_ok=True)
        (ql.ZRAM_SNAP_DIR / f"zram{_zkeys[0]}.img.zst").write_bytes(b"PARTIAL_ORPHAN")
        (ql.ZRAM_SNAP_DIR / f"zram{_zkeys[-1]}.img.zst.tmp").write_bytes(b"HALF_WRITTEN")
        _reset_guest_zram()
        ql.ensure_zram_disks()
        assert not list(ql.ZRAM_SNAP_DIR.glob("*.zst")), "Részleges S4 snapshot nem törlődött!"
        for idx, lbl in ql.ZRAM_LABELS.items():
            fs_t = subprocess.check_output(["blkid", "-p", "-s", "TYPE", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            fs_l = subprocess.check_output(["blkid", "-p", "-s", "LABEL", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            assert fs_t == "ntfs" and fs_l == lbl, f"Valódi zram{idx} részleges S4 fallback NTFS hiba: {fs_t}/{fs_l}"
        # Valódi korrupt S4 snapshot -> tiszta mkfs.ntfs fallback valódi /dev/zram2..3 eszközökön
        ql.ZRAM_SNAP_DIR.mkdir(parents=True, exist_ok=True)
        for idx in ql.ZRAM_LABELS:
            (ql.ZRAM_SNAP_DIR / f"zram{idx}.img.zst").write_bytes(b"CORRUPT_REAL_ZRAM_ZST")
        _reset_guest_zram()
        ql.ensure_zram_disks()
        assert not list(ql.ZRAM_SNAP_DIR.glob("*.zst")), "Korrupt S4 snapshot nem törlődött!"
        for idx, lbl in ql.ZRAM_LABELS.items():
            fs_t = subprocess.check_output(["blkid", "-p", "-s", "TYPE", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            fs_l = subprocess.check_output(["blkid", "-p", "-s", "LABEL", "-o", "value", f"/dev/zram{idx}"], text=True).strip()
            assert fs_t == "ntfs" and fs_l == lbl, f"Valódi zram{idx} korrupt fallback NTFS hiba: {fs_t}/{fs_l}"
        print("OK [3A.2] Valódi kernel /dev/zram2..3 + valódi mkfs.ntfs + S4 zstd save/restore/partial/corrupt fallback zöld!")
    finally:
        _reset_guest_zram()
