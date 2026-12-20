"""GroupService (networking/groups.py): keanggotaan grup, pemeriksaan kehadiran, pembaruan anggota."""
import pytest

from networking.context import Callbacks, NodeContext
from networking.groups import GroupService
from networking.peers import PeerRegistry
from networking.shared import fingerprint_hex


class _Messaging:
    def __init__(self):
        self.sent = []

    def _send_to_peer(self, peer_id, payload, timeout=5.0):
        self.sent.append((peer_id, payload))
        return True


@pytest.fixture
def grp(tmp_path):
    events = {"presence": [], "members": [], "security": []}
    callbacks = Callbacks(
        on_group_presence=lambda info: events["presence"].append(info),
        on_group_members=lambda info: events["members"].append(info),
        on_security_event=lambda kind, pid, name: events["security"].append((kind, pid)),
    )
    ctx = NodeContext("saya", "ME", "192.168.1.2", "192.168.1.255", callbacks)
    ctx.group_lookup = lambda gid: {"members": ["ME", "ALICE", "BOB"]} if gid == "GROUP-1" else None
    registry = PeerRegistry(str(tmp_path / "peers.json"))
    messaging = _Messaging()
    service = GroupService(ctx, registry, messaging)
    service._submit = lambda fn, *args: fn(*args) or True          # jalankan langsung, tanpa thread
    service.events, service.messaging, service.registry, service.ctx_ = events, messaging, registry, ctx
    yield service
    service.stop()


def test_message_handlers_cover_the_group_control_packets(grp):
    assert set(grp.message_handlers()) == {"group_check", "group_ack", "group_update"}


# ---------------------------------------------------------------- _holds
def test_holds_returns_roster_only_for_members_of_a_group_we_hold(grp):
    assert grp._holds("GROUP-1", "ALICE") == ["ME", "ALICE", "BOB"]
    assert grp._holds("GROUP-1", "MALLORY") is None            # bukan anggota
    assert grp._holds("GROUP-2", "ALICE") is None              # grup yang tidak kita pegang


def test_holds_returns_a_copy(grp):
    roster = grp._holds("GROUP-1", "ALICE")
    roster.append("X")
    assert grp._holds("GROUP-1", "ALICE") == ["ME", "ALICE", "BOB"]


def test_holds_survives_missing_or_broken_lookup(grp):
    grp.ctx.group_lookup = None
    assert grp._holds("GROUP-1", "ALICE") is None
    def boom(_gid):
        raise RuntimeError("UI error")
    grp.ctx.group_lookup = boom
    assert grp._holds("GROUP-1", "ALICE") is None
    grp.ctx.group_lookup = lambda gid: {"members": None}
    assert grp._holds("GROUP-1", "ALICE") is None
    grp.ctx.group_lookup = lambda gid: {}
    assert grp._holds("GROUP-1", "ALICE") is None


# ---------------------------------------------------------------- group_check
def test_check_from_a_member_reports_presence_and_answers_in_group(grp):
    grp._on_check({"id": "ALICE", "group_id": "GROUP-1", "nonce": "n1", "members_ids": ["ALICE", "ME", "CAROL"]},
                  ("192.168.1.10", 1))
    assert grp.events["presence"] == [{"group_id": "GROUP-1", "id": "ALICE", "present": True}]
    assert grp.events["members"][0]["members_ids"] == ["ALICE", "ME", "CAROL"]
    assert grp.events["members"][0]["explicit"] is False
    (peer, ack), = grp.messaging.sent
    assert peer == "ALICE" and ack["type"] == "group_ack" and ack["in_group"] is True
    assert ack["nonce"] == "n1" and ack["members_ids"] == ["ME", "ALICE", "BOB"]


def test_check_from_a_non_member_learns_nothing_and_gets_no_roster(grp):
    grp._on_check({"id": "MALLORY", "group_id": "GROUP-1", "nonce": "n1", "members_ids": ["MALLORY"]}, ("1.2.3.4", 1))
    assert grp.events["presence"] == [] and grp.events["members"] == []
    (_peer, ack), = grp.messaging.sent
    assert ack["in_group"] is False and ack["members_ids"] == []      # daftar anggota tidak bocor ke orang luar


@pytest.mark.parametrize("packet", [
    {"id": "ALICE", "group_id": "BCAST-1", "nonce": "n"}, {"id": "ALICE", "group_id": "GROUP-1"},
    {"id": "ALICE", "group_id": "GROUP-1", "nonce": ""}, {"id": "ALICE", "group_id": None, "nonce": "n"},
])
def test_check_with_invalid_fields_is_ignored(grp, packet):
    grp._on_check(packet, ("192.168.1.10", 1))
    assert grp.messaging.sent == [] and grp.events["presence"] == []


