#!/usr/bin/env python3
"""Symbiont V6 Patch 23: DOCK_RAM_BYTES (4 GiB) + Pre-Stop Watchdog + Stage 3 QMP stop/cont + S4 Flag.

- `daemon/symbiont-host-daemon.py`:
  * Külön `DOCK_RAM_BYTES = 4 GiB` (`SYMBIONT_DOCK_RAM_MIB=4096`) padló Stage 2 (`HOLLOW_TILE`) és
    Stage 3 (`QMP stop`) alatt (valós QMP balloon `PUNCH_HOLE`, mivel a Windows `balloon.sys` nem
    implementálja a `free-page-reporting`-et). Aktív munkában marad a 8 GiB `BASE_RAM_BYTES` padló,
    és `FOCUS_IN`-re azonnal visszaáll `max(BASE_RAM_BYTES, pre_hollow_ram_bytes)`.
  * Stage 3 (900s) alapértelmezett mód: `SYMBIONT_STAGE3_MODE=qmp_stop` (0% CPU, <10 ms QMP `cont`
    ébredés, nincs ACPI D3 GPU-PV szakadás). `SYMBIONT_STAGE3_MODE=s3` visszakapcsolja az ACPI S3-at,
    `off`/`hollow` pedig a 60s Hollow Tile szinten tartja a VM-et.
  * Előzetes 5-pontos aktivitás-watchdog (`_check_stage3_watchdog`), kizárólag a VM folyamataira
    (host Blender/ComfyUI soha nem blokkolja):
      1. `export_queue` nem üres (`/nitro/render_cache/export_queue`)
      2. Friss guest RAM-bővítés (`< 60s`) vagy alacsony szabad RAM (`< 1.5 GiB`)
      3. Aktív QEMU vCPU terhelés (`win11-symbiont` `/proc/<pid>/stat >= 15%`)
      4. Aktív GPU-PV terhelés (`guesthouse-daem` `/proc/<pid>/stat >= 10%`)
      5. Aktív VM/VirtIO-FS lemezírás (`win11-symbiont` + `virtiofsd` `/proc/<pid>/io >= 2 MiB/s`)
    + 2 egymást követő csendes minta (`STAGE3_QUIET_CHECKS=2`) és végső fagyasztás előtti újrellenőrzés.
  * Biztonságos `QMP cont` ébredés `FOCUS_IN`, `SPAWN_HEAD`, `PREPARE_S4`/`HIBERNATE_NOW` és
    `graceful_shutdown()` esetén is.
- `scripts/qemu-launch.py`:
  * Shutdown/S4 előtt `query-status == "paused"` -> azonnali `QMP cont`.
  * `SYMBIONT_ENABLE_S4=1` (alapból ON; `=0` azonnali tiszta `system_powerdown` + ZRAM clear fallback).
- `tests/ci/step_15.py`:
  * Új `7H` runtime teszt a 4 GiB/8 GiB padlóra, összes watchdog-ágra, QMP `stop`/`cont`-ra és S3/S4
    kapcsolókra.
"""
import pathlib
import re
import sys

DAEMON_PY = pathlib.Path("daemon/symbiont-host-daemon.py")
LAUNCH_PY = pathlib.Path("scripts/qemu-launch.py")
STEP15_PY = pathlib.Path("tests/ci/step_15.py")

