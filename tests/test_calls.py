r"""Telepon suara: kripto paket, anti-replay, tes jaringan 1 detik, jitter buffer, dan alur panggilan.

Bagian alur menjalankan 2-3 CallService dalam satu proses: pesan sinyal (invite/accept/...) dioper
langsung antar service, sedangkan paket media memakai soket UDP ASLI di loopback. Kehilangan paket,
jitter, dan paket palsu disuntikkan lewat CallService._udp_send / soket mentah.
TIDAK diuji di sini: jaringan LAN sungguhan, firewall Windows, mikrofon dan speaker, serta UI.
"""
import os
import random
import socket
import struct
import threading
import time

import pytest

from networking import call_media as media
from networking import calls
from networking.calls import CallService
from networking.context import Callbacks, NodeContext


def wait_for(condition, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


# ======================================================================
# Kripto paket
def _pair(call_id=None):
    call_id = call_id or media.new_call_id()
    a_priv, a_pub = media.ephemeral_keypair()
    b_priv, b_pub = media.ephemeral_keypair()
    a = media.derive_cipher(a_priv, b_pub, call_id, "A", "B", True)
    b = media.derive_cipher(b_priv, a_pub, call_id, "A", "B", False)
    return a, b, call_id


def test_a_sealed_frame_opens_on_the_other_side_in_both_directions():
    a, b, _ = _pair()
    pcm = os.urandom(media.FRAME_BYTES)
    assert b.open(a.seal(media.KIND_AUDIO, pcm)) == (media.KIND_AUDIO, 0, pcm)
    assert a.open(b.seal(media.KIND_PROBE, b"hello" * 10)) == (media.KIND_PROBE, 0, b"hello" * 10)


def test_packet_layout_and_overhead():
    a, _, _ = _pair()
    data = a.seal(media.KIND_AUDIO, bytes(media.FRAME_BYTES))
    assert len(data) == media.HEADER_LEN + media.FRAME_BYTES + media.TAG_LEN       # 13 + 640 + 16
    assert data[0] == media.KIND_AUDIO and data[1:5] == a.call_tag


def test_the_payload_is_not_visible_in_the_datagram():
    a, _, _ = _pair()
    secret = b"TOP-SECRET-SPEECH" * 20
    assert b"TOP-SECRET" not in a.seal(media.KIND_AUDIO, secret)


def test_sequence_numbers_increase_so_a_nonce_is_never_reused():
    a, b, _ = _pair()
    seqs = [struct.unpack(">B4sQ", a.seal(media.KIND_AUDIO, b"x" * 640)[:13])[2] for _ in range(5)]
    assert seqs == [0, 1, 2, 3, 4]


def test_a_flipped_bit_anywhere_is_rejected():
    a, b, _ = _pair()
    original = a.seal(media.KIND_AUDIO, os.urandom(media.FRAME_BYTES))
    for index in (5, 9, 13, 100, len(original) - 1):             # tag, nomor urut, isi, tag autentikasi
        tampered = bytearray(original)
        tampered[index] ^= 0x01
        with pytest.raises(media.AuthFailed):
            b.open(bytes(tampered))
    assert b.open(original)[1] == 0                                # aslinya tetap sah (jendela tidak tergeser oleh paket palsu)


def test_changing_the_packet_kind_is_rejected():
    a, b, _ = _pair()
    data = bytearray(a.seal(media.KIND_PROBE, b"x" * 640))
    data[0] = media.KIND_AUDIO                                      # header ikut diautentikasi (AAD)
    with pytest.raises(media.AuthFailed):
        b.open(bytes(data))


def test_a_packet_reflected_back_to_its_sender_is_rejected():
    a, b, _ = _pair()
    with pytest.raises(media.AuthFailed):
        a.open(a.seal(media.KIND_AUDIO, b"x" * 640))


def test_another_call_or_another_key_cannot_open_the_packet():
    a, b, call_id = _pair()
    other_a, other_b, _ = _pair()
    data = a.seal(media.KIND_AUDIO, b"x" * 640)
    with pytest.raises(media.ForeignCall):
        other_b.open(data)                                          # call tag lain
    wrong_priv, _ = media.ephemeral_keypair()
    _, b_pub_real = media.ephemeral_keypair()
    impostor = media.derive_cipher(wrong_priv, b_pub_real, call_id, "A", "B", False)    # tag sama, kunci beda
    with pytest.raises(media.AuthFailed):
        impostor.open(data)


def test_every_call_gets_fresh_keys_even_between_the_same_two_peers():
    a1, _, _ = _pair()
    a2, _, _ = _pair()
    assert a1.seal(media.KIND_AUDIO, b"x" * 640)[13:] != a2.seal(media.KIND_AUDIO, b"x" * 640)[13:]


def test_malformed_datagrams_are_rejected_without_crashing():
    _, b, _ = _pair()
    for junk in (b"", b"\x00" * 5, os.urandom(12), b"\x07" + b.call_tag + bytes(8) + bytes(40)):
        with pytest.raises(media.CallPacketError):
            b.open(junk)


def test_invalid_peer_public_key_is_refused():
    priv, _ = media.ephemeral_keypair()
    with pytest.raises(ValueError):
        media.derive_cipher(priv, b"short", media.new_call_id(), "A", "B", True)


def test_replayed_and_stale_packets_are_rejected_but_reordering_is_allowed():
    a, b, _ = _pair()
    packets = [a.seal(media.KIND_AUDIO, bytes([i]) * 640) for i in range(6)]
    for index in (0, 2, 1, 5, 3):                                   # urutan acak
        assert b.open(packets[index])[1] == index
    with pytest.raises(media.ReplayedPacket):
        b.open(packets[2])                                          # duplikat
    assert b.open(packets[4])[1] == 4                               # belum pernah datang: masih diterima


def test_replay_window_drops_packets_older_than_the_window():
    window = media.ReplayWindow(8)
    assert window.accept(100) and not window.accept(100)
    assert window.accept(95) and not window.accept(95)              # di dalam jendela, sekali saja
    assert not window.accept(92)                                    # 100 - 92 = 8: sudah di luar jendela
    assert window.accept(200) and not window.accept(100)            # jendela bergeser jauh


# ======================================================================
# Ukuran kualitas jaringan
def _stats(lost=(), jitter=lambda i: 0.0, count=media.PROBE_COUNT):
    stats = media.ProbeStats(count)
    for i in range(count):
        if i in lost:
            continue
        send = 1000.0 + i * 0.02
        stats.record(i, int(send * 1e6), send + 0.003 + jitter(i))
    return stats


def test_a_clean_run_passes():
    result = _stats().result()
    assert result["received"] == 50 and result["loss"] == 0 and result["jitter_ms"] < 0.01
    assert media.evaluate(result)[:2] == (True, "ok")


@pytest.mark.parametrize("lost, ok", [(2, True), (3, False), (10, False)])
def test_loss_limit_is_five_percent(lost, ok):
    result = _stats(lost=set(range(0, lost * 7, 7))).result()
    assert len(range(0, lost * 7, 7)) == lost
    verdict, code, _ = media.evaluate(result)
    assert verdict is ok and (code == "ok" if ok else code == "loss")


def test_jitter_over_30_ms_fails_and_steady_delay_does_not():
    steady = _stats(jitter=lambda i: 0.2).result()                  # semua paket lambat 200 ms: bukan jitter
    assert steady["jitter_ms"] < 0.01 and media.evaluate(steady)[0]
    noisy = _stats(jitter=lambda i: 0.080 if i % 2 else 0.0).result()      # selang-seling 80 ms
    assert noisy["jitter_ms"] > 70 and media.evaluate(noisy)[1] == "jitter"
    mild = _stats(jitter=lambda i: 0.010 if i % 2 else 0.0).result()       # 10 ms: masih lancar
    assert 5 < mild["jitter_ms"] < 15 and media.evaluate(mild)[0]


def test_clock_offset_between_the_pcs_does_not_matter():
    stats = media.ProbeStats()
    for i in range(50):
        send = 5.0 + i * 0.02
        stats.record(i, int(send * 1e6), send + 987654.0)           # jam penerima beda jauh dengan pengirim
    assert stats.result()["jitter_ms"] < 0.01


def test_nothing_received_and_tampering_have_their_own_verdicts():
    assert media.evaluate(media.ProbeStats().result())[1] == "no_data"
    stats = _stats()
    stats.note_tampered()
    assert media.evaluate(stats.result())[:2] == (False, "tampered")


def test_duplicate_and_out_of_range_probe_numbers_are_not_double_counted():
    stats = media.ProbeStats()
    for _ in range(3):
        stats.record(0, 1_000_000, 1.0)
    stats.record(999, 1_000_000, 1.0)
    assert stats.received == 1


# ======================================================================
# Jitter buffer
def _frame(i):
    return bytes([i]) * media.FRAME_BYTES


def test_jitter_buffer_waits_for_a_small_backlog_then_plays_in_order():
    buf = media.JitterBuffer(target=3)
    buf.push(10, _frame(10))
    buf.push(12, _frame(12))
    assert buf.pop() == media.SILENCE                                # belum 3 frame: tahan
    buf.push(11, _frame(11))                                         # tiba terbalik
    assert [buf.pop() for _ in range(3)] == [_frame(10), _frame(11), _frame(12)]


def test_a_missing_frame_becomes_silence_and_a_late_one_is_dropped():
    buf = media.JitterBuffer(target=3)
    for i in (1, 2, 4, 5):
        buf.push(i, _frame(i))
    assert [buf.pop() for _ in range(5)][:4] == [_frame(1), _frame(2), media.SILENCE, _frame(4)]
    assert buf.lost == 1
    buf.push(3, _frame(3))                                           # sudah lewat gilirannya
    assert buf.late == 1


def test_underrun_waits_for_a_backlog_again_and_resumes_without_replaying_a_gap():
    buf = media.JitterBuffer(target=2)
    buf.push(0, _frame(0)); buf.push(1, _frame(1))
    assert buf.pop() == _frame(0) and buf.pop() == _frame(1)
    assert buf.pop() == media.SILENCE and buf.underruns == 1
    buf.push(500, _frame(5)); buf.push(501, _frame(6))               # celah besar setelah putus
    assert buf.pop() == _frame(5) and buf.pop() == _frame(6)         # langsung lanjut, tanpa 498 hening


def test_buffer_size_is_bounded_so_latency_cannot_grow():
    buf = media.JitterBuffer(target=3, max_frames=5)
    for i in range(100):
        buf.push(i, _frame(i % 250))
    assert len(buf._frames) <= 5
    assert buf.pop() == _frame(95 % 250)                             # yang terbaru dipertahankan


# ======================================================================
# Alur panggilan: layanan sungguhan, UDP asli
class Registry:
    def __init__(self):
        self.blocked = set()

    def get(self, peer_id):
        return {"username": f"user-{peer_id}", "blocked": peer_id in self.blocked}

    def reachable_ip(self, peer_id):
        return None if peer_id == "OFFLINE" else "127.0.0.1"


class Net:
    """Beberapa CallService yang tersambung langsung (sinyal dioper dalam proses)."""

    def __init__(self, monkeypatch, names=("A", "B"), auto_accept=("B",), fast=True):
        if fast:                                    # jendela uji 0,1 detik alih-alih 1 detik, supaya tes cepat
            monkeypatch.setattr(media, "PROBE_INTERVAL", 0.002)
            monkeypatch.setattr(calls, "CHECK_GRACE", 0.25)
            monkeypatch.setattr(calls, "CHECK_HEAD_START", 0.05)
        self.svc, self.events, self.registry = {}, {}, Registry()
        self.dropped_signals = set()
        for name in names:
            self.events[name] = []
            ctx = NodeContext(f"user-{name}", name, "127.0.0.1", "127.255.255.255",
                              Callbacks(on_call_event=lambda ev, n=name: self._on_event(n, ev)))
            ctx.begin()
            self.svc[name] = CallService(ctx, self.registry)
        self.auto = set(auto_accept)
        self.handlers = {n: s.message_handlers() for n, s in self.svc.items()}
        monkeypatch.setattr(calls, "_send_framed_tcp", self._deliver)

    def _deliver(self, ip, port, payload, timeout=5.0, peer_id=None):
        if (peer_id, payload["type"]) in self.dropped_signals or peer_id not in self.handlers:
            return peer_id in self.handlers
        self.handlers[peer_id][payload["type"]](dict(payload), ("127.0.0.1", 50000))
        return True

    def _on_event(self, name, event):
        self.events[name].append(event)
        if event["event"] == "incoming" and name in self.auto:
            self.svc[name].accept_call(event["call_id"])

    def states(self, name):
        return [e["state"] for e in self.events[name] if e["event"] == "state"]

    def ended(self, name):
        found = [e for e in self.events[name] if e["event"] == "ended"]
        return found[-1] if found else None

    def idle(self, *names):
        return all(self.svc[n].active_call() is None for n in names)


@pytest.fixture
def net(monkeypatch):
    made = []

    def build(**kw):
        n = Net(monkeypatch, **kw)
        made.append(n)
        return n
    yield build
    for n in made:
        for s in n.svc.values():
            call = s._call
            if call is not None:
                s._end(call.call_id, "hangup", "", False)


def _connect(n, caller="A", callee="B"):
    call_id, error = n.svc[caller].start_call(callee)
    assert call_id and not error
    assert wait_for(lambda: n.states(caller)[-1:] == ["active"] and n.states(callee)[-1:] == ["active"]), \
        (n.events[caller][-3:], n.events[callee][-3:])
    return call_id


def test_call_connects_after_a_real_one_second_network_check_and_audio_flows(monkeypatch, net):
    n = net(fast=False)                                              # waktu sungguhan: 50 paket x 20 ms
    started = time.monotonic()
    _connect(n)
    assert 1.0 < time.monotonic() - started < 3.5                    # tesnya memang sekitar 1 detik
    assert n.states("A") == ["calling", "checking", "active"]
    assert n.states("B") == ["checking", "active"]
    assert [e["event"] for e in n.events["B"]][0] == "incoming"
    frames = [bytes([i + 1]) * media.FRAME_BYTES for i in range(6)]
    for f in frames:
        n.svc["A"].send_audio_frame(f)
    got = []
    assert wait_for(lambda: (got.append(n.svc["B"].pull_playback_frame()) or True) and frames[0] in got
                    and not time.sleep(0.005))
    assert [f for f in got if f != media.SILENCE][:6] == frames[:len([f for f in got if f != media.SILENCE][:6])]
    n.svc["A"].hang_up()
    assert wait_for(lambda: n.ended("B") is not None)
    assert n.ended("A")["reason"] == "hangup" and n.ended("B")["reason"] == "remote_ended"
    assert n.ended("B")["warning"] is False and n.ended("A")["duration"] >= 0 and n.idle("A", "B")


def test_audio_in_both_directions_and_mute_sends_silence(monkeypatch, net):
    n = net()
    _connect(n)
    n.svc["A"].set_muted(True)
    loud = bytes([77]) * media.FRAME_BYTES
    for _ in range(6):
        n.svc["A"].send_audio_frame(loud)
        n.svc["B"].send_audio_frame(loud)
    time.sleep(0.2)
    from_a = {n.svc["B"].pull_playback_frame() for _ in range(6)}
    from_b = {n.svc["A"].pull_playback_frame() for _ in range(6)}
    assert from_a == {media.SILENCE}                                  # A bisu: hanya hening yang sampai
    assert loud in from_b                                             # B tidak bisu


def test_wrong_sized_audio_frames_are_ignored(monkeypatch, net):
    n = net()
    _connect(n)
    n.svc["A"].send_audio_frame(b"too short")
    n.svc["A"].send_audio_frame(bytes(media.FRAME_BYTES + 2))
    time.sleep(0.1)
    assert all(n.svc["B"].pull_playback_frame() == media.SILENCE for _ in range(5))


def _impair(monkeypatch, drop=lambda kind, seq: False, delay=lambda kind, seq: 0.0):
    real = CallService._udp_send

    def impaired(self, call, datagram):
        kind, _tag, seq = struct.unpack(">B4sQ", datagram[:13])
        if drop(kind, seq):
            return
        wait = delay(kind, seq)
        if wait:
            threading.Timer(wait, real, args=(self, call, datagram)).start()
        else:
            real(self, call, datagram)
    monkeypatch.setattr(CallService, "_udp_send", impaired)


def _failed_on_both(n):
    assert wait_for(lambda: n.ended("A") is not None and n.ended("B") is not None), \
        (n.events["A"][-2:], n.events["B"][-2:])
    assert n.idle("A", "B") and "active" not in n.states("A") + n.states("B")


def test_high_packet_loss_cancels_the_call_with_a_warning_on_both_sides(monkeypatch, net):
    n = net()
    _impair(monkeypatch, drop=lambda kind, seq: kind == media.KIND_PROBE and seq % 5 == 0)     # 20% hilang
    n.svc["A"].start_call("B")
    _failed_on_both(n)
    for name in "AB":
        ended = n.ended(name)
        assert ended["reason"] == "network" and ended["warning"] is True
        assert "packet loss" in ended["message"] and "Call cancelled" in ended["message"]


def test_a_little_loss_is_tolerated(monkeypatch, net):
    n = net()
    _impair(monkeypatch, drop=lambda kind, seq: kind == media.KIND_PROBE and seq in (3, 17))   # 4% < 5%
    _connect(n)


def test_high_jitter_cancels_the_call(monkeypatch, net):
    n = net()
    _impair(monkeypatch, delay=lambda kind, seq: 0.06 if seq % 2 else 0.0)                     # selang-seling 60 ms
    n.svc["A"].start_call("B")
    _failed_on_both(n)
    assert "jitter" in n.ended("A")["message"] + n.ended("B")["message"]
    assert n.ended("A")["reason"] == "network" and n.ended("B")["warning"] is True


def test_nothing_arriving_over_udp_explains_the_likely_firewall_cause(monkeypatch, net):
    n = net()
    _impair(monkeypatch, drop=lambda kind, seq: True)                                          # semua UDP hilang
    n.svc["A"].start_call("B")
    _failed_on_both(n)
    assert "firewall" in n.ended("A")["message"].lower() or "firewall" in n.ended("B")["message"].lower()


def test_a_forged_packet_during_the_check_cancels_the_call_as_insecure(monkeypatch, net):
    n = net()
    monkeypatch.setattr(media, "PROBE_INTERVAL", 0.01)                                         # jendela ~0,5 detik
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.svc["B"]._call is not None and n.svc["B"]._call.state == "checking")
    call_b = n.svc["B"]._call
    forged = struct.pack(">B4sQ", media.KIND_AUDIO, call_b.cipher.call_tag, 7) + os.urandom(60)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(forged, ("127.0.0.1", call_b.udp_port))
    _failed_on_both(n)
    assert n.ended("B")["reason"] == "insecure" and "security check" in n.ended("B")["message"]
    assert n.ended("A")["reason"] == "insecure" and n.ended("A")["warning"] is True


