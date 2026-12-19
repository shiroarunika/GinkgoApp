"""Regresi gambar yang ditawarkan, dikirim, dan diterima dalam satu bubble."""
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEvent, QObject
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QFileDialog, QVBoxLayout, QWidget

from config import reader as configreader
from data import userdata
from networking import ft_offers, ft_receiver
from networking.context import Callbacks, NodeContext
from networking.file_transfer import FileTransferService
from networking.peers import PeerRegistry
from ui.chat.bubble import ChatBubble
from ui.chat.mixins import attachments
from ui.chat.mixins.attachments import AttachmentMixin
from ui.chat.mixins.chat_view import ChatViewMixin
from ui.chat.mixins.net_events import NetEventsMixin
from ui.chat.mixins.transfers import FileTransferMixin
from ui.chat.thumbnails import make_image_preview


class Chat(AttachmentMixin, FileTransferMixin, NetEventsMixin):
    def __init__(self, target):
        self.active_peer_id = target
        self.active_groups = {"GROUP-1": {"name": "Team", "members": ["PEER"]}}
        self.username = "Me"
        self.messages = defaultdict(list)
        self._save_history = Mock()

        def _find_message(tid, msg_id, newest_first=False):
            seq = reversed(self.messages[tid]) if newest_first else self.messages[tid]
            for m in seq:
                if m.get("msg_id") == msg_id or m.get("transfer_id") == msg_id:
                    return m
            return None

        def _update_message(_tid, msg, changes, remove=(), persist=True):
            msg.update(changes)
            for k in remove:
                msg.pop(k, None)
            if persist:
                self._save_history(_tid)

        self.history = SimpleNamespace(
            messages=self.messages.__getitem__,
            cached_messages=self.messages.__getitem__,
            find_message=_find_message,
            update_message=_update_message,
            save=self._save_history,
        )
        self.bubble_by_msg_id = {}
        self._recv_file_paths = {}
        self._file_transfers = {}
        self._caption_batches = {}
        self._caption_jobs = {}
        self._notify_new_message = Mock()
        self._mark_group_member_present = Mock()
        self._finish_caption = Mock()
        self._handle_message_status_changed = Mock()
        self.signals = SimpleNamespace(
            file_send_done=SimpleNamespace(emit=self._handle_file_send_done),
            caption_ready=SimpleNamespace(emit=self._on_caption_ready),
        )

    def _peer_name(self, peer_id):
        return peer_id

    def _members_for(self, kind, _target):
        return ["PEER"] if kind == "group" else ["192.168.1.8"]

    def _group_member(self, group_id, sender_id):
        if sender_id in self.active_groups[group_id]["members"]:
            return {}

    def _append_message(self, target, sender, msg_type, content, is_me=False, msg_id=None,
                        extra=None, **_kwargs):
        message = {"type": msg_type, "sender": sender, "content": content, "is_me": is_me,
                   "msg_id": msg_id, **(extra or {})}
        self.messages[target].append(message)
        self.bubble_by_msg_id[msg_id] = ChatBubble(message, False, None, target, 400)


@pytest.fixture
def image_file(tmp_path):
    app = QApplication.instance() or QApplication([])
    image = QImage(1024, 512, QImage.Format.Format_RGB32)
    image.fill(QColor("#3890c5"))
    path = tmp_path / "large.bmp"
    assert image.save(str(path)) and path.stat().st_size > 1024 * 1024
    yield path
    app.processEvents()