DAEMON_WATCHDOG_CONSTS = 'DOCK_RAM_BYTES = int(os.environ.get("SYMBIONT_DOCK_RAM_MIB", "4096")) * 1024**2\nSTAGE3_MODE_DEFAULT = "qmp_stop"\nEXPORT_QUEUE_DIR = Path(os.environ.get("SYMBIONT_EXPORT_QUEUE_DIR", "/nitro/render_cache/export_queue"))\nSTAGE3_CPU_BUSY_PCT = float(os.environ.get("SYMBIONT_STAGE3_CPU_BUSY_PCT", "15.0"))\nSTAGE3_GH_CPU_BUSY_PCT = float(os.environ.get("SYMBIONT_STAGE3_GH_CPU_BUSY_PCT", "10.0"))\nSTAGE3_IO_BUSY_BPS = int(os.environ.get("SYMBIONT_STAGE3_IO_BUSY_BPS", str(2 * 1024 * 1024)))\nSTAGE3_MEM_QUIET_SEC = float(os.environ.get("SYMBIONT_STAGE3_MEM_QUIET_SEC", "60.0"))\nSTAGE3_QUIET_CHECKS = int(os.environ.get("SYMBIONT_STAGE3_QUIET_CHECKS", "2"))\nSTAGE3_WATCHDOG_INTERVAL_SEC = float(os.environ.get("SYMBIONT_STAGE3_WATCHDOG_INTERVAL_SEC", "5.0"))'
DAEMON_WATCHDOG_METHODS = '    @staticmethod\n    def _stage3_mode() -> str:\n        return os.environ.get("SYMBIONT_STAGE3_MODE", STAGE3_MODE_DEFAULT).strip().lower()\n\n    def _effective_ram_floor(self) -> int:\n        if not self.focused and (self.stage2_done or self.stage3_done):\n            return min(BASE_RAM_BYTES, max(2 * 1024**3, DOCK_RAM_BYTES))\n        return BASE_RAM_BYTES\n\n    def _reset_stage3_watchdog(self) -> None:\n        self._stage3_quiet_streak = 0\n        self._stage3_watchdog_reason = None\n        self._stage3_last_sample_ts = 0.0\n        self._stage3_prev_proc.clear()\n\n    @staticmethod\n    def _sample_vm_proc_activity() -> dict[int, tuple[str, int, int]]:\n        """O(1) /proc mintavétel kizárólag a VM folyamatokról (host Blender/ComfyUI ignorálva)."""\n        snap: dict[int, tuple[str, int, int]] = {}\n        proc_root = Path("/proc")\n        try:\n            entries = os.scandir(proc_root)\n        except OSError:\n            return snap\n        with entries:\n            for entry in entries:\n                if not entry.name.isdigit():\n                    continue\n                pid = int(entry.name)\n                try:\n                    comm = (proc_root / entry.name / "comm").read_text(encoding="utf-8", errors="ignore").strip()\n                except OSError:\n                    continue\n                if comm in ("win11-symbiont", "qemu-system-x86"):\n                    role = "qemu"\n                elif comm == "guesthouse-daem":\n                    role = "guesthouse"\n                elif comm == "virtiofsd":\n                    role = "virtiofsd"\n                else:\n                    continue\n\n                cpu_ticks = 0\n                if role in ("qemu", "guesthouse"):\n                    try:\n                        stat_txt = (proc_root / entry.name / "stat").read_text(encoding="utf-8", errors="ignore")\n                        rparen = stat_txt.rfind(")")\n                        if rparen != -1:\n                            fields = stat_txt[rparen + 2 :].split()\n                            if len(fields) > 12:\n                                cpu_ticks = int(fields[11]) + int(fields[12])\n                    except (OSError, ValueError):\n                        pass\n\n                write_bytes = 0\n                if role in ("qemu", "virtiofsd"):\n                    try:\n                        io_txt = (proc_root / entry.name / "io").read_text(encoding="utf-8", errors="ignore")\n                        for ln in io_txt.splitlines():\n                            if ln.startswith("write_bytes:"):\n                                write_bytes = int(ln.split(":", 1)[1].strip())\n                                break\n                    except (OSError, ValueError):\n                        pass\n\n                snap[pid] = (role, cpu_ticks, write_bytes)\n        return snap\n\n    def _export_queue_busy(self) -> bool:\n        try:\n            return EXPORT_QUEUE_DIR.is_dir() and any(EXPORT_QUEUE_DIR.iterdir())\n        except OSError:\n            return False\n\n    async def _check_stage3_watchdog(self) -> str | None:\n        """Előzetes aktivitás-watchdog QMP stop / S3 előtt. None = biztonságosan fagyasztható."""\n        now = time.monotonic()\n        if self._export_queue_busy():\n            self._stage3_quiet_streak = 0\n            self._stage3_watchdog_reason = "export_queue_nonempty"\n            return self._stage3_watchdog_reason\n\n        if self.last_expansion_time > 0.0 and (now - self.last_expansion_time) < STAGE3_MEM_QUIET_SEC:\n            self._stage3_quiet_streak = 0\n            self._stage3_watchdog_reason = "recent_ram_expansion"\n            return self._stage3_watchdog_reason\n\n        if self.mem_connected and self.guest_free_bytes < LOW_FREE_TRIGGER:\n            self._stage3_quiet_streak = 0\n            self._stage3_watchdog_reason = "guest_low_free_ram"\n            return self._stage3_watchdog_reason\n\n        if self._stage3_last_sample_ts > 0.0 and (now - self._stage3_last_sample_ts) < STAGE3_WATCHDOG_INTERVAL_SEC:\n            return self._stage3_watchdog_reason or "watchdog_interval_wait"\n\n        snap = await asyncio.to_thread(self._sample_vm_proc_activity)\n        if snap:\n            if self._stage3_last_sample_ts <= 0.0 or not self._stage3_prev_proc:\n                self._stage3_prev_proc = {pid: (ticks, wb) for pid, (_, ticks, wb) in snap.items()}\n                self._stage3_last_sample_ts = now\n                self._stage3_quiet_streak = 0\n                self._stage3_watchdog_reason = "watchdog_baseline"\n                return self._stage3_watchdog_reason\n\n            dt = max(0.001, now - self._stage3_last_sample_ts)\n            clk_tck = max(1, os.sysconf("SC_CLK_TCK"))\n            qemu_cpu_pct = 0.0\n            gh_cpu_pct = 0.0\n            vm_write_bps = 0.0\n\n            for pid, (role, ticks, wb) in snap.items():\n                prev = self._stage3_prev_proc.get(pid)\n                if prev is None:\n                    continue\n                prev_ticks, prev_wb = prev\n                d_ticks = max(0, ticks - prev_ticks)\n                d_wb = max(0, wb - prev_wb)\n                pct = (d_ticks / (clk_tck * dt)) * 100.0\n                if role == "qemu":\n                    qemu_cpu_pct += pct\n                    vm_write_bps += d_wb / dt\n                elif role == "guesthouse":\n                    gh_cpu_pct += pct\n                elif role == "virtiofsd":\n                    vm_write_bps += d_wb / dt\n\n            self._stage3_prev_proc = {pid: (ticks, wb) for pid, (_, ticks, wb) in snap.items()}\n            self._stage3_last_sample_ts = now\n\n            if qemu_cpu_pct >= STAGE3_CPU_BUSY_PCT:\n                self._stage3_quiet_streak = 0\n                self._stage3_watchdog_reason = f"qemu_cpu_busy({qemu_cpu_pct:.1f}%)"\n                return self._stage3_watchdog_reason\n            if gh_cpu_pct >= STAGE3_GH_CPU_BUSY_PCT:\n                self._stage3_quiet_streak = 0\n                self._stage3_watchdog_reason = f"gpupv_busy({gh_cpu_pct:.1f}%)"\n                return self._stage3_watchdog_reason\n            if vm_write_bps >= STAGE3_IO_BUSY_BPS:\n                self._stage3_quiet_streak = 0\n                self._stage3_watchdog_reason = f"vm_io_busy({vm_write_bps / (1024 * 1024):.1f}MiB/s)"\n                return self._stage3_watchdog_reason\n        else:\n            self._stage3_last_sample_ts = now\n\n        self._stage3_quiet_streak += 1\n        req_checks = max(1, STAGE3_QUIET_CHECKS)\n        if self._stage3_quiet_streak < req_checks:\n            self._stage3_watchdog_reason = f"quiet_confirm({self._stage3_quiet_streak}/{req_checks})"\n            return self._stage3_watchdog_reason\n\n        self._stage3_watchdog_reason = None\n        return None'
NEW_STAGE3_BLOCK = '        # 3. FÁZIS (900.0s): Watchdog-védett QMP stop + 4 GiB DOCK_RAM_BYTES (vagy opcionális ACPI S3)\n        mode = self._stage3_mode()\n        if idle_sec >= 900.0 and not self.stage3_done and mode not in ("off", "none", "hollow"):\n            busy_reason = await self._check_stage3_watchdog()\n            if busy_reason is not None:\n                self._write_status()\n                return\n            self.stage3_done = True\n            self._write_status()\n            await self.send_guest_ctrl("HOLLOW_TILE")\n            await asyncio.sleep(0.5)\n            if self.focused or self._focus_epoch != epoch or not self.stage3_done:\n                return\n            await self.set_balloon_bytes(DOCK_RAM_BYTES, wait_ack=True, min_bytes=DOCK_RAM_BYTES)\n            if self.focused or self._focus_epoch != epoch or not self.stage3_done:\n                return\n            if self._export_queue_busy() or (\n                self.last_expansion_time > 0.0 and (time.monotonic() - self.last_expansion_time) < STAGE3_MEM_QUIET_SEC\n            ):\n                self.stage3_done = False\n                self._stage3_quiet_streak = 0\n                self._stage3_watchdog_reason = "final_pre_stop_guard"\n                self._write_status()\n                return\n            if mode == "s3":\n                self._stage3_paused = False\n                await self.send_guest_ctrl("SLEEP_S3")\n            else:\n                res = await self.qmp_cmd({"execute": "stop"})\n                if "return" in res:\n                    self._stage3_paused = True\n                else:\n                    self.stage3_done = False\n                    self._stage3_paused = False\n                    self._stage3_quiet_streak = 0\n                    self._stage3_watchdog_reason = "qmp_stop_failed"\n                self._write_status()'
CI_STEP15_STAGE3_TEST = '\n# 7H. Stage 2/3 DOCK_RAM_BYTES (4 GiB) + pre-stop watchdog + QMP stop/cont + S3/S4 fallback teszt\nasync def _test_stage3_watchdog_and_qmp_stop():\n    import importlib.util as _ilu, json as _json, os as _os, pathlib as _pl, tempfile as _tf, time as _time\n    _spec = _ilu.spec_from_file_location("dm_s3_wd", str(_pl.Path("daemon/symbiont-host-daemon.py")))\n    _dm = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_dm)\n\n    with _tf.TemporaryDirectory(prefix="symbiont-s3wd-") as _td:\n        _tdir = _pl.Path(_td)\n        _eq = _tdir / "export_queue"; _eq.mkdir()\n        _dm.RUN_DIR = _tdir\n        _dm.QMP_SOCK = _tdir / "qmp.sock"; _dm.QMP_SOCK.write_text("", encoding="utf-8")\n        _dm.STATUS_FILE = _tdir / "status.json"\n        _dm.EXPORT_QUEUE_DIR = _eq\n        _dm.STAGE3_WATCHDOG_INTERVAL_SEC = 0.0\n        _dm.STAGE3_QUIET_CHECKS = 2\n\n        d = _dm.SymbiontHostDaemon()\n        qmp_calls, ctrl_calls = [], []\n        async def _fake_qmp(payload):\n            qmp_calls.append(payload)\n            if payload.get("execute") == "query-balloon":\n                return {"return": {"actual": d.target_ram_bytes}}\n            return {"return": {}}\n        async def _fake_ctrl(cmd):\n            ctrl_calls.append(cmd)\n        d.qmp_cmd = _fake_qmp\n        d.send_guest_ctrl = _fake_ctrl\n        d.set_ring0_c6_disable = lambda _b: None\n        d.set_compute_slices_cpus = lambda _s: None\n        d._recompress_idle_zram = lambda: None\n        async def _noop_comfy():\n            return None\n        d._release_comfy_vram_if_idle = _noop_comfy\n\n        # 0) Aktív módban 8 GiB padló, HOLLOW (Stage 2) alatt 4 GiB DOCK_RAM_BYTES padló\n        d.focused = True\n        await d.set_balloon_bytes(_dm.DOCK_RAM_BYTES)\n        assert d.target_ram_bytes == _dm.BASE_RAM_BYTES, d.target_ram_bytes\n        d.focused = False; d.stage1_done = True; d.stage2_done = True\n        d.pre_hollow_ram_bytes = 12 * 1024**3\n        await d.set_balloon_bytes(_dm.DOCK_RAM_BYTES)\n        assert d.target_ram_bytes == _dm.DOCK_RAM_BYTES == 4 * 1024**3, d.target_ram_bytes\n\n        # 1) export_queue nem üres -> stop blokkolva\n        (_eq / "job.mov").write_bytes(b"prores")\n        d.unfocused_since = _time.monotonic() - 950.0\n        await d.lifecycle_tick()\n        assert not d.stage3_done and d._stage3_watchdog_reason == "export_queue_nonempty", (d.stage3_done, d._stage3_watchdog_reason)\n        assert not any(c.get("execute") == "stop" for c in qmp_calls), qmp_calls\n        (_eq / "job.mov").unlink()\n\n        # 2) Friss RAM-bővítés -> stop blokkolva\n        d.last_expansion_time = _time.monotonic()\n        await d.lifecycle_tick()\n        assert not d.stage3_done and d._stage3_watchdog_reason == "recent_ram_expansion", d._stage3_watchdog_reason\n        d.last_expansion_time = 0.0\n\n        # 3) QEMU CPU, GPU-PV, VirtIO-FS I/O blokkolás -> 2 csendes minta -> 4 GiB dock + QMP stop!\n        hz = max(1, _os.sysconf("SC_CLK_TCK"))\n        _samples = iter([\n            {101: ("qemu", 100, 0), 102: ("guesthouse", 10, 0), 103: ("virtiofsd", 0, 0)},\n            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10, 0), 103: ("virtiofsd", 0, 0)},\n            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 0)},\n            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 8 * 1024 * 1024)},\n            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 8 * 1024 * 1024)},\n            {101: ("qemu", 100 + int(hz * 0.5), 0), 102: ("guesthouse", 10 + int(hz * 0.3), 0), 103: ("virtiofsd", 0, 8 * 1024 * 1024)},\n        ])\n        d._sample_vm_proc_activity = lambda: next(_samples)\n        d._reset_stage3_watchdog()\n        await d.lifecycle_tick()\n        assert not d.stage3_done and d._stage3_watchdog_reason == "watchdog_baseline"\n        d._stage3_last_sample_ts -= 1.0\n        await d.lifecycle_tick()\n        assert not d.stage3_done and (d._stage3_watchdog_reason or "").startswith("qemu_cpu_busy"), d._stage3_watchdog_reason\n        d._stage3_last_sample_ts -= 1.0\n        await d.lifecycle_tick()\n        assert not d.stage3_done and (d._stage3_watchdog_reason or "").startswith("gpupv_busy"), d._stage3_watchdog_reason\n        d._stage3_last_sample_ts -= 1.0\n        await d.lifecycle_tick()\n        assert not d.stage3_done and (d._stage3_watchdog_reason or "").startswith("vm_io_busy"), d._stage3_watchdog_reason\n        d._stage3_last_sample_ts -= 1.0\n        await d.lifecycle_tick()\n        assert not d.stage3_done and d._stage3_watchdog_reason == "quiet_confirm(1/2)", d._stage3_watchdog_reason\n        d._stage3_last_sample_ts -= 1.0\n        await d.lifecycle_tick()\n        assert d.stage3_done and d._stage3_paused, (d.stage3_done, d._stage3_paused)\n        assert d.target_ram_bytes == _dm.DOCK_RAM_BYTES, d.target_ram_bytes\n        assert any(c.get("execute") == "stop" for c in qmp_calls), qmp_calls\n        assert "SLEEP_S3" not in ctrl_calls, ctrl_calls\n        st = _json.loads(_dm.STATUS_FILE.read_text(encoding="utf-8"))\n        assert st["state"] == "PAUSED" and st["stage3_mode"] == "qmp_stop" and st["ram_target_mib"] == 4096, st\n\n        # 4) FOCUS_IN -> QMP cont + azonnali visszaállítás pre_hollow_ram_bytes (12 GiB, >= 8 GiB)!\n        qmp_calls.clear()\n        await d.on_focus_in()\n        assert not d.stage3_done and not d._stage3_paused\n        assert d.target_ram_bytes == 12 * 1024**3, d.target_ram_bytes\n        assert any(c.get("execute") == "cont" for c in qmp_calls), qmp_calls\n        assert not any(c.get("execute") == "system_wakeup" for c in qmp_calls), qmp_calls\n\n        # 5) Daemon graceful_shutdown paused VM mellett -> QMP cont\n        d.stage3_done = True; d._stage3_paused = True; qmp_calls.clear()\n        await d.graceful_shutdown()\n        assert any(c.get("execute") == "cont" for c in qmp_calls) and not d._stage3_paused and not d.stage3_done\n        d.running = True\n\n        # 6) SYMBIONT_STAGE3_MODE=s3 opció (legacy ACPI S3)\n        _os.environ["SYMBIONT_STAGE3_MODE"] = "s3"\n        try:\n            qmp_calls.clear(); ctrl_calls.clear()\n            d._sample_vm_proc_activity = lambda: {}\n            await d.on_focus_out()\n            d.stage1_done = True; d.stage2_done = True; d.pre_hollow_ram_bytes = _dm.BASE_RAM_BYTES; d.last_expansion_time = 0.0\n            d.unfocused_since = _time.monotonic() - 950.0\n            await d.lifecycle_tick()\n            await d.lifecycle_tick()\n            assert d.stage3_done and not d._stage3_paused and "SLEEP_S3" in ctrl_calls\n            await d.on_focus_in()\n            assert d.target_ram_bytes == _dm.BASE_RAM_BYTES\n            assert any(c.get("execute") == "system_wakeup" for c in qmp_calls)\n        finally:\n            _os.environ.pop("SYMBIONT_STAGE3_MODE", None)\n\n    ql_src = _pl.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")\n    assert \'if st == "paused":\' in ql_src and \'{"execute": "cont"}\' in ql_src, "qemu-launch.py paused->cont hiányzik!"\n    assert "SYMBIONT_ENABLE_S4" in ql_src, "qemu-launch.py SYMBIONT_ENABLE_S4 hiányzik!"\n    print("OK [7H] DOCK_RAM_BYTES (4 GiB) + pre-stop watchdog + QMP stop/cont + S3/S4 flagek zöld!")\n\nasyncio.run(_test_stage3_watchdog_and_qmp_stop())\n'


