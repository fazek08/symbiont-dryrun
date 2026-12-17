#!/usr/bin/env python3
"""
Symbiont V6.0 Guesthouse - Production QEMU & Guesthouse Daemon Launcher
- Anonim memfd handover (FD 12 = gpupv-iomem 64G, FD 13 = gpupv-ram 48G)
- Guesthouse daemon UID 1000 (/run/symbiont/run/frames.sock 0600)
- Aszimmetrikus 8/6/2 CPU- és IOThread-affinitás (natív sched_setaffinity)
- Két QMP csatorna: qmp.sock (64 Hz ballon) + qmp-lifecycle.sock (S4/ZFS/quit)
- S4 ZRAM pillanatkép mentés/visszatöltés (/nitro/vm_os/zram_s4_state) a P:/Q: integritásához
"""

from concurrent.futures import ThreadPoolExecutor
import glob

_DEAD_VIRTIOFSD_PIDS: set[int] = set()

def virtiofsd_watchdog(procs: list) -> list[int]:
    """Figyeli a 6x virtiofsd PID-et; váratlan kilépésnél CRITICAL log + desktop alert."""
    newly_dead: list[int] = []
    for p in procs:
        pid = getattr(p, "pid", None)
        if pid is None or pid in _DEAD_VIRTIOFSD_PIDS:
            continue
        rc = p.poll()
        if rc is not None:
            _DEAD_VIRTIOFSD_PIDS.add(pid)
            newly_dead.append(pid)
            msg = f"CRITICAL: virtiofsd (PID {pid}) váratlanul leállt (rc={rc})!"
            print(msg, file=sys.stderr, flush=True)
            try:
                subprocess.Popen(["logger", "-t", "symbiont-watchdog", msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass
    return newly_dead
import json
import os
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

RUN_DIR = Path("/run/symbiont")
GH_RUN_DIR = RUN_DIR / "run"
VM_DIR = Path("/nitro/vm_os")
ZRAM_SNAP_DIR = VM_DIR / "zram_s4_state"
FLAGS_JSON = Path("/etc/symbiont/gpupv-flags.json")
VIRTIOFSD_BIN = "/usr/lib/virtiofsd"

SYMB_UID = int(os.environ.get("SUDO_UID", "1000"))
try:
    _pw = pwd.getpwuid(SYMB_UID)
    SYMB_USER = _pw.pw_name
    SYMB_GID = _pw.pw_gid
    SYMB_HOME = _pw.pw_dir
except KeyError:
    SYMB_USER = os.environ.get("SUDO_USER", "developer")
    SYMB_GID = int(os.environ.get("SUDO_GID", "1000"))
    SYMB_HOME = "/home/developer"
GUESTHOUSE_STORE = os.environ.get("GUESTHOUSE_STORE", f"{SYMB_HOME}/.local/share/guesthouse")

GH_DAEMON_BIN = os.environ.get("GH_DAEMON_BIN", "/usr/local/bin/guesthouse-daemon")
QEMU_BIN = os.environ.get("QEMU_BIN") or shutil.which("qemu-system-x86_64") or "/usr/local/bin/qemu-system-x86_64"
QEMU_BIOS_DIR = str(Path(QEMU_BIN).resolve().parent.parent / "share/qemu")

RING1_COMPUTE = {8, 9, 10, 11, 12, 13, 24, 25, 26, 27, 28, 29}
IOTHREAD_CORES = {"iothread-sas": {31}, "iothread-scratch": {15}, "iothread-nvme": {30}}
ZRAM_LABELS = {2: "PAGEFILE", 3: "SCRATCH"}


def stop_proc(proc: subprocess.Popen | None, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def clear_zram_s4_state() -> None:
    if not ZRAM_SNAP_DIR.is_dir():
        return
    for p in ZRAM_SNAP_DIR.glob("zram*.img.zst*"):
        try:
            p.unlink()
        except OSError:
            pass


def save_zram_s4_state() -> None:
    ZRAM_SNAP_DIR.mkdir(parents=True, exist_ok=True)

    def _save_one(idx: int) -> None:
        dev = f"/dev/zram{idx}"
        tmp = ZRAM_SNAP_DIR / f"zram{idx}.img.zst.tmp"
        dst = ZRAM_SNAP_DIR / f"zram{idx}.img.zst"
        with open(dev, "rb") as in_dev:
            subprocess.run(["zstd", "-1", "-T2", "-q", "-f", "-o", str(tmp)], stdin=in_dev, check=True)
        os.replace(tmp, dst)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(_save_one, ZRAM_LABELS.keys()))


def _stamp_ntfs_serial(dev: str, idx: int) -> None:
    """Fix 8-bájtos NTFS Volume Serial (primary + backup boot sector), hogy MountMgr cold booton is felismerje P:/Q:-t."""
    serial = f"SYMBZRM{idx}"[:8].encode("ascii")
    with open(dev, "r+b") as f:
        hdr = f.read(512)
        if len(hdr) < 512 or hdr[3:11] != b"NTFS    ":
            return
        bps = int.from_bytes(hdr[0x0B:0x0D], "little") or 512
        total_sectors = int.from_bytes(hdr[0x28:0x30], "little")
        f.seek(0x48)
        f.write(serial)
        if total_sectors > 0:
            backup_off = total_sectors * bps
            try:
                f.seek(backup_off)
                bk = f.read(512)
                if len(bk) == 512 and bk[3:11] == b"NTFS    ":
                    f.seek(backup_off + 0x48)
                    f.write(serial)
            except OSError:
                pass
        f.flush()


def ensure_zram_disks() -> None:
    for idx in ZRAM_LABELS:
        dev = f"/dev/zram{idx}"
        if not os.path.exists(dev):
            raise RuntimeError(f"Hiányzó ZRAM eszköz: {dev}")
        recomp = Path(f"/sys/block/zram{idx}/recomp_algorithm")
        if recomp.exists():
            try:
                recomp.write_text("algo=zstd priority=1")
            except OSError:
                pass
        ra = Path(f"/sys/block/zram{idx}/queue/read_ahead_kb")
        if ra.exists():
            try:
                ra.write_text("0")
            except OSError:
                pass
        size_path = Path(f"/sys/block/zram{idx}/disksize")
        if size_path.read_text().strip() == "0":
            Path(f"/sys/block/zram{idx}/comp_algorithm").write_text("lz4")
            size_path.write_text("10737418240")

    restore_failed = False
    has_full_s4_snap = all((ZRAM_SNAP_DIR / f"zram{idx}.img.zst").is_file() for idx in ZRAM_LABELS)
    if has_full_s4_snap:
        def _restore_one(idx: int) -> None:
            snap = ZRAM_SNAP_DIR / f"zram{idx}.img.zst"
            with open(f"/dev/zram{idx}", "wb") as out_dev:
                subprocess.run(["zstd", "-dc", str(snap)], stdout=out_dev, check=True)

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(_restore_one, ZRAM_LABELS.keys()))
        except (subprocess.CalledProcessError, OSError) as exc:
            print(f"[!] Sérült S4 ZRAM snapshot, tiszta NTFS fallback ({exc})", flush=True)
            restore_failed = True
        else:
            clear_zram_s4_state()
            return

    clear_zram_s4_state()
    for idx, label in ZRAM_LABELS.items():
        dev = f"/dev/zram{idx}"
        probe_type = ""
        if not restore_failed:
            probe = subprocess.run(["blkid", "-o", "value", "-s", "TYPE", dev], capture_output=True, text=True)
            probe_type = probe.stdout.strip()
        if restore_failed or probe_type != "ntfs":
            subprocess.run(["mkfs.ntfs", "-F", "-q", "-L", label, dev], check=True)
            _stamp_ntfs_serial(dev, idx)


def spawn_virtiofsd(core: int, tag: str, shared_dir: str, extra_args: list[str], threads: int = 4) -> subprocess.Popen:
    sock_path = RUN_DIR / f"virtiofs-{tag}.sock"
    if sock_path.exists():
        sock_path.unlink()
    cmd = [
        VIRTIOFSD_BIN,
        f"--socket-path={sock_path}",
        f"--shared-dir={shared_dir}",
        "--cache=auto",
        "--inode-file-handles=prefer",
        f"--thread-pool-size={threads}",
        *extra_args,
    ]
    unpriv = os.geteuid() == 0 and any("--uid-map" in a for a in extra_args)
    if unpriv:
        os.chown(RUN_DIR, SYMB_UID, SYMB_GID)
        cmd.append("--sandbox=namespace")
    return subprocess.Popen(cmd, user=SYMB_UID if unpriv else None, group=SYMB_GID if unpriv else None, preexec_fn=lambda: os.sched_setaffinity(0, {core}))


def qmp_recv(sock: socket.socket, buf: bytearray) -> dict | None:
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            line = bytes(buf[:nl]).strip()
            del buf[: nl + 1]
            if line:
                try:
                    return json.loads(line.decode())
                except Exception:
                    pass
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf.extend(chunk)


def qmp_exec(sock: socket.socket, buf: bytearray, cmd: dict, events: list[dict] | None = None) -> dict:
    sock.sendall(json.dumps(cmd).encode() + b"\n")
    while True:
        msg = qmp_recv(sock, buf)
        if msg is None:
            return {}
        if "return" in msg or "error" in msg:
            return msg
        if events is not None and "event" in msg:
            events.append(msg)


def detect_window_base() -> int:
    phys_bits = 46
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("address sizes"):
                phys_bits = int(line.split(":")[1].split()[0])
                break
    except Exception:
        pass
    return (1 << 40) if phys_bits >= 42 else (1 << 36)


def load_gpupv_flags() -> list[str]:
    if FLAGS_JSON.is_file():
        data = json.loads(FLAGS_JSON.read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            return [str(x) for x in data]
    base = hex(detect_window_base())
    return [
        "-device", f"vmbus-bridge,mmio-base={base},mmio-size=0x1000000000",
        "-device", "hv-timesync",
        "-chardev", f"socket,id=gpg,path={GH_RUN_DIR}/global.sock,reconnect-ms=500",
        "-object", "memory-backend-file,id=gpio,size=64G,mem-path=/proc/self/fd/12,share=on",
        "-device", f"gpupv-global,chardev=gpg,instanceid=711dad3a-73ce-468b-90a9-ede6906841b2,iomem=gpio,iomem-base={base}",
        "-chardev", f"socket,id=gpv,path={GH_RUN_DIR}/vgpu.sock,reconnect-ms=500",
        "-device", "gpupv-vgpu,chardev=gpv,instanceid=7a1e2f30-4c55-4d6e-9f10-0123456789ab",
        "-device", "gpupv-render,channel=7a1e2f30-4c55-4d6e-9f10-0123456789ab,hostcaps=1,vendor-id=0x10de,device-id=0x2bfe",
    ]


def build_qemu_cmd(
    *,
    ovmf_code: str,
    ovmf_vars: str | Path,
    raw_disk: str | Path,
    mounts: list[tuple[int, str, str, str, list[str], int]],
    gpupv_flags: list[str],
    run_dir: Path = RUN_DIR,
    vm_dir: Path = VM_DIR,
    qemu_bin: str = QEMU_BIN,
    bios_dir: str = QEMU_BIOS_DIR,
    accel: str = "kvm",
    kernel_irqchip: str = "on",
    cpu: str = "host,migratable=no,+invtsc,hv-relaxed,hv-vapic,hv-spinlocks=0x1fff,hv-vpindex,hv-runtime,hv-time,hv-synic,hv-stimer,hv-stimer-direct,hv-frequencies,hv-reset,hv-ipi,hv-tlbflush,hv-tlbflush-ext,hv-reenlightenment,hv-emsr-bitmap,hv-xmm-input,kvm=off",
    smp: str = "16,sockets=1,dies=1,cores=8,threads=2",
    mem: str = "48G",
    aio: str = "io_uring",
    zram2: str = "/dev/zram2",
    zram3: str = "/dev/zram3",
    audiodev: str = "pipewire,id=sound",
    include_vsock: bool = True,
    extra_args: list[str] | None = None,
) -> list[str]:
    qemu_cmd = [qemu_bin]
    if extra_args:
        qemu_cmd.extend(extra_args)
    if bios_dir and os.path.isdir(bios_dir):
        qemu_cmd.extend(["-L", bios_dir])
    qemu_cmd.extend([
        "-drive", f"if=pflash,format=raw,readonly=on,file={ovmf_code},unit=0",
        "-drive", f"if=pflash,format=raw,file={ovmf_vars},unit=1",
        "-name", "gpupv,process=win11-symbiont",
        "-machine", f"q35,accel={accel},smm=on,kernel-irqchip={kernel_irqchip},memory-backend=ram0",
        "-nodefaults", "-no-user-config", "-no-shutdown",
        "-global", "q35-pcihost.pci-hole64-size=256G",
        "-cpu", cpu,
        "-smp", smp,
        "-m", mem,
        "-object", f"memory-backend-file,id=ram0,size={mem},mem-path=/proc/self/fd/13,share=on,prealloc=off",
        "-device", "virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on",
        "-device", "pvpanic",
        "-rtc", "base=utc,driftfix=slew",
        "-object", "iothread,id=iothread-sas",
        "-object", "iothread,id=iothread-scratch",
        "-object", "iothread,id=iothread-nvme",
        "-drive", f"file={raw_disk},format=raw,if=none,id=drv-os,discard=unmap,detect-zeroes=unmap,cache=none,aio={aio}",
        "-device", "virtio-blk-pci,drive=drv-os,id=dev-os,iothread=iothread-nvme,num-queues=4,queue-size=1024,bootindex=1",
        "-drive", f"file={zram2},format=raw,if=none,id=drv-zram2,cache=none,aio={aio}",
        "-device", "virtio-blk-pci,drive=drv-zram2,id=blk-pagefile,iothread=iothread-sas,num-queues=4,queue-size=1024",
        "-drive", f"file={zram3},format=raw,if=none,id=drv-zram3,cache=none,aio={aio}",
        "-device", "virtio-blk-pci,drive=drv-zram3,id=blk-scratch,iothread=iothread-scratch,num-queues=4,queue-size=1024",
    ])
    setup_iso = vm_dir / "symbiont-setup.iso"
    if setup_iso.is_file():
        qemu_cmd.extend([
            "-drive", f"file={setup_iso},if=none,id=drv-setup,media=cdrom,readonly=on",
            "-device", "ide-cd,drive=drv-setup,bus=ide.0",
        ])

    for _, sock_tag, fs_tag, _, _, _ in mounts:
        qemu_cmd.extend([
            "-chardev", f"socket,id=chr-{sock_tag},path={run_dir}/virtiofs-{sock_tag}.sock",
            "-device", f"vhost-user-fs-pci,chardev=chr-{sock_tag},tag={fs_tag},queue-size=1024",
        ])

    qemu_cmd.extend([
        *gpupv_flags,
        "-audiodev", audiodev,
        "-device", "ich9-intel-hda",
        "-device", "hda-output,audiodev=sound",
        "-netdev", "user,id=net0",
        "-device", "virtio-net-pci,netdev=net0,mac=52:54:00:59:4d:36",
    ])
    if include_vsock:
        qemu_cmd.extend(["-device", "vhost-vsock-pci,id=vsock0,guest-cid=3"])
    qemu_cmd.extend([
        "-qmp", f"unix:{run_dir}/qmp.sock,server=on,wait=off",
        "-qmp", f"unix:{run_dir}/qmp-lifecycle.sock,server=on,wait=off",
    ])
    return qemu_cmd


def run_lifecycle_loop(
    qemu: subprocess.Popen,
    qmp_sock: socket.socket,
    qmp_buf: bytearray,
    is_stop_requested,
    *,
    run_dir: Path = RUN_DIR,
    s4_timeout: float = 90.0,
    sync_script: str = "/usr/local/bin/symbiont-zfs-sync.sh",
    on_save_s4=save_zram_s4_state,
    on_clear_s4=clear_zram_s4_state,
    virtiofsd_procs=None,
) -> int:
    qmp_sock.settimeout(0.2)
    stop_dispatched = False
    stop_deadline_fired = False
    s4_sent = False
    stop_started_at = 0.0
    pending_events: list[dict] = []

    def send_guest_line(line: bytes) -> bool:
        ctrl_sock_path = run_dir / "guest-ctrl.sock"
        if ctrl_sock_path.is_socket():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cs:
                    cs.settimeout(1.0)
                    cs.connect(str(ctrl_sock_path))
                    cs.sendall(line)
                    return True
            except Exception:
                pass
        for _ in range(10):
            try:
                with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as vs:
                    vs.settimeout(1.0)
                    vs.connect((3, 5002))
                    vs.sendall(line)
                    return True
            except Exception:
                time.sleep(0.3)
        return False

    while qemu.poll() is None:
        if virtiofsd_procs:
            virtiofsd_watchdog(virtiofsd_procs)
        for _ev in list(pending_events):
            if isinstance(_ev, dict) and _ev.get("event") == "GUEST_PANICKED":
                try:
                    (run_dir / "guest-panicked").write_text(f"{int(time.time())} GUEST_PANICKED\n", encoding="utf-8")
                except OSError:
                    pass
                pending_events.remove(_ev)
        if is_stop_requested() and not stop_dispatched:
            stop_dispatched = True
            stop_started_at = time.monotonic()
            try:
                st = qmp_exec(qmp_sock, qmp_buf, {"execute": "query-status"}, pending_events).get("return", {}).get("status", "")
                if st == "paused":
                    qmp_exec(qmp_sock, qmp_buf, {"execute": "cont"}, pending_events)
                    time.sleep(0.2)
                elif st == "suspended":
                    qmp_exec(qmp_sock, qmp_buf, {"execute": "system_wakeup"}, pending_events)
                    time.sleep(0.5)
            except Exception:
                pass
            panic_flag = Path(os.environ.get("SYMBIONT_RUN_DIR", "/run/symbiont")) / "guest-panicked"
            enable_s4 = (not panic_flag.exists()) and os.environ.get("SYMBIONT_ENABLE_S4", "1").strip().lower() not in ("0", "false", "off", "no")
            s4_sent = send_guest_line(b"PREPARE_S4\n") if enable_s4 else False
            if s4_sent:
                try:
                    base_bytes = 8 * 1024**3
                    qmp_exec(qmp_sock, qmp_buf, {"execute": "balloon", "arguments": {"value": base_bytes}}, pending_events)
                    for _ in range(300):
                        res = qmp_exec(qmp_sock, qmp_buf, {"execute": "query-balloon"}, pending_events)
                        if res.get("return", {}).get("actual", 0) <= base_bytes:
                            break
                        time.sleep(0.05)
                except Exception:
                    pass
                s4_sent = send_guest_line(b"HIBERNATE_NOW\n")

            if not s4_sent:
                stop_deadline_fired = True
                try:
                    qmp_exec(qmp_sock, qmp_buf, {"execute": "system_powerdown"}, pending_events)
                except Exception:
                    pass
        if stop_dispatched and not stop_deadline_fired and (time.monotonic() - stop_started_at) >= s4_timeout:
            stop_deadline_fired = True
            try:
                qmp_exec(qmp_sock, qmp_buf, {"execute": "system_powerdown"}, pending_events)
            except Exception:
                pass
        try:
            msg = pending_events.pop(0) if pending_events else qmp_recv(qmp_sock, qmp_buf)
            if msg is None:
                break
            if msg.get("event") == "SHUTDOWN":
                qmp_exec(qmp_sock, qmp_buf, {"execute": "quit"})
                try:
                    qemu.wait(timeout=15.0)
                except subprocess.TimeoutExpired:
                    stop_proc(qemu, 5.0)
                if s4_sent and not stop_deadline_fired:
                    on_save_s4()
                else:
                    on_clear_s4()
                if os.path.exists(sync_script):
                    subprocess.run([sync_script], check=False)
                break
        except socket.timeout:
            continue
        except Exception:
            break
    return qemu.wait()


def start_guesthouse_daemon(
    *,
    daemon_bin: str | Path | None = None,
    run_dir: Path | None = None,
    gh_run_dir: Path | None = None,
    store_dir: str | Path | None = None,
    ram_bytes: int = 48 * 1024**3,
    ram_label: str = "48G",
    iomem_bytes: int = 64 * 1024**3,
    drop_privs: bool = True,
    pin_cpus: bool = True,
    timeout: float = 5.0,
    capture_output: bool = False,
) -> subprocess.Popen:
    dbin = str(daemon_bin) if daemon_bin is not None else GH_DAEMON_BIN
    rdir = Path(run_dir) if run_dir is not None else RUN_DIR
    grdir = Path(gh_run_dir) if gh_run_dir is not None else (rdir / "run")
    sdir = str(store_dir) if store_dir is not None else GUESTHOUSE_STORE

    fd_iomem = os.memfd_create("gpupv-iomem", 0)
    os.ftruncate(fd_iomem, iomem_bytes)
    os.dup2(fd_iomem, 12)
    os.set_inheritable(12, True)
    if fd_iomem != 12:
        os.close(fd_iomem)

    fd_ram = os.memfd_create("gpupv-ram", 0)
    os.ftruncate(fd_ram, ram_bytes)
    os.dup2(fd_ram, 13)
    os.set_inheritable(13, True)
    if fd_ram != 13:
        os.close(fd_ram)

    daemon_env = os.environ.copy()
    daemon_env.update({
        "HOME": SYMB_HOME,
        "USER": SYMB_USER,
        "GUESTHOUSE_STORE": sdir,
        "GUESTHOUSE_SLOT": "0",
        "GUESTHOUSE_RAM": ram_label,
        "GUESTHOUSE_JAIL": "off",
    })

    def daemon_preexec() -> None:
        if pin_cpus:
            os.sched_setaffinity(0, RING1_COMPUTE)
        if drop_privs:
            os.initgroups(SYMB_USER, SYMB_GID)
            os.setgid(SYMB_GID)
            os.setuid(SYMB_UID)

    popen_kw: dict = {
        "env": daemon_env,
        "pass_fds": (12, 13),
    }
    if pin_cpus or drop_privs:
        popen_kw["preexec_fn"] = daemon_preexec
    if capture_output:
        popen_kw["stdout"] = subprocess.PIPE
        popen_kw["stderr"] = subprocess.STDOUT
        popen_kw["text"] = True

    daemon = subprocess.Popen([dbin, str(rdir)], **popen_kw)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if daemon.poll() is not None:
            out = ""
            if capture_output and daemon.stdout:
                out = "\n" + daemon.stdout.read()
            raise RuntimeError(f"A guesthouse-daemon váratlanul leállt (kód: {daemon.returncode})!{out}")
        if (grdir / "vgpu.sock").exists() and (grdir / "global.sock").exists():
            return daemon
        time.sleep(0.05)

    stop_proc(daemon, timeout=3.0)
    out = ""
    if capture_output and daemon.stdout:
        out = "\n" + daemon.stdout.read()
    raise RuntimeError(f"A guesthouse-daemon socketek nem jöttek létre {timeout:.1f} másodpercen belül!{out}")


def main() -> int:
    if os.geteuid() != 0:
        print("HIBA: Root jogosultság szükséges!", file=sys.stderr)
        return 1

    raw_disk = VM_DIR / "win11_ltsc.raw"
    setup_json = Path(GUESTHOUSE_STORE) / "setup/setup.json"
    if not raw_disk.is_file():
        print(f"HIBA: Hiányzó {raw_disk}", file=sys.stderr)
        return 1
    if not setup_json.is_file():
        print(f"HIBA: Hiányzó {setup_json} (futtasd a Guesthouse telepítőt)", file=sys.stderr)
        return 1

    GH_RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(RUN_DIR, SYMB_UID, SYMB_GID)
    os.chown(GH_RUN_DIR, SYMB_UID, SYMB_GID)
    os.chmod(RUN_DIR, 0o750)
    os.chmod(GH_RUN_DIR, 0o750)

    ovmf_code = "/usr/share/edk2/x64/OVMF_CODE.4m.fd" if os.path.exists("/usr/share/edk2/x64/OVMF_CODE.4m.fd") else "/usr/share/edk2/x64/OVMF_CODE.fd"
    ovmf_vars_tpl = "/usr/share/edk2/x64/OVMF_VARS.4m.fd" if os.path.exists("/usr/share/edk2/x64/OVMF_VARS.4m.fd") else "/usr/share/edk2/x64/OVMF_VARS.fd"
    ovmf_vars = VM_DIR / "OVMF_VARS.fd"
    if not ovmf_vars.exists():
        shutil.copyfile(ovmf_vars_tpl, ovmf_vars)

    subprocess.run(["modprobe", "vhost_vsock"], check=False)
    ensure_zram_disks()

    vfs_procs: list[subprocess.Popen] = []
    daemon: subprocess.Popen | None = None
    qemu: subprocess.Popen | None = None
    qmp_sock: socket.socket | None = None

    stop_requested = False

    def on_stop_signal(_sig: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, on_stop_signal)
    signal.signal(signal.SIGINT, on_stop_signal)

    try:
        mounts = [
            (14, "cache", "render_cache", "/nitro/render_cache", [f"--uid-map=:0:{SYMB_UID}:1:", f"--gid-map=:0:{SYMB_GID}:1:"], 4),
            (14, "projects", "creative_projects", "/nitro/creative_projects", [f"--uid-map=:0:{SYMB_UID}:1:", f"--gid-map=:0:{SYMB_GID}:1:", "--announce-submounts"], 4),
            (14, "assets", "creative_assets", "/pool/creative_assets", [f"--uid-map=:0:{SYMB_UID}:1:", f"--gid-map=:0:{SYMB_GID}:1:"], 2),
            (15, "scratch", "adobe_scratch", "/nitro/adobe_scratch", [], 4),
            (15, "apps", "win_apps", "/nitro/win_apps", [], 2),
            (15, "static", "win_static", "/nitro/win_appdata_static", [], 2),
        ]

        for core, sock_tag, _, path, extra, threads in mounts:
            vfs_procs.append(spawn_virtiofsd(core, sock_tag, path, extra, threads=threads))

        for _ in range(150):
            if all((RUN_DIR / f"virtiofs-{sock_tag}.sock").exists() for _, sock_tag, _, _, _, _ in mounts):
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("A virtiofsd socketek nem jöttek létre 3.0 másodpercen belül!")

        daemon = start_guesthouse_daemon(gh_run_dir=GH_RUN_DIR)

        gpupv_flags = load_gpupv_flags()
        qemu_cmd = build_qemu_cmd(
            ovmf_code=ovmf_code,
            ovmf_vars=ovmf_vars,
            raw_disk=raw_disk,
            mounts=mounts,
            gpupv_flags=gpupv_flags,
        )

        qemu_env = os.environ.copy()
        qemu_env.update({
            "XDG_RUNTIME_DIR": f"/run/user/{SYMB_UID}",
            "PIPEWIRE_RUNTIME_DIR": f"/run/user/{SYMB_UID}",
            "PIPEWIRE_LATENCY": "128/48000",
        })

        qemu = subprocess.Popen(
            qemu_cmd,
            env=qemu_env,
            preexec_fn=lambda: os.sched_setaffinity(0, RING1_COMPUTE),
            pass_fds=(12, 13),
        )

        lifecycle_path = RUN_DIR / "qmp-lifecycle.sock"
        for _ in range(50):
            if qemu.poll() is not None:
                raise RuntimeError(f"A QEMU folyamat induláskor leállt (kód: {qemu.returncode})!")
            if lifecycle_path.exists():
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("A qmp-lifecycle.sock nem jött létre 5.0 másodpercen belül!")

        qmp_buf = bytearray()
        qmp_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        qmp_sock.settimeout(5.0)
        qmp_sock.connect(str(lifecycle_path))
        qmp_recv(qmp_sock, qmp_buf)
        qmp_exec(qmp_sock, qmp_buf, {"execute": "qmp_capabilities"})
        qmp_exec(qmp_sock, qmp_buf, {"execute": "balloon", "arguments": {"value": 8 * 1024**3}})

        cpus = []
        for _ in range(50):
            cpus = qmp_exec(qmp_sock, qmp_buf, {"execute": "query-cpus-fast"}).get("return", [])
            if len(cpus) == 16:
                break
            time.sleep(0.1)

        for cpu in cpus:
            idx, tid = cpu["cpu-index"], cpu["thread-id"]
            core = (idx // 2) if (idx % 2 == 0) else (16 + idx // 2)
            os.sched_setaffinity(tid, {core})

        for iot in qmp_exec(qmp_sock, qmp_buf, {"execute": "query-iothreads"}).get("return", []):
            if iot["id"] in IOTHREAD_CORES:
                os.sched_setaffinity(iot["thread-id"], IOTHREAD_CORES[iot["id"]])

        return run_lifecycle_loop(qemu, qmp_sock, qmp_buf, lambda: stop_requested, virtiofsd_procs=vfs_procs)
    finally:
        if qmp_sock is not None:
            try:
                qmp_sock.close()
            except OSError:
                pass
        stop_proc(qemu, 15.0)
        stop_proc(daemon, 5.0)
        for vp in vfs_procs:
            stop_proc(vp, 3.0)
        for sp in glob.glob(f"{RUN_DIR}/virtiofs-*.sock") + [f"{RUN_DIR}/qmp.sock", f"{RUN_DIR}/qmp-lifecycle.sock"]:
            try:
                os.unlink(sp)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