@pytest.mark.parametrize(("mode", "group", "send_preview"), [
    ("accept", True, True), ("save_as", False, True), ("auto", False, True), ("accept", False, False),
])
def test_receiving_image_completes_in_same_bubble(image_file, tmp_path, monkeypatch, mode, group, send_preview):
    target = "GROUP-1" if group else "PEER"
    chat = Chat(target)
    reply = Mock()
    progress = []

    def on_progress(event):
        chat._handle_file_progress(event)
        bubble = chat.bubble_by_msg_id["image-1"]
        progress.append((event["state"], bubble._file["bar"].value(), bubble.image_pixmap is not None))

    callbacks = Callbacks(on_file_offer=chat._handle_file_offer, on_file_progress=on_progress,
                          on_file_received=chat._handle_file_received, on_group_file=chat._handle_group_file)
    ctx = NodeContext("Me", "ME", "192.168.1.2", "192.168.1.255", callbacks)
    ctx.group_lookup = chat.active_groups.get
    svc = FileTransferService(ctx, PeerRegistry(str(tmp_path / "peers.json")))
    chat.net = svc
    monkeypatch.setattr(ft_offers, "reply_ip", reply)
    monkeypatch.setattr(ft_offers, "_send_framed_tcp", lambda *args, **kwargs: True)
    monkeypatch.setattr(ft_offers, "auto_accept_safe_files_enabled", lambda: True)
    monkeypatch.setattr(configreader, "max_auto_download_mb", 2 if mode == "auto" else 1)
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    monkeypatch.setattr(userdata, "DOWNLOAD_DIR", str(download_dir))
    raw = image_file.read_bytes()
    preview = make_image_preview(str(image_file))
    assert preview
    packet = {"id": "PEER", "transfer_id": "image-1", "name": image_file.name, "size": len(raw),
              "is_group": group, "group_id": target}
    if send_preview:
        packet["image_preview"] = preview
    addr = ("192.168.1.8", 50000)
    svc._offers.on_file_offer(packet, addr)

    if mode == "auto":
        assert chat.messages[target] == []
        # Nama yang dipilih saat tawaran diterima bisa terpakai sebelum transfer selesai.
        (download_dir / image_file.name).touch()
    else:
        assert not reply.called
        [offer] = chat.messages[target]
        bubble = chat.bubble_by_msg_id["image-1"]
        assert offer["type"] == "image" and offer["file_state"] == "offered"
        assert (bubble.image_pixmap is not None) == send_preview
        assert not bubble._file["offer_box"].isHidden()
        if mode == "save_as":
            monkeypatch.setattr(QFileDialog, "getSaveFileName",
                                lambda *args: (str(download_dir / "renamed-image"), ""))
        chat._answer_offer(offer, mode)

    assert reply.call_args.args[1]["type"] == "file_accept"
    opener = SimpleNamespace(open=lambda frame: frame)
    monkeypatch.setattr(svc._receiver, "_decrypt_header", lambda *_args: (opener, "PEER", packet))
    half = len(raw) // 2
    frames = iter((raw[:half], raw[half:]))
    monkeypatch.setattr(ft_receiver, "recv_frame", lambda *_args: next(frames))
    svc._receiver.receive_file_locked(Mock(), addr)

    [message] = chat.messages[target]
    assert message["type"] == "image" and message["file_state"] == "done"
    assert message["file_done"] == len(raw)
    assert "image_preview" not in message and chat._recv_file_paths == {}
    assert Path(message["content"]).read_bytes() == raw
    if mode == "auto":
        assert Path(message["content"]).name == "large (1).bmp"
    elif mode == "save_as":
        assert Path(message["content"]).name == "renamed-image"
    bubble = chat.bubble_by_msg_id["image-1"]
    assert bubble.image_pixmap is not None and bubble._image_controls.isHidden()
    assert ("transferring", 50, send_preview) in progress


