"""Transport TCP terenkripsi untuk Screen Sharing 2-arah selama panggilan suara (C++17 _net_native).

Seluruh socket TCP, prioritas audio, drop-stale-video, dan ChaCha20-Poly1305 berjalan di
thread native C++17 tanpa menahan GIL.
"""
from . import _net_native
from . import call_media as media


class ScreenOutStream:
    """Stream pengirim (listener TCP sementara -> 1 koneksi terenkripsi dari `peer_ip`)."""

    def __init__(self, peer_ip: str, cipher: media.ScreenCipher, stream_id: str, on_closed=None):
        self.peer_ip = peer_ip
        self.stream_id = stream_id
        self._cipher = cipher
        self._native = _net_native.screen_out_new(peer_ip, cipher._native, stream_id, on_closed)
        self.port = _net_native.screen_out_port(self._native)

    @property
    def is_connected(self) -> bool:
        return bool(self._native and _net_native.screen_out_is_connected(self._native))

    def request_keyframe(self):
        if self._native is not None:
            _net_native.screen_out_request_keyframe(self._native)

    def consume_keyframe_request(self) -> bool:
        if self._native is None:
            return False
        return bool(_net_native.screen_out_consume_keyframe(self._native))

    def push_video(self, kind: int, flags: int, width: int, height: int, payload: bytes):
        if self._native is not None:
            _net_native.screen_out_push_video(self._native, int(kind), int(flags), int(width), int(height), payload)

    def push_audio(self, pcm_bytes: bytes, mono_24k: bool = False):
        if self._native is not None and pcm_bytes:
            _net_native.screen_out_push_audio(self._native, pcm_bytes, bool(mono_24k))

    def stop(self):
        cap, self._native = self._native, None
        if cap is not None:
            _net_native.screen_out_stop(cap)


class ScreenInStream:
    """Stream penerima (connect TCP ke `(peer_ip, port)` + dekripsi C++17 di luar GIL)."""

    def __init__(self, peer_ip: str, port: int, cipher: media.ScreenCipher, stream_id: str,
                 on_video=None, on_audio=None, on_closed=None):
        self.peer_ip = peer_ip
        self.port = int(port)
        self.stream_id = stream_id
        self._cipher = cipher
        self._native = _net_native.screen_in_new(
            peer_ip, int(port), cipher._native, stream_id, on_video, on_audio, on_closed,
        )

    def stop(self):
        cap, self._native = self._native, None
        if cap is not None:
            _net_native.screen_in_stop(cap)
