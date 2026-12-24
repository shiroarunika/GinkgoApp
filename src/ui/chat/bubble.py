"""ChatBubble: satu baris pesan di area chat (avatar + quote + bubble + footer + tombol reply).

Widget ini hanya MENAMPILKAN satu pesan. Semua aksi (balas, hapus, buka link,
klik quote, buka gambar) dikeluarkan lewat Signal; yang memutuskan apa yang
terjadi adalah pemanggil (LanChatUI).
"""
import os
import time
import weakref

try:
    from shiboken6 import isValid as _qt_is_valid
except ImportError:
    def _qt_is_valid(_obj) -> bool:
        return True

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QProgressBar, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from appearance import qcolor_text, theme, qfont
from utils import icons

from .album import AlbumGridWidget
from .bubble_media import _SeekSlider
from .bubble_text import (
    EMOJI_INSET,
    IMAGE_CORNER_RADIUS,
    _EMOJI_BASE,
    _EMOJI_MOD,
    _EMOJI_RUN,
    _HTML_TAG,
    _ICON_PIXMAP_CACHE,
    _IMG_TAG,
    _MessageLabel,
    _cached_icon_pixmap,
    _emoji_img,
    _emoji_img_cached,
    _render_emoji,
    _round_corners,
)
from .poll_widgets import PollWidget
from .status_indicator import StatusIndicator
from .thumbnails import THUMB_MAX, load_image_preview, load_thumbnail
from .helpers import AVATAR_SIZE, format_size, linkify_text, plain_label, plain_tooltip


# Lebar bubble tidak boleh lebih kecil dari ini, seberapapun kecil jendela aplikasi.
# Tanpa batas bawah, lebar label bisa mendekati nol dan teks tertumpuk jadi kotak sempit.
MIN_BUBBLE_WIDTH = 180
REQUEST_COOLDOWN = 120        # detik: tombol "Request" terkunci setelah diklik (menunggu pengirim)
MESSAGE_FONT_BOOST_PT = 1.5   # tambahan ukuran font teks pesan (pt)


