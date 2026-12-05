"""Kriptografi pasangan peer (networking/cipher.py): pesan, replay, pengikatan identitas, aliran file.

Dua pihak disimulasikan dalam satu proses lewat Party.active() (lihat helpers.py)."""
import base64
import os
import time

import pytest

from helpers import FakeRegistry, Party
from networking import cipher
from networking.cipher import (NoMatchingKeyError, SecureChannel, SecureChannelError,
                               StaleMessageError)

A_IP, B_IP = "10.0.0.1", "10.0.0.2"


def _seal(a, ch_a, data=b"halo", peer="B-id", ip=B_IP):
    with a.active():
        return ch_a.seal_for_peer(peer, ip, data)


def _open(b, ch_b, blob, ip=A_IP):
    with b.active():
        return ch_b.open_from_ip(ip, blob)


# ---------------------------------------------------------------- pesan
def test_roundtrip_returns_sender_id_and_plaintext(pair):
    a, b, cha, chb = pair
    blob = _seal(a, cha, b'{"type":"message","text":"halo"}')
    assert _open(b, chb, blob) == ("A-id", b'{"type":"message","text":"halo"}')


def test_roundtrip_both_directions(pair):
    a, b, cha, chb = pair
    with b.active():
        back = chb.seal_for_peer("A-id", A_IP, b"balasan")
    with a.active():
        assert cha.open_from_ip(B_IP, back) == ("B-id", b"balasan")


def test_ciphertext_does_not_contain_plaintext_and_nonce_is_fresh(pair):
    a, _b, cha, _chb = pair
    secret = b"RAHASIA-RAHASIA-RAHASIA"
    first, second = _seal(a, cha, secret), _seal(a, cha, secret)
    assert secret not in first and first != second
    assert first[:cipher.NONCE_LEN] != second[:cipher.NONCE_LEN]


def test_large_payload_roundtrip(pair):
    a, b, cha, chb = pair
    data = os.urandom(1024 * 1024)
    assert _open(b, chb, _seal(a, cha, data))[1] == data


def test_same_packet_twice_is_rejected_as_replay(pair):
    a, b, cha, chb = pair
    blob = _seal(a, cha)
    _open(b, chb, blob)
    with pytest.raises(SecureChannelError, match="replay") as exc:
        _open(b, chb, blob)
    assert not isinstance(exc.value, NoMatchingKeyError)


@pytest.mark.parametrize("where", ["nonce", "ciphertext", "tag"])
def test_any_flipped_byte_fails_authentication(pair, where):
    a, b, cha, chb = pair
    blob = bytearray(_seal(a, cha, b"isi pesan yang cukup panjang"))
    index = {"nonce": 0, "ciphertext": cipher.NONCE_LEN + 2, "tag": len(blob) - 1}[where]
    blob[index] ^= 0x01
    with pytest.raises(NoMatchingKeyError):
        _open(b, chb, bytes(blob))


def test_truncated_and_tiny_packets_are_rejected(pair):
    a, b, cha, chb = pair
    blob = _seal(a, cha)
    with pytest.raises(SecureChannelError):
        _open(b, chb, blob[:cipher.MIN_SEALED_LEN - 1])
    with pytest.raises(SecureChannelError):
        _open(b, chb, b"")
    with pytest.raises(NoMatchingKeyError):
        _open(b, chb, blob[:-1])


def test_third_party_cannot_open_a_packet_meant_for_b(pair):
    a, _b, cha, _chb = pair
    c = Party("C-id")
    reg_c = FakeRegistry()
    reg_c.add(a, A_IP)
    ch_c = SecureChannel("C-id", reg_c)
    blob = _seal(a, cha)
    with c.active(), pytest.raises(NoMatchingKeyError):
        ch_c.open_from_ip(A_IP, blob)


def test_attacker_spoofing_a_ip_cannot_pass_as_a(pair):
    a, b, _cha, chb = pair
    mallory = Party("M-id")
    reg_m = FakeRegistry()
    reg_m.add(b, B_IP)
    ch_m = SecureChannel("M-id", reg_m)
    with mallory.active():
        forged = ch_m.seal_for_peer("B-id", B_IP, b"aku A, percayalah")
    with b.active(), pytest.raises(NoMatchingKeyError):
        chb.open_from_ip(A_IP, forged)              # IP A dipalsukan, tapi kuncinya bukan milik A


