"""Fungsi murni dan konstanta bersama untuk paket chat. Tanpa state, tanpa widget.

Modul ini tidak mengimpor modul lain di chat/ maupun theme_qt, jadi bisa
diuji tanpa tema aplikasi.
"""
import os
import re
from html import escape as _html_escape

from data import userdata as userdata
from networking.sanitize import IMAGE_EXTENSIONS
from utils import icons as icons
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap, QPainter, QPainterPath
from PySide6.QtWidgets import QLabel, QMessageBox

# Dipakai UI utama, ChatBubble, dan ProfileManager. Ditaruh di sini (bukan di
# lan_chat_ui_qt.py) karena modul di dalam chat/ tidak boleh mengimpor file utama
# (akan jadi impor melingkar).
AVATAR_SIZE = 36

# File yang bisa dijalankan sebagai program / skrip / pemicu SMB: minta konfirmasi dulu sebelum dibuka.
RISKY_EXTENSIONS = (
    ".exe", ".bat", ".cmd", ".com", ".scr", ".msi", ".msp", ".mst", ".msix", ".appx",
    ".application", ".appref-ms", ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".wsc", ".sct", ".jar", ".lnk", ".url", ".scf", ".pif", ".cpl", ".msc",
    ".hta", ".reg", ".dll", ".inf", ".chm", ".diagcab", ".search-ms", ".library-ms",
    ".settingcontent-ms", ".iso", ".img", ".vhd", ".vhdx", ".docm", ".xlsm", ".pptm",
    ".xll", ".slk", ".iqy", ".py", ".pyw", ".html", ".htm", ".mht", ".mhtml", ".svg",
)


def plain_label(text: str = "") -> QLabel:
    """QLabel yang SELALU menampilkan teks apa adanya (tanpa render HTML).

    QLabel default memakai AutoText: kalau teks tampak seperti HTML, Qt merendernya.
    Username, nama grup, nama file, dst. datang dari jaringan, jadi tidak boleh
    dirender sebagai HTML (tag <img> ke path UNC bisa memicu koneksi SMB)."""
    lbl = QLabel()
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    lbl.setText(text)
    return lbl


def plain_tooltip(text: str) -> str:
    """Tooltip dari teks tak tepercaya. Tooltip juga auto-detect rich text, jadi teks
    di-escape lalu dibungkus <span> supaya pasti dirender sebagai teks biasa."""
    return f"<span>{_html_escape(str(text), quote=False)}</span>"


