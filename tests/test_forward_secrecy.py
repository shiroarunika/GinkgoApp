"""Tests for Forward Secrecy (v4): independent X25519, ephemeral rotation, directional HKDF, TCP recovery, and UI."""
import base64
import configparser
import json
import socket
import threading
import time
from unittest.mock import Mock, call

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from config import reader as configreader
from helpers import Party, b64
from networking import cipher, shared
from networking.cipher import (
    EphemeralKeyRing,
    ForwardSecrecyRequiredError,
    SecureChannel,
    UnknownEpkError,
    _derive_fs_key,
    decode_key32,
)
from networking.context import Callbacks, NodeContext
from networking.discovery import DiscoveryService
from networking.msg_transport import MessageTransport
from networking.peers import PeerRegistry
from ui.chat.dialogs import PeerProfileDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ----------------------------------------------------------------------
# 1. Independent Static X25519 Key & Forward Secrecy Setting

def test_independent_x25519_key_and_setting(monkeypatch):
    secrets = {}
    monkeypatch.setattr(configreader, "_fernet_available", True)
    monkeypatch.setattr(configreader, "_get_secret", lambda k, d="": secrets.get(k, d))
    monkeypatch.setattr(configreader, "_set_secret", lambda k, v: secrets.__setitem__(k, v))

    ed_val = configreader._load_or_create_identity_key()
    x_val = configreader._load_or_create_x25519_key()
    assert len(base64.b64decode(ed_val)) == 32
    assert len(base64.b64decode(x_val)) == 32
    assert x_val != ed_val
    # Calling again returns the same persisted key
    assert configreader._load_or_create_x25519_key() == x_val

    cfg = configparser.ConfigParser()
    monkeypatch.setattr(configreader, "config", cfg)
    monkeypatch.setattr(configreader, "save_config", lambda: None)
    assert configreader.get_forward_secrecy_enabled() is False
    configreader.set_forward_secrecy_enabled(True)
    assert configreader.get_forward_secrecy_enabled() is True


# ----------------------------------------------------------------------
# 2. EphemeralKeyRing rotation & grace period

