"""Kotak ketik pesan dengan paste gambar.

Ctrl+V (atau klik kanan > Paste) saat clipboard berisi gambar, misalnya hasil Snipping Tool, atau
file gambar yang disalin di Explorer, menambahkannya ke pratinjau lampiran, bukan menyisipkannya ke
teks. Clipboard yang juga berisi teks (mis. salinan sel Excel) tetap di-paste sebagai teks."""
import os

from PySide6.QtCore import Signal
from PySide6.QtGui import QImage, QPixmap

from .constants import INPUT_FONT_BOOST_PT
from .helpers import is_image_file
from .widgets import MultilineInput


class ChatInput(MultilineInput):
    image_pasted = Signal(QImage)        # gambar mentah dari clipboard
    image_files_pasted = Signal(list)    # path file gambar yang disalin / diseret ke kotak

    def __init__(self, parent=None):
        super().__init__(parent)
        font = self.font()
        font.setPointSizeF(font.pointSizeF() + INPUT_FONT_BOOST_PT)
        self.setFont(font)

    @staticmethod
    def _is_unc_path(path: str) -> bool:
        return path.startswith("\\\\") or path.startswith("//")

    @staticmethod
    def _image_files(source) -> list:
        """Path file gambar lokal di mime data, hanya jika SEMUA urlnya file gambar yang ada.
        Path UNC ditolak sebelum os.path.isfile() agar tidak memicu probe SMB di UI thread."""
        if not source.hasUrls():
            return []
        paths = [u.toLocalFile() for u in source.urls() if u.isLocalFile()]
        if paths and len(paths) == len(source.urls()) and all(
                not ChatInput._is_unc_path(p) and is_image_file(p) and os.path.isfile(p) for p in paths):
            return paths
        return []

    @staticmethod
    def _raw_image(source):
        """QImage dari mime data (gambar tanpa teks), atau None."""
        if not source.hasImage() or source.hasText():
            return None
        data = source.imageData()
        if isinstance(data, QPixmap):
            data = data.toImage()
        if isinstance(data, QImage) and not data.isNull():
            return data
        return None

    def canInsertFromMimeData(self, source) -> bool:
        return bool(self._image_files(source)) or self._raw_image(source) is not None \
            or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        files = self._image_files(source)
        if files:
            self.image_files_pasted.emit(files)
            return
        image = self._raw_image(source)
        if image is not None:
            self.image_pasted.emit(image)
            return
        super().insertFromMimeData(source)