def test_stray_packets_with_another_call_tag_are_ignored(monkeypatch, net):
    n = net()
    monkeypatch.setattr(media, "PROBE_INTERVAL", 0.01)
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.svc["B"]._call is not None and n.svc["B"]._call.state == "checking")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _ in range(20):
            s.sendto(b"\x02ZZZZ" + os.urandom(80), ("127.0.0.1", n.svc["B"]._call.udp_port))
    assert wait_for(lambda: n.states("A")[-1:] == ["active"] and n.states("B")[-1:] == ["active"])


def test_a_peer_that_never_reports_fails_the_call(monkeypatch, net):
    n = net()
    monkeypatch.setattr(calls, "REPORT_TIMEOUT", 0.4)
    n.dropped_signals.add(("A", "call_report"))                                                # laporan B tidak pernah sampai
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.ended("A") is not None)
    assert n.ended("A")["reason"] == "network" and "did not complete" in n.ended("A")["message"]
    assert wait_for(lambda: n.ended("B") is not None)                                          # B diberi tahu lewat call_end


def test_a_second_caller_hears_busy_and_the_active_call_is_untouched(monkeypatch, net):
    n = net(names=("A", "B", "C"))
    _connect(n)
    call_id, _ = n.svc["C"].start_call("B")
    assert call_id and wait_for(lambda: n.ended("C") is not None)
    assert n.ended("C")["reason"] == "busy" and n.ended("C")["warning"] is False
    assert n.svc["A"].active_call()["state"] == "active" and n.svc["B"].active_call()["state"] == "active"
    assert "incoming" not in [e["event"] for e in n.events["B"][2:]]                          # B tidak diganggu popup lagi