def patch_daemon(src: str) -> str:
    if "_check_stage3_watchdog" in src and "_stage3_paused" in src and "DOCK_RAM_BYTES" in src:
        print("Info [1/3]: daemon/symbiont-host-daemon.py már tartalmazza a DOCK_RAM_BYTES + Stage 3 watchdog patchet.")
        return src

    # 1. Watchdog + DOCK_RAM_BYTES konstansok a RING0_CPUS alá
    m_ring = re.search(r'(?m)^(RING0_CPUS\s*=\s*\[[^\]]+\])$', src)
    if not m_ring:
        sys.exit("HIBA [d-consts]: nem található a RING0_CPUS sor!")
    src = src[:m_ring.end()] + "\n\n" + DAEMON_WATCHDOG_CONSTS + src[m_ring.end():]

    # 2. __init__ állapotmezők a self.stage3_done = False alá
    init_anchor = "        self.stage3_done = False\n        self._shrink_in_flight = False"
    if src.count(init_anchor) != 1:
        sys.exit(f"HIBA [d-init]: elvárt 1 egyezés (stage3_done/_shrink_in_flight), kapott {src.count(init_anchor)}")
    src = src.replace(
        init_anchor,
        "        self.stage3_done = False\n"
        "        self._stage3_paused = False\n"
        "        self._stage3_quiet_streak = 0\n"
        "        self._stage3_watchdog_reason: str | None = None\n"
        "        self._stage3_last_sample_ts: float = 0.0\n"
        "        self._stage3_prev_proc: dict[int, tuple[int, int]] = {}\n"
        "        self._shrink_in_flight = False",
        1,
    )

    # 3. _current_state_label -> PAUSED vs S3_SLEEP
    old_lbl = '        if self.stage3_done:\n            return "S3_SLEEP"'
    if src.count(old_lbl) != 1:
        sys.exit(f"HIBA [d-label]: elvárt 1 egyezés (_current_state_label), kapott {src.count(old_lbl)}")
    src = src.replace(
        old_lbl,
        '        if self.stage3_done:\n            return "PAUSED" if self._stage3_paused else "S3_SLEEP"',
        1,
    )

    # 4. _write_status additív mezők (stage3_mode + watchdog_defer)
    old_st = '            "ctrl_connected": self._ctrl_connected,'
    if src.count(old_st) != 1:
        sys.exit(f"HIBA [d-status]: elvárt 1 egyezés (ctrl_connected), kapott {src.count(old_st)}")
    src = src.replace(
        old_st,
        '            "ctrl_connected": self._ctrl_connected,\n'
        '            "stage3_mode": self._stage3_mode(),\n'
        '            "watchdog_defer": self._stage3_watchdog_reason,',
        1,
    )

    # 5. connect_qmp reset
    old_cq = (
        "            self.stage1_done = False\n"
        "            self.stage2_done = False\n"
        "            self.stage3_done = False"
    )
    if src.count(old_cq) != 1:
        sys.exit(f"HIBA [d-cq]: elvárt 1 egyezés (connect_qmp reset), kapott {src.count(old_cq)}")
    src = src.replace(
        old_cq,
        old_cq + "\n            self._stage3_paused = False\n            self._reset_stage3_watchdog()",
        1,
    )

    # 6. set_balloon_bytes -> dinamikus floor (8 GiB aktív / 4 GiB DOCK_RAM_BYTES Stage 2/3-ban)
    old_sb_sig = "    async def set_balloon_bytes(self, new_bytes: int, wait_ack: bool = False) -> None:"
    if src.count(old_sb_sig) != 1:
        sys.exit(f"HIBA [d-sb-sig]: elvárt 1 egyezés (set_balloon_bytes), kapott {src.count(old_sb_sig)}")
    src = src.replace(
        old_sb_sig,
        "    async def set_balloon_bytes(self, new_bytes: int, wait_ack: bool = False, min_bytes: int | None = None) -> None:",
        1,
    )
    m_clamp = re.search(
        r'(?m)^([ ]+)(clamped\s*=\s*)max\(BASE_RAM_BYTES,\s*min\(MAX_RAM_BYTES,([^\n]+)\)\)$',
        src,
    )
    if not m_clamp:
        sys.exit("HIBA [d-sb-clamp]: nem található a set_balloon_bytes clamp sor!")
    ind = m_clamp.group(1)
    src = (
        src[:m_clamp.start()]
        + f"{ind}floor_bytes = self._effective_ram_floor() if min_bytes is None else min_bytes\n"
        + f"{ind}{m_clamp.group(2)}max(floor_bytes, min(MAX_RAM_BYTES,{m_clamp.group(3)}))"
        + src[m_clamp.end():]
    )

    # 7. Watchdog + _effective_ram_floor metódusok beszúrása a _wake_active_state elé
    wake_sig = "    async def _wake_active_state(self, wakeup_delay: float = 0.0) -> None:"
    if src.count(wake_sig) != 1:
        sys.exit(f"HIBA [d-wake-sig]: elvárt 1 egyezés (_wake_active_state), kapott {src.count(wake_sig)}")
    src = src.replace(wake_sig, DAEMON_WATCHDOG_METHODS + "\n\n" + wake_sig, 1)

    # 8. _wake_active_state: paused -> QMP cont, S3 -> system_wakeup, + 8G+ RAM restore + watchdog reset
    old_wake_s3 = (
        "        if self.stage3_done:\n"
        '            await self.qmp_cmd({"execute": "system_wakeup"})\n'
        "            if wakeup_delay > 0.0:\n"
        "                await asyncio.sleep(wakeup_delay)"
    )
    if src.count(old_wake_s3) != 1:
        sys.exit(f"HIBA [d-wake-s3]: elvárt 1 egyezés (wake stage3), kapott {src.count(old_wake_s3)}")
    src = src.replace(
        old_wake_s3,
        "        if self.stage3_done:\n"
        "            if self._stage3_paused:\n"
        '                await self.qmp_cmd({"execute": "cont"})\n'
        "                self._stage3_paused = False\n"
        "            else:\n"
        '                await self.qmp_cmd({"execute": "system_wakeup"})\n'
        "                if wakeup_delay > 0.0:\n"
        "                    await asyncio.sleep(wakeup_delay)",
        1,
    )
    old_wake_ram = (
        "        if self.stage2_done and self.pre_hollow_ram_bytes > self.target_ram_bytes:\n"
        "            await self.set_balloon_bytes(self.pre_hollow_ram_bytes, wait_ack=False)\n"
        "            self.last_expansion_time = time.monotonic()"
    )
    if src.count(old_wake_ram) != 1:
        sys.exit(f"HIBA [d-wake-ram]: elvárt 1 egyezés (wake RAM restore), kapott {src.count(old_wake_ram)}")
    src = src.replace(
        old_wake_ram,
        "        restore_bytes = max(BASE_RAM_BYTES, self.pre_hollow_ram_bytes)\n"
        "        if (self.stage2_done or self.stage3_done) and restore_bytes > self.target_ram_bytes:\n"
        "            await self.set_balloon_bytes(restore_bytes, wait_ack=False, min_bytes=BASE_RAM_BYTES)\n"
        "            self.last_expansion_time = time.monotonic()",
        1,
    )
    old_wake_end = (
        "        self.stage1_done = False\n"
        "        self.stage2_done = False\n"
        "        self.stage3_done = False\n"
        "        self._write_status()"
    )
    if src.count(old_wake_end) != 1:
        sys.exit(f"HIBA [d-wake-end]: elvárt 1 egyezés (wake reset), kapott {src.count(old_wake_end)}")
    src = src.replace(
        old_wake_end,
        "        self.stage1_done = False\n"
        "        self.stage2_done = False\n"
        "        self.stage3_done = False\n"
        "        self._stage3_paused = False\n"
        "        self._reset_stage3_watchdog()\n"
        "        self._write_status()",
        1,
    )

    # 9. on_focus_out -> reset watchdog
    old_fo = (
        "        self.unfocused_since = time.monotonic()\n"
        "        self._write_status()"
    )
    if src.count(old_fo) != 1:
        sys.exit(f"HIBA [d-fo]: elvárt 1 egyezés (on_focus_out), kapott {src.count(old_fo)}")
    src = src.replace(
        old_fo,
        "        self.unfocused_since = time.monotonic()\n"
        "        self._reset_stage3_watchdog()\n"
        "        self._write_status()",
        1,
    )

    # 10. Stage 2 (HOLLOW_TILE) / scaler shrink: ha a scaler még BASE_RAM_BYTES-hez vág, engedje le _effective_ram_floor()-ig
    src = src.replace(
        "target_shrink = max(BASE_RAM_BYTES,",
        "target_shrink = max(self._effective_ram_floor(),",
    )
    src = src.replace(
        "new_target = max(BASE_RAM_BYTES,",
        "new_target = max(self._effective_ram_floor(),",
    )

    # 11. Stage 3 blokk cseréje watchdog + 4 GiB DOCK + QMP stop/S3 ágra
    m_s3 = re.search(
        r'(?ms)^        # 3\. FÁZIS \(900\.0s\):.*?await self\.send_guest_ctrl\("SLEEP_S3"\)',
        src,
    )
    if not m_s3:
        sys.exit("HIBA [d-stage3]: nem található a 3. FÁZIS (900.0s) blokk a symbiont-host-daemon.py-ban!")
    src = src[:m_s3.start()] + NEW_STAGE3_BLOCK + src[m_s3.end():]

    # 12. graceful_shutdown -> ha paused, ébressze fel QMP cont-tal bezárás előtt
    m_gs = re.search(
        r'(?ms)(async def graceful_shutdown\(self\) -> None:.*?)(        if self\.qmp_writer is not None and not self\.qmp_writer\.is_closing\(\):)',
        src,
    )
    if not m_gs:
        sys.exit("HIBA [d-gs]: nem található a qmp_writer ág a graceful_shutdown()-ban!")
    src = (
        src[:m_gs.start(2)]
        + "        if self._stage3_paused:\n"
        + "            try:\n"
        + '                await self.qmp_cmd({"execute": "cont"})\n'
        + "            except Exception:\n"
        + "                pass\n"
        + "            self._stage3_paused = False\n"
        + "            self.stage3_done = False\n"
        + src[m_gs.start(2):]
    )

    # 13. handle_ctrl_client -> PREPARE_S4 / HIBERNATE_NOW / SLEEP_S3 előtt cont, ha paused
    old_ctrl = (
        '            if cmd in ("PREPARE_S4", "HIBERNATE_NOW", "SLEEP_S3"):\n'
        "                self.stage3_done = True\n"
        "                self._write_status()"
    )
    if src.count(old_ctrl) != 1:
        sys.exit(f"HIBA [d-ctrl]: elvárt 1 egyezés (handle_ctrl_client S4), kapott {src.count(old_ctrl)}")
    src = src.replace(
        old_ctrl,
        '            if cmd in ("PREPARE_S4", "HIBERNATE_NOW", "SLEEP_S3"):\n'
        "                if self._stage3_paused:\n"
        '                    await self.qmp_cmd({"execute": "cont"})\n'
        "                    self._stage3_paused = False\n"
        "                self.stage3_done = True\n"
        "                self._write_status()",
        1,
    )

    print("OK [1/3] daemon/symbiont-host-daemon.py frissítve (DOCK_RAM_BYTES=4G + pre-stop watchdog + QMP stop/cont).")
    return src


