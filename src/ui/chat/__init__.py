"""Paket komponen UI chat. Dipakai dari lan_chat_ui_qt.py:

    from ui.chat import ChatBubble, ScrollManager, HistoryManager, ProfileManager, ...
"""
from .helpers import (AVATAR_SIZE, RISKY_EXTENSIONS, classify_target, format_size,
                      is_image_file, linkify_text, round_pixmap)
from .bubble import ChatBubble
from .scroll import ScrollManager
from .dialogs import MemberPickerDialog
from .crop_dialog import CropDialog, NameDialog
from .history import HistoryManager
from .profile import ProfileManager

__all__ = [
    "AVATAR_SIZE", "RISKY_EXTENSIONS", "classify_target", "format_size",
    "is_image_file", "linkify_text", "round_pixmap",
    "ChatBubble", "ScrollManager",
    "MemberPickerDialog", "CropDialog", "NameDialog",
    "HistoryManager", "ProfileManager",
]