def test_ephemeral_key_ring_rotation_and_grace(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(cipher.time, "monotonic", lambda: now[0])

    ring = EphemeralKeyRing()
    first = ring.current_entry()
    assert first is not None

    # Not yet 1 hour -> maybe_rotate is False
    now[0] += 1800.0
    assert ring.maybe_rotate() is False
    assert ring.current_entry()[3] == first[3]

    # After 1 hour -> rotates, old key stays available during 2-minute grace period
    now[0] += 1801.0
    assert ring.maybe_rotate() is True
    second = ring.current_entry()
    assert second[3] != first[3]
    assert ring.get_by_id(first[3]) is not None
    assert ring.get_by_id(second[3]) is not None

    # After grace period expires -> old key is pruned from RAM
    now[0] += cipher.FS_GRACE_SECONDS + 1.0
    assert ring.get_by_id(first[3]) is None
    assert ring.get_by_id(second[3]) is not None


# ----------------------------------------------------------------------
# 3. Directional HKDF, Message & File Roundtrip, Strict Mode & Bypass

def test_directional_hkdf_and_fs_message_file_roundtrip(tmp_path):
    a = Party("A-id")
    b = Party("B-id")
    reg_a = PeerRegistry(str(tmp_path / "peers_a.json"))
    reg_b = PeerRegistry(str(tmp_path / "peers_b.json"))

    strict = [False]
    cha = SecureChannel(a.id, reg_a, strict_fs_fn=lambda: strict[0])
    chb = SecureChannel(b.id, reg_b, strict_fs_fn=lambda: strict[0])

    reg_a.admit(b.id, "B", "10.0.0.2", pk=b.pk, xpk=b.xpk, epk=chb.ephemeral.current_public_b64(), ts=1000)
    reg_b.admit(a.id, "A", "10.0.0.1", pk=a.pk, xpk=a.xpk, epk=cha.ephemeral.current_public_b64(), ts=1000)

    # Directional HKDF: A->B key != B->A key
    a_entry = cha.ephemeral.current_entry()
    b_entry = chb.ephemeral.current_entry()
    with a.active():
        k_ab = _derive_fs_key(a_entry[0], b_entry[1], decode_key32(b.xpk), a.id, b.id, a_entry[1], b_entry[1], cipher.LABEL_FS_CHAT)
    with b.active():
        k_ba = _derive_fs_key(b_entry[0], a_entry[1], decode_key32(a.xpk), b.id, a.id, b_entry[1], a_entry[1], cipher.LABEL_FS_CHAT)
    assert k_ab != k_ba

    # Message roundtrip (v4 FS_MAGIC)
    with a.active():
        blob = cha.seal_for_peer(b.id, "10.0.0.2", b'{"type":"message","text":"secret"}')
    assert blob[:4] == cipher.FS_MAGIC
    with b.active():
        assert chb.open_from_ip("10.0.0.1", blob) == (a.id, b'{"type":"message","text":"secret"}')

    # File roundtrip (36-byte FS prefix)
    with a.active():
        sealer = cha.file_sealer_for_peer(b.id, "10.0.0.2")
        assert len(sealer.prefix) == cipher.FS_FILE_PREFIX_LEN
        assert sealer.prefix[:4] == cipher.FS_MAGIC
        frame0 = sealer.seal(b'{"name":"doc.txt"}')
        frame1 = sealer.seal(b"hello-file")
    with b.active():
        openers = chb.file_openers_for_ip("10.0.0.1", sealer.prefix)
        assert len(openers) == 1
        pid, opener = openers[0]
        assert pid == a.id
        assert opener.open(frame0[4:]) == b'{"name":"doc.txt"}'
        assert opener.open(frame1[4:]) == b"hello-file"

    # Strict mode blocks peer without epk, unless fs_bypass=True
    c = Party("C-id")
    reg_a.admit(c.id, "C", "10.0.0.3", pk=c.pk, xpk=c.xpk, ts=1000)
    strict[0] = True
    with a.active():
        with pytest.raises(ForwardSecrecyRequiredError):
            cha.seal_for_peer(c.id, "10.0.0.3", b"blocked")
        reg_a.set_fs_bypass(c.id, True)
        legacy_blob = cha.seal_for_peer(c.id, "10.0.0.3", b"allowed")
        assert legacy_blob[:4] != cipher.FS_MAGIC


# ----------------------------------------------------------------------
# 4. TCP EPK Exchange & Automatic Desync Recovery (without UDP)

def _make_bundle_for(party: Party, my_id: str, epk_b64: str) -> bytes:
    fields = {
        "type": "epk_bundle",
        "id": my_id,
        "pk": party.pk,
        "xpk": party.xpk,
        "epk": epk_b64,
        "ts": int(time.time()),
    }
    fields["sig"] = base64.b64encode(party.ed_private.sign(shared._canonical_epk(fields))).decode("ascii")
    return json.dumps(fields, separators=(",", ":")).encode("utf-8")


def test_tcp_epk_exchange_and_desync_recovery(tmp_path, monkeypatch):
    a = Party("A-id")
    b = Party("B-id")
    reg_a = PeerRegistry(str(tmp_path / "peers_a.json"))
    reg_b = PeerRegistry(str(tmp_path / "peers_b.json"))

    cha = SecureChannel(a.id, reg_a)
    chb = SecureChannel(b.id, reg_b)

    # Known static identity, but NO epk yet (simulates UDP broadcast OFF)
    reg_a.admit(b.id, "B", "127.0.0.1", pk=b.pk, xpk=b.xpk, ts=1000)
    reg_b.admit(a.id, "A", "127.0.0.1", pk=a.pk, xpk=a.xpk, ts=1000)

    received = []
    ctx_b = NodeContext("B", b.id, "127.0.0.1", "127.0.0.255", Callbacks())
    transport_b = MessageTransport(
        ctx_b, reg_b, lambda pool, fn, *args: True, None,
        lambda pkt, addr, authed_id: received.append((authed_id, pkt)),
        lambda: True,
    )

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    monkeypatch.setattr(shared, "MESSAGE_PORT", port)
    monkeypatch.setattr(shared, "require_signed_discovery", lambda: True)
    monkeypatch.setattr(shared, "allow_ip_roaming", lambda: True)

    stop = threading.Event()

    # Isolate A (main thread) and B (_serve thread) channels & identities via thread-local
    from networking import msg_transport as mt_mod
    tls = threading.local()
    orig_load_id = cipher._load_identity

    def _tls_load_id():
        return getattr(tls, "cipher_id", a._cipher_identity)

    monkeypatch.setattr(cipher, "_load_identity", _tls_load_id)
    monkeypatch.setattr(shared, "get_channel", lambda: cha)
    monkeypatch.setattr(mt_mod, "get_channel", lambda: chb)
    monkeypatch.setattr(shared, "make_epk_bundle", lambda my_id, epk_b64: _make_bundle_for(a, my_id, epk_b64))
    monkeypatch.setattr(mt_mod, "make_epk_bundle", lambda my_id, epk_b64: _make_bundle_for(b, my_id, epk_b64))

    def _serve():
        tls.cipher_id = b._cipher_identity
        srv.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            transport_b.handle_connection(conn, addr)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        tls.cipher_id = a._cipher_identity
        # 1) _send_framed_tcp automatically exchanges epk over TCP and sends v4 FS packet
        ok = shared._send_framed_tcp("127.0.0.1", port, {"type": "message", "text": "via-tcp-epk"}, peer_id=b.id)
        assert ok is True
        for _ in range(50):
            if len(received) >= 1:
                break
            time.sleep(0.01)
        assert received == [(a.id, {"type": "message", "text": "via-tcp-epk"})]

        # 2) Simulate B rotating epk & expiring previous key -> A's first send hits UnknownEpkError,
        #    B replies with EPK_RESP_MAGIC, A automatically re-seals and retries!
        chb.ephemeral.rotate(grace_seconds=0.0)
        time.sleep(0.02)
        ok2 = shared._send_framed_tcp("127.0.0.1", port, {"type": "message", "text": "after-desync"}, peer_id=b.id)
        assert ok2 is True
        for _ in range(50):
            if len(received) >= 2:
                break
            time.sleep(0.01)
        assert received[-1] == (a.id, {"type": "message", "text": "after-desync"})
    finally:
        stop.set()
        t.join(timeout=2.0)
        srv.close()


# ----------------------------------------------------------------------
# 5. Ed25519 Signature Verification on epk_bundle

def test_epk_bundle_rejects_tampered_or_wrong_key(tmp_path):
    a = Party("A-id")
    rogue = Party("A-id")  # Same ID, different Ed25519 key!
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    reg.admit(a.id, "Alice", "10.0.0.5", pk=a.pk, xpk=a.xpk, ts=1000)

    with a.active():
        valid_raw = shared.make_epk_bundle(a.id, b64(b"\x11" * 32))
    bundle = shared.verify_epk_bundle(valid_raw)
    assert bundle is not None
    assert reg.apply_epk_bundle(bundle, "10.0.0.5") is True

    # Tampered epk fails signature verification
    tampered = json.loads(valid_raw.decode("utf-8"))
    tampered["epk"] = b64(b"\x22" * 32)
    assert shared.verify_epk_bundle(json.dumps(tampered).encode("utf-8")) is None

    # Wrong Ed25519 key for same peer_id is rejected by PeerRegistry TOFU
    with rogue.active():
        rogue_raw = shared.make_epk_bundle(a.id, b64(b"\x33" * 32))
    rogue_bundle = shared.verify_epk_bundle(rogue_raw)
    assert rogue_bundle is not None
    assert reg.apply_epk_bundle(rogue_bundle, "10.0.0.5") is False
    assert reg.get_fs_info(a.id)[0] == b64(b"\x11" * 32)


# ----------------------------------------------------------------------
# 6. PeerProfileDialog Verification Notes

def test_peer_profile_dialog_shows_verification_notes(qapp):
    host = QWidget()
    host.resize(420, 520)
    host.show()
    qapp.processEvents()
    pm = QPixmap(48, 48)
    pm.fill(QColor("#336699"))
    dlg = PeerProfileDialog(
        host,
        "Alice",
        pm,
        True,
        False,
        True,
        on_change=lambda k, v: None,
        security_status={
            "ed25519": True,
            "forward_secrecy": False,
            "e2e_ip_id": True,
            "fs_bypass": False,
            "fs_unverified": True,
        },
    )
    texts = [lbl.text() for lbl in dlg.findChildren(QLabel)]
    assert "Ed25519" in texts
    assert "Ephemeral Key" in texts
    assert "IPID Config" in texts
    assert "Verified" in texts
    assert "Unverified" in texts
    assert all("✓" not in t and "✕" not in t for t in texts)
    dlg.close()

    import types
    from ui.chat.mixins.chat_view import ChatViewMixin
    stub = types.SimpleNamespace(
        net=types.SimpleNamespace(
            is_checking=lambda pid: False,
            get_peer_security_status=lambda pid: {
                "ed25519": True,
                "forward_secrecy": False,
                "e2e_ip_id": True,
                "fs_bypass": False,
                "fs_unverified": True,
            },
        ),
        _status_color=lambda s: "#4CAF50",
    )
    status_text, _color = ChatViewMixin._private_status(stub, "P1", {"status": "online", "key_state": "trusted"})
    assert status_text == "Online · Unverified EPK"


def test_v3_legacy_x25519_fallback_decrypts_messages_and_files(tmp_path, monkeypatch):
    # Node B has upgraded to an independent x25519_private_key, while A still holds B's old Ed25519-derived xpk
    a = Party("A-id")
    b_old = Party("B-id")
    new_x_priv = X25519PrivateKey.generate()
    new_x_pub = new_x_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    b_new_cipher_id = (new_x_priv, new_x_pub, b64(new_x_pub))

    reg_a = PeerRegistry(str(tmp_path / "peers_a.json"))
    reg_b = PeerRegistry(str(tmp_path / "peers_b.json"))
    reg_a.admit(b_old.id, "B", "10.0.0.2", pk=b_old.pk, xpk=b_old.xpk, ts=1000)
    reg_b.admit(a.id, "A", "10.0.0.1", pk=a.pk, xpk=a.xpk, ts=1000)

    cha = SecureChannel(a.id, reg_a)
    chb = SecureChannel(b_old.id, reg_b)

    with a.active():
        v3_blob = cha.seal_for_peer(b_old.id, "10.0.0.2", b"legacy-msg")
        v3_sealer = cha.file_sealer_for_peer(b_old.id, "10.0.0.2")
        v3_frame = v3_sealer.seal(b"legacy-file-chunk")

    monkeypatch.setattr(cipher, "_load_identity", lambda: b_new_cipher_id)
    monkeypatch.setattr(cipher, "_load_legacy_identity", lambda: b_old._cipher_identity)
    assert chb.open_from_ip("10.0.0.1", v3_blob) == (a.id, b"legacy-msg")

    openers = chb.file_openers_for_ip("10.0.0.1", v3_sealer.prefix)
    opened = None
    for pid, opener in openers:
        try:
            opened = (pid, opener.open(v3_frame[4:]))
            break
        except Exception:
            continue
    assert opened == (a.id, b"legacy-file-chunk")


# ----------------------------------------------------------------------
# 7. 3-State EPK Status, Anti-Downgrade, Negative Cache & GroupService Pause

def test_epk_status_transitions_anti_downgrade_and_negative_cache(tmp_path, monkeypatch):
    p = Party("P-id")
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    assert reg.get_epk_status(p.id) == "unknown"

    # Discovery without epk -> immediately legacy (no TCP probe needed)
    res1 = reg.admit(p.id, "Peer", "10.0.0.8", pk=p.pk, xpk=p.xpk, ts=1000, epk=None, fs_strict=False)
    assert res1.verdict == "ok"
    assert reg.get_epk_status(p.id) == "legacy"
    assert reg.can_probe_epk(p.id) is False

    # Discovery with epk -> auto-upgrades legacy -> epk
    epk1 = b64(b"\x44" * 32)
    res2 = reg.admit(p.id, "Peer", "10.0.0.8", pk=p.pk, xpk=p.xpk, ts=1001, epk=epk1, fs_strict=True)
    assert res2.verdict == "ok"
    assert reg.get_epk_status(p.id) == "epk"

    # Downgrade attempt (epk -> None) when fs_strict=True -> rejected as fs_downgrade, never downgrades status
    res3 = reg.admit(p.id, "Peer", "10.0.0.8", pk=p.pk, xpk=p.xpk, ts=1002, epk=None, fs_strict=True)
    assert res3.verdict == "fs_downgrade"
    assert res3.notify is True
    assert reg.get_epk_status(p.id) == "epk"
    assert reg.get_key_info(p.id)["pending_fs_downgrade"] is True

    # Explicit allow_fs_downgrade sets fs_bypass and clears pending_fs_downgrade
    assert reg.allow_fs_downgrade(p.id) is True
    assert reg.get_key_info(p.id)["pending_fs_downgrade"] is False
    assert reg.get_fs_info(p.id)[2] is True

    # Negative cache 60s cooldown on epk probe
    p2 = Party("P2-id")
    reg.admit(p2.id, "Peer2", "10.0.0.9", pk=p2.pk, xpk=p2.xpk, ts=1000, epk=epk1)
    with reg.lock:
        reg.peers[p2.id].pop("_epk", None)  # simulate restart: epk_status=="epk" in peers.json, no RAM _epk
    assert reg.can_probe_epk(p2.id) is True
    reg.mark_epk_probe_failed(p2.id)
    assert reg.can_probe_epk(p2.id) is False

    # _send_framed_tcp never probes for ping or legacy peers
    probed = []
    monkeypatch.setattr(shared, "exchange_epk_tcp", lambda *a, **k: probed.append(a) or False)
    assert shared._should_probe_epk_before_send(p.id, shared.MESSAGE_PORT, {"type": "message"}) is False
    assert shared._should_probe_epk_before_send(p2.id, shared.MESSAGE_PORT, {"type": "ping"}) is False
    assert probed == []


def test_group_service_pause_skips_outgoing_but_keeps_ack(tmp_path, monkeypatch):
    from networking.groups import GroupService
    from networking.messaging import MessageService

    ctx = NodeContext("Me", "ME", "10.0.0.1", "10.0.0.255", Callbacks())
    ctx.group_snapshot = lambda: {"GROUP-1": ["ME", "PEER-1"]}
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    msg = MessageService(ctx, reg)
    sent = []
    monkeypatch.setattr(msg, "_send_to_peer", lambda pid, payload, timeout=None: sent.append((pid, payload)) or True)
    gs = GroupService(ctx, reg, msg)
    try:
        gs.set_paused(True)
        assert gs._paused is True
        gs._round(None)
        gs._check_one("GROUP-1", "PEER-1", ["ME", "PEER-1"])
        assert sent == []  # outgoing group_check skipped while paused/unfocused

        # Incoming group_check from another peer still gets answered with group_ack
        gs._on_check({"group_id": "GROUP-1", "id": "PEER-1", "nonce": "abc123", "members_ids": ["ME", "PEER-1"]}, ("10.0.0.2", 50000))
        assert len(sent) == 1 and sent[0][1]["type"] == "group_ack"

        gs.set_paused(False)
        assert gs._paused is False
    finally:
        gs.stop()
        msg.stop()


# ----------------------------------------------------------------------
# 8. LAN vs VPN Badge & Synchronous Discovery Listener Bind

def test_lan_peer_never_shows_vpn_badge_even_with_invite_ip_or_second_nic(tmp_path):
    p = Party("LAN-P")
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    reg.lan_provider = lambda: ("192.168.1.10", "255.255.255.0")

    # Even if a LAN peer was previously invited with its own LAN IP, it must NOT show VPN badge
    res = reg.admit(p.id, "LanPeer", "192.168.1.25", pk=p.pk, xpk=p.xpk, ts=1000, invited=True)
    assert res.verdict == "ok"
    assert reg.view()[p.id]["is_vpn"] is False
    assert "invite_ip" not in reg.get(p.id)

    # Multi-NIC: peer on a second local LAN subnet (192.168.80.2) is NOT VPN when all_lan_provider matches
    p2 = Party("LAN2-P")
    reg._presence.all_lan_provider = lambda ip: ip.startswith("192.168.80.")
    reg.admit(p2.id, "Lan2Peer", "192.168.80.2", pk=p2.pk, xpk=p2.xpk, ts=1000)
    assert reg.view()[p2.id]["is_vpn"] is False

    # Stale vpn=True saved in peers.json on an offline/unknown LAN peer must STILL render is_vpn=False
    with reg.lock:
        reg.peers[p2.id]["status"] = "offline"
        reg.peers[p2.id]["vpn"] = True
    assert reg.view()[p2.id]["is_vpn"] is False


def test_get_local_ipv4_networks_excludes_vpn_and_keeps_private_lan():
    nets = shared.get_local_ipv4_networks()
    ips = [ip for ip, _mask, _bcast in nets]
    # Radmin VPN (26.x.x.x) or any non-RFC1918 IP must never be treated as local LAN
    for ip in ips:
        assert not ip.startswith("26.")
    assert shared.is_any_local_lan_ip("26.21.252.9") is False


def test_discovery_listener_binds_synchronously_and_hello_to_non_invited(tmp_path, monkeypatch):
    ctx = NodeContext("Me", "ME", "127.0.0.1", "127.0.0.255", Callbacks())
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    disc = DiscoveryService(ctx, reg)
    monkeypatch.setattr("networking.discovery.DISCOVERY_PORT", 0)
    ctx.begin()
    try:
        disc._start_listener()
        # _rx is already bound immediately after _start_listener() returns (no race)
        assert disc._rx is not None
        payload = json.loads(disc._payload("hello", ip="127.0.0.1", invited=False).decode("utf-8"))
        assert "invited" not in payload
    finally:
        ctx.shutdown()


def test_discovery_sends_hello_at_zero_and_two_seconds(tmp_path, monkeypatch):
    from networking import discovery as disc_mod

    ctx = NodeContext("Me", "ME", "192.168.1.5", "192.168.1.255", Callbacks())
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    disc = DiscoveryService(ctx, reg)
    ctx.begin()
    wait = Mock(return_value=False)
    monkeypatch.setattr(ctx, "wait", wait)
    monkeypatch.setattr(disc_mod, "run_async", lambda fn, *args: fn(*args))

    sent = []
    monkeypatch.setattr(disc, "_broadcast_on_iface", lambda payload, ip, bcast: sent.append((ip, bcast)))
    monkeypatch.setattr(disc_mod, "get_local_ipv4_networks", lambda: [("192.168.1.5", "255.255.255.0", "192.168.1.255")])

    monkeypatch.setattr(disc_mod, "udp_broadcast_enabled", lambda: False)
    disc.announce()
    assert sent == []
    wait.reset_mock()

    monkeypatch.setattr(disc_mod, "udp_broadcast_enabled", lambda: True)
    disc.announce()
    assert wait.call_args_list == [call(0.0), call(2.0)]
    assert sent == [("192.168.1.5", "192.168.1.255")] * 2
    wait.reset_mock()

    # Invite sends directly even when LAN broadcast is off.
    monkeypatch.setattr(disc_mod, "udp_broadcast_enabled", lambda: False)
    monkeypatch.setattr(disc, "_source_ip_for", lambda target: "100.64.0.5")
    unicast = Mock()
    monkeypatch.setattr(disc, "_sendto", unicast)
    with Party(ctx.my_id).active():
        disc.hello_to("100.64.0.9")
    assert wait.call_args_list == [call(0.0), call(2.0)]
    assert unicast.call_count == 2
    for packet, target in (entry.args for entry in unicast.call_args_list):
        assert target == "100.64.0.9"
        assert json.loads(packet)["invited"] is True


def test_discovery_announce_on_restore_sends_once_with_10s_cooldown(tmp_path, monkeypatch):
    from networking import discovery as disc_mod

    ctx = NodeContext("Me", "ME", "192.168.1.5", "192.168.1.255", Callbacks())
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    disc = DiscoveryService(ctx, reg)
    ctx.begin()

    now = [100.0]
    sent = []
    monkeypatch.setattr(disc_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ctx, "wait", lambda _s: False)
    monkeypatch.setattr(disc_mod, "run_async", lambda fn, *args: fn(*args))
    monkeypatch.setattr(disc, "_broadcast_on_iface", lambda payload, ip, bcast: sent.append((ip, bcast)))
    monkeypatch.setattr(disc_mod, "get_local_ipv4_networks", lambda: [("192.168.1.5", "255.255.255.0", "192.168.1.255")])
    monkeypatch.setattr(disc_mod, "udp_broadcast_enabled", lambda: True)

    try:
        # Startup announce sends twice (0s & 2s) and starts cooldown timer
        disc.announce()
        assert len(sent) == 2
        sent.clear()

        # Restoring within 10s of startup is suppressed
        now[0] = 105.0
        assert disc.announce_on_restore() is False
        assert sent == []

        # Restoring at exactly +10s sends 1x broadcast only
        now[0] = 110.0
        assert disc.announce_on_restore() is True
        assert len(sent) == 1
        sent.clear()

        # Rapid reopen 3s later is suppressed
        now[0] = 113.0
        assert disc.announce_on_restore() is False
        assert sent == []

        # Reopen after another 10s sends 1x broadcast again
        now[0] = 120.0
        assert disc.announce_on_restore() is True
        assert len(sent) == 1
    finally:
        ctx.shutdown()


@pytest.mark.parametrize("initial_bind_failed", [True, False])
def test_discovery_listener_recovery_announces_once(tmp_path, monkeypatch, initial_bind_failed):
    from networking import discovery as disc_mod

    ctx = NodeContext("Me", "ME", "192.168.1.5", "192.168.1.255", Callbacks())
    disc = DiscoveryService(ctx, PeerRegistry(str(tmp_path / "peers.json")))
    ctx.begin()
    old_listener = None if initial_bind_failed else Mock()
    if old_listener is not None:
        old_listener.recvfrom.side_effect = OSError("adapter disconnected")

    def finish_receiving(_size):
        ctx.shutdown()
        raise socket.timeout

    recovered = Mock()
    recovered.recvfrom.side_effect = finish_receiving
    broadcast = Mock()
    unicast = Mock()
    monkeypatch.setattr(ctx, "wait", lambda delay: False)
    monkeypatch.setattr(disc_mod, "run_async", lambda fn, *args: fn(*args))
    monkeypatch.setattr(disc, "_open_tx", Mock())
    monkeypatch.setattr(disc, "_broadcast", broadcast)
    monkeypatch.setattr(disc, "_unicast_known_peers_hello", unicast)
    if initial_bind_failed:
        spawn = Mock()
        monkeypatch.setattr(ctx, "spawn", spawn)
        monkeypatch.setattr(disc, "_bind_listener", Mock(side_effect=[None, recovered]))
        disc.start()
        broadcast.assert_not_called()
        listen, *args = spawn.call_args_list[0].args
        listen(*args)
    else:
        monkeypatch.setattr(disc, "_bind_listener", Mock(return_value=recovered))
        disc._listen(0, initial_sock=old_listener)

    broadcast.assert_called_once_with("hello")
    unicast.assert_called_once_with()


def test_discovery_unicast_bye_signs_vpn_source_ip(tmp_path, monkeypatch):
    from networking import discovery as disc_mod

    sender = Party("Sender")
    ctx = NodeContext("Sender", sender.id, "192.168.1.5", "192.168.1.255", Callbacks())
    reg = PeerRegistry(str(tmp_path / "peers.json"))
    reg.admit("vpn-peer", "VPN Peer", "100.64.0.9")
    disc = DiscoveryService(ctx, reg)
    unicast = Mock()
    monkeypatch.setattr(disc, "_broadcast", Mock())
    monkeypatch.setattr(disc, "_sendto", unicast)
    monkeypatch.setattr(disc, "_source_ip_for", lambda target: "100.64.0.5")
    monkeypatch.setattr(disc_mod, "allow_ip_roaming", lambda: False)

    with sender.active():
        disc.say_goodbye()

    unicast.assert_called_once()
    payload, target = unicast.call_args.args
    packet = json.loads(payload)
    assert target == "100.64.0.9" and packet["kind"] == "bye"
    assert disc._verified_key(packet, sender.id, "100.64.0.5") == (sender.pk, False)


@pytest.mark.parametrize("tcp_first", [True, False])
def test_tcp_and_udp_discovery_publish_peer_once(tmp_path, monkeypatch, tcp_first):
    discovered = Mock()
    callbacks = Callbacks(on_peer_found=discovered)
    ctx = NodeContext("Me", "ME", "192.168.1.5", "192.168.1.255", callbacks)
    peers_path = str(tmp_path / "peers.json")
    reg = PeerRegistry(peers_path)
    disc = DiscoveryService(ctx, reg)
    channel = SecureChannel(ctx.my_id, reg)
    monkeypatch.setattr(shared, "get_channel", lambda: channel)

    peer = Party("New-peer")
    ip = "192.168.1.8"
    epk = SecureChannel(peer.id, reg).ephemeral.current_public_b64()
    with peer.active():
        bundle = shared.make_epk_bundle(peer.id, epk)
        packet = {
            "type": "discovery", "v": shared.DISCOVERY_PROTO_VERSION,
            "kind": "hello", "id": peer.id, "username": "Actual name", "ip": ip,
            "pk": peer.pk, "xpk": peer.xpk, "epk": epk, "ts": json.loads(bundle)["ts"],
        }
        packet["sig"] = shared.sign_discovery(packet)

    def receive_tcp():
        assert shared._apply_epk_response(shared.EPK_RESP_MAGIC + bundle, ip, peer_id=peer.id)

    def receive_udp():
        disc._handle_packet(json.dumps(packet).encode("utf-8"), (ip, 55201))

    first, second = (receive_tcp, receive_udp) if tcp_first else (receive_udp, receive_tcp)
    first()
    discovered.assert_called_once()
    assert PeerRegistry(peers_path).get(peer.id)["pubkey"] == peer.pk

    second()
    reg.flush()
    discovered.assert_called_once()
    assert reg.get(peer.id)["username"] == "Actual name"
    assert reg.get(peer.id)["status"] == "online"
    assert PeerRegistry(peers_path).get(peer.id)["username"] == "Actual name"
