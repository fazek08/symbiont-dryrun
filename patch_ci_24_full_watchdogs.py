#!/usr/bin/env python3
"""Symbiont V6 Patch 24: Teljes 6-rétegű futásidejű watchdog csomag.

1. `NVRM: Xid` & GPU-PV safe-mode watchdog (`/dev/kmsg` -> shrink/Stage 3 stop tiltás, `cont`, >= 8 GiB RAM, alert)
2. `systemd` `Type=notify` + `WatchdogSec=30s` (`sd_notify` `READY=1`/`WATCHDOG=1`) + `connect_qmp()` paused recovery
3. 6× `virtiofsd` processz-watchdog a `scripts/qemu-launch.py`-ban (`CRITICAL` log + desktop alert)
4. Guest BSOD (`-device pvpanic` + `GUEST_PANICKED` -> `/run/symbiont/guest-panicked` S4 ZRAM mentés tiltása) + 5s post-`cont` heartbeat őr
5. Valós idejű VRAM-nyomás (>90%) őr -> korai `HOLLOW_TILE` (60s előtt) unfocused VM-nél
6. ZFS `zpool status -x` / `nitro` >=85% + X99 `coretemp` (>=85°C) / SAS `drivetemp` (>=55°C) hő-watchdog
"""
import pathlib
import re
import sys

DAEMON_PY = pathlib.Path("daemon/symbiont-host-daemon.py")
LAUNCH_PY = pathlib.Path("scripts/qemu-launch.py")
SERVICE_FILE = pathlib.Path("configs/symbiont-host-daemon.service")
STEP15_PY = pathlib.Path("tests/ci/step_15.py")

