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
    return list(_native.list_monitors()) if _native is not None else []


def capture_monitor_preview(monitor_index: int, max_width: int = 260):
    if _native is None:
        return None
    return _native.capture_monitor_preview(int(monitor_index), int(max_width))


def _require_native():
    if _native is None:
        raise RuntimeError("Native screen share module (_screen_share_native) is not built.")
    return _native


class _NativeHandle:
    """Base class RAII-style untuk handle capsule native (close idempoten + context manager)."""

    _close_fn = None

    def __init__(self, handle):
        self._handle = handle
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        handle, self._handle = self._handle, None
        if handle is not None and _native is not None and self._close_fn is not None:
            try:
                getattr(_native, self._close_fn)(handle)
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class ScreenCapturer(_NativeHandle):
    _close_fn = "close_capturer"

    def __init__(self, monitor_index: int = 0, max_width: int = 1280, max_height: int = 720,
                 fps: int = 30, bitrate_kbps: int = 2500, prefer_codec: str = "h264"):
        mod = _require_native()
        super().__init__(mod.new_capturer(
            int(monitor_index), int(max_width), int(max_height),
            int(fps), int(bitrate_kbps), str(prefer_codec),
        ))

    def info(self) -> dict:
        return {} if (self._closed or self._handle is None) else dict(_native.capturer_info(self._handle))

    def grab_encoded(self, timeout_ms: int = 50, force_keyframe: bool = False):
        if self._closed or self._handle is None:
            return None
        return _native.grab_encoded(self._handle, int(timeout_ms), bool(force_keyframe))


class ScreenDecoder(_NativeHandle):
    _close_fn = "close_decoder"

    def __init__(self, codec_id: int = CODEC_H264):
        mod = _require_native()
        self._codec = int(codec_id)
        super().__init__(mod.new_decoder(self._codec))

    @property
    def codec(self) -> int:
        return self._codec

    def decode(self, payload: bytes):
        if self._closed or self._handle is None or not payload:
            return None
        return _native.decode_frame(self._handle, payload)


class SystemAudioCapturer(_NativeHandle):
    _close_fn = "close_audio_capturer"

    def __init__(self, sample_rate: int = 48000, channels: int = 2):
        mod = _require_native()
        super().__init__(mod.new_audio_capturer(int(sample_rate), int(channels)))

    def info(self) -> dict:
        return {} if (self._closed or self._handle is None) else dict(_native.audio_capturer_info(self._handle))

    def read_chunk(self, timeout_ms: int = 40):
        if self._closed or self._handle is None:
            return None
        return _native.read_audio_chunk(self._handle, int(timeout_ms))


class CaptureScheduler(_NativeHandle):
    """Scheduler native C++17: frame-paced video capture + WASAPI loopback pump tanpa loop Python."""
    _close_fn = "stop_scheduler"

    def __init__(self, capturer: ScreenCapturer, audio_cap: SystemAudioCapturer | None,
                 push_video, push_audio, consume_keyframe, is_connected,
                 fps: int = 30, mono_24k: bool = False):
        mod = _require_native()
        super().__init__(mod.start_scheduler(
            capturer._handle,
            audio_cap._handle if audio_cap is not None else None,
            push_video,
            push_audio,
            consume_keyframe,
            is_connected,
            int(fps),
            bool(mono_24k),
        ))

    def set_audio_muted(self, muted: bool):
        if not self._closed and self._handle is not None:
            _native.set_scheduler_audio_muted(self._handle, bool(muted))

    stop = _NativeHandle.close
