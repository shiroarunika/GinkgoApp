"""Widget kecil yang dipakai LanChatUI."""
import functools
import time
from collections import OrderedDict

from PySide6.QtCore import QEasingCurve, QPoint, QPropertyAnimation, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QKeyEvent, QPainter, QPixmap, QTextDocument
from PySide6.QtWidgets import (QAbstractScrollArea, QFrame, QHBoxLayout, QPushButton, QSizePolicy,
                               QTextEdit, QVBoxLayout, QWidget)

from appearance import scrollbar_stylesheet, theme

from .emoji_data import _EMOJI_DATA, _SKIN_TONES, _TEXT_DEFAULT
from data import userdata as userdata


def clear_scrollbar_background(area: QAbstractScrollArea):
    """Qt membungkus scrollbar dalam widget perantara (QAbstractScrollAreaScrollBarContainer) yang
    ikut dicat dengan latar window, jadi tampak sebagai strip berwarna di samping kotak. Buat
    transparan supaya hanya handle tipisnya yang kelihatan."""
    for bar in (area.verticalScrollBar(), area.horizontalScrollBar()):
        box = bar.parentWidget()
        if box is not None and box is not area:
            box.setObjectName("scrollBarBox")
            box.setAutoFillBackground(False)
            box.setStyleSheet("QWidget#scrollBarBox { background: transparent; border: none; }")

from .constants import INPUT_MAX_HEIGHT, INPUT_MIN_HEIGHT


class MultilineInput(QTextEdit):
    """QTextEdit yang Enter mengirim, Shift+Enter bikin baris baru - setara
    binding <Return>/<Shift-Return> di versi Tkinter.

    Tingginya mengikuti isi: tumbuh ke atas (karena bar input menempel di bawah)
    dari INPUT_MIN_HEIGHT sampai INPUT_MAX_HEIGHT, lalu di-scroll. Setiap perubahan
    tinggi diumumkan lewat height_changed supaya bar di sekelilingnya ikut menyesuaikan."""
    send_requested = Signal()
    height_changed = Signal(int)
    expand_available = Signal(bool)   # True: isi sudah mentok tinggi maksimum, atau sedang diperluas
    user_typed = Signal()             # dipancarkan hanya saat user benar-benar mengetik / paste teks

    def __init__(self, parent=None):
        super().__init__(parent)
        self.expanded_height = 0      # 0 = tinggi otomatis; > 0 = tinggi tetap hasil Expand
        # Aplikasi hanya mengirim teks biasa (toPlainText). Tanpa ini, link yang disalin dari Edge
        # masuk sebagai HTML (judul halaman berupa hyperlink biru) dan yang terkirim hanya judulnya,
        # bukan URL-nya. Format dari Word/web juga tidak ikut terbawa lagi.
        self.setAcceptRichText(False)
        self._fitting = False
        # Dipasang pemilik: fungsi(teks_paste) -> teks pengganti atau None (paste apa adanya).
        # Dipanggil SEBELUM teks masuk ke kotak, jadi harus instan.
        self.paste_hook = None
        self._dropping = False
        self.setFixedHeight(INPUT_MIN_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        clear_scrollbar_background(self)        # strip latar di sisi scrollbar dihilangkan
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self.textChanged.connect(self._fit_height)   # kotak dikosongkan saat diperluas -> kembali kecil

    def _fit_height(self, *_):
        if self._fitting:
            return
        self._fitting = True
        try:
            chrome = self.height() - self.viewport().height()  # bingkai + padding
            wanted = int(self.document().size().height()) + chrome
            if self.document().isEmpty():
                self.expanded_height = 0
            height = self.expanded_height or max(INPUT_MIN_HEIGHT, min(INPUT_MAX_HEIGHT, wanted))
            self.expand_available.emit(bool(self.expanded_height) or wanted >= INPUT_MAX_HEIGHT)
            if height != self.height():
                self.setFixedHeight(height)
                self.height_changed.emit(height)
        finally:
            self._fitting = False

    def set_expanded_height(self, height: int):
        """Perluas ke `height` piksel; 0 mengembalikan tinggi otomatis."""
        self.expanded_height = max(INPUT_MAX_HEIGHT, height) if height > 0 else 0
        self._fit_height()
        self.ensureCursorVisible()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_height()   # lebar berubah -> pembungkusan baris berubah

    def insertFromMimeData(self, source):
        """Paste (Ctrl+V / klik kanan). Teks yang diseret ke kotak (drop) tidak dicek."""
        if self.paste_hook is not None and not self._dropping and source.hasText():
            try:
                replacement = self.paste_hook(source.text())
            except Exception as e:
                userdata.log_exception("paste_hook failed", e, "WARN")
                replacement = None
            if replacement:
                self.insertPlainText(replacement)
                self.user_typed.emit()
                self.setFocus()
                return
        if not source.hasText() and source.hasHtml():
            # Sumber langka yang hanya menaruh HTML di clipboard: jadikan teks biasa, bukan paste kosong.
            doc = QTextDocument()
            doc.setHtml(source.html())
            plain = doc.toPlainText()
            if plain:
                self.insertPlainText(plain)
                self.user_typed.emit()
            return
        super().insertFromMimeData(source)
        if source.hasText():
            self.user_typed.emit()

    def inputMethodEvent(self, event):
        super().inputMethodEvent(event)
        if event.commitString():
            self.user_typed.emit()

    def dropEvent(self, event):
        self._dropping = True
        try:
            super().dropEvent(event)
        finally:
            self._dropping = False

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)  # Shift+Enter -> baris baru normal
                self.user_typed.emit()
            else:
                self.send_requested.emit()
            return
        super().keyPressEvent(event)
        mods = event.modifiers()
        has_ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        has_alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        has_meta = bool(mods & Qt.KeyboardModifier.MetaModifier)
        is_shortcut = has_meta or (has_ctrl ^ has_alt)  # izinkan AltGr (Ctrl+Alt)
        txt = event.text()
        if not is_shortcut and txt and any(ch >= " " and ch != "\x7f" for ch in txt):
            self.user_typed.emit()