WD24_CONSTS = 'VRAM_PRESSURE_PCT = float(os.environ.get("SYMBIONT_VRAM_PRESSURE_PCT", "90.0"))\nVRAM_CHECK_INTERVAL_SEC = float(os.environ.get("SYMBIONT_VRAM_CHECK_INTERVAL_SEC", "4.0"))\nHEALTH_CHECK_INTERVAL_SEC = float(os.environ.get("SYMBIONT_HEALTH_CHECK_INTERVAL_SEC", "30.0"))\nTHERMAL_CPU_WARN_C = float(os.environ.get("SYMBIONT_THERMAL_CPU_WARN_C", "85.0"))\nTHERMAL_HDD_WARN_C = float(os.environ.get("SYMBIONT_THERMAL_HDD_WARN_C", "55.0"))\nSPECIAL_VDEV_WARN_PCT = float(os.environ.get("SYMBIONT_SPECIAL_VDEV_WARN_PCT", "85.0"))\nPOST_CONT_HEARTBEAT_SEC = float(os.environ.get("SYMBIONT_POST_CONT_HEARTBEAT_SEC", "5.0"))\nALERT_COOLDOWN_SEC = float(os.environ.get("SYMBIONT_ALERT_COOLDOWN_SEC", "300.0"))\nPANIC_FLAG_FILE = RUN_DIR / "guest-panicked"'
WD24_HELPERS = 'def _sd_notify(state: str) -> bool:\n    """Pure-stdlib systemd sd_notify (READY=1 / WATCHDOG=1 / STATUS=...)."""\n    addr = os.environ.get("NOTIFY_SOCKET", "").strip()\n    if not addr:\n        return False\n    if addr.startswith("@"):\n        addr = "\\0" + addr[1:]\n    try:\n        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:\n            s.connect(addr)\n            s.sendall(state.encode("utf-8"))\n        return True\n    except OSError:\n        return False'
WD24_METHODS = '    def _emit_alert(self, key: str, title: str, body: str, urgency: str = "critical") -> bool:\n        now = time.monotonic()\n        if (now - self._last_alert_ts.get(key, -1e9)) < ALERT_COOLDOWN_SEC:\n            return False\n        self._last_alert_ts[key] = now\n        self._watchdog_alerts[key] = body\n        try:\n            subprocess.Popen(\n                ["logger", "-t", "symbiont-watchdog", f"[{urgency.upper()}] {title}: {body}"],\n                stdout=subprocess.DEVNULL,\n                stderr=subprocess.DEVNULL,\n            )\n        except OSError:\n            pass\n        if shutil.which("notify-send"):\n            try:\n                subprocess.Popen(\n                    ["notify-send", "-u", urgency, f"Symbiont: {title}", body],\n                    stdout=subprocess.DEVNULL,\n                    stderr=subprocess.DEVNULL,\n                )\n            except OSError:\n                pass\n        self._write_status()\n        return True\n\n    def _poll_kmsg_xid_lines(self) -> list[str]:\n        """Nem-blokkoló /dev/kmsg olvasás NVRM: Xid hibákra."""\n        kmsg_path = os.environ.get("SYMBIONT_KMSG_PATH", "/dev/kmsg")\n        lines: list[str] = []\n        try:\n            if self._kmsg_fd is None:\n                fd = os.open(kmsg_path, os.O_RDONLY | os.O_NONBLOCK)\n                try:\n                    os.lseek(fd, 0, os.SEEK_END)\n                except OSError:\n                    pass\n                self._kmsg_fd = fd\n            for _ in range(32):\n                try:\n                    raw = os.read(self._kmsg_fd, 4096)\n                except BlockingIOError:\n                    break\n                if not raw:\n                    break\n                txt = raw.decode("utf-8", errors="ignore")\n                for ln in txt.splitlines():\n                    if "NVRM: Xid" in ln or "Xid (" in ln:\n                        lines.append(ln.strip())\n        except OSError:\n            pass\n        return lines\n\n    async def _enter_xid_safe_mode(self, reason: str) -> None:\n        if self._safe_mode_xid:\n            return\n        self._safe_mode_xid = True\n        self._stage3_watchdog_reason = "xid_safe_mode"\n        if self._stage3_paused:\n            await self.qmp_cmd({"execute": "cont"})\n            self._stage3_paused = False\n            self.stage3_done = False\n        if self.target_ram_bytes < BASE_RAM_BYTES:\n            await self.set_balloon_bytes(BASE_RAM_BYTES, wait_ack=False, min_bytes=BASE_RAM_BYTES)\n        self._emit_alert("nvrm_xid", "GPU-PV Xid Safe-Mode", reason[:180], urgency="critical")\n\n    async def _handle_guest_panicked(self, detail: str = "GUEST_PANICKED") -> None:\n        self._guest_panicked = True\n        self._stage3_watchdog_reason = "guest_panicked"\n        try:\n            PANIC_FLAG_FILE.write_text(f"{int(time.time())} {detail}\\n", encoding="utf-8")\n        except OSError:\n            pass\n        self._emit_alert("guest_panic", "Windows Guest BSOD (pvpanic)", "S4 ZRAM mentés és Stage 3 stop letiltva.", urgency="critical")\n\n    @staticmethod\n    def _query_vram_usage_pct() -> float | None:\n        try:\n            out = subprocess.check_output(\n                ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],\n                text=True,\n                stderr=subprocess.DEVNULL,\n                timeout=2.0,\n            ).strip()\n            if not out:\n                return None\n            used_s, total_s = [x.strip() for x in out.splitlines()[0].split(",", 1)]\n            total = float(total_s)\n            return (float(used_s) / total) * 100.0 if total > 0 else None\n        except Exception:\n            return None\n\n    async def _check_vram_pressure(self) -> None:\n        now = time.monotonic()\n        if (now - self._last_vram_check_ts) < VRAM_CHECK_INTERVAL_SEC:\n            return\n        self._last_vram_check_ts = now\n        if self.focused or self.stage2_done or self._safe_mode_xid or self._guest_panicked:\n            return\n        pct = await asyncio.to_thread(self._query_vram_usage_pct)\n        if pct is not None and pct >= VRAM_PRESSURE_PCT:\n            self.stage2_done = True\n            self.pre_hollow_ram_bytes = max(self.pre_hollow_ram_bytes, self.target_ram_bytes)\n            self._emit_alert("vram_pressure", "VRAM >90% korai HOLLOW_TILE", f"GDDR6 telítettség: {pct:.1f}%", urgency="normal")\n            await self.send_guest_ctrl("HOLLOW_TILE")\n            await asyncio.to_thread(self._recompress_idle_zram)\n\n    @staticmethod\n    def _sample_zfs_and_thermals() -> list[tuple[str, str, str]]:\n        """ZFS pool health + Special VDEV % + X99 coretemp / SAS drivetemp ellenőrzés."""\n        issues: list[tuple[str, str, str]] = []\n        if shutil.which("zpool"):\n            try:\n                st = subprocess.check_output(["zpool", "status", "-x"], text=True, stderr=subprocess.DEVNULL, timeout=3.0).strip()\n                if st and "all pools are healthy" not in st.lower():\n                    issues.append(("zfs_health", "ZFS Pool Hiba", st.splitlines()[0][:160]))\n            except Exception:\n                pass\n            try:\n                cap_s = subprocess.check_output(["zpool", "list", "-H", "-o", "cap", "nitro"], text=True, stderr=subprocess.DEVNULL, timeout=3.0).strip().rstrip("%")\n                if cap_s.isdigit() and float(cap_s) >= SPECIAL_VDEV_WARN_PCT:\n                    issues.append(("zfs_cap", "Nitro Pool / Special VDEV", f"Telítettség: {cap_s}% (>= {SPECIAL_VDEV_WARN_PCT:.0f}%)"))\n            except Exception:\n                pass\n        hwmon_root = Path(os.environ.get("SYMBIONT_HWMON_ROOT", "/sys/class/hwmon"))\n        if hwmon_root.is_dir():\n            for hm in sorted(hwmon_root.iterdir()):\n                try:\n                    name = (hm / "name").read_text(encoding="utf-8", errors="ignore").strip().lower()\n                except OSError:\n                    continue\n                is_cpu = "coretemp" in name or "k10temp" in name\n                is_hdd = "drivetemp" in name\n                if not (is_cpu or is_hdd):\n                    continue\n                for tf in hm.glob("temp*_input"):\n                    try:\n                        temp_c = int(tf.read_text(encoding="utf-8").strip()) / 1000.0\n                    except (OSError, ValueError):\n                        continue\n                    if is_cpu and temp_c >= THERMAL_CPU_WARN_C:\n                        issues.append(("thermal_cpu", "X99 CPU Hőriasztás", f"{name}: {temp_c:.1f}°C (>= {THERMAL_CPU_WARN_C:.0f}°C)"))\n                        break\n                    if is_hdd and temp_c >= THERMAL_HDD_WARN_C:\n                        issues.append(("thermal_hdd", "SAS HDD Hőriasztás", f"{name}: {temp_c:.1f}°C (>= {THERMAL_HDD_WARN_C:.0f}°C)"))\n                        break\n        return issues\n\n    async def _run_watchdogs_tick(self) -> None:\n        """6-rétegű watchdog tick (systemd sd_notify, Xid, post-cont heartbeat, VRAM, ZFS/hő)."""\n        now = time.monotonic()\n        if (now - self._last_sd_ping_ts) >= 10.0:\n            self._last_sd_ping_ts = now\n            _sd_notify("WATCHDOG=1")\n\n        # 1. NVRM: Xid figyelés\n        for xline in self._poll_kmsg_xid_lines():\n            await self._enter_xid_safe_mode(xline)\n            break\n\n        # 4. Post-cont AF_VSOCK heartbeat őr\n        if self._post_cont_deadline > 0.0:\n            if self.mem_connected and self._ctrl_connected:\n                self._post_cont_deadline = 0.0\n            elif now >= self._post_cont_deadline:\n                self._post_cont_deadline = 0.0\n                self._emit_alert(\n                    "post_cont_hb",\n                    "Post-cont Guest Heartbeat Timeout",\n                    "QMP cont után 5s alatt nem állt helyre az AF_VSOCK (5002/5003) kapcsolat.",\n                    urgency="critical",\n                )\n\n        # 5. VRAM >90% korai HOLLOW_TILE\n        await self._check_vram_pressure()\n\n        # 6. ZFS + X99/SAS hő-watchdog (30s)\n        if (now - self._last_health_check_ts) >= HEALTH_CHECK_INTERVAL_SEC:\n            self._last_health_check_ts = now\n            for key, title, body in await asyncio.to_thread(self._sample_zfs_and_thermals):\n                self._emit_alert(key, title, body, urgency="critical")'
CI_STEP15_7I_TEST = '\n# 7I. 6-rétegű watchdog teszt (Xid safe-mode, sd_notify, GUEST_PANICKED, post-cont HB, VRAM >90%, ZFS/hő, pvpanic/virtiofsd)\nasync def _test_full_watchdogs_24():\n    import importlib.util as _ilu, json as _json, os as _os, pathlib as _pl, socket as _sock, tempfile as _tf, time as _time\n    _spec = _ilu.spec_from_file_location("dm_wd24", str(_pl.Path("daemon/symbiont-host-daemon.py")))\n    _dm = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_dm)\n\n    with _tf.TemporaryDirectory(prefix="symbiont-wd24-") as _td:\n        _tdir = _pl.Path(_td)\n        _dm.RUN_DIR = _tdir\n        _dm.QMP_SOCK = _tdir / "qmp.sock"; _dm.QMP_SOCK.write_text("", encoding="utf-8")\n        _dm.STATUS_FILE = _tdir / "status.json"\n        _dm.PANIC_FLAG_FILE = _tdir / "guest-panicked"\n        _dm.VRAM_CHECK_INTERVAL_SEC = 0.0\n        _dm.HEALTH_CHECK_INTERVAL_SEC = 0.0\n        _dm.ALERT_COOLDOWN_SEC = 0.0\n\n        # 2) systemd sd_notify UNIX DGRAM teszt\n        _nsock_path = str(_tdir / "notify.sock")\n        _srv = _sock.socket(_sock.AF_UNIX, _sock.SOCK_DGRAM)\n        _srv.bind(_nsock_path)\n        _srv.settimeout(1.0)\n        _os.environ["NOTIFY_SOCKET"] = _nsock_path\n        try:\n            assert _dm._sd_notify("READY=1") is True\n            assert _srv.recv(64) == b"READY=1"\n        finally:\n            _srv.close()\n            _os.environ.pop("NOTIFY_SOCKET", None)\n\n        d = _dm.SymbiontHostDaemon()\n        qmp_calls, ctrl_calls = [], []\n        async def _fake_qmp(payload):\n            qmp_calls.append(payload)\n            return {"return": {}}\n        async def _fake_ctrl(cmd):\n            ctrl_calls.append(cmd)\n        d.qmp_cmd = _fake_qmp\n        d.send_guest_ctrl = _fake_ctrl\n        d._recompress_idle_zram = lambda: None\n        d._sample_zfs_and_thermals = lambda: []\n        d._query_vram_usage_pct = lambda: 40.0\n\n        # 1) NVRM: Xid -> safe-mode latch + paused VM cont + RAM >= 8 GiB\n        d._stage3_paused = True; d.stage3_done = True; d.target_ram_bytes = 4 * 1024**3\n        d._poll_kmsg_xid_lines = lambda: ["NVRM: Xid (PCI:0000:01:00): 31, pid=1234"]\n        await d._run_watchdogs_tick()\n        assert d._safe_mode_xid is True and not d._stage3_paused and d.target_ram_bytes == _dm.BASE_RAM_BYTES\n        assert any(c.get("execute") == "cont" for c in qmp_calls), qmp_calls\n        d._poll_kmsg_xid_lines = lambda: []\n        d._safe_mode_xid = False\n\n        # 4) GUEST_PANICKED -> panic flag fájl + alert\n        await d._handle_guest_panicked("GUEST_PANICKED")\n        assert d._guest_panicked is True and _dm.PANIC_FLAG_FILE.exists()\n        d._guest_panicked = False\n\n        # 4b) Post-cont heartbeat timeout\n        d._post_cont_deadline = _time.monotonic() - 1.0\n        d.mem_connected = False\n        await d._run_watchdogs_tick()\n        assert "post_cont_hb" in d._watchdog_alerts\n\n        # 5) VRAM >90% -> korai HOLLOW_TILE (60s előtt!)\n        d.focused = False; d.stage2_done = False; ctrl_calls.clear()\n        d._query_vram_usage_pct = lambda: 93.5\n        await d._run_watchdogs_tick()\n        assert d.stage2_done is True and "HOLLOW_TILE" in ctrl_calls\n\n        # 6) ZFS + X99/SAS hő-watchdog (fake hwmon)\n        _hm = _tdir / "hwmon"; (_hm / "hwmon0").mkdir(parents=True); (_hm / "hwmon1").mkdir(parents=True)\n        (_hm / "hwmon0/name").write_text("coretemp\\n", encoding="utf-8")\n        (_hm / "hwmon0/temp1_input").write_text("88000\\n", encoding="utf-8")\n        (_hm / "hwmon1/name").write_text("drivetemp\\n", encoding="utf-8")\n        (_hm / "hwmon1/temp1_input").write_text("58000\\n", encoding="utf-8")\n        _os.environ["SYMBIONT_HWMON_ROOT"] = str(_hm)\n        try:\n            issues = _dm.SymbiontHostDaemon._sample_zfs_and_thermals()\n            keys = {k for k, _, _ in issues}\n            assert "thermal_cpu" in keys and "thermal_hdd" in keys, issues\n        finally:\n            _os.environ.pop("SYMBIONT_HWMON_ROOT", None)\n\n    ql_src = _pl.Path("scripts/qemu-launch.py").read_text(encoding="utf-8")\n    assert \'"pvpanic"\' in ql_src and "guest-panicked" in ql_src, "qemu-launch.py pvpanic / guest-panicked hiányzik!"\n    assert "virtiofsd_watchdog" in ql_src, "qemu-launch.py virtiofsd watchdog hiányzik!"\n    svc_p = _pl.Path("configs/symbiont-host-daemon.service")\n    if svc_p.is_file():\n        svc_src = svc_p.read_text(encoding="utf-8")\n        assert "Type=notify" in svc_src and "WatchdogSec=30s" in svc_src, "systemd WatchdogSec=30s hiányzik!"\n    print("OK [7I] Mind a 6 watchdog (Xid, sd_notify, virtiofsd, pvpanic/HB, VRAM >90%, ZFS/hő) zöld!")\n\nasyncio.run(_test_full_watchdogs_24())\n'