def patch_qemu_launch(src: str) -> str:
    if 'if st == "paused":' in src and "SYMBIONT_ENABLE_S4" in src:
        print("Info [2/3]: scripts/qemu-launch.py már tartalmazza a paused->cont + SYMBIONT_ENABLE_S4 patchet.")
        return src

    # 1. Shutdown wake: paused -> QMP cont (S3 suspended -> system_wakeup mellett)
    old_susp = (
        '                if st == "suspended":\n'
        '                    qmp_exec(qmp_sock, qmp_buf, {"execute": "system_wakeup"}, pending_events)\n'
        "                    time.sleep(0.5)"
    )
    if src.count(old_susp) != 1:
        sys.exit(f"HIBA [q-susp]: elvárt 1 egyezés (suspended wake), kapott {src.count(old_susp)}")
    src = src.replace(
        old_susp,
        '                if st == "paused":\n'
        '                    qmp_exec(qmp_sock, qmp_buf, {"execute": "cont"}, pending_events)\n'
        "                    time.sleep(0.2)\n"
        '                elif st == "suspended":\n'
        '                    qmp_exec(qmp_sock, qmp_buf, {"execute": "system_wakeup"}, pending_events)\n'
        "                    time.sleep(0.5)",
        1,
    )

    # 2. SYMBIONT_ENABLE_S4 (alapértelmezett 1 = on; 0 = tiszta system_powerdown)
    old_s4 = '            s4_sent = send_guest_line(b"PREPARE_S4\\n")'
    if src.count(old_s4) != 1:
        sys.exit(f"HIBA [q-s4]: elvárt 1 egyezés (PREPARE_S4), kapott {src.count(old_s4)}")
    src = src.replace(
        old_s4,
        '            enable_s4 = os.environ.get("SYMBIONT_ENABLE_S4", "1").strip().lower() not in ("0", "false", "off", "no")\n'
        '            s4_sent = send_guest_line(b"PREPARE_S4\\n") if enable_s4 else False',
        1,
    )

    print("OK [2/3] scripts/qemu-launch.py frissítve (paused->cont + SYMBIONT_ENABLE_S4).")
    return src