def test_attacker_claiming_a_id_with_own_key_is_rejected(pair):
    a, b, _cha, chb = pair
    mallory = Party(a.id)                           # id sama dengan A, kunci berbeda
    reg_m = FakeRegistry()
    reg_m.add(b, B_IP)
    ch_m = SecureChannel(a.id, reg_m)
    with mallory.active():
        forged = ch_m.seal_for_peer("B-id", B_IP, b"x")
    with b.active(), pytest.raises(NoMatchingKeyError):
        chb.open_from_ip(A_IP, forged)


def test_reflection_attack_is_rejected(pair):
    """Paket A->B yang dipantulkan kembali ke A tidak boleh terbuka (AAD memuat arah)."""
    a, _b, cha, _chb = pair
    blob = _seal(a, cha)
    with a.active(), pytest.raises(NoMatchingKeyError):
        cha.open_from_ip(B_IP, blob)


def test_unknown_ip_has_no_key(pair):
    a, b, _cha, chb = pair
    blob = _seal(a, _cha)
    with b.active(), pytest.raises(NoMatchingKeyError):
        chb.open_from_ip("10.9.9.9", blob)


def test_seal_for_ip_without_known_peer_fails(pair):
    a, _b, cha, _chb = pair
    with a.active(), pytest.raises(NoMatchingKeyError):
        cha.seal_for_ip("10.9.9.9", b"x")


def test_seal_for_peer_refuses_when_ip_now_belongs_to_another_peer(make_party):
    """DHCP memberi IP B ke orang lain: pesan untuk B tidak boleh dienkripsi ke kunci orang itu."""
    a, b, c = make_party("A-id"), make_party("B-id"), make_party("C-id")
    reg = FakeRegistry()
    reg.add(c, B_IP)                                # sekarang C yang ada di IP itu
    ch = SecureChannel(a.id, reg)
    with a.active(), pytest.raises(SecureChannelError, match="no longer"):
        ch.seal_for_peer(b.id, B_IP, b"untuk B")


def test_seal_for_ip_picks_online_peer_first(make_party):
    a, old, new = make_party("A-id"), make_party("OLD"), make_party("NEW")
    reg = FakeRegistry()
    reg.add(old, B_IP, online=False)
    reg.add(new, B_IP, online=True)
    ch = SecureChannel(a.id, reg)
    with a.active():
        blob = ch.seal_for_ip(B_IP, b"x")
    reg_new = FakeRegistry()
    reg_new.add(a, A_IP)
    with new.active():
        assert SecureChannel(new.id, reg_new).open_from_ip(A_IP, blob)[0] == "A-id"


def test_old_timestamp_is_rejected_as_stale(pair, monkeypatch):
    a, b, cha, chb = pair
    real = time.time()
    with monkeypatch.context() as m:
        m.setattr(cipher.time, "time", lambda: real - (cipher.REPLAY_WINDOW + 30))
        blob = _seal(a, cha)
    with pytest.raises(StaleMessageError) as exc:
        _open(b, chb, blob)
    assert exc.value.peer_id == "A-id" and exc.value.skew > cipher.REPLAY_WINDOW


def test_future_timestamp_is_rejected_too(pair, monkeypatch):
    a, b, cha, chb = pair
    real = time.time()
    with monkeypatch.context() as m:
        m.setattr(cipher.time, "time", lambda: real + cipher.REPLAY_WINDOW + 60)
        blob = _seal(a, cha)
    with pytest.raises(StaleMessageError) as exc:
        _open(b, chb, blob)
    assert exc.value.skew < -cipher.REPLAY_WINDOW


def test_timestamp_inside_window_is_accepted(pair, monkeypatch):
    a, b, cha, chb = pair
    real = time.time()
    with monkeypatch.context() as m:
        m.setattr(cipher.time, "time", lambda: real - (cipher.REPLAY_WINDOW - 30))
        blob = _seal(a, cha)
    assert _open(b, chb, blob)[0] == "A-id"


def test_stale_packet_is_not_burned_into_replay_cache(pair, monkeypatch):
    a, b, cha, chb = pair
    real = time.time()
    with monkeypatch.context() as m:
        m.setattr(cipher.time, "time", lambda: real - 1000)
        blob = _seal(a, cha)
    for _ in range(2):                              # ditolak sebagai stale, bukan sebagai replay
        with pytest.raises(StaleMessageError):
            _open(b, chb, blob)


