"""Telepon suara satu lawan satu.

Alur
  1. Penelepon menekan tombol telepon: kirim `call_invite` (lewat saluran pesan terenkripsi) berisi kunci
     publik X25519 sementara + port UDP. Penerima melihat jendela panggilan masuk.
  2. Penerima menekan Terima: kirim `call_accept` (kunci publik sementaranya + port UDP). Kedua sisi kini
     punya kunci per arah (lihat call_media.py) dan soket UDP.
  3. TES JARINGAN 1 DETIK: kedua sisi saling mengirim 50 paket uji (20 ms sekali, ukuran sama dengan
     paket suara, terenkripsi dengan kunci panggilan). Tiap sisi menilai paket yang DITERIMA:
       - aman   : semua paket lolos autentikasi (tidak ada yang dipalsukan/rusak) dan kunci terbukti sama;
       - lancar : kehilangan paket <= MAX_LOSS dan jitter <= MAX_JITTER_MS.
     Hasil dikirim ke lawan (`call_report`). Panggilan hanya tersambung bila KEDUA sisi lolos; kalau tidak,
     panggilan digagalkan di kedua sisi dengan peringatan.
  4. Tersambung: frame suara 20 ms (PCM 16 kHz) terenkripsi per paket lewat UDP. Penerima menampung di
     jitter buffer. Tidak ada paket sama sekali selama CALL_DEAD_TIMEOUT: panggilan diputus.

Kelas ini tidak menyentuh perangkat audio maupun Qt. UI menyuapkan frame mikrofon lewat
`send_audio_frame` dan mengambil frame untuk speaker lewat `pull_playback_frame`, serta menerima kejadian
lewat callback `on_call_event` (dict dengan kunci "event": incoming / state / ended).
"""
import base64
import binascii
import re
import socket
import threading
import time

from data import userdata as userdata

from . import _net_native
from . import call_media as media
from .call_screen import ScreenInStream, ScreenOutStream
from .sanitize import clean_str
from .shared import MESSAGE_PORT, _send_framed_tcp, run_async

RING_TIMEOUT = 30.0               # penelepon menyerah bila tidak diangkat selama ini
CHECK_HEAD_START = 0.2            # penerima menunda paket ujinya sebentar: penelepon baru menerima `call_accept`
CHECK_GRACE = 0.5                 # tambahan menunggu paket uji yang terlambat sebelum dinilai
REPORT_TIMEOUT = 3.0              # menunggu laporan hasil tes dari lawan
CALL_DEAD_TIMEOUT = 8.0           # tidak ada satu pun paket dari lawan selama ini: putus
SIGNAL_TIMEOUT = 5.0
SIGNAL_ATTEMPTS = 2

_CALL_ID_RE = re.compile(r"[0-9a-f]{32}")


def _clean_call_id(value) -> str:
    return value if isinstance(value, str) and _CALL_ID_RE.fullmatch(value) else ""