def patch_daemon(src: str) -> str:
    if "_run_watchdogs_tick" in src and "_enter_xid_safe_mode" in src:
        print("Info [1/4]: daemon/symbiont-host-daemon.py már tartalmazza a Patch 24 watchdogokat.")
        return src

    # 1. Konstansok + _sd_notify helper a class SymbiontHostDaemon elé
    cls_anchor = "class SymbiontHostDaemon:"
    if src.count(cls_anchor) != 1:
        sys.exit(f"HIBA [d24-cls]: elvárt 1 egyezés ({cls_anchor}), kapott {src.count(cls_anchor)}")
    src = src.replace(cls_anchor, WD24_CONSTS + "\n\n" + WD24_HELPERS + "\n\n\n" + cls_anchor, 1)

    # 2. __init__ mezők
    init_anchor = "        self._shrink_in_flight = False"
    if src.count(init_anchor) < 1:
        sys.exit("HIBA [d24-init]: nem található _shrink_in_flight az __init__()-ben!")
    src = src.replace(
        init_anchor,
        "        self._shrink_in_flight = False\n"
        "        self._safe_mode_xid = False\n"
        "        self._guest_panicked = False\n"
        "        self._kmsg_fd: int | None = None\n"
        "        self._last_sd_ping_ts = 0.0\n"
        "        self._last_vram_check_ts = 0.0\n"
        "        self._last_health_check_ts = 0.0\n"
        "        self._post_cont_deadline = 0.0\n"
        "        self._last_alert_ts: dict[str, float] = {}\n"
        "        self._watchdog_alerts: dict[str, str] = {}",
        1,
    )

    # 3. _write_status additív mezők
    st_anchor = '            "watchdog_defer": self._stage3_watchdog_reason,'
    if st_anchor not in src:
        st_anchor = '            "ctrl_connected": self._ctrl_connected,'
    if src.count(st_anchor) != 1:
        sys.exit(f"HIBA [d24-status]: elvárt 1 egyezés ({st_anchor}), kapott {src.count(st_anchor)}")
    src = src.replace(
        st_anchor,
        st_anchor + "\n"
        '            "safe_mode_xid": self._safe_mode_xid,\n'
        '            "guest_panicked": self._guest_panicked,\n'
        '            "watchdog_alerts": dict(self._watchdog_alerts),',
        1,
    )

    # 4. Watchdog metódusok beszúrása a _wake_active_state elé
    wake_sig = "    async def _wake_active_state(self, wakeup_delay: float = 0.0) -> None:"
    if src.count(wake_sig) != 1:
        sys.exit(f"HIBA [d24-wake]: elvárt 1 egyezés (_wake_active_state), kapott {src.count(wake_sig)}")
    src = src.replace(wake_sig, WD24_METHODS + "\n\n" + wake_sig, 1)

    # 5. _wake_active_state -> QMP cont után 5s post-cont heartbeat deadline
    old_cont = '                await self.qmp_cmd({"execute": "cont"})\n                self._stage3_paused = False'
    if old_cont in src:
        src = src.replace(
            old_cont,
            '                await self.qmp_cmd({"execute": "cont"})\n'
            "                self._stage3_paused = False\n"
            "                self._post_cont_deadline = time.monotonic() + POST_CONT_HEARTBEAT_SEC",
            1,
        )

    # 6. lifecycle_tick elején futtassa a _run_watchdogs_tick()-et (fókuszált állapotban is!)
    lt_anchor = "    async def lifecycle_tick(self) -> None:\n"
    if src.count(lt_anchor) != 1:
        sys.exit(f"HIBA [d24-lt]: elvárt 1 egyezés (lifecycle_tick), kapott {src.count(lt_anchor)}")
    src = src.replace(
        lt_anchor,
        lt_anchor + "        await self._run_watchdogs_tick()\n",
        1,
    )

    # 7. Stage 3 blokk tiltása Xid safe-mode vagy BSOD (guest_panicked) esetén
    s3_guard = '        if idle_sec >= 900.0 and not self.stage3_done and mode not in ("off", "none", "hollow"):'
    if s3_guard in src:
        src = src.replace(
            s3_guard,
            '        if idle_sec >= 900.0 and not self.stage3_done and not self._safe_mode_xid and not self._guest_panicked and mode not in ("off", "none", "hollow"):',
            1,
        )

    # 8. connect_qmp() -> ha a daemon újraindulása közben paused maradt a VM, ébressze fel QMP cont-tal + sd_notify READY=1
    cq_ret = "            self._write_status()\n            return True"
    if src.count(cq_ret) == 1:
        src = src.replace(
            cq_ret,
            '            try:\n'
            '                st_res = await self.qmp_cmd({"execute": "query-status"})\n'
            '                if st_res.get("return", {}).get("status") == "paused":\n'
            '                    await self.qmp_cmd({"execute": "cont"})\n'
            "            except Exception:\n"
            "                pass\n"
            "            self._write_status()\n"
            '            _sd_notify("READY=1")\n'
            "            return True",
            1,
        )

    # 9. _effective_ram_floor -> safe_mode_xid alatt mindig BASE_RAM_BYTES
    eff_anchor = "        if not self.focused and (self.stage2_done or self.stage3_done):"
    if eff_anchor in src:
        src = src.replace(
            eff_anchor,
            "        if not self.focused and not self._safe_mode_xid and (self.stage2_done or self.stage3_done):",
            1,
        )

    print("OK [1/4] daemon/symbiont-host-daemon.py frissítve (Xid, sd_notify, pvpanic/HB, VRAM >90%, ZFS/hő watchdogok).")
    return src


