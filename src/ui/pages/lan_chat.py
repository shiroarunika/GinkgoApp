"""Jendela chat LAN (PySide6). Logika dipecah ke paket chat/ - lihat chat/mixins/."""
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QWidget

from utils import unc_paths as unc_paths
from data.fixed_groups import (
    EXPIRY_CHECK_INTERVAL,
    load_fixed_groups,
)
from networking import LANMessenger
from appearance import theme

from ui.chat import HistoryManager, ProfileManager
from ui.chat.group_store import GroupStore
from ui.chat.signals import ChatSignals
from ui.chat.mixins.cleanup import CleanupMixin
from ui.chat.mixins.polls import PollMixin
from ui.chat.mixins.reactions import ReactionMixin
from ui.chat.mixins.search import SearchMixin
from ui.chat.mixins import (
    BuildUIMixin,
    SidebarMixin,
    NetEventsMixin,
    ReplyMixin,
    FileTransferMixin,
    ComposerMixin,
    AttachmentMixin,
    VoiceNoteMixin,
    CallMixin,
    ChatViewMixin,
    ScrollingMixin,
    TypingMixin,
)


class LanChatUI(BuildUIMixin, SidebarMixin, NetEventsMixin, ReplyMixin, FileTransferMixin, ComposerMixin, AttachmentMixin, VoiceNoteMixin, CallMixin, ChatViewMixin, ScrollingMixin, TypingMixin, CleanupMixin, PollMixin, ReactionMixin, SearchMixin, QWidget):
    """Jendela chat utama. Perilakunya disusun dari mixin di chat/mixins/;
    class ini hanya memegang state, jaringan, dan event level-jendela."""

    # Urutan item di chat_layout: [0] label "kosong", [1] baris tombol
    # "Muat pesan lama", [2..] bubble pesan.
    BUBBLE_START_INDEX = 2

    def __init__(self, username: str, parent=None):
        super().__init__(parent)
        self.username = username
        self.setStyleSheet(theme.stylesheet_for("main_window"))

        # ---- State (setara versi Tkinter) ----
        self.peer_rows = {}              # id (peer/group/broadcast) -> QWidget row di sidebar
        fixed_groups = load_fixed_groups()
        self.history = HistoryManager(on_error=lambda msg: self.signals.data_warning.emit(msg))
        self.history.purge_groups(keep_ids=set(fixed_groups.keys()))
        self.active_peer_id = None
        self._shutdown_done = False
        self._group_store = GroupStore(fixed_groups)
        self._groups_lock = self._group_store.lock
        # group_id -> {"name":, "members": [peer_id,...], "absent": {id}, "left": {id}, ...}.
        self.active_groups = self._group_store.groups
        self._slow_mode_last = {}
        self.active_broadcasts = {}      # bcast_id -> {"name":, "members": [ip,...]}
        self.unread_peers = set()
        self.last_notified = {}          # peer_id -> time.monotonic() pesan masuk terakhir; yang terbaru tampil paling atas
        self.chat_images = []            # keep-alive reference untuk QPixmap gambar chat
        self.status_labels = {}          # msg_id -> QLabel status (update instan tanpa render ulang)
        self.profile = ProfileManager(   # foto profil + ganti foto/nama (self.profile_cache = property)
            my_id_getter=lambda: self.net.my_id,
            username_getter=lambda: self.username,
            on_username_changed=self._apply_new_username,
            on_picture_changed=self._on_profile_picture_changed,
            on_missing_photo=lambda pid: self.net.retry_missing_pp_once(pid) if hasattr(self, "net") and hasattr(self.net, "retry_missing_pp_once") else False,
        )
        self.bubble_by_msg_id = {}       # msg_id -> QWidget bubble (untuk scroll-to saat klik quote)
        self._file_transfers = {}        # transfer_id -> {"target_id", "track_status"} untuk transfer file yang masih berjalan
        self._recv_file_paths = {}       # (sender_id, path akhir) -> jumlah callback selesai yang ditunggu

        # --- Reply/Quote state ---
        self.reply_target = None         # dict {"msg_id","sender","preview"} - pesan yang sedang dibalas, atau None
        self._chat_drafts = {}           # target_id -> teks draft belum dikirim (terisolasi per chat)

        # --- Infinite scroll (load pesan lama) ---
        self.BATCH_SIZE = 20             # jumlah pesan per batch render
        self.rendered_msg_count = {}     # target_id -> berapa pesan (dari belakang) sudah dirender
        self.is_loading_older = False    # flag anti-trigger ganda saat load sedang berjalan
        # Penjaga posisi scroll: self.scroll_manager (ScrollManager), dibuat di _build_chat_area.

        # Indikator mengetik. Sisi terima: peer_id -> QTimer kedaluwarsa; bubble sementara
        # hanya ada di chat privat yang sedang terbuka. Sisi kirim: lihat chat/mixins/typing.py.
        self._typing_in = {}
        self._typing_bubble = None
        self._typing_target = None       # peer yang sedang kita beri tahu "mengetik" (None = tidak ada)
        self._typing_last_sent = 0.0
        self.signals = ChatSignals()
        self._connect_signals()

        self._build_ui()
        unc_paths.refresh_async()        # daftar folder yang di-share dibaca di latar (untuk paste -> UNC)
        self.text_input.textChanged.connect(self._on_input_text_changed)
        self.text_input.user_typed.connect(self._close_emoji_panel_on_typing)
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self._close_active_chat)
        self._find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self._find_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._find_shortcut.activated.connect(self._open_chat_search)
        self._init_resize_timer()
        self._init_checking_timer()
        self._init_cleanup()
        self.setAcceptDrops(True)

        # ---- Jaringan ----
        self.net = LANMessenger(
            username=self.username,
            on_peer_found=self._on_peer_found_threadsafe,
            on_peer_left=self._on_peer_left_threadsafe,
            on_message=self._on_message_threadsafe,
            on_file_received=self._on_file_received_threadsafe,
        )
        self.net.on_group_invite = self._on_group_invite_threadsafe
        self.net.on_call_event = self.signals.call_event.emit      # dari thread jaringan: signal Qt = aman
        self.net.on_group_message = self._on_group_message_threadsafe
        self.net.on_group_file = self._on_group_file_threadsafe
        self.net.on_group_leave = self._on_group_leave_threadsafe
        self.net.on_group_kick = self._on_group_kick_threadsafe
        self.net.on_group_poll = self.signals.group_poll_received.emit
        self.net.on_reaction = self.signals.reaction_received.emit
        self.net.on_group_invite_request = self._on_group_invite_request_threadsafe
        self.net.on_group_presence = self._on_group_presence_threadsafe
        self.net.on_group_members = self._on_group_members_threadsafe
        self.net.on_network_lost = self._on_network_lost_threadsafe
        self.net.on_pp_received = self._on_pp_received_threadsafe
        self.net.on_typing = lambda peer_id, active: self.signals.typing_changed.emit(peer_id, active)
        self.net.on_message_status = self._on_message_status_threadsafe
        if hasattr(self.net, "on_peer_status_changed"):
            self.net.on_peer_status_changed = self._on_peer_status_changed_threadsafe
        if hasattr(self.net, "on_file_offer"):
            self.net.on_file_offer = self._on_file_offer_threadsafe
        self.net.on_file_progress = self._on_file_progress_threadsafe
        self.net.on_file_request = self._on_file_request_threadsafe
        self.net.on_security_event = self._on_security_event_threadsafe
        self.net.group_lookup = self._group_store.lookup     # dipakai untuk memeriksa keanggotaan tawaran file grup
        self.net.group_snapshot = self._group_store.snapshot  # dipakai pemeriksaan keanggotaan grup berkala

        self._purge_idle_peers_at_start()   # sebelum jaringan jalan: sisa sesi lalu dibersihkan
        self._group_store.init_absent_for_self(self.net.my_id)
        self._purge_expired_fixed_groups()
        self._fixed_expiry_timer = QTimer(self)
        self._fixed_expiry_timer.setInterval(EXPIRY_CHECK_INTERVAL * 1000)
        self._fixed_expiry_timer.timeout.connect(self._purge_expired_fixed_groups)
        self._fixed_expiry_timer.start()
        self._refresh_peer_list()
        self._data_warning_shown = False
        startup_errors = self.net.start()
        if startup_errors:
            error_text = "\n".join(startup_errors)
            self.signals.startup_warning.emit(error_text)

        self._load_my_profile_ui()
        self._refresh_peer_list()
        self._start_cleanup_timers()

    def _save_fixed_groups(self):
        self._group_store.save_fixed()

    def _purge_expired_fixed_groups(self):
        expired = self._group_store.expired_ids(self.net.my_id)
        if not expired:
            return
        for gid in expired:
            self._group_store.pop(gid)
            self.unread_peers.discard(gid)
            self._chat_drafts.pop(gid, None)
            self._slow_mode_last.pop(gid, None)
            self._clear_staged_for_target(gid)
            self.history.delete(gid)
            if self.active_peer_id == gid:
                self._deactivate_chat()
        self._save_fixed_groups()
        self._refresh_peer_list()

    def _purge_group_history(self):
        """Grup sementara hanya hidup selama aplikasi berjalan: riwayatnya ikut dihapus saat keluar."""
        for gid in self._group_store.temporary_ids():
            self.history.delete(gid)

    def on_peer_security_changed(self, peer_id: str):
        """Dipanggil halaman Security saat status peer berubah (blokir/buka blokir/percayai kunci/IP)."""
        self._refresh_peer_list(immediate=True)
        self._update_private_header_status(peer_id)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.active_peer_id:
            self._resize_render_timer.start(150)

    def _init_resize_timer(self):
        """Panggil sekali di __init__ - lihat instruksi di bawah."""
        self._resize_render_timer = QTimer(self)
        self._resize_render_timer.setSingleShot(True)
        self._resize_render_timer.timeout.connect(self._render_active_chat_after_resize)

    def _init_checking_timer(self):
        """Segarkan label "Memeriksa…" di header chat privat (dijalankan hanya saat chat privat terbuka)."""
        self._header_checking = False
        self._checking_timer = QTimer(self)
        self._checking_timer.setInterval(400)
        self._checking_timer.timeout.connect(self._poll_header_checking)

    def _render_active_chat_after_resize(self):
        if not self.active_peer_id:
            return
        try:
            from ui.chat import voice as _voice
            player = getattr(_voice, "_current_player", None)
            if player is not None and getattr(player, "playing", False):
                # Jangan hancurkan bubble saat pesan suara sedang diputar; jadwalkan ulang sebentar lagi.
                self._resize_render_timer.start(500)
                return
        except Exception:
            pass
        self._render_chat_history(self.active_peer_id, keep_loaded=True)

    def shutdown(self):
        """Hentikan seluruh timer, media, jaringan, dan penulis histori secara bersih & idempoten."""
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        for tname in ("_resize_render_timer", "_checking_timer", "_fixed_expiry_timer",
                      "_retention_timer", "_idle_timer", "_typing_idle_timer"):
            timer = getattr(self, tname, None)
            if timer is not None:
                try:
                    timer.stop()
                except Exception:
                    pass
        for t in list(getattr(self, "_typing_in", {}).values()):
            try:
                t.stop()
            except Exception:
                pass
        if hasattr(self, "_call_stop_ringtone"):
            try:
                self._call_stop_ringtone()
            except Exception:
                pass
        call_window = getattr(self, "_call_window", None)
        if call_window is not None:
            try:
                call_window._finished = True
                call_window.close()
            except Exception:
                pass
            self._call_window = None
        call_audio = getattr(self, "_call_audio", None)
        if call_audio is not None:
            try:
                call_audio.stop()
            except Exception:
                pass
            self._call_audio = None
        voice_rec = getattr(self, "_voice_recorder", None)
        if voice_rec is not None:
            try:
                voice_rec.cancel()
            except Exception:
                pass
        if hasattr(self, "_clear_all_staged"):
            try:
                self._clear_all_staged()
            except Exception:
                pass
        try:
            self._save_fixed_groups()
        except Exception:
            pass
        if hasattr(self, "net"):
            try:
                self.net.stop()
            except Exception:
                pass
        if hasattr(self, "history"):
            try:
                self._purge_group_history()
            except Exception:
                pass
            try:
                self.history.stop()      # tulis histori yang masih tertunda di penulis latar
            except Exception:
                pass

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
