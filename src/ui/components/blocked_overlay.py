"""Popup di dalam jendela utama (bukan jendela baru) untuk membuka blokir peer.

Latar belakangnya adalah tangkapan jendela yang di-blur, seperti menu samping. Klik di luar
panel, tombol ✕, atau tombol Esc menutupnya.
"""
from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from appearance import styles as _styles
from appearance import qcolor_text, qfont, scrollbar_stylesheet, theme

BLUR_RADIUS = 14
PANEL_WIDTH = 420
PANEL_MAX_HEIGHT = 420


class BlockedPeersOverlay(QWidget):
    def __init__(self, parent: QWidget, get_blocked, unblock, on_changed=None):
        """
        get_blocked : () -> list[(peer_id, nama, ip)]
        unblock     : (peer_id) -> None
        on_changed  : () -> None, dipanggil setelah ada yang dibuka blokirnya
        """
        super().__init__(parent)
        self._get_blocked = get_blocked
        self._unblock = unblock
        self._on_changed = on_changed
        self._bg = QPixmap()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.hide()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)

        self.panel = QFrame()
        self.panel.setObjectName("blockedPanel")
        self.panel.setFixedWidth(PANEL_WIDTH)
        self.panel.setStyleSheet(f"""
            QFrame#blockedPanel {{
                background-color: {theme.dialog.background};
                border: 1px solid {theme.dialog.border};
                border-radius: 10px;
            }}
            QLabel {{ background: transparent; color: {theme.dialog.text}; }}
        """)
        pl = QVBoxLayout(self.panel)
        pl.setContentsMargins(16, 14, 16, 16)
        pl.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("Blocked Peers")
        title.setFont(qfont("Bold", 11))
        head.addWidget(title, stretch=1)
        btn_close = QPushButton("✕")
        btn_close.setFixedSize(26, 26)
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.setStyleSheet(
            f"QPushButton {{ color: {theme.dialog.text}; background: transparent; border: none; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.dialog_button.hover}; border-radius: 13px; }}")
        btn_close.clicked.connect(self.close_overlay)
        head.addWidget(btn_close)
        pl.addLayout(head)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; } QWidget#blockedList { background: transparent; }"
                                  + scrollbar_stylesheet())
        self.list_widget = QWidget()
        self.list_widget.setObjectName("blockedList")
        self.list_layout = QVBoxLayout(self.list_widget)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(6)
        self.scroll.setWidget(self.list_widget)
        pl.addWidget(self.scroll)

        row.addWidget(self.panel)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)

    # ------------------------------------------------------------------
    def popup(self):
        parent = self.parentWidget()
        self.hide()                      # supaya popup tidak ikut tertangkap
        self.setGeometry(parent.rect())
        self._capture_background()
        self._rebuild()
        self.show()
        self.raise_()
        self.setFocus()

    def close_overlay(self):
        self.hide()

    def reposition(self):
        """Dipanggil saat jendela berubah ukuran."""
        if self.isVisible():
            self.popup()

    def _capture_background(self):
        parent = self.parentWidget()
        source = parent.grab()
        dpr = source.devicePixelRatio()
        source.setDevicePixelRatio(1.0)
        from ui.main_window import SideMenu   # impor lokal: hindari impor melingkar
        img = SideMenu._blur_pixmap(source, BLUR_RADIUS * dpr)
        self._bg = QPixmap.fromImage(img)
        self._bg.setDevicePixelRatio(dpr)

    def _rebuild(self):
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        blocked = self._get_blocked()
        if not blocked:
            lbl = QLabel("No peers are blocked.")
            lbl.setStyleSheet(f"color: {theme.dialog.subtle}; background: transparent; padding: 8px 0;")
            self.list_layout.addWidget(lbl)
        for peer_id, name, ip in blocked:
            self.list_layout.addWidget(self._make_row(peer_id, name, ip))
        self.list_layout.addStretch(1)

        rows = max(1, len(blocked))
        self.scroll.setFixedHeight(min(PANEL_MAX_HEIGHT, 8 + rows * 54))

    def _make_row(self, peer_id: str, name: str, ip: str) -> QWidget:
        row = QWidget()
        row.setFixedHeight(48)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(4, 2, 4, 2)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        n = QLabel(name)
        n.setTextFormat(Qt.TextFormat.PlainText)     # nama berasal dari jaringan
        n.setFont(qfont("SemiBold", 10))
        i = QLabel(ip)
        i.setTextFormat(Qt.TextFormat.PlainText)
        i.setFont(qfont("Regular", 8))
        i.setStyleSheet(f"color: {theme.dialog.subtle}; background: transparent;")
        texts.addWidget(n)
        texts.addWidget(i)
        lay.addLayout(texts, stretch=1)
        btn = QPushButton("Unblock")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(_styles.dialog_button(theme, "normal", radius=8, padding="6px 14px"))
        btn.clicked.connect(lambda _=False, pid=peer_id: self._do_unblock(pid))
        lay.addWidget(btn)
        return row

    def _do_unblock(self, peer_id: str):
        self._unblock(peer_id)
        self._rebuild()
        if self._on_changed:
            self._on_changed()

    # ------------------------------------------------------------------
    def paintEvent(self, event):
        p = QPainter(self)
        if not self._bg.isNull():
            p.drawPixmap(0, 0, self._bg)
        p.fillRect(self.rect(), QColor(*qcolor_text(theme.dialog.overlay)))
        p.end()

    def mousePressEvent(self, event):
        # Klik di luar panel menutup; klik di dalam panel ditangani widget anak.
        if not self.panel.geometry().contains(event.position().toPoint()):
            self.close_overlay()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close_overlay()
            return
        super().keyPressEvent(event)