# Kategori emoji: (kunci di _EMOJI_DATA, emoji untuk tombol, nama untuk tooltip).
_CATEGORIES = (
    ("people",   "\U0001F600",    "People"),
    ("nature",   "\U0001F43B",    "Animals & Nature"),
    ("food",     "\U0001F354",    "Food & Drink"),
    ("activity", "\u26BD",        "Activity"),
    ("travel",   "\U0001F697",    "Travel"),
    ("objects",  "\U0001F4A1",    "Objects"),
    ("symbols",  "\u2764\ufe0f",  "Symbols"),
    ("flags",    "\U0001F3C1",    "Flags"),
)
_TONE_SAMPLE = "\u270b"      # contoh warna kulit kalau emoji yang diklik kanan tidak punya varian


def _screen_scale(screen) -> float:
    """Skala ukuran grid menurut tinggi logis layar: 0.9 (laptop kecil, 768 px ke bawah) sampai 1.1
    (1440 px ke atas); layar 1080 px kira-kira 1.0. Rentangnya sengaja sempit supaya tidak agresif."""
    if screen is None:
        return 1.0
    t = (screen.geometry().height() - 768) / (1440 - 768)
    return 0.9 + 0.2 * min(1.0, max(0.0, t))


class _EmojiGrid(QAbstractScrollArea):
    """Grid emoji yang hanya menggambar baris yang sedang tampil (virtual): jumlah emoji berapa
    pun, biayanya tetap sekitar satu layar. Satu widget saja, tanpa ribuan tombol.

    Ringan karena: (1) sel/huruf mengikuti layar yang dipakai, (2) tiap emoji digambar ke pixmap
    sekali (pada DPR layar saat ini, maks 2x) lalu hanya di-blit, (3) hover hanya menggambar ulang
    dua sel, bukan seluruh grid."""
    picked = Signal(str)
    tone_requested = Signal(str, QPoint)      # emoji contoh, posisi global klik kanan

    BASE_CELL = 42
    BASE_FONT = 24
    PAD = 8
    CACHE_MAX = 400           # jumlah gambar emoji yang disimpan (LRU); besar supaya scroll balik tidak menggambar ulang
    MAX_RASTER_DPR = 2.0      # layar >200%: digambar 2x lalu diskalakan Qt, bukan makin berat

    # Pemuatan bertahap: paintEvent tidak pernah merender emoji baru. Emoji yang belum ada di cache
    # tampil sebagai titik samar, lalu dirender di timer (LOAD_PER_TICK emoji tiap LOAD_INTERVAL_MS).
    # Naikkan LOAD_INTERVAL_MS / turunkan LOAD_PER_TICK untuk lebih pelan; sebaliknya untuk lebih cepat.
    LOAD_INTERVAL_MS = 1
    LOAD_PER_TICK = 5
    SCROLL_SETTLE_MS = 90     # selama scroll masih aktif tidak ada emoji baru yang dirender

    def __init__(self, items, tones, parent=None):
        super().__init__(parent)
        self._items = items
        self._tones = tones
        self._tone = 0
        self._hover = -1
        self.cell = self.BASE_CELL
        self._font = QFont("Segoe UI Emoji")
        self._font.setPixelSize(self.BASE_FONT)
        self._raster_dpr = 1.0
        self._color = ""
        self._cache = OrderedDict()          # teks emoji -> QPixmap
        self._last_scroll = 0.0              # waktu (monotonic) scroll terakhir
        self._loader = QTimer(self)
        self._loader.setSingleShot(True)
        self._loader.setTimerType(Qt.TimerType.CoarseTimer)
        self._loader.timeout.connect(self._load_next)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)      # fokus tetap di kotak ketik
        self.viewport().setMouseTracking(True)
        self.viewport().setAutoFillBackground(False)
        self.setStyleSheet("QAbstractScrollArea { background: transparent; border: none; }"
                           + scrollbar_stylesheet())
        clear_scrollbar_background(self)
        self.verticalScrollBar().setSingleStep(24)
        self.refresh_metrics(QGuiApplication.primaryScreen())

    # ------------------------------------------------------------------
    def refresh_metrics(self, screen=None):
        """Sesuaikan ukuran sel dan huruf dengan layar yang dipakai sekarang. Dipanggil setiap
        panel dibuka, jadi ikut berubah kalau jendela dipindah ke monitor lain."""
        screen = screen or self.screen() or QGuiApplication.primaryScreen()
        scale = _screen_scale(screen)
        cell = round(self.BASE_CELL * scale)
        px = round(self.BASE_FONT * scale)
        if cell == self.cell and px == self._font.pixelSize():
            return
        self.cell = cell
        self._font.setPixelSize(px)
        self._cache.clear()
        self._update_range()
        self.viewport().update()

    def set_items(self, items):
        """Ganti isi grid (pindah kategori); kembali ke atas."""
        self._items = items
        self._hover = -1
        self.verticalScrollBar().setValue(0)
        self._update_range()
        self.viewport().update()

    def set_tone(self, n: int):
        self._tone = n
        self.viewport().update()          # cache memakai teks emoji sebagai kunci, jadi tidak perlu dikosongkan

    def hideEvent(self, event):
        self._loader.stop()
        super().hideEvent(event)

    # ------------------------------------------------------------------
    def _cols(self) -> int:
        return max(1, (self.viewport().width() - 2 * self.PAD) // self.cell)

    def _shown(self, i: int) -> str:
        base = self._items[i]
        if self._tone:
            return self._tones.get(base, {}).get(self._tone, base)
        return base

    def _cell_rect(self, i: int, cols: int = None, scroll: int = None) -> QRect:
        cols = cols or self._cols()
        scroll = self.verticalScrollBar().value() if scroll is None else scroll
        row, col = divmod(i, cols)
        return QRect(self.PAD + col * self.cell, self.PAD + row * self.cell - scroll,
                     self.cell, self.cell)

    def _update_range(self):
        rows = -(-len(self._items) // self._cols())
        total = rows * self.cell + 2 * self.PAD
        bar = self.verticalScrollBar()
        bar.setPageStep(self.viewport().height())
        bar.setRange(0, max(0, total - self.viewport().height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_range()

    def showEvent(self, event):
        super().showEvent(event)
        self._update_range()

    def _index_at(self, pos) -> int:
        cols = self._cols()
        x = pos.x() - self.PAD
        y = pos.y() + self.verticalScrollBar().value() - self.PAD
        if x < 0 or y < 0 or x >= cols * self.cell:
            return -1
        i = (y // self.cell) * cols + (x // self.cell)
        return i if 0 <= i < len(self._items) else -1

    # ------------------------------------------------------------------
    def _glyph(self, text: str) -> QPixmap:
        """Gambar satu emoji (di tengah satu sel) ke pixmap; dipakai ulang lewat cache LRU."""
        pm = self._cache.get(text)
        if pm is not None:
            self._cache.move_to_end(text)
            return pm
        side = self.cell
        dpr = self._raster_dpr
        pm = QPixmap(round(side * dpr), round(side * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setFont(self._font)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setPen(QColor(self._color))
        # Tanpa pemotongan: sequence ZWJ yang lebar tetap utuh, rata tengah sel.
        p.drawText(QRect(0, 0, side, side), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextDontClip, text)
        p.end()
        self._cache[text] = pm
        if len(self._cache) > self.CACHE_MAX:
            self._cache.popitem(last=False)
        return pm

    def _visible_range(self):
        """(indeks pertama, indeks setelah terakhir) emoji yang sedang tampil di viewport."""
        cols = self._cols()
        scroll = self.verticalScrollBar().value()
        first_row = max(0, (scroll - self.PAD) // self.cell)
        last_row = (scroll + self.viewport().height() - self.PAD) // self.cell
        return first_row * cols, min(len(self._items), (last_row + 1) * cols)

    def _schedule_load(self, delay: int = None):
        if not self._loader.isActive():
            self._loader.start(self.LOAD_INTERVAL_MS if delay is None else max(1, delay))

    def _load_next(self):
        """Render LOAD_PER_TICK emoji yang belum ada di cache (urut dari kiri atas layar), lalu
        jadwalkan lagi kalau masih ada. Berhenti sebentar selama scroll berlangsung."""
        if not self.isVisible():
            return
        idle_ms = (time.monotonic() - self._last_scroll) * 1000
        if idle_ms < self.SCROLL_SETTLE_MS:
            self._schedule_load(int(self.SCROLL_SETTLE_MS - idle_ms) + 1)
            return
        lo, hi = self._visible_range()
        missing = [i for i in range(lo, hi) if self._shown(i) not in self._cache]
        for i in missing[:self.LOAD_PER_TICK]:
            self._glyph(self._shown(i))
            self.viewport().update(self._cell_rect(i))
        if len(missing) > self.LOAD_PER_TICK:
            self._schedule_load()

    def paintEvent(self, event):
        dpr = min(self.devicePixelRatioF(), self.MAX_RASTER_DPR)
        color = theme.text.primary
        if dpr != self._raster_dpr or color != self._color:     # pindah monitor / ganti tema
            self._raster_dpr, self._color = dpr, color
            self._cache.clear()
        cols = self._cols()
        scroll = self.verticalScrollBar().value()
        clip = event.rect()                      # hanya baris yang terkena area gambar ulang
        first_row = max(0, (scroll + clip.top() - self.PAD) // self.cell)
        last_row = (scroll + clip.bottom() - self.PAD) // self.cell
        painter = QPainter(self.viewport())
        pending = False
        for row in range(first_row, last_row + 1):
            for col in range(cols):
                i = row * cols + col
                if i >= len(self._items):
                    break
                rect = self._cell_rect(i, cols, scroll)
                if i == self._hover:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(128, 128, 128, 55))
                    painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 8, 8)
                pm = self._cache.get(self._shown(i))
                if pm is not None:
                    self._cache.move_to_end(self._shown(i))     # yang sedang tampil jangan sampai terbuang (LRU)
                    painter.drawPixmap(rect.topLeft(), pm)      # hanya blit; tidak pernah merender di sini
                else:
                    pending = True
                    painter.setPen(Qt.PenStyle.NoPen)          # penanda "belum dimuat"
                    painter.setBrush(QColor(128, 128, 128, 40))
                    painter.drawEllipse(rect.center(), 3, 3)
        painter.end()
        if pending:
            self._schedule_load()

    # ------------------------------------------------------------------
    def _set_hover(self, i: int):
        if i == self._hover:
            return
        old, self._hover = self._hover, i
        for idx in (old, i):
            if idx >= 0:
                self.viewport().update(self._cell_rect(idx))     # hanya dua sel

    def _sync_hover(self):
        """Setelah isi bergeser (scroll) sorotan harus mengikuti sel di bawah kursor."""
        pos = self.viewport().mapFromGlobal(QCursor.pos())
        self._set_hover(self._index_at(pos) if self.viewport().rect().contains(pos) else -1)

    def scrollContentsBy(self, dx, dy):
        self._last_scroll = time.monotonic()
        super().scrollContentsBy(dx, dy)
        self._sync_hover()

    def mouseMoveEvent(self, event):
        self._set_hover(self._index_at(event.position().toPoint()))

    def leaveEvent(self, event):
        self._set_hover(-1)

    def mouseReleaseEvent(self, event):
        i = self._index_at(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton:
            if i >= 0:
                self.picked.emit(self._shown(i))
        elif event.button() == Qt.MouseButton.RightButton:
            # Klik kanan = pilih warna kulit. Contoh: emoji yang diklik kalau punya varian, kalau tidak tangan.
            sample = self._items[i] if i >= 0 and self._tones.get(self._items[i]) else _TONE_SAMPLE
            self.tone_requested.emit(sample, event.globalPosition().toPoint())


class _TonePopup(QFrame):
    """Baris kecil enam pilihan warna kulit (bawaan + 5) yang muncul di dekat kursor."""
    chosen = Signal(int)

    def __init__(self, sample: str, variants: dict, current: int, parent=None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setObjectName("tonePopup")
        self.setStyleSheet(
            f"QFrame#tonePopup {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.default}; border-radius: 8px; }}")
        row = QHBoxLayout(self)
        row.setContentsMargins(6, 6, 6, 6)
        row.setSpacing(2)
        for n in range(6):
            btn = QPushButton(sample if n == 0 else variants.get(n, sample))
            btn.setFixedSize(38, 34)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip("Default" if n == 0 else f"Skin tone {n}")
            sel = "rgba(128, 128, 128, 90)" if n == current else "transparent"
            btn.setStyleSheet(
                f"QPushButton {{ background: {sel}; border: none; border-radius: 6px; padding: 0;"
                f" font-family: 'Segoe UI Emoji'; font-size: 18px; }}"
                f"QPushButton:hover {{ background: {theme.popup.item_hover}; }}")
            btn.clicked.connect(lambda checked=False, k=n: self._pick(k))
            row.addWidget(btn)

    def _pick(self, n: int):
        self.chosen.emit(n)
        self.close()

    def popup_at(self, global_pos: QPoint):
        """Tampil di atas kursor (di bawahnya kalau tidak muat), tetap di dalam layar."""
        self.adjustSize()
        screen = QGuiApplication.screenAt(global_pos) or QGuiApplication.primaryScreen()
        if screen is None:
            self.move(global_pos)
            self.show()
            return
        avail = screen.availableGeometry()
        w, h = self.width(), self.height()
        x = min(max(avail.left(), global_pos.x() - w // 2), avail.right() - w + 1)
        y = global_pos.y() - h - 8
        if y < avail.top():
            y = global_pos.y() + 8
        self.move(x, y)
        self.show()


class EmojiPanel(QWidget):
    """Panel emoji di bawah kotak ketik. Saat dibuka, bar input terangkat ke atas (panel muncul
    dengan animasi tinggi), bukan window baru.

    Isinya semua emoji standar Windows (sampai Emoji 15.1; data di bagian bawah file ini).
    Baris atas = tombol kategori (People, Animals & Nature, Food & Drink, Activity, Travel,
    Objects, Symbols, Flags). Warna kulit diganti dengan klik kanan pada grid."""
    emoji_selected = Signal(str)

    MAX_ROWS = 4
    BAR_HEIGHT = 34

    def __init__(self, parent=None):
        super().__init__(parent)
        self._groups, self._tones = _load_emoji_groups()
        cats = [c for c in _CATEGORIES if c[0] in self._groups]
        self._cat = cats[0][0] if cats else ""
        self._tone = 0
        self._open = False

        self.setObjectName("emojiPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"QWidget#emojiPanel {{ border-top: 1px solid {theme.border.default}; }}")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        bar = QWidget()
        bar.setFixedHeight(self.BAR_HEIGHT)
        bar.setStyleSheet("background: transparent;")
        bar_row = QHBoxLayout(bar)
        bar_row.setContentsMargins(10, 3, 10, 3)
        bar_row.setSpacing(2)
        self._cat_buttons = {}
        for key, icon, label in cats:
            btn = QPushButton(icon)
            btn.setFixedSize(38, 28)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(label)
            btn.clicked.connect(lambda checked=False, k=key: self._set_category(k))
            bar_row.addWidget(btn)
            self._cat_buttons[key] = btn
        bar_row.addStretch(1)
        outer.addWidget(bar)

        self._grid = _EmojiGrid(self._groups[self._cat], self._tones)
        self._grid.picked.connect(self.emoji_selected)
        self._grid.tone_requested.connect(self._show_tone_popup)
        outer.addWidget(self._grid, stretch=1)
        self._style_cat_buttons()
        self._update_hint()

        self._full_height = self._compute_full_height()
        self._anim = QPropertyAnimation(self, b"maximumHeight", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.finished.connect(self._on_anim_finished)
        self.setMaximumHeight(0)
        self.hide()

    def _compute_full_height(self) -> int:
        return self.MAX_ROWS * self._grid.cell + 2 * _EmojiGrid.PAD + 1 + self.BAR_HEIGHT

    def _style_cat_buttons(self):
        for key, btn in self._cat_buttons.items():
            sel = "rgba(128, 128, 128, 90)" if key == self._cat else "transparent"
            btn.setStyleSheet(
                f"QPushButton {{ background: {sel}; border: none; border-radius: 6px; padding: 0;"
                f" font-family: 'Segoe UI Emoji'; font-size: 15px; }}"
                "QPushButton:hover { background: rgba(128, 128, 128, 55); }")

    def _update_hint(self):
        # Petunjuk klik kanan hanya di People (di situ varian warna kulit paling banyak).
        self._grid.viewport().setToolTip("Right-click: skin tone" if self._cat == "people" else "")

    def _set_category(self, key: str):
        if key == self._cat:
            return
        self._cat = key
        self._style_cat_buttons()
        self._grid.set_items(self._groups[key])
        self._update_hint()

    def _show_tone_popup(self, sample: str, global_pos: QPoint):
        popup = _TonePopup(sample, self._tones.get(sample, {}), self._tone, self)
        popup.chosen.connect(self._set_tone)
        popup.popup_at(global_pos)

    def _set_tone(self, n: int):
        self._tone = n
        self._grid.set_tone(n)

    @property
    def is_open(self) -> bool:
        return self._open

    def toggle(self):
        self.set_open(not self._open)

    def set_open(self, open_: bool):
        self._open = open_
        self._anim.stop()
        if open_:
            self._grid.refresh_metrics(self.screen())      # ikut layar/monitor yang dipakai sekarang
            self._full_height = self._compute_full_height()
            self.show()
        self._anim.setStartValue(self.maximumHeight())
        self._anim.setEndValue(self._full_height if open_ else 0)
        self._anim.start()

    def _on_anim_finished(self):
        if not self._open:
            self.hide()


@functools.lru_cache(maxsize=1)
def _load_emoji_groups():
    """-> ({kategori: [emoji dasar berurutan]}, {emoji_dasar: {1..5: varian_warna_kulit}})."""
    import re
    sections = {}
    for name, body in re.findall(r"^(\w+):\n(.*?)(?=^\w+:\n|\Z)", _EMOJI_DATA.strip() + "\n", re.S | re.M):
        sections[name] = body.split()

    def to_text(seq: str) -> str:
        cps = [int(x, 16) for x in seq.split("-")]
        out = []
        for i, cp in enumerate(cps):
            out.append(chr(cp))
            nxt = cps[i + 1] if i + 1 < len(cps) else None
            if cp in _TEXT_DEFAULT and nxt not in _SKIN_TONES and nxt != 0xFE0F:
                out.append("\ufe0f")
        return "".join(out)

    def key_of(text: str) -> str:
        return "".join(ch for ch in text if ord(ch) not in _SKIN_TONES and ch != "\ufe0f")

    groups = {name: [to_text(x) for x in items] for name, items in sections.items() if name != "tone"}
    by_key = {key_of(b): b for items in groups.values() for b in items}
    tones = {}
    for item in sections.get("tone", []):
        text = to_text(item)
        mods = {ord(ch) - 0x1F3FA for ch in text if ord(ch) in _SKIN_TONES}
        b = by_key.get(key_of(text))
        if b is not None and len(mods) == 1:
            tones.setdefault(b, {})[mods.pop()] = text
    return groups, tones
