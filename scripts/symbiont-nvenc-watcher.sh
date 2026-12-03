#!/usr/bin/env bash
set -euo pipefail

LOCKFILE="/run/symbiont-nvenc.lock"
exec 201>"$LOCKFILE"
flock -n 201 || exit 0

EXPORT_QUEUE="/nitro/render_cache/export_queue"
FAILED_DIR="${EXPORT_QUEUE}/failed"
FINAL_DIR="/nitro/creative_projects/Exports"
ALPHA_DIR="${FINAL_DIR}/Alpha_Masters"

mkdir -p "$EXPORT_QUEUE" "$FAILED_DIR" "$FINAL_DIR" "$ALPHA_DIR"

has_open_fd() {
    python3 - "$1" << 'PY'
import os, sys
try:
    target = os.stat(sys.argv[1])
except OSError:
    sys.exit(1)
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    fd_dir = f"/proc/{pid}/fd"
    try:
        for fd in os.listdir(fd_dir):
            try:
                st = os.stat(os.path.join(fd_dir, fd))
                if (st.st_dev, st.st_ino) == (target.st_dev, target.st_ino):
                    sys.exit(0)
            except OSError:
                pass
    except OSError:
        pass
sys.exit(1)
PY
}

wait_for_vram() {
    while true; do
        free_mib="$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -d ' ' || true)"
        if [[ "$free_mib" =~ ^[0-9]+$ && "$free_mib" -ge 1536 ]]; then
            break
        fi
        sleep 5
    done
}

transcode_file() {
    local fname="$1"
    local lower="${fname,,}"
    [[ "$fname" == .* ]] && return 0
    if [[ "$lower" != *.mov && "$lower" != *.mxf ]]; then
        return 0
    fi

    local src="${EXPORT_QUEUE}/${fname}"
    [[ -f "$src" ]] || return 0

    local stable_count=0
    local zero_count=0
    local prev_size=-1
    while [[ "$stable_count" -lt 2 ]]; do
        [[ -f "$src" ]] || return 0
        local cur_size
        cur_size="$(stat -c%s "$src" 2>/dev/null || echo 0)"
        if [[ "$cur_size" -gt 0 && "$cur_size" -eq "$prev_size" ]] && ! has_open_fd "$src"; then
            stable_count=$((stable_count + 1))
            zero_count=0
        elif [[ "$cur_size" -eq 0 ]] && ! has_open_fd "$src"; then
            zero_count=$((zero_count + 1))
            stable_count=0
            if [[ "$zero_count" -ge 2 ]]; then
                mv -f "$src" "${FAILED_DIR}/${fname}" 2>/dev/null || true
                return 0
            fi
        else
            stable_count=0
            zero_count=0
        fi
        prev_size="$cur_size"
        sleep 3
    done

    local stream_info
    if ! stream_info="$(ffprobe -v error -select_streams v:0 -show_entries stream=pix_fmt,color_primaries,color_transfer,color_space,color_range -of default=noprint_wrappers=1 "$src" 2>/dev/null)"; then
        mv -f "$src" "${FAILED_DIR}/${fname}" 2>/dev/null || true
        return 0
    fi

    local pix_fmt color_primaries color_trc colorspace color_range
    pix_fmt="$(awk -F= '$1=="pix_fmt"{print $2}' <<< "$stream_info" | head -n 1)"
    color_primaries="$(awk -F= '$1=="color_primaries"{print $2}' <<< "$stream_info" | head -n 1)"
    color_trc="$(awk -F= '$1=="color_transfer"{print $2}' <<< "$stream_info" | head -n 1)"
    colorspace="$(awk -F= '$1=="color_space"{print $2}' <<< "$stream_info" | head -n 1)"
    color_range="$(awk -F= '$1=="color_range"{print $2}' <<< "$stream_info" | head -n 1)"
    pix_fmt="${pix_fmt:-yuv422p10le}"

    # ProRes 4444 / RGBA alfa-csatornás mester védelme (HEVC NVENC nem támogat alfát)
    if [[ "$pix_fmt" == *"yuva"* || "$pix_fmt" == *"rgba"* ]]; then
        local alpha_dst="${ALPHA_DIR}/${fname}"
        if [[ -e "$alpha_dst" ]]; then
            local stamp
            stamp="$(date -u +%Y%m%d_%H%M%S)"
            alpha_dst="${ALPHA_DIR}/${fname%.*}_${stamp}.${fname##*.}"
        fi
        mv -f "$src" "$alpha_dst"
        chown 1000:1000 "$alpha_dst" 2>/dev/null || true
        return 0
    fi

    local base="${fname%.*}"
    local dst="${FINAL_DIR}/${base}_master.mp4"
    if [[ -e "$dst" ]]; then
        local stamp
        stamp="$(date -u +%Y%m%d_%H%M%S)"
        dst="${FINAL_DIR}/${base}_master_${stamp}.mp4"
    fi
    local tmp_dst="${FINAL_DIR}/.${base}_master.$$.tmp.mp4"

    wait_for_vram

    local enc_args=()
    if [[ "$pix_fmt" == *"444"* ]]; then
        enc_args=(-profile:v rext -pix_fmt yuv444p10le -cq 16 -spatial-aq 1)
    else
        enc_args=(-profile:v main10 -pix_fmt p010le -cq 19 -spatial-aq 1 -temporal-aq 1 -b_ref_mode middle)
    fi

    local color_args=()
    [[ -n "$color_primaries" && "$color_primaries" != "unknown" ]] && color_args+=(-color_primaries "$color_primaries")
    [[ -n "$color_trc" && "$color_trc" != "unknown" ]] && color_args+=(-color_trc "$color_trc")
    [[ -n "$colorspace" && "$colorspace" != "unknown" ]] && color_args+=(-colorspace "$colorspace")
    [[ -n "$color_range" && "$color_range" != "unknown" ]] && color_args+=(-color_range "$color_range")

    if ffmpeg -nostdin -y -hide_banner -loglevel error \
        -i "$src" \
        -map 0:v:0 -map "0:a?" \
        -c:v hevc_nvenc -preset p7 -tune hq \
        "${enc_args[@]}" \
        "${color_args[@]}" \
        -tag:v hvc1 -movflags +faststart+write_colr \
        -c:a aac -b:a 320k \
        "$tmp_dst"; then
        chown 1000:1000 "$tmp_dst" 2>/dev/null || true
        mv -f "$tmp_dst" "$dst"
        rm -f "$src"
    else
        rm -f "$tmp_dst"
        mv -f "$src" "${FAILED_DIR}/${fname}" 2>/dev/null || true
    fi
}

coproc INOTIFY { exec inotifywait -m -q -e close_write,moved_to --format '%f' "$EXPORT_QUEUE"; }
trap 'kill "${INOTIFY_PID:-}" 2>/dev/null || true; exit 0' TERM INT EXIT
sleep 0.2

shopt -s nullglob nocaseglob
for existing in "$EXPORT_QUEUE"/*.mov "$EXPORT_QUEUE"/*.mxf; do
    has_open_fd "$existing" && continue
    transcode_file "$(basename "$existing")"
done
shopt -u nullglob nocaseglob

while IFS= read -r -u "${INOTIFY[0]}" fname; do
    transcode_file "$fname"
done
