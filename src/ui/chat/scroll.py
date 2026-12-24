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
from PySide6.QtCore import QEasingCurve, QEvent, QObject, QRectF, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QScrollBar, QStyle, QStyleOptionSlider

from appearance import theme


class ChatScrollBar(QScrollBar):
    """QScrollBar vertikal area chat:
    - Mendukung perpindahan thumb ke bawah saat lazy-load berjalan di tengah drag mouse.
    - Melebar halus ke arah kiri ketika kursor mendekati tepi kanan area chat atau
      saat diarahkan/di-drag, tanpa menggeser layout bubble chat."""

    relative_dragged = Signal()

    BAR_WIDTH = 14            # lebar tetap area klik scrollbar (tanpa reflow bubble)
    COLLAPSED_WIDTH = 4.0     # lebar handle normal (px)
    EXPANDED_WIDTH = 11.0     # lebar handle saat kursor dekat / hover / drag (px)
    RIGHT_MARGIN = 2.0        # jarak tepi kanan handle dari tepi kanan widget
    VERTICAL_MARGIN = 3.0     # margin atas/bawah handle
    PROXIMITY_PX = 40         # jarak dari tepi kanan chat_scroll untuk mulai melebar
    EXPAND_MS = 130
    COLLAPSE_MS = 180

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self.setObjectName("chatScrollBar")
        self.setMouseTracking(True)
        self._drag_last_y = None
        self._drag_accum = 0.0
        self._custom_drag = False

        self._handle_width = self.COLLAPSED_WIDTH
        self._hovered = False
        self._near_cursor = False
        self._expanded = False
        self._watched_scroll = None

        self._anim = QVariantAnimation(self)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim_value)

    def attach_proximity(self, scroll_area):
        """Pasang pemantau posisi kursor pada `scroll_area` agar scrollbar melebar ke kiri
        ketika kursor mendekati tepi kanan area chat."""
        if self._watched_scroll is scroll_area:
            return
        self._watched_scroll = scroll_area
        scroll_area.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        scroll_area.installEventFilter(self)

    def _on_anim_value(self, value):
        self._handle_width = float(value)
        self.update()

    def _set_expanded(self, expanded: bool):
        expanded = bool(expanded)
        if expanded == self._expanded:
            return
        self._expanded = expanded
        target = self.EXPANDED_WIDTH if expanded else self.COLLAPSED_WIDTH
        self._anim.stop()
        self._anim.setDuration(self.EXPAND_MS if expanded else self.COLLAPSE_MS)
        self._anim.setStartValue(self._handle_width)
        self._anim.setEndValue(target)
        self._anim.start()

    def _refresh_expand_state(self):
        self._set_expanded(self._hovered or self._near_cursor or self.isSliderDown())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._watched_scroll:
            etype = event.type()
            if etype == QEvent.Type.HoverMove:
                x = event.position().x()
                near = (watched.width() - x) <= self.PROXIMITY_PX
                if near != self._near_cursor:
                    self._near_cursor = near
                    self._refresh_expand_state()
            elif etype in (QEvent.Type.HoverLeave, QEvent.Type.Leave):
                if self._near_cursor:
                    self._near_cursor = False
                    self._refresh_expand_state()
        return super().eventFilter(watched, event)

    def enterEvent(self, event):
        self._hovered = True
        self._refresh_expand_state()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._refresh_expand_state()
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        if self.maximum() <= self.minimum():
            return
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        slider = self.style().subControlRect(
            QStyle.ComplexControl.CC_ScrollBar, opt, QStyle.SubControl.SC_ScrollBarSlider, self
        )
        if slider.height() <= 0:
            return

        w = max(2.0, min(self._handle_width, float(self.width()) - self.RIGHT_MARGIN))
        right_x = float(self.width()) - self.RIGHT_MARGIN
        left_x = right_x - w
        top_y = float(slider.top()) + self.VERTICAL_MARGIN
        height = max(16.0, float(slider.height()) - 2.0 * self.VERTICAL_MARGIN)
        max_bottom = float(self.height()) - self.VERTICAL_MARGIN
        if top_y + height > max_bottom:
            top_y = max(self.VERTICAL_MARGIN, max_bottom - height)

        color_str = (
            theme.scrollbar.handle_hover
            if (self._hovered or self.isSliderDown())
            else theme.scrollbar.handle
        )
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color_str))
        radius = w * 0.5
        painter.drawRoundedRect(QRectF(left_x, top_y, w, height), radius, radius)
        painter.end()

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
            self._refresh_expand_state()
            self.update()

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
        self._refresh_expand_state()
        self.update()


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
        self._anim = None
        self._anim_start = 0
        self._anim_token = 0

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
        self._stop_anim()
        self._settle = mode
        self._token += 1
        token = self._token
        self._apply()
        QTimer.singleShot(0, self._scroll_area, self._apply)
        QTimer.singleShot(ms, self._scroll_area, lambda t=token: self._end(t))

    def begin_smooth_bottom(self, min_ms: int = 200, max_ms: int = 380):
        """Gulir halus ke dasar chat; otomatis mengikuti perubahan tinggi konten dan batal bila user scroll."""
        self._stop_anim()
        bar = self._scroll_area.verticalScrollBar()
        start = bar.value()
        distance = bar.maximum() - start
        if distance <= 0:
            self.begin(("bottom",))
            return

        duration = max(min_ms, min(max_ms, int(140 + distance * 0.14)))
        self._settle = ("bottom",)
        self._token += 1
        token = self._token
        self._anim_start = start
        self._anim_token = token

        anim = QVariantAnimation(self._scroll_area)
        anim.setDuration(duration)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.valueChanged.connect(lambda p, t=token: self._on_smooth_step(p, t))
        anim.finished.connect(lambda t=token: self._on_smooth_finished(t))
        self._anim = anim
        anim.start()

    def release(self):
        """Lepas kendali (user menggeser sendiri -> jangan lawan)."""
        self._stop_anim()
        self._settle = None

    def _stop_anim(self):
        anim = self._anim
        if anim is None:
            return
        self._anim = None
        self._anim_token = 0
        try:
            anim.stop()
            anim.deleteLater()
        except RuntimeError:
            pass

    def _on_smooth_step(self, progress, token: int):
        if token != self._anim_token or self._settle is None:
            return
        bar = self._scroll_area.verticalScrollBar()
        target = bar.maximum()
        val = round(self._anim_start + (target - self._anim_start) * float(progress))
        bar.setValue(min(target, max(bar.minimum(), val)))

    def _on_smooth_finished(self, token: int):
        if token != self._anim_token:
            return
        self._stop_anim()
        if self._settle is None or token != self._token:
            return
        self._apply()
        QTimer.singleShot(120, self._scroll_area, lambda t=token: self._end(t))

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
        if self._anim is not None:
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