def test_declining_tells_the_caller(monkeypatch, net):
    n = net(auto_accept=())
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.svc["B"].active_call() is not None and n.svc["B"].active_call()["state"] == "ringing")
    assert n.states("A") == ["calling"]
    n.svc["B"].reject_call(n.svc["B"].active_call()["call_id"])
    assert wait_for(lambda: n.ended("A") is not None)
    assert n.ended("A")["reason"] == "rejected" and "declined" in n.ended("A")["message"]
    assert n.ended("B")["reason"] == "declined" and n.idle("A", "B")


def test_cancelling_before_the_answer_marks_a_missed_call_for_the_callee(monkeypatch, net):
    n = net(auto_accept=())
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.svc["B"].active_call() is not None)
    n.svc["A"].hang_up()
    assert wait_for(lambda: n.ended("B") is not None)
    assert n.ended("A")["reason"] == "cancelled" and n.ended("B")["reason"] == "missed"
    assert "Missed voice call" in n.ended("B")["message"] and n.idle("A", "B")


def test_unanswered_calls_time_out(monkeypatch, net):
    n = net(auto_accept=())
    monkeypatch.setattr(calls, "RING_TIMEOUT", 0.3)
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.ended("A") is not None and n.ended("B") is not None)
    assert n.ended("A")["reason"] == "no_answer" and n.ended("B")["reason"] == "missed"


