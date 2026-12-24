"""Focused tab mixins for SettingUI."""
from .appearance_tab import AppearanceTabMixin
from .general_tab import GeneralTabMixin
from .network_tab import NetworkTabMixin
from .notification_audio_tab import NotificationAudioTabMixin
from .privacy_security_tab import PrivacySecurityTabMixin

__all__ = [
    "AppearanceTabMixin",
    "GeneralTabMixin",
    "NetworkTabMixin",
    "NotificationAudioTabMixin",
    "PrivacySecurityTabMixin",
]
