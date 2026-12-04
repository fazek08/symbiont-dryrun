import os, pathlib, re, subprocess
home = os.path.expanduser("~")
bins = set()
for p in pathlib.Path("configs").glob("*"):
    if p.suffix in (".service", ".timer", ".socket"):
        txt = p.read_text(encoding="utf-8").replace("%h", home).replace("%u", os.environ.get("USER", "runner"))
        for m in re.findall(r'ExecStart(?:Pre|Post)?=-?(?:/bin/bash\s+)?(/[^\s"]+)', txt):
            bins.add(m)
created = []
for b in sorted(bins):
    bp = pathlib.Path(b)
    if not bp.exists():
        subprocess.run(["sudo", "mkdir", "-p", str(bp.parent)], check=True)
        subprocess.run(["sudo", "ln", "-sf", "/bin/true", str(bp)], check=True)
        created.append(b)
pathlib.Path("/tmp/symbiont-step2-symlinks.txt").write_text("\n".join(created), encoding="utf-8")
