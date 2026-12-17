#!/usr/bin/env bash
set -euo pipefail

LOCKFILE="/run/symbiont-tiering-gc.lock"
exec 202>"$LOCKFILE"
flock -n 202 || exit 0

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - 80% WATERMARK & 30-DAY ZPAQ IDLE MICRO-BATCH ARCHIVER
# ==============================================================================

PROJECTS_DIR="/nitro/creative_projects"
DOWNLOADS_DIR="/nitro/downloads"
COLD_DOWNLOADS_DIR="/pool/cold_downloads"
VAULT_ARCHIVE="/pool/vault_zpaq/projects.zpaq"

if pgrep -x 'ffmpeg|blender|resolve' >/dev/null 2>&1; then
    exit 0
fi

gpu_util=""
for busy_node in /sys/class/drm/card*/device/gpu_busy_percent; do
    if [[ -r "$busy_node" ]]; then
        gpu_util="$(tr -d ' \n' < "$busy_node" 2>/dev/null || true)"
        break
    fi
done
if [[ -z "$gpu_util" ]] && command -v nvidia-smi >/dev/null 2>&1; then
    gpu_util="$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -d ' ' || echo 0)"
fi
if [[ "$gpu_util" =~ ^[0-9]+$ && "$gpu_util" -ge 25 ]]; then
    exit 0
fi

# Mount-namespace független (st_dev, st_ino) nyitott fájlleíró ellenőrzés (virtiofsd pivot_root kompatibilis)
has_open_files() {
    [[ -e "$1" ]] || return 1
    python3 - "$1" << 'PY'
import os, stat, sys

root = sys.argv[1]
try:
    root_st = os.lstat(root)
except OSError:
    sys.exit(1)

target_inodes = {(root_st.st_dev, root_st.st_ino)}
if stat.S_ISDIR(root_st.st_mode):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
                target_inodes.add((st.st_dev, st.st_ino))
            except OSError:
                pass

for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    fd_dir = f"/proc/{pid}/fd"
    try:
        for fd in os.listdir(fd_dir):
            try:
                st = os.stat(os.path.join(fd_dir, fd))
                if (st.st_dev, st.st_ino) in target_inodes:
                    sys.exit(0)
            except OSError:
                pass
    except OSError:
        pass
sys.exit(1)
PY
}

max_tree_mtime() {
    find "$1" -printf '%T@\n' 2>/dev/null | sort -n | tail -n 1 || echo "0"
}

NITRO_CAP="$(zpool list -H -o cap nitro | tr -d '%')"
if [[ "$NITRO_CAP" -ge 80 ]]; then
    mkdir -p "$COLD_DOWNLOADS_DIR"
    find "$DOWNLOADS_DIR" -mindepth 1 -maxdepth 1 -mtime +1 -print0 | while IFS= read -r -d '' item; do
        has_open_files "$item" && continue
        rsync -a --remove-source-files "$item" "$COLD_DOWNLOADS_DIR/" || true
        find "$item" -type d -empty -delete 2>/dev/null || true
    done
    NITRO_CAP="$(zpool list -H -o cap nitro | tr -d '%')"
    if [[ "$NITRO_CAP" -ge 80 && -d "/nitro/render_cache" ]]; then
        find "/nitro/render_cache" -mindepth 1 -maxdepth 1 ! -name "export_queue" -mtime +7 -print0 | while IFS= read -r -d '' cache_item; do
            has_open_files "$cache_item" && continue
            rm -rf "$cache_item" || true
        done
    fi
    zpool trim nitro || true
fi

mkdir -p "$(dirname "$VAULT_ARCHIVE")"

while IFS= read -r -d '' proj_dir; do
    proj_name="$(basename "$proj_dir")"

    [[ "$proj_name" == *_ACTIVE ]] && continue
    [[ "$proj_name" == "Desktop" || "$proj_name" == "Documents" || "$proj_name" == "Downloads" || "$proj_name" == "Exports" || "$proj_name" == "ComfyOutputs" ]] && continue
    [[ -f "${proj_dir}/.keep" ]] && continue

    if find "$proj_dir" -mtime -30 -print -quit | grep -q .; then
        continue
    fi

    has_open_files "$proj_dir" && continue
    pre_mtime="$(max_tree_mtime "$proj_dir")"

    if (cd "$PROJECTS_DIR" && zpaqfranz a "$VAULT_ARCHIVE" "$proj_name" -m1 -t12); then
        if has_open_files "$proj_dir"; then
            continue
        fi
        post_mtime="$(max_tree_mtime "$proj_dir")"
        if [[ "$post_mtime" != "$pre_mtime" ]]; then
            continue
        fi

        rm -rf "$proj_dir"
        cat > "${PROJECTS_DIR}/${proj_name}.archived" <<EOF
SYMBIONT_ZPAQ_STUB
ARCHIVE=${VAULT_ARCHIVE}
PROJECT=${proj_name}
ARCHIVED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
EOF
        chown 1000:1000 "$VAULT_ARCHIVE" "${PROJECTS_DIR}/${proj_name}.archived" 2>/dev/null || true

        NITRO_CAP="$(zpool list -H -o cap nitro | tr -d '%')"
        [[ "$NITRO_CAP" -lt 75 ]] && break
    fi

