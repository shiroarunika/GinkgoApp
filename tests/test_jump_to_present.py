"""Tests for the floating 'Jump to present' button in LanChatUI."""
import os
import time
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

import ui.pages.lan_chat as lan_chat
from ui.chat.mixins.scrolling import JUMP_TO_PRESENT_THRESHOLD_PX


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


def test_jump_to_present_visibility_centering_and_click(qapp):
    ui = _make_chat_ui()
    try:
        btn = ui.btn_jump_present
        assert not btn.icon().isNull()
        assert "Jump to present" in btn.text()
        assert btn.isHidden()

        ui._open_chat_with("ALICE")
        for i in range(40):
            ui._append_message("ALICE", "Alice", "text", f"Message number {i} " * 4, is_me=(i % 2 == 0))
        ui.chat_layout.activate()
        for _ in range(5):
            qapp.processEvents()

        # Finish settle at bottom -> button stays hidden.
        ui.scroll_manager.release()
        bar = ui.chat_scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        qapp.processEvents()
        assert bar.maximum() > JUMP_TO_PRESENT_THRESHOLD_PX
        assert btn.isHidden()

        # Scroll up past threshold -> button appears horizontally centered in chat viewport.
        bar.setValue(0)
        qapp.processEvents()
        assert not btn.isHidden()

        vp = ui.chat_scroll.viewport().geometry()
        expected_x = vp.x() + (vp.width() - btn.width()) // 2
        assert abs(btn.x() - expected_x) <= 1

        # Resizing window keeps button horizontally centered.
        ui.resize(1100, 650)
        qapp.processEvents()
        vp2 = ui.chat_scroll.viewport().geometry()
        expected_x2 = vp2.x() + (vp2.width() - btn.width()) // 2
        assert abs(btn.x() - expected_x2) <= 1

        # Clicking the button hides it and smoothly animates back to bottom.
        seen_values = []
        bar.valueChanged.connect(seen_values.append)
        btn.click()
        qapp.processEvents()
        assert btn.isHidden()
        assert ui.scroll_manager.wants_bottom
        assert ui.scroll_manager._anim is not None
        assert bar.value() < bar.maximum()

        deadline = time.monotonic() + 1.5
        while ui.scroll_manager._anim is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)

        assert ui.scroll_manager._anim is None
        assert bar.value() == bar.maximum()
        assert btn.isHidden()
        assert any(0 < v < bar.maximum() for v in seen_values)

        # User scroll action cancels an in-progress smooth scroll and restores button if above threshold.
        ui.scroll_manager.release()
        bar.setValue(0)
        qapp.processEvents()
        assert not btn.isHidden()
        btn.click()
        qapp.processEvents()
        assert ui.scroll_manager._anim is not None
        ui.scroll_manager._on_user_action(None)
        qapp.processEvents()
        assert ui.scroll_manager._anim is None
        assert not ui.scroll_manager.is_settling
        assert not btn.isHidden()

        # Scroll up again then deactivate chat -> button hides and cancels any animation.
        btn.click()
        qapp.processEvents()
        assert ui.scroll_manager._anim is not None

        ui._deactivate_chat()
        qapp.processEvents()
        assert ui.scroll_manager._anim is None
        assert btn.isHidden()
    finally:
        ui.shutdown()
        ui.close()
        ui.deleteLater()
        qapp.processEvents()
