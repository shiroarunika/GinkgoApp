"""In-app image viewer for vault-encrypted images without writing plaintext to disk."""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QScrollArea, QVBoxLayout,
)

from appearance import theme
from core import addons as addons
from core import vault_media as vault_media


class EncryptedImageViewer(QDialog):

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self._path = path
        self._pixmap = vault_media.load_qpixmap(path)
        self.setWindowTitle(os.path.basename(path) or "Image Preview")
        self.resize(900, 680)
        self.setStyleSheet(
            f"QDialog {{ background-color: {theme.window.background}; color: {theme.text.primary}; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        self._label = QLabel(self._scroll)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setStyleSheet("background: transparent;")
        self._scroll.setWidget(self._label)
        root.addWidget(self._scroll, stretch=1)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        btn_copy = QPushButton("Copy Image", self)
        btn_copy.clicked.connect(self._copy_image)
        bar.addWidget(btn_copy)

        btn_save = QPushButton("Save As...", self)
        btn_save.clicked.connect(self._save_as)
        bar.addWidget(btn_save)

        btn_ext = QPushButton("Open External...", self)
        btn_ext.setToolTip("Temporarily decrypt to a private cache file and open in external viewer")
        btn_ext.clicked.connect(self._open_external)
        bar.addWidget(btn_ext)

        bar.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        bar.addWidget(btn_close)
        root.addLayout(bar)

        self._render_pixmap()

    def _render_pixmap(self):
        if self._pixmap.isNull():
            self._label.setText("Image could not be decrypted or loaded.")
            return
        avail = self._scroll.viewport().size()
        max_w = max(200, avail.width() - 16)
        max_h = max(200, avail.height() - 16)
        if self._pixmap.width() > max_w or self._pixmap.height() > max_h:
            scaled = self._pixmap.scaled(
                max_w, max_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._label.setPixmap(scaled)
        else:
            self._label.setPixmap(self._pixmap)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._render_pixmap()

    def _copy_image(self):
        if not self._pixmap.isNull():
            QApplication.clipboard().setPixmap(self._pixmap)

    def _save_as(self):
        name = os.path.basename(self._path) or "image.png"
        dest, _ = QFileDialog.getSaveFileName(self, "Save Image As", name, "Images (*.png *.jpg *.jpeg *.webp);;All Files (*)")
        if not dest:
            return
        try:
            raw = vault_media.read_bytes(self._path)
            with open(dest, "wb") as fh:
                fh.write(raw)
        except Exception as exc:
            QMessageBox.warning(self, "Save Failed", f"Could not save the image:\n{exc}")

    def _open_external(self):
        try:
            tmp = vault_media.materialize_temp_file(self._path)
            if not addons.open_photo_with_addon(tmp):
                os.startfile(tmp)
        except Exception as exc:
            QMessageBox.warning(self, "Open Failed", f"Could not open the image externally:\n{exc}")