@pytest.mark.parametrize("target", ["PEER", "GROUP-1", "BROADCAST-ALL"])
def test_sending_image_stays_visible_through_progress(target, image_file, monkeypatch):
    chat = Chat(target)
    monkeypatch.setattr(attachments, "threading",
                        SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=target)))

    def send(*args, transfer_id, image_preview):
        [message] = chat.messages[target]
        assert message["type"] == "image" and message["msg_id"] == transfer_id
        bubble = chat.bubble_by_msg_id[transfer_id]
        assert image_preview and message["file_state"] == "queued"
        assert bubble.image_pixmap is not None

        total = image_file.stat().st_size
        event = {"transfer_id": transfer_id, "direction": "send", "total": total}
        chat._handle_file_progress({**event, "state": "transferring", "done": total // 2})
        bar = bubble._file["bar"]
        assert not bar.isHidden() and bar.value() == 50
        chat._handle_file_progress({**event, "state": "done", "done": total})
        assert bar.isHidden() and bubble.image_pixmap is not None
        return True

    chat.net = SimpleNamespace(send_file=send, send_group_file=send, send_broadcast_file=send)
    chat._send_images_now(target, [str(image_file)], "Caption")
    [message] = chat.messages[target]
    assert message["file_state"] == "done"
    chat._finish_caption.assert_called_once_with(target, "Caption", None, True)
    assert chat._file_transfers == {}


def test_private_image_offer_carries_preview_and_message_id(image_file, tmp_path, monkeypatch, make_party):
    peer = make_party("PEER")
    peers = PeerRegistry(str(tmp_path / "peers.json"))
    peers.admit(peer.id, peer.id, "192.168.1.8", pk=peer.pk, xpk=peer.xpk)
    ctx = NodeContext("Me", "ME", "192.168.1.2", "192.168.1.255", Callbacks())
    svc = FileTransferService(ctx, peers)
    offer_and_wait = Mock(return_value="rejected")
    monkeypatch.setattr(svc._sender, "offer_and_wait", offer_and_wait)

    preview = make_image_preview(str(image_file))
    assert not svc.send_file(peer.id, str(image_file), transfer_id="image-1", image_preview=preview)
    _ip, offer, transfer_id, peer_id = offer_and_wait.call_args.args
    assert transfer_id == offer["transfer_id"] == "image-1" and peer_id == peer.id
    assert offer["image_preview"] == preview
    assert offer["size"] == image_file.stat().st_size


def test_reopening_history_marks_an_interrupted_image_transfer_failed():
    interrupted = {"type": "image", "transfer_id": "old", "file_state": "transferring", "status": "pending"}
    active = {"type": "image", "transfer_id": "active", "file_state": "waiting"}
    legacy = {"type": "image", "content": "legacy.jpg"}
    history = SimpleNamespace(
        load=Mock(),
        save=Mock(),
        messages=lambda _target: [interrupted, active, legacy],
        update_message=lambda _target, msg, changes, persist=True: msg.update(changes),
    )
    chat = SimpleNamespace(history=history, _file_transfers={"active": {}})

    ChatViewMixin._load_history(chat, "PEER")

    assert interrupted["file_state"] == interrupted["status"] == "failed"
    assert active["file_state"] == "waiting"
    assert "file_state" not in legacy
    history.save.assert_called_once_with("PEER")


def test_receive_callbacks_do_not_repeat_bubbles_for_the_same_save_path(image_file):
    chat = Chat("PEER")
    path = str(image_file)
    size = image_file.stat().st_size
    event = {"direction": "receive", "peer_id": "PEER", "name": image_file.name,
             "path": path, "total": size}
    for tid in ("first", "second"):
        chat._handle_file_progress({**event, "transfer_id": tid, "state": "transferring", "done": 0})
        chat._handle_file_progress({**event, "transfer_id": tid, "state": "done", "done": size})

    chat._handle_file_received("PEER", path)
    chat._handle_file_received("PEER", path)

    assert [message["msg_id"] for message in chat.messages["PEER"]] == ["first", "second"]
    assert chat._recv_file_paths == {}


@pytest.mark.parametrize("state", ["offered", "transferring", "done"])
def test_rebuilding_attachment_bubbles_does_not_show_a_window(image_file, state):
    app = QApplication.instance()
    host = QWidget()
    layout = QVBoxLayout(host)
    host.show()
    unexpected_windows = []

    class WindowWatch(QObject):
        def eventFilter(self, widget, event):
            if event.type() == QEvent.Type.Show and isinstance(widget, QWidget) and widget.isWindow():
                unexpected_windows.append(type(widget).__name__)
            return False

    watch = WindowWatch()
    app.installEventFilter(watch)
    try:
        for msg_type in ("file", "image"):
            bubble = ChatBubble({"type": msg_type, "transfer_id": "x", "file_state": state,
                                 "content": str(image_file)}, False, None, "PEER", 300)
            layout.addWidget(bubble)
            app.processEvents()
            assert bubble._file["offer_box"].window() is host
            assert bubble._file["bar"].window() is host
    finally:
        app.removeEventFilter(watch)
        host.close()

    assert unexpected_windows == []
