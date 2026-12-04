import fcntl, pathlib, re, subprocess
txt = pathlib.Path("/usr/local/bin/symbiont-zfs-sync.sh").read_text(encoding="utf-8")
m = re.search(r"(/run/[^\s\"']+\.lock|/var/lock/[^\s\"']+)", txt)
assert m, "symbiont-zfs-sync.sh: nem található flock fájlútvonal!"
lpath = pathlib.Path(m.group(1)); lpath.parent.mkdir(parents=True, exist_ok=True)
pre = subprocess.check_output(["zfs", "list", "-H", "-t", "snapshot", "-o", "name", "nitro/creative_projects"], text=True).splitlines()
with open(lpath, "w") as lf:
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    r = subprocess.run(["/usr/local/bin/symbiont-zfs-sync.sh"], capture_output=True, text=True, timeout=5)
post = subprocess.check_output(["zfs", "list", "-H", "-t", "snapshot", "-o", "name", "nitro/creative_projects"], text=True).splitlines()
assert pre == post, f"symbiont-zfs-sync.sh snapshotot készített aktív flock mellett! rc={r.returncode}"
