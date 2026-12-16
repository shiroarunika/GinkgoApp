"""MessageService (networking/messaging.py): verifikasi pengirim, routing paket, anti-duplikat, ACK, penanganan paket grup.

Tidak ada jaringan sungguhan: pool pengirim diganti perekam, dan pengirim diwakili PeerRegistry nyata."""
import time

import pytest

from networking import messaging
from networking.context import Callbacks, NodeContext
from networking.messaging import (MessageService, _GROUP_SENDER_FIELD, _INTERACTION_TYPES, _Outgoing,
                                  _PendingAck)
from networking.peers import PeerRegistry
from networking.sanitize import MAX_ID_LEN, MAX_TEXT_LEN

PEER_IP = "192.168.1.10"
ADDR = (PEER_IP, 50000)


class Env:
    """Satu MessageService + registry + perekam callback."""

    def __init__(self, tmp_path, monkeypatch):
        self.security, self.statuses, self.messages, self.group_msgs = [], [], [], []
        self.group_invites, self.typing, self.moved = [], [], []
        callbacks = Callbacks(
            on_security_event=lambda kind, pid, name: self.security.append((kind, pid)),
            on_message_status=lambda msg_id, status: self.statuses.append((msg_id, status)),
            on_message=lambda sid, text, **kw: self.messages.append((sid, text, kw)),
            on_group_message=lambda info: self.group_msgs.append(info),
            on_group_invite=lambda info: self.group_invites.append(info),
            on_typing=lambda pid, active: self.typing.append((pid, active)),
            on_peer_status_changed=lambda pid, status: self.moved.append((pid, status)),
        )
        self.ctx = NodeContext("saya", "ME", "192.168.1.2", "192.168.1.255", callbacks)
        self.registry = PeerRegistry(str(tmp_path / "peers.json"))
        self.svc = MessageService(self.ctx, self.registry)
        self.submitted = []
        self.svc._submit = lambda pool, fn, *args: self.submitted.append((fn.__name__, args)) or True
        self.svc._lane_done = lambda *_a, **_k: None
        monkeypatch.setattr(messaging, "require_signed_discovery", lambda: True)
        monkeypatch.setattr(messaging, "allow_ip_roaming", lambda: False)

    def add_peer(self, party, ip=PEER_IP):
        self.registry.admit(party.id, f"user-{party.id}", ip, pk=party.pk, ts=1000, xpk=party.xpk)
        return party

    def acks(self):
        return [args for name, args in self.submitted if name == "_send_ack"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    yield e
    e.svc.stop()


@pytest.fixture
def alice(env, make_party):
    return env.add_peer(make_party("ALICE"))


# ---------------------------------------------------------------- struktur: tiap handler wajib diverifikasi
def test_every_registered_packet_type_has_sender_verification(env, tmp_path):
    """Tipe paket yang punya handler tetapi TIDAK ada di _GROUP_SENDER_FIELD akan dilewatkan _dispatch
    tanpa verifikasi pengirim sama sekali. Tes ini memaksa setiap tipe baru (mis. 'group_sender_key')
    didaftarkan di peta itu."""
    from networking.file_transfer import FileTransferService
    from networking.groups import GroupService
    from networking.presence import PresenceService
    handlers = dict(env.svc._handlers)
    for service in (FileTransferService(env.ctx, env.registry), PresenceService(env.ctx, env.registry),
                    GroupService(env.ctx, env.registry, env.svc)):
        handlers.update(service.message_handlers())
    assert handlers, "tidak ada handler terdaftar?"
    assert sorted(set(handlers) - set(_GROUP_SENDER_FIELD)) == []


def test_interaction_types_are_all_known_packet_types():
    assert _INTERACTION_TYPES <= set(_GROUP_SENDER_FIELD)


def test_duplicate_handler_registration_is_refused(env):
    env.svc.register_handler("custom", lambda p, a: None)
    with pytest.raises(ValueError):
        env.svc.register_handler("custom", lambda p, a: None)
    with pytest.raises(ValueError):
        env.svc.register_handler("message", lambda p, a: None)


# ---------------------------------------------------------------- _verify_sender
@pytest.mark.parametrize("claimed", [None, "", 5, b"x", ["a"], "x" * (MAX_ID_LEN + 1)])
def test_verify_rejects_malformed_ids(env, claimed):
    assert env.svc._verify_sender(claimed, ADDR, "message") is None


def test_verify_rejects_our_own_id(env):
    assert env.svc._verify_sender("ME", ADDR, "message") is None


def test_verify_rejects_unknown_peer(env):
    assert env.svc._verify_sender("GHOST", ADDR, "message") is None


def test_verify_accepts_known_peer_from_its_ip(env, alice):
    assert env.svc._verify_sender("ALICE", ADDR, "message") == "ALICE"


def test_verify_drops_blocked_peer_silently(env, alice):
    env.registry.block("ALICE")
    assert env.svc._verify_sender("ALICE", ADDR, "message") is None
    assert env.security == []


def test_verify_requires_trusted_key_when_signatures_required(env):
    env.registry.admit("OLD", "old", PEER_IP, pk=None, ts=None)        # peer lama tanpa tanda tangan
    assert env.svc._verify_sender("OLD", ADDR, "message") is None


def test_verify_allows_unverified_peer_when_policy_is_relaxed(env, monkeypatch):
    monkeypatch.setattr(messaging, "require_signed_discovery", lambda: False)
    env.registry.admit("OLD", "old", PEER_IP, pk=None, ts=None)
    assert env.svc._verify_sender("OLD", ADDR, "message") == "OLD"


def test_verify_drops_ip_mismatch_and_reports_it(env, alice):
    assert env.svc._verify_sender("ALICE", ("192.168.1.99", 1), "message") is None
    assert env.security == [("sender_mismatch", "ALICE")]
    assert env.registry.get("ALICE")["ip"] == PEER_IP                   # IP tercatat tidak bergeser


def test_verify_with_roaming_moves_ip_only_when_identity_is_proven(env, alice, monkeypatch):
    monkeypatch.setattr(messaging, "allow_ip_roaming", lambda: True)
    new = ("192.168.1.99", 1)
    assert env.svc._verify_sender("ALICE", new, "message", authed_id=None) is None       # belum terbukti
    assert env.svc._verify_sender("ALICE", new, "message", authed_id="BOB") is None      # dibuktikan orang lain
    assert env.registry.get("ALICE")["ip"] == PEER_IP
    assert env.svc._verify_sender("ALICE", new, "message", authed_id="ALICE") == "ALICE"
    assert env.registry.get("ALICE")["ip"] == "192.168.1.99"
    assert env.moved and env.moved[-1][0] == "ALICE"


# ---------------------------------------------------------------- _dispatch
def _record(env, msg_type):
    seen = []
    env.svc._handlers[msg_type] = lambda packet, addr: seen.append((dict(packet), addr))
    return seen


def test_dispatch_ignores_non_dict_and_unknown_types(env, alice):
    seen = _record(env, "message")
    for bad in (None, "x", 5, [1], b"{}"):
        env.svc._dispatch(bad, ADDR)
    env.svc._dispatch({"type": "no-such-type", "id": "ALICE"}, ADDR)
    env.svc._dispatch({"id": "ALICE"}, ADDR)
    assert seen == []


@pytest.mark.xfail(strict=True, raises=TypeError,
                   reason="Temuan kecil: 'type' bertipe list/dict membuat _dispatch melempar TypeError (unhashable) "
                          "saat mencari handler. Ditangkap oleh `except Exception` di _handle_connection dan hanya "
                          "tercatat sebagai ERROR, dan pengirimnya harus peer yang sudah terautentikasi, jadi "
                          "dampaknya sebatas noise log. Perbaikan: `if not isinstance(msg_type, str): return` sebelum "
                          "self._handlers.get(...). Setelah diperbaiki, hapus penanda xfail ini.")
@pytest.mark.parametrize("bad_type", [["message"], {"t": 1}])
def test_dispatch_ignores_unhashable_packet_type(env, alice, bad_type):
    env.svc._dispatch({"type": bad_type, "id": "ALICE"}, ADDR)


def test_dispatch_passes_verified_packet_to_handler(env, alice):
    seen = _record(env, "message")
    env.svc._dispatch({"type": "message", "id": "ALICE", "text": "hi"}, ADDR, authed_id="ALICE")
    assert seen == [({"type": "message", "id": "ALICE", "text": "hi"}, ADDR)]


def test_dispatch_drops_packet_claiming_a_different_id_than_the_key_owner(env, alice, make_party):
    env.add_peer(make_party("BOB"), ip="192.168.1.11")
    seen = _record(env, "message")
    env.svc._dispatch({"type": "message", "id": "BOB", "text": "aku Bob"}, ADDR, authed_id="ALICE")
    assert seen == [] and env.security == [("sender_mismatch", "ALICE")]


def test_dispatch_drops_packet_from_unknown_or_wrong_ip(env, alice):
    seen = _record(env, "message")
    env.svc._dispatch({"type": "message", "id": "GHOST", "text": "x"}, ADDR)
    env.svc._dispatch({"type": "message", "id": "ALICE", "text": "x"}, ("192.168.1.99", 1))
    assert seen == []


def test_dispatch_group_invite_verifies_sender_id_field(env, alice):
    seen = _record(env, "group_invite")
    env.svc._dispatch({"type": "group_invite", "sender_id": "GHOST", "id": "ALICE"}, ADDR)
    assert seen == []
    env.svc._dispatch({"type": "group_invite", "sender_id": "ALICE", "id": "GHOST"}, ADDR)
    assert seen and seen[0][0]["id"] == "ALICE" and seen[0][0]["sender_id"] == "ALICE"


def test_dispatch_overwrites_inner_id_with_the_verified_one(env, alice):
    seen = _record(env, "ping")
    env.svc._dispatch({"type": "ping", "id": "ALICE", "nonce": "n"}, ADDR)
    assert seen[0][0]["id"] == "ALICE"


@pytest.mark.parametrize("msg_type, extra, engaged", [
    ("message", {}, True), ("group_message", {}, True),
    ("file_offer", {}, True), ("file_offer", {"is_pp": True}, False),    # foto profil otomatis bukan interaksi
    ("ping", {}, False), ("typing", {}, False), ("message_ack", {}, False),
])
def test_dispatch_marks_engagement_only_for_real_interaction(env, alice, msg_type, extra, engaged):
    _record(env, msg_type)
    assert env.registry.is_idle_new("ALICE")
    env.svc._dispatch({"type": msg_type, "id": "ALICE", **extra}, ADDR)
    assert env.registry.is_idle_new("ALICE") is (not engaged)


def test_urgent_ping_from_an_old_peer_is_ignored_and_does_not_count_as_interaction(env, alice):
    """Fitur Urgent Ping sudah dihapus: peer versi lama yang masih mengirimnya tidak memunculkan apa pun."""
    assert env.registry.is_idle_new("ALICE")
    env.svc._dispatch({"type": "urgent_ping", "id": "ALICE", "text": "URGENT PING!"}, ADDR)
    assert env.messages == []
    assert env.registry.is_idle_new("ALICE")                 # bukan interaksi: peer tetap dianggap baru/idle
    assert not hasattr(env.svc, "send_urgent_ping")


# ---------------------------------------------------------------- anti-duplikat
def test_begin_incoming_state_machine(env):
    s = env.svc
    assert s._begin_incoming("A", "m1") == "new"
    assert s._begin_incoming("A", "m1") == "busy"            # salinan lain sedang diproses
    s._finish_incoming("A", "m1", delivered=True)
    assert s._begin_incoming("A", "m1") == "duplicate"
    assert s._begin_incoming("B", "m1") == "new"             # id pesan sama dari pengirim lain: berbeda
    s._finish_incoming("B", "m1", delivered=False)
    assert s._begin_incoming("B", "m1") == "new"             # gagal diserahkan: kiriman ulang boleh mencoba lagi


def test_dedup_entries_expire(env):
    s = env.svc
    s._begin_incoming("A", "m1")
    s._finish_incoming("A", "m1", True)
    s._incoming_seen[("A", "m1")] = time.monotonic() - messaging.INCOMING_DEDUP_SECONDS - 1
    assert s._begin_incoming("A", "m1") == "new"


def test_dedup_memory_is_bounded(env, monkeypatch):
    monkeypatch.setattr(messaging, "INCOMING_DEDUP_MAX", 5)
    for i in range(50):
        env.svc._begin_incoming("A", f"m{i}")
        env.svc._finish_incoming("A", f"m{i}", True)
    assert len(env.svc._incoming_seen) <= 6


def test_deliver_incoming_acks_after_delivery_and_dedupes_resends(env):
    delivered = []
    env.svc._deliver_incoming("ALICE", "m1", PEER_IP, lambda: delivered.append(1))
    env.svc._deliver_incoming("ALICE", "m1", PEER_IP, lambda: delivered.append(2))      # kiriman ulang
    assert delivered == [1]                                    # UI hanya sekali
    assert env.acks() == [(PEER_IP, "m1", "ALICE")] * 2        # tapi tetap di-ACK (ACK pertama mungkin hilang)


def test_deliver_incoming_does_not_ack_when_delivery_fails_and_allows_retry(env):
    def boom():
        raise RuntimeError("UI gagal")
    with pytest.raises(RuntimeError):
        env.svc._deliver_incoming("ALICE", "m1", PEER_IP, boom)
    assert env.acks() == []
    ok = []
    env.svc._deliver_incoming("ALICE", "m1", PEER_IP, lambda: ok.append(1))
    assert ok == [1] and len(env.acks()) == 1


def test_deliver_incoming_without_msg_id_delivers_but_never_acks(env):
    delivered = []
    env.svc._deliver_incoming("ALICE", None, PEER_IP, lambda: delivered.append(1))
    env.svc._deliver_incoming("ALICE", None, PEER_IP, lambda: delivered.append(2))
    assert delivered == [1, 2] and env.acks() == []


def test_deliver_incoming_ignores_copy_that_is_still_being_processed(env):
    env.svc._begin_incoming("ALICE", "m1")                    # salinan pertama belum selesai
    delivered = []
    env.svc._deliver_incoming("ALICE", "m1", PEER_IP, lambda: delivered.append(1))
    assert delivered == [] and env.acks() == []


# ---------------------------------------------------------------- _on_message
def test_on_message_delivers_clean_text_and_acks(env):
    env.svc._on_message({"id": "ALICE", "text": "halo", "msg_id": "m1",
                         "reply_to": {"msg_id": "m0", "preview": "p", "evil": "x"}}, ADDR)
    sender, text, kw = env.messages[0]
    assert (sender, text, kw["msg_id"]) == ("ALICE", "halo", "m1")
    assert kw["reply_to"] == {"msg_id": "m0", "sender_id": "", "sender_name": "", "preview": "p"}
    assert env.acks() == [(PEER_IP, "m1", "ALICE")]


@pytest.mark.parametrize("text", [None, 5, b"x", ["a"], {"t": 1}])
def test_on_message_drops_non_string_text(env, text):
    env.svc._on_message({"id": "ALICE", "text": text, "msg_id": "m1"}, ADDR)
    assert env.messages == [] and env.acks() == []


def test_on_message_truncates_huge_text_and_long_msg_id(env):
    env.svc._on_message({"id": "ALICE", "text": "x" * (MAX_TEXT_LEN * 3), "msg_id": "m" * 500}, ADDR)
    _sender, text, kw = env.messages[0]
    assert len(text) == MAX_TEXT_LEN and len(kw["msg_id"]) == MAX_ID_LEN


# ---------------------------------------------------------------- _on_message_ack
def _pending(env, peer="ALICE", msg_id="m1", ip=PEER_IP, kind="private"):
    item = _Outgoing(msg_id, {"type": "message"}, kind)
    env.svc._pending_acks[(msg_id, peer)] = _PendingAck(ip, time.monotonic(), item)
    return item


def test_ack_from_the_right_peer_and_ip_marks_delivered_once(env):
    _pending(env)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ADDR)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ADDR)      # ACK ganda
    assert env.statuses == [("m1", "delivered")]


