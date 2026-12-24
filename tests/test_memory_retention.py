"""Regression tests for memory retention findings in memoryleaktestastra.md."""
import gc
import os
import types
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from networking import msg_incoming
from networking.context import Callbacks
from networking.msg_incoming import IncomingRouter
from ui.chat import quick_reply
from ui.chat.bubble import ChatBubble
from ui.chat.history import HistoryManager
from ui.chat.mixins.sidebar import SidebarMixin


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _flush_qt_deletes(qapp):
    for _ in range(3):
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


# ----------------------------------------------------------------------
# 1. Context menus (Sidebar peer menu & ChatBubble context menu)

def test_peer_menu_does_not_accumulate_children(qapp):
    class _Host(SidebarMixin, QWidget):
        def __init__(self):
            super().__init__()
            self.net = types.SimpleNamespace(
                get_peers=lambda: {"peer-1": {"blocked": False}},
                get_key_info=lambda _pid: {"blocked": False},
            )

    host = _Host()
    menu_refs = []
    orig_styled = host._styled_menu

    def _tracked_menu():
        m = orig_styled()
        menu_refs.append(weakref.ref(m))
        return m

    host._styled_menu = _tracked_menu
    try:
        for _ in range(100):
            QTimer.singleShot(0, lambda: (w := QApplication.activePopupWidget()) and w.close())
            host._show_peer_menu("peer-1", QPoint(10, 10))
            _flush_qt_deletes(qapp)

        gc.collect()
        _flush_qt_deletes(qapp)
        gc.collect()

        assert host.findChildren(QMenu) == []
        assert sum(1 for r in menu_refs if r() is not None) == 0
    finally:
        host.deleteLater()
        _flush_qt_deletes(qapp)


def test_bubble_context_menu_does_not_accumulate_children(qapp):
    msg = {
        "msg_id": "m-1",
        "sender": "Alice",
        "type": "text",
        "content": "hello",
        "is_me": False,
        "timestamp": "12:00",
    }
    bubble = ChatBubble(msg, True, None, "peer-1", 400)
    replies = []
    bubble.reply_clicked.connect(replies.append)

    def _trigger_reply():
        popup = QApplication.activePopupWidget()
        if isinstance(popup, QMenu):
            for act in popup.actions():
                if act.text() == "Reply":
                    popup.setActiveAction(act)
                    QApplication.sendEvent(
                        popup,
                        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
                    )
                    return
            popup.close()

    try:
        for _ in range(100):
            QTimer.singleShot(0, _trigger_reply)
            bubble._show_context_menu(QPoint(10, 10))
            _flush_qt_deletes(qapp)

        gc.collect()
        _flush_qt_deletes(qapp)
        gc.collect()

        assert len(replies) == 100
        assert bubble.findChildren(QMenu) == []
    finally:
        bubble.deleteLater()
        _flush_qt_deletes(qapp)


# ----------------------------------------------------------------------
# 2. Reference cycles (ChatBubble image/quote, SidebarRow, QuickReplyWindow)

def test_disposed_image_and_quote_bubbles_freed_without_gc(qapp, tmp_path):
    img_path = str(tmp_path / "sample.png")
    img = QImage(120, 90, QImage.Format.Format_ARGB32)
    img.fill(QColor("#336699"))
    assert img.save(img_path, "PNG")

    # Sanity-check click behavior still works with weakref handlers.
    quote_hits = []
    img_hits = []
    b_quote = ChatBubble(
        {
            "msg_id": "q-check",
            "sender": "Alice",
            "type": "text",
            "content": "reply text",
            "is_me": False,
            "timestamp": "12:00",
            "reply_to": {"msg_id": "orig-1", "sender": "Bob", "preview": "orig"},
        },
        True,
        None,
        "peer-1",
        400,
    )
    b_quote.quote_clicked.connect(quote_hits.append)
    b_img = ChatBubble(
        {
            "msg_id": "i-check",
            "sender": "Alice",
            "type": "image",
            "content": img_path,
            "is_me": True,
            "timestamp": "12:00",
        },
        True,
        None,
        "peer-1",
        400,
    )
    b_img.open_image.connect(img_hits.append)

    ev = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(2, 2),
        QPointF(2, 2),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    b_img._image_label.mousePressEvent(ev)
    assert img_hits == [img_path]

    b_quote.deleteLater()
    b_img.deleteLater()
    del b_quote, b_img
    _flush_qt_deletes(qapp)

    gc.collect()
    gc.disable()
    try:
        bubble_refs = []
        for i in range(20):
            bq = ChatBubble(
                {
                    "msg_id": f"q-{i}",
                    "sender": "Alice",
                    "type": "text",
                    "content": "quoted reply",
                    "is_me": False,
                    "timestamp": "12:00",
                    "reply_to": {"msg_id": f"orig-{i}", "sender": "Bob", "preview": "hi"},
                },
                True,
                None,
                "peer-1",
                400,
            )
            bi = ChatBubble(
                {
                    "msg_id": f"img-{i}",
                    "sender": "Alice",
                    "type": "image",
                    "content": img_path,
                    "is_me": True,
                    "timestamp": "12:00",
                },
                True,
                None,
                "peer-1",
                400,
            )
            bubble_refs.append(weakref.ref(bq))
            bubble_refs.append(weakref.ref(bi))
            bq.hide()
            bq.setParent(None)
            bq.deleteLater()
            bi.hide()
            bi.setParent(None)
            bi.deleteLater()
            del bq, bi

        _flush_qt_deletes(qapp)
        assert sum(1 for r in bubble_refs if r() is not None) == 0
    finally:
        gc.enable()
        gc.collect()


