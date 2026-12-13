"""PeerRegistry (networking/peers.py): TOFU, konflik kunci, anti-replay, IP berpindah, batas banjir, simpan/muat."""
import os
import time

import pytest

from networking import peers as peers_mod
from networking.peers import PeerRegistry
from networking.shared import fingerprint_hex

IP = "192.168.1.10"


@pytest.fixture
def reg(tmp_path):
    registry = PeerRegistry(str(tmp_path / "peers.json"))
    yield registry
    registry.flush()


def admit(reg, party, ip=IP, ts=1000, **kw):
    return reg.admit(party.id, f"user-{party.id}", ip, pk=party.pk, ts=ts, xpk=party.xpk, **kw)


# ---------------------------------------------------------------- TOFU
def test_first_contact_is_trusted_and_recorded(reg, make_party):
    a = make_party("A")
    r = admit(reg, a)
    assert r.verdict == "ok" and r.is_new is True
    info = reg.get("A")
    assert info["key_state"] == "trusted" and info["pubkey"] == a.pk and info["xpk"] == a.xpk
    assert info["status"] == "online" and info["ip"] == IP and info["ip_state"] == "verified"
    assert info["idle_new"] is True


def test_same_key_again_is_ok_and_not_new(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    r = admit(reg, a, ts=1001)
    assert r.verdict == "ok" and r.is_new is False


def test_different_key_for_known_id_is_a_conflict_and_does_not_replace_the_trusted_key(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    evil = make_party("A")                       # id sama, kunci beda
    first = admit(reg, evil, ts=2000)
    assert first.verdict == "conflict" and first.notify is True
    assert admit(reg, evil, ts=2001).notify is False          # tidak membanjiri UI
    info = reg.get("A")
    assert info["pubkey"] == a.pk and info["xpk"] == a.xpk    # kunci tepercaya tidak berubah
    assert info["_pending_key"] == evil.pk and info["key_state"] == "trusted"
    assert admit(reg, a, ts=2002).verdict == "ok"             # peer asli tidak ikut terputus


def test_only_first_pending_key_is_kept(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    e1, e2 = make_party("A"), make_party("A")
    admit(reg, e1, ts=2000)
    admit(reg, e2, ts=2001)
    assert reg.get("A")["_pending_key"] == e1.pk


def test_conflict_renotifies_after_the_cooldown(reg, make_party, monkeypatch):
    a, evil = make_party("A"), make_party("A")
    admit(reg, a)
    assert admit(reg, evil, ts=2000).notify is True
    assert admit(reg, evil, ts=2001).notify is False
    monkeypatch.setattr(peers_mod, "KEY_CONFLICT_RENOTIFY", 0.0)
    assert admit(reg, evil, ts=2002).notify is True


def test_unsigned_packet_from_unknown_peer_is_unverified_and_has_no_key(reg):
    r = reg.admit("OLD", "old-client", IP, pk=None, ts=None)
    assert r.verdict == "ok" and reg.get("OLD")["key_state"] == "unverified"
    assert not reg.get("OLD").get("xpk")


def test_unsigned_packet_is_rejected_when_signatures_are_required(reg):
    r = reg.admit("OLD", "old-client", IP, pk=None, ts=None, require_signed=True)
    assert r.verdict == "unsigned_rejected" and reg.get("OLD") is None


def test_signed_peer_cannot_downgrade_to_unsigned(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    assert reg.admit("A", "user-A", IP, pk=None, ts=None).verdict == "downgrade"


# ---------------------------------------------------------------- blokir
def test_blocked_peer_is_dropped_everywhere(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    assert reg.block("A") == (True, True)
    assert admit(reg, a, ts=1001).verdict == "blocked"
    assert reg.reachable_ip("A") is None
    assert reg.resolve_targets(["A"]) == ([], [])             # dilewati, bukan 'missing'
    assert reg.resolve_ips(["A"]) == ([], [])
    assert reg.keyed_peers_by_ip(IP) == [] and reg.all_keyed_peers() == []
    info, is_new, was_off, changed = reg.mark_seen("A", "user-A", IP)
    assert reg.get("A")["status"] == "offline"                # tidak pernah tampil online lagi
    assert reg.roam("A", "192.168.1.99") is False
    assert reg.depart("A", a.pk, 5000) is False


def test_block_clears_pending_and_unblock_restores(reg, make_party):
    a, evil = make_party("A"), make_party("A")
    admit(reg, a)
    admit(reg, evil, ts=2000)
    reg.block("A")
    assert "_pending_key" not in reg.get("A")
    assert reg.unblock("A") is True and reg.unblock("A") is False
    assert admit(reg, a, ts=3000).verdict == "ok"


def test_blocking_unknown_peer(reg):
    assert reg.block("nobody") == (False, False)


# ---------------------------------------------------------------- anti-replay (ts)
def test_older_signed_packet_is_stale(reg, make_party):
    a = make_party("A")
    admit(reg, a, ts=1000)
    assert admit(reg, a, ts=999).verdict == "stale"
    assert admit(reg, a, ts=1000).verdict == "ok"             # sama persis boleh (kiriman ulang sah)


def test_depart_rules(reg, make_party):
    a, other = make_party("A"), make_party("A")
    admit(reg, a, ts=1000)
    assert reg.depart("A", other.pk, 2000) is False           # kunci tidak sama
    assert reg.depart("A", "", 2000) is False
    assert reg.depart("A", a.pk, 500) is False                # lebih lama dari paket terakhir
    assert reg.get("A")["status"] == "online"
    assert reg.depart("A", a.pk, 2000) is True and reg.get("A")["status"] == "offline"
    assert reg.depart("A", a.pk, 2001) is False               # sudah offline: tidak ada perubahan
    assert reg.depart("ghost", a.pk, 2000) is False           # peer tak dikenal tidak dibuatkan entri
    assert reg.get("ghost") is None


def test_old_bye_cannot_override_newer_hello(reg, make_party):
    a = make_party("A")
    admit(reg, a, ts=2000)
    assert reg.depart("A", a.pk, 1500) is False and reg.get("A")["status"] == "online"


# ---------------------------------------------------------------- perubahan IP
def test_ip_change_without_roaming_needs_user_approval(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    r = admit(reg, a, ip="192.168.1.99", ts=1001)
    assert r.verdict == "ip_changed" and r.notify is True
    assert reg.get("A")["ip"] == IP and reg.get("A")["_pending_ip"] == "192.168.1.99"
    assert admit(reg, a, ip="192.168.1.99", ts=1002).notify is False
    assert reg.promote_pending_ip("A", "192.168.1.55") is False          # bukan yang ditampilkan ke user
    assert reg.promote_pending_ip("A", "192.168.1.99") is True
    assert reg.get("A")["ip"] == "192.168.1.99" and "_pending_ip" not in reg.get("A")


def test_returning_to_recorded_ip_clears_pending_ip(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    admit(reg, a, ip="192.168.1.99", ts=1001)
    admit(reg, a, ip=IP, ts=1002)
    assert "_pending_ip" not in reg.get("A")


def test_roaming_moves_ip_only_for_a_newer_packet(reg, make_party):
    a = make_party("A")
    admit(reg, a, ts=1000)
    assert admit(reg, a, ip="192.168.1.99", ts=1000, roaming=True).verdict == "stale"   # salinan lama
    assert reg.get("A")["ip"] == IP
    assert admit(reg, a, ip="192.168.1.99", ts=1001, roaming=True).verdict == "ok"
    assert reg.get("A")["ip"] == "192.168.1.99"


def test_ip_mismatch_touches_nothing_and_creates_no_peer(reg, make_party):
    a, stranger = make_party("A"), make_party("S")
    admit(reg, a, ts=1000)
    assert admit(reg, a, ts=1001, ip_mismatch=True).verdict == "ip_mismatch"
    assert reg.get("A")["_last_ts"] == 1000                   # state tidak berubah
    assert admit(reg, stranger, ip_mismatch=True).verdict == "ip_mismatch"
    assert reg.get("S") is None


def test_ip_mismatch_still_reports_key_conflicts(reg, make_party):
    a, evil = make_party("A"), make_party("A")
    admit(reg, a)
    assert admit(reg, evil, ts=2000, ip_mismatch=True).verdict == "conflict"


def test_roam_requires_known_unblocked_peer(reg, make_party):
    a = make_party("A")
    assert reg.roam("A", "1.2.3.4") is False
    admit(reg, a)
    assert reg.roam("A", IP) is False                          # IP sama: tidak ada perubahan
    assert reg.roam("A", "192.168.1.99") is True and reg.get("A")["ip"] == "192.168.1.99"


# ---------------------------------------------------------------- IP berpindah tangan (DHCP)
def test_new_peer_on_same_ip_expires_the_old_holder(reg, make_party):
    a, b = make_party("A"), make_party("B")
    admit(reg, a)
    admit(reg, b)                                              # B kini terbukti ada di IP yang sama
    assert reg.get("A")["ip_state"] == "expired" and reg.get("A")["status"] == "offline"
    assert reg.get("B")["ip_state"] == "verified"
    assert [pid for pid, _ in reg.keyed_peers_by_ip(IP)] == ["B"]
    assert reg.reachable_ip("A") is None and reg.reachable_ip("B") == IP
    assert reg.resolve_targets(["A", "B"]) == ([("B", IP)], ["A"])
    assert reg.peer_for_ip(IP) == "B"


def test_expired_peer_is_not_revived_by_a_late_reply(reg, make_party):
    a, b = make_party("A"), make_party("B")
    admit(reg, a)
    admit(reg, b)
    reg.mark_seen("A", "user-A", IP)
    assert reg.get("A")["status"] == "offline"


def test_expired_peer_recovers_when_it_is_seen_again(reg, make_party):
    a, b = make_party("A"), make_party("B")
    admit(reg, a)
    admit(reg, b)
    assert admit(reg, a, ip="192.168.1.20", ts=1001, roaming=True).verdict == "ok"
    assert reg.get("A")["ip_state"] == "verified" and reg.reachable_ip("A") == "192.168.1.20"


def test_keyed_peers_by_ip_prefers_online_then_recent(reg, make_party):
    a, b = make_party("A"), make_party("B")
    admit(reg, a)
    reg.peers["B"] = {"ip": IP, "xpk": b.xpk, "status": "offline", "last_seen": time.time() + 100}
    assert [pid for pid, _ in reg.keyed_peers_by_ip(IP)] == ["A", "B"]


def test_resolve_dedupes_and_skips_self_and_bad_ids(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    pairs, missing = reg.resolve_targets(["A", "A", "ME", None, 5, "ghost"], exclude_id="ME")
    assert pairs == [("A", IP)] and missing == ["ghost"]


# ---------------------------------------------------------------- batas banjir
def test_new_ids_from_one_ip_are_rate_limited(reg, make_party):
    parties = [make_party(f"P{i}") for i in range(peers_mod.NEW_PEERS_PER_IP + 2)]
    verdicts = [admit(reg, p, ip=IP).verdict for p in parties]
    assert verdicts[:peers_mod.NEW_PEERS_PER_IP] == ["ok"] * peers_mod.NEW_PEERS_PER_IP
    assert verdicts[peers_mod.NEW_PEERS_PER_IP:] == ["limited", "limited"]
    assert reg.get(parties[-1].id) is None
    assert admit(reg, parties[0], ip=IP, ts=1001).verdict == "ok"     # peer yang sudah ada tidak terdampak
    assert admit(reg, make_party("OTHER-IP"), ip="192.168.1.77").verdict == "ok"


def test_global_new_peer_limit(reg, make_party, monkeypatch):
    monkeypatch.setattr(peers_mod, "NEW_PEERS_GLOBAL", 2)
    results = [admit(reg, make_party(f"P{i}"), ip=f"192.168.1.{10 + i}").verdict for i in range(4)]
    assert results == ["ok", "ok", "limited", "limited"]


def test_max_peers_limit(reg, make_party, monkeypatch):
    monkeypatch.setattr(peers_mod, "MAX_PEERS", 2)
    results = [admit(reg, make_party(f"P{i}"), ip=f"192.168.1.{10 + i}").verdict for i in range(3)]
    assert results == ["ok", "ok", "limited"]


# ---------------------------------------------------------------- perkenalan sidik jari lewat grup
def test_group_fingerprint_blocks_an_impostor_taking_a_new_members_id(reg, make_party):
    inviter, newcomer, impostor = make_party("I"), make_party("N"), make_party("N")
    admit(reg, inviter, ip="192.168.1.5")
    assert reg.expect_fingerprints("I", {"N": fingerprint_hex(newcomer.pk)}) == []
    r = admit(reg, impostor, ip="192.168.1.6")
    assert r.verdict == "group_key_mismatch" and r.notify is True and reg.get("N") is None
    assert admit(reg, newcomer, ip="192.168.1.7").verdict == "ok"


def test_group_fingerprint_expectation_is_consumed_once_met(reg, make_party):
    inviter, newcomer = make_party("I"), make_party("N")
    admit(reg, inviter, ip="192.168.1.5")
    reg.expect_fingerprints("I", {"N": fingerprint_hex(newcomer.pk)})
    admit(reg, newcomer, ip="192.168.1.7")
    assert "N" not in reg._expected_fp


def test_group_fingerprint_reports_disagreement_about_a_known_peer(reg, make_party):
    inviter, known, other = make_party("I"), make_party("K"), make_party("K")
    admit(reg, inviter, ip="192.168.1.5")
    admit(reg, known, ip="192.168.1.6")
    assert reg.expect_fingerprints("I", {"K": fingerprint_hex(other.pk)}) == ["K"]
    assert reg.expect_fingerprints("I", {"K": fingerprint_hex(known.pk)}) == []


def test_group_fingerprint_ignores_invalid_entries(reg, make_party):
    inviter, newcomer = make_party("I"), make_party("N")
    admit(reg, inviter, ip="192.168.1.5")
    bad = {"N": "NOTHEX" * 6, "I": "0" * 32, "": "0" * 32, 5: "0" * 32, "X" * 65: "0" * 32, "Y": 5}
    assert reg.expect_fingerprints("I", bad) == []
    assert reg._expected_fp == {}
    assert reg.expect_fingerprints("I", "bukan dict") == []
    assert admit(reg, newcomer, ip="192.168.1.7").verdict == "ok"      # tanpa jaminan sah: TOFU biasa


def test_group_fingerprint_expires(reg, make_party):
    inviter, newcomer, other = make_party("I"), make_party("N"), make_party("N")
    admit(reg, inviter, ip="192.168.1.5")
    reg.expect_fingerprints("I", {"N": fingerprint_hex(newcomer.pk)}, ttl=-1.0)    # sudah kedaluwarsa
    assert admit(reg, other, ip="192.168.1.7").verdict == "ok"


# ---------------------------------------------------------------- peer baru yang belum berinteraksi
def test_idle_new_lifecycle(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    assert reg.is_idle_new("A") and reg.idle_new_ids() == ["A"]
    assert reg.remove_idle("A") is False                       # masih online
    reg.mark_offline("A")
    reg.mark_engaged(["A"])
    assert not reg.is_idle_new("A") and reg.remove_idle("A") is False
    b = make_party("B")
    admit(reg, b, ip="192.168.1.11")
    reg.mark_offline("B")
    assert reg.remove_idle("B") is True and reg.get("B") is None


def test_blocked_or_conflicted_peer_is_never_auto_removed(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    reg.mark_offline("A")
    reg.block("A")
    assert reg.remove_idle("A") is False and reg.get("A") is not None


# ---------------------------------------------------------------- simpan / muat
def test_state_survives_restart_without_in_memory_fields(tmp_path, make_party):
    path = str(tmp_path / "peers.json")
    first = PeerRegistry(path)
    a, b, evil = make_party("A"), make_party("B"), make_party("A")
    admit(first, a)
    admit(first, b, ip="192.168.1.11")
    admit(first, evil, ts=2000)                                # menghasilkan _pending_key (hanya memori)
    first.block("B")
    first.save(immediate=True)
    second = PeerRegistry(path)
    assert second.get("A")["pubkey"] == a.pk and second.get("A")["xpk"] == a.xpk
    assert second.get("A")["status"] == "unknown"              # tidak ada yang online sebelum terlihat lagi
    assert second.get("B")["blocked"] is True and second.get("B")["status"] == "offline"
    assert all(not k.startswith("_") for info in second.peers.values() for k in info)


def test_restart_keeps_tofu_so_a_changed_key_is_still_a_conflict(tmp_path, make_party):
    path = str(tmp_path / "peers.json")
    first = PeerRegistry(path)
    a, evil = make_party("A"), make_party("A")
    admit(first, a)
    first.save(immediate=True)
    second = PeerRegistry(path)
    assert admit(second, evil, ts=5000).verdict == "conflict"


def test_corrupt_file_is_quarantined_and_registry_starts_empty(tmp_path):
    path = tmp_path / "peers.json"
    path.write_bytes(b"\x00\xff bukan json sama sekali")
    registry = PeerRegistry(str(path))
    assert registry.peers == {}
    leftovers = [n for n in os.listdir(tmp_path) if "corrupt" in n.lower()]
    assert leftovers, "file rusak harus disimpan dengan nama .corrupt-..., bukan ditimpa/dihapus"
    assert not path.exists()


def test_unreadable_file_is_never_overwritten(tmp_path, make_party, monkeypatch):
    """Galat baca sementara (antivirus mengunci file) tidak boleh berujung menimpa peers.json dengan daftar kosong."""
    path = tmp_path / "peers.json"
    seed = PeerRegistry(str(path))
    admit(seed, make_party("A"))
    seed.save(immediate=True)
    original = path.read_bytes()

    def locked(*_a, **_k):
        raise PermissionError("dikunci antivirus")
    monkeypatch.setattr(peers_mod.vault, "read_file", locked)
    registry = PeerRegistry(str(path))
    assert registry._load_failed is True
    registry.save(immediate=True)
    assert path.read_bytes() == original


def test_remove_forgets_peer(reg, make_party):
    a = make_party("A")
    admit(reg, a)
    assert reg.remove("A") is True and reg.get("A") is None and reg.remove("A") is False


def test_invited_peer_marks_vpn_even_without_netmask_or_cgnat(reg, make_party):
    """Penerima hello dari invite link harus menandai pengirim sebagai VPN meskipun netmask kosong
    atau IP bukan 100.64.0.0/10 (sehingga pemberi link juga melihat badge VPN)."""
    reg._presence.lan_provider = lambda: ("192.168.1.5", "")
    peer = make_party("B")
    res = admit(reg, peer, ip="10.8.0.2", invited=True)
    assert res.verdict == "ok"
    assert reg.view()["B"]["is_vpn"] is True
    assert reg.get("B")["invite_ip"] == "10.8.0.2"


def test_invited_ip_change_promoted_keeps_vpn_badge(reg, make_party):
    """Peer lama yang terhubung ulang lewat invite link (roaming=False) tetap mendapat badge VPN
    setelah IP barunya diterima."""
    reg._presence.lan_provider = lambda: ("192.168.1.5", "255.255.255.0")
    peer = make_party("B")
    assert admit(reg, peer, ip="192.168.1.20").verdict == "ok"
    assert reg.view()["B"]["is_vpn"] is False

    res = admit(reg, peer, ip="10.8.0.2", ts=2000, roaming=False, invited=True)
    assert res.verdict == "ip_changed"
    assert reg.promote_pending_ip("B", "10.8.0.2") is True
    assert reg.view()["B"]["is_vpn"] is True
