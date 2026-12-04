import os, pathlib, socket, struct, subprocess
# 9c. Élő Rust viewer -> AF_VSOCK 5001 kimenő InputPacket drót-teszt (DisplayResize + DisplayClose + DragDropPath)
subprocess.run(["sudo", "modprobe", "vsock_loopback"], capture_output=True)
assert pathlib.Path("/sys/module/vsock_loopback").exists(), "vsock_loopback modul nem tölthető be — 5001 drót-teszt nem hagyható ki!"
if True:
    import threading as _th9
    _v5001_rx = bytearray()
    _v5001_srv = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    _v5001_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    _v5001_srv.bind((socket.VMADDR_CID_ANY, 15001)); _v5001_srv.listen(2); _v5001_srv.settimeout(10.0)
    def _acc_5001():
        try:
            _c5, _ = _v5001_srv.accept(); _c5.settimeout(3.0)
            with _c5:
                while True:
                    _ch = _c5.recv(4096)
                    if not _ch: break
                    _v5001_rx.extend(_ch)
        except OSError:
            pass
    _t5001 = _th9.Thread(target=_acc_5001, daemon=True); _t5001.start()
    try:
        _e5001 = os.environ.copy()
        _e5001.update({"SYMBIONT_VSOCK_CID": "1", "SYMBIONT_VSOCK_INPUT_PORT": "15001"})
        _r5001 = subprocess.run(["cargo", "test", "--manifest-path", "viewer/Cargo.toml", "symbiont_vsock_wire_tests::test_vsock_input_wire", "--", "--exact"], env=_e5001, capture_output=True, text=True, timeout=60)
        assert _r5001.returncode == 0 and "1 passed" in _r5001.stdout, f"test_vsock_input_wire hiba:\n{_r5001.stdout}\n{_r5001.stderr}"
    finally:
        _t5001.join(timeout=5.0); _v5001_srv.close()
    _exp_dnd = rb"Z:\a.psd"
    assert len(_v5001_rx) == 64 * 3 + len(_exp_dnd), f"Hibás 5001 wire hossz: {len(_v5001_rx)}"
    _p1 = struct.unpack_from("<BBBBHHii5dQ", _v5001_rx, 0)
    _p2 = struct.unpack_from("<BBBBHHii5dQ", _v5001_rx, 64)
    _p3 = struct.unpack_from("<BBBBHHii5dQ", _v5001_rx, 128)
    assert _p1[0] == 12 and _p1[1] == 2 and _p1[8] == 1920.0 and _p1[9] == 1080.0, f"5001 DisplayResize hiba: {_p1}"
    assert _p2[0] == 15 and _p2[1] == 2 and _p2[4] == 2, f"5001 DisplayClose hiba: {_p2}"
    assert _p3[0] == 13 and _p3[1] == 1 and _p3[6] == len(_exp_dnd) and bytes(_v5001_rx[192:]) == _exp_dnd, f"5001 DragDropPath hiba: {_p3}"
    print("OK Élő Rust viewer -> AF_VSOCK (15001) kimenő InputPacket (Resize + Close + DragDropPath) drót-teszt zöld!")