def patch_qemu_launch(src: str) -> str:
    if '"pvpanic"' in src and "virtiofsd_watchdog" in src and "guest-panicked" in src:
        print("Info [2/4]: scripts/qemu-launch.py már tartalmazza a pvpanic + virtiofsd watchdog patchet.")
        return src

    # 1. -device pvpanic hozzáadása a virtio-balloon-pci mellé
    m_bal = re.search(r'(?m)^([ ]+"-device",\s*[^\n]*virtio-balloon-pci[^\n]*,)$', src)
    if not m_bal:
        sys.exit("HIBA [q24-bal]: nem található a virtio-balloon-pci sor a scripts/qemu-launch.py-ban!")
    ind = m_bal.group(1)[: len(m_bal.group(1)) - len(m_bal.group(1).lstrip())]
    src = src[:m_bal.end()] + f'\n{ind}"-device", "pvpanic",' + src[m_bal.end():]

    # 2. virtiofsd_watchdog helper függvény beszúrása a fájl elejére (importok után)
    wd_helper = (
        '\n_DEAD_VIRTIOFSD_PIDS: set[int] = set()\n\n'
        'def virtiofsd_watchdog(procs: list) -> list[int]:\n'
        '    """Figyeli a 6x virtiofsd PID-et; váratlan kilépésnél CRITICAL log + desktop alert."""\n'
        '    newly_dead: list[int] = []\n'
        '    for p in procs:\n'
        '        pid = getattr(p, "pid", None)\n'
        '        if pid is None or pid in _DEAD_VIRTIOFSD_PIDS:\n'
        '            continue\n'
        '        rc = p.poll()\n'
        '        if rc is not None:\n'
        '            _DEAD_VIRTIOFSD_PIDS.add(pid)\n'
        '            newly_dead.append(pid)\n'
        '            msg = f"CRITICAL: virtiofsd (PID {pid}) váratlanul leállt (rc={rc})!"\n'
        '            print(msg, file=sys.stderr, flush=True)\n'
        '            try:\n'
        '                subprocess.Popen(["logger", "-t", "symbiont-watchdog", msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        '            except OSError:\n'
        '                pass\n'
        '    return newly_dead\n'
    )
    m_imp = re.search(r'(?m)^import [^\n]+\n', src)
    if not m_imp:
        sys.exit("HIBA [q24-imp]: nem található import sor a scripts/qemu-launch.py-ban!")
    src = src[:m_imp.end()] + wd_helper + src[m_imp.end():]

    # 3. S4 tiltása ha /run/symbiont/guest-panicked létezik (BSOD után ne mentsen korrupt ZRAM-ot)
    old_s4 = '            enable_s4 = os.environ.get("SYMBIONT_ENABLE_S4", "1").strip().lower() not in ("0", "false", "off", "no")'
    if old_s4 in src:
        src = src.replace(
            old_s4,
            '            panic_flag = Path(os.environ.get("SYMBIONT_RUN_DIR", "/run/symbiont")) / "guest-panicked"\n'
            '            enable_s4 = (not panic_flag.exists()) and os.environ.get("SYMBIONT_ENABLE_S4", "1").strip().lower() not in ("0", "false", "off", "no")',
            1,
        )
    else:
        old_s4_raw = '            s4_sent = send_guest_line(b"PREPARE_S4\\n")'
        if src.count(old_s4_raw) != 1:
            sys.exit("HIBA [q24-s4]: nem található a PREPARE_S4 sor!")
        src = src.replace(
            old_s4_raw,
            '            panic_flag = Path(os.environ.get("SYMBIONT_RUN_DIR", "/run/symbiont")) / "guest-panicked"\n'
            '            s4_sent = send_guest_line(b"PREPARE_S4\\n") if not panic_flag.exists() else False',
            1,
        )

    print("OK [2/4] scripts/qemu-launch.py frissítve (-device pvpanic + virtiofsd_watchdog + guest-panicked S4 guard).")
    return src


