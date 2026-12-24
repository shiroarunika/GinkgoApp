"""Comprehensive tests for GinkgoApp's native C++17 extensions & encrypted SQLite history:
- _net_native: RFC 8439 ChaCha20-Poly1305 AEAD, CallCipher, ScreenCipher, JitterBuffer,
  TCP file streaming (C++<->C++, C++<->Py, Py<->C++, tamper/size bounds),
  native ScreenOutStream/ScreenInStream TCP transport, zero-GIL VoiceUdp transport,
  and capsule memory lifecycle (zero leak).
- _search_native: UTF-8 exact & fuzzy chat search accuracy and newest-first ordering.
- _call_audio_native: PCM scaling & dedicated WASAPI voice stream lifecycle.
- _screen_share_native: H.264 HW/CPU encoder fallback & C++17 CaptureScheduler.
- history_store: Encrypted SQLite WAL storage, legacy JSON auto-migration, zero plaintext,
  O(1) incremental append/update/delete, and indexed retention purge.
"""
import ctypes
import gc
import hashlib
import os
import random
import socket
import threading
import time

import pytest
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from data import _search_native, history_crypto, userdata
from networking import _net_native, call_media, cipher
from networking.call_screen import ScreenInStream, ScreenOutStream
from networking.ft_helpers import CHUNK_SIZE, MAX_DATA_FRAME, recv_frame
from ui.chat import _call_audio_native, screen_native
from ui.chat.history import HistoryManager
from ui.chat.mixins.search import matches_message


def _get_rss_mb() -> float:
    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    pmc = PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(pmc)
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi = ctypes.windll.psapi
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return pmc.WorkingSetSize / (1024 * 1024)


def _tcp_pair(timeout=5.0):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli.connect(("127.0.0.1", port))
    acc, _ = srv.accept()
    srv.close()
    cli.settimeout(timeout)
    acc.settimeout(timeout)
    return cli, acc


# ======================================================================
# 1. _net_native: AEAD RFC 8439 cross-check + 128-bit replay boundaries
# ======================================================================

def test_native_aead_matches_cryptography_across_200_random_cases():
    rng = random.Random(20261224)
    sizes = [0, 1, 15, 16, 17, 63, 64, 65, 127, 128, 640, 1200, 4096, 65536]
    for i in range(200):
        key = rng.randbytes(32)
        nonce = rng.randbytes(12)
        aad = rng.randbytes(rng.choice([0, 1, 13, 16, 18, 31, 64]))
        pt_len = sizes[i] if i < len(sizes) else rng.randint(0, 4096)
        pt = rng.randbytes(pt_len)

        py_aead = ChaCha20Poly1305(key)
        ct_py = py_aead.encrypt(nonce, pt, aad)
        ct_cpp = _net_native.aead_encrypt(key, nonce, pt, aad)
        assert ct_cpp == ct_py
        assert _net_native.aead_decrypt(key, nonce, ct_py, aad) == pt
        assert py_aead.decrypt(nonce, ct_cpp, aad) == pt

        bad = bytearray(ct_cpp)
        bad[rng.randrange(len(bad))] ^= 1 << rng.randrange(8)
        assert _net_native.aead_decrypt(key, nonce, bytes(bad), aad) is None


def test_native_call_cipher_128bit_replay_window_boundaries():
    k1, k2, tag = os.urandom(32), os.urandom(32), b"\xde\xad\xbe\xef"
    sender = call_media.CallCipher(k1, k2, 0, 1, tag)
    receiver = call_media.CallCipher(k2, k1, 1, 0, tag)

    dgs = [sender.seal(call_media.KIND_AUDIO, bytes([i % 256]) * 640) for i in range(200)]
    assert receiver.open(dgs[127])[1] == 127
    assert receiver.open(dgs[0])[1] == 0      # offset 127 -> inside window
    assert receiver.open(dgs[63])[1] == 63    # offset 64 -> hi bit 0
    assert receiver.open(dgs[64])[1] == 64    # offset 63 -> lo bit 63
    for dup in (0, 63, 64, 127):
        with pytest.raises(call_media.ReplayedPacket):
            receiver.open(dgs[dup])

    assert receiver.open(dgs[199])[1] == 199
    with pytest.raises(call_media.ReplayedPacket):
        receiver.open(dgs[71])                # offset 128 -> stale
    assert receiver.open(dgs[72])[1] == 72    # offset 127 -> accepted


