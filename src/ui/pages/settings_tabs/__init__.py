"""Focused tab mixins for SettingUI."""
from .general_tab import GeneralTabMixin
from .network_tab import NetworkTabMixin
from .notification_audio_tab import NotificationAudioTabMixin
from .privacy_security_tab import PrivacySecurityTabMixin

__all__ = [
    "GeneralTabMixin",
    "NetworkTabMixin",
    "NotificationAudioTabMixin",
    "PrivacySecurityTabMixin",
]