def test_ack_from_a_different_ip_is_ignored_without_roaming(env):
    _pending(env)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ("192.168.1.99", 1))
    assert env.statuses == [] and ("m1", "ALICE") in env.svc._pending_acks


def test_ack_from_a_different_ip_is_accepted_with_roaming(env, monkeypatch):
    monkeypatch.setattr(messaging, "allow_ip_roaming", lambda: True)
    _pending(env)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ("192.168.1.99", 1))
    assert env.statuses == [("m1", "delivered")]


def test_ack_from_another_peer_cannot_confirm_someone_elses_message(env):
    _pending(env, peer="ALICE")
    env.svc._on_message_ack({"id": "BOB", "msg_id": "m1"}, ADDR)       # Bob kebetulan memakai IP yang sama
    assert env.statuses == [] and ("m1", "ALICE") in env.svc._pending_acks


@pytest.mark.parametrize("msg_id", [None, "", 5, ["m1"]])
def test_ack_without_valid_msg_id_is_ignored(env, msg_id):
    _pending(env)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": msg_id}, ADDR)
    assert env.statuses == []


def test_late_ack_upgrades_failed_to_delivered_within_grace(env):
    item = _Outgoing("m1", {}, "private")
    env.svc._late_failed[("m1", "ALICE")] = (PEER_IP, time.monotonic(), item)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ADDR)
    assert env.statuses == [("m1", "delivered")]


