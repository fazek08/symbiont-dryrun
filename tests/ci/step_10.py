import fcntl, pathlib, re, subprocess, time

txt = pathlib.Path("/usr/local/bin/symbiont-zfs-sync.sh").read_text(encoding="utf-8")
m = re.search(r"(/run/[^\s\"']+\.lock|/var/lock/[^\s\"']+)", txt)
assert m, "symbiont-zfs-sync.sh: nem található flock fájlútvonal!"
lpath = pathlib.Path(m.group(1))
lpath.parent.mkdir(parents=True, exist_ok=True)
nonblock = bool(re.search(r"\bflock\b[^\n;|&]*(-n|--nonblock)\b", txt))

pre = subprocess.check_output(
    ["zfs", "list", "-H", "-t", "snapshot", "-o", "name", "nitro/creative_projects"],
    text=True,
).splitlines()

lf = open(lpath, "w")
proc = None
try:
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    proc = subprocess.Popen(
        ["/usr/local/bin/symbiont-zfs-sync.sh"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.8)
    mid = subprocess.check_output(
        ["zfs", "list", "-H", "-t", "snapshot", "-o", "name", "nitro/creative_projects"],
        text=True,
    ).splitlines()
    assert pre == mid, f"symbiont-zfs-sync.sh snapshotot készített aktív flock mellett! rc={proc.poll()}"
    if nonblock:
        rc = proc.wait(timeout=3)
        assert rc in (0, 1), f"flock -n váratlan rc={rc}"
    else:
        assert proc.poll() is None, f"Blokkoló flock mellett túl korán kilépett (rc={proc.poll()})"
finally:
    lf.close()

if not nonblock and proc is not None:
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 0, f"Lock elengedése után sikertelen sync (rc={proc.returncode}): {out}\n{err}"
    assert not re.search(r"cannot receive|cannot send|dataset is busy|already exists", err, re.I), err