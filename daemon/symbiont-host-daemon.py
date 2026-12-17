#!/usr/bin/env python3
"""
Symbiont V6.0 Guesthouse - 64 Hz QMP Micro-Scaler, AF_VSOCK Bridge & Lifecycle Daemon (AUDITÁLT)
================================================================================================
- 64 Hz (15.625 ms) QMP ballon-vezérlés: 8.00 GiB Base -> 48.00 GiB Max (128 MiB THP lépések)
- Memory-Abundance ZRAM Writeback Gate: ha (MemAvailable + Shrinkable_ARC) >= 24 GiB, a zram0..1
  NVMe writeback korlátja 0 oldalon marad (0.15 us DDR3 RAM); nyomás esetén aktívan kiírja a huge/idle oldalakat.
- Zero-Network AF_VSOCK Bridge (Host CID 2 <-> Guest CID 3):
  * Közvetlen Rust Viewer -> AF_VSOCK (CID 3, Port 5001) bináris InputPacket útvonal
  * /run/symbiont/guest-ctrl.sock <-> AF_VSOCK (CID 3, Port 5002) kétirányú vezérlés
  * AF_VSOCK (Port 5003) -> 64 Hz 8-bájtos LE uint64 szabad RAM telemetria fogadó
- Kétirányú ComfyUI VRAM-egyeztetés (GPU-PV): VM fókuszba lépésekor (FOCUS_IN / WAKE_ACTIVE)
  üres várólista mellett (POST http://127.0.0.1:8188/free) visszaadja a GDDR6 VRAM-ot a vendégnek.
- 3-lépcsős fókuszvesztési életciklus (session.slice érintetlenül hagyásával):
  1.0s: Ring 0 C6 feloldás + app/background slice bővítés (14C/28T: Cores 0-13, 16-29)
  60.0s: Hollow Tile (HOLLOW_TILE) + Host ZRAM idle ZSTD-1 recompress + RAM zsugorítás
  900.0s: ACPI S3 Sleep Dock (8.00 GiB ACK -> SLEEP_S3, <250 ms ébredés system_wakeup-pal)
- Atomikus állapot-telemetria: /run/symbiont/status.json (symbiont-status.sh / Plasma widget számára)
"""

import asyncio
import json
import os
import pwd
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

RUN_DIR = Path(os.environ.get("SYMBIONT_RUN_DIR", "/run/symbiont"))
FOCUS_SOCK = RUN_DIR / "focus.sock"
GUEST_CTRL_SOCK = RUN_DIR / "guest-ctrl.sock"
VIEWER_SOCK = RUN_DIR / "viewer.sock"
QMP_SOCK = RUN_DIR / "qmp.sock"
STATUS_FILE = RUN_DIR / "status.json"

GUEST_CID = 3
VSOCK_PORT_CTRL = 5002
VSOCK_PORT_MEM = 5003
COMFY_API_URL = "http://127.0.0.1:8188"
COMFY_FREE_COOLDOWN_SEC = 10.0

BASE_RAM_BYTES = 8 * 1024**3          # 8.00 GiB
MAX_RAM_BYTES = 48 * 1024**3          # 48.00 GiB
STEP_BYTES = 128 * 1024**2            # 128 MiB (64x 2 MiB THP)
LOW_FREE_TRIGGER = 1536 * 1024**2     # 1.50 GiB
TARGET_CUSHION = 2048 * 1024**2       # 2.00 GiB biztonsági puffer
SHRINK_TRIGGER = 2560 * 1024**2       # 2.50 GiB zsugorítási küszöb
SHRINK_HYSTERESIS_SEC = 15.0
EXPAND_COOLDOWN_SEC = 0.20

RING0_CPUS = [0, 1, 2, 3, 4, 5, 6, 7, 16, 17, 18, 19, 20, 21, 22, 23]

DOCK_RAM_BYTES = int(os.environ.get("SYMBIONT_DOCK_RAM_MIB", "4096")) * 1024**2
STAGE3_MODE_DEFAULT = "qmp_stop"
EXPORT_QUEUE_DIR = Path(os.environ.get("SYMBIONT_EXPORT_QUEUE_DIR", "/nitro/render_cache/export_queue"))
STAGE3_CPU_BUSY_PCT = float(os.environ.get("SYMBIONT_STAGE3_CPU_BUSY_PCT", "15.0"))
STAGE3_GH_CPU_BUSY_PCT = float(os.environ.get("SYMBIONT_STAGE3_GH_CPU_BUSY_PCT", "10.0"))
STAGE3_IO_BUSY_BPS = int(os.environ.get("SYMBIONT_STAGE3_IO_BUSY_BPS", str(2 * 1024 * 1024)))
STAGE3_MEM_QUIET_SEC = float(os.environ.get("SYMBIONT_STAGE3_MEM_QUIET_SEC", "60.0"))
STAGE3_QUIET_CHECKS = int(os.environ.get("SYMBIONT_STAGE3_QUIET_CHECKS", "2"))
STAGE3_WATCHDOG_INTERVAL_SEC = float(os.environ.get("SYMBIONT_STAGE3_WATCHDOG_INTERVAL_SEC", "5.0"))


