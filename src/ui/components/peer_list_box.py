"""PeerListBox: kotak berisi daftar baris peer, kecil di awal (cukup untuk 1,5 baris) dan bisa di-expand.

Dipakai halaman Security untuk daftar Trusted / Pending / Blocked. Kotak ini hanya menata baris;
isi dan tombol aksi tiap baris dibuat pemanggil (lihat SecurityUI) dan diberikan lewat set_rows().
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from appearance import qfont, scrollbar_stylesheet, theme

BOX_RADIUS = 16


class PeerListBox(QFrame):
    ROW_HEIGHT = 56            # tinggi satu baris peer (px)
    ROW_SPACING = 4
    EMPTY_HEIGHT = 36
    EXPANDED_MAX_ROWS = 5      # tinggi maksimum saat di-expand; selebihnya di-scroll di dalam kotak

    def __init__(self, title: str, empty_text: str, parent=None):
        super().__init__(parent)
        self._empty_text = empty_text
        self._count = 0
        self._expanded = False

        self.setObjectName("peerListBox")
        self.setStyleSheet(
            f"QFrame#peerListBox {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.divider}; border-radius: {BOX_RADIUS}px; }}"
            " QLabel { background: transparent; }")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 8, 10, 10)
        outer.setSpacing(6)

        head = QHBoxLayout()
        self._title = QLabel(title)
        self._title.setFont(qfont("SemiBold", 10))
        head.addWidget(self._title)
        self._count_lbl = QLabel("")
        self._count_lbl.setFont(qfont("Regular", 9))
        self._count_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        head.addWidget(self._count_lbl)
        head.addStretch(1)
        self.btn_expand = QPushButton("Expand ▾")
        self.btn_expand.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_expand.setStyleSheet(
            f"QPushButton {{ color: {theme.text.primary}; background: transparent; border: none;"
            f" padding: 2px 8px; border-radius: 8px; }}"
            f"QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}")
        self.btn_expand.clicked.connect(self._toggle)
        head.addWidget(self.btn_expand)
        outer.addLayout(head)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            " QWidget#peerListBody { background: transparent; }"
            " QWidget#peerListRow { background: transparent; }" + scrollbar_stylesheet())
        self.scroll.viewport().setStyleSheet("background: transparent;")
        self._body = QWidget()
        self._body.setObjectName("peerListBody")
        self._body.setStyleSheet("background: transparent;")
        self._layout = QVBoxLayout(self._body)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(self.ROW_SPACING)
        self.scroll.setWidget(self._body)
        outer.addWidget(self.scroll)

        self.set_rows([])

    # ------------------------------------------------------------------
    def set_rows(self, rows: list):
        """Ganti seluruh isi. `rows` = daftar QWidget (tiap baris diberi tinggi ROW_HEIGHT di sini)."""
        while self._layout.count():
            item = self._layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        self._count = len(rows)
        if not rows:
            lbl = QLabel(self._empty_text)
            lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent; padding: 6px 2px;")
            self._layout.addWidget(lbl)
        for row in rows:
            if not row.objectName():
                row.setObjectName("peerListRow")
            row.setFixedHeight(self.ROW_HEIGHT)
            self._layout.addWidget(row)
        self._count_lbl.setText(f"({self._count})" if self._count else "")
        self._apply_height()

    def _toggle(self):
        self._expanded = not self._expanded
        self._apply_height()

    def _apply_height(self):
        n, rh, sp = self._count, self.ROW_HEIGHT, self.ROW_SPACING
        if n == 0:
            height = self.EMPTY_HEIGHT
        elif n == 1:
            height = rh
        elif self._expanded:
            full = n * rh + (n - 1) * sp
            cap = self.EXPANDED_MAX_ROWS * rh + (self.EXPANDED_MAX_ROWS - 1) * sp
            height = min(full, cap)
        else:
            height = int(rh * 1.5 + sp)   # satu baris penuh + setengah baris berikutnya = tanda masih ada lagi
        self.scroll.setFixedHeight(height)
        self.btn_expand.setVisible(n >= 2)
        self.btn_expand.setText("Collapse ▴" if self._expanded else "Expand ▾")
        if not self._expanded:
            self.scroll.verticalScrollBar().setValue(0)
