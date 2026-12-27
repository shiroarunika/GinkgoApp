from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from appearance import qfont, theme
from utils import icons

VPN_BADGE_SIZE = 14
VPN_BADGE_TOOLTIP = "Connected through VPN / invite link"


def make_vpn_badge(size: int = VPN_BADGE_SIZE) -> QLabel:
    badge = QLabel()
    badge.setToolTip(VPN_BADGE_TOOLTIP)
    pm = icons.pixmap("vpn", size)
    if pm is not None:
        badge.setPixmap(pm)
        badge.setFixedSize(size, size)
        badge.setStyleSheet("background: transparent;")
        return badge
    badge.setText("VPN")
    badge.setFont(qfont("SemiBold", 6))
    badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
    badge.setStyleSheet(
        f"color: {theme.text.secondary}; background: transparent; padding: 0px 4px;"
        f" border: 1px solid {theme.dialog.input_border}; border-radius: 4px;")
    return badge