def test_open_from_any_finds_sender_at_unknown_ip(pair):
    """Roaming: IP pengirim berubah, tapi kuncinya tetap membuktikan siapa dia."""
    a, b, cha, chb = pair
    blob = _seal(a, cha)
    with b.active():
        assert chb.open_from_any(blob) == ("A-id", b"halo")


def test_open_from_any_with_no_match_fails(pair):
    a, b, cha, _chb = pair
    stranger_reg = FakeRegistry()
    stranger_reg.add(Party("X-id"), A_IP)
    blob = _seal(a, cha)
    with b.active(), pytest.raises(NoMatchingKeyError):
        SecureChannel("B-id", stranger_reg).open_from_any(blob)


# ---------------------------------------------------------------- cache anti-replay
def test_replay_cache_forgets_by_age_not_count(pair):
    _a, _b, _cha, chb = pair
    assert chb._remember_nonce(("A-id", b"n1")) is True
    assert chb._remember_nonce(("A-id", b"n1")) is False
    chb._seen[("A-id", b"n1")] = time.monotonic() - cipher.REPLAY_RETENTION - 1     # sudah kedaluwarsa
    assert chb._remember_nonce(("A-id", b"n2")) is True                              # memicu pembersihan
    assert ("A-id", b"n1") not in chb._seen


def test_replay_cache_is_bounded(pair, monkeypatch):
    _a, _b, _cha, chb = pair
    monkeypatch.setattr(cipher, "REPLAY_CACHE_MAX", 5)
    for i in range(50):
        chb._remember_nonce(("A-id", bytes([i])))
    assert len(chb._seen) <= 6


def test_recent_nonces_survive_a_flood_of_other_packets(pair):
    """Regresi: paket kontrol yang ramai tidak boleh mengusir nonce pesan sebelum waktunya."""
    _a, _b, _cha, chb = pair
    chb._remember_nonce(("A-id", b"important"))
    for i in range(2000):
        chb._remember_nonce(("A-id", i.to_bytes(4, "big")))
    assert chb._remember_nonce(("A-id", b"important")) is False


# ---------------------------------------------------------------- aliran file
def _file_pair(pair):
    a, b, cha, chb = pair
    with a.active():
        sealer = cha.file_sealer_for_peer("B-id", B_IP)
    with b.active():
        (sender, opener), = chb.file_openers_for_ip(A_IP, sealer.prefix)
    assert sender == "A-id"
    return sealer, opener


def test_file_stream_roundtrip_many_frames(pair):
    sealer, opener = _file_pair(pair)
    chunks = [os.urandom(n) for n in (0, 1, 100, 65536, 7)]
    for chunk in chunks:
        frame = sealer.seal(chunk)
        assert int.from_bytes(frame[:4], "big") == len(frame) - 4 == len(chunk) + cipher.TAG_LEN
        assert opener.open(frame[4:]) == chunk


def test_file_stream_dropped_frame_breaks_the_stream(pair):
    sealer, opener = _file_pair(pair)
    first, second = sealer.seal(b"satu"), sealer.seal(b"dua")
    with pytest.raises(SecureChannelError):
        opener.open(second[4:])                     # frame pertama hilang
    assert opener.open(first[4:]) == b"satu"        # seq tidak maju saat gagal, jadi aliran tetap utuh


def test_file_stream_replayed_frame_is_rejected(pair):
    sealer, opener = _file_pair(pair)
    frame = sealer.seal(b"data")
    opener.open(frame[4:])
    with pytest.raises(SecureChannelError):
        opener.open(frame[4:])


def test_file_stream_reordered_frames_are_rejected(pair):
    sealer, opener = _file_pair(pair)
    f0, f1 = sealer.seal(b"0"), sealer.seal(b"1")
    with pytest.raises(SecureChannelError):
        opener.open(f1[4:])
    assert opener.open(f0[4:]) == b"0" and opener.open(f1[4:]) == b"1"


def test_file_stream_tampered_frame_is_rejected(pair):
    sealer, opener = _file_pair(pair)
    frame = bytearray(sealer.seal(b"isi file"))
    frame[6] ^= 0xFF
    with pytest.raises(SecureChannelError):
        opener.open(bytes(frame[4:]))


