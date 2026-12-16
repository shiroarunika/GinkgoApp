"""Jendela chat LAN (PySide6). Logika dipecah ke paket chat/ - lihat chat/mixins/."""
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QWidget

from utils import unc_paths as unc_paths
from data.fixed_groups import (
    EXPIRY_CHECK_INTERVAL,
    expired_group_ids,
    load_fixed_groups,
    save_fixed_groups,
)
from networking import LANMessenger
from appearance import theme

from ui.chat import HistoryManager, ProfileManager
from ui.chat.signals import ChatSignals
from ui.chat.mixins.cleanup import CleanupMixin
from ui.chat.mixins.polls import PollMixin
from ui.chat.mixins.reactions import ReactionMixin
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
# Kompatibilitas: konstanta ini dulu didefinisikan di modul ini.
from ui.chat.constants import (  # noqa: F401
    ACCEPT_STALL_SECONDS, BUBBLE_MAX_WIDTH_RATIO, GROUP_GAP_SECONDS,
    SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH,
)


class LanChatUI(BuildUIMixin, SidebarMixin, NetEventsMixin, ReplyMixin, FileTransferMixin, ComposerMixin, AttachmentMixin, VoiceNoteMixin, CallMixin, ChatViewMixin, ScrollingMixin, TypingMixin, CleanupMixin, PollMixin, ReactionMixin, QWidget):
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
        self.history = HistoryManager(on_error=lambda msg: self.signals.data_warning.emit(msg))  # histori chat (self.chat_histories = property ke sini)
        self.history.purge_groups(keep_ids=set(fixed_groups.keys()))
        self.active_peer_id = None
        # group_id -> {"name":, "members": [peer_id,...], "absent": {id}, "left": {id}, ...}.
        self.active_groups = {}
        for gid, entry in fixed_groups.items():
            entry["absent"] = set(entry.get("members") or ())
            entry["left"] = set()
            self.active_groups[gid] = entry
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
        )
        self.bubble_by_msg_id = {}       # msg_id -> QWidget bubble (untuk scroll-to saat klik quote)
        self._file_transfers = {}        # transfer_id -> {"target_id", "track_status"} untuk transfer file yang masih berjalan
        self._recv_file_paths = {}       # (sender_id, path akhir) -> jumlah callback selesai yang ditunggu

        # --- Reply/Quote state ---
        self.reply_target = None         # dict {"msg_id","sender","preview"} - pesan yang sedang dibalas, atau None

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
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self._close_active_chat)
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
        self.net.group_lookup = self._lookup_group   # dipakai untuk memeriksa keanggotaan tawaran file grup
        self.net.group_snapshot = self._group_snapshot   # dipakai pemeriksaan keanggotaan grup berkala

        self._purge_idle_peers_at_start()   # sebelum jaringan jalan: sisa sesi lalu dibersihkan
        for g in self.active_groups.values():
            g["absent"] = {m for m in (g.get("members") or ()) if m != self.net.my_id}
        self._purge_expired_fixed_groups()
        self._fixed_expiry_timer = QTimer(self)
        self._fixed_expiry_timer.setInterval(EXPIRY_CHECK_INTERVAL * 1000)
        self._fixed_expiry_timer.timeout.connect(self._purge_expired_fixed_groups)
        self._fixed_expiry_timer.start()
        self._refresh_peer_list()
        startup_errors = self.net.start()
        self._data_warning_shown = False
        if startup_errors:
            error_text = "\n".join(startup_errors)
            self.signals.startup_warning.emit(error_text)

        self._load_my_profile_ui()
        self._refresh_peer_list()
        self._start_cleanup_timers()

    def _save_fixed_groups(self):
        save_fixed_groups(self.active_groups)

    def _purge_expired_fixed_groups(self):
        expired = expired_group_ids(self.active_groups, self.net.my_id)
        if not expired:
            return
        for gid in expired:
            self.active_groups.pop(gid, None)
            self.history.delete(gid)
            if self.active_peer_id == gid:
                self._close_active_chat()
        self._save_fixed_groups()
        self._refresh_peer_list()

    def _purge_group_history(self):
        """Grup sementara hanya hidup selama aplikasi berjalan: riwayatnya ikut dihapus saat keluar."""
        for gid, info in list(self.active_groups.items()):
            if info.get("group_type") != "fixed":
                self.history.delete(gid)

    @property
    def chat_histories(self):
        return self.history._cache

    @property
    def profile_cache(self):
        return self.profile._cache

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
        """Segarkan label "Memeriksa…" di header chat privat (lihat _poll_header_checking)."""
        self._header_checking = False
        self._checking_timer = QTimer(self)
        self._checking_timer.setInterval(400)
        self._checking_timer.timeout.connect(self._poll_header_checking)
        self._checking_timer.start()

    def _render_active_chat_after_resize(self):
        if self.active_peer_id:
            self._render_chat_history(self.active_peer_id, keep_loaded=True)

    def closeEvent(self, event):
        if hasattr(self, "net"):
            self.net.stop()
        if hasattr(self, "history"):
            self._save_fixed_groups()
            self._purge_group_history()
            self.history.stop()      # tulis histori yang masih tertunda di penulis latar
        super().closeEvent(event)