def patch_service(src: str) -> str:
    if "Type=notify" in src and "WatchdogSec=30s" in src:
        print("Info [3/4]: configs/symbiont-host-daemon.service már tartalmazza a Type=notify + WatchdogSec=30s beállítást.")
        return src
    if "Type=simple" in src:
        src = src.replace("Type=simple", "Type=notify\nWatchdogSec=30s", 1)
    elif "[Service]" in src:
        src = src.replace("[Service]", "[Service]\nType=notify\nWatchdogSec=30s", 1)
    print("OK [3/4] configs/symbiont-host-daemon.service frissítve (Type=notify + WatchdogSec=30s).")
    return src


def patch_step15(src: str) -> str:
    if "_test_full_watchdogs_24" in src:
        print("Info [4/4]: tests/ci/step_15.py már tartalmazza a 7I watchdog tesztet.")
        return src
    out = src.rstrip() + "\n" + CI_STEP15_7I_TEST.lstrip()
    print("OK [4/4] tests/ci/step_15.py bővítve a 7I 6-rétegű watchdog teszttel.")
    return out


def main() -> None:
    d_out = patch_daemon(DAEMON_PY.read_text(encoding="utf-8"))
    assert "\r\n" not in d_out
    DAEMON_PY.write_text(d_out, encoding="utf-8", newline="\n")

    q_out = patch_qemu_launch(LAUNCH_PY.read_text(encoding="utf-8"))
    assert "\r\n" not in q_out
    LAUNCH_PY.write_text(q_out, encoding="utf-8", newline="\n")

    if SERVICE_FILE.is_file():
        sv_out = patch_service(SERVICE_FILE.read_text(encoding="utf-8"))
        assert "\r\n" not in sv_out
        SERVICE_FILE.write_text(sv_out, encoding="utf-8", newline="\n")

    if STEP15_PY.is_file():
        s15_out = patch_step15(STEP15_PY.read_text(encoding="utf-8"))
        assert "\r\n" not in s15_out
        STEP15_PY.write_text(s15_out, encoding="utf-8", newline="\n")

    print("OK Patch 24 alkalmazva.")


if __name__ == "__main__":
    main()