def safe_message_box(parent, icon, title: str, text: str,
                     buttons=QMessageBox.StandardButton.Ok,
                     default=QMessageBox.StandardButton.NoButton):
    """Pengganti QMessageBox.warning/question/... yang memaksa PlainText.
    Fungsi statis QMessageBox memakai AutoText sehingga teks dari peer ikut dirender.
    Mengembalikan StandardButton yang ditekan."""
    if icon in (QMessageBox.Icon.Warning, QMessageBox.Icon.Critical):
        try:
            from core import crashlog
            crashlog.log_dialog(title, text, is_error=(icon == QMessageBox.Icon.Critical))
        except Exception:
            pass
    box = QMessageBox(icon, title, text, buttons, parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    if default != QMessageBox.StandardButton.NoButton:
        box.setDefaultButton(default)
    return QMessageBox.StandardButton(box.exec())


def classify_target(target_id: str) -> str:
    if target_id == "BROADCAST-ALL":
        return "broadcast_all"
    if target_id.startswith("BCAST-"):
        return "broadcast_custom"
    if target_id.startswith("GROUP-"):
        return "group"
    return "private"

_LINK_PATTERN = re.compile(
    r'(https?://\S+'
    r'|`?(?:\\\\|[A-Za-z]:\\)[^`\n]{1,300}`(?=\s|$|[.,;:!?)])'
    r'|\\\\[^\s\\]+(?:\\[^\s\\]+)*'
    r'|[A-Za-z]:\\[^\s]+)'                               
)

# QLabel hanya memecah baris di spasi. URL atau kata panjang tanpa spasi tidak bisa
# dipecah, sehingga terpotong di tepi bubble. Solusinya: zero-width space (U+200B)
# sebagai titik putus yang tak terlihat. Hanya dipasang di teks TAMPILAN, tidak di href.
_ZWSP = "\u200b"
_URL_BREAK_AFTER = frozenset("/?&=-_.#%:;,+@~\\")
_WRAP_CHUNK = 8            # jarak maksimum antar titik putus pada deretan tanpa spasi
_LONG_WORD_MIN = 30        # kata biasa baru dipecah paksa kalau lebih panjang dari ini
_LONG_WORD = re.compile(r"\S{%d,}" % (_LONG_WORD_MIN + 1))


def _soft_wrap_link(text: str) -> str:
    """Titik putus setelah pemisah URL (/ ? & = - _ . dst.) dan paling jauh tiap _WRAP_CHUNK karakter."""
    out, run = [], 0
    for ch in text:
        out.append(ch)
        run += 1
        if ch in _URL_BREAK_AFTER or run >= _WRAP_CHUNK:
            out.append(_ZWSP)
            run = 0
    return "".join(out)


def _break_long_words(text: str) -> str:
    """Pecah paksa kata biasa yang sangat panjang (mis. 'aaaa...' 200 huruf). Kata normal tidak disentuh."""
    def force(m):
        w = m.group(0)
        return _ZWSP.join(w[i:i + _WRAP_CHUNK] for i in range(0, len(w), _WRAP_CHUNK))
    return _LONG_WORD.sub(force, text)


def linkify_text(text: str, link_color: str) -> str:
    def escape(s: str) -> str:
        # Tanda kutip ikut di-escape: href dibungkus "..." jadi tanpa ini
        # sebuah " di dalam URL bisa keluar dari atribut dan menyisipkan atribut/tag lain.
        return (
            s.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;")
             .replace("'", "&#39;")
        )

    parts = _LINK_PATTERN.split(text)
    html_parts = []
    for part in parts:
        if _LINK_PATTERN.fullmatch(part or ""):
            path = part.strip("` ")            # buang pembungkus backtick dan spasi di tepi
            if path.startswith("\\\\"):
                host = path[2:].split("\\", 1)[0]
                from utils import unc_detect
                if not unc_detect.host_allowed(host):
                    html_parts.append(escape(_break_long_words(part)))
                    continue
            escaped = escape(path)
            # Ikon link di kanan teks link (di dalam <a>, jadi ikut bisa diklik).
            icon_html = icons.html_img("link", 12, tint=link_color)
            suffix = f"&nbsp;{icon_html}" if icon_html else ""
            shown = escape(_soft_wrap_link(path))   # hanya tampilan; href memakai `escaped` yang utuh
            html_parts.append(f'<a href="{escaped}" style="color:{link_color};">{shown}{suffix}</a>')
        else:
            html_parts.append(escape(_break_long_words(part)))
    # \n jadi <br> supaya baris baru di pesan tetap terlihat sebagai baris baru
    return "".join(html_parts).replace("\n", "<br>")


def round_pixmap(pixmap: QPixmap, size: int) -> QPixmap:
    """Buat versi bulat dari sebuah QPixmap - dipakai untuk semua avatar
    supaya konsisten dengan gaya rounded di seluruh app."""
    scaled = pixmap.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                            Qt.TransformationMode.SmoothTransformation)
    rounded = QPixmap(size, size)
    rounded.fill(Qt.GlobalColor.transparent)
    painter = QPainter(rounded)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addEllipse(0, 0, size, size)
    painter.setClipPath(path)
    x = (scaled.width() - size) // 2
    y = (scaled.height() - size) // 2
    painter.drawPixmap(-x, -y, scaled)
    painter.end()
    return rounded



def is_image_file(path) -> bool:
    """True kalau ekstensi file termasuk gambar yang bisa ditampilkan sebagai foto."""
    return os.path.splitext(str(path))[1].lower() in IMAGE_EXTENSIONS


def is_voice_path(path) -> bool:
    """True untuk file WAV di folder pesan suara aplikasi (rekaman kita atau yang kita terima)."""
    try:
        p = os.path.normcase(os.path.abspath(path))
        voice_dir = os.path.normcase(os.path.abspath(userdata.VOICE_DIR))
        return p.endswith(".wav") and os.path.dirname(p) == voice_dir
    except (TypeError, ValueError):
        return False


def format_size(num_bytes) -> str:
    """Ukuran file yang mudah dibaca: 532 B, 12.3 KB, 4.5 MB, 1.2 GB."""
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