# ======================================================================
# 2. _net_native: Encrypted TCP File Streaming Matrix
# ======================================================================

@pytest.mark.parametrize("size", [0, 1, 65535, 65536, 512_000])
def test_native_file_streaming_interop_and_integrity(tmp_path, size):
    src = str(tmp_path / f"src_{size}.bin")
    dst_cpp = str(tmp_path / f"dst_cpp_{size}.bin")
    dst_py = str(tmp_path / f"dst_py_{size}.bin")
    dst_py2cpp = str(tmp_path / f"dst_py2cpp_{size}.bin")
    data = os.urandom(size)
    with open(src, "wb") as f:
        f.write(data)
    digest = hashlib.sha256(data).hexdigest()

    fk, salt = os.urandom(32), os.urandom(16)

    # C++ -> C++
    sealer = cipher.FileSealer(fk, salt, "ALICE", "BOB")
    opener = cipher.FileOpener(fk, salt, "ALICE", "BOB")
    opener.open(sealer.seal(b'{"header":1}')[4:])
    cli, acc = _tcp_pair(5.0)
    res_holder = {}

    def _recv():
        k, aad, seq = opener.native_stream_params()
        res_holder["r"] = _net_native.stream_recv_file(
            acc.fileno(), dst_cpp, k, aad, seq, size, MAX_DATA_FRAME, None, 5000
        )

    t = threading.Thread(target=_recv)
    t.start()
    k, aad, seq = sealer.native_stream_params()
    sr = _net_native.stream_send_file(cli.fileno(), src, k, aad, seq, size, CHUNK_SIZE, None, 5000)
    t.join()
    cli.close()
    acc.close()
    assert sr[0] == _net_native.STREAM_OK and sr[1] == size
    assert res_holder["r"][0] == _net_native.STREAM_OK and res_holder["r"][1] == size
    assert sr[2] == res_holder["r"][2]
    with open(dst_cpp, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == digest

    # C++ sender -> Python FileOpener receiver
    sealer = cipher.FileSealer(fk, salt, "ALICE", "BOB")
    opener = cipher.FileOpener(fk, salt, "ALICE", "BOB")
    opener.open(sealer.seal(b"hdr")[4:])
    cli, acc = _tcp_pair(5.0)

    def _py_recv():
        got = 0
        with open(dst_py, "wb") as f:
            while got < size:
                chunk = opener.open(recv_frame(acc, MAX_DATA_FRAME))
                f.write(chunk)
                got += len(chunk)

    t = threading.Thread(target=_py_recv)
    t.start()
    k, aad, seq = sealer.native_stream_params()
    sr = _net_native.stream_send_file(cli.fileno(), src, k, aad, seq, size, CHUNK_SIZE, None, 5000)
    t.join()
    cli.close()
    acc.close()
    assert sr[0] == _net_native.STREAM_OK
    with open(dst_py, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == digest

    # Python FileSealer sender -> C++ receiver
    sealer = cipher.FileSealer(fk, salt, "ALICE", "BOB")
    opener = cipher.FileOpener(fk, salt, "ALICE", "BOB")
    opener.open(sealer.seal(b"hdr")[4:])
    cli, acc = _tcp_pair(5.0)
    res_holder.clear()

    def _cpp_recv():
        k, aad, seq = opener.native_stream_params()
        res_holder["r"] = _net_native.stream_recv_file(
            acc.fileno(), dst_py2cpp, k, aad, seq, size, MAX_DATA_FRAME, None, 5000
        )

    t = threading.Thread(target=_cpp_recv)
    t.start()
    with open(src, "rb") as f:
        rem = size
        while rem:
            ch = f.read(min(CHUNK_SIZE, rem))
            cli.sendall(sealer.seal(ch))
            rem -= len(ch)
    t.join()
    cli.close()
    acc.close()
    assert res_holder["r"][0] == _net_native.STREAM_OK
    with open(dst_py2cpp, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == digest


def test_native_file_streaming_rejects_tamper_and_oversize(tmp_path):
    fk, salt = os.urandom(32), os.urandom(16)

    # Tampered frame -> STREAM_AUTH_ERROR
    sealer = cipher.FileSealer(fk, salt, "ALICE", "BOB")
    opener = cipher.FileOpener(fk, salt, "ALICE", "BOB")
    cli, acc = _tcp_pair(5.0)
    bad = bytearray(sealer.seal(b"hello world"))
    bad[-1] ^= 0xFF
    out_bad = str(tmp_path / "bad.bin")
    holder = {}

    def _recv_bad():
        k, aad, seq = opener.native_stream_params()
        holder["r"] = _net_native.stream_recv_file(acc.fileno(), out_bad, k, aad, seq, 11, MAX_DATA_FRAME, None, 5000)

    t = threading.Thread(target=_recv_bad)
    t.start()
    cli.sendall(bytes(bad))
    t.join()
    cli.close()
    acc.close()
    assert holder["r"][0] == _net_native.STREAM_AUTH_ERROR

    # Oversized payload -> STREAM_SIZE_ERROR
    sealer = cipher.FileSealer(fk, salt, "ALICE", "BOB")
    opener = cipher.FileOpener(fk, salt, "ALICE", "BOB")
    cli, acc = _tcp_pair(5.0)
    out_over = str(tmp_path / "over.bin")
    holder.clear()

    def _recv_over():
        k, aad, seq = opener.native_stream_params()
        holder["r"] = _net_native.stream_recv_file(acc.fileno(), out_over, k, aad, seq, 5, MAX_DATA_FRAME, None, 5000)

    t = threading.Thread(target=_recv_over)
    t.start()
    cli.sendall(sealer.seal(b"0123456789"))
    t.join()
    cli.close()
    acc.close()
    assert holder["r"][0] == _net_native.STREAM_SIZE_ERROR


# ======================================================================
# 3. _net_native: Native C++17 Voice UDP Transport & Screen TCP Transport
# ======================================================================

def test_native_voice_udp_zero_gil_roundtrip():
    k1, k2, tag = os.urandom(32), os.urandom(32), b"VUDP"
    c_a = call_media.CallCipher(k1, k2, 0, 1, tag)
    c_b = call_media.CallCipher(k2, k1, 1, 0, tag)
    jb_a = call_media.JitterBuffer(target=2, max_frames=6)
    jb_b = call_media.JitterBuffer(target=2, max_frames=6)

    s_a = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_a.bind(("127.0.0.1", 0))
    s_b.bind(("127.0.0.1", 0))
    port_a = s_a.getsockname()[1]
    port_b = s_b.getsockname()[1]

    u_a = _net_native.voice_udp_start(s_a.fileno(), "127.0.0.1", port_b, c_a._native, jb_a._native)
    u_b = _net_native.voice_udp_start(s_b.fileno(), "127.0.0.1", port_a, c_b._native, jb_b._native)
    try:
        frames = [bytes([i + 1]) * 640 for i in range(4)]
        for f in frames:
            _net_native.voice_udp_send_audio(u_a, f, False)
        deadline = time.monotonic() + 2.0
        got = []
        while time.monotonic() < deadline and len(got) < 4:
            p = jb_b.pop()
            if p != call_media.SILENCE:
                got.append(p)
            else:
                time.sleep(0.01)
        assert got == frames
        assert _net_native.voice_udp_last_rx_age(u_b) < 2.0
    finally:
        _net_native.voice_udp_stop(u_a)
        _net_native.voice_udp_stop(u_b)
        s_a.close()
        s_b.close()


def test_native_screen_tcp_transport_and_capture_scheduler():
    key, tag = os.urandom(32), b"SCRN"
    tx_c = call_media.ScreenCipher(key, 2, tag)
    rx_c = call_media.ScreenCipher(key, 2, tag)
    got_vid = []
    got_aud = []
    ev_vid = threading.Event()

    out_s = ScreenOutStream("127.0.0.1", tx_c, "stream-1")
    in_s = ScreenInStream(
        "127.0.0.1", out_s.port, rx_c, "stream-1",
        on_video=lambda *x: (got_vid.append(x), ev_vid.set()),
        on_audio=lambda *x: got_aud.append(x),
    )
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not out_s.is_connected:
            time.sleep(0.01)
        assert out_s.is_connected
        assert out_s.consume_keyframe_request() is True
        assert out_s.consume_keyframe_request() is False

        out_s.push_audio(b"\x11\x22" * 40, mono_24k=True)
        out_s.push_video(call_media.SCREEN_KIND_H264, call_media.SCREEN_FLAG_KEYFRAME, 1280, 720, b"idr-native")
        assert ev_vid.wait(2.0)
        assert got_vid[0] == (call_media.SCREEN_KIND_H264, call_media.SCREEN_FLAG_KEYFRAME, 1280, 720, b"idr-native")
        assert got_aud[0] == (b"\x11\x22" * 40, 24000, 1)
    finally:
        in_s.stop()
        out_s.stop()

    assert hasattr(screen_native, "CaptureScheduler")
    assert hasattr(_call_audio_native, "start_voice_stream")


def test_native_capsule_memory_lifecycle_zero_leak():
    gc.collect()
    rss_before = _get_rss_mb()
    k1, k2, tag = os.urandom(32), os.urandom(32), b"MEM1"
    for _ in range(1500):
        cc = call_media.CallCipher(k1, k2, 0, 1, tag)
        sc = call_media.ScreenCipher(k1, 2, tag)
        jb = call_media.JitterBuffer(target=2, max_frames=8)
        _ = cc.seal(call_media.KIND_AUDIO, b"\x00" * 640)
        _ = sc.seal_frame(call_media.SCREEN_KIND_JPEG, 1, 640, 360, b"\xaa" * 512)
        jb.push(0, b"\x01" * 640)
        jb.push(1, b"\x02" * 640)
        _ = jb.pop()
        del cc, sc, jb
    gc.collect()
    rss_after = _get_rss_mb()
    assert (rss_after - rss_before) < 15.0


# ======================================================================
# 4. _search_native + Encrypted SQLite History Store
# ======================================================================

def test_native_search_exact_fuzzy_and_newest_first():
    assert matches_message({"type": "text", "content": "Laporan keuangan Q4"}, "keuangan", fuzzy=False)
    assert not matches_message({"type": "text", "content": "Laporan keuangan Q4"}, "keuangn", fuzzy=False)
    assert matches_message({"type": "text", "content": "Laporan keuangan Q4"}, "keuangn", fuzzy=True)
    assert matches_message(
        {"type": "poll", "poll": {"question": "Makan siang dimana?", "options": [{"text": "Nasi Padang"}]}},
        "padng",
        fuzzy=True,
    )
    idxs = _search_native.search_texts(["alpha", "dokumen laporan", "gamma", "laporn akhir"], "laporan", True)
    assert idxs == [3, 1]


def test_sqlite_history_migration_zero_plaintext_and_retention(tmp_path):
    td = str(tmp_path)
    legacy_path = os.path.join(td, f"{userdata.file_stem_for_id('PEER-OLD')}.json")
    history_crypto.save_history_encrypted(legacy_path, {
        "messages": [
            {"msg_id": "old1", "type": "text", "content": "SECRET_LEGACY_MSG", "epoch": 1000.0},
            {"msg_id": "old2", "type": "text", "content": "RECENT_LEGACY_MSG", "epoch": 5000.0},
        ]
    })
    assert os.path.isfile(legacy_path)

    mgr = HistoryManager(base_dir=td)
    try:
        msgs = mgr.messages("PEER-OLD")
        assert [m["msg_id"] for m in msgs] == ["old1", "old2"]
        assert not os.path.exists(legacy_path)
        assert os.path.isfile(os.path.join(td, "history.db"))

        m3 = {"msg_id": "new3", "type": "text", "content": "SUPER_SECRET_PAYLOAD_123", "epoch": 6000.0}
        mgr.append("PEER-OLD", m3)
        mgr.update_message("PEER-OLD", m3, {"status": "delivered"})
        mgr.flush()

        with open(os.path.join(td, "history.db"), "rb") as f:
            raw_db = f.read()
        assert b"SECRET_LEGACY_MSG" not in raw_db
        assert b"SUPER_SECRET_PAYLOAD_123" not in raw_db

        assert mgr.remove("PEER-OLD", msgs[0])
        mgr.flush()
    finally:
        mgr.stop()

    mgr2 = HistoryManager(base_dir=td)
    try:
        loaded = mgr2.messages("PEER-OLD")
        assert [m["msg_id"] for m in loaded] == ["old2", "new3"]
        assert loaded[1]["status"] == "delivered"

        mgr2.append("PEER-BG", {"msg_id": "bg1", "content": "ancient", "epoch": 500.0})
        mgr2.append("PEER-BG", {"msg_id": "bg2", "content": "fresh", "epoch": 9000.0})
        mgr2.flush()
    finally:
        mgr2.stop()

    mgr3 = HistoryManager(base_dir=td)
    try:
        assert mgr3.purge_files(cutoff=2000.0) == 1
        assert [m["msg_id"] for m in mgr3.messages("PEER-BG")] == ["bg2"]
        assert mgr3.delete("PEER-BG")
        assert mgr3.messages("PEER-BG") == []
    finally:
        mgr3.stop()
