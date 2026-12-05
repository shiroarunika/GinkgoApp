"""Fungsi bersama (networking/shared.py): helper IP, tanda tangan discovery, sidik jari, token undangan,
pembacaan socket, dan pengiriman terenkripsi lewat TCP loopback."""
import base64
import json
import socket
import threading

import pytest

from helpers import FakeRegistry
from networking import shared
from networking.cipher import SecureChannel


# ---------------------------------------------------------------- IP
@pytest.mark.parametrize("ip, ok", [
    ("192.168.1.5", True), ("10.0.0.1", True), ("172.16.0.9", True), ("100.64.0.1", True),
    ("", False), (None, False), ("0.0.0.0", False), ("127.0.0.1", False), ("127.5.5.5", False),
])
def test_is_usable_ip(ip, ok):
    assert shared.is_usable_ip(ip) is ok


@pytest.mark.parametrize("peer, local, mask, expected", [
    ("192.168.1.20", "192.168.1.5", "255.255.255.0", True),
    ("192.168.2.20", "192.168.1.5", "255.255.255.0", False),
    ("192.168.0.20", "192.168.1.5", "255.255.254.0", True),     # /23 mencakup 192.168.0.x dan 192.168.1.x
    ("192.168.2.20", "192.168.1.5", "255.255.254.0", False),    # ...tetapi tidak 192.168.2.x
    ("100.64.1.1", "100.64.1.5", "255.255.255.0", False),       # CGNAT bukan LAN walau sesubnet
    ("192.168.1.20", "192.168.1.5", "", False),                 # netmask tidak diketahui
    ("bukan-ip", "192.168.1.5", "255.255.255.0", False),
    ("fe80::1", "192.168.1.5", "255.255.255.0", False),         # IPv6 ditolak
    (None, "192.168.1.5", "255.255.255.0", False),
])
def test_is_lan_ip(peer, local, mask, expected):
    assert shared.is_lan_ip(peer, local, mask) is expected


@pytest.mark.parametrize("peer, local, mask, expected", [
    ("100.64.0.9", "192.168.1.5", "255.255.255.0", True),       # CGNAT (Tailscale dkk)
    ("100.127.255.254", "192.168.1.5", "255.255.255.0", True),
    ("100.128.0.1", "100.128.0.5", "255.255.255.0", False),     # tepat di luar 100.64.0.0/10 dan sesubnet
    ("100.128.0.1", "192.168.1.5", "255.255.255.0", True),      # di luar CGNAT, tapi di luar subnet lokal
    ("10.8.0.2", "192.168.1.5", "255.255.255.0", True),         # di luar subnet lokal
    ("192.168.1.77", "192.168.1.5", "255.255.255.0", False),
    ("10.8.0.2", "192.168.1.5", "", False),                     # netmask rusak: peer LAN tidak dituduh VPN
    ("10.8.0.2", "192.168.1.5", "bukan-mask", False),
    ("127.0.0.1", "192.168.1.5", "255.255.255.0", False),
    ("169.254.1.1", "192.168.1.5", "255.255.255.0", False),     # link-local
    ("0.0.0.0", "192.168.1.5", "255.255.255.0", False),
    ("", "192.168.1.5", "255.255.255.0", False),
    ("fe80::1", "192.168.1.5", "255.255.255.0", False),
])
def test_is_vpn_ip(peer, local, mask, expected):
    assert shared.is_vpn_ip(peer, local, mask) is expected


def test_get_broadcast_addr():
    assert shared.get_broadcast_addr("192.168.1.10", "255.255.255.0") == "192.168.1.255"
    assert shared.get_broadcast_addr("192.168.5.10", "255.255.252.0") == "192.168.7.255"


# ---------------------------------------------------------------- tanda tangan discovery
def _fields(party, **over):
    f = {"type": "hello", "id": party.id, "name": "Aïsha", "ip": "10.0.0.1", "ts": 1700000000,
         "xpk": party.xpk, "pk": party.pk}
    f.update(over)
    return f


def test_canonical_form_is_order_independent_ascii_and_domain_separated():
    one = shared.canonical_discovery({"b": 1, "a": "é"})
    two = shared.canonical_discovery({"a": "é", "b": 1})
    assert one == two and one.startswith(shared.DISCOVERY_SIG_DOMAIN)
    one.decode("ascii")                                          # tidak boleh ada byte non-ASCII
    assert b" " not in one[len(shared.DISCOVERY_SIG_DOMAIN):]    # tanpa spasi


def test_sign_then_verify(make_party):
    a = make_party("A-id")
    fields = _fields(a)
    with a.active():
        sig = shared.sign_discovery(fields)
    assert shared.verify_discovery(fields, sig, a.pk) is True


def test_any_changed_field_breaks_the_signature(make_party):
    a = make_party("A-id")
    fields = _fields(a)
    with a.active():
        sig = shared.sign_discovery(fields)
    for key, value in (("ip", "10.0.0.99"), ("name", "Mallory"), ("ts", 1), ("id", "B-id"),
                       ("xpk", make_party("X").xpk), ("type", "bye")):
        assert shared.verify_discovery({**fields, key: value}, sig, a.pk) is False, key
    extra = {**fields, "injected": 1}
    assert shared.verify_discovery(extra, sig, a.pk) is False


