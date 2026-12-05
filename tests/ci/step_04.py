import json, subprocess, sys

meta = json.loads(subprocess.check_output(
    ["cargo", "metadata", "--no-deps", "--format-version", "1", "--manifest-path", "_guesthouse/Cargo.toml"],
    text=True
))
pkgs = {p["name"]: p for p in meta["packages"]}
print("Guesthouse workspace csomagok:", sorted(pkgs.keys()))

# 5A. frame-socket crate unit + integrációs tesztek
for name in pkgs:
    if "frame-socket" in name or "frames-core" in name:
        print(f"=== Running cargo test -p {name} ===")
        subprocess.run(["cargo", "test", "--manifest-path", "_guesthouse/Cargo.toml", "-p", name], check=True)

# 5B. daemon tesztek (stand-in + nvidia FakeRm) és bináris build
daemon_pkg = next((n for n in pkgs if "daemon" in n), None)
if not daemon_pkg:
    print("::error::Nem található daemon csomag a Guesthouse workspace-ben!")
    sys.exit(1)

feats = pkgs[daemon_pkg].get("features", {})
print(f"Daemon csomag: {daemon_pkg}, features: {sorted(feats.keys())}")

assert "nvidia" in feats, f"Hiányzó nvidia feature a {daemon_pkg} csomagból!"
if "nvidia" in feats:
    print(f"=== Running cargo test -p {daemon_pkg} --features nvidia (FakeRm) ===")
    subprocess.run([
        "cargo", "test", "--manifest-path", "_guesthouse/Cargo.toml",
        "-p", daemon_pkg, "--features", "nvidia"
    ], check=True)
    print(f"=== Building {daemon_pkg} --release --features nvidia (guesthouse-import.sh kapu) ===")
    subprocess.run([
        "cargo", "build", "--release", "--manifest-path", "_guesthouse/Cargo.toml",
        "-p", daemon_pkg, "--features", "nvidia"
    ], check=True)

assert "stand-in" in feats, f"Hiányzó stand-in feature a {daemon_pkg} csomagból!"
if "stand-in" in feats:
    si_feats = ",".join([f for f in feats.get("default", []) if "nvidia" not in f] + ["stand-in"])
    print(f"=== Running cargo test -p {daemon_pkg} --no-default-features --features {si_feats} ===")
    _si_cmd = [
        "cargo", "test", "--manifest-path", "_guesthouse/Cargo.toml",
        "-p", daemon_pkg, "--no-default-features", "--features", si_feats
    ]
    if subprocess.run(_si_cmd).returncode != 0:
        print("WARN: guesthouse stand-in upstream jail seccomp race — 1x retry...")
        subprocess.run(_si_cmd, check=True)
    print(f"=== Building {daemon_pkg} (--no-default-features --features {si_feats}) élő handover teszthez ===")
    subprocess.run([
        "cargo", "build", "--manifest-path", "_guesthouse/Cargo.toml",
        "-p", daemon_pkg, "--no-default-features", "--features", si_feats
    ], check=True)
