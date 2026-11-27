#!/usr/bin/env python3
"""Symbiont V6.0 Guesthouse - Multi-Head App Spawner (Pure Python, zero shell quoting)"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

RUN_DIR = Path(os.environ.get("SYMBIONT_RUN_DIR", "/run/symbiont"))
CTRL_SOCK = RUN_DIR / "guest-ctrl.sock"
VIEWER_SOCK = RUN_DIR / "viewer.sock"
VIEWER_BIN = "/usr/local/bin/symbiont-wayland-viewer"

PRESETS: dict[str, tuple[int, str, str, str]] = {
    "photoshop": (1, r"W:\Adobe Photoshop 2026\Photoshop.exe", "adobe-photoshop", "Adobe Photoshop (Symbiont)"),
    "illustrator": (2, r"W:\Adobe Illustrator 2026\Support Files\Contents\Windows\Illustrator.exe", "adobe-illustrator", "Adobe Illustrator (Symbiont)"),
    "indesign": (3, r"W:\Adobe InDesign 2026\InDesign.exe", "adobe-indesign", "Adobe InDesign (Symbiont)"),
}


def send_unix(sock_path: Path, payload: str) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(3.0)
        s.connect(str(sock_path))
        s.sendall((payload.strip() + "\n").encode("utf-8"))


def open_viewer_head(payload: str) -> None:
    try:
        send_unix(VIEWER_SOCK, payload)
        return
    except OSError:
        pass
    if not os.path.isfile(VIEWER_BIN):
        raise FileNotFoundError(f"Nem található a {VIEWER_BIN} bináris!")
    subprocess.Popen([VIEWER_BIN], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(60):
        try:
            send_unix(VIEWER_SOCK, payload)
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"A {VIEWER_SOCK} nem vált elérhetővé 3.0 másodpercen belül!")


def main() -> int:
    if not CTRL_SOCK.is_socket():
        print(f"HIBA: A {CTRL_SOCK} nem elérhető! Fut a symbiont-host-daemon?", file=sys.stderr)
        return 1

    args = sys.argv[1:]
    if not args:
        print("Használat: symbiont-spawn.sh {photoshop|illustrator|indesign|desktop|custom <id> <w> <h> <exe> [app_id] [title]}", file=sys.stderr)
        return 1

    app = args[0]
    if app in ("desktop", "--desktop", "-d"):
        if not os.path.isfile(VIEWER_BIN):
            print(f"HIBA: Nem található a {VIEWER_BIN} bináris!", file=sys.stderr)
            return 2
        subprocess.Popen([VIEWER_BIN, "--desktop"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return 0
    if app in PRESETS:
        display_id, exe, app_id, title = PRESETS[app]
        width = int(args[1]) if len(args) > 1 else 2560
        height = int(args[2]) if len(args) > 2 else 1440
    elif app == "custom" and len(args) >= 5:
        display_id = int(args[1])
        width = int(args[2])
        height = int(args[3])
        exe = args[4]
        app_id = args[5] if len(args) > 5 else f"symbiont-display-{display_id}"
        title = " ".join(args[6:]) if len(args) > 6 else f"Symbiont App ({display_id})"
    else:
        print("Használat: symbiont-spawn.sh {photoshop|illustrator|indesign|desktop|custom <id> <w> <h> <exe> [app_id] [title]}", file=sys.stderr)
        return 1

    width = max(64, width & ~3)
    height = max(64, height & ~3)

    try:
        open_viewer_head(f"OPEN_HEAD {display_id} {width} {height} {app_id} {title}")
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"HIBA: {exc}", file=sys.stderr)
        return 2

    send_unix(CTRL_SOCK, f"SPAWN_HEAD {display_id} {width} {height} {exe}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
