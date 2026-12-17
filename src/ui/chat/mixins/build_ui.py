"""Konstruksi widget: sidebar, area chat, bar input, dan baris "Muat pesan lama"."""
from PySide6.QtWidgets import (
    QWidget,
    QLabel,
    QPushButton,
    QFrame,
    QSplitter,
    QVBoxLayout,
    QHBoxLayout,
    QScrollArea,
    QLineEdit,
    QSizePolicy,
)
from PySide6.QtCore import QSize, Qt, QTimer

from utils import icons as icons
from appearance import scrollbar_stylesheet, theme, qfont

from ..helpers import AVATAR_SIZE
from ..scroll import ChatScrollBar, ScrollManager
from ..constants import (EMOJI_COLUMNS, EMOJIS, INPUT_BAR_PADDING, INPUT_MIN_HEIGHT,
                         SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH)
from ..attachment_strip import AttachmentStrip
from ..chat_input import ChatInput
from ..header_profile import HeaderProfileArea
from ..vpn_badge import make_vpn_badge
from ..widgets import EmojiPanel


# Jeda sebelum tombol Refresh peer bisa ditekan lagi.
REFRESH_PEERS_COOLDOWN_MS = 5000

# Tinggi tombol New Group / Broadcast / Refresh dan kotak pencarian (sudut bulat = setengah tinggi).
SIDEBAR_CONTROL_HEIGHT = 32

# Tambahan tinggi (px) tiap baris teks di header chat; kecilkan/negatifkan untuk lebih rapat.
HEADER_TEXT_LINE_PAD = 4
# Ukuran ikon (piksel logis) di tombol bar input.
INPUT_ICON_SIZE = 22

# Kartu profil di atas sidebar.
PROFILE_CARD_HEIGHT = 75
PROFILE_PHOTO_CARD_WIDTH = 88
PROFILE_AVATAR_SIZE = 36


