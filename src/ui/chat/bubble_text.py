"""Utilitas rendering teks, emoji, pixmap, dan label salin untuk ChatBubble."""
import functools
import os
import re

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PySide6.QtGui import QFont, QFontMetrics, QKeySequence, QPainter, QPixmap, QTextDocument
from PySide6.QtWidgets import QApplication, QLabel

from appearance import resource_path

EMOJI_INSET = 1               # makin besar angkanya, makin kecil emoji di bubble (px)
IMAGE_CORNER_RADIUS = 8       # px logis: lengkung sudut gambar di bubble (sedikit saja)

# Emoji: blok SMP, simbol BMP yang memang tampil sebagai emoji, atau simbol ber-FE0F, plus sambungannya.
_EMOJI_BASE = ("(?:[\U0001F000-\U0001FAFF]|[\u231A\u231B\u23F0\u23F3\u2615\u26A1\u26BD\u26D4\u2705"
               "\u2728\u274C\u2753\u2757\u2B50\u2B55]|[\u2000-\u2BFF](?=\uFE0F))")
_EMOJI_MOD = "[\uFE0F\u20E3\U0001F3FB-\U0001F3FF\U000E0020-\U000E007F]"
_EMOJI_RUN = re.compile(f"(?:{_EMOJI_BASE}{_EMOJI_MOD}*(?:\u200D(?:{_EMOJI_BASE}|[^\x00-\x7F]){_EMOJI_MOD}*)*)+")
_HTML_TAG = re.compile(r"(<[^>]+>)")
_IMG_TAG = re.compile(r'<img\b(?:[^>]*?\balt="([^"]*)")?[^>]*>')
_ICON_PIXMAP_CACHE: dict[tuple[str, int], QPixmap] = {}


def _cached_icon_pixmap(filename: str, size: int) -> QPixmap:
    key = (filename, size)
    pm = _ICON_PIXMAP_CACHE.get(key)
    if pm is not None:
        return pm
    raw = QPixmap(resource_path(os.path.join("assets", "icons", filename)))
    if raw.isNull():
        return raw  # jangan simpan null pixmap permanen bila gagal muat sementara
    raw = raw.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                     Qt.TransformationMode.SmoothTransformation)
    _ICON_PIXMAP_CACHE[key] = raw
    return raw


@functools.lru_cache(maxsize=256)
def _emoji_img_cached(emoji: str, height: int, dpr_key: int) -> str:
    dpr = dpr_key / 100.0
    emoji_font = QFont("Segoe UI Emoji")
    emoji_font.setPixelSize(max(1, height - EMOJI_INSET))
    width = max(height, QFontMetrics(emoji_font).horizontalAdvance(emoji) + 2)
    pm = QPixmap(round(width * dpr), round(height * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    painter.setFont(emoji_font)
    painter.drawText(QRectF(0, 0, width, height),
                     Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextDontClip, emoji)
    painter.end()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    try:
        pm.save(buffer, "PNG")
    finally:
        buffer.close()
    return (f'<img src="data:image/png;base64,{bytes(data.toBase64()).decode()}" alt="{emoji}" '
            f'width="{width}" height="{height}" style="vertical-align: bottom;">')


def _emoji_img(emoji: str, font: QFont, dpr: float) -> str:
    """Emoji sebagai gambar setinggi satu baris teks, sehingga tinggi baris tidak berubah."""
    height = QFontMetrics(font).height()
    return _emoji_img_cached(emoji, height, max(50, round(dpr * 100)))


def _render_emoji(html: str, font: QFont, dpr: float) -> str:
    """Ganti emoji di luar tag HTML dengan gambar."""
    parts = _HTML_TAG.split(html)
    for i in range(0, len(parts), 2):   # indeks genap = teks, ganjil = tag
        parts[i] = _EMOJI_RUN.sub(lambda m: _emoji_img(m.group(0), font, dpr), parts[i])
    return "".join(parts)


def _round_corners(pm: QPixmap, radius: float) -> QPixmap:
    """Salinan `pm` dengan sudut melengkung (sudutnya transparan, jadi warna bubble terlihat).
    Thumbnail asli di cache TIDAK diubah; yang dibulatkan hanya salinan untuk bubble ini."""
    if pm.isNull():
        return pm
    dpr = pm.devicePixelRatio() or 1.0
    out = QPixmap(pm.size())
    out.setDevicePixelRatio(dpr)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(Qt.GlobalColor.black)
    painter.drawRoundedRect(QRectF(0, 0, pm.width() / dpr, pm.height() / dpr), radius, radius)
    # SourceIn: gambar hanya tergambar di dalam bentuk bulat di atas, tepinya antialias mulus.
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.drawPixmap(0, 0, pm)
    painter.end()
    return out


class _MessageLabel(QLabel):
    """QLabel teks pesan. Saat Ctrl+C, titik putus tak terlihat (zero-width space) yang
    disisipkan linkify_text dibuang dulu supaya link yang disalin tetap utuh."""

    def _with_emoji(self, selected: str) -> str:
        """Gambar di dalam seleksi (U+FFFC) dikembalikan jadi emoji aslinya."""
        document = QTextDocument()
        document.setHtml(self.text())
        start = max(0, self.selectionStart())
        raw = document.toPlainText().encode("utf-16-le")[:start * 2]
        before = sum(1 for i in range(0, len(raw) - 1, 2) if raw[i] == 0xFC and raw[i + 1] == 0xFF)
        images = iter([m.group(1) or "" for m in _IMG_TAG.finditer(self.text())][before:])
        return "".join(next(images, "") if ch == "\ufffc" else ch for ch in selected)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy):
            text = self._with_emoji(self.selectedText()).replace("\u200b", "")
            if text:
                QApplication.clipboard().setText(text)
                event.accept()
                return
        super().keyPressEvent(event)
