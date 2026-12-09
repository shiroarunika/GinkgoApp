"""Unit test untuk OfferManager dan SendTracker pada FileTransferService (tanpa koneksi TCP nyata)."""
import time

from networking.context import Callbacks, NodeContext
from networking.file_transfer import FileTransferService, _SendTracker
from networking.peers import PeerRegistry


def _make_service(tmp_path, monkeypatch):
    events = []
    offers_ui = []
    cb = Callbacks(
        on_file_progress=lambda ev: events.append(ev),
        on_file_offer=lambda sid, pkt: offers_ui.append((sid, pkt)),
    )
    ctx = NodeContext("saya", "ME", "192.168.1.2", "192.168.1.255", cb)
    peers = PeerRegistry(str(tmp_path / "peers.json"))
    svc = FileTransferService(ctx, peers)
    replied = []
    monkeypatch.setattr("networking.ft_offers.reply_ip", lambda ip, payload, peer_id=None: replied.append((ip, payload, peer_id)))
    return svc, events, offers_ui, replied


def test_send_tracker_aggregates_multi_target_progress_and_outcomes(tmp_path, monkeypatch):
    svc, events, _, _ = _make_service(tmp_path, monkeypatch)
    tracker = _SendTracker(svc._emit_progress, "t1", "doc.pdf", 100, 2, is_group=True, group_id="G1")
    assert events[-1]["state"] == "waiting" and events[-1]["total"] == 200

    tracker.progress(0, 50)
    tracker.finish(0, "done")
    assert tracker.final_state is None
    tracker.finish(1, "rejected")
    assert tracker.final_state == "done"
    assert events[-1]["state"] == "done" and events[-1]["done"] == 100


def test_send_tracker_all_rejected_and_no_targets(tmp_path, monkeypatch):
    svc, events, _, _ = _make_service(tmp_path, monkeypatch)
    tracker = _SendTracker(svc._emit_progress, "t2", "doc.pdf", 100, 2)
    tracker.finish(0, "rejected")
    tracker.finish(1, "rejected")
    assert tracker.final_state == "rejected"

    empty = _SendTracker(svc._emit_progress, "t3", "doc.pdf", 100, 0)
    empty.fail_no_targets()
    assert empty.final_state == "failed" and events[-1]["state"] == "failed"


def test_offer_accept_reject_and_result_flow(tmp_path, monkeypatch):
    svc, _, offers_ui, replied = _make_service(tmp_path, monkeypatch)
    pkt = {"id": "ALICE", "transfer_id": "tx1", "name": "payload.exe", "size": 512}
    svc._offers.on_file_offer(pkt, ("192.168.1.10", 50000))
    assert len(offers_ui) == 1 and offers_ui[0][0] == "ALICE"

    dest = str(tmp_path / "payload.exe")
    assert svc.accept_file_offer("ALICE", "tx1", dest) == dest
    assert "tx1" in svc.pending_transfers
    assert replied[-1][1]["type"] == "file_accept"

    svc._offers.register_result("tx2", "192.168.1.10", "ALICE")
    svc._offers.on_file_result({"id": "ALICE", "transfer_id": "tx2", "ok": True}, ("192.168.1.10", 50000))
    ok, reason = svc._offers.await_result("tx2", timeout=0.1)
    assert ok is True and reason == ""