def test_late_ack_after_grace_is_ignored(env):
    item = _Outgoing("m1", {}, "private")
    env.svc._late_failed[("m1", "ALICE")] = (PEER_IP, time.monotonic() - messaging.LATE_ACK_GRACE_SECONDS - 5, item)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ADDR)
    assert env.statuses == []


def test_late_ack_from_wrong_ip_is_ignored(env):
    item = _Outgoing("m1", {}, "private")
    env.svc._late_failed[("m1", "ALICE")] = (PEER_IP, time.monotonic(), item)
    env.svc._on_message_ack({"id": "ALICE", "msg_id": "m1"}, ("192.168.1.99", 1))
    assert env.statuses == []


# ---------------------------------------------------------------- typing
def test_typing_start_is_rate_limited_but_stop_always_passes(env):
    for _ in range(5):
        env.svc._on_typing({"id": "ALICE", "state": "start"}, ADDR)
    assert env.typing == [("ALICE", True)]
    env.svc._on_typing({"id": "ALICE", "state": "stop"}, ADDR)
    env.svc._on_typing({"id": "ALICE", "state": "start"}, ADDR)           # setelah stop boleh langsung start
    assert env.typing == [("ALICE", True), ("ALICE", False), ("ALICE", True)]


@pytest.mark.parametrize("state", [None, "", "START", "typing", 1, ["start"]])
def test_typing_rejects_unknown_states(env, state):
    env.svc._on_typing({"id": "ALICE", "state": state}, ADDR)
    assert env.typing == []