done < <(find "$PROJECTS_DIR" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\0' | sort -z -n | cut -z -d' ' -f2-)

mkdir -p "/var/cache"
for pool_pair in "nitro:/nitro/creative_projects" "pool:/pool/creative_assets"; do
    pool_name="${pool_pair%%:*}"
    dedup_root="${pool_pair#*:}"
    hash_db="/var/cache/symbiont_brt_${pool_name}.json"
    [ -d "$dedup_root" ] || continue
    if [ -f "$hash_db" ] && [ "$(stat -c%s "$hash_db" 2>/dev/null || echo 0)" -gt 67108864 ]; then
        rm -f "$hash_db"
    fi
    dedup_targets=()
    for target_dir in "$dedup_root"/*/; do
        [ -d "$target_dir" ] || continue
        target_dir="${target_dir%/}"
        find "$target_dir" -type f -newermt "24 hours ago" -print -quit | grep -q . || continue
        has_open_files "$target_dir" && continue
        dedup_targets+=("$target_dir")
    done
    if [ "${#dedup_targets[@]}" -ne 0 ]; then
        python3 - "$hash_db" "${dedup_targets[@]}" << 'PY' || true
import errno, fcntl, hashlib, json, os, pathlib, stat, struct, subprocess, sys

cache_path = pathlib.Path(sys.argv[1])
roots = [pathlib.Path(p) for p in sys.argv[2:]]
min_size = 1048576
FIDEDUPERANGE = 0xC0189436
DEDUPE_CHUNK = 16 * 1024 * 1024

try:
    done = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
except Exception:
    done = {}

by_size = {}
for root in roots:
    for dp, _, fns in os.walk(root, followlinks=False):
        for fn in fns:
            if fn.startswith(".symbiont-brt-"):
                continue
            fp = pathlib.Path(dp) / fn
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size < min_size:
                continue
            by_size.setdefault(st.st_size, []).append((fp, st))

def sha256_file(path, limit=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        if limit is not None:
            h.update(f.read(limit))
        else:
            for chunk in iter(lambda: f.read(1048576), b""):
                h.update(chunk)
    return h.hexdigest()

def try_fideduperange(src_path, dst_path, total_size):
    src_fd = dst_fd = -1
    try:
        src_fd = os.open(src_path, os.O_RDONLY)
        dst_fd = os.open(dst_path, os.O_RDWR)
        off = 0
        while off < total_size:
            ln = min(DEDUPE_CHUNK, total_size - off)
            buf = bytearray(struct.pack("<QQHHIqQQiI", off, ln, 1, 0, 0, dst_fd, off, 0, 0, 0))
            fcntl.ioctl(src_fd, FIDEDUPERANGE, buf, True)
            _, _, _, _, _, _, _, deduped, status, _ = struct.unpack("<QQHHIqQQiI", buf)
            if status == 1:
                return "differs"
            if status < 0:
                if -status in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL):
                    return "unsupported"
                return "error"
            off += deduped if deduped > 0 else ln
        return "ok"
    except OSError as e:
        if e.errno in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL):
            return "unsupported"
        return "error"
    finally:
        if src_fd >= 0:
            os.close(src_fd)
        if dst_fd >= 0:
            os.close(dst_fd)

fidedupe_supported = True
used_mode = None
changed = False
for size, entries in by_size.items():
    if len(entries) < 2:
        continue
    by_prefix = {}
    for fp, st in entries:
        try:
            by_prefix.setdefault(sha256_file(fp, 65536), []).append((fp, st))
        except OSError:
            continue
    for group in by_prefix.values():
        if len(group) < 2:
            continue
        seen_hash = {}
        for fp, st in group:
            try:
                digest = sha256_file(fp)
            except OSError:
                continue
            if digest not in seen_hash:
                seen_hash[digest] = (fp, st)
                continue
            src_fp, src_st = seen_hash[digest]
            if (st.st_dev, st.st_ino) == (src_st.st_dev, src_st.st_ino):
                continue
            ckey = f"{st.st_dev}:{st.st_ino}"
            if done.get(ckey) == [st.st_mtime_ns, st.st_size, digest]:
                continue
            if fidedupe_supported:
                res = try_fideduperange(src_fp, fp, size)
                if res == "ok":
                    done[ckey] = [st.st_mtime_ns, st.st_size, digest]
                    used_mode = "fideduperange"
                    changed = True
                    continue
                if res == "differs":
                    continue
                if res == "unsupported":
                    fidedupe_supported = False
            tmp_fp = fp.parent / f".symbiont-brt-{os.getpid()}-{st.st_ino}.tmp"
            try:
                st_now = os.lstat(fp)
                src_now = os.lstat(src_fp)
                if (st_now.st_mtime_ns, st_now.st_size) != (st.st_mtime_ns, st.st_size):
                    continue
                if (src_now.st_mtime_ns, src_now.st_size) != (src_st.st_mtime_ns, src_st.st_size):
                    continue
                r = subprocess.run(["cp", "--reflink=always", "--", str(src_fp), str(tmp_fp)], capture_output=True)
                if r.returncode != 0:
                    tmp_fp.unlink(missing_ok=True)
                    continue
                os.chown(tmp_fp, st.st_uid, st.st_gid)
                os.chmod(tmp_fp, st.st_mode & 0o7777)
                os.utime(tmp_fp, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.replace(tmp_fp, fp)
                new_st = os.lstat(fp)
                done[f"{new_st.st_dev}:{new_st.st_ino}"] = [new_st.st_mtime_ns, new_st.st_size, digest]
                used_mode = used_mode or "ficlonerange"
                changed = True
            except OSError:
                tmp_fp.unlink(missing_ok=True)

if used_mode:
    done["__mode__"] = used_mode
if changed or not cache_path.exists():
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_tmp = cache_path.with_suffix(".tmp")
    cache_tmp.write_text(json.dumps(done), encoding="utf-8")
    os.replace(cache_tmp, cache_path)
PY
    fi
done
