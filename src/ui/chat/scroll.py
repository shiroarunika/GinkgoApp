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
from PySide6.QtCore import QTimer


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
        QTimer.singleShot(0, self._apply)
        QTimer.singleShot(ms, lambda t=token: self._end(t))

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
        QTimer.singleShot(0, self._apply)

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