class ChatBubble(QWidget):
    # Signal(object), bukan Signal(dict): objek dict yang SAMA dioper apa adanya
    # (Signal(dict) bisa mengubahnya jadi salinan), padahal penghapusan pesan
    # mencari pesan itu di daftar histori.
    reply_clicked = Signal(object)      # msg dict - tombol reply diklik
    forward_requested = Signal(object)  # msg dict - menu forward diklik
    select_requested = Signal(object)   # ChatBubble - pilih / toggle seleksi bubble
    quote_clicked = Signal(str)         # msg_id pesan yang dikutip - quote diklik
    delete_requested = Signal(object)   # msg dict - "Delete Message" dipilih
    open_link = Signal(str)             # href - link di dalam teks diklik
    open_image = Signal(str)            # filepath - gambar diklik
    open_file = Signal(str)             # filepath - tombol "Buka" pada bubble file diklik
    # Tawaran file besar (file_state == "offered"): penerima memutuskan langsung di bubble.
    file_accept = Signal(object)        # msg dict - "Accept" (simpan ke folder default)
    file_save_as = Signal(object)       # msg dict - "Simpan di..." (pilih lokasi sendiri)
    file_reject = Signal(object)        # msg dict - "Tolak"
    file_request = Signal(object)       # msg dict - penerima minta file yang ditolak dikirim ulang
    poll_voted = Signal(object, list)   # msg dict, pilihan kita
    poll_details = Signal(object)       # msg dict - "View votes"
    react_clicked = Signal(object, QPoint)   # msg dict, posisi global untuk pill emoji
    album_show_more = Signal(object, str)    # list[dict] album_msgs, highlight_msg_id

    def __init__(self, msg: dict, show_name: bool, avatar_pixmap, active_target_id: str,
                 max_width: int, parent=None, poll_view=None, album_msgs=None):
        """
        msg              : dict pesan yang dirender
        show_name        : tampilkan avatar + nama pengirim (awal kelompok bubble)
        avatar_pixmap    : QPixmap avatar (boleh None kalau show_name False)
        active_target_id : id chat yang sedang aktif (menentukan perlu tidaknya nama pengirim)
        max_width        : lebar maksimum bubble dalam piksel
        album_msgs       : daftar >=2 pesan gambar bila bubble ini adalah album collapse
        """
        super().__init__(parent)
        self.album_msgs = list(album_msgs) if album_msgs and len(album_msgs) >= 2 else None
        self.msg = self.album_msgs[-1] if self.album_msgs else msg
        self._poll_view = poll_view   # (my_id, admin_online, pilihan_tertunda, jumlah_anggota)
        self._poll_widget = None
        self._poll_layout = None
        self.status_label = None   # QLabel status ("Terkirim", dst.); None kalau tidak ada
        self.image_pixmap = None   # pixmap gambar yang ditampilkan; None kalau bukan gambar
        self.album_pixmaps = []
        self._album_grid = None
        self._image_label = None
        self._image_source = None
        self._image_controls = None
        self._file = None          # bar, status, dan tombol transfer
        self._voice = None         # widget bubble pesan suara (play, slider, ...); None kalau bukan pesan suara
        self._max_width = max(int(max_width), MIN_BUBBLE_WIDTH)
        self._reply_btn = None
        self._react_btn = None
        self._bubble_frame = None
        self._quote_block = None
        self._select_indicator = None
        self._selection_mode = False
        self._selected = False
        self._menu_areas = []      # widget yang dihitung sebagai "bubble" untuk klik kanan
        self._build(show_name, avatar_pixmap, active_target_id)

    # ------------------------------------------------------------------
    def _build(self, show_name, avatar_pixmap, active_target_id):
        msg = self.msg
        is_me = msg.get("is_me", False)
        sender = msg.get("sender", "Unknown")
        msg_type = msg.get("type", "text")
        content = msg.get("content", "")
        timestamp = msg.get("timestamp", "")
        status = msg.get("status")
        reply_to = msg.get("reply_to")

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(self)
        self._row_layout = row_layout
        self._show_name = bool(show_name)
        row_layout.setContentsMargins(0, 4 if show_name else 2, 0, 3)
        row_layout.setSpacing(6)

        # Klik kanan di bagian bubble manapun: widget anak yang tidak menangani sendiri
        # meneruskan event-nya ke sini (lihat _on_context_requested).
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_requested)

        avatar_slot = QLabel()
        if show_name:
            avatar_slot.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
            if avatar_pixmap is not None:
                avatar_slot.setPixmap(avatar_pixmap)
        else:
            # Tanpa avatar: cukup jaga lebar horizontal saja agar tidak menambah ruang kosong vertikal.
            avatar_slot.setFixedSize(AVATAR_SIZE, 1)

        bubble_col = QVBoxLayout()
        bubble_col.setContentsMargins(0, 0, 0, 0)
        bubble_col.setSpacing(2)

        bg_color, text_color = theme.bubble_colors(is_me)
        bubble_align = Qt.AlignmentFlag.AlignRight if is_me else Qt.AlignmentFlag.AlignLeft

        if show_name and sender:
            name_lbl = plain_label(sender)
            name_lbl.setFont(qfont("SemiBold", 8))
            name_lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            bubble_col.addWidget(name_lbl, alignment=bubble_align)

        if reply_to:  # pesan ini adalah balasan / forward
            quote_block = self._build_quote_block(reply_to)
            self._quote_block = quote_block
            self._menu_areas.append(quote_block)
            bubble_col.addWidget(quote_block, alignment=bubble_align)

        bubble_frame = QFrame()
        self._bubble_frame = bubble_frame
        bubble_frame.setObjectName("bubbleFrame")
        bubble_frame.setStyleSheet(
            f"QFrame#bubbleFrame {{ background-color: {bg_color}; border: none; border-radius: 10px; }}"
        )
        bubble_frame.setMaximumWidth(self._max_width)
        bubble_frame.setMinimumWidth(36)
        self._menu_areas.append(bubble_frame)
        bubble_frame.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

        bubble_inner = QVBoxLayout(bubble_frame)
        if msg_type == "image":
            bubble_inner.setContentsMargins(5, 5, 5, 5)
        else:
            bubble_inner.setContentsMargins(10, 5, 10, 5)
        bubble_inner.setSpacing(2)

        if msg_type == "poll" and self._poll_view:
            self._poll_layout = bubble_inner
            self._poll_widget = self._make_poll_widget(text_color)
            bubble_inner.addWidget(self._poll_widget)
        elif self.album_msgs:
            self._fill_album(bubble_inner)
        elif msg_type == "image":
            self._fill_image(bubble_inner, text_color)
        elif msg_type == "file" and msg.get("is_voice"):
            self._fill_voice(bubble_inner, text_color)
        elif msg_type == "file":
            self._fill_file(bubble_inner, text_color)
        else:
            self._fill_text(bubble_inner, content, text_color)

        # Baris bubble + metadata samping (waktu + status di kiri untuk chat sendiri, di kanan untuk chat lawan)
        meta_widget = self._build_side_meta(timestamp, status, is_me)
        bubble_row = QHBoxLayout()
        bubble_row.setContentsMargins(0, 0, 0, 0)
        bubble_row.setSpacing(6)
        if is_me:
            bubble_row.addStretch(1)
            if meta_widget is not None:
                bubble_row.addWidget(meta_widget, alignment=Qt.AlignmentFlag.AlignBottom)
            bubble_row.addWidget(bubble_frame)
        else:
            bubble_row.addWidget(bubble_frame)
            if meta_widget is not None:
                bubble_row.addWidget(meta_widget, alignment=Qt.AlignmentFlag.AlignBottom)
            bubble_row.addStretch(1)

        bubble_col.addLayout(bubble_row)
        if msg.get("msg_id") and msg_type in ("text", "poll"):   # hanya pesan ber-ID sama di semua PC
            self._build_reaction_strip(bubble_frame, bubble_col)

        # Indikator seleksi (tampil di sisi kiri saat mode pemilihan banyak pesan aktif)
        self._select_indicator = QLabel("")
        self._select_indicator.setFixedSize(22, 22)
        self._select_indicator.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._select_indicator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._select_indicator.hide()
        row_layout.addWidget(self._select_indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        # Tombol reply (muncul saat hover di atas baris, ala Discord)
        self._reply_btn = self._build_reply_button(msg)

        if is_me:
            row_layout.addStretch(1)
            if self._react_btn is not None:
                row_layout.addWidget(self._react_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            row_layout.addWidget(self._reply_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            row_layout.addLayout(bubble_col)
            row_layout.addWidget(avatar_slot, alignment=Qt.AlignmentFlag.AlignTop)
        else:
            row_layout.addWidget(avatar_slot, alignment=Qt.AlignmentFlag.AlignTop)
            row_layout.addLayout(bubble_col)
            row_layout.addWidget(self._reply_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            if self._react_btn is not None:
                row_layout.addWidget(self._react_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            row_layout.addStretch(1)

    # ------------------------------------------------------------------
    def _build_quote_block(self, reply_to: dict) -> QFrame:
        is_forwarded = bool(reply_to.get("forwarded"))
        quote_frame = QFrame()
        quote_frame.setObjectName("quoteCard")
        hover_rule = (
            ""
            if is_forwarded
            else f"QFrame#quoteCard:hover {{ background-color: {theme.settings_button.hover}; }}"
        )
        quote_frame.setStyleSheet(f"""
            QFrame#quoteCard {{
                background-color: {theme.bubble.quote_background};
                border: 1px solid {theme.border.divider};
                border-radius: 10px;
            }}
            {hover_rule}
        """)
        quote_frame.setMaximumWidth(self._max_width)
        quote_frame.setMinimumWidth(90)

        quote_layout = QVBoxLayout(quote_frame)
        quote_layout.setContentsMargins(12, 7, 12, 7)
        quote_layout.setSpacing(2)

        sender_name = (reply_to.get("sender") or "").strip()
        if is_forwarded:
            header_text = f"↪  Forward from {sender_name}" if sender_name else "↪  Forwarded"
            quote_sender_lbl = plain_label(header_text)
            quote_sender_lbl.setFont(qfont("SemiBold", 9))
            quote_sender_lbl.setStyleSheet(f"color: {theme.accent.link}; background: transparent;")
            quote_layout.addWidget(quote_sender_lbl)
        elif sender_name:
            quote_sender_lbl = plain_label(f"↩  {sender_name}")
            quote_sender_lbl.setFont(qfont("SemiBold", 9))
            quote_sender_lbl.setStyleSheet(f"color: {theme.accent.link}; background: transparent;")
            quote_layout.addWidget(quote_sender_lbl)

        preview_text = reply_to.get("preview", "")
        if preview_text or not is_forwarded:
            quote_text_lbl = plain_label(preview_text)
            quote_text_lbl.setFont(qfont("Regular", 9))
            quote_text_lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            quote_text_lbl.setWordWrap(True)
            quote_layout.addWidget(quote_text_lbl)

        if not is_forwarded:
            quote_frame.setCursor(Qt.CursorShape.PointingHandCursor)
            target_msg_id = reply_to.get("msg_id")
            me = weakref.ref(self)
            quote_frame.mousePressEvent = self._on_left_click(
                lambda mid=target_msg_id, ref=me: (b := ref()) is not None and b.quote_clicked.emit(mid or ""))
        return quote_frame

    def _make_poll_widget(self, color: str) -> PollWidget:
        my_id, online, pending, members = self._poll_view
        widget = PollWidget(self.msg["poll"], my_id, online, color, min(self._max_width - 24, 300),
                            pending, members)
        widget.voted.connect(lambda picks: self.poll_voted.emit(self.msg, picks))
        widget.view_votes.connect(lambda: self.poll_details.emit(self.msg))
        return widget

    def update_poll(self, poll_view):
        """Ganti isi polling saja. Bubble dan daftar chat tidak dibangun ulang, jadi tidak berkedip."""
        self._poll_view = poll_view
        old = self._poll_widget
        if old is None or self._poll_layout is None:
            return
        self.setUpdatesEnabled(False)
        try:
            for sig in (old.voted, old.view_votes):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            self._poll_widget = self._make_poll_widget(theme.bubble_colors(self.msg.get("is_me", False))[1])
            self._poll_layout.replaceWidget(old, self._poll_widget)
            old.hide()
            old.deleteLater()
            self._poll_widget.show()
        finally:
            self.setUpdatesEnabled(True)

    def stop_media(self):
        """Hentikan pemutar suara bila aktif (dipanggil sebelum bubble dibuang)."""
        v = getattr(self, "_voice", None)
        if v and v.get("player") is not None:
            try:
                v["player"].stop()
            except RuntimeError:
                pass

    def _fill_text(self, layout: QVBoxLayout, content: str, color: str):
        text_lbl = _MessageLabel()
        text_lbl.setTextFormat(Qt.TextFormat.RichText)
        text_lbl.setWordWrap(True)
        text_lbl.setStyleSheet(f"color: {color}; background: transparent; border: none;")
        # Teks sedikit lebih besar; lebar bubble tetap (dibatasi _max_width), jadi hanya baris yang bertambah.
        text_font = text_lbl.font()
        text_font.setPointSizeF(text_font.pointSizeF() + MESSAGE_FONT_BOOST_PT)
        text_lbl.setFont(text_font)
        text_lbl.setText(_render_emoji(linkify_text(content, theme.accent.link),
                                       text_lbl.font(), self.devicePixelRatioF()))
        text_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        text_lbl.setOpenExternalLinks(False)
        text_lbl.linkActivated.connect(self.open_link)

        text_lbl.setWordWrap(False)
        natural_width = text_lbl.sizeHint().width()
        text_lbl.setWordWrap(True)

        # Lebar akhir selalu pasti (bukan sekadar batas atas), lalu tinggi dihitung untuk
        # lebar itu. Dengan begitu baris hasil wrap tidak terpotong oleh frame bubble
        # yang kebijakan tingginya Fixed.
        available_width = self._max_width - 20
        text_width = min(natural_width + 2, available_width)
        text_lbl.setFixedWidth(text_width)
        text_lbl.setMinimumHeight(text_lbl.heightForWidth(text_width))

        layout.addWidget(text_lbl)

        text_lbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        text_lbl.customContextMenuRequested.connect(
            lambda pos, lbl=text_lbl: self._show_context_menu(lbl.mapToGlobal(pos))
        )

    def _fill_album(self, layout: QVBoxLayout):
        grid = AlbumGridWidget(self.album_msgs, self._max_width, self.devicePixelRatioF(), self)
        grid.image_clicked.connect(self._on_album_image_clicked)
        grid.image_context_requested.connect(self._on_album_image_context)
        grid.show_more_clicked.connect(self._on_album_show_more)
        self._album_grid = grid
        self.album_pixmaps = list(grid.pixmaps)
        if self.album_pixmaps:
            self.image_pixmap = self.album_pixmaps[0]
        layout.addWidget(grid)

    def _on_album_image_clicked(self, msg: dict):
        path = (msg.get("content") or "").strip()
        if path:
            self.open_image.emit(path)

    def _on_album_image_context(self, msg: dict, global_pos: QPoint):
        self._show_context_menu(global_pos, target_msg=msg)

    def _on_album_show_more(self):
        if self.album_msgs:
            self.album_show_more.emit(list(self.album_msgs), "")

    def highlight_album_image(self, msg_id: str) -> bool:
        """Sorot gambar spesifik di dalam album; False bila gambar berada di urutan ke-5+."""
        if self._album_grid is None:
            return False
        return self._album_grid.highlight_msg(msg_id)

    def _fill_image(self, layout: QVBoxLayout, text_color: str):
        self._image_label = plain_label()
        self._image_label.setFont(qfont("Regular", 8))
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_label.setStyleSheet(f"color: {text_color}; background: transparent;")
        open_img = weakref.WeakMethod(self._open_image)
        self._image_label.mousePressEvent = self._on_left_click(
            lambda ref=open_img: (fn := ref()) is not None and fn())
        layout.addWidget(self._image_label, alignment=Qt.AlignmentFlag.AlignHCenter)
        if not self.msg.get("transfer_id"):
            self._refresh_image()
            return
        self._image_controls = QWidget()
        row = QHBoxLayout(self._image_controls)
        row.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._image_controls)
        self._fill_file_controls(row, QVBoxLayout(), self._max_width - 10)

    def _image_file_path(self) -> str:
        if self.msg.get("is_me") or self.msg.get("file_state", "done") == "done":
            return self.msg.get("content") or ""
        return ""

    def _open_image(self):
        path = self._image_file_path()
        if path and self.image_pixmap is not None:
            self.open_image.emit(path)

    def _refresh_image(self):
        path = self._image_file_path()
        preview = self.msg.get("image_preview") if not path else ""
        source = (path, preview)
        if source == self._image_source:
            return
        self._image_source = source
        label = self._image_label
        max_width = min(THUMB_MAX, self._max_width - 10)
        if path:
            thumb, size = load_thumbnail(path, self.devicePixelRatioF())
        else:
            thumb, size = load_image_preview(preview)
        if thumb is not None:
            if size.width() > max_width:
                size = size.scaled(QSize(max_width, size.height()), Qt.AspectRatioMode.KeepAspectRatio)
                thumb = thumb.scaled(size * thumb.devicePixelRatio(), Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
            self.image_pixmap = _round_corners(thumb, IMAGE_CORNER_RADIUS)
            label.setFixedSize(size)
            label.setPixmap(self.image_pixmap)
            label.setCursor(Qt.CursorShape.PointingHandCursor if path else Qt.CursorShape.ArrowCursor)
        else:
            self.image_pixmap = None
            label.setCursor(Qt.CursorShape.ArrowCursor)
            name = self.msg.get("file_name") or "Image"
            text = "Image preview unavailable" if path else name
            height = label.fontMetrics().height() + 6 if path else 72
            label.setFixedSize(max_width, height)
            label.setText(label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, max_width - 8))

    # ------------------------------------------------------------------
    # Bubble file (selain gambar): ikon + nama + bar progres + tombol Buka.
    # Sumber kebenaran adalah dict self.msg (file_state / file_done / file_size);
    # HistoryManager memperbarui dict itu sebelum UI memanggil refresh_file_state().
    def _fill_file(self, layout: QVBoxLayout, text_color: str):
        msg = self.msg
        name = msg.get("file_name") or os.path.basename(msg.get("content", "")) or "file"
        text_width = max(140, self._max_width - 20 - 40 - 10 - 70)

        row = QHBoxLayout()
        row.setSpacing(10)

        icon = QLabel()
        icon.setFixedSize(40, 40)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        is_folder = bool(msg.get("is_folder"))
        icon_pixmap = _cached_icon_pixmap("folder_icon.png" if is_folder else "file_icon.png", 40)
        if not icon_pixmap.isNull():
            icon.setPixmap(icon_pixmap)
            icon.setStyleSheet("background: transparent;")
        else:  # file_icon.png / folder_icon.png belum ada / gagal dimuat
            icon.setText("📁" if is_folder else "📄")
            icon.setStyleSheet("font-size: 22pt; background: transparent;")
        row.addWidget(icon, alignment=Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(3)
        name_lbl = plain_label()
        name_lbl.setFont(qfont("SemiBold", 9))
        name_lbl.setText(name_lbl.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, text_width))
        name_lbl.setToolTip(plain_tooltip(name))
        name_lbl.setMaximumWidth(text_width)
        name_lbl.setStyleSheet(f"color: {text_color}; background: transparent;")
        col.addWidget(name_lbl)

        # Pasang layout dulu agar kontrol transfer menjadi child sebelum ditampilkan.
        layout.addLayout(row)
        self._fill_file_controls(row, col, text_width)

    def _fill_file_controls(self, row: QHBoxLayout, col: QVBoxLayout, text_width: int):
        is_folder = bool(self.msg.get("is_folder"))
        state_lbl = QLabel()
        state_lbl.setFont(qfont("Regular", 8))
        state_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        col.addWidget(state_lbl)

        bar = QProgressBar()
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setRange(0, 100)
        bar.setMinimumWidth(min(160, text_width))
        bar.setMaximumWidth(text_width)
        bar.setStyleSheet(f"""
            QProgressBar {{ background-color: rgba(128, 128, 128, 70); border: none; border-radius: 3px; }}
            QProgressBar::chunk {{ background-color: {theme.accent.link}; border-radius: 3px; }}
        """)
        col.addWidget(bar)

        # Tombol keputusan untuk tawaran file besar; hanya tampil saat file_state == "offered".
        offer_box = QWidget()
        offer_box.setStyleSheet("background: transparent;")
        offer_row = QHBoxLayout(offer_box)
        offer_row.setContentsMargins(0, 2, 0, 0)
        offer_row.setSpacing(6)
        btn_accept = self._make_offer_button(
            "Accept",
            theme.dialog_button.primary_background,
            theme.dialog_button.primary_hover,
            theme.dialog_button.primary_pressed,
            theme.dialog_button.primary_text,
        )
        btn_save_as = self._make_offer_button(
            "Save as…",
            theme.bubble_button.background,
            theme.bubble_button.hover,
            theme.bubble_button.pressed,
            theme.bubble_button.text,
        )
        btn_reject = self._make_offer_button(
            "Reject",
            theme.alert.reject_background,
            theme.alert.reject_hover,
            theme.alert.reject_pressed,
            theme.text.on_accent,
        )
        btn_accept.setToolTip("Save to the default downloads folder")
        btn_save_as.setToolTip("Choose the folder to save into" if is_folder else "Choose the location and file name")
        btn_accept.clicked.connect(lambda checked=False: self.file_accept.emit(self.msg))
        btn_save_as.clicked.connect(lambda checked=False: self.file_save_as.emit(self.msg))
        btn_reject.clicked.connect(lambda checked=False: self.file_reject.emit(self.msg))
        for b in (btn_accept, btn_save_as, btn_reject):
            offer_row.addWidget(b)
        offer_row.addStretch(1)
        col.addWidget(offer_box)
        row.addLayout(col, stretch=1)

        open_btn = QPushButton("Open folder" if is_folder else "Open")
        open_btn.setFixedHeight(26)
        open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};
                border: none; border-radius: 8px; padding: 0 12px;
            }}
            QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
            QPushButton:disabled {{ color: {theme.text.muted}; }}
        """)
        open_btn.clicked.connect(self._on_file_button)
        row.addWidget(open_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        self._file = {"bar": bar, "state": state_lbl, "button": open_btn, "offer_box": offer_box}
        self.refresh_file_state()

    def _on_file_button(self, checked=False):
        """Tombol kanan bubble file: "Open" biasanya, tapi "Request" pada file yang ditolak/kedaluwarsa."""
        if self._can_request(self.msg):
            self.file_request.emit(self.msg)
        else:
            self.open_file.emit(self.msg.get("content", ""))

    @staticmethod
    def _can_request(msg: dict) -> bool:
        return (not msg.get("is_me")) and msg.get("file_state") in ("rejected", "expired")

    @staticmethod
    def _make_offer_button(text: str, bg: str, hover: str, pressed: str, fg: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setFixedHeight(26)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {bg}; color: {fg}; border: none; border-radius: 8px; padding: 0 12px; }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:pressed {{ background-color: {pressed}; }}"
        )
        return btn

    @staticmethod
    def _make_pause_icon(color_str: str, size: int = 14) -> QIcon:
        """Ikon jeda (dua batang vertikal) berlatar transparan agar tidak memakai emoji kotak sistem."""
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color_str))
        p.drawRoundedRect(2, 2, 3, size - 4, 1.0, 1.0)
        p.drawRoundedRect(size - 5, 2, 3, size - 4, 1.0, 1.0)
        p.end()
        return QIcon(pm)


    # ------------------------------------------------------------------
    # PESAN SUARA: [play] [slider] [mm:ss / mm:ss] [gambar icon]. File-nya WAV hasil kiriman lewat
    # transfer file terenkripsi; status transfer (offered/waiting/transferring/...) memakai
    # msg["file_state"] yang sama dengan bubble file.
    def _fill_voice(self, layout: QVBoxLayout, text_color: str):
        try:
            from .voice import format_ms        # QtMultimedia: dimuat saat dibutuhkan saja
        except ImportError:
            lbl = QLabel("Voice message (audio is not available in this build)")
            lbl.setStyleSheet(f"color: {text_color}; background: transparent;")
            layout.addWidget(lbl)
            return
        accent = theme.accent.link
        row = QHBoxLayout()
        row.setSpacing(8)

        btn_play = QPushButton("▶")
        btn_play.setFixedSize(34, 34)
        btn_play.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_play.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: {theme.text.on_accent}; border: none;"
            f" border-radius: 17px; font-size: 11pt; padding-left: 2px; }}"
            f"QPushButton:disabled {{ background-color: rgba(128, 128, 128, 90); }}")
        btn_play.clicked.connect(self._on_voice_play)
        row.addWidget(btn_play)

        slider = _SeekSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, 0)
        slider.setMinimumWidth(110)
        slider.setMaximumWidth(max(110, self._max_width - 20 - 34 - 84 - 36 - 3 * 8))
        slider.setStyleSheet(
            "QSlider::groove:horizontal { height: 4px; background: rgba(128, 128, 128, 90); border-radius: 2px; }"
            f"QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}"
            f"QSlider::handle:horizontal {{ background: {accent}; width: 12px; height: 12px;"
            " margin: -4px 0; border-radius: 6px; }")
        slider.sliderPressed.connect(self._on_voice_slider_pressed)
        slider.sliderReleased.connect(self._on_voice_slider_released)
        slider.valueChanged.connect(self._on_voice_slider_changed)
        row.addWidget(slider, stretch=1)

        time_lbl = QLabel("0:00")
        time_lbl.setFont(qfont("Regular", 8))
        time_lbl.setStyleSheet(f"color: {text_color}; background: transparent;")

        icon = QLabel()      # gambar icon di ujung kanan: assets/icons/voicenote_icon.png
        icon.setFixedSize(36, 36)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = _cached_icon_pixmap("voicenote_icon.png", 36)
        if not pixmap.isNull():
            icon.setPixmap(pixmap)
            icon.setStyleSheet("background: transparent;")
        else:   # voicenote_icon.png belum ada / gagal dimuat
            icon.setText("🎙️")
            icon.setStyleSheet("font-size: 20pt; background: transparent;")

        tail = QHBoxLayout()
        tail.setContentsMargins(0, 0, 0, 0)
        tail.setSpacing(2)
        tail.addWidget(time_lbl)
        tail.addWidget(icon)
        row.addLayout(tail)
        layout.addLayout(row)

        state_lbl = QLabel()
        state_lbl.setFont(qfont("Regular", 8))
        state_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        layout.addWidget(state_lbl)

        bar = QProgressBar()
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setRange(0, 100)
        bar.setStyleSheet(f"""
            QProgressBar {{ background-color: rgba(128, 128, 128, 70); border: none; border-radius: 3px; }}
            QProgressBar::chunk {{ background-color: {accent}; border-radius: 3px; }}
        """)
        layout.addWidget(bar)

        # Tawaran (auto-accept dimatikan / di atas batas ukuran): Accept atau Reject langsung di bubble.
        offer_box = QWidget()
        offer_box.setStyleSheet("background: transparent;")
        offer_row = QHBoxLayout(offer_box)
        offer_row.setContentsMargins(0, 2, 0, 0)
        offer_row.setSpacing(6)
        btn_accept = self._make_offer_button(
            "Accept",
            theme.dialog_button.primary_background,
            theme.dialog_button.primary_hover,
            theme.dialog_button.primary_pressed,
            theme.dialog_button.primary_text,
        )
        btn_reject = self._make_offer_button(
            "Reject",
            theme.alert.reject_background,
            theme.alert.reject_hover,
            theme.alert.reject_pressed,
            theme.text.on_accent,
        )
        btn_accept.clicked.connect(lambda checked=False: self.file_accept.emit(self.msg))
        btn_reject.clicked.connect(lambda checked=False: self.file_reject.emit(self.msg))
        offer_row.addWidget(btn_accept)
        offer_row.addWidget(btn_reject)
        offer_row.addStretch(1)
        layout.addWidget(offer_box)

        btn_request = self._make_offer_button(
            "Request",
            theme.bubble_button.background,
            theme.bubble_button.hover,
            theme.bubble_button.pressed,
            theme.bubble_button.text,
        )
        btn_request.clicked.connect(lambda checked=False: self.file_request.emit(self.msg))
        layout.addWidget(btn_request, alignment=Qt.AlignmentFlag.AlignLeft)

        self._voice = {"play": btn_play, "slider": slider, "time": time_lbl, "state": state_lbl, "bar": bar,
                       "offer_box": offer_box, "request": btn_request, "player": None, "path": "",
                       "dragging": False, "format_ms": format_ms}
        self._refresh_voice_state()

    def _ensure_voice_player(self, path: str):
        """Siapkan pemutar untuk `path` (sekali per path). True kalau bisa diputar."""
        v = self._voice
        if v["player"] is None or v["path"] != path:
            if v["player"] is not None:
                v["player"].stop()
                v["player"].deleteLater()
            from .voice import VoicePlayer
            player = VoicePlayer(path, self)
            player.position.connect(self._on_voice_position)
            player.state_changed.connect(self._on_voice_state)
            v["player"], v["path"] = player, path
            v["slider"].setRange(0, player.duration_ms)
            v["slider"].setPageStep(max(1, player.duration_ms // 10))
            self._on_voice_position(0)
        return v["player"].playable

    def _refresh_voice_state(self):
        v = self._voice
        msg = self.msg
        state = msg.get("file_state", "done")
        is_me = bool(msg.get("is_me"))
        total = int(msg.get("file_size") or 0)
        done = int(msg.get("file_done") or 0)
        path = msg.get("content", "")
        bar, state_lbl = v["bar"], v["state"]
        v["offer_box"].setVisible(state == "offered")

        text, show_bar = "", False
        if state == "offered":
            text = f"Voice message · {format_size(total)} · Waiting for decision..."
        elif state == "expired":
            text = "Requested · waiting for the sender..." if (not is_me and self._request_pending(msg)) else "Timeout"
        elif state == "waiting":
            if is_me:       # tawaran sudah dikirim, belum ada byte yang mengalir: bukan "mengirim"
                text = "Voice message offered · waiting for receiver..."
            else:
                text, show_bar = "Waiting for sender...", True
                bar.setRange(0, 0)
        elif state == "transferring":
            percent = min(100, int(done * 100 / total)) if total else 0
            text = f"{'Sending' if is_me else 'Receiving'} voice message... {percent}%"
            show_bar = True
            bar.setRange(0, 100)
            bar.setValue(percent)
        elif state == "rejected":
            if not is_me and self._request_pending(msg):
                text = "Requested · waiting for the sender..."
            else:
                text = "Rejected by receiver" if is_me else "You rejected this voice message"
        elif state == "failed":
            text = "Failed to send" if is_me else "Failed to receive"

        # Pengirim bisa memutar rekamannya sendiri sejak awal; penerima baru setelah file utuh.
        ready_state = state == "done" or (is_me and state != "rejected")
        can_play = ready_state and bool(path) and (v["player"] is not None or os.path.exists(path))
        if can_play and not self._ensure_voice_player(path):
            text, can_play = "Voice message unavailable", False
        v["play"].setEnabled(can_play)
        v["slider"].setEnabled(can_play)
        v["bar"].setVisible(show_bar)
        state_lbl.setText(text)
        state_lbl.setVisible(bool(text))

        request_visible = self._can_request(msg)
        v["request"].setVisible(request_visible)
        if request_visible:
            pending = self._request_pending(msg)
            v["request"].setText("Requested" if pending else "Request")
            v["request"].setEnabled(not pending)

    def _on_voice_play(self, checked=False):
        player = self._voice["player"] if self._voice else None
        if player is not None:
            player.toggle()

    def _on_voice_state(self, playing: bool):
        btn = self._voice["play"]
        accent = theme.accent.link
        pad = "0px" if playing else "2px"
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: {theme.text.on_accent}; border: none;"
            f" border-radius: 17px; font-size: 11pt; padding-left: {pad}; }}"
            f"QPushButton:disabled {{ background-color: rgba(128, 128, 128, 90); }}")
        if playing:
            btn.setText("")
            btn.setIcon(self._make_pause_icon(theme.text.on_accent))
            btn.setIconSize(QSize(14, 14))
        else:
            btn.setIcon(QIcon())
            btn.setText("▶")

    def _on_voice_position(self, ms: int):
        v = self._voice
        if not v["dragging"]:
            v["slider"].blockSignals(True)
            v["slider"].setValue(ms)
            v["slider"].blockSignals(False)
        total = v["player"].duration_ms if v["player"] is not None else 0
        v["time"].setText(f"{v['format_ms'](ms)} / {v['format_ms'](total)}")

    def _on_voice_slider_pressed(self):
        self._voice["dragging"] = True

    def _on_voice_slider_changed(self, value: int):
        v = self._voice
        if v["dragging"] and v["player"] is not None:     # saat digeser: hanya perbarui teks waktu
            v["time"].setText(f"{v['format_ms'](value)} / {v['format_ms'](v['player'].duration_ms)}")

    def _on_voice_slider_released(self):
        v = self._voice
        v["dragging"] = False
        if v["player"] is not None:
            v["player"].seek(v["slider"].value())

    def refresh_file_state(self):
        """Segarkan bar, teks status, dan tombol dari self.msg. Aman dipanggil
        berulang saat transfer file, gambar, atau pesan suara berubah."""
        if self._voice is not None:
            self._refresh_voice_state()
            return
        if self._file is None:
            return
        msg = self.msg
        state = msg.get("file_state", "done")
        is_me = bool(msg.get("is_me"))
        total = int(msg.get("file_size") or 0)
        done = int(msg.get("file_done") or 0)
        bar, state_lbl, button = self._file["bar"], self._file["state"], self._file["button"]
        offer_box = self._file["offer_box"]
        offered = (state == "offered")
        meta = format_size(total)
        state_lbl.setToolTip("")
        if msg.get("is_folder") and msg.get("file_count"):
            meta = f"{int(msg['file_count'])} files · {meta}"
        offer_box.setVisible(offered)
        if self._image_controls is not None:
            self._refresh_image()
            show_open = state == "done" and self.image_pixmap is None
            self._image_controls.setVisible(state != "done" or show_open)
            button.setVisible(show_open or self._can_request(msg))
        else:
            button.setVisible(not offered)

        if offered:
            text = f"{meta} · Waiting for decision..."
            bar.hide()
        elif state == "expired":
            text = "Requested · waiting for the sender..." if (not is_me and self._request_pending(msg)) else "Timeout"
            bar.hide()
        elif state == "queued":
            text = f"{meta} · Queued"
            bar.hide()
        elif state == "waiting":
            if is_me:       # pengirim: tawaran terkirim dan menunggu jawaban (bisa sampai 1 jam), belum mengirim data
                text = (f"{meta} · Waiting for receiver..." if self._image_controls is not None
                        else f"{meta} · Offered · waiting for receiver...")
                bar.hide()
            else:
                text = "Waiting for sender..."
                bar.setRange(0, 0)  # animasi sibuk: belum ada byte yang mengalir
                bar.show()
        elif state == "transferring":
            percent = min(100, int(done * 100 / total)) if total else 0
            text = f"{'Sending...' if is_me else 'Receiving...'} {percent}%"
            sizes = f"{format_size(done)} / {format_size(total)}"
            if self._image_controls is not None:
                state_lbl.setToolTip(sizes)
            else:
                text = f"{text} · {sizes}"
            bar.setRange(0, 100)
            bar.setValue(percent)
            bar.show()
        elif state == "done":
            text = meta
            bar.hide()
        elif state == "rejected":
            text = "Rejected by receiver" if is_me else "You rejected this file"
            bar.hide()
            if not is_me and self._request_pending(msg):
                text = "Requested · waiting for the sender..."
        else:  # failed
            text = "Failed to send" if is_me else "Failed to receive"
            bar.hide()
        state_lbl.setText(text)

        if self._can_request(msg):
            # File yang ditolak/kedaluwarsa tidak ada di PC penerima: tombolnya jadi "Request".
            pending = self._request_pending(msg)
            button.setText("Requested" if pending else "Request")
            button.setToolTip("Ask the sender to send this again")
            button.setEnabled(not pending)
            return
        button.setText("Open folder" if msg.get("is_folder") else "Open")
        button.setToolTip("")

        path = msg.get("content", "")
        # Penerima baru boleh membuka setelah file utuh; pengirim selalu boleh (file sumbernya ada di PC-nya).
        can_open = (state == "done" or is_me) and bool(path)
        if can_open and state == "transferring" and button.isEnabled():
            pass  # hindari os.path.exists berulang di tiap tick progres
        else:
            button.setEnabled(can_open and os.path.exists(path))

    @staticmethod
    def _request_pending(msg: dict) -> bool:
        """True selama permintaan ulang masih menunggu jawaban pengirim (REQUEST_COOLDOWN detik)."""
        at = msg.get("file_requested_at")
        return isinstance(at, (int, float)) and 0 <= time.time() - at < REQUEST_COOLDOWN

    def _build_side_meta(self, timestamp: str, status, is_me: bool):
        """Waktu + Status di samping bubble (di kiri untuk pesan sendiri, di kanan untuk pesan lawan)."""
        has_status = bool(is_me and status)
        if not timestamp and not has_status:
            return None
        box = QWidget()
        box.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 2)
        lay.setSpacing(1)
        align = Qt.AlignmentFlag.AlignRight if is_me else Qt.AlignmentFlag.AlignLeft

        if has_status:
            status_lbl = StatusIndicator(status)
            lay.addWidget(status_lbl, alignment=align)
            self.status_label = status_lbl

        if timestamp:
            time_lbl = plain_label(timestamp)
            time_lbl.setFont(qfont("Regular", 7))
            time_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
            lay.addWidget(time_lbl, alignment=align)

        return box

    def _build_reply_button(self, msg: dict) -> QPushButton:
        reply_btn = QPushButton("↩")
        reply_btn.setFixedSize(24, 24)
        reply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reply_btn.setToolTip("Reply to this message")
        reply_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none;
                border-radius: 12px;
                font-size: 10pt;
            }}
            QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
        """)
        reply_btn.clicked.connect(lambda checked=False, m=msg: self.reply_clicked.emit(m))
        reply_btn.hide()
        return reply_btn

    def _can_forward(self, target_msg: dict = None) -> bool:
        m = target_msg if target_msg is not None else self.msg
        msg_type = m.get("type", "text")
        if msg_type == "text":
            return bool(m.get("content"))
        if msg_type == "image":
            return bool(m.get("content")) and (m.get("is_me") or m.get("file_state", "done") == "done")
        if msg_type == "file" and not m.get("is_folder"):
            path = m.get("content") or ""
            return bool(path) and (m.get("is_me") or m.get("file_state", "done") == "done")
        return False

    def all_messages(self) -> list:
        """Semua dict pesan yang diwakili bubble ini (1 untuk biasa, >=2 untuk album)."""
        return list(self.album_msgs) if self.album_msgs else [self.msg]

    def set_selection_state(self, active: bool, selected: bool = False):
        """Aktifkan/nonaktifkan tampilan mode pemilihan (multi-select) pada bubble ini."""
        self._selection_mode = bool(active)
        self._selected = bool(active and selected)
        if self._select_indicator is not None:
            if active:
                if self._selected:
                    self._select_indicator.setText("✓")
                    self._select_indicator.setStyleSheet(
                        f"background-color: {theme.composer.send_background}; color: {theme.text.on_accent};"
                        " border: none; border-radius: 11px; font-size: 9.5pt; font-weight: bold;"
                    )
                else:
                    self._select_indicator.setText("")
                    self._select_indicator.setStyleSheet(
                        f"background: transparent; border: 2px solid {theme.text.muted}; border-radius: 11px;"
                    )
                self._select_indicator.show()
            else:
                self._select_indicator.hide()
        for area in (self._bubble_frame, self._quote_block):
            if area is not None:
                area.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._selection_mode)
        if self._selection_mode:
            if self._reply_btn is not None:
                self._reply_btn.hide()
            if self._react_btn is not None:
                self._react_btn.hide()
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()
        if self._selected:
            r, g, b, _a = qcolor_text(theme.accent.link)
            self.setStyleSheet(f"background-color: rgba({r}, {g}, {b}, 36); border-radius: 8px;")
        else:
            self.setStyleSheet("background: transparent;")

    # ------------------------------------------------------------------
    # Hover di baris manapun (termasuk bubble) menampilkan tombol reply -
    # dipasang di seluruh baris supaya area hover cukup luas.
    # ---- reaksi emoji
    def _build_reaction_strip(self, frame, column):
        self._frame = frame
        self._frame.installEventFilter(self)
        # Spacer pas setinggi chip reaksi di bawah bubble (chip diletakkan tepat di bawah bubble,
        # tidak menimpa teks dan jarak ke bubble berikutnya tetap ringkas).
        self._strip = QWidget()
        self._strip.setStyleSheet("background: transparent;")
        self._strip.setFixedHeight(19)
        self._strip.hide()
        column.addWidget(self._strip)

        self._chips = QLabel(self)
        self._chips.setStyleSheet(
            f"background: {theme.popup.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.border.divider}; border-radius: 10px; padding: 0 6px;")
        self._chips.setFixedHeight(20)
        self._chips.hide()
        self._chips.raise_()
        # Tombol reaksi ditempatkan di samping bubble (sebelah tombol reply), muncul saat hover.
        self._react_btn = QPushButton()
        self._react_btn.setFixedSize(24, 24)
        self._react_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._react_btn.setToolTip("React")
        icon = icons.icon("emoji", 14, tint=theme.bubble_button.text)
        if icon is not None:
            self._react_btn.setIcon(icon)
        else:
            self._react_btn.setText("\u263a")
        self._react_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none;
                border-radius: 12px;
                padding: 0;
            }}
            QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
        """)
        self._react_btn.clicked.connect(self._on_react_clicked)
        self._react_btn.hide()

    def _on_react_clicked(self):
        below = self._react_btn.mapToGlobal(QPoint(0, self._react_btn.height()))
        self.react_clicked.emit(self.msg, below)

    def _position_reaction_chip(self):
        if not hasattr(self, "_chips") or not hasattr(self, "_frame") or not self._chips.isVisible():
            return
        pos = self._frame.mapTo(self, QPoint(0, self._frame.height()))
        frame_w = self._frame.width()
        chip_w = self._chips.width()
        if self.msg.get("is_me", False):
            # Pesan sendiri (waktu di kiri bubble): chip menempel di sisi kanan bawah bubble
            x = pos.x() + max(0, frame_w - chip_w - 8)
        else:
            # Pesan lawan (waktu di kanan bubble): chip menempel di sisi kiri bawah bubble
            x = pos.x() + min(8, max(0, frame_w - chip_w))
        max_x = max(0, self.width() - chip_w)
        x = max(0, min(x, max_x))
        # Turun 10px dari posisi sebelumnya (tepat di bawah tepi bubble, tidak mepet teks)
        y = max(0, pos.y())
        self._chips.move(x, y)
        self._chips.raise_()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "_frame", None) and event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            self._position_reaction_chip()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_reaction_chip()

    def showEvent(self, event):
        super().showEvent(event)
        self._position_reaction_chip()

    def set_reactions(self, view: dict):
        """view = {emoji: [nama]}. Hanya strip reaksi yang berubah, chat tidak dibangun ulang."""
        if self._react_btn is None:
            return
        total = sum(len(names) for names in view.values())
        if total:
            top = sorted(view, key=lambda e: -len(view[e]))[:3]
            self._chips.setText("".join(top) + (f" {total}" if total > 1 else ""))
            self._chips.setToolTip(plain_tooltip("\n".join(f"{e}  {', '.join(names)}" for e, names in view.items())))
            self._chips.adjustSize()
            self._strip.setMinimumWidth(8 + self._chips.width())
        else:
            self._strip.setMinimumWidth(0)
        self._chips.setVisible(bool(total))
        self._strip.setVisible(bool(total))
        if hasattr(self, "_row_layout"):
            if total:
                self._row_layout.setContentsMargins(0, 4 if self._show_name else 2, 0, 0)
            else:
                self._row_layout.setContentsMargins(0, 4 if self._show_name else 2, 0, 3)
        if total:
            self._position_reaction_chip()
            QTimer.singleShot(0, self, self._position_reaction_chip)

    def enterEvent(self, event):
        if not self._selection_mode:
            self._reply_btn.show()
            if self._react_btn is not None:
                self._react_btn.show()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._reply_btn.hide()
        if self._react_btn is not None:
            self._react_btn.hide()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if self._selection_mode and event.button() == Qt.MouseButton.LeftButton:
            self.select_requested.emit(self)
            event.accept()
            return
        super().mousePressEvent(event)

    @staticmethod
    def _on_left_click(callback):
        """Handler mousePressEvent yang hanya bereaksi pada klik KIRI; klik kanan dibiarkan
        untuk menu konteks."""
        def handler(event):
            if event.button() == Qt.MouseButton.LeftButton:
                callback()
            else:
                event.ignore()
        return handler

    # ------------------------------------------------------------------
    # Menu klik kanan: Copy (teks/gambar), Hapus Pesan, Reply
    def _on_context_requested(self, pos):
        if self._selection_mode:
            return
        child = self.childAt(pos)
        if child is None:
            return  # area kosong di samping bubble
        if not any(child is area or area.isAncestorOf(child) for area in self._menu_areas):
            return  # avatar, nama pengirim, tombol reply, dst.
        self._show_context_menu(self.mapToGlobal(pos))

    def _show_context_menu(self, global_pos, target_msg: dict = None):
        m = target_msg if target_msg is not None else self.msg
        msg_type = m.get("type", "text")
        menu = QMenu(self)
        try:
            menu.setStyleSheet(f"""
                QMenu {{ background-color: {theme.popup.background}; color: {theme.text.primary}; border: 1px solid {theme.border.default}; }}
                QMenu::item:selected {{ background-color: {theme.popup.item_hover}; }}
            """)

            img_path = (m.get("content") or "") if (m.get("is_me") or m.get("file_state", "done") == "done") else ""
            can_copy_image = msg_type == "image" and bool(img_path) and (
                self.album_msgs is not None or self.image_pixmap is not None
            )
            act_copy = menu.addAction("Copy") if msg_type == "text" or can_copy_image else None
            act_reply = menu.addAction("Reply")
            act_forward = menu.addAction("Forward") if self._can_forward(m) else None
            act_select = menu.addAction("Select")
            act_delete = menu.addAction("Delete Message")

            chosen = menu.exec(global_pos)
        finally:
            if _qt_is_valid(menu):
                menu.deleteLater()
        if chosen is None or not _qt_is_valid(self):
            return
        if chosen is act_copy:
            self._copy_content(m)
        elif chosen is act_reply:
            self.reply_clicked.emit(m)
        elif chosen is act_forward:
            self.forward_requested.emit(m)
        elif chosen is act_select:
            self.select_requested.emit(self)
        elif chosen is act_delete:
            self.delete_requested.emit(m)  # terakhir: pemanggil bisa merender ulang & membuang widget ini

    def _copy_content(self, target_msg: dict = None):
        m = target_msg if target_msg is not None else self.msg
        content = m.get("content", "")
        if m.get("type") == "image":
            path = (m.get("content") or "") if (m.get("is_me") or m.get("file_state", "done") == "done") else ""
            if not path:
                return
            pixmap = QPixmap(path)
            if not pixmap.isNull():
                QApplication.clipboard().setPixmap(pixmap)
        else:
            QApplication.clipboard().setText(content)