def patch_step15(src: str) -> str:
    if "_test_stage3_watchdog_and_qmp_stop" in src:
        print("Info [3/3]: tests/ci/step_15.py már tartalmazza a 7H Stage 3 watchdog tesztet.")
        return src
    s3_hits = [
        f"  {i}: {ln}"
        for i, ln in enumerate(src.splitlines(), 1)
        if any(k in ln for k in ("SLEEP_S3", "S3_SLEEP", "system_wakeup")) and "SYMBIONT_STAGE3_MODE" not in ln
    ]
    if s3_hits:
        print("[INFO] Meglévő S3 hivatkozások a tests/ci/step_15.py-ban (ellenőrizd a step_15 futásánál):")
        for h in s3_hits[:12]:
            print(h)
    out = src.rstrip() + "\n" + CI_STEP15_STAGE3_TEST.lstrip()
    print("OK [3/3] tests/ci/step_15.py bővítve a 7H DOCK_RAM_BYTES + Stage 3 watchdog + QMP stop/cont teszttel.")
    return out


def main() -> None:
    d_src = DAEMON_PY.read_text(encoding="utf-8")
    d_out = patch_daemon(d_src)
    assert "\r\n" not in d_out
    DAEMON_PY.write_text(d_out, encoding="utf-8", newline="\n")

    q_src = LAUNCH_PY.read_text(encoding="utf-8")
    q_out = patch_qemu_launch(q_src)
    assert "\r\n" not in q_out
    LAUNCH_PY.write_text(q_out, encoding="utf-8", newline="\n")

    if STEP15_PY.is_file():
        s15_src = STEP15_PY.read_text(encoding="utf-8")
        s15_out = patch_step15(s15_src)
        assert "\r\n" not in s15_out
        STEP15_PY.write_text(s15_out, encoding="utf-8", newline="\n")
    else:
        print("Info [3/3]: tests/ci/step_15.py nem található ebben a munkakönyvtárban (kihagyva).")

    print("OK Patch 23 alkalmazva.")


if __name__ == "__main__":
    main()
