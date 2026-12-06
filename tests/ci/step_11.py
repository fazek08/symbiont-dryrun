import pathlib, re, subprocess
bs = pathlib.Path("scripts/bootstrap.sh").read_text(encoding="utf-8")
checked = 0
_mod_opts = list(re.findall(r"(?m)^\s*options\s+(zfs|spl|kvm|kvm_intel)\s+(.+)$", bs))
assert _mod_opts, "Nem található egyetlen modprobe options sor sem a bootstrap.sh-ban!"
for mod, rest in _mod_opts:
    r = subprocess.run(["modinfo", "-F", "parm", mod], capture_output=True, text=True)
    if mod in ("zfs", "spl"):
        assert r.returncode == 0, f"modinfo {mod} sikertelen!"
    elif r.returncode != 0:
        continue
    valid = {ln.split(":", 1)[0].strip() for ln in r.stdout.splitlines() if ":" in ln}
    for tok in rest.split():
        if "=" in tok and not tok.startswith("#"):
            pname = tok.split("=", 1)[0]
            assert pname in valid, f"bootstrap.sh nem létező kernel modul paraméter: {mod}.{pname}"
            checked += 1
assert checked >= 10, f"Túl kevés modprobe paraméter ellenőrizve: {checked}"
print(f"OK [3B.modinfo] {checked} db bootstrap.sh kernel modul paraméter validálva valódi modinfo-val!")