def test_signature_by_another_key_is_rejected(make_party):
    a, m = make_party("A-id"), make_party("M-id")
    fields = _fields(a)
    with m.active():
        forged = shared.sign_discovery(fields)
    assert shared.verify_discovery(fields, forged, a.pk) is False


def test_signature_without_domain_prefix_is_rejected(make_party):
    """Tanda tangan atas JSON polos (tanpa awalan domain) tidak boleh berlaku sebagai paket discovery."""
    a = make_party("A-id")
    fields = _fields(a)
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    sig = base64.b64encode(a.ed_private.sign(raw)).decode()
    assert shared.verify_discovery(fields, sig, a.pk) is False


@pytest.mark.parametrize("sig", [None, 5, b"x", "", "bukan base64!!", base64.b64encode(b"x" * 63).decode(),
                                 base64.b64encode(b"x" * 65).decode(), base64.b64encode(b"x" * 64).decode()])
def test_malformed_or_wrong_signatures_return_false(make_party, sig):
    a = make_party("A-id")
    assert shared.verify_discovery(_fields(a), sig, a.pk) is False


def test_verify_rejects_malformed_public_keys(make_party):
    a = make_party("A-id")
    fields = _fields(a)
    with a.active():
        sig = shared.sign_discovery(fields)
    for bad_pk in (None, 5, "", a.pk[:-1], a.pk + "=", base64.b64encode(b"x" * 31).decode()):
        assert shared.verify_discovery(fields, sig, bad_pk) is False


def test_decode_public_key_is_canonical_only(make_party):
    pk = make_party("A-id").pk
    raw = base64.b64decode(pk)
    assert shared.decode_public_key(pk) == raw
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/":
        variant = pk[:42] + ch + "="
        if variant != pk and base64.b64decode(variant, validate=True) == raw:
            assert shared.decode_public_key(variant) is None     # satu kunci = satu rupa string


def test_sign_without_identity_raises(monkeypatch):
    monkeypatch.setattr(shared, "_identity", (None, ""))
    with pytest.raises(RuntimeError):
        shared.sign_discovery({"a": 1})


# ---------------------------------------------------------------- sidik jari
def test_fingerprint_formats_are_consistent(make_party):
    pk = make_party("A-id").pk
    shown = shared.key_fingerprint(pk)
    groups = shown.split(" ")
    assert len(groups) == 8 and all(len(g) == 4 and g == g.upper() for g in groups)
    compact = shared.fingerprint_hex(pk)
    assert len(compact) == 32 and compact == compact.lower() and compact == shown.replace(" ", "").lower()


def test_fingerprint_of_invalid_key():
    assert shared.key_fingerprint("bukan-kunci") == "?"
    assert shared.fingerprint_hex("bukan-kunci") == ""
    assert shared.fingerprint_hex(None) == ""


def test_different_keys_have_different_fingerprints(make_party):
    assert shared.fingerprint_hex(make_party("A").pk) != shared.fingerprint_hex(make_party("B").pk)


# ---------------------------------------------------------------- token undangan
FP = "0123456789abcdef0123456789abcdef"


def test_invite_token_roundtrip():
    token = shared.make_invite_token("192.168.1.9", "peer-1", FP)
    assert token == f"ginkgo://192.168.1.9|peer-1|{FP}"
    assert shared.parse_invite_token(token) == {"ip": "192.168.1.9", "id": "peer-1", "fp": FP}


def test_invite_token_tolerates_case_and_whitespace():
    parsed = shared.parse_invite_token(f"  GINKGO://192.168.1.9 | peer-1 | {FP.upper()}  \n")
    assert parsed == {"ip": "192.168.1.9", "id": "peer-1", "fp": FP}


@pytest.mark.parametrize("token", [
    None, 5, "", "ginkgo://", "http://192.168.1.9|p|" + FP,
    "ginkgo://192.168.1.9|p",                                   # kurang bagian
    "ginkgo://192.168.1.9|p|" + FP + "|extra",
    "ginkgo://0.0.0.0|p|" + FP, "ginkgo://127.0.0.1|p|" + FP,   # tak bisa dituju
    "ginkgo://224.0.0.1|p|" + FP, "ginkgo://255.255.255.255|p|" + FP,
    "ginkgo://::1|p|" + FP, "ginkgo://999.1.1.1|p|" + FP, "ginkgo://host.local|p|" + FP,
    "ginkgo://192.168.1.9||" + FP,                              # id kosong
    "ginkgo://192.168.1.9|a b|" + FP,                           # id berspasi
    "ginkgo://192.168.1.9|" + "x" * 65 + "|" + FP,              # id terlalu panjang
    "ginkgo://192.168.1.9|p|" + FP[:-1], "ginkgo://192.168.1.9|p|" + FP + "0",
    "ginkgo://192.168.1.9|p|" + "g" * 32,                       # bukan hex
    "ginkgo://192.168.1.9|p|" + FP + "x" * 300,                 # terlalu panjang
])
def test_invite_token_rejects_bad_input(token):
    assert shared.parse_invite_token(token) is None


