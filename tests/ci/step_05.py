import pathlib, re, subprocess, sys

gh = pathlib.Path("_guesthouse")
test_files = sorted(gh.rglob("*_test.cpp"))
if not test_files:
    print("::error::Nincs *_test.cpp fájl az upstream Guesthouse repóban!")
    sys.exit(1)

for tf in test_files:
    drv_root = tf.parent.parent
    inc_dirs = sorted({tf.parent, drv_root} | {p.parent for p in drv_root.rglob("*.h")})
    tf_txt = tf.read_text(encoding="utf-8", errors="ignore")
    extra = []
    for inc in re.findall(r'#include\s+"([^"]+\.h)"', tf_txt):
        cand = (tf.parent / inc).resolve().with_suffix(".cpp")
        if cand.is_file() and str(cand) not in extra:
            extra.append(str(cand))
    cmd = ["g++", "-std=c++20", "-O2", "-Wall", str(tf), *extra]
    for d in inc_dirs:
        cmd.extend(["-I", str(d)])
    out_bin = pathlib.Path("/tmp") / tf.stem
    cmd.extend(["-o", str(out_bin)])
    print(f"=== Compiling C++ test: {tf.relative_to(gh)} (extra={len(extra)}) ===")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(res.stderr)
        print(f"::error::C++ teszt fordítása sikertelen ({tf.name})")
        sys.exit(1)
    print(f"=== Running {out_bin.name} ===")
    subprocess.run([str(out_bin)], check=True)
    print(f"OK {tf.name} PASS")