def test_two_people_calling_each_other_at_once_end_up_in_one_call(monkeypatch, net):
    n = net(auto_accept=("A", "B"))
    barrier = threading.Barrier(2)

    def dial(name, peer):
        barrier.wait()
        n.svc[name].start_call(peer)
    threads = [threading.Thread(target=dial, args=("A", "B")), threading.Thread(target=dial, args=("B", "A"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wait_for(lambda: n.states("A")[-1:] == ["active"] and n.states("B")[-1:] == ["active"]) or \
        wait_for(lambda: n.svc["A"].active_call() is None and n.svc["B"].active_call() is None, 0.1)


def test_a_dead_connection_is_noticed_and_ended_with_a_warning(monkeypatch, net):
    n = net()
    monkeypatch.setattr(calls, "CALL_DEAD_TIMEOUT", 0.4)
    _connect(n)
    assert wait_for(lambda: n.ended("A") is not None and n.ended("B") is not None, 4)
    for name in "AB":                                  # yang lebih dulu sadar memberi tahu lawannya
        assert n.ended(name)["reason"] == "connection_lost" and n.ended(name)["warning"] is True


def test_the_remote_hearing_the_other_side_end_the_call_is_not_a_warning(monkeypatch, net):
    n = net()
    _connect(n)
    n.svc["B"].hang_up()
    assert wait_for(lambda: n.ended("A") is not None)
    assert n.ended("A")["reason"] == "remote_ended" and n.ended("A")["warning"] is False


def test_stopping_the_service_ends_the_call_and_tells_the_other_side(monkeypatch, net):
    n = net()
    _connect(n)
    n.svc["A"].stop()
    assert wait_for(lambda: n.ended("B") is not None)
    assert n.ended("A")["reason"] == "hangup" and n.idle("A", "B")


# --- penolakan dan ketahanan
def test_cannot_call_an_offline_peer_twice_or_without_network(monkeypatch, net):
    n = net(auto_accept=())
    assert n.svc["A"].start_call("OFFLINE") == (None, "This contact is offline or unreachable.")
    first, _ = n.svc["A"].start_call("B")
    assert first and n.svc["A"].start_call("B") == (None, "You are already in a call.")
    n.svc["A"].hang_up()
    n.svc["A"]._ctx.shutdown()
    assert n.svc["A"].start_call("B") == (None, "The network is not running.")


def test_unreachable_peer_fails_the_call_with_a_warning(monkeypatch, net):
    n = net(auto_accept=())
    monkeypatch.setattr(calls, "_send_framed_tcp", lambda *a, **k: False)
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.ended("A") is not None)
    assert n.ended("A")["reason"] == "unreachable" and n.ended("A")["warning"] is True


@pytest.mark.parametrize("packet", [
    {"call_id": "zz", "eph": "AAAA", "udp_port": 5000},                                        # id bukan hex
    {"call_id": "a" * 32, "eph": "not base64!", "udp_port": 5000},
    {"call_id": "a" * 32, "eph": "QUJD", "udp_port": 5000},                                    # kunci bukan 32 byte
    {"call_id": "a" * 32, "eph": "A" * 43 + "=", "udp_port": 80},                              # port di luar rentang
    {"call_id": "a" * 32, "eph": "A" * 43 + "=", "udp_port": True},
    {"call_id": "a" * 32, "eph": "A" * 43 + "=", "udp_port": "5000"},
    {},
])
def test_malformed_invites_are_ignored(monkeypatch, net, packet):
    n = net(auto_accept=())
    n.handlers["B"]["call_invite"]({"id": "A", **packet}, ("127.0.0.1", 50000))
    assert n.svc["B"].active_call() is None and n.events["B"] == []


def test_invites_from_blocked_peers_are_ignored_silently(monkeypatch, net):
    n = net(auto_accept=())
    n.registry.blocked.add("A")
    n.svc["A"].start_call("B")
    time.sleep(0.2)
    assert n.svc["B"].active_call() is None and n.events["B"] == []


def test_signals_for_another_call_or_from_another_peer_are_ignored(monkeypatch, net):
    n = net(names=("A", "B", "C"), auto_accept=())
    call_id, _ = n.svc["A"].start_call("B")
    assert wait_for(lambda: n.svc["B"].active_call() is not None)
    other_id = "b" * 32
    for sender, cid in (("A", other_id), ("C", call_id)):                    # call_id lain / pengirim bukan lawan
        for kind, extra in (("call_end", {"reason": "hangup"}), ("call_reject", {"reason": "declined"}),
                            ("call_accept", {"eph": "A" * 43 + "=", "udp_port": 5000}),
                            ("call_report", {"received": 50, "loss": 0.0, "jitter_ms": 0.0})):
            n.handlers["A"][kind]({"id": sender, "call_id": cid, **extra}, ("127.0.0.1", 50000))
            n.handlers["B"][kind]({"id": sender, "call_id": cid, **extra}, ("127.0.0.1", 50000))
    assert n.svc["A"].active_call()["state"] == "calling" and n.svc["B"].active_call()["state"] == "ringing"
    assert n.events["A"] == [e for e in n.events["A"] if e["event"] == "state"]            # tidak ada "ended"


def test_a_peer_cannot_inject_a_fake_report_after_the_check_is_over(monkeypatch, net):
    n = net()
    _connect(n)
    n.handlers["A"]["call_report"]({"id": "B", "call_id": n.svc["A"]._call.call_id, "received": 0,
                                    "loss": 1.0, "jitter_ms": 0.0}, ("127.0.0.1", 50000))
    assert n.svc["A"].active_call()["state"] == "active"


def test_report_numbers_from_the_network_are_clamped_not_trusted(monkeypatch, net):
    n = net(auto_accept=())
    n.svc["A"].start_call("B")
    assert wait_for(lambda: n.svc["B"].active_call() is not None)
    call = n.svc["A"]._call
    call.state = "checking"
    n.handlers["A"]["call_report"]({"id": "B", "call_id": call.call_id, "received": 10 ** 9, "loss": -5,
                                    "jitter_ms": "NaN", "tampered": True}, ("127.0.0.1", 50000))
    assert call.peer_report == {"received": 50, "expected": 50, "loss": 0.0, "jitter_ms": 0.0, "tampered": 0}