def test_parse_fingerprint_accepts_every_supported_shape(make_party):
    pk = make_party("A").pk
    expected = shared.fingerprint_hex(pk)
    spaced = shared.key_fingerprint(pk)
    for text in (spaced, spaced.replace(" ", ":"), spaced.replace(" ", "-"), expected, expected.upper(),
                 pk, shared.make_invite_token("192.168.1.9", "p", expected)):
        assert shared.parse_fingerprint(text) == expected, text


@pytest.mark.parametrize("text", [None, 5, "", "   ", "hello", "abcd", "z" * 32, "a" * 31, "a" * 33, "x" * 300])
def test_parse_fingerprint_rejects_garbage(text):
    assert shared.parse_fingerprint(text) == ""


# ---------------------------------------------------------------- socket
def test_recv_exact_reassembles_chunks():
    left, right = socket.socketpair()
    try:
        def trickle():
            for part in (b"ab", b"cde", b"f"):
                left.sendall(part)
        t = threading.Thread(target=trickle)
        t.start()
        assert shared._recv_exact(right, 6) == b"abcdef"
        t.join()
    finally:
        left.close()
        right.close()


def test_recv_exact_raises_when_connection_closes_early():
    left, right = socket.socketpair()
    try:
        left.sendall(b"abc")
        left.close()
        with pytest.raises(ConnectionError):
            shared._recv_exact(right, 10)
    finally:
        right.close()


def test_recv_exact_zero_bytes_returns_immediately():
    left, right = socket.socketpair()
    try:
        assert shared._recv_exact(right, 0) == b""
    finally:
        left.close()
        right.close()


# ---------------------------------------------------------------- kirim terenkripsi (loopback)
def _serve_once(timeout=3.0):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    result = {}

    def run():
        srv.settimeout(timeout)
        try:
            conn, _addr = srv.accept()
            with conn:
                conn.settimeout(timeout)
                size = int.from_bytes(shared._recv_exact(conn, 4), "big")
                result["blob"] = shared._recv_exact(conn, size)
        except Exception as exc:                         # noqa: BLE001 - dilaporkan ke tes
            result["error"] = exc
        finally:
            srv.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return srv.getsockname()[1], result, thread


def _wired(make_party, monkeypatch, ip="127.0.0.1"):
    a, b = make_party("A-id"), make_party("B-id")
    reg_a, reg_b = FakeRegistry(), FakeRegistry()
    reg_a.add(b, ip)
    reg_b.add(a, ip)
    ch_a, ch_b = SecureChannel(a.id, reg_a), SecureChannel(b.id, reg_b)
    monkeypatch.setattr(shared, "_channel", ch_a)
    return a, b, ch_b


def test_send_framed_tcp_delivers_an_encrypted_frame(make_party, monkeypatch):
    a, b, ch_b = _wired(make_party, monkeypatch)
    port, result, thread = _serve_once()
    payload = {"type": "message", "id": "A-id", "text": "halo dunia"}
    with a.active():
        assert shared._send_framed_tcp("127.0.0.1", port, payload, peer_id="B-id") is True
    thread.join(5)
    blob = result["blob"]
    assert b"halo dunia" not in blob                              # tidak ada plaintext di kabel
    with b.active():
        sender, plain = ch_b.open_from_ip("127.0.0.1", blob)
    assert sender == "A-id" and json.loads(plain) == payload


def test_send_to_wrong_peer_at_ip_is_refused_without_connecting(make_party, monkeypatch):
    a, _b, _ch_b = _wired(make_party, monkeypatch)
    port, result, thread = _serve_once(timeout=0.5)
    with a.active():
        assert shared._send_framed_tcp("127.0.0.1", port, {"type": "x"}, peer_id="C-id") is False
    thread.join(5)
    assert "blob" not in result                                   # tidak ada yang terkirim ke IP itu


def test_send_without_any_known_key_returns_false_and_never_sends_plaintext(make_party, monkeypatch):
    a = make_party("A-id")
    monkeypatch.setattr(shared, "_channel", SecureChannel(a.id, FakeRegistry()))
    port, result, thread = _serve_once(timeout=0.5)
    with a.active():
        assert shared._send_framed_tcp("127.0.0.1", port, {"type": "x"}) is False
    thread.join(5)
    assert "blob" not in result


def test_send_without_channel_returns_false(monkeypatch):
    monkeypatch.setattr(shared, "_channel", None)
    assert shared._send_framed_tcp("127.0.0.1", 9, {"type": "x"}) is False


def test_send_to_closed_port_returns_false(make_party, monkeypatch):
    a, _b, _ch_b = _wired(make_party, monkeypatch)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    with a.active():
        assert shared._send_framed_tcp("127.0.0.1", port, {"type": "x"}, timeout=1.0, peer_id="B-id") is False


def test_get_channel_raises_when_not_initialised(monkeypatch):
    from networking.cipher import SecureChannelError
    monkeypatch.setattr(shared, "_channel", None)
    with pytest.raises(SecureChannelError):
        shared.get_channel()