def _decode_key(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == 32 else None


def _clean_port(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 1024 <= value <= 65535 else None


def _num(value, low: float, high: float, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, float(value)))


class _Call:
    """Keadaan satu panggilan (hanya satu panggilan pada satu waktu)."""

    def __init__(self, call_id: str, peer_id: str, outgoing: bool):
        self.call_id = call_id
        self.peer_id = peer_id
        self.outgoing = outgoing
        self.state = "calling" if outgoing else "ringing"      # calling/ringing -> checking -> active
        self.peer_ip = None
        self.peer_udp_port = None
        self.peer_eph = None
        self.eph_private = None
        self.eph_public = None
        self.shared_secret = None
        self.cipher = None
        self.screen_out = None
        self.screen_in = None
        self.screen_in_meta = None
        self.sock = None
        self.udp_port = None
        self.udp_native = None
        self.stats = media.ProbeStats()
        self.own_result = None
        self.peer_report = None
        self.peer_report_event = threading.Event()
        self.complete_event = threading.Event()               # semua paket uji sudah diterima
        self.stop = threading.Event()
        self.jitter = media.JitterBuffer(target=2, max_frames=6)
        self.muted = False
        self.last_rx = time.monotonic()
        self.started_at = None
        self.ring_timer = None


class CallService:
    def __init__(self, ctx, registry):
        self._ctx = ctx
        self._registry = registry
        self._lock = threading.RLock()
        self._call = None
        self._on_screen_video = None
        self._on_screen_audio = None

    def set_screen_callbacks(self, on_video=None, on_audio=None):
        """Pasang callback penerima frame video & audio sistem screen share (dipanggil dari thread screen-rx)."""
        self._on_screen_video = on_video
        self._on_screen_audio = on_audio

    # ------------------------------------------------------------------
    # Pendaftaran ke saluran pesan
    def message_handlers(self) -> dict:
        return {
            "call_invite": self._on_invite,
            "call_accept": self._on_accept,
            "call_reject": self._on_reject,
            "call_end": self._on_end,
            "call_report": self._on_report,
            "call_screen_start": self._on_screen_start,
            "call_screen_stop": self._on_screen_stop,
            "call_screen_keyframe": self._on_screen_keyframe,
        }

    def stop(self):
        call = self._call
        if call is not None:
            self._end(call.call_id, "hangup", "Call ended.", warning=False, notify="app_closing", sync=True)

    # ------------------------------------------------------------------
    # Pembantu
    def _name(self, peer_id: str) -> str:
        info = self._registry.get(peer_id) or {}
        return info.get("username") or peer_id

    def _emit(self, event: dict):
        callback = self._ctx.callbacks.on_call_event
        if callback:
            try:
                callback(event)
            except Exception as e:                     # noqa: BLE001 - UI tidak boleh merusak panggilan
                userdata.log_exception("on_call_event callback failed", e, "WARN")

    def _emit_state(self, call: _Call):
        self._emit({"event": "state", "call_id": call.call_id, "peer_id": call.peer_id,
                    "name": self._name(call.peer_id), "state": call.state, "outgoing": call.outgoing})

    def _send_signal(self, peer_id: str, ip: str, payload: dict) -> bool:
        payload = {**payload, "id": self._ctx.my_id}
        for _ in range(SIGNAL_ATTEMPTS):
            if _send_framed_tcp(ip, MESSAGE_PORT, payload, SIGNAL_TIMEOUT, peer_id):
                return True
        return False

    def _send_signal_async(self, call: _Call, payload: dict, on_fail=None):
        def run():
            if not self._send_signal(call.peer_id, call.peer_ip, payload) and on_fail:
                on_fail()
        run_async(run)

    def _udp_send(self, call: _Call, datagram: bytes):
        """Satu-satunya jalan keluar paket UDP (tes memasang kehilangan/jitter buatan di sini)."""
        sock, port = call.sock, call.peer_udp_port
        if sock is None or port is None:
            return
        try:
            sock.sendto(datagram, (call.peer_ip, port))
        except OSError:
            pass

    @staticmethod
    def _open_socket() -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 256 * 1024)
        sock.bind(("", 0))
        sock.settimeout(0.2)
        ioctl = getattr(sock, "ioctl", None)               # Windows: ICMP "port unreachable" tidak boleh merusak recvfrom
        if ioctl is not None and hasattr(socket, "SIO_UDP_CONNRESET"):
            try:
                ioctl(socket.SIO_UDP_CONNRESET, False)
            except OSError:
                pass
        return sock

    def active_call(self):
        """Salinan ringkas panggilan yang sedang berjalan, atau None."""
        call = self._call
        if call is None:
            return None
        return {"call_id": call.call_id, "peer_id": call.peer_id, "state": call.state, "outgoing": call.outgoing}

    # ------------------------------------------------------------------
    # Perintah dari UI
    def start_call(self, peer_id: str):
        """-> (call_id, "") bila panggilan dimulai, atau (None, alasan yang bisa ditampilkan)."""
        if not media.AVAILABLE:
            return None, "Voice calls need the 'cryptography' package, which is not installed."
        if not self._ctx.running:
            return None, "The network is not running."
        ip = self._registry.reachable_ip(peer_id)
        if not ip:
            return None, "This contact is offline or unreachable."
        with self._lock:
            if self._call is not None:
                return None, "You are already in a call."
            call = _Call(media.new_call_id(), peer_id, outgoing=True)
            call.peer_ip = ip
            try:
                call.eph_private, call.eph_public = media.ephemeral_keypair()
                call.sock = self._open_socket()
            except OSError as e:
                return None, f"The audio connection could not be opened: {e}"
            call.udp_port = call.sock.getsockname()[1]
            call.ring_timer = threading.Timer(RING_TIMEOUT, self._ring_timeout, args=(call.call_id,))
            call.ring_timer.daemon = True
            self._call = call
            call.ring_timer.start()
        self._emit_state(call)
        payload = {"type": "call_invite", "call_id": call.call_id,
                   "eph": base64.b64encode(call.eph_public).decode("ascii"), "udp_port": call.udp_port}
        name = self._name(peer_id)
        self._send_signal_async(call, payload, on_fail=lambda: self._end(
            call.call_id, "unreachable", f"Could not reach {name}.", warning=True))
        return call.call_id, ""

    def accept_call(self, call_id: str):
        """Terima panggilan masuk. -> (True, "") atau (False, alasan)."""
        setup_failed = False
        with self._lock:
            call = self._call
            if call is None or call.call_id != call_id or call.state != "ringing":
                return False, "This call is no longer available."
            if call.ring_timer:
                call.ring_timer.cancel()
            try:
                call.eph_private, call.eph_public = media.ephemeral_keypair()
                call.shared_secret = media.exchange_secret(call.eph_private, call.peer_eph)
                call.cipher = media.derive_cipher(call.eph_private, call.peer_eph, call.call_id,
                                                  call.peer_id, self._ctx.my_id, i_am_caller=False)
                call.sock = self._open_socket()
            except (ValueError, OSError) as e:
                userdata.log(f"[WARN] Call: could not accept the call: {e}")
                setup_failed = True
            else:
                call.udp_port = call.sock.getsockname()[1]
                call.state = "checking"
                self._start_threads(call)
        if setup_failed:
            self._end(call_id, "error", "The call could not be set up securely.", warning=True,
                      notify="failed")
            return False, "The call could not be set up securely."
        self._emit_state(call)
        payload = {"type": "call_accept", "call_id": call.call_id,
                   "eph": base64.b64encode(call.eph_public).decode("ascii"), "udp_port": call.udp_port}
        name = self._name(call.peer_id)
        self._send_signal_async(call, payload, on_fail=lambda: self._end(
            call.call_id, "unreachable", f"Could not reach {name}.", warning=True))
        return True, ""

    def reject_call(self, call_id: str) -> bool:
        return self._end(call_id, "declined", "Call declined.", warning=False, notify="declined",
                         expected_states=("ringing",))

    def hang_up(self, call_id=None):
        """Akhiri panggilan (juga membatalkan yang belum diangkat)."""
        with self._lock:
            call = self._call
            if call is None or (call_id and call.call_id != call_id):
                return
            cid, state = call.call_id, call.state
        if state == "ringing":
            if self.reject_call(cid):
                return
        elif state == "calling":
            if self._end(cid, "cancelled", "Call cancelled.", warning=False, notify="cancel",
                         expected_states=("calling",)):
                return
        self._end(cid, "hangup", "Call ended.", warning=False, notify="hangup")

    def set_muted(self, muted: bool):
        call = self._call
        if call is not None:
            call.muted = bool(muted)

    def send_audio_frame(self, pcm: bytes):
        """Satu frame mikrofon 20 ms (FRAME_BYTES). Saat bisu, hening yang dikirim: paket tetap mengalir
        supaya lawan tahu sambungan masih hidup."""
        call = self._call
        if call is None or call.state != "active" or call.cipher is None or len(pcm) != media.FRAME_BYTES:
            return
        if call.udp_native is not None and type(self)._udp_send is CallService._udp_send:
            _net_native.voice_udp_send_audio(call.udp_native, pcm, call.muted)
            return
        data = media.SILENCE if call.muted else pcm
        self._udp_send(call, call.cipher.seal(media.KIND_AUDIO, data))

    def pull_playback_frame(self) -> bytes:
        """Frame berikutnya untuk speaker (hening kalau belum ada)."""
        call = self._call
        if call is None or call.state != "active":
            return media.SILENCE
        return call.jitter.pop()

    # ------------------------------------------------------------------
    # Screen sharing 2-arah selama panggilan aktif
    def start_screen_share(self, codec: int, width: int, height: int, fps: int,
                           has_audio: bool = False, audio_rate: int = 48000, audio_channels: int = 2):
        """Mulai stream share screen keluar (terenkripsi E2E). -> (ScreenOutStream, '') atau (None, alasan)."""
        old_out = None
        with self._lock:
            call = self._call
            if call is None or call.state != "active" or not call.shared_secret or not call.peer_ip:
                return None, "Screen sharing is only available during an active call."
            stream_id = media.new_stream_id()
            caller_id = self._ctx.my_id if call.outgoing else call.peer_id
            callee_id = call.peer_id if call.outgoing else self._ctx.my_id
            cipher = media.derive_screen_cipher(
                call.shared_secret, call.call_id, stream_id, caller_id, callee_id,
                sender_is_caller=call.outgoing,
            )
            call_id = call.call_id

            def _on_out_closed(sid: str, reason: str):
                emit = False
                with self._lock:
                    cur = self._call
                    if cur is call and cur.screen_out is not None and cur.screen_out.stream_id == sid:
                        cur.screen_out = None
                        emit = True
                if emit:
                    self._emit({"event": "screen_local_stopped", "call_id": call_id, "reason": reason})

            try:
                stream = ScreenOutStream(call.peer_ip, cipher, stream_id, on_closed=_on_out_closed)
            except OSError as e:
                return None, f"Could not open screen share stream: {e}"
            old_out, call.screen_out = call.screen_out, stream
            payload = {
                "type": "call_screen_start",
                "call_id": call.call_id,
                "stream_id": stream_id,
                "tcp_port": stream.port,
                "codec": int(codec),
                "width": int(width),
                "height": int(height),
                "fps": int(fps),
                "has_audio": bool(has_audio),
                "audio_rate": int(audio_rate),
                "audio_channels": int(audio_channels),
            }
        if old_out is not None:
            old_out.stop()
        self._send_signal_async(call, payload)
        return stream, ""

    def stop_screen_share(self, notify: bool = True):
        """Hentikan share screen keluar tanpa memutus panggilan suara maupun share lawan."""
        stream = None
        call = None
        stream_id = ""
        with self._lock:
            call = self._call
            if call is not None and call.screen_out is not None:
                stream = call.screen_out
                stream_id = stream.stream_id
                call.screen_out = None
        if stream is not None:
            stream.stop()
            if notify and call is not None and call.peer_ip:
                self._send_signal_async(call, {
                    "type": "call_screen_stop",
                    "call_id": call.call_id,
                    "stream_id": stream_id,
                })

    def stop_incoming_screen(self):
        """Hentikan tampilan/stream video masuk dari lawan tanpa mematikan panggilan suara."""
        stream = None
        call_id = None
        peer_id = None
        with self._lock:
            call = self._call
            if call is not None and call.screen_in is not None:
                stream = call.screen_in
                call.screen_in = None
                call.screen_in_meta = None
                call_id = call.call_id
                peer_id = call.peer_id
        if stream is not None:
            stream.stop()
            self._emit({"event": "screen_remote_stopped", "call_id": call_id,
                        "peer_id": peer_id, "reason": "local_hide"})

    def request_screen_keyframe(self):
        with self._lock:
            call = self._call
            if call is None or call.state != "active" or not call.peer_ip:
                return
            payload = {"type": "call_screen_keyframe", "call_id": call.call_id}
        self._send_signal_async(call, payload)

    # ------------------------------------------------------------------
    # Pesan masuk (dipanggil dari thread jaringan)
    def _current(self, packet):
        """Panggilan aktif bila paket ini milik panggilan itu dan datang dari lawannya."""
        call = self._call
        if call is None or _clean_call_id(packet.get("call_id")) != call.call_id:
            return None
        return call if packet.get("id") == call.peer_id else None

    def _on_invite(self, packet, addr):
        peer_id = packet.get("id")
        call_id = _clean_call_id(packet.get("call_id"))
        eph = _decode_key(packet.get("eph"))
        port = _clean_port(packet.get("udp_port"))
        if not (peer_id and call_id and eph and port):
            userdata.log(f"[WARN] Call: ignored a malformed call invite from {addr[0]}")
            return
        info = self._registry.get(peer_id) or {}
        if info.get("blocked") or not media.AVAILABLE:
            return
        busy = False
        superseded = None
        with self._lock:
            current = self._call
            if current is not None:
                if current.call_id == call_id:
                    return                                    # tawaran ganda
                if current.state == "calling" and current.peer_id == peer_id:
                    # Saling menelepon bersamaan: id yang lebih besar mengalah dan menerima tawaran lawan.
                    if self._ctx.my_id < peer_id:
                        return                                # lawan yang mengalah; tawaran kita tetap jalan
                    self._call = None
                    current.stop.set()
                    if current.ring_timer:
                        current.ring_timer.cancel()
                    old_sock, current.sock = current.sock, None
                    superseded = (current, old_sock)
                else:
                    busy = True
            if not busy:
                call = _Call(call_id, peer_id, outgoing=False)
                call.peer_ip, call.peer_udp_port, call.peer_eph = addr[0], port, eph
                self._call = call
                call.ring_timer = threading.Timer(RING_TIMEOUT + 5, self._missed_timeout, args=(call_id,))
                call.ring_timer.daemon = True
                call.ring_timer.start()
        if superseded is not None:
            old_call, old_sock = superseded
            if old_sock is not None:
                try:
                    old_sock.close()
                except OSError:
                    pass
            old_call.jitter.clear()
            self._emit({"event": "ended", "call_id": old_call.call_id, "peer_id": old_call.peer_id,
                        "name": self._name(old_call.peer_id), "reason": "superseded", "message": "",
                        "warning": False, "duration": 0, "outgoing": old_call.outgoing,
                        "silent": True, "details": {}})
        if busy:
            run_async(self._send_signal, peer_id, addr[0], {"type": "call_reject", "call_id": call_id,
                                                           "reason": "busy"})
            return
        self._emit({"event": "incoming", "call_id": call_id, "peer_id": peer_id, "name": self._name(peer_id)})

    def _on_accept(self, packet, addr):
        call = self._current(packet)
        eph, port = _decode_key(packet.get("eph")), _clean_port(packet.get("udp_port"))
        if call is None or not call.outgoing or call.state != "calling" or not eph or not port:
            return
        setup_failed = False
        with self._lock:
            if self._call is not call or call.state != "calling":
                return
            try:
                call.shared_secret = media.exchange_secret(call.eph_private, eph)
                call.cipher = media.derive_cipher(call.eph_private, eph, call.call_id,
                                                  self._ctx.my_id, call.peer_id, i_am_caller=True)
            except ValueError as e:
                userdata.log(f"[WARN] Call: {e}")
                setup_failed = True
            else:
                if call.ring_timer:
                    call.ring_timer.cancel()
                call.peer_ip, call.peer_udp_port, call.peer_eph = addr[0], port, eph
                call.state = "checking"
                self._start_threads(call)
        if setup_failed:
            self._end(call.call_id, "error", "The call could not be set up securely.", warning=True,
                      notify="failed")
            return
        self._emit_state(call)

    def _on_reject(self, packet, addr):
        call = self._current(packet)
        if call is None or not call.outgoing or call.state != "calling":
            return
        name = self._name(call.peer_id)
        if packet.get("reason") == "busy":
            self._end(call.call_id, "busy", f"{name} is busy on another call.", warning=False,
                      expected_states=("calling",))
        else:
            self._end(call.call_id, "rejected", f"{name} declined the call.", warning=False,
                      expected_states=("calling",))

    def _on_end(self, packet, addr):
        call = self._current(packet)
        if call is None:
            return
        name = self._name(call.peer_id)
        reason = clean_str(packet.get("reason"), 24)
        if call.state == "ringing":
            self._end(call.call_id, "missed", f"Missed voice call from {name}.", warning=False)
        elif reason in ("network", "no_response", "insecure"):
            known = self._failure(call, name)             # sama seperti pesan di sisi yang memutuskan lebih dulu
            if known:
                self._end(call.call_id, known[0], known[1], warning=True, details=known[2])
            elif reason == "insecure":
                self._end(call.call_id, "insecure",
                          f"Call cancelled: the security check failed on {name}'s side.", warning=True)
            else:
                self._end(call.call_id, "network",
                          f"Call cancelled: the network check failed on {name}'s side.", warning=True)
        elif reason == "connection_lost":
            self._end(call.call_id, "connection_lost", f"The connection to {name} was lost.", warning=True)
        elif reason == "failed":
            self._end(call.call_id, "error", f"The call with {name} failed.", warning=True)
        else:
            self._end(call.call_id, "remote_ended", f"{name} ended the call.", warning=False)

    def _on_report(self, packet, addr):
        call = self._current(packet)
        if call is None or call.state != "checking" or call.peer_report is not None:
            return
        call.peer_report = {
            "received": int(_num(packet.get("received"), 0, media.PROBE_COUNT, 0)),
            "expected": media.PROBE_COUNT,
            "loss": _num(packet.get("loss"), 0.0, 1.0, 1.0),
            "jitter_ms": _num(packet.get("jitter_ms"), 0.0, 100000.0, 0.0),
            "tampered": int(_num(packet.get("tampered"), 0, 1000000, 0)),
        }
        call.peer_report_event.set()

    def _on_screen_start(self, packet, addr):
        call = self._current(packet)
        if call is None or call.state != "active":
            return
        stream_id = _clean_call_id(packet.get("stream_id"))
        port = _clean_port(packet.get("tcp_port"))
        codec = packet.get("codec")
        if not stream_id or not port or codec not in (media.SCREEN_KIND_H264, media.SCREEN_KIND_JPEG):
            return
        width = int(_num(packet.get("width"), 64, 7680, 1280))
        height = int(_num(packet.get("height"), 64, 4320, 720))
        fps = int(_num(packet.get("fps"), 1, 60, 24))
        has_audio = bool(packet.get("has_audio", False))
        audio_rate = 24000 if packet.get("audio_rate") == 24000 else 48000
        audio_channels = 1 if packet.get("audio_channels") == 1 else 2

        old_in = None
        with self._lock:
            if self._call is not call or call.state != "active" or not call.shared_secret:
                return
            caller_id = self._ctx.my_id if call.outgoing else call.peer_id
            callee_id = call.peer_id if call.outgoing else self._ctx.my_id
            cipher = media.derive_screen_cipher(
                call.shared_secret, call.call_id, stream_id, caller_id, callee_id,
                sender_is_caller=(not call.outgoing),
            )
            call_id, peer_id = call.call_id, call.peer_id

            def _on_video(kind, flags, w, h, payload):
                cb = self._on_screen_video
                if callable(cb):
                    cb(call_id, kind, flags, w, h, payload)

            def _on_audio(pcm, rate, ch):
                cb = self._on_screen_audio
                if callable(cb):
                    cb(call_id, pcm, rate, ch)

            def _on_in_closed(sid: str, reason: str):
                emit = False
                with self._lock:
                    cur = self._call
                    if cur is call and cur.screen_in is not None and cur.screen_in.stream_id == sid:
                        cur.screen_in = None
                        cur.screen_in_meta = None
                        emit = True
                if emit:
                    self._emit({"event": "screen_remote_stopped", "call_id": call_id,
                                "peer_id": peer_id, "reason": reason})

            stream = ScreenInStream(
                call.peer_ip, port, cipher, stream_id,
                on_video=_on_video, on_audio=_on_audio, on_closed=_on_in_closed,
            )
            old_in, call.screen_in = call.screen_in, stream
            call.screen_in_meta = {
                "stream_id": stream_id, "codec": codec, "width": width, "height": height,
                "fps": fps, "has_audio": has_audio, "audio_rate": audio_rate, "audio_channels": audio_channels,
            }
        if old_in is not None:
            old_in.stop()
        self._emit({
            "event": "screen_remote_started",
            "call_id": call.call_id,
            "peer_id": call.peer_id,
            "name": self._name(call.peer_id),
            **call.screen_in_meta,
        })

    def _on_screen_stop(self, packet, addr):
        call = self._current(packet)
        if call is None:
            return
        sid = _clean_call_id(packet.get("stream_id"))
        stream = None
        with self._lock:
            if self._call is call and call.screen_in is not None:
                if not sid or call.screen_in.stream_id == sid:
                    stream = call.screen_in
                    call.screen_in = None
                    call.screen_in_meta = None
        if stream is not None:
            stream.stop()
            self._emit({"event": "screen_remote_stopped", "call_id": call.call_id,
                        "peer_id": call.peer_id, "reason": "remote_stopped"})

    def _on_screen_keyframe(self, packet, addr):
        call = self._current(packet)
        if call is None:
            return
        with self._lock:
            out = call.screen_out
        if out is not None:
            out.request_keyframe()

    # ------------------------------------------------------------------
    # Tes jaringan dan panggilan aktif
    def _start_threads(self, call: _Call):
        def _on_probe(seq: int, send_us: int, arrival: float):
            call.stats.record(seq, send_us, arrival)
            if call.stats.received >= media.PROBE_COUNT:
                call.complete_event.set()

        def _on_tampered():
            if call.state == "checking":
                call.stats.note_tampered()
                userdata.log("[WARN] Call: a packet failed authentication during the network check")

        def _on_activity():
            self._ctx.note_peer_activity(call.peer_id)

        call.udp_native = _net_native.voice_udp_start(
            call.sock.fileno(),
            call.peer_ip or "",
            int(call.peer_udp_port or 0),
            call.cipher._native,
            call.jitter._native,
            _on_probe,
            _on_tampered,
            _on_activity,
        )
        threading.Thread(target=self._netcheck, args=(call,), daemon=True).start()

    def _send_probes(self, call: _Call):
        start = time.perf_counter()
        for i in range(media.PROBE_COUNT):
            wait = start + i * media.PROBE_INTERVAL - time.perf_counter()
            if wait > 0 and call.stop.wait(wait):
                return
            self._udp_send(call, call.cipher.seal(media.KIND_PROBE,
                                                  media.probe_payload(int(time.perf_counter() * 1e6))))

    def _netcheck(self, call: _Call):
        if not call.outgoing and call.stop.wait(CHECK_HEAD_START):
            return
        threading.Thread(target=self._send_probes, args=(call,), daemon=True).start()
        # Paket lawan datang selama ~1 detik (mulai paling lambat CHECK_HEAD_START dari sekarang), ditambah
        # waktu untuk paket yang terlambat. Selesai lebih awal bila ke-50 paket sudah diterima.
        call.complete_event.wait(CHECK_HEAD_START + media.PROBE_COUNT * media.PROBE_INTERVAL + CHECK_GRACE)
        if call.stop.is_set():
            return
        result = call.stats.result()
        ok, code, why = media.evaluate(result)
        call.own_result = (result, ok, code, why)
        report = {"type": "call_report", "call_id": call.call_id, "received": result["received"],
                  "loss": round(result["loss"], 4), "jitter_ms": result["jitter_ms"],
                  "tampered": result["tampered"], "ok": ok}
        self._send_signal(call.peer_id, call.peer_ip, report)
        call.peer_report_event.wait(REPORT_TIMEOUT)
        if call.stop.is_set():
            return
        self._decide(call)

    def _failure(self, call: _Call, name: str):
        """(alasan, pesan, rincian) kegagalan tes jaringan dari data yang SUDAH ada (hasil sendiri dan/atau
        laporan lawan), atau None kalau belum ada data yang menunjukkan kegagalan. Dipakai kedua sisi
        supaya pesan yang tampil sama walau yang memutuskan lebih dulu adalah lawan."""
        candidates = []
        if call.own_result is not None and not call.own_result[1]:
            candidates.append(("your side", call.own_result[2], call.own_result[3]))
        if call.peer_report is not None:
            ok, code, why = media.evaluate(call.peer_report)
            if not ok:
                candidates.append((f"{name}'s side", code, why))
        if not candidates:
            return None
        side, code, why = next((c for c in candidates if c[1] == "tampered"), candidates[0])
        details = {"own": call.own_result[0] if call.own_result else None, "peer": call.peer_report}
        if code == "tampered":
            return ("insecure", f"Call cancelled: the security check failed on {side} "
                                "(the audio channel could not be verified).", details)
        return ("network", f"Call cancelled: the network is not good enough for a call "
                           f"({why}, measured on {side}).", details)

    def _decide(self, call: _Call):
        name = self._name(call.peer_id)
        own_ok = call.own_result[1]
        if call.peer_report is None:
            self._end(call.call_id, "network", f"Call cancelled: {name} did not complete the network check.",
                      warning=True, notify="no_response",
                      details={"own": call.own_result[0], "peer": None})
            return
        if own_ok and media.evaluate(call.peer_report)[0]:
            with self._lock:
                if self._call is not call or call.state != "checking":
                    return
                call.state = "active"
                call.started_at = time.monotonic()
                call.last_rx = time.monotonic()
                if call.udp_native is not None:
                    _net_native.voice_udp_reset_rx_timer(call.udp_native)
            self._ctx.note_peer_activity(call.peer_id)
            threading.Thread(target=self._watchdog, args=(call,), daemon=True).start()
            self._emit_state(call)
            return
        reason, message, details = self._failure(call, name)
        self._end(call.call_id, reason, message, warning=True,
                  notify="insecure" if reason == "insecure" else "network", details=details)

    def _watchdog(self, call: _Call):
        while not call.stop.wait(1.0):
            if call.udp_native is not None:
                idle = _net_native.voice_udp_last_rx_age(call.udp_native)
            else:
                idle = time.monotonic() - call.last_rx
            if idle > CALL_DEAD_TIMEOUT:
                name = self._name(call.peer_id)
                self._end(call.call_id, "connection_lost", f"The connection to {name} was lost.",
                          warning=True, notify="connection_lost")
                return

    # ------------------------------------------------------------------
    # Mengakhiri panggilan
    def _ring_timeout(self, call_id: str):
        with self._lock:
            call = self._call
            if call is None or call.call_id != call_id or call.state != "calling":
                return
            peer_id = call.peer_id
        name = self._name(peer_id)
        self._end(call_id, "no_answer", f"{name} did not answer.", warning=False, notify="cancel",
                  expected_states=("calling",))

    def _missed_timeout(self, call_id: str):
        with self._lock:
            call = self._call
            if call is None or call.call_id != call_id or call.state != "ringing":
                return
            peer_id = call.peer_id
        self._end(call_id, "missed", f"Missed voice call from {self._name(peer_id)}.", warning=False,
                  expected_states=("ringing",))

    def _end(self, call_id: str, reason: str, message: str, warning: bool, notify=None, silent=False,
             details=None, sync=False, expected_states=None) -> bool:
        """Akhiri panggilan `call_id` (diam-diam bila sudah berakhir). `notify` = alasan yang dikirim ke
        lawan lewat call_end, atau "declined" (call_reject), atau None (tidak memberi tahu)."""
        with self._lock:
            call = self._call
            if call is None or call.call_id != call_id:
                return False
            if expected_states is not None and call.state not in expected_states:
                return False
            self._call = None
            call.stop.set()
            if call.ring_timer:
                call.ring_timer.cancel()
            duration = int(time.monotonic() - call.started_at) if call.started_at else 0
            udp_native, call.udp_native = call.udp_native, None
            sock, call.sock = call.sock, None
            screen_out, call.screen_out = call.screen_out, None
            screen_in, call.screen_in = call.screen_in, None
            call.screen_in_meta = None
            call.shared_secret = None
        if udp_native is not None:
            _net_native.voice_udp_stop(udp_native)
        if screen_out is not None:
            screen_out.stop()
        if screen_in is not None:
            screen_in.stop()
        if notify and call.peer_ip:
            if notify == "declined":
                payload = {"type": "call_reject", "call_id": call.call_id, "reason": "declined"}
            else:
                payload = {"type": "call_end", "call_id": call.call_id, "reason": notify}
            if sync:                                   # aplikasi menutup diri: kirim sekarang juga
                _send_framed_tcp(call.peer_ip, MESSAGE_PORT, {**payload, "id": self._ctx.my_id},
                                 SIGNAL_TIMEOUT, call.peer_id)
            else:
                run_async(self._send_signal, call.peer_id, call.peer_ip, payload)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        call.jitter.clear()
        self._emit({"event": "ended", "call_id": call.call_id, "peer_id": call.peer_id,
                    "name": self._name(call.peer_id), "reason": reason, "message": message,
                    "warning": warning, "duration": duration, "outgoing": call.outgoing,
                    "silent": silent, "details": details or {}})
        return True