def test_sidebar_rows_freed_without_gc(qapp):
    class _Host(SidebarMixin, QWidget):
        pass

    host = _Host()
    gc.collect()
    gc.disable()
    try:
        row_refs = []
        for i in range(30):
            row = host._make_sidebar_row(
                f"Peer {i}",
                "online",
                on_click=lambda: None,
                status="online",
                on_context=lambda _pos: None,
            )
            row_refs.append(weakref.ref(row))
            row.hide()
            row.setParent(None)
            row.deleteLater()
            del row

        _flush_qt_deletes(qapp)
        assert sum(1 for r in row_refs if r() is not None) == 0
    finally:
        gc.enable()
        host.deleteLater()
        _flush_qt_deletes(qapp)
        gc.collect()


def test_quick_reply_window_freed_without_gc(qapp):
    gc.collect()
    gc.disable()
    try:
        win_refs = []
        for i in range(10):
            w = quick_reply.QuickReplyWindow(f"peer-{i}", f"Peer {i}", initial_text="hi")
            win_refs.append(weakref.ref(w))
            w.close()
            del w

        _flush_qt_deletes(qapp)
        assert sum(1 for r in win_refs if r() is not None) == 0
    finally:
        gc.enable()
        quick_reply.close_all_quick_replies()
        _flush_qt_deletes(qapp)
        gc.collect()


# ----------------------------------------------------------------------
# 3. HistoryManager atexit & IncomingRouter._typing_last

def test_history_manager_stop_unregisters_atexit(tmp_path):
    class _Owner:
        pass

    mgr_refs = []
    owner_refs = []
    for i in range(20):
        owner = _Owner()
        mgr = HistoryManager(
            base_dir=str(tmp_path / f"hist-{i}"),
            on_error=lambda _msg, o=owner: o,
        )
        mgr.append("peer-1", {"msg_id": f"m-{i}", "content": "hi", "type": "text"})
        mgr.stop()
        mgr_refs.append(weakref.ref(mgr))
        owner_refs.append(weakref.ref(owner))
        del mgr, owner

    gc.collect()
    assert sum(1 for r in mgr_refs if r() is not None) == 0
    assert sum(1 for r in owner_refs if r() is not None) == 0


def test_incoming_router_prunes_stale_typing_entries(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(msg_incoming.time, "monotonic", lambda: now[0])

    received = []
    ctx = types.SimpleNamespace(
        my_id="me",
        callbacks=Callbacks(on_typing=lambda pid, active: received.append((pid, active))),
    )
    router = IncomingRouter(
        ctx=ctx,
        peers=None,
        submit_fn=lambda *a, **kw: None,
        private_pool=None,
        send_ack_fn=lambda *a, **kw: None,
        send_pong_fn=lambda *a, **kw: None,
        require_signed_fn=lambda: False,
        allow_roaming_fn=lambda: False,
        dedup_config_fn=lambda: (60.0, 500),
    )

    for i in range(200):
        router.on_typing({"id": f"peer-{i}", "state": "start"}, ("127.0.0.1", 5000))
    assert len(router._typing_last) == 200

    # Advance past TYPING_TTL_SECONDS without receiving any "stop" packets.
    now[0] += msg_incoming.TYPING_TTL_SECONDS + 1.0
    router.on_typing({"id": "peer-fresh", "state": "start"}, ("127.0.0.1", 5000))
    assert list(router._typing_last.keys()) == ["peer-fresh"]

    # Also enforce upper bound if many unique IDs arrive within the TTL window.
    monkeypatch.setattr(msg_incoming, "TYPING_MAX_ENTRIES", 50)
    for i in range(80):
        now[0] += 0.01
        router.on_typing({"id": f"flood-{i}", "state": "start"}, ("127.0.0.1", 5000))
    assert len(router._typing_last) <= 51
