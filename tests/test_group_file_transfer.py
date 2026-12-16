r"""Kirim file ke GRUP dan batas waktu tawaran (sampai 1 jam).

Bagian 1 menguji potongan kecil: batas waktu, validasi tawaran grup di penerima, teks status "Offered"
di bubble pengirim, dan kedaluwarsa tawaran di UI penerima.
Bagian 2 menjalankan satu pengirim dan dua penerima di dalam satu proses: tawaran, jawaban, dan hasil
dioper langsung antar service, sedangkan data file lewat soket TCP asli di loopback (127.0.0.x).
Yang DITIRU di bagian 2: enkripsi (sealer/opener palsu) dan jalur paket pesan. Yang TIDAK diuji di sini:
jaringan LAN sungguhan, discovery, dan UI penuh. Itu tetap perlu dicoba di dua PC.
"""
import os
import socket
import threading
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from config import reader as configreader
from networking import ft_helpers, ft_offers, ft_receiver, ft_sender
from networking.cipher import PREFIX_LEN, TAG_LEN
from networking.context import Callbacks, NodeContext
from networking.file_transfer import FileTransferService
from networking.peers import PeerRegistry


def wait_for(condition, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


# ----------------------------------------------------------------------
# Bagian 1: batas waktu dan validasi

def test_clamp_approval_timeout_keeps_values_between_5_seconds_and_1_hour():
    clamp = ft_helpers.clamp_approval_timeout
    assert (ft_helpers.MIN_APPROVAL_TIMEOUT, ft_helpers.MAX_APPROVAL_TIMEOUT) == (5, 3600)
    assert clamp(60) == 60 and clamp("90") == 90 and clamp(3600) == 3600
    assert clamp(1) == 5 and clamp(0) == 5 and clamp(-10) == 5
    assert clamp(999999) == 3600
    assert clamp(None) is None and clamp("abc") is None and clamp([], default=7) == 7


def test_receiver_keeps_an_offer_longer_than_the_longest_allowed_wait():
    assert ft_helpers.OFFER_TTL > ft_helpers.MAX_APPROVAL_TIMEOUT       # tawaran sah tidak terbuang lebih awal


def test_settings_page_range_matches_the_network_limits():
    from ui.pages.data import TIMEOUT_RANGE
    assert TIMEOUT_RANGE == (ft_helpers.MIN_APPROVAL_TIMEOUT, ft_helpers.MAX_APPROVAL_TIMEOUT)


@pytest.mark.parametrize("configured, expected", [(60, 60), (3600, 3600), (99999, 3600), (1, 5)])
def test_sender_waits_as_long_as_configured_but_never_more_than_an_hour(monkeypatch, configured, expected):
    monkeypatch.setattr(configreader, "file_approval_timeout", configured)
    assert ft_sender.FileSender.approval_timeout() == expected


def _service(tmp_path, my_id, ip, group_members=None, **callbacks):
    cb = Callbacks(**callbacks)
    ctx = NodeContext(my_id.lower(), my_id, ip, "127.255.255.255", cb)
    if group_members is not None:
        ctx.group_lookup = lambda gid: ({"members": list(group_members)} if gid == "GROUP-1" else None)
    return FileTransferService(ctx, PeerRegistry(str(tmp_path / f"{my_id}_peers.json")))


def _group_offer(**extra):
    return {"id": "SENDER", "transfer_id": "tx1", "name": "report.dat", "size": 100,
            "is_group": True, "group_id": "GROUP-1", **extra}


def test_group_offer_from_a_member_reaches_the_ui_with_the_senders_deadline(tmp_path):
    got = []
    svc = _service(tmp_path, "R1", "127.0.0.2", group_members=["SENDER", "R1"],
                   on_file_offer=lambda sid, pkt: got.append((sid, pkt)))
    svc._offers.on_file_offer(_group_offer(approval_timeout=3600), ("127.0.0.1", 50000))
    assert len(got) == 1 and got[0][0] == "SENDER"
    assert got[0][1]["is_group"] is True and got[0][1]["group_id"] == "GROUP-1"
    assert got[0][1]["approval_timeout"] == 3600


@pytest.mark.parametrize("sent, expected", [(90000, 3600), (2, 5), ("120", 120), ("abc", None), (None, None)])
def test_the_senders_deadline_is_sanitized_before_it_reaches_the_ui(tmp_path, sent, expected):
    got = []
    svc = _service(tmp_path, "R1", "127.0.0.2", group_members=["SENDER", "R1"],
                   on_file_offer=lambda sid, pkt: got.append(pkt))
    pkt = _group_offer()
    if sent is not None:
        pkt["approval_timeout"] = sent
    svc._offers.on_file_offer(pkt, ("127.0.0.1", 50000))
    assert got[0]["approval_timeout"] == expected


@pytest.mark.parametrize("members", [["R1"], None])             # pengirim bukan anggota / grup tidak dikenal di PC ini
def test_group_offer_from_a_stranger_is_ignored(tmp_path, members):
    got = []
    svc = _service(tmp_path, "R1", "127.0.0.2", group_members=members,
                   on_file_offer=lambda sid, pkt: got.append(pkt))
    if members is None:
        svc.ctx.group_lookup = None
    svc._offers.on_file_offer(_group_offer(), ("127.0.0.1", 50000))
    assert got == [] and svc.pending_transfers == {} and svc._offers._offered == {}


def test_offer_payload_announces_the_deadline_and_the_sender_waits_for_the_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(configreader, "file_approval_timeout", 3600)
    svc = _service(tmp_path, "SENDER", "127.0.0.1")
    sent = []

    def fake_send(ip, port, payload, timeout=5.0, peer_id=None):
        sent.append(payload)
        svc._offers.on_file_accept({"id": "R1", "transfer_id": payload["transfer_id"]}, ("127.0.0.2", 5000))
        return True
    monkeypatch.setattr(ft_sender, "_send_framed_tcp", fake_send)
    payload = {"type": "file_offer", "id": "SENDER", "name": "a.dat", "size": 1, "transfer_id": "t9"}
    assert svc._sender.offer_and_wait("127.0.0.2", payload, "t9", "R1") == "accepted"
    assert sent[0]["approval_timeout"] == 3600


# ----------------------------------------------------------------------
# Bagian 1b: tampilan (Qt)

pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _bubble(qapp, **msg):
    from ui.chat.bubble import ChatBubble
    base = {"type": "file", "sender": "me", "content": "", "timestamp": "10:00", "file_name": "report.dat",
            "file_size": 2048, "file_done": 0, "transfer_id": "t1"}
    return ChatBubble({**base, **msg}, False, None, "GROUP-1", 500)


def test_sender_bubble_says_offered_while_waiting_and_shows_no_busy_bar(qapp):
    bubble = _bubble(qapp, is_me=True, file_state="waiting")
    text = bubble._file["state"].text()
    assert "Offered" in text and "waiting for receiver" in text and "Sending" not in text
    assert bubble._file["bar"].isHidden() and bubble._file["offer_box"].isHidden()    # tombol Accept/Reject hanya untuk penerima


def test_sender_bubble_switches_to_sending_once_bytes_flow(qapp):
    bubble = _bubble(qapp, is_me=True, file_state="transferring", file_done=1024)
    assert bubble._file["state"].text().startswith("Sending...") and not bubble._file["bar"].isHidden()


def test_receiver_bubble_texts_are_unchanged(qapp):
    offered = _bubble(qapp, is_me=False, file_state="offered")
    assert "Waiting for decision" in offered._file["state"].text() and not offered._file["offer_box"].isHidden()
    accepted = _bubble(qapp, is_me=False, file_state="waiting")
    assert accepted._file["state"].text() == "Waiting for decision..." and not accepted._file["bar"].isHidden()


def test_voice_bubble_of_the_sender_says_offered(qapp):
    bubble = _bubble(qapp, type="file", is_me=True, is_voice=True, file_state="waiting")
    assert bubble._voice is not None
    text = bubble._voice["state"].text()
    assert "offered" in text and "Sending" not in text


def _receiving_ui(monkeypatch, groups):
    """FileTransferMixin ringan: hanya yang dipakai _handle_file_offer."""
    from PySide6.QtCore import QTimer
    from ui.chat.mixins.transfers import FileTransferMixin
    delays, added = [], []
    monkeypatch.setattr(QTimer, "singleShot", staticmethod(lambda ms, fn: delays.append(ms)))
    ui = types.SimpleNamespace(
        _file_transfers={}, active_groups=groups, _peer_name=lambda pid: "Alice",
        _append_message=lambda *a, **k: added.append((a, k)), _notify_new_message=lambda *a, **k: None,
        _expire_offer=lambda tid: None)
    return ui, FileTransferMixin._handle_file_offer, delays, added


def test_receiver_closes_the_offer_when_the_sender_does_not_before_it(monkeypatch, qapp):
    monkeypatch.setattr(configreader, "file_approval_timeout", 60)       # pengaturan penerima sendiri: 1 menit
    ui, handle, delays, added = _receiving_ui(monkeypatch, {"GROUP-1": {"name": "Team", "members": ["S"]}})
    handle(ui, "S", {"transfer_id": "t1", "name": "big.zip", "size": 10, "is_group": True,
                     "group_id": "GROUP-1", "approval_timeout": 3600})
    assert delays == [(3600 - 2) * 1000]                                 # mengikuti pengirim (1 jam), bukan 1 menit lokal
    assert added[0][0][0] == "GROUP-1"                                   # bubble tawaran muncul di chat grup


def test_receiver_falls_back_to_its_own_timeout_for_old_senders(monkeypatch, qapp):
    monkeypatch.setattr(configreader, "file_approval_timeout", 60)
    ui, handle, delays, _ = _receiving_ui(monkeypatch, {})
    handle(ui, "S", {"transfer_id": "t1", "name": "big.zip", "size": 10, "approval_timeout": None})
    assert delays == [(60 - 2) * 1000]


# ----------------------------------------------------------------------
# Penyebab file/folder ke grup dan broadcast tidak pernah terkirim

def test_run_async_forwards_keyword_arguments():
    """Regresi: run_async hanya menerima argumen posisi, sedangkan pengiriman ke grup/broadcast memanggilnya
    dengan peer_id=..., is_group=..., group_id=... (TypeError sebelum transfer sempat dimulai)."""
    from networking.shared import run_async
    got = {}
    done = threading.Event()

    def target(a, b, *, peer_id=None, **rest):
        got.update(a=a, b=b, peer_id=peer_id, rest=rest)
        done.set()
    run_async(target, 1, 2, peer_id="P", is_group=True, group_id="G").join(2)
    assert done.is_set() and got == {"a": 1, "b": 2, "peer_id": "P", "rest": {"is_group": True, "group_id": "G"}}


# ----------------------------------------------------------------------
# Bagian 2: satu pengirim, dua penerima, data lewat soket asli

class FakeSealer:
    prefix = b"S" * PREFIX_LEN

    def seal(self, data: bytes) -> bytes:
        body = data + b"\0" * TAG_LEN
        return len(body).to_bytes(4, "big") + body


class FakeOpener:
    def open(self, ciphertext: bytes) -> bytes:
        return ciphertext[:-TAG_LEN]


class FakeChannel:
    def file_openers_for_ip(self, ip, salt):
        return [("SENDER", FakeOpener())]


class Lan:
    """SENDER (127.0.0.1) dan penerima R1 (127.0.0.2), R2 (127.0.0.3)."""
    SENDER_IP = "127.0.0.1"

    def __init__(self, tmp_path, monkeypatch, decisions=None, members=("SENDER", "R1", "R2")):
        self.tmp_path = tmp_path
        self.ips = {"R1": "127.0.0.2", "R2": "127.0.0.3"}
        self.decisions = decisions or {}
        self.offers = {"R1": [], "R2": []}
        self.group_files = {"R1": [], "R2": []}
        self.received = {"R1": [], "R2": []}
        self.events = {"SENDER": [], "R1": [], "R2": []}
        self.offer_payloads = []
        self.nodes = {}
        for node_id, ip in (("R1", self.ips["R1"]), ("R2", self.ips["R2"])):
            self.nodes[node_id] = _service(
                tmp_path, node_id, ip, group_members=list(members),
                on_file_offer=lambda sid, pkt, n=node_id: self._on_offer(n, sid, pkt),
                on_group_file=lambda sid, gid, path, n=node_id: self.group_files[n].append((sid, gid, path)),
                on_file_received=lambda sid, path, n=node_id: self.received[n].append((sid, path)),
                on_file_progress=lambda ev, n=node_id: self.events[n].append(ev))
        self.sender = _service(tmp_path, "SENDER", self.SENDER_IP,
                               on_file_progress=lambda ev: self.events["SENDER"].append(ev))
        self.sender.peers.resolve_targets = lambda ids, exclude_id=None: (
            [(i, self.ips[i]) for i in ids if i != exclude_id and i in self.ips], [])
        self.sender.peers.peer_for_ip = lambda ip: {v: k for k, v in self.ips.items()}.get(ip)
        self._ip_to_node = {ip: n for n, ip in self.ips.items()}
        self.port = self._free_port()
        monkeypatch.setattr(ft_sender, "FILE_PORT", self.port)
        monkeypatch.setattr(ft_sender, "_send_framed_tcp", self._send_packet)
        monkeypatch.setattr(ft_offers, "_send_framed_tcp", self._send_packet)
        monkeypatch.setattr(ft_offers, "reply_ip", lambda ip, payload, peer_id=None: self._send_packet(ip, 0, payload))
        monkeypatch.setattr(ft_sender, "get_file_sealer", lambda ip, peer_id=None: FakeSealer())
        monkeypatch.setattr(ft_receiver, "get_channel", lambda: FakeChannel())
        self._listeners = []
        for node_id, ip in self.ips.items():
            self._listen(node_id, ip)

    @staticmethod
    def _free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _listen(self, node_id, ip):
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((ip, self.port))
        sock.listen(5)
        self._listeners.append(sock)

        def loop():
            while True:
                try:
                    conn, addr = sock.accept()
                except OSError:
                    return
                threading.Thread(target=self.nodes[node_id]._receiver.receive_file,
                                 args=(conn, (self.SENDER_IP, addr[1])), daemon=True).start()
        threading.Thread(target=loop, daemon=True).start()

    def close(self):
        for sock in self._listeners:
            sock.close()

    # --- paket pesan dioper langsung ---
    def _send_packet(self, ip, port, payload, timeout=5.0, peer_id=None):
        kind = payload.get("type")
        if kind == "file_offer":
            self.offer_payloads.append(dict(payload))
            self.nodes[self._ip_to_node[ip]]._offers.on_file_offer(dict(payload), (self.SENDER_IP, 50000))
        elif kind in ("file_accept", "file_reject"):
            offers = self.sender._offers
            handler = offers.on_file_accept if kind == "file_accept" else offers.on_file_reject
            handler(dict(payload), (self.ips[payload["id"]], 50000))
        elif kind == "file_result":
            self.sender._offers.on_file_result(dict(payload), (self.ips[payload["id"]], 50000))
        return True

    def _on_offer(self, node_id, sender_id, packet):
        self.offers[node_id].append(packet)
        svc = self.nodes[node_id]
        if self.decisions.get(node_id, "accept") == "reject":
            svc.reject_file_offer(sender_id, packet["transfer_id"])
        elif self.decisions.get(node_id) != "ignore":
            svc.accept_file_offer(sender_id, packet["transfer_id"],
                                  str(self.tmp_path / f"{node_id}_{packet['name']}"))

    def final_state(self):
        finals = [e for e in self.events["SENDER"] if e["state"] in ("done", "failed", "rejected")]
        return finals[-1]["state"] if finals else None


@pytest.fixture
def lan(tmp_path, monkeypatch):
    monkeypatch.setattr(configreader, "file_approval_timeout", 3600)
    monkeypatch.setattr(ft_receiver, "MAX_CONCURRENT_RECEIVES", 16, raising=False)
    made = []

    def build(**kw):
        net = Lan(tmp_path, monkeypatch, **kw)
        made.append(net)
        return net
    yield build
    for net in made:
        net.close()


def _payload_file(tmp_path, size=300_000):
    path = tmp_path / "report.dat"
    path.write_bytes(os.urandom(size))
    return str(path)


def test_group_file_reaches_every_member_with_the_right_group(lan, tmp_path):
    net = lan()
    src = _payload_file(tmp_path)
    net.sender.send_group_file("GROUP-1", ["SENDER", "R1", "R2"], src, transfer_id="T1")
    assert wait_for(lambda: net.final_state() == "done"), net.events["SENDER"][-3:]
    for node in ("R1", "R2"):
        assert wait_for(lambda n=node: len(net.group_files[n]) == 1), node
        sender_id, group_id, path = net.group_files[node][0]
        assert (sender_id, group_id) == ("SENDER", "GROUP-1")
        assert open(path, "rb").read() == open(src, "rb").read()                  # isi sama persis
        done = [e for e in net.events[node] if e["state"] == "done"]
        assert done and done[0]["is_group"] is True and done[0]["group_id"] == "GROUP-1"
    final = [e for e in net.events["SENDER"] if e["state"] == "done"][-1]
    assert final["transfer_id"] == "T1" and final["is_group"] is True and final["group_id"] == "GROUP-1"


def test_group_offers_carry_the_one_hour_deadline_and_start_as_offered_not_sending(lan, tmp_path):
    net = lan()
    net.sender.send_group_file("GROUP-1", ["SENDER", "R1", "R2"], _payload_file(tmp_path, 1000), transfer_id="T2")
    assert wait_for(lambda: net.final_state() == "done")
    assert len(net.offer_payloads) == 2 and {p["approval_timeout"] for p in net.offer_payloads} == {3600}
    assert all(p["is_group"] and p["group_id"] == "GROUP-1" for p in net.offer_payloads)
    first = net.events["SENDER"][0]
    assert first["state"] == "waiting" and first["direction"] == "send"       # UI memetakan ini ke "Offered"
    assert all(o["approval_timeout"] == 3600 for o in net.offers["R1"] + net.offers["R2"])


def test_a_member_who_rejects_does_not_stop_the_others(lan, tmp_path):
    net = lan(decisions={"R2": "reject"})
    net.sender.send_group_file("GROUP-1", ["SENDER", "R1", "R2"], _payload_file(tmp_path, 5000), transfer_id="T3")
    assert wait_for(lambda: net.final_state() == "done")
    assert wait_for(lambda: len(net.group_files["R1"]) == 1)
    assert net.group_files["R2"] == []


def test_every_member_rejecting_ends_as_rejected(lan, tmp_path):
    net = lan(decisions={"R1": "reject", "R2": "reject"})
    net.sender.send_group_file("GROUP-1", ["SENDER", "R1", "R2"], _payload_file(tmp_path, 5000), transfer_id="T4")
    assert wait_for(lambda: net.final_state() == "rejected")


def test_the_sender_keeps_waiting_while_a_member_has_not_answered(lan, tmp_path):
    net = lan(decisions={"R2": "ignore"})                                      # R2 belum memutuskan
    net.sender.send_group_file("GROUP-1", ["SENDER", "R1", "R2"], _payload_file(tmp_path, 5000), transfer_id="T5")
    assert wait_for(lambda: len(net.group_files["R1"]) == 1)
    time.sleep(0.3)
    assert net.final_state() is None                                           # belum selesai: R2 masih ditunggu (sampai 1 jam)
    assert net.nodes["R2"]._offers._offered                                    # tawaran masih terbuka di R2
    packet = net.offers["R2"][0]
    net.nodes["R2"].accept_file_offer("SENDER", packet["transfer_id"], str(tmp_path / "late.dat"))
    assert wait_for(lambda: len(net.group_files["R2"]) == 1)                   # menjawab belakangan tetap berhasil
    assert wait_for(lambda: net.final_state() == "done")


def test_broadcast_file_reaches_every_ip_as_a_private_file(lan, tmp_path):
    net = lan()
    src = _payload_file(tmp_path, 20_000)
    net.sender.send_broadcast_file(["127.0.0.2", "127.0.0.3"], src, transfer_id="B1")
    assert wait_for(lambda: net.final_state() == "done")
    for node in ("R1", "R2"):
        assert wait_for(lambda n=node: len(net.received[n]) == 1), node
        assert open(net.received[node][0][1], "rb").read() == open(src, "rb").read()
    assert net.group_files == {"R1": [], "R2": []}                       # broadcast bukan file grup


def test_folder_to_a_group_arrives_complete_in_every_member(lan, tmp_path):
    net = lan()
    folder = tmp_path / "project"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("alpha")
    (folder / "sub" / "b.txt").write_text("bravo")
    net.sender.send_group_folder("GROUP-1", ["SENDER", "R1", "R2"], str(folder), transfer_id="F1")
    assert wait_for(lambda: net.final_state() == "done"), net.events["SENDER"][-3:]
    for node in ("R1", "R2"):
        assert wait_for(lambda n=node: len(net.group_files[n]) == 1), node
        sender_id, group_id, root = net.group_files[node][0]
        assert (sender_id, group_id) == ("SENDER", "GROUP-1")
        assert open(os.path.join(root, "a.txt")).read() == "alpha"
        assert open(os.path.join(root, "sub", "b.txt")).read() == "bravo"