# ---------------------------------------------------------------- ping
def test_ping_replies_with_pong_to_verified_peer_only_with_nonce(env):
    env.svc._on_ping({"id": "ALICE", "nonce": "n1"}, ADDR)
    env.svc._on_ping({"id": "ALICE"}, ADDR)
    env.svc._on_ping({"id": "ALICE", "nonce": ""}, ADDR)
    assert [(n, a) for n, a in env.submitted if n == "_send_pong"] == [("_send_pong", (PEER_IP, "n1", "ALICE"))]


# ---------------------------------------------------------------- grup
@pytest.mark.parametrize("gid", [None, "", "BCAST-1", "BROADCAST-ALL", "group-1", "GROUP-", "GROUP-a b", 5])
def test_group_message_with_bad_group_id_is_dropped(env, gid):
    env.svc._on_group_message({"id": "ALICE", "group_id": gid, "text": "x", "msg_id": "m1"}, ADDR)
    assert env.group_msgs == [] and env.acks() == []


def test_group_message_with_non_string_text_is_dropped(env):
    env.svc._on_group_message({"id": "ALICE", "group_id": "GROUP-1", "text": None, "msg_id": "m1"}, ADDR)
    assert env.group_msgs == []


def test_group_message_is_delivered_and_acked(env):
    env.svc._on_group_message({"id": "ALICE", "group_id": "GROUP-1", "text": "halo", "msg_id": "m1"}, ADDR)
    assert env.group_msgs == [{"group_id": "GROUP-1", "id": "ALICE", "text": "halo", "msg_id": "m1",
                               "reply_to": None}]
    assert env.acks() == [(PEER_IP, "m1", "ALICE")]


