import functools
import hashlib
import os

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QLinearGradient, QPainter

from data.handled_log import log_handled as _log_handled

from appearance import qfont, resource_path
from core import vault_media as vault_media
from data import userdata as userdata

AVATAR_IMG_SIZE = 200
JPG_QUALITY = 92

_VOWELS = frozenset("aeiou")

AVATAR_PALETTE = (
    "#D9534F",
    "#E06C43",
    "#D9822B",
    "#2E9E6B",
    "#1F9D8B",
    "#2B8CBE",
    "#3B7DDD",
    "#5B6AD0",
    "#7C5CC4",
    "#A453B8",
    "#C84B89",
    "#4F7D96",
    "#5E8B5A",
    "#B5654D",
    "#3B8EA5",
    "#6B63B5",
)


def avatar_initials(name: str) -> str:
    raw = (name or "").strip()
    if not raw:
        return "?"
    words = ["".join(ch for ch in part if ch.isalnum()) for part in raw.split()]
    words = [w for w in words if w]
    if not words:
        return "?"
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()

    w = words[0]
    n = len(w)
    if n == 1:
        return w[0].upper()
    if n == 2:
        return w[0].upper() + w[1].lower()

    mid = n // 2
    order = [mid]
    for d in range(1, n):
        if mid + d < n:
            order.append(mid + d)
        if mid - d >= 1:
            order.append(mid - d)

    chosen = None
    for idx in order:
        ch = w[idx]
        if ch.isalpha() and ch.lower() not in _VOWELS:
            chosen = ch
            break
    if chosen is None:
        chosen = w[mid]
    return w[0].upper() + chosen.lower()


def avatar_color(seed: str) -> str:
    key = (seed or "default").strip().lower()
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(AVATAR_PALETTE)
    return AVATAR_PALETTE[idx]


def render_initials_image(initials: str, bg_hex: str, size: int = AVATAR_IMG_SIZE) -> QImage:
    text = (initials or "?").strip() or "?"
    img = QImage(size, size, QImage.Format.Format_RGB32)
    base = QColor(bg_hex)
    if not base.isValid():
        base = QColor(AVATAR_PALETTE[0])

    painter = QPainter(img)
    painter.setRenderHints(
        QPainter.RenderHint.Antialiasing
        | QPainter.RenderHint.TextAntialiasing
        | QPainter.RenderHint.SmoothPixmapTransform
    )
    grad = QLinearGradient(0, 0, 0, size)
    grad.setColorAt(0.0, base.lighter(108))
    grad.setColorAt(1.0, base.darker(108))
    painter.fillRect(0, 0, size, size, grad)

    font = qfont("SemiBold", 10)
    px_size = int(round(size * (0.48 if len(text) == 1 else 0.41)))
    font.setPixelSize(max(12, px_size))
    painter.setFont(font)
    painter.setPen(QColor("#FFFFFF"))

    fm = QFontMetricsF(font)
    tb = fm.tightBoundingRect(text)
    if tb.width() > 0 and tb.height() > 0:
        x = (size - tb.width()) / 2.0 - tb.left()
        y = (size - tb.height()) / 2.0 - tb.top()
        painter.drawText(QPointF(x, y), text)
    else:
        painter.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, text)

    painter.end()
    return img


def remove_default_avatar_jpgs(target_dir: str, stem: str, keep_path: str = ""):
    if not target_dir or not stem or not os.path.isdir(target_dir):
        return
    prefix = f"{stem}_"
    keep = os.path.abspath(keep_path) if keep_path else ""
    try:
        names = os.listdir(target_dir)
    except OSError:
        return
    for name in names:
        if not (name.startswith(prefix) and name.lower().endswith(".jpg")):
            continue
        full = os.path.join(target_dir, name)
        if keep and os.path.abspath(full) == keep:
            continue
        try:
            os.remove(full)
        except OSError as _exc:
            userdata.log_ignored("remove_default_avatar_jpgs", _exc)


def ensure_default_avatar_jpg(target_dir: str, stem: str, name: str, color_seed: str = "") -> str:
    initials = avatar_initials(name)
    bg_hex = avatar_color(color_seed or name or stem)
    tag = hashlib.sha256(f"{initials}|{bg_hex}|v1".encode("utf-8")).hexdigest()[:8]
    path = os.path.join(target_dir, f"{stem}_{tag}.jpg")
    if os.path.isfile(path):
        return path

    try:
        os.makedirs(target_dir, exist_ok=True)
        img = render_initials_image(initials, bg_hex)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        try:
            saved = img.save(buf, "JPG", JPG_QUALITY)
            raw = bytes(buf.data()) if saved else b""
        finally:
            buf.close()
        if not saved or not raw:
            return ""
        vault_media.write_encrypted(path, raw)
        remove_default_avatar_jpgs(target_dir, stem, keep_path=path)
        return path
    except Exception as _exc:
        userdata.log_ignored("ensure_default_avatar_jpg", _exc)
        return ""


@functools.lru_cache(maxsize=1)
def _legacy_logo_signature():
    logo_path = resource_path("assets/icons/icon_logo.png")
    try:
        with open(logo_path, "rb") as f:
            data = f.read()
        return len(data), hashlib.sha256(data).digest()
    except OSError:
        return None, None


def is_legacy_default_logo(filepath: str) -> bool:
    if not filepath:
        return False
    logo_size, logo_hash = _legacy_logo_signature()
    if logo_size is None:
        return False
    try:
        if vault_media.logical_size(filepath) != logo_size:
            return False
        data = vault_media.read_bytes(filepath)
        return hashlib.sha256(data).digest() == logo_hash
    except Exception:
        return False
