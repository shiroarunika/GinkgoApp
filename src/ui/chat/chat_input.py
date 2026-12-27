import os

from PySide6.QtCore import Signal
from PySide6.QtGui import QImage, QPixmap

from .constants import INPUT_FONT_BOOST_PT
from .helpers import is_image_file
from .widgets import MultilineInput


class ChatInput(MultilineInput):
    image_pasted = Signal(QImage)
    image_files_pasted = Signal(list)
    files_pasted = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        font = self.font()
        font.setPointSizeF(font.pointSizeF() + INPUT_FONT_BOOST_PT)
        self.setFont(font)

    @staticmethod
    def _is_unc_path(path: str) -> bool:
        return path.startswith("\\\\") or path.startswith("//")

    @staticmethod
    def _local_paths(source) -> list:
        if not source.hasUrls():
            return []
        paths = [u.toLocalFile() for u in source.urls() if u.isLocalFile()]
        if paths and len(paths) == len(source.urls()) and all(
                not ChatInput._is_unc_path(p) and (os.path.isfile(p) or os.path.isdir(p)) for p in paths):
            return paths
        return []

    @staticmethod
    def _image_files(source) -> list:
        paths = ChatInput._local_paths(source)
        if paths and all(is_image_file(p) and os.path.isfile(p) for p in paths):
            return paths
        return []

    @staticmethod
    def _raw_image(source):
        if not source.hasImage() or source.hasText():
            return None
        data = source.imageData()
        if isinstance(data, QPixmap):
            data = data.toImage()
        if isinstance(data, QImage) and not data.isNull():
            return data
        return None

    def canInsertFromMimeData(self, source) -> bool:
        return bool(self._local_paths(source)) or self._raw_image(source) is not None \
            or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        paths = self._local_paths(source)
        if paths:
            self.files_pasted.emit(paths)
            if all(is_image_file(p) and os.path.isfile(p) for p in paths):
                self.image_files_pasted.emit(paths)
            return
        image = self._raw_image(source)
        if image is not None:
            self.image_pasted.emit(image)
            return
        super().insertFromMimeData(source)
