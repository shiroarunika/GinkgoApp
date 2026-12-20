"""Transport TCP terenkripsi untuk Screen Sharing 2-arah selama panggilan suara.

Setiap arah (kirim & terima) berjalan di soket TCP independen dengan kunci ChaCha20-Poly1305
unik per sesi stream (HKDF dari X25519 call + stream_id acak), terpisah dari soket UDP audio 20 ms
agar traffic video tidak mengganggu suara telepon.
"""
from collections import deque
import socket
import struct
import threading

from data import userdata

from . import call_media as media

CONNECT_TIMEOUT = 5.0
ACCEPT_TIMEOUT = 8.0
IO_TIMEOUT = 0.5
SEND_BUF_BYTES = 256 * 1024
RECV_BUF_BYTES = 512 * 1024
MAX_AUDIO_QUEUE = 10      # maks ~200 ms antrean audio sistem agar tidak menumpuk lag


def _recv_exact(sock: socket.socket, n: int, stop_ev: threading.Event):
    buf = bytearray()
    while len(buf) < n:
        if stop_ev.is_set():
            return None
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            continue
        except OSError:
            return None
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


class ScreenOutStream:
    """Stream pengirim (listener TCP sementara -> 1 koneksi dari `peer_ip`)."""

    def __init__(self, peer_ip: str, cipher: media.ScreenCipher, stream_id: str, on_closed=None):
        self.peer_ip = peer_ip
        self.stream_id = stream_id
        self._cipher = cipher
        self._on_closed = on_closed
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._cond = threading.Condition()
        self._pending_video = None    # hanya 1 frame video terbaru (drop stale P-frame anti-lag)
        self._pending_audio = deque(maxlen=MAX_AUDIO_QUEUE)
        self._need_keyframe = threading.Event()
        self._need_keyframe.set()

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("", 0))
        srv.listen(2)
        srv.settimeout(IO_TIMEOUT)
        self._server = srv
        self.port = srv.getsockname()[1]
        self._conn = None
        self._thread = threading.Thread(target=self._run, name="screen-tx", daemon=True)
        self._thread.start()

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set() and not self._stop.is_set()

    def request_keyframe(self):
        self._need_keyframe.set()

    def consume_keyframe_request(self) -> bool:
        if self._need_keyframe.is_set():
            self._need_keyframe.clear()
            return True
        return False

    def push_video(self, kind: int, flags: int, width: int, height: int, payload: bytes):
        if self._stop.is_set() or not self._connected.is_set():
            return
        with self._cond:
            # Jika frame lama belum sempat terkirim dan terganti frame baru non-keyframe,
            # minta keyframe baru agar decoder lawan tidak kehilangan referensi P-frame.
            if self._pending_video is not None and not (flags & media.SCREEN_FLAG_KEYFRAME):
                self._need_keyframe.set()
            self._pending_video = (kind, flags, width, height, payload)
            self._cond.notify()

    def push_audio(self, pcm_bytes: bytes, mono_24k: bool = False):
        if self._stop.is_set() or not self._connected.is_set() or not pcm_bytes:
            return
        flags = media.SCREEN_FLAG_AUDIO_MONO_24K if mono_24k else 0
        with self._cond:
            self._pending_audio.append((media.SCREEN_KIND_AUDIO, flags, 0, 0, pcm_bytes))
            self._cond.notify()

    def _accept_peer(self):
        deadline_ticks = int(ACCEPT_TIMEOUT / IO_TIMEOUT)
        ticks = 0
        while not self._stop.is_set() and ticks < deadline_ticks:
            try:
                conn, addr = self._server.accept()
            except socket.timeout:
                ticks += 1
                continue
            except OSError:
                return None
            if addr[0] != self.peer_ip:
                userdata.log(f"[WARN] Screen share: rejected TCP connection from unexpected IP {addr[0]}")
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUF_BYTES)
                conn.settimeout(CONNECT_TIMEOUT)
            except OSError:
                pass
            return conn
        return None

    def _run(self):
        reason = "stopped"
        try:
            conn = self._accept_peer()
            self._close_server()
            if conn is None:
                reason = "timeout"
                return
            self._conn = conn
            self._connected.set()
            self._need_keyframe.set()

            while not self._stop.is_set():
                item = None
                with self._cond:
                    while not self._stop.is_set() and not self._pending_audio and self._pending_video is None:
                        self._cond.wait(timeout=0.2)
                    if self._stop.is_set():
                        break
                    # Prioritaskan audio sistem dulu (paket kecil 20 ms), lalu video terbaru.
                    if self._pending_audio:
                        item = self._pending_audio.popleft()
                    elif self._pending_video is not None:
                        item = self._pending_video
                        self._pending_video = None
                if item is None:
                    continue
                kind, flags, width, height, payload = item
                wire = self._cipher.seal_frame(kind, flags, width, height, payload)
                try:
                    conn.sendall(wire)
                except OSError:
                    reason = "disconnected"
                    break
        except Exception as exc:
            userdata.log(f"[WARN] Screen share sender error: {type(exc).__name__}: {exc}")
            reason = "error"
        finally:
            self._close_server()
            self._close_conn()
            self._connected.clear()
            if not self._stop.is_set() and callable(self._on_closed):
                try:
                    self._on_closed(self.stream_id, reason)
                except Exception:
                    pass

    def _close_server(self):
        srv, self._server = self._server, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass

    def _close_conn(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        with self._cond:
            self._pending_video = None
            self._pending_audio.clear()
            self._cond.notify_all()
        self._close_server()
        self._close_conn()


class ScreenInStream:
    """Stream penerima (connect TCP ke `(peer_ip, port)` lalu dekripsi setiap frame)."""

    def __init__(self, peer_ip: str, port: int, cipher: media.ScreenCipher, stream_id: str,
                 on_video=None, on_audio=None, on_closed=None):
        self.peer_ip = peer_ip
        self.port = int(port)
        self.stream_id = stream_id
        self._cipher = cipher
        self._on_video = on_video
        self._on_audio = on_audio
        self._on_closed = on_closed
        self._stop = threading.Event()
        self._conn = None
        self._thread = threading.Thread(target=self._run, name="screen-rx", daemon=True)
        self._thread.start()

    def _run(self):
        reason = "stopped"
        try:
            conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            conn.settimeout(CONNECT_TIMEOUT)
            conn.connect((self.peer_ip, self.port))
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECV_BUF_BYTES)
            conn.settimeout(IO_TIMEOUT)
            self._conn = conn

            max_body = media.SCREEN_HEADER_LEN + media.SCREEN_MAX_FRAME + media.TAG_LEN
            while not self._stop.is_set():
                len_bytes = _recv_exact(conn, 4, self._stop)
                if len_bytes is None:
                    reason = "disconnected"
                    break
                (body_len,) = struct.unpack(">I", len_bytes)
                if body_len < media.SCREEN_HEADER_LEN + media.TAG_LEN or body_len > max_body:
                    userdata.log(f"[WARN] Screen share: invalid frame length {body_len}")
                    reason = "malformed"
                    break
                body = _recv_exact(conn, body_len, self._stop)
                if body is None:
                    reason = "disconnected"
                    break
                try:
                    kind, flags, width, height, _seq, payload = self._cipher.open_frame(body)
                except media.CallPacketError as exc:
                    userdata.log(f"[WARN] Screen share frame rejected: {exc}")
                    reason = "security"
                    break

                if kind in (media.SCREEN_KIND_H264, media.SCREEN_KIND_JPEG):
                    if callable(self._on_video):
                        self._on_video(kind, flags, width, height, payload)
                elif kind == media.SCREEN_KIND_AUDIO:
                    if callable(self._on_audio):
                        if flags & media.SCREEN_FLAG_AUDIO_MONO_24K:
                            self._on_audio(payload, 24000, 1)
                        else:
                            self._on_audio(payload, 48000, 2)
        except OSError:
            reason = "disconnected"
        except Exception as exc:
            userdata.log(f"[WARN] Screen share receiver error: {type(exc).__name__}: {exc}")
            reason = "error"
        finally:
            self._close_conn()
            if not self._stop.is_set() and callable(self._on_closed):
                try:
                    self._on_closed(self.stream_id, reason)
                except Exception:
                    pass

    def _close_conn(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        self._close_conn()