@pytest.mark.xfail(strict=True, reason="TEMUAN REVIEW (bukan celah yang bisa dieksploitasi sendirian): lapisan jaringan "
                                       "meng-ACK pesan grup tanpa memeriksa bahwa pengirim anggota grup yang kita "
                                       "pegang; pemeriksaan itu baru dilakukan UI SESUDAH ACK terkirim. Pengirim non-anggota "
                                       "melihat status 'delivered' untuk pesan yang dibuang. Bandingkan file_offer yang "
                                       "memeriksa keanggotaan di lapisan jaringan. Setelah _on_group_message memakai "
                                       "GroupService._holds, hapus penanda xfail ini.")
def test_group_message_from_non_member_is_not_acked(env):
    env.ctx.group_lookup = lambda gid: {"members": ["ME", "BOB"]}       # ALICE bukan anggota
    env.svc._on_group_message({"id": "ALICE", "group_id": "GROUP-1", "text": "x", "msg_id": "m1"}, ADDR)
    assert env.group_msgs == [] and env.acks() == []


def test_group_invite_requires_inviter_membership_and_us_in_the_list(env):
    inv = {"id": "ALICE", "group_id": "GROUP-1", "group_name": "Tim", "members_ids": ["ALICE", "ME"]}
    env.svc._on_group_invite(dict(inv), ADDR)
    assert len(env.group_invites) == 1
    got = env.group_invites[0]
    assert {k: got[k] for k in ("group_id", "group_name", "members_ids", "sender_id")} == {
        "group_id": "GROUP-1", "group_name": "Tim", "members_ids": ["ALICE", "ME"], "sender_id": "ALICE",
    }
    assert got["group_type"] == "temporary" and got["admin_id"] == ""
    env.group_invites.clear()
    env.svc._on_group_invite({**inv, "members_ids": ["BOB", "ME"]}, ADDR)           # pengundang bukan anggota
    env.svc._on_group_invite({**inv, "members_ids": ["ALICE", "BOB"]}, ADDR)         # bukan untuk kita
    env.svc._on_group_invite({**inv, "members_ids": []}, ADDR)
    env.svc._on_group_invite({**inv, "members_ids": "ALICE"}, ADDR)
    env.svc._on_group_invite({**inv, "group_id": "BCAST-1"}, ADDR)
    assert env.group_invites == []


