"""Tests for auto-closing EmojiPanel when the user types in the message input."""
import os
import time
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QMimeData, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

import ui.pages.lan_chat as lan_chat


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _make_chat_ui():
    net = mock.MagicMock()
    net.my_id = "ME"
    net.start.return_value = []
    net.get_peers.return_value = {
        "ALICE": {"username": "Alice", "ip": "10.0.0.2", "status": "online", "key_state": "trusted"},
    }
    net.get_key_info.return_value = {"state": "trusted", "blocked": False}
    net.is_checking.return_value = False
    with mock.patch.object(lan_chat, "LANMessenger", return_value=net):
        ui = lan_chat.LanChatUI("tester")
    ui.resize(900, 600)
    ui.show()
    return ui


def _wait_anim(qapp, timeout=0.4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)


def test_emoji_panel_closes_on_typing_and_paste_but_not_on_emoji_pick(qapp):
    ui = _make_chat_ui()
    try:
        ui._open_chat_with("ALICE")
        panel = ui.emoji_panel
        box = ui.text_input

        # Open emoji panel.
        ui._toggle_emoji_panel()
        _wait_anim(qapp, 0.25)
        assert panel.is_open is True
        assert panel.isVisible() is True

        # Clicking an emoji inserts it and keeps the panel open.
        ui._insert_emoji("😀")
        qapp.processEvents()
        assert panel.is_open is True
        assert "😀" in box.toPlainText()

        # Pressing Backspace or Ctrl+A keeps the panel open.
        QApplication.sendEvent(
            box,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier, "\x01"),
        )
        QApplication.sendEvent(
            box,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backspace, Qt.KeyboardModifier.NoModifier, "\x08"),
        )
        qapp.processEvents()
        assert panel.is_open is True

        # Typing a character immediately closes the panel.
        QApplication.sendEvent(
            box,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_H, Qt.KeyboardModifier.NoModifier, "h"),
        )
        assert panel.is_open is False
        _wait_anim(qapp, 0.25)
        assert panel.isVisible() is False

        # Re-open and verify pasting text also closes the panel.
        ui._toggle_emoji_panel()
        _wait_anim(qapp, 0.25)
        assert panel.is_open is True

        mime = QMimeData()
        mime.setText("hello world")
        box.insertFromMimeData(mime)
        assert panel.is_open is False
        _wait_anim(qapp, 0.25)
        assert panel.isVisible() is False

        # Re-open and verify programmatic clear() does not close the panel.
        ui._toggle_emoji_panel()
        _wait_anim(qapp, 0.25)
        assert panel.is_open is True
        box.clear()
        qapp.processEvents()
        assert panel.is_open is True

        # Shift+Enter inserts a newline and closes the panel.
        QApplication.sendEvent(
            box,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier, "\r"),
        )
        assert panel.is_open is False
    finally:
        ui.shutdown()
        ui.close()
        ui.deleteLater()
        qapp.processEvents()