# ---------------------------------------------------------------- group_ack
def test_ack_is_accepted_only_for_a_check_we_sent(grp):
    grp._pending[("GROUP-1", "ALICE")] = ("nonce-1", 0.0)
    grp._on_ack({"id": "ALICE", "group_id": "GROUP-1", "nonce": "WRONG", "in_group": True}, ("x", 1))
    assert grp.events["presence"] == [] and ("GROUP-1", "ALICE") in grp._pending
    grp._on_ack({"id": "BOB", "group_id": "GROUP-1", "nonce": "nonce-1", "in_group": True}, ("x", 1))
    assert grp.events["presence"] == []                                # nonce milik ALICE, bukan BOB
    grp._on_ack({"id": "ALICE", "group_id": "GROUP-1", "nonce": "nonce-1", "in_group": True,
                 "members_ids": ["ALICE", "ME"]}, ("x", 1))
    assert grp.events["presence"] == [{"group_id": "GROUP-1", "id": "ALICE", "present": True}]
    assert ("GROUP-1", "ALICE") not in grp._pending
    grp._on_ack({"id": "ALICE", "group_id": "GROUP-1", "nonce": "nonce-1", "in_group": True}, ("x", 1))
    assert len(grp.events["presence"]) == 1                            # ACK ganda diabaikan


def test_ack_saying_not_in_group_reports_absence_without_members(grp):
    grp._pending[("GROUP-1", "ALICE")] = ("n", 0.0)
    grp._on_ack({"id": "ALICE", "group_id": "GROUP-1", "nonce": "n", "in_group": False,
                 "members_ids": ["EVIL"]}, ("x", 1))
    assert grp.events["presence"] == [{"group_id": "GROUP-1", "id": "ALICE", "present": False}]
    assert grp.events["members"] == [{"group_id": "GROUP-1", "id": "ALICE",
                                      "members_ids": [], "explicit": False, "not_in_group": True}]


# ---------------------------------------------------------------- group_update
def test_update_from_a_member_reports_members_as_explicit(grp):
    grp._on_update({"id": "ALICE", "group_id": "GROUP-1", "members_ids": ["ME", "ALICE", "BOB", "CAROL"]}, ("x", 1))
    assert grp.events["members"] == [{"group_id": "GROUP-1", "id": "ALICE",
                                      "members_ids": ["ME", "ALICE", "BOB", "CAROL"], "explicit": True}]


@pytest.mark.parametrize("packet", [
    {"id": "ALICE", "group_id": "BCAST-1", "members_ids": ["ME"]},
    {"id": "ALICE", "group_id": "GROUP-1", "members_ids": []},
    {"id": "ALICE", "group_id": "GROUP-1", "members_ids": "ME"},
    {"id": "ALICE", "group_id": "GROUP-1", "members_ids": [None]},
    {"id": "ALICE", "group_id": "GROUP-1"},
])
def test_update_with_invalid_fields_is_ignored(grp, packet):
    grp._on_update(packet, ("x", 1))
    assert grp.events["members"] == []


def test_fingerprint_vouching_is_only_trusted_from_group_members(grp, make_party):
    """Penjamin harus anggota grup yang kita pegang; peer iseng tidak bisa memasang jaminan palsu."""
    victim, fake = make_party("NEW"), make_party("NEW")
    grp._on_update({"id": "MALLORY", "group_id": "GROUP-1", "members_ids": ["ME", "NEW"],
                    "members_fp": {"NEW": fingerprint_hex(fake.pk)}}, ("x", 1))
    assert grp.registry._expected_fp == {}                              # ditolak: MALLORY bukan anggota
    grp._on_update({"id": "ALICE", "group_id": "GROUP-1", "members_ids": ["ME", "NEW"],
                    "members_fp": {"NEW": fingerprint_hex(victim.pk)}}, ("x", 1))
    assert "NEW" in grp.registry._expected_fp


# ---------------------------------------------------------------- send_update
def test_send_update_includes_fingerprints_of_trusted_members_and_skips_self(grp, make_party):
    alice = make_party("ALICE")
    grp.registry.admit("ALICE", "alice", "192.168.1.10", pk=alice.pk, ts=1, xpk=alice.xpk)
    grp.send_update("GROUP-1", ["ME", "ALICE", "ALICE", "BOB"], ["ALICE", "ME", "ALICE", "BOB"])
    targets = [peer for peer, _p in grp.messaging.sent]
    assert targets == ["ALICE", "BOB"]                                   # tanpa ME, tanpa duplikat
    payload = grp.messaging.sent[0][1]
    assert payload["type"] == "group_update" and payload["members_ids"] == ["ME", "ALICE", "BOB"]
    assert payload["members_fp"] == {"ALICE": fingerprint_hex(alice.pk)}   # BOB belum dikenal: tanpa jaminan
