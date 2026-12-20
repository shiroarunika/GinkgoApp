"""Unit test untuk OfferManager dan SendTracker pada FileTransferService (tanpa koneksi TCP nyata)."""
import time
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from networking.context import Callbacks, NodeContext
from networking.file_transfer import FileTransferService, _SendTracker
from networking.peers import PeerRegistry
from ui.chat.mixins.transfers import FileTransferMixin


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


@pytest.mark.parametrize("attachment", ["file", "folder", "voice"])
def test_private_request_finds_the_original_offer(attachment, tmp_path, monkeypatch, make_party):
    svc, events, _, _ = _make_service(tmp_path, monkeypatch)
    peer = make_party("ALICE")
    peer_ip = "192.168.1.10"
    svc.peers.admit(peer.id, "Alice", peer_ip, pk=peer.pk, xpk=peer.xpk)
    offer = Mock(return_value="rejected")
    monkeypatch.setattr(svc._sender, "offer_and_wait", offer)

    path = tmp_path / "report.txt"
    path.write_text("report", encoding="utf-8")
    if attachment == "folder":
        path = tmp_path / "reports"
        path.mkdir()
        (path / "summary.txt").write_text("report", encoding="utf-8")
        svc.send_folder(peer.id, str(path), transfer_id="bubble-id")
    elif attachment == "voice":
        path = tmp_path / "voice.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0\0" * 160)
        svc.send_file(peer.id, str(path), transfer_id="bubble-id", is_voicenote=True)
    else:
        svc.send_file(peer.id, str(path), transfer_id="bubble-id")

    offer.assert_called_once()
    _, payload, offer_id, _ = offer.call_args.args
    assert events[-1]["transfer_id"] == offer_id == payload["transfer_id"] == "bubble-id"
    assert events[-1]["state"] == "rejected"

    message = {"msg_id": "bubble-id", "type": "file", "is_me": True, "content": str(path),
               "file_state": "rejected", "is_folder": attachment == "folder", "is_voice": attachment == "voice"}
    history = SimpleNamespace(
        find_message=lambda pid, tid, newest_first=False: message if (pid, tid) == (peer.id, "bubble-id") else None,
        update_message=lambda _pid, msg, changes, persist=True: msg.update(changes),
    )
    chat = SimpleNamespace(history=history,
                           _peer_name=lambda _pid: "Alice", _save_history=Mock(), _append_message=Mock(),
                           _send_folder_to_active=Mock(), _send_non_image_file=Mock())
    svc.ctx.callbacks.on_file_request = lambda event: FileTransferMixin._handle_file_request(
        chat, event["id"], event["transfer_id"])
    svc._offers.on_file_request({"id": peer.id, "transfer_id": payload["transfer_id"]}, (peer_ip, 50000))

    assert message["resend_count"] == 1
    if attachment == "folder":
        chat._send_folder_to_active.assert_called_once_with(str(path), target_id=peer.id)
    else:
        chat._send_non_image_file.assert_called_once_with("private", str(path), target_id=peer.id,
                                                         is_voicenote=attachment == "voice")
