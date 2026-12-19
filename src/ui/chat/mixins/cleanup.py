"""Pembersihan otomatis: retensi riwayat pesan, dan peer baru yang offline tanpa interaksi."""
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from config import reader as configreader
from data import userdata as userdata

RETENTION_CHECK_MS = 60 * 60 * 1000   # selama aplikasi terbuka, histori diperiksa tiap jam
IDLE_CHECK_MS = 1000                  # penghapusan peer yang ditunda diperiksa ulang tiap detik


class _PurgeBridge(QObject):
    finished = Signal()               # dipancarkan thread latar, diterima di thread UI


class CleanupMixin:
    """Pembersihan otomatis.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    def _init_cleanup(self):
        self._idle_pending = set()      # peer offline yang menunggu dihapus
        self._purge_running = False
        self._purge_again = False
        self._purge_bridge = _PurgeBridge(self)
        self._purge_bridge.finished.connect(self._on_purge_finished, Qt.ConnectionType.QueuedConnection)

    def _start_cleanup_timers(self):
        self._retention_timer = QTimer(self)
        self._retention_timer.setInterval(RETENTION_CHECK_MS)
        self._retention_timer.timeout.connect(self.apply_retention)
        self._retention_timer.start()
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(IDLE_CHECK_MS)
        self._idle_timer.timeout.connect(self._flush_idle_removals)
        QTimer.singleShot(0, self, self.apply_retention)

    # ------------------------------------------------------------------
    # RETENSI RIWAYAT

    @staticmethod
    def _retention_cutoff():
        """Pesan sebelum waktu (epoch) ini dibuang. None = tidak pernah."""
        days = configreader.HISTORY_RETENTION_DAYS.get(configreader.history_retention)
        return None if days is None else time.time() - days * 86400

    def apply_retention(self):
        """Terapkan pilihan retensi sekarang (saat start, tiap jam, dan saat slider diubah)."""
        cutoff = self._retention_cutoff()
        if cutoff is None:
            return
        self._purge_open_histories(cutoff)
        if self._purge_running:
            self._purge_again = True    # pilihan berubah selagi berjalan: ulangi sesudahnya
            return
        self._purge_running = True
        mode = configreader.history_retention
        history, bridge = self.history, self._purge_bridge

        def work():
            try:
                history.purge_files(cutoff, lambda: configreader.history_retention == mode)
            except Exception as e:
                userdata.log_exception("History retention failed", e, "WARN")
            finally:
                bridge.finished.emit()

        threading.Thread(target=work, name="history-retention", daemon=True).start()

    def _on_purge_finished(self):
        self._purge_running = False
        if self._purge_again:
            self._purge_again = False
            self.apply_retention()
            return
        cutoff = self._retention_cutoff()
        if cutoff is not None:          # chat yang dibuka selagi thread latar berjalan
            self._purge_open_histories(cutoff)

    def _purge_open_histories(self, cutoff: float):
        changed = self.history.purge_cached(cutoff)
        if self.active_peer_id in changed:
            self._render_chat_history(self.active_peer_id, keep_loaded=True)

    # ------------------------------------------------------------------
    # PEER BARU TANPA INTERAKSI

    def _purge_idle_peers_at_start(self):
        removed = self.net.purge_idle_new_peers(self.history.has_history)
        if removed:
            userdata.log(f"[INFO] {len(removed)} new peer(s) with no interaction from the previous session were removed.")

    def _queue_idle_removal(self, peer_id: str):
        """Peer baru saja offline: hapus kalau ia peer baru yang belum pernah berinteraksi."""
        if self.net.is_idle_new(peer_id):
            self._idle_pending.add(peer_id)
            self._flush_idle_removals()
            timer = getattr(self, "_idle_timer", None)
            if self._idle_pending and timer is not None and not timer.isActive():
                timer.start()

    def _idle_removal_blocked(self, peer_id: str) -> bool:
        """Ditunda selama chat-nya terbuka, tercatat di grup/broadcast, ada transfer/staged, panggilan, atau Quick Reply."""
        if peer_id == self.active_peer_id:
            return True
        store = getattr(self, "_group_store", None)
        if store is not None:
            if store.has_member(peer_id):
                return True
        elif any(peer_id in info["members"] for info in self.active_groups.values()):
            return True
        if any(r.get("target_id") == peer_id for r in getattr(self, "_file_transfers", {}).values()):
            return True
        if getattr(self, "_staged_images", {}).get(peer_id):
            return True
        if getattr(self, "_call_ui_id", None) is not None or getattr(self, "_call_window", None) is not None:
            return True
        peer_ip = (self.net.get_peers().get(peer_id) or {}).get("ip")
        for b in getattr(self, "active_broadcasts", {}).values():
            members = b.get("members") or ()
            if peer_id in members or (peer_ip and peer_ip in members):
                return True
        from .. import quick_reply
        if peer_id in getattr(quick_reply, "_open_windows", {}):
            return True
        return False

    def _flush_idle_removals(self):
        if not self._idle_pending:
            timer = getattr(self, "_idle_timer", None)
            if timer is not None and timer.isActive():
                timer.stop()
            return
        removed = False
        for peer_id in list(self._idle_pending):
            peer = self.net.get_peers().get(peer_id)
            if peer is None or peer.get("status") != "offline" or not self.net.is_idle_new(peer_id):
                self._idle_pending.discard(peer_id)     # online lagi, sudah berinteraksi, atau hilang
                continue
            if self._idle_removal_blocked(peer_id):
                continue
            self._idle_pending.discard(peer_id)
            if self.history.has_history(peer_id):
                self.net.mark_engaged([peer_id])
            elif self.net.remove_idle_peer(peer_id):
                self.profile.forget_peer(peer_id)
                self.unread_peers.discard(peer_id)
                self.__dict__.get("_chat_drafts", {}).pop(peer_id, None)
                t_in = getattr(self, "_typing_in", {}).pop(peer_id, None)
                if t_in is not None:
                    try:
                        t_in.stop()
                    except Exception:
                        pass
                if hasattr(self, "_clear_staged_for_target"):
                    self._clear_staged_for_target(peer_id)
                removed = True
        if not self._idle_pending:
            timer = getattr(self, "_idle_timer", None)
            if timer is not None and timer.isActive():
                timer.stop()
        if removed:
            self._refresh_peer_list()