def test_streams_use_independent_keys(pair):
    a, _b, cha, _chb = pair
    with a.active():
        s1, s2 = cha.file_sealer_for_peer("B-id", B_IP), cha.file_sealer_for_peer("B-id", B_IP)
    assert s1.prefix != s2.prefix and len(s1.prefix) == cipher.STREAM_SALT_LEN
    assert s1.seal(b"sama")[4:] != s2.seal(b"sama")[4:]


def test_stream_opened_with_wrong_salt_or_direction_fails(pair):
    a, b, cha, chb = pair
    with a.active():
        sealer = cha.file_sealer_for_peer("B-id", B_IP)
    frame = sealer.seal(b"data")[4:]
    with b.active():
        (_pid, wrong_salt), = chb.file_openers_for_ip(A_IP, os.urandom(cipher.STREAM_SALT_LEN))
        (_pid, right), = chb.file_openers_for_ip(A_IP, sealer.prefix)
        keys = chb._keys_for("A-id", a.xpk)
    with pytest.raises(SecureChannelError):
        wrong_salt.open(frame)
    reversed_dir = cipher.FileOpener(keys.file_key, sealer.prefix, "B-id", "A-id")   # arah terbalik
    with pytest.raises(SecureChannelError):
        reversed_dir.open(frame)
    assert right.open(frame) == b"data"


def test_file_openers_reject_bad_salt_length(pair):
    _a, b, _cha, chb = pair
    with b.active(), pytest.raises(SecureChannelError):
        chb.file_openers_for_ip(A_IP, b"short")


def test_file_sealer_refuses_wrong_peer_at_ip(make_party):
    a, b, c = make_party("A-id"), make_party("B-id"), make_party("C-id")
    reg = FakeRegistry()
    reg.add(c, B_IP)
    ch = SecureChannel(a.id, reg)
    with a.active(), pytest.raises(SecureChannelError):
        ch.file_sealer_for_peer(b.id, B_IP)


# ---------------------------------------------------------------- decode_key32 + identitas
def _canonical_key():
    return base64.b64encode(os.urandom(32)).decode()


def test_decode_key32_accepts_only_canonical_32_byte_keys():
    key = _canonical_key()
    assert cipher.decode_key32(key) == base64.b64decode(key)
    for bad in (None, 5, b"x" * 44, "", "short", key + "=", key[:-1], "!" * 44):
        assert cipher.decode_key32(bad) is None


def test_decode_key32_rejects_noncanonical_encoding():
    raw = os.urandom(32)
    canonical = base64.b64encode(raw).decode()
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/":
        variant = canonical[:42] + ch + "="
        if variant != canonical and base64.b64decode(variant, validate=True) == raw:
            assert cipher.decode_key32(variant) is None


def test_invalid_peer_xpk_raises_secure_channel_error(make_party):
    a = make_party("A-id")
    reg = FakeRegistry()
    reg._peers["B-id"] = {"ip": B_IP, "xpk": "bukan-kunci", "online": True, "order": 0}
    with a.active(), pytest.raises(SecureChannelError):
        SecureChannel(a.id, reg).seal_for_peer("B-id", B_IP, b"x")


def test_low_order_x25519_point_is_rejected(make_party):
    """Kunci publik 'nol' menghasilkan rahasia bersama konstan; cryptography menolaknya."""
    a = make_party("A-id")
    reg = FakeRegistry()
    reg._peers["B-id"] = {"ip": B_IP, "xpk": base64.b64encode(b"\x00" * 32).decode(),
                          "online": True, "order": 0}
    with a.active(), pytest.raises(SecureChannelError):
        SecureChannel(a.id, reg).seal_for_peer("B-id", B_IP, b"x")


def test_key_change_of_same_peer_replaces_cached_key(make_party):
    a, old, new = make_party("A-id"), make_party("B-id"), make_party("B-id")
    reg = FakeRegistry()
    reg.add(old, B_IP)
    ch = SecureChannel(a.id, reg)
    with a.active():
        ch.seal_for_peer("B-id", B_IP, b"x")
        assert len(ch._cache) == 1
        reg.add(new, B_IP)                          # id sama, kunci baru
        ch.seal_for_peer("B-id", B_IP, b"y")
    assert len(ch._cache) == 1 and list(ch._cache)[0] == ("B-id", new.xpk)