def test_group_invite_cleans_the_name(env):
    base = {"id": "ALICE", "group_id": "GROUP-1", "members_ids": ["ALICE", "ME"]}
    env.svc._on_group_invite({**base, "group_name": "   "}, ADDR)
    env.svc._on_group_invite({**base, "group_name": 12345}, ADDR)
    env.svc._on_group_invite({**base, "group_name": "n" * 1000}, ADDR)
    assert [i["group_name"] for i in env.group_invites] == ["Group", "Group", "n" * messaging.MAX_NAME_LEN]


def test_group_invite_reports_key_disagreement(env, make_party):
    env.add_peer(make_party("ALICE"))
    env.add_peer(make_party("K"), "192.168.1.11")
    other = make_party("K")                                  # kunci lain yang diklaim pengundang untuk id K
    from networking.shared import fingerprint_hex
    env.svc._on_group_invite({"id": "ALICE", "group_id": "GROUP-1", "members_ids": ["ALICE", "ME", "K"],
                              "members_fp": {"K": fingerprint_hex(other.pk)}}, ADDR)
    assert ("group_key_mismatch", "K") in env.security


def test_group_leave_reports_the_verified_sender_only(env):
    left = []
    env.ctx.callbacks.on_group_leave = lambda info: left.append(info)
    env.svc._on_group_leave({"id": "ALICE", "group_id": "GROUP-1", "leaver_ip": "10.0.0.99", "leaver": "BOB"}, ADDR)
    env.svc._on_group_leave({"id": "ALICE", "group_id": "nope"}, ADDR)
    assert left == [{"group_id": "GROUP-1", "id": "ALICE"}]            # tidak bisa mengeluarkan orang lain