class BuildUIMixin:
    """Konstruksi widget: sidebar, area chat, bar input, dan baris "Muat pesan lama".

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # MEMBANGUN UI

    def _build_ui(self):
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setHandleWidth(1)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStyleSheet(f"""
            QSplitter::handle {{ background-color: {theme.border.default}; }}
            QSplitter::handle:hover {{ background-color: {theme.border.splitter_hover}; }}
        """)

        self.sidebar = self._build_sidebar()
        self.chat_area = self._build_chat_area()

        self.splitter.addWidget(self.sidebar)
        self.splitter.addWidget(self.chat_area)
        self.sidebar.setMinimumWidth(SIDEBAR_MIN_WIDTH)
        self.sidebar.setMaximumWidth(SIDEBAR_MAX_WIDTH)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([SIDEBAR_DEFAULT_WIDTH, 900 - SIDEBAR_DEFAULT_WIDTH])

        root_layout.addWidget(self.splitter)

    def sidebar_width(self):
        try:
            return self.sidebar.width()
        except RuntimeError:
            return None

    def apply_sidebar_width(self, width):
        """Pulihkan lebar panel samping yang tersimpan (dijepit ke batas min/maks)."""
        if not isinstance(width, int) or isinstance(width, bool):
            return
        width = max(SIDEBAR_MIN_WIDTH, min(SIDEBAR_MAX_WIDTH, width))
        total = max(self.splitter.width(), 900)
        self.splitter.setSizes([width, max(1, total - width)])

    def _build_sidebar(self) -> QWidget:
        sidebar = QWidget()
        sidebar.setObjectName("chatSidebar")
        sidebar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        sidebar.setStyleSheet(theme.stylesheet_for("sidebar_peer_list"))

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QWidget()
        header.setFixedHeight(60)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 10, 10, 10)

        self.my_pp_label = QLabel()
        self.my_pp_label.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.my_pp_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.my_pp_label.setToolTip("Click to change your profile photo")
        self.my_pp_label.mousePressEvent = lambda event: self.profile.change_picture(self)
        header_layout.addWidget(self.my_pp_label)
        header_layout.addSpacing(5)

        self.my_name_label = QLabel(self.username)
        self.my_name_label.setFont(qfont("SemiBold", 12))
        self.my_name_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.my_name_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.my_name_label.setToolTip("Click to change your name")
        self.my_name_label.mousePressEvent = lambda event: self.profile.change_username(self)
        self.my_name_label.setStyleSheet("padding-top: 4px;")
        header_layout.addWidget(self.my_name_label, stretch=1)
        layout.addWidget(header)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(6, 6, 6, 0)
        action_row.setSpacing(8)
        self.btn_new_group = QPushButton()
        self._set_labeled_icon(self.btn_new_group, "create", "New Group", "👥")
        self.btn_new_group.clicked.connect(self._open_create_group_dialog)
        self.btn_new_broadcast = QPushButton()
        self._set_labeled_icon(self.btn_new_broadcast, "broadcast", "Broadcast", "📢")
        self.btn_new_broadcast.clicked.connect(self._open_create_broadcast_dialog)
        for b in (self.btn_new_group, self.btn_new_broadcast):
            b.setFixedHeight(SIDEBAR_CONTROL_HEIGHT)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.sidebar_button.background};
                    color: {theme.text.primary};
                    border: 1px solid {theme.border.default};
                    border-radius: {SIDEBAR_CONTROL_HEIGHT // 2}px;
                    padding: 0 14px; font-size: 8pt;
                }}
                QPushButton:hover {{ background-color: {theme.sidebar_button.hover}; }}
                QPushButton:pressed {{ background-color: {theme.sidebar_button.pressed}; }}
            """)
            action_row.addWidget(b)
        layout.addLayout(action_row)

        search_row = QHBoxLayout()
        search_row.setContentsMargins(6, 6, 6, 6)
        search_row.setSpacing(6)

        self.peer_search = QLineEdit()
        self.peer_search.setPlaceholderText("Search contact...")
        self.peer_search.textChanged.connect(self._refresh_peer_list)
        self.peer_search.setFixedHeight(SIDEBAR_CONTROL_HEIGHT)
        self.peer_search.setStyleSheet(f"""
            QLineEdit {{
                background-color: {theme.sidebar.search_background}; color: {theme.text.primary};
                border: 1px solid {theme.sidebar.search_border};
                border-radius: {SIDEBAR_CONTROL_HEIGHT // 2}px;
                padding: 0 14px;
            }}
            QLineEdit:focus {{ border: 1px solid {theme.dialog.input_focus}; }}
        """)
        search_row.addWidget(self.peer_search, stretch=1)

        self.btn_refresh_peers = QPushButton()
        self._set_button_icon(self.btn_refresh_peers, "refresh", "🔄", 16)
        self.btn_refresh_peers.setFixedSize(SIDEBAR_CONTROL_HEIGHT, SIDEBAR_CONTROL_HEIGHT)
        self.btn_refresh_peers.setToolTip("Announce yourself again (broadcast discovery) and look for peers")
        self.btn_refresh_peers.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_peers.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.sidebar_button.background};
                color: {theme.text.primary};
                border: 1px solid {theme.border.default};
                border-radius: {SIDEBAR_CONTROL_HEIGHT // 2}px; padding: 0;
            }}
            QPushButton:hover {{ background-color: {theme.sidebar_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.sidebar_button.pressed}; }}
            QPushButton:disabled {{ background-color: {theme.sidebar_button.background}; color: {theme.text.muted}; }}
        """)
        self.btn_refresh_peers.clicked.connect(self._refresh_peers_clicked)
        search_row.addWidget(self.btn_refresh_peers)
        layout.addLayout(search_row)

        self.peer_scroll = QScrollArea()
        self.peer_scroll.setWidgetResizable(True)
        self.peer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.peer_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
        self.peer_scroll.viewport().setStyleSheet("background: transparent;")

        self.peer_list_container = QWidget()
        self.peer_list_container.setStyleSheet("background: transparent;")
        self.peer_list_layout = QVBoxLayout(self.peer_list_container)
        self.peer_list_layout.setContentsMargins(0, 0, 0, 0)
        self.peer_list_layout.setSpacing(0)
        self.peer_list_layout.addStretch(1)

        self.peer_scroll.setWidget(self.peer_list_container)
        layout.addWidget(self.peer_scroll, stretch=1)

        return sidebar

    def _refresh_peers_clicked(self):
        """Tembak ulang discovery seperti saat app baru menyala (hello pada detik 0 dan 2).
        Tombol dikunci sebentar supaya klik berulang tidak membanjiri jaringan besar."""
        self.btn_refresh_peers.setEnabled(False)
        QTimer.singleShot(REFRESH_PEERS_COOLDOWN_MS, lambda: self.btn_refresh_peers.setEnabled(True))
        # IP dihitung ulang + socket discovery dibuat ulang (kabel putus-sambung) + hello.
        self.net.refresh_discovery()

    def _build_chat_area(self) -> QWidget:
        chat_area = QWidget()
        chat_area.setStyleSheet(theme.stylesheet_for("main_window"))

        layout = QVBoxLayout(chat_area)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.chat_header = QWidget()
        self.chat_header.setFixedHeight(58)
        self.chat_header.setObjectName("chatHeader")
        self.chat_header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.chat_header.setStyleSheet(f"""
            QWidget#chatHeader {{
                background-color: {theme.header.background};
                border-bottom: 1px solid {theme.border.default};
            }}
        """)
        self.chat_header.hide()   # header baru tampil setelah sebuah chat dibuka
        self.chat_header_layout = QHBoxLayout(self.chat_header)
        # Kiri 7 + padding area profil 8 = 15: foto tetap di posisi semula.
        self.chat_header_layout.setContentsMargins(7, 5, 15, 5)

        # Klik foto/nama/status = profil (grup: daftar anggota, pribadi: profil kontak). Hanya area
        # ini yang bisa diklik, bukan seluruh header.
        self.chat_header_profile = HeaderProfileArea()
        self.chat_header_profile.clicked.connect(self._on_profile_clicked)
        self.chat_header_layout.addWidget(self.chat_header_profile)

        self.chat_header_avatar = QLabel()
        self.chat_header_avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.chat_header_avatar.setStyleSheet("background: transparent;")
        self.chat_header_profile.body.addWidget(self.chat_header_avatar)

        header_text_layout = QVBoxLayout()
        header_text_layout.setContentsMargins(0, 0, 0, 0)
        header_text_layout.setSpacing(0)
        self.chat_header_name = QLabel("Select a contact to start chatting")
        self.chat_header_name.setFont(qfont("SemiBold", 10))
        self.chat_header_name.setStyleSheet(f"color: {theme.text.primary}; background: transparent; padding: 0; margin: 0;")
        self.chat_header_name.setContentsMargins(0, 0, 0, 0)
        self.chat_header_status = QLabel("")
        self.chat_header_status.setFont(qfont("Regular", 8))
        self.chat_header_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; padding: 0; margin: 0;")
        self.chat_header_status.setContentsMargins(0, 0, 0, 0)
        # Tinggi label dipas ke tinggi font (tanpa ruang kosong), nama menempel ke bawah dan
        # status ke atas, sehingga keduanya benar-benar berdekatan.
        for lbl, align in ((self.chat_header_name, Qt.AlignmentFlag.AlignBottom),
                           (self.chat_header_status, Qt.AlignmentFlag.AlignTop)):
            lbl.setAlignment(align | Qt.AlignmentFlag.AlignLeft)
            lbl.setFixedHeight(lbl.fontMetrics().ascent() + lbl.fontMetrics().descent() + HEADER_TEXT_LINE_PAD)
        # Badge VPN di samping nama; hanya tampil di chat privat dengan peer yang is_vpn (lihat chat_view).
        self.chat_header_vpn = make_vpn_badge()
        self.chat_header_vpn.hide()
        header_name_row = QHBoxLayout()
        header_name_row.setContentsMargins(0, 0, 0, 0)
        header_name_row.setSpacing(6)
        header_name_row.addWidget(self.chat_header_name)
        header_name_row.addWidget(self.chat_header_vpn, 0, Qt.AlignmentFlag.AlignVCenter)
        header_name_row.addStretch(1)
        header_text_layout.addLayout(header_name_row)
        header_text_layout.addWidget(self.chat_header_status)
        self.chat_header_profile.body.addLayout(header_text_layout)
        # Buka ulang konfirmasi ID/IP yang berubah, tepat di sebelah profil. Tampil hanya selama masih
        # ada yang menunggu keputusan (lihat _refresh_verify_button di mixins/net_events.py).
        self.btn_verify_peer = QPushButton("Verify")
        self.btn_verify_peer.setFixedHeight(22)
        self.btn_verify_peer.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_verify_peer.setToolTip("This peer's ID key or IP changed. Click to review.")
        self.btn_verify_peer.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 6px; padding: 0 8px; font-size: 7pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
        )
        self.btn_verify_peer.clicked.connect(self._on_verify_peer_clicked)
        self.btn_verify_peer.hide()
        self.chat_header_layout.addWidget(self.btn_verify_peer, 0, Qt.AlignmentFlag.AlignVCenter)
        self.chat_header_layout.addStretch(1)

        # Telepon suara: kotak seukuran tombol header lain (sudut 4 px, warna bubble_button). Ikon:
        # assets/icons/phone.png; tanpa file itu dipakai emoji. Tampil hanya di chat pribadi.
        self.btn_call = QPushButton()
        self.btn_call.setFixedSize(32, 32)
        self.btn_call.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_call.setToolTip("Voice call")
        self.btn_call.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 0px; font-size: 11pt; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
            f"QPushButton:disabled {{ background-color: {theme.bubble_button.background}; color: {theme.text.muted}; }}"
        )
        self._set_button_icon(self.btn_call, "phone", "📞", 18)
        self.btn_call.clicked.connect(self._on_call_clicked)
        self.btn_call.hide()
        self.chat_header_layout.addWidget(self.btn_call)

        # Grup: siapa pun anggotanya boleh menambah orang. Tampil hanya di chat grup.
        self.btn_add_person = QPushButton("+ Add Person")
        self.btn_add_person.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add_person.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 4px 10px; font-size: 8pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
        )
        self.btn_add_person.clicked.connect(self._add_person_to_group)
        self.btn_add_person.hide()
        self.chat_header_layout.addWidget(self.btn_add_person)

        layout.addWidget(self.chat_header)

        self.chat_scroll = QScrollArea()
        self.chat_scroll.setVerticalScrollBar(ChatScrollBar(self.chat_scroll))
        self.chat_scroll.setWidgetResizable(True)
        simple_scrollbar = scrollbar_stylesheet()
        self.chat_scroll.setStyleSheet(theme.stylesheet_for("chat_display") + simple_scrollbar)
        self.chat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Scroll mentok ke atas -> otomatis muat pesan lama (pelengkap tombol
        # "Muat pesan lama"). Penjagaan posisi scroll (rangeChanged/actionTriggered)
        # dikelola ScrollManager.
        _bar = self.chat_scroll.verticalScrollBar()
        _bar.valueChanged.connect(self._on_chat_scroll_changed)
        self.scroll_manager = ScrollManager(
            self.chat_scroll,
            on_settle_end=self._on_scroll_settle_end,
            on_user_scroll=self._on_user_scroll_release,
        )

        self.chat_container = QWidget()
        self.chat_container.setObjectName("chatContainer")
        self.chat_layout = QVBoxLayout(self.chat_container)
        self.chat_layout.setContentsMargins(10, 10, 10, 10)
        self.chat_layout.setSpacing(1)
        self.load_more_row = self._make_load_more_row()
        self.chat_layout.addWidget(self.load_more_row)
        self.chat_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.chat_scroll.setWidget(self.chat_container)
        layout.addWidget(self.chat_scroll, stretch=1)

        self.empty_state_label = QLabel("Select a contact on the left to start chatting")
        self.empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state_label.setStyleSheet(f"color: {theme.text.muted};")
        self.chat_layout.insertWidget(0, self.empty_state_label)

        input_bar = self._build_input_bar()
        layout.addWidget(input_bar)

        return chat_area

    def _build_input_bar(self) -> QWidget:
        wrapper = QWidget()
        wrapper.setStyleSheet(theme.stylesheet_for("input_bar"))
        wrapper_layout = QVBoxLayout(wrapper)
        wrapper_layout.setContentsMargins(0, 0, 0, 0)
        wrapper_layout.setSpacing(0)

        # --- Preview reply (muncul di atas input, HANYA saat sedang membalas) ---
        self.reply_preview_bar = QWidget()
        self.reply_preview_bar.setFixedHeight(36)
        self.reply_preview_bar.setStyleSheet(
            f"background-color: {theme.reply_bar.background}; border-top: 1px solid {theme.border.default};"
        )
        reply_layout = QHBoxLayout(self.reply_preview_bar)
        reply_layout.setContentsMargins(10, 4, 10, 4)

        self.reply_preview_label = QLabel("")
        self.reply_preview_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reply_preview_label.setFont(qfont("Regular", 8))
        self.reply_preview_label.setStyleSheet(f"color: {theme.reply_bar.text}; background: transparent;")
        reply_layout.addWidget(self.reply_preview_label, stretch=1)

        btn_cancel_reply = QPushButton("✕")
        btn_cancel_reply.setFixedSize(20, 20)
        btn_cancel_reply.setStyleSheet(
            f"QPushButton {{ color: {theme.text.secondary}; background: transparent; border: none; }}"
            f"QPushButton:hover {{ color: {theme.status.failed}; }}"
        )
        btn_cancel_reply.clicked.connect(self._cancel_reply)
        reply_layout.addWidget(btn_cancel_reply)

        self.reply_preview_bar.hide()
        wrapper_layout.addWidget(self.reply_preview_bar)

        # --- Pratinjau lampiran gambar (naik di atas bar input; hanya saat ada gambar) ---
        self._staged_images = {}      # target_id -> [path] gambar yang menunggu dikirim
        self._caption_jobs = {}       # job_id -> (caption, reply): kiriman chat pribadi
        self._caption_batches = {}    # transfer_id -> batch: kiriman grup/broadcast
        self.attachment_strip = AttachmentStrip()
        self.attachment_strip.removed.connect(self._remove_staged_image)
        wrapper_layout.addWidget(self.attachment_strip)

        # --- Bar input asli ---
        # Tinggi bar mengikuti kotak ketik (lihat _on_input_height_changed). Tombol-tombol ditaruh
        # di grup setinggi baris awal yang menempel ke bawah: saat diam posisinya sama seperti
        # sebelumnya, dan saat kotak ketik memanjang ke atas tombol tetap rapi di bawah.
        bar = QWidget()
        bar.setObjectName("inputBar")
        bar.setFixedHeight(INPUT_MIN_HEIGHT + INPUT_BAR_PADDING)
        self.input_row = bar
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        group_height = INPUT_MIN_HEIGHT + 12
        bar.setStyleSheet(
            f"#inputBar {{ background-color: {theme.composer.bar_background};"
            f" border: 1px solid {theme.border.default}; border-radius: 28px; margin: 8px 8px; }}"
        )
        
        left = QWidget()
        left.setFixedHeight(group_height)
        left.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        left_layout = QHBoxLayout(left)
        left_layout.setContentsMargins(8, 0, 0, 0)
        left_layout.setSpacing(6)
        left.setStyleSheet("background-color: transparent;")
        

        self.btn_attach = QPushButton()
        self._set_button_icon(self.btn_attach, "send_file", "📎")
        self.btn_attach.setFixedSize(40, 40)
        self.btn_attach.setToolTip("Send a file")
        self.btn_attach.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}"
        )
        self.btn_attach.clicked.connect(self._on_attach_clicked)
        left_layout.addWidget(self.btn_attach)

        self.btn_emoji = QPushButton()
        self._set_button_icon(self.btn_emoji, "Emoji", "🙂")
        self.btn_emoji.setFixedSize(40, 40)
        self.btn_emoji.setToolTip("Emoji")
        self.btn_emoji.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}"
        )
        self.btn_emoji.clicked.connect(self._toggle_emoji_panel)
        left_layout.addWidget(self.btn_emoji)

        # Tombol kirim folder: menggantikan tombol emoji sementara setelah tombol file diklik
        # (lihat AttachmentMixin._set_folder_mode). Ikon: supportfile/send_folder.png.
        self.btn_folder = QPushButton()
        self._set_button_icon(self.btn_folder, "send_folder", "📁")
        self.btn_folder.setFixedSize(40, 40)
        self.btn_folder.setToolTip("Send a folder")
        self.btn_folder.setStyleSheet(self.btn_emoji.styleSheet())
        self.btn_folder.clicked.connect(self._open_folder_dialog)
        self.btn_folder.hide()
        left_layout.addWidget(self.btn_folder)
        # Tombol polling: tampil bersama tombol folder, khusus Fixed Group.
        self.btn_poll = QPushButton()
        self._set_button_icon(self.btn_poll, "poll", "📊")   # supportfile/poll.png
        self.btn_poll.setFixedSize(40, 40)
        self.btn_poll.setToolTip("Create a poll")
        self.btn_poll.setStyleSheet(self.btn_emoji.styleSheet())
        self.btn_poll.clicked.connect(self._open_create_poll)
        self.btn_poll.hide()
        left_layout.addWidget(self.btn_poll)
        self._folder_mode = False
        self._folder_mode_timer = QTimer(self)
        self._folder_mode_timer.setSingleShot(True)
        self._folder_mode_timer.timeout.connect(lambda: self._set_folder_mode(False))
        # Kolom kiri: tombol Expand di atas, tombol file/emoji tetap menempel di bawah.
        self.btn_expand = QPushButton("▲ Expand")
        self.btn_expand.setFixedHeight(26)
        self.btn_expand.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_expand.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; color: {theme.text.primary};"
            f" border-radius: 13px; border: none; padding: 0 12px; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}")
        self.btn_expand.clicked.connect(self._toggle_input_expand)
        self.btn_expand.hide()
        left_column = QWidget()
        left_column.setStyleSheet("background-color: transparent;")
        column_layout = QVBoxLayout(left_column)
        column_layout.setContentsMargins(0, 0, 0, 0)
        column_layout.setSpacing(0)
        self.expand_column = column_layout
        column_layout.addWidget(self.btn_expand, 0, Qt.AlignmentFlag.AlignHCenter)
        column_layout.addStretch(1)
        column_layout.addWidget(left)
        left_column.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        layout.addWidget(left_column)

        self.text_input = ChatInput()
        self.text_input.image_pasted.connect(self._on_image_pasted)
        self.text_input.image_files_pasted.connect(self._stage_images)
        self.text_input.setPlaceholderText("Message...")
        self.text_input.paste_hook = self._convert_paste_to_unc
        self.text_input.send_requested.connect(self._send_current_message)
        self.text_input.height_changed.connect(self._on_input_height_changed)
        self.text_input.expand_available.connect(self._on_expand_available)
        layout.addWidget(self.text_input, stretch=1)

        # Bar rekaman suara: menggantikan kotak teks selama merekam (lihat VoiceNoteMixin).
        self.record_bar = QWidget()
        self.record_bar.setFixedHeight(group_height)
        self.record_bar.setStyleSheet("background-color: transparent;")
        record_layout = QHBoxLayout(self.record_bar)
        record_layout.setContentsMargins(12, 0, 4, 0)
        record_layout.setSpacing(10)
        record_dot = QLabel("●")
        record_dot.setStyleSheet("color: #e5484d; font-size: 14pt; background: transparent;")
        record_layout.addWidget(record_dot)
        self.record_label = QLabel("Recording  0:00")
        self.record_label.setFont(qfont("SemiBold", 10))
        self.record_label.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        record_layout.addWidget(self.record_label)
        record_layout.addStretch(1)
        self.btn_record_cancel = QPushButton("Cancel")
        self.btn_record_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_record_cancel.setFixedHeight(32)
        self.btn_record_cancel.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; color: {theme.text.primary};"
            f" border-radius: 16px; border: none; padding: 0 14px; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}")
        record_layout.addWidget(self.btn_record_cancel)
        self.record_bar.hide()
        layout.addWidget(self.record_bar, stretch=1)


        right = QWidget()
        right.setFixedHeight(group_height)
        right.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_layout = QHBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 8, 0)
        right.setStyleSheet("background-color: transparent;")
        self.btn_send = QPushButton()
        self._set_button_icon(self.btn_send, "send", "📤", tint=theme.text.on_accent)
        self.btn_send.setFixedSize(40, 40)
        self.btn_send.setToolTip("Send message")
        self.btn_send.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.send_background}; color: {theme.text.on_accent};"
            f" border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.send_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.send_pressed}; }}"
        )
        self.btn_send.clicked.connect(self._on_send_button_clicked)
        self.btn_send.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_send.customContextMenuRequested.connect(self._on_send_button_right_clicked)
        right_layout.addWidget(self.btn_send)
        layout.addWidget(right, 0, Qt.AlignmentFlag.AlignBottom)
        self._voice_init()      # tombol kirim <-> mic (pesan suara)

        wrapper_layout.addWidget(bar)

        # --- Panel emoji (di bawah bar; saat terbuka, bar terangkat ke atas) ---
        self.emoji_panel = EmojiPanel(EMOJIS, EMOJI_COLUMNS)
        self.emoji_panel.emoji_selected.connect(self._insert_emoji)
        wrapper_layout.addWidget(self.emoji_panel)
        return wrapper

    @staticmethod
    def _set_labeled_icon(btn: QPushButton, icon_name: str, text: str, fallback_emoji: str, size: int = 16):
        """Tombol berikon + teks. Ikon dari supportfile (menyesuaikan resolusi); tanpa file, pakai emoji."""
        ic = icons.icon(icon_name, size, tint=theme.text.primary)
        if ic is not None:
            btn.setIcon(ic)
            btn.setIconSize(QSize(size, size))
            btn.setText("  " + text)
        else:
            btn.setText(f"{fallback_emoji} {text}")

    @staticmethod
    def _set_button_icon(btn: QPushButton, icon_name: str, fallback_text: str,
                         size: int = INPUT_ICON_SIZE, tint: str = None):
        """Pasang ikon dari supportfile (menyesuaikan resolusi sendiri); tanpa file, pakai emoji."""
        ic = icons.icon(icon_name, size, tint=tint or theme.text.primary)
        if ic is not None:
            btn.setIcon(ic)
            btn.setIconSize(QSize(size, size))
        else:
            btn.setText(fallback_text)

    def _divider(self) -> QFrame:
        f = QFrame()
        f.setFrameShape(QFrame.Shape.NoFrame)
        f.setFixedHeight(1)
        f.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
        return f

    # ------------------------------------------------------------------
    # TOMBOL "MUAT PESAN LAMA"

    def _make_load_more_button(self) -> QPushButton:
        """Tombol pill/rounded 'Muat pesan lama' - dibuat sekali, dipakai ulang."""
        btn = QPushButton("↑  Load older messages")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(30)
        btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none;
                border-radius: 15px;
                padding: 0 16px;
                font-size: 8pt;
            }}
            QPushButton:hover {{
                background-color: {theme.bubble_button.hover};
                color: {theme.bubble_button.text};
            }}
            QPushButton:pressed {{
                background-color: {theme.bubble_button.pressed};
                color: {theme.bubble_button.text};
            }}
            QPushButton:disabled {{
                background-color: {theme.bubble_button.background};
                color: {theme.text.muted};
            }}
        """)
        btn.clicked.connect(lambda checked=False: self._load_older_messages())
        return btn

    def _make_load_more_row(self) -> QWidget:
        """Baris tetap di chat_layout index 1 (di atas semua bubble)."""
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 4, 0, 4)
        h.addStretch(1)
        self.load_more_btn = self._make_load_more_button()
        h.addWidget(self.load_more_btn)
        h.addStretch(1)
        row.hide()
        return row