def _escape_xdg_exec_arg(value: str) -> str:
    exec_escaped = (
        value.replace("\r", "")
        .replace("\n", "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
        .replace("%", "%%")
    )
    return exec_escaped.replace("\\", "\\\\")


VRAM_PRESSURE_PCT = float(os.environ.get("SYMBIONT_VRAM_PRESSURE_PCT", "90.0"))
VRAM_CHECK_INTERVAL_SEC = float(os.environ.get("SYMBIONT_VRAM_CHECK_INTERVAL_SEC", "4.0"))
HEALTH_CHECK_INTERVAL_SEC = float(os.environ.get("SYMBIONT_HEALTH_CHECK_INTERVAL_SEC", "30.0"))
HEALTH_CHECK_TIMEOUT_SEC = 12.0
THERMAL_CPU_WARN_C = float(os.environ.get("SYMBIONT_THERMAL_CPU_WARN_C", "85.0"))
THERMAL_HDD_WARN_C = float(os.environ.get("SYMBIONT_THERMAL_HDD_WARN_C", "55.0"))
SPECIAL_VDEV_WARN_PCT = float(os.environ.get("SYMBIONT_SPECIAL_VDEV_WARN_PCT", "85.0"))
POST_CONT_HEARTBEAT_SEC = float(os.environ.get("SYMBIONT_POST_CONT_HEARTBEAT_SEC", "5.0"))
ALERT_COOLDOWN_SEC = float(os.environ.get("SYMBIONT_ALERT_COOLDOWN_SEC", "300.0"))
PANIC_FLAG_FILE = RUN_DIR / "guest-panicked"

def _sd_notify(state: str) -> bool:
    """Pure-stdlib systemd sd_notify (READY=1 / WATCHDOG=1 / STATUS=...)."""
    addr = os.environ.get("NOTIFY_SOCKET", "").strip()
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(state.encode("utf-8"))
        return True
    except OSError:
        return False


class SymbiontHostDaemon:
    _last_manifest_mtime: float = 0.0
    _sync_lock = threading.Lock()

    def __init__(self) -> None:
        self.running = True
        self.focused = False
        self._focus_epoch = 0
        self.unfocused_since: float | None = time.monotonic()
        self.stage1_done = False
        self.stage2_done = False
        self.stage3_done = False
        self._stage3_paused = False
        self._stage3_quiet_streak = 0
        self._stage3_watchdog_reason: str | None = None
        self._stage3_last_sample_ts: float = 0.0
        self._stage3_prev_proc: dict[int, tuple[int, int]] = {}
        self._shrink_in_flight = False
        self._safe_mode_xid = False
        self._guest_panicked = False
        self._kmsg_fd: int | None = None
        self._last_sd_ping_ts = 0.0
        self._last_vram_check_ts = 0.0
        self._last_health_check_ts = 0.0
        self._post_cont_deadline = 0.0
        self._last_alert_ts: dict[str, float] = {}
        self._watchdog_alerts: dict[str, str] = {}

        self._last_allow_wb: bool | None = None
        self._last_wb_flush_ts: float = 0.0
        self._last_idle_wb_ts: float = 0.0
        self._last_comfy_free_ts: float = 0.0
        self.mem_event = asyncio.Event()
        self.mem_connected = False
        self.target_ram_bytes = BASE_RAM_BYTES
        self.pre_hollow_ram_bytes = BASE_RAM_BYTES
        self.guest_free_bytes = 4 * 1024**3
        self.last_expansion_time = 0.0

        self.qmp_reader: asyncio.StreamReader | None = None
        self.qmp_writer: asyncio.StreamWriter | None = None
        self.qmp_lock = asyncio.Lock()
        self.vsock_ctrl_writer: asyncio.StreamWriter | None = None
        self.vsock_ctrl_reader_task: asyncio.Task | None = None
        self._servers: list[asyncio.Server] = []
        self._tasks: list[asyncio.Task] = []

    @property
    def _ctrl_connected(self) -> bool:
        return self.vsock_ctrl_writer is not None and not self.vsock_ctrl_writer.is_closing()

    def _current_state_label(self) -> str:
        if not self.running:
            return "OFFLINE"
        if not QMP_SOCK.exists():
            return "STOPPED"
        if self.stage3_done:
            return "PAUSED" if self._stage3_paused else "S3_SLEEP"
        if self.stage2_done:
            return "HOLLOW"
        if self.focused:
            return "ACTIVE"
        return "IDLE"

    def _write_status(self) -> None:
        try:
            payload = {
                "state": self._current_state_label(),
                "focused": self.focused,
                "ram_target_mib": self.target_ram_bytes // (1024 * 1024),
                "ram_max_mib": MAX_RAM_BYTES // (1024 * 1024),
                "guest_free_mib": self.guest_free_bytes // (1024 * 1024),
                "mem_connected": self.mem_connected,
                "ctrl_connected": self._ctrl_connected,
            "stage3_mode": self._stage3_mode(),
            "watchdog_defer": self._stage3_watchdog_reason,
            "safe_mode_xid": self._safe_mode_xid,
            "guest_panicked": self._guest_panicked,
            "watchdog_alerts": dict(self._watchdog_alerts),
                "updated_at": int(time.time()),
            }
            tmp = STATUS_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, STATUS_FILE)
        except OSError:
            pass

    @staticmethod
    def _mark_zram_idle() -> None:
        zroot = Path(os.environ.get("SYMBIONT_ZRAM_SYS_ROOT", "/sys/block"))
        for idx in (0, 1, 2, 3):
            idle_f = zroot / f"zram{idx}" / "idle"
            if idle_f.exists():
                try:
                    idle_f.write_text("all")
                except OSError:
                    pass

    @staticmethod
    def _recompress_idle_zram() -> None:
        for idx in (0, 1, 2, 3):
            recomp = Path(f"/sys/block/zram{idx}/recompress")
            if recomp.exists():
                try:
                    recomp.write_text("type=idle")
                except OSError:
                    pass

    @staticmethod
    def _flush_host_zram_writeback(force_idle: bool = False) -> None:
        for idx in (0, 1):
            base = Path(f"/sys/block/zram{idx}")
            gate = base / "writeback_limit_enable"
            limit = base / "writeback_limit"
            recomp = base / "recompress"
            wb = base / "writeback"
            if not gate.exists() or not wb.exists():
                continue
            try:
                if limit.exists():
                    limit.write_text("65536")
                gate.write_text("1")
                if recomp.exists():
                    try:
                        recomp.write_text("type=idle" if force_idle else "type=huge")
                    except OSError:
                        pass
                wb.write_text("idle" if force_idle else "huge")
            except OSError:
                pass

    @staticmethod
    def _comfy_free_vram_sync() -> None:
        try:
            with urllib.request.urlopen(f"{COMFY_API_URL}/queue", timeout=0.4) as resp:
                qdata = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if qdata.get("queue_running") or qdata.get("queue_pending"):
                return
            req = urllib.request.Request(
                f"{COMFY_API_URL}/free",
                data=b'{"unload_models": true, "free_memory": true}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=0.6):
                pass
        except Exception:
            pass

    async def _release_comfy_vram_if_idle(self) -> None:
        now = time.monotonic()
        if (now - self._last_comfy_free_ts) < COMFY_FREE_COOLDOWN_SEC:
            return
        self._last_comfy_free_ts = now
        await asyncio.to_thread(self._comfy_free_vram_sync)

    @staticmethod
    def sync_windows_apps() -> None:
        with SymbiontHostDaemon._sync_lock:
            icon_stage = Path("/nitro/win_appdata_static/SymbiontIcons")
            manifest = icon_stage / "apps.json"
            if not manifest.is_file():
                return
            mtime = manifest.stat().st_mtime
            if mtime == SymbiontHostDaemon._last_manifest_mtime:
                return
            SymbiontHostDaemon._last_manifest_mtime = mtime
            try:
                pw = pwd.getpwuid(1000)
                user_home = Path(pw.pw_dir)
                user_gid = pw.pw_gid
            except KeyError:
                user_home = Path("/home/developer")
                user_gid = 1000
            app_dir = user_home / ".local/share/applications"
            icon_dir = user_home / ".local/share/icons/hicolor/256x256/apps"
            app_dir.mkdir(parents=True, exist_ok=True)
            icon_dir.mkdir(parents=True, exist_ok=True)
            try:
                apps = json.loads(manifest.read_text(encoding="utf-8-sig"))
            except Exception:
                return

            valid_ids: set[str] = set()
            for item in apps:
                slug = str(item.get("slug", "")).strip()
                name = str(item.get("name", "")).strip()
                display_id = int(item.get("displayId", 10))
                win_exe = str(item.get("exec", "")).strip()

                if not slug or not name or not win_exe:
                    continue
                app_id = f"symbiont-win-{slug}"
                valid_ids.add(app_id)
                src_png = icon_stage / f"{slug}.png"
                dst_png = icon_dir / f"{app_id}.png"
                if src_png.is_file():
                    src_st = src_png.stat()
                    dst_st = dst_png.stat() if dst_png.is_file() else None
                    if dst_st is None or dst_st.st_mtime_ns != src_st.st_mtime_ns or dst_st.st_size != src_st.st_size:
                        shutil.copy2(src_png, dst_png)
                        os.chmod(dst_png, 0o644)
                        if os.geteuid() == 0:
                            os.chown(dst_png, 1000, user_gid)
                desktop_path = app_dir / f"{app_id}.desktop"
                desktop_tmp = app_dir / f"{app_id}.desktop.tmp"

                safe_display_name = name.replace("\\", "\\\\")
                safe_exec_title = _escape_xdg_exec_arg(name)
                safe_exe = _escape_xdg_exec_arg(win_exe)
                desktop_tmp.write_text(
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Version=1.0\n"
                    f"Name={safe_display_name} (Symbiont)\n"
                    f'Exec=/usr/local/bin/symbiont-spawn.sh custom {display_id} 2560 1440 "{safe_exe}" "{app_id}" "{safe_exec_title}"\n'
                    f"Icon={app_id}\n"
                    f"StartupWMClass={app_id}\n"
                    "Categories=Graphics;2DGraphics;\n"
                    "Terminal=false\n",
                    encoding="utf-8",
                )

                os.chmod(desktop_tmp, 0o644)
                if os.geteuid() == 0:
                    os.chown(desktop_tmp, 1000, user_gid)
                os.replace(desktop_tmp, desktop_path)

            for p in app_dir.glob("symbiont-win-*.desktop"):
                if p.stem not in valid_ids:
                    p.unlink(missing_ok=True)
                    (icon_dir / f"{p.stem}.png").unlink(missing_ok=True)

            user_env = {**os.environ, "HOME": str(user_home)}
            priv_kwargs = {"user": 1000, "group": user_gid} if os.geteuid() == 0 else {}
            subprocess.run(["update-desktop-database", str(app_dir)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=user_env, **priv_kwargs)
            subprocess.run(["gtk-update-icon-cache", "-f", "-t", str(user_home / ".local/share/icons/hicolor")], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=user_env, **priv_kwargs)

    # ==========================================================================
    # AF_VSOCK KAPCSOLATOK (HOST CID 2 <-> GUEST CID 3)
    # ==========================================================================
    async def open_vsock_stream(self, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        sock.setblocking(False)
        await loop.sock_connect(sock, (GUEST_CID, port))
        return await asyncio.open_connection(sock=sock)

    async def forward_to_viewer(self, cmd: str) -> None:
        if not VIEWER_SOCK.exists():
            return
        try:
            _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(VIEWER_SOCK)), timeout=1.0)
            writer.write((cmd.strip() + chr(10)).encode("utf-8"))
            await asyncio.wait_for(writer.drain(), timeout=1.0)
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

    async def _vsock_ctrl_reader(self, reader: asyncio.StreamReader) -> None:
        try:
            while self.running:
                line = await reader.readline()
                if not line:
                    break
                msg = line.decode(errors="ignore").strip()
                if msg.startswith(("CLOSE_HEAD", "OPEN_HEAD")):
                    await self.forward_to_viewer(msg)
                elif msg.startswith("CLIPBOARD_HOST "):
                    b64 = msg.split(" ", 1)[1].strip()
                    await self.forward_to_viewer(f"CLIPBOARD_SET {b64}")
                elif msg == "SYNC_APPS":
                    asyncio.create_task(asyncio.to_thread(self.sync_windows_apps))
        except Exception:
            pass
        finally:
            self.vsock_ctrl_writer = None

    async def ensure_vsock_ctrl(self) -> asyncio.StreamWriter | None:
        if self._ctrl_connected:
            return self.vsock_ctrl_writer
        try:
            reader, writer = await self.open_vsock_stream(VSOCK_PORT_CTRL)
            self.vsock_ctrl_writer = writer
            if self.vsock_ctrl_reader_task and not self.vsock_ctrl_reader_task.done():
                self.vsock_ctrl_reader_task.cancel()
            self.vsock_ctrl_reader_task = asyncio.create_task(self._vsock_ctrl_reader(reader))
            return writer
        except Exception:
            self.vsock_ctrl_writer = None
            return None

    # ==========================================================================
    # QMP KOMMUNIKÁCIÓ
    # ==========================================================================
    async def _qmp_raw_exec(self, payload: dict) -> dict:
        if self.qmp_writer is None or self.qmp_reader is None:
            return {}
        try:
            self.qmp_writer.write((json.dumps(payload) + "\n").encode())
            await self.qmp_writer.drain()
            while True:
                line = await asyncio.wait_for(self.qmp_reader.readline(), timeout=2.0)
                if not line:
                    try:
                        self.qmp_writer.close()
                    except Exception:
                        pass
                    self.qmp_writer = None
                    self.qmp_reader = None
                    return {}
                data = json.loads(line.decode())
                if data.get("event") == "GUEST_PANICKED":
                    asyncio.create_task(self._handle_guest_panicked(str(data.get("data", {}))))
                if "return" in data or "error" in data:
                    return data
        except Exception:
            if self.qmp_writer is not None:
                try:
                    self.qmp_writer.close()
                except Exception:
                    pass
            self.qmp_writer = None
            self.qmp_reader = None
            return {}

    async def connect_qmp(self) -> bool:
        if self.qmp_writer is not None and not self.qmp_writer.is_closing():
            return True
        if not QMP_SOCK.exists():
            return False
        try:
            self.qmp_reader, self.qmp_writer = await asyncio.open_unix_connection(str(QMP_SOCK))
            await asyncio.wait_for(self.qmp_reader.readline(), timeout=2.0)

            self.qmp_writer.write(b'{"execute": "qmp_capabilities"}\n')
            await self.qmp_writer.drain()
            await asyncio.wait_for(self.qmp_reader.readline(), timeout=2.0)

            res = await self._qmp_raw_exec({"execute": "query-balloon"})
            actual = int(res.get("return", {}).get("actual", 0))
            if actual >= BASE_RAM_BYTES:
                clamped = max(BASE_RAM_BYTES, min(MAX_RAM_BYTES, (actual // STEP_BYTES) * STEP_BYTES))
                self.target_ram_bytes = clamped
                self.pre_hollow_ram_bytes = max(self.pre_hollow_ram_bytes, clamped)
            else:
                self.target_ram_bytes = BASE_RAM_BYTES
                self.pre_hollow_ram_bytes = BASE_RAM_BYTES

            self.stage1_done = False
            self.stage2_done = False
            self.stage3_done = False
            self._stage3_paused = False
            self._reset_stage3_watchdog()
            try:
                st_res = await self._qmp_raw_exec({"execute": "query-status"})
                if st_res.get("return", {}).get("status") == "paused":
                    await self._qmp_raw_exec({"execute": "cont"})
            except Exception:
                pass
            self._write_status()
            _sd_notify("READY=1")
            return True
        except Exception:
            self.qmp_reader = None
            self.qmp_writer = None
            return False

    async def qmp_cmd(self, payload: dict) -> dict:
        async with self.qmp_lock:
            if not await self.connect_qmp():
                return {}
            res = await self._qmp_raw_exec(payload)
            if not res and self.qmp_writer is None and await self.connect_qmp():
                res = await self._qmp_raw_exec(payload)
            return res

    async def set_balloon_bytes(self, new_bytes: int, wait_ack: bool = False, min_bytes: int | None = None) -> None:
        floor_bytes = self._effective_ram_floor() if min_bytes is None else min_bytes
        clamped = max(floor_bytes, min(MAX_RAM_BYTES, (new_bytes // STEP_BYTES) * STEP_BYTES))
        self.target_ram_bytes = clamped
        self._write_status()
        await self.qmp_cmd({"execute": "balloon", "arguments": {"value": clamped}})

        if wait_ack:
            for _ in range(80):
                if self.target_ram_bytes != clamped:
                    break
                res = await self.qmp_cmd({"execute": "query-balloon"})
                actual = res.get("return", {}).get("actual", 0)
                if actual == clamped:
                    break
                await asyncio.sleep(0.05)

    async def _background_shrink_step(self, new_bytes: int) -> None:
        try:
            await self.set_balloon_bytes(new_bytes, wait_ack=True)
            await asyncio.sleep(0.05)
        finally:
            self._shrink_in_flight = False

    # ==========================================================================
    # HARDVERES RING 0 C6 & SLICE ISOLATION (session.slice érintetlen!)
    # ==========================================================================
    @staticmethod
    def _find_c6_disable_path(cpu: int) -> Path:
        idle_dir = Path(f"/sys/devices/system/cpu/cpu{cpu}/cpuidle")
        if idle_dir.is_dir():
            for st in sorted(idle_dir.glob("state*")):
                name_f = st / "name"
                if name_f.exists():
                    try:
                        if "C6" in name_f.read_text(encoding="utf-8", errors="ignore").upper():
                            return st / "disable"
                    except OSError:
                        pass
        return Path(f"/sys/devices/system/cpu/cpu{cpu}/cpuidle/state3/disable")

    @staticmethod
    def set_ring0_c6_disable(disable: bool) -> None:
        val = "1" if disable else "0"
        for cpu in RING0_CPUS:
            p = SymbiontHostDaemon._find_c6_disable_path(cpu)
            if p.exists():
                try:
                    p.write_text(val)
                except OSError:
                    pass

    @staticmethod
    def set_compute_slices_cpus(cpus: str) -> None:
        cg_base = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service")
        for sub in ("app.slice", "background.slice"):
            p = cg_base / sub / "cpuset.cpus"
            if p.exists():
                try:
                    p.write_text(cpus)
                except OSError:
                    pass

    def _compute_zram_pressure(self) -> bool:
        try:
            mem_avail_kb = 0
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        mem_avail_kb = int(line.split()[1])
                        break
            arc_size = 0
            arc_min = 16 * 1024**3
            arcstats = Path("/proc/spl/kstat/zfs/arcstats")
            if arcstats.exists():
                for line in arcstats.read_text(encoding="utf-8").splitlines():
                    parts = line.split()
                    if len(parts) >= 3 and parts[0] == "size":
                        arc_size = int(parts[2])
                    elif len(parts) >= 3 and parts[0] == "c_min":
                        arc_min = int(parts[2])
            shrinkable_arc = max(0, arc_size - arc_min)
            total_free = mem_avail_kb * 1024 + shrinkable_arc
            return total_free < 24 * 1024**3
        except Exception:
            return False

    async def update_zram_writeback_gate(self) -> None:
        allow_wb = self._compute_zram_pressure()
        now = time.monotonic()
        if allow_wb:
            self._last_allow_wb = True
            if (now - self._last_idle_wb_ts) >= 60.0:
                self._last_idle_wb_ts = now
                self._last_wb_flush_ts = now
                await asyncio.to_thread(self._flush_host_zram_writeback, force_idle=True)
            elif (now - self._last_wb_flush_ts) >= 45.0:
                self._last_wb_flush_ts = now
                await asyncio.to_thread(self._flush_host_zram_writeback, force_idle=False)
            return
        if self._last_allow_wb is False:
            return
        self._last_allow_wb = False
        for idx in (0, 1):
            gate = Path(f"/sys/block/zram{idx}/writeback_limit_enable")
            if gate.exists():
                try:
                    Path(f"/sys/block/zram{idx}/writeback_limit").write_text("0")
                    gate.write_text("1")
                except OSError:
                    pass

    # ==========================================================================
    # FÓKUSZ-ÁLLAPOTGÉP ÉS 3-LÉPCSŐS ÉLETCIKLUS
    # ==========================================================================
    @staticmethod
    def _stage3_mode() -> str:
        return os.environ.get("SYMBIONT_STAGE3_MODE", STAGE3_MODE_DEFAULT).strip().lower()

    def _effective_ram_floor(self) -> int:
        if not self.focused and not self._safe_mode_xid and (self.stage2_done or self.stage3_done):
            return min(BASE_RAM_BYTES, max(2 * 1024**3, DOCK_RAM_BYTES))
        return BASE_RAM_BYTES

    def _reset_stage3_watchdog(self) -> None:
        self._stage3_quiet_streak = 0
        self._stage3_watchdog_reason = None
        self._stage3_last_sample_ts = 0.0
        self._stage3_prev_proc.clear()

    @staticmethod
    def _sample_vm_proc_activity() -> dict[int, tuple[str, int, int]]:
        """O(1) /proc mintavétel kizárólag a VM folyamatokról (host Blender/ComfyUI ignorálva)."""
        snap: dict[int, tuple[str, int, int]] = {}
        proc_root = Path("/proc")
        try:
            entries = os.scandir(proc_root)
        except OSError:
            return snap
        with entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                try:
                    comm = (proc_root / entry.name / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    continue
                if comm in ("win11-symbiont", "qemu-system-x86"):
                    role = "qemu"
                elif comm == "guesthouse-daem":
                    role = "guesthouse"
                elif comm == "virtiofsd":
                    role = "virtiofsd"
                else:
                    continue

                cpu_ticks = 0
                if role in ("qemu", "guesthouse"):
                    try:
                        stat_txt = (proc_root / entry.name / "stat").read_text(encoding="utf-8", errors="ignore")
                        rparen = stat_txt.rfind(")")
                        if rparen != -1:
                            fields = stat_txt[rparen + 2 :].split()
                            if len(fields) > 12:
                                cpu_ticks = int(fields[11]) + int(fields[12])
                    except (OSError, ValueError):
                        pass

                write_bytes = 0
                if role in ("qemu", "virtiofsd"):
                    try:
                        io_txt = (proc_root / entry.name / "io").read_text(encoding="utf-8", errors="ignore")
                        for ln in io_txt.splitlines():
                            if ln.startswith("write_bytes:"):
                                write_bytes = int(ln.split(":", 1)[1].strip())
                                break
                    except (OSError, ValueError):
                        pass

                snap[pid] = (role, cpu_ticks, write_bytes)
        return snap

    def _export_queue_busy(self) -> bool:
        try:
            return EXPORT_QUEUE_DIR.is_dir() and any(EXPORT_QUEUE_DIR.iterdir())
        except OSError:
            return False

    async def _check_stage3_watchdog(self) -> str | None:
        """Előzetes aktivitás-watchdog QMP stop / S3 előtt. None = biztonságosan fagyasztható."""
        now = time.monotonic()
        if self._export_queue_busy():
            self._stage3_quiet_streak = 0
            self._stage3_watchdog_reason = "export_queue_nonempty"
            return self._stage3_watchdog_reason

        if self.last_expansion_time > 0.0 and (now - self.last_expansion_time) < STAGE3_MEM_QUIET_SEC:
            self._stage3_quiet_streak = 0
            self._stage3_watchdog_reason = "recent_ram_expansion"
            return self._stage3_watchdog_reason

        if self.mem_connected and self.guest_free_bytes < LOW_FREE_TRIGGER:
            self._stage3_quiet_streak = 0
            self._stage3_watchdog_reason = "guest_low_free_ram"
            return self._stage3_watchdog_reason

        if self._stage3_last_sample_ts > 0.0 and (now - self._stage3_last_sample_ts) < STAGE3_WATCHDOG_INTERVAL_SEC:
            return self._stage3_watchdog_reason or "watchdog_interval_wait"

        snap = await asyncio.to_thread(self._sample_vm_proc_activity)
        if snap:
            if self._stage3_last_sample_ts <= 0.0 or not self._stage3_prev_proc:
                self._stage3_prev_proc = {pid: (ticks, wb) for pid, (_, ticks, wb) in snap.items()}
                self._stage3_last_sample_ts = now
                self._stage3_quiet_streak = 0
                self._stage3_watchdog_reason = "watchdog_baseline"
                return self._stage3_watchdog_reason

            dt = max(0.001, now - self._stage3_last_sample_ts)
            clk_tck = max(1, os.sysconf("SC_CLK_TCK"))
            qemu_cpu_pct = 0.0
            gh_cpu_pct = 0.0
            vm_write_bps = 0.0

            for pid, (role, ticks, wb) in snap.items():
                prev = self._stage3_prev_proc.get(pid)
                if prev is None:
                    continue
                prev_ticks, prev_wb = prev
                d_ticks = max(0, ticks - prev_ticks)
                d_wb = max(0, wb - prev_wb)
                pct = (d_ticks / (clk_tck * dt)) * 100.0
                if role == "qemu":
                    qemu_cpu_pct += pct
                    vm_write_bps += d_wb / dt
                elif role == "guesthouse":
                    gh_cpu_pct += pct
                elif role == "virtiofsd":
                    vm_write_bps += d_wb / dt

            self._stage3_prev_proc = {pid: (ticks, wb) for pid, (_, ticks, wb) in snap.items()}
            self._stage3_last_sample_ts = now

            if qemu_cpu_pct >= STAGE3_CPU_BUSY_PCT:
                self._stage3_quiet_streak = 0
                self._stage3_watchdog_reason = f"qemu_cpu_busy({qemu_cpu_pct:.1f}%)"
                return self._stage3_watchdog_reason
            if gh_cpu_pct >= STAGE3_GH_CPU_BUSY_PCT:
                self._stage3_quiet_streak = 0
                self._stage3_watchdog_reason = f"gpupv_busy({gh_cpu_pct:.1f}%)"
                return self._stage3_watchdog_reason
            if vm_write_bps >= STAGE3_IO_BUSY_BPS:
                self._stage3_quiet_streak = 0
                self._stage3_watchdog_reason = f"vm_io_busy({vm_write_bps / (1024 * 1024):.1f}MiB/s)"
                return self._stage3_watchdog_reason
        else:
            self._stage3_last_sample_ts = now

        self._stage3_quiet_streak += 1
        req_checks = max(1, STAGE3_QUIET_CHECKS)
        if self._stage3_quiet_streak < req_checks:
            self._stage3_watchdog_reason = f"quiet_confirm({self._stage3_quiet_streak}/{req_checks})"
            return self._stage3_watchdog_reason

        self._stage3_watchdog_reason = None
        return None

    def _emit_alert(self, key: str, title: str, body: str, urgency: str = "critical") -> bool:
        now = time.monotonic()
        if (now - self._last_alert_ts.get(key, -1e9)) < ALERT_COOLDOWN_SEC:
            return False
        self._last_alert_ts[key] = now
        self._watchdog_alerts[key] = body
        try:
            subprocess.Popen(
                ["logger", "-t", "symbiont-watchdog", f"[{urgency.upper()}] {title}: {body}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
        if shutil.which("notify-send"):
            try:
                ns_kw: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                if os.geteuid() == 0 and Path("/run/user/1000/bus").exists():
                    ns_env = dict(os.environ)
                    ns_env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
                    ns_env["XDG_RUNTIME_DIR"] = "/run/user/1000"
                    ns_kw.update({"env": ns_env, "user": 1000, "group": 1000})
                subprocess.Popen(
                    ["notify-send", "-u", urgency, f"Symbiont: {title}", body],
                    **ns_kw,
                )
            except (OSError, PermissionError):
                pass
        self._write_status()
        return True

    def _poll_kmsg_xid_lines(self) -> list[str]:
        """Nem-blokkoló /dev/kmsg olvasás NVRM: Xid hibákra."""
        kmsg_path = os.environ.get("SYMBIONT_KMSG_PATH", "/dev/kmsg")
        lines: list[str] = []
        try:
            if self._kmsg_fd is None:
                fd = os.open(kmsg_path, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    os.lseek(fd, 0, os.SEEK_END)
                except OSError:
                    pass
                self._kmsg_fd = fd
            for _ in range(32):
                try:
                    raw = os.read(self._kmsg_fd, 4096)
                except BlockingIOError:
                    break
                if not raw:
                    break
                txt = raw.decode("utf-8", errors="ignore")
                for ln in txt.splitlines():
                    if "NVRM: Xid" in ln or "Xid (" in ln:
                        lines.append(ln.strip())
        except OSError:
            pass
        return lines

    async def _enter_xid_safe_mode(self, reason: str) -> None:
        if self._safe_mode_xid:
            return
        self._safe_mode_xid = True
        self._stage3_watchdog_reason = "xid_safe_mode"
        if self._stage3_paused:
            await self.qmp_cmd({"execute": "cont"})
            self._stage3_paused = False
            self.stage3_done = False
        if self.target_ram_bytes < BASE_RAM_BYTES:
            await self.set_balloon_bytes(BASE_RAM_BYTES, wait_ack=False, min_bytes=BASE_RAM_BYTES)
        self._emit_alert("nvrm_xid", "GPU-PV Xid Safe-Mode", reason[:180], urgency="critical")

    async def _handle_guest_panicked(self, detail: str = "GUEST_PANICKED") -> None:
        self._guest_panicked = True
        self._stage3_watchdog_reason = "guest_panicked"
        try:
            PANIC_FLAG_FILE.write_text(f"{int(time.time())} {detail}\n", encoding="utf-8")
        except OSError:
            pass
        self._emit_alert("guest_panic", "Windows Guest BSOD (pvpanic)", "S4 ZRAM mentés és Stage 3 stop letiltva.", urgency="critical")

    @staticmethod
    def _query_vram_usage_pct() -> float | None:
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            if not out:
                return None
            used_s, total_s = [x.strip() for x in out.splitlines()[0].split(",", 1)]
            total = float(total_s)
            return (float(used_s) / total) * 100.0 if total > 0 else None
        except Exception:
            return None

    async def _check_vram_pressure(self) -> None:
        now = time.monotonic()
        if (now - self._last_vram_check_ts) < VRAM_CHECK_INTERVAL_SEC:
            return
        self._last_vram_check_ts = now
        if self.focused or self.stage2_done or self._safe_mode_xid or self._guest_panicked:
            return
        pct = await asyncio.to_thread(self._query_vram_usage_pct)
        if pct is not None and pct >= VRAM_PRESSURE_PCT:
            self.stage2_done = True
            self.pre_hollow_ram_bytes = max(self.pre_hollow_ram_bytes, self.target_ram_bytes)
            self._emit_alert("vram_pressure", "VRAM >90% korai HOLLOW_TILE", f"GDDR6 telítettség: {pct:.1f}%", urgency="normal")
            await self.send_guest_ctrl("HOLLOW_TILE")
            await asyncio.to_thread(self._recompress_idle_zram)

    @staticmethod
    def _parse_sas_temp_c(text: str) -> float | None:
        for ln in text.splitlines():
            if "Current Drive Temperature" in ln:
                parts = ln.split(":", 1)[1].strip().split()
                if parts and parts[0].isdigit():
                    return float(parts[0])
        return None

    @staticmethod
    def _sample_zfs_and_thermals() -> list[tuple[str, str, str]]:
        """ZFS pool health + Special VDEV % + X99 coretemp / SAS drivetemp ellenőrzés."""
        issues: list[tuple[str, str, str]] = []
        if shutil.which("zpool"):
            try:
                st = subprocess.check_output(["zpool", "status", "-x"], text=True, stderr=subprocess.DEVNULL, timeout=3.0).strip()
                if st and "all pools are healthy" not in st.lower():
                    issues.append(("zfs_health", "ZFS Pool Hiba", st.splitlines()[0][:160]))
            except Exception:
                pass
            try:
                cap_s = subprocess.check_output(["zpool", "list", "-H", "-o", "cap", "nitro"], text=True, stderr=subprocess.DEVNULL, timeout=3.0).strip().rstrip("%")
                if cap_s.isdigit() and float(cap_s) >= SPECIAL_VDEV_WARN_PCT:
                    issues.append(("zfs_cap", "Nitro Pool / Special VDEV", f"Telítettség: {cap_s}% (>= {SPECIAL_VDEV_WARN_PCT:.0f}%)"))
            except Exception:
                pass
        hwmon_root = Path(os.environ.get("SYMBIONT_HWMON_ROOT", "/sys/class/hwmon"))
        if hwmon_root.is_dir():
            for hm in sorted(hwmon_root.iterdir()):
                try:
                    name = (hm / "name").read_text(encoding="utf-8", errors="ignore").strip().lower()
                except OSError:
                    continue
                is_cpu = "coretemp" in name or "k10temp" in name
                is_hdd = "drivetemp" in name
                if not (is_cpu or is_hdd):
                    continue
                for tf in hm.glob("temp*_input"):
                    try:
                        temp_c = int(tf.read_text(encoding="utf-8").strip()) / 1000.0
                    except (OSError, ValueError):
                        continue
                    if is_cpu and temp_c >= THERMAL_CPU_WARN_C:
                        issues.append(("thermal_cpu", "X99 CPU Hőriasztás", f"{name}: {temp_c:.1f}°C (>= {THERMAL_CPU_WARN_C:.0f}°C)"))
                        break
                    if is_hdd and temp_c >= THERMAL_HDD_WARN_C:
                        issues.append(("thermal_hdd", "SAS HDD Hőriasztás", f"{name}: {temp_c:.1f}°C (>= {THERMAL_HDD_WARN_C:.0f}°C)"))
                        break
        if not any(k == "thermal_hdd" for k, _, _ in issues):
            tool = shutil.which("sg_logs") or shutil.which("smartctl")
            if tool:
                devs = [d.strip() for d in os.environ.get("SYMBIONT_SAS_DEVS", "").split(",") if d.strip()]
                if not devs and Path("/dev/disk/by-id").is_dir():
                    seen_real: set[str] = set()
                    for p in sorted(Path("/dev/disk/by-id").glob("scsi-*")):
                        if "-part" in p.name:
                            continue
                        rp = os.path.realpath(str(p))
                        if rp not in seen_real:
                            seen_real.add(rp)
                            devs.append(rp)
                        if len(devs) >= 12:
                            break
                sas_deadline = time.monotonic() + 8.0
                for dev in devs:
                    if time.monotonic() >= sas_deadline:
                        break
                    try:
                        cmd = [tool, "-p", "0x0d", dev] if tool.endswith("sg_logs") else [tool, "-A", dev]
                        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=1.0)
                        tc = SymbiontHostDaemon._parse_sas_temp_c(out)
                        if tc is not None and tc >= THERMAL_HDD_WARN_C:
                            issues.append(("thermal_hdd", "SAS HDD Hőriasztás", f"{Path(dev).name}: {tc:.1f}°C (>= {THERMAL_HDD_WARN_C:.0f}°C)"))
                            break
                    except Exception:
                        continue
        return issues

    async def _run_watchdogs_tick(self) -> None:
        """6-rétegű watchdog tick (systemd sd_notify, Xid, post-cont heartbeat, VRAM, ZFS/hő)."""
        now = time.monotonic()
        if (now - self._last_sd_ping_ts) >= 10.0:
            self._last_sd_ping_ts = now
            _sd_notify("WATCHDOG=1")

        # 1. NVRM: Xid figyelés
        for xline in self._poll_kmsg_xid_lines():
            await self._enter_xid_safe_mode(xline)
            break

        # 4. Post-cont AF_VSOCK heartbeat őr
        if self._post_cont_deadline > 0.0:
            if self.mem_connected and self._ctrl_connected:
                self._post_cont_deadline = 0.0
            elif now >= self._post_cont_deadline:
                self._post_cont_deadline = 0.0
                self._emit_alert(
                    "post_cont_hb",
                    "Post-cont Guest Heartbeat Timeout",
                    "QMP cont után 5s alatt nem állt helyre az AF_VSOCK (5002/5003) kapcsolat.",
                    urgency="critical",
                )

        # 5. VRAM >90% korai HOLLOW_TILE
        await self._check_vram_pressure()

        # 6. ZFS + X99/SAS hő-watchdog (30s)
        if (now - self._last_health_check_ts) >= HEALTH_CHECK_INTERVAL_SEC:
            self._last_health_check_ts = now
            try:
                _issues = await asyncio.wait_for(
                    asyncio.to_thread(self._sample_zfs_and_thermals),
                    timeout=HEALTH_CHECK_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                _issues = []
            for key, title, body in _issues:
                self._emit_alert(key, title, body, urgency="critical")

    async def _wake_active_state(self, wakeup_delay: float = 0.0) -> None:
        was_demoted = self.stage2_done or self.stage3_done
        asyncio.create_task(self._release_comfy_vram_if_idle())
        if self.stage3_done:
            if self._stage3_paused:
                await self.qmp_cmd({"execute": "cont"})
                self._stage3_paused = False
                self._post_cont_deadline = time.monotonic() + POST_CONT_HEARTBEAT_SEC
            else:
                await self.qmp_cmd({"execute": "system_wakeup"})
                if wakeup_delay > 0.0:
                    await asyncio.sleep(wakeup_delay)

        self.set_ring0_c6_disable(True)
        self.set_compute_slices_cpus("8-13,24-29")

        restore_bytes = max(BASE_RAM_BYTES, self.pre_hollow_ram_bytes)
        if (self.stage2_done or self.stage3_done) and restore_bytes > self.target_ram_bytes:
            await self.set_balloon_bytes(restore_bytes, wait_ack=False, min_bytes=BASE_RAM_BYTES)
            self.last_expansion_time = time.monotonic()

        self.stage1_done = False
        self.stage2_done = False
        self.stage3_done = False
        self._stage3_paused = False
        self._reset_stage3_watchdog()
        self._write_status()
        if was_demoted:
            asyncio.create_task(self.send_guest_ctrl("WAKE_ACTIVE"))

    async def on_focus_in(self) -> None:
        if self.focused:
            return
        self.focused = True
        self._focus_epoch += 1
        self.unfocused_since = None
        self.mem_event.set()
        await self._wake_active_state()

    async def on_focus_out(self) -> None:
        if not self.focused:
            return
        self.focused = False
        self._focus_epoch += 1
        self.unfocused_since = time.monotonic()
        self._reset_stage3_watchdog()
        self._write_status()

    async def lifecycle_tick(self) -> None:
        await self._run_watchdogs_tick()
        if self.focused or self.unfocused_since is None:
            return

        epoch = self._focus_epoch
        idle_sec = time.monotonic() - self.unfocused_since

        # 1. FÁZIS (1.0s): Ring 0 C6 engedélyezés + Compute slice-ok bővítése 14C/28T-re (I/O 14,15,30,31 szabadon marad)
        if idle_sec >= 1.0 and not self.stage1_done:
            self.stage1_done = True
            asyncio.create_task(asyncio.to_thread(self._mark_zram_idle))
            self.set_ring0_c6_disable(False)
            self.set_compute_slices_cpus("0-13,16-29")

        # 2. FÁZIS (60.0s): Hollow Tile offload + Host ZRAM ZSTD-1 idle recompress + RAM zsugorítás
        if idle_sec >= 60.0 and not self.stage2_done:
            self.stage2_done = True
            self._write_status()
            self.pre_hollow_ram_bytes = self.target_ram_bytes
            await self.send_guest_ctrl("HOLLOW_TILE")
            await asyncio.sleep(0.5)
            if self.focused or self._focus_epoch != epoch or not self.stage2_done:
                return
            await asyncio.to_thread(self._recompress_idle_zram)

            if self.mem_connected:
                reclaimable = max(0, self.guest_free_bytes - TARGET_CUSHION)
                shrunk = max(BASE_RAM_BYTES, self.target_ram_bytes // 2, self.target_ram_bytes - reclaimable)
                if self.target_ram_bytes != shrunk:
                    await self.set_balloon_bytes(shrunk, wait_ack=True)

        # 3. FÁZIS (900.0s): Watchdog-védett QMP stop + 4 GiB DOCK_RAM_BYTES (vagy opcionális ACPI S3)
        mode = self._stage3_mode()
        if idle_sec >= 900.0 and not self.stage3_done and not self._safe_mode_xid and not self._guest_panicked and mode not in ("off", "none", "hollow"):
            busy_reason = await self._check_stage3_watchdog()
            if busy_reason is not None:
                self._write_status()
                return
            self.stage3_done = True
            self._write_status()
            await self.send_guest_ctrl("HOLLOW_TILE")
            await asyncio.sleep(0.5)
            if self.focused or self._focus_epoch != epoch or not self.stage3_done:
                return
            await self.set_balloon_bytes(DOCK_RAM_BYTES, wait_ack=True, min_bytes=DOCK_RAM_BYTES)
            if self.focused or self._focus_epoch != epoch or not self.stage3_done:
                return
            if self._export_queue_busy() or (
                self.last_expansion_time > 0.0 and (time.monotonic() - self.last_expansion_time) < STAGE3_MEM_QUIET_SEC
            ):
                self.stage3_done = False
                self._stage3_quiet_streak = 0
                self._stage3_watchdog_reason = "final_pre_stop_guard"
                self._write_status()
                return
            if mode == "s3":
                self._stage3_paused = False
                await self.send_guest_ctrl("SLEEP_S3")
            else:
                res = await self.qmp_cmd({"execute": "stop"})
                if "return" in res:
                    self._stage3_paused = True
                else:
                    self.stage3_done = False
                    self._stage3_paused = False
                    self._stage3_quiet_streak = 0
                    self._stage3_watchdog_reason = "qmp_stop_failed"
                self._write_status()

    # ==========================================================================
    # TISZTA WORKSTATION LEÁLLÍTÁSI KEZELŐ
    # ==========================================================================
    async def graceful_shutdown(self) -> None:
        self.running = False
        self._write_status()
        self.mem_event.set()
        self.set_ring0_c6_disable(False)
        self.set_compute_slices_cpus("0-13,16-29")
        if self.vsock_ctrl_reader_task and not self.vsock_ctrl_reader_task.done():
            self.vsock_ctrl_reader_task.cancel()
        if self.vsock_ctrl_writer is not None and not self.vsock_ctrl_writer.is_closing():
            self.vsock_ctrl_writer.close()
        for t in self._tasks:
            if not t.done():
                t.cancel()
        if self._stage3_paused:
            try:
                await self.qmp_cmd({"execute": "cont"})
            except Exception:
                pass
            self._stage3_paused = False
            self.stage3_done = False
        if self.qmp_writer is not None and not self.qmp_writer.is_closing():
            self.qmp_writer.close()
        for srv in self._servers:
            srv.close()
        for sock in (FOCUS_SOCK, GUEST_CTRL_SOCK):
            if sock.exists():
                try:
                    sock.unlink()
                except OSError:
                    pass

    # ==========================================================================
    # ESEMÉNYVEZÉRELT MEMÓRIASKÁLÁZÓ ÉS UNIX SOCKET <-> AF_VSOCK HIDAK
    # ==========================================================================
    async def lifecycle_loop(self) -> None:
        tick = 0
        try:
            while self.running:
                await asyncio.sleep(1.0)
                tick += 1
                await self.lifecycle_tick()

                if tick % 5 == 0:
                    self._write_status()
                if not self.stage3_done and tick % 10 == 0:
                    await self.update_zram_writeback_gate()
        except asyncio.CancelledError:
            pass

    async def scaler_loop(self) -> None:
        try:
            while self.running:
                self.mem_event.clear()

                if not self.stage3_done and self.mem_connected:
                    now = time.monotonic()
                    if self.guest_free_bytes < LOW_FREE_TRIGGER and self.target_ram_bytes < MAX_RAM_BYTES:
                        since_expand = now - self.last_expansion_time
                        if since_expand < EXPAND_COOLDOWN_SEC:
                            try:
                                await asyncio.wait_for(self.mem_event.wait(), timeout=EXPAND_COOLDOWN_SEC - since_expand)
                            except asyncio.TimeoutError:
                                pass
                            continue

                        deficit = TARGET_CUSHION - self.guest_free_bytes
                        steps = max(1, (deficit + STEP_BYTES - 1) // STEP_BYTES)
                        new_target = min(MAX_RAM_BYTES, self.target_ram_bytes + steps * STEP_BYTES)
                        if self.stage2_done:
                            self.pre_hollow_ram_bytes = max(self.pre_hollow_ram_bytes, new_target)
                        self.last_expansion_time = time.monotonic()
                        await self.set_balloon_bytes(new_target, wait_ack=False)
                        try:
                            await asyncio.wait_for(self.mem_event.wait(), timeout=EXPAND_COOLDOWN_SEC)
                        except asyncio.TimeoutError:
                            pass
                        continue

                    if not self.stage2_done and self.guest_free_bytes > SHRINK_TRIGGER and self.target_ram_bytes > BASE_RAM_BYTES:
                        rem = SHRINK_HYSTERESIS_SEC - (now - self.last_expansion_time)

                        if rem <= 0:
                            if not self._shrink_in_flight:
                                self._shrink_in_flight = True
                                excess = self.guest_free_bytes - TARGET_CUSHION
                                shrink_step = max(STEP_BYTES, min(2 * 1024**3, ((excess // 2) // STEP_BYTES) * STEP_BYTES))
                                new_target = max(self._effective_ram_floor(), self.target_ram_bytes - shrink_step)
                                asyncio.create_task(self._background_shrink_step(new_target))
                            try:
                                await asyncio.wait_for(self.mem_event.wait(), timeout=1.0)
                            except asyncio.TimeoutError:
                                pass
                            continue
                        try:
                            await asyncio.wait_for(self.mem_event.wait(), timeout=rem)
                        except asyncio.TimeoutError:
                            pass
                        continue

                await self.mem_event.wait()

        except asyncio.CancelledError:
            pass

    async def handle_focus_client(self, reader: asyncio.StreamReader, _: asyncio.StreamWriter) -> None:
        while self.running:
            line = await reader.readline()
            if not line:
                break
            msg = line.decode(errors="ignore").strip()
            if msg == "FOCUS_IN":
                await self.on_focus_in()
            elif msg == "FOCUS_OUT":
                await self.on_focus_out()

    async def handle_ctrl_client(self, reader: asyncio.StreamReader, _: asyncio.StreamWriter) -> None:
        while self.running:
            line = await reader.readline()
            if not line:
                break
            cmd = line.decode(errors="ignore").strip()
            if not cmd:
                continue

            if cmd in ("PREPARE_S4", "HIBERNATE_NOW", "SLEEP_S3"):
                if self._stage3_paused:
                    await self.qmp_cmd({"execute": "cont"})
                    self._stage3_paused = False
                self.stage3_done = True
                self._write_status()
            elif (self.stage2_done or self.stage3_done) and cmd.startswith("SPAWN_HEAD"):
                await self._wake_active_state(wakeup_delay=0.35)
                self.unfocused_since = time.monotonic()
            await self.send_guest_ctrl(cmd)

    async def send_guest_ctrl(self, cmd: str) -> None:
        for attempt in range(16):
            writer = await self.ensure_vsock_ctrl()
            if writer is not None:
                try:
                    writer.write((cmd.strip() + "\n").encode("utf-8"))
                    await writer.drain()
                    return
                except Exception:
                    self.vsock_ctrl_writer = None
            if attempt < 15:
                await asyncio.sleep(0.2)

    async def handle_vsock_mem_client(self, reader: asyncio.StreamReader, _: asyncio.StreamWriter) -> None:
        self.mem_connected = True
        try:
            while self.running:
                try:
                    data = await reader.readexactly(8)
                    self.guest_free_bytes = struct.unpack("<Q", data)[0]
                    self.mem_event.set()
                except asyncio.IncompleteReadError:
                    break
        finally:
            self.mem_connected = False

    async def start_vsock_mem_server(self) -> None:
        sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((socket.VMADDR_CID_ANY, VSOCK_PORT_MEM))
        sock.listen(8)
        sock.setblocking(False)
        server = await asyncio.start_server(self.handle_vsock_mem_client, sock=sock)

        self._servers.append(server)
        async with server:
            try:
                await server.serve_forever()
            except asyncio.CancelledError:
                pass

    async def vsock_ctrl_keeper(self) -> None:
        try:
            while self.running:
                was_disconnected = not self._ctrl_connected
                writer = await self.ensure_vsock_ctrl()
                if was_disconnected and writer is not None:
                    asyncio.create_task(asyncio.to_thread(self.sync_windows_apps))
                await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            pass

    async def run(self) -> None:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(RUN_DIR, 1000, 1000)
            os.chmod(RUN_DIR, 0o750)

        for sock in (FOCUS_SOCK, GUEST_CTRL_SOCK):
            if sock.exists():
                sock.unlink()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(self.graceful_shutdown()))

        focus_srv = await asyncio.start_unix_server(self.handle_focus_client, path=str(FOCUS_SOCK))
        ctrl_srv = await asyncio.start_unix_server(self.handle_ctrl_client, path=str(GUEST_CTRL_SOCK))
        self._servers = [focus_srv, ctrl_srv]
        _sd_notify("READY=1")

        for sock in (FOCUS_SOCK, GUEST_CTRL_SOCK):
            if os.geteuid() == 0:
                os.chown(sock, 1000, 1000)
                os.chmod(sock, 0o660)

        self._write_status()
        await asyncio.to_thread(self.sync_windows_apps)
        async with focus_srv, ctrl_srv:
            self._tasks = [
                asyncio.create_task(self.lifecycle_loop()),
                asyncio.create_task(self.scaler_loop()),
                asyncio.create_task(self.start_vsock_mem_server()),
                asyncio.create_task(self.vsock_ctrl_keeper()),
            ]
            await asyncio.gather(*self._tasks)


if __name__ == "__main__":
    asyncio.run(SymbiontHostDaemon().run())
