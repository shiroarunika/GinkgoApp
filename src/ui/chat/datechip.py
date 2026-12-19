"""Penanda tanggal di area chat: kotak kecil di tengah sebelum pesan hari yang baru.

Berdiri sendiri (tidak bergantung pada widgets.py). Tanggal dihitung dari field `epoch` pesan,
jadi format histori tidak berubah."""
from datetime import date, datetime, timedelta

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QWidget

from appearance import theme

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def day_of(msg):
    """Tanggal lokal sebuah pesan dari field `epoch`, atau None (histori lama tanpa epoch)."""
    ep = msg.get("epoch") if msg else None
    if not ep:
        return None
    try:
        return datetime.fromtimestamp(ep).date()
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def day_label(day: date, today: date = None) -> str:
    """Today / Yesterday / "Mon, 24 Nov" (tahun ini) / "24 Nov 2025" (tahun lain)."""
    today = today or date.today()
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    if day.year == today.year:
        return f"{_WEEKDAYS[day.weekday()]}, {day.day} {_MONTHS[day.month - 1]}"
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


class DateChip(QWidget):
    """Satu baris penuh di chat_layout berisi pill tanggal di tengah. Hanya tampilan: tidak
    bisa diklik dan tidak masuk ke peta bubble/status pesan."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setObjectName("dateChip")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 8, 0, 4)
        row.addStretch(1)
        self.label = QLabel(text)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setStyleSheet(
            f"background-color: rgba(128, 128, 128, 45); color: {theme.text.secondary};"
            " border-radius: 10px; padding: 3px 12px; font-size: 11px;")
        row.addWidget(self.label)
        row.addStretch(1)
