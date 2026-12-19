"""ScrollManager: menjaga posisi scroll area chat selama layout masih "settle".

Prinsip: posisi scroll TIDAK diatur dengan timer tetap, karena layout Qt baru
final beberapa event-loop kemudian (makin banyak bubble dan gambar, makin
lama). Selama jendela "settle" (default 300 ms) setiap kali rentang scroll
berubah, posisi dihitung ulang setelah layout selesai. Aksi scroll dari user
langsung melepas penjagaan.

Mode settle (tuple):
    ("bottom",)                    -> tempel ke dasar
    ("anchor", widget, offset_px)  -> jaga widget di offset_px dari tepi atas
    ("value", nilai_scroll)        -> kembali ke nilai scroll tertentu
"""
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QScrollBar, QStyle, QStyleOptionSlider


class ChatScrollBar(QScrollBar):
    """QScrollBar vertikal yang mendukung perpindahan thumb ke bawah saat lazy-load
    berjalan di tengah drag mouse, tanpa memantul kembali ke posisi 0 (paling atas)."""

    relative_dragged = Signal()

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self._drag_last_y = None
        self._drag_accum = 0.0
        self._custom_drag = False

    def enable_relative_drag(self):
        """Dipanggil saat lazy-load menggeser `value` ke bawah selagi user masih men-drag thumb."""
        if self.isSliderDown():
            self._custom_drag = True
            self._drag_accum = 0.0

    def mousePressEvent(self, event):
        self._custom_drag = False
        self._drag_accum = 0.0
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self._drag_last_y = event.position().y()

    def mouseMoveEvent(self, event):
        if self._custom_drag and self.isSliderDown():
            y = event.position().y()
            if self._drag_last_y is None:
                self._drag_last_y = y
                event.accept()
                return
            dy = y - self._drag_last_y
            self._drag_last_y = y

            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(
                QStyle.ComplexControl.CC_ScrollBar, opt, QStyle.SubControl.SC_ScrollBarGroove, self
            )
            slider = self.style().subControlRect(
                QStyle.ComplexControl.CC_ScrollBar, opt, QStyle.SubControl.SC_ScrollBarSlider, self
            )
            travel = max(1, groove.height() - slider.height())
            span = max(0, self.maximum() - self.minimum())
            if span > 0 and dy != 0:
                self._drag_accum += dy * span / travel
                step = int(self._drag_accum)
                if step != 0:
                    self._drag_accum -= step
                    new_val = max(self.minimum(), min(self.maximum(), self.value() + step))
                    self.relative_dragged.emit()
                    self.setValue(new_val)
            event.accept()
            return
        if self.isSliderDown():
            self._drag_last_y = event.position().y()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._custom_drag = False
        self._drag_last_y = None
        self._drag_accum = 0.0
        super().mouseReleaseEvent(event)


class ScrollManager:
    def __init__(self, scroll_area, on_settle_end=None, on_user_scroll=None):
        """
        on_settle_end : dipanggil tanpa argumen saat jendela settle selesai.
        on_user_scroll: dipanggil tanpa argumen saat user menggeser sendiri.
        """
        self._scroll_area = scroll_area
        self._on_settle_end = on_settle_end
        self._on_user_scroll = on_user_scroll
        self._settle = None
        self._token = 0
        self._pending = False

        # rangeChanged menjaga posisi saat layout tumbuh. actionTriggered hanya
        # muncul dari aksi USER (roda mouse, drag, keyboard), bukan dari
        # setValue() kode, jadi dipakai untuk melepas penjagaan posisi.
        bar = scroll_area.verticalScrollBar()
        bar.rangeChanged.connect(self._on_range_changed)
        bar.actionTriggered.connect(self._on_user_action)
        if hasattr(bar, "relative_dragged"):
            bar.relative_dragged.connect(lambda: self._on_user_action(None))

    # ------------------------------------------------------------------
    # Status
    @property
    def value(self) -> int:
        return self._scroll_area.verticalScrollBar().value()

    @property
    def is_settling(self) -> bool:
        return self._settle is not None

    @property
    def wants_bottom(self) -> bool:
        """True kalau sedang settle dengan mode "tempel ke dasar"."""
        return self._settle is not None and self._settle[0] == "bottom"

    def is_near_bottom(self, tolerance: int = 40) -> bool:
        bar = self._scroll_area.verticalScrollBar()
        return bar.value() >= bar.maximum() - tolerance

    @property
    def at_bottom(self) -> bool:
        """Scroll sudah di dasar (toleransi 40 px) atau sedang menuju dasar."""
        return self.is_near_bottom(40) or self.wants_bottom

    # ------------------------------------------------------------------
    # Kontrol
    def begin(self, mode, ms: int = 300):
        self._settle = mode
        self._token += 1
        token = self._token
        self._apply()
        QTimer.singleShot(0, self._scroll_area, self._apply)
        QTimer.singleShot(ms, self._scroll_area, lambda t=token: self._end(t))

    def release(self):
        """Lepas kendali (user menggeser sendiri -> jangan lawan)."""
        self._settle = None

    # ------------------------------------------------------------------
    # Internal
    def _on_range_changed(self, _lo, _hi):
        # Dipanggil saat tinggi konten berubah. Posisi dihitung ULANG di event
        # berikutnya (bukan di sini) supaya geometri bubble sudah final.
        if self._settle is None or self._pending:
            return
        self._pending = True
        QTimer.singleShot(0, self._scroll_area, self._apply)

    def _apply(self):
        self._pending = False
        mode = self._settle
        if mode is None:
            return
        bar = self._scroll_area.verticalScrollBar()
        if mode[0] == "bottom":
            bar.setValue(bar.maximum())
        elif mode[0] == "anchor":
            widget, offset = mode[1], mode[2]
            try:
                if bar.isSliderDown() and hasattr(bar, "enable_relative_drag"):
                    bar.enable_relative_drag()
                bar.setValue(max(0, widget.y() - offset))
            except RuntimeError:  # bubble sudah dihapus (chat berpindah / render ulang)
                self._settle = None
        elif mode[0] == "value":
            bar.setValue(min(mode[1], bar.maximum()))

    def _end(self, token: int):
        if token != self._token:
            return  # sudah ada settle yang lebih baru
        self._apply()
        self._settle = None
        if self._on_settle_end:
            self._on_settle_end()

    def _on_user_action(self, _action):
        self.release()
        if self._on_user_scroll:
            self._on_user_scroll()
