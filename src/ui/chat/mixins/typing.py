"""Indikator "mengetik" (chat privat saja).

KIRIM  : hanya saat chat privat itu sedang terbuka dan kita mengetik. "start" paling sering
         sekali per TYPING_RESEND_SECONDS selama mengetik; "stop" saat kolom dikosongkan,
         pesan terkirim, berhenti mengetik TYPING_IDLE_MS, atau chat ditutup/diganti.
TERIMA : bubble sementara "Typing..." di akhir chat yang sedang terbuka. Hilang saat "stop"
         masuk, saat pesan dari orang itu masuk, atau otomatis TYPING_EXPIRE_MS setelah "start"
         terakhir (jaga-jaga kalau paket "stop" hilang).
"""
import time

from PySide6.QtCore import QTimer

from config import reader as configreader

from ..helpers import classify_target
from ..typing_bubble import TypingBubble

TYPING_RESEND_SECONDS = 3.0
TYPING_IDLE_MS = 4000
TYPING_EXPIRE_MS = 6000


class TypingMixin:
    # ------------------------------------------------------------------ KIRIM
    def _on_input_text_changed(self):
        target = self.active_peer_id
        if not target or classify_target(target) != "private":
            return
        if not self.text_input.toPlainText().strip():
            self._typing_stop()
            return
        if not configreader.typing_indicator_enabled:
            return
        now = time.monotonic()
        if self._typing_target != target or now - self._typing_last_sent >= TYPING_RESEND_SECONDS:
            self.net.send_typing(target, True)
            self._typing_target = target
            self._typing_last_sent = now
        timer = getattr(self, "_typing_idle_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._typing_stop)
            self._typing_idle_timer = timer
        timer.start(TYPING_IDLE_MS)

    def _typing_stop(self):
        timer = getattr(self, "_typing_idle_timer", None)
        if timer is not None:
            timer.stop()
        target, self._typing_target = self._typing_target, None
        if target:
            self.net.send_typing(target, False)

    # ------------------------------------------------------------------ TERIMA
    def _handle_typing(self, peer_id: str, active: bool):
        timer = self._typing_in.get(peer_id)
        if active:
            if timer is None:
                timer = QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(lambda pid=peer_id: self._handle_typing(pid, False))
                self._typing_in[peer_id] = timer
            timer.start(TYPING_EXPIRE_MS)
        elif timer is not None:
            timer.stop()
            timer.deleteLater()
            del self._typing_in[peer_id]
        self._sync_typing_bubble()

    def _sync_typing_bubble(self):
        """Samakan bubble dengan keadaan: ada hanya di chat privat terbuka yang lawannya mengetik."""
        peer = self.active_peer_id
        want = bool(peer) and peer in self._typing_in and classify_target(peer) == "private"
        bubble = self._typing_bubble
        if bubble is not None and (not want or getattr(bubble, "peer_id", None) != peer):
            self.chat_layout.removeWidget(bubble)
            bubble.setParent(None)
            bubble.deleteLater()
            self._typing_bubble = bubble = None
        if want and bubble is None:
            near_bottom = self.scroll_manager.is_near_bottom(80) or self.scroll_manager.wants_bottom
            bubble = TypingBubble(self.profile.get_pixmap(peer))
            bubble.peer_id = peer
            self.chat_layout.addWidget(bubble)
            self._typing_bubble = bubble
            if near_bottom:
                self.scroll_manager.begin(("bottom",), ms=150)

    def _typing_keep_last(self):
        """Dipanggil setelah bubble pesan ditambah di akhir: bubble "Typing" tetap paling bawah."""
        bubble = self._typing_bubble
        if bubble is not None:
            self.chat_layout.removeWidget(bubble)
            self.chat_layout.addWidget(bubble)
