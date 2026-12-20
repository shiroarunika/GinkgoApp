"""Wrapper Python tipis untuk modul native C++ `_screen_share_native` (DXGI/GDI + H.264/JPEG + WASAPI)."""
from __future__ import annotations

try:
    from . import _screen_share_native as _native
except ImportError:
    _native = None

CODEC_H264 = 1
CODEC_JPEG = 2
FLAG_KEYFRAME = 1


def is_available() -> bool:
    return _native is not None


def list_monitors() -> list:
    if _native is None:
        return []
    return list(_native.list_monitors())


def capture_monitor_preview(monitor_index: int, max_width: int = 260):
    if _native is None:
        return None
    return _native.capture_monitor_preview(int(monitor_index), int(max_width))


class ScreenCapturer:
    def __init__(self, monitor_index: int = 0, max_width: int = 1280, max_height: int = 720,
                 fps: int = 30, bitrate_kbps: int = 2500, prefer_codec: str = "h264"):
        if _native is None:
            raise RuntimeError("Native screen share module (_screen_share_native) is not built.")
        self._cap = _native.new_capturer(
            int(monitor_index), int(max_width), int(max_height),
            int(fps), int(bitrate_kbps), str(prefer_codec),
        )
        self._closed = False

    def info(self) -> dict:
        if self._closed or self._cap is None:
            return {}
        return dict(_native.capturer_info(self._cap))

    def grab_encoded(self, timeout_ms: int = 50, force_keyframe: bool = False):
        if self._closed or self._cap is None:
            return None
        return _native.grab_encoded(self._cap, int(timeout_ms), bool(force_keyframe))

    def close(self):
        if self._closed:
            return
        self._closed = True
        cap, self._cap = self._cap, None
        if cap is not None and _native is not None:
            try:
                _native.close_capturer(cap)
            except Exception:
                pass


class ScreenDecoder:
    def __init__(self, codec_id: int = CODEC_H264):
        if _native is None:
            raise RuntimeError("Native screen share module (_screen_share_native) is not built.")
        self._codec = int(codec_id)
        self._dec = _native.new_decoder(self._codec)
        self._closed = False

    @property
    def codec(self) -> int:
        return self._codec

    def decode(self, payload: bytes):
        if self._closed or self._dec is None or not payload:
            return None
        return _native.decode_frame(self._dec, payload)

    def close(self):
        if self._closed:
            return
        self._closed = True
        dec, self._dec = self._dec, None
        if dec is not None and _native is not None:
            try:
                _native.close_decoder(dec)
            except Exception:
                pass


class SystemAudioCapturer:
    def __init__(self, sample_rate: int = 48000, channels: int = 2):
        if _native is None:
            raise RuntimeError("Native screen share module (_screen_share_native) is not built.")
        self._cap = _native.new_audio_capturer(int(sample_rate), int(channels))
        self._closed = False

    def info(self) -> dict:
        if self._closed or self._cap is None:
            return {}
        return dict(_native.audio_capturer_info(self._cap))

    def read_chunk(self, timeout_ms: int = 40):
        if self._closed or self._cap is None:
            return None
        return _native.read_audio_chunk(self._cap, int(timeout_ms))

    def close(self):
        if self._closed:
            return
        self._closed = True
        cap, self._cap = self._cap, None
        if cap is not None and _native is not None:
            try:
                _native.close_audio_capturer(cap)
            except Exception:
                pass
