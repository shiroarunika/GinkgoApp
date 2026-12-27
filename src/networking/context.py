import socket
import threading
import time

from data.handled_log import log_handled as _log_handled
from data import userdata as userdata

CALLBACK_NAMES = (
    "on_peer_found", "on_peer_left", "on_peer_status_changed",
    "on_message", "on_message_status", "on_typing",
    "on_group_invite", "on_group_message", "on_group_leave",
    "on_group_kick", "on_group_invite_request", "on_group_poll", "on_reaction",
    "on_group_delivery",
    "on_group_presence", "on_group_members",
    "on_network_lost",
    "on_file_received", "on_file_offer", "on_pp_received", "on_group_file",
    "on_file_progress",
    "on_file_request",
    "on_security_event",
    "on_call_event",
    "on_incognito_event",
)


SECURITY_EVENT_COOLDOWN = 30.0


class Callbacks:
    __slots__ = CALLBACK_NAMES

    def __init__(self, **initial):
        unknown = set(initial) - set(CALLBACK_NAMES)
        if unknown:
            raise TypeError(f"Unknown callback: {', '.join(sorted(unknown))}")
        for name in CALLBACK_NAMES:
            setattr(self, name, initial.get(name))


class NodeContext:

    def __init__(self, username, my_id, local_ip, broadcast_addr, callbacks):
        self.username = username
        self.my_id = my_id
        self.local_ip = local_ip
        self.broadcast_addr = broadcast_addr
        self.callbacks = callbacks
        self.group_lookup = None
        self.group_snapshot = None
        self.file_history_lookup = None
        self.incognito_lookup = None
        self.on_peer_activity = None
        self.sockets = []
        self.threads = []
        self._res_lock = threading.Lock()
        self._security_last = {}
        self._security_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stop_event.set()

    @property
    def running(self) -> bool:
        return not self._stop_event.is_set()

    def begin(self):
        self._stop_event.clear()

    def wait(self, seconds: float) -> bool:
        return self._stop_event.wait(seconds)

    def update_network(self, local_ip: str, broadcast_addr: str) -> bool:
        if local_ip == self.local_ip and broadcast_addr == self.broadcast_addr:
            return False
        self.local_ip = local_ip
        self.broadcast_addr = broadcast_addr
        return True

    def note_peer_activity(self, peer_id: str, *, mark_online: bool = True):
        fn = self.on_peer_activity
        if fn is not None and peer_id and peer_id != self.my_id:
            try:
                fn(peer_id, mark_online=mark_online)
            except Exception as e:
                userdata.log_ignored("note_peer_activity", e)

    def emit_security(self, kind: str, peer_id: str, username: str = ""):
        now = time.monotonic()
        key = (kind, peer_id)
        with self._security_lock:
            last = self._security_last.get(key)
            if last is not None and now - last < SECURITY_EVENT_COOLDOWN:
                return
            self._security_last[key] = now
            if len(self._security_last) > 256:
                self._security_last = {k: t for k, t in self._security_last.items()
                                       if now - t < SECURITY_EVENT_COOLDOWN}
        callback = self.callbacks.on_security_event
        if callback:
            try:
                callback(kind, peer_id, username)
            except Exception as e:
                userdata.log_exception("Callback on_security_event error", e, "ERROR")

    def register_socket(self, sock):
        with self._res_lock:
            self.sockets.append(sock)

    def unregister_socket(self, sock):
        with self._res_lock:
            try:
                self.sockets.remove(sock)
            except ValueError:
                _log_handled("[CONTEXT] unregister_socket | Socket already unregistered", "DEBUG")

    def spawn(self, target, *args):
        thread = threading.Thread(target=target, args=args, daemon=True)
        thread.start()
        with self._res_lock:
            self.threads = [t for t in self.threads if t.is_alive()]
            self.threads.append(thread)
        return thread

    def shutdown(self):
        self._stop_event.set()
        with self._res_lock:
            socks = list(self.sockets)
            self.sockets.clear()
            self.threads.clear()
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                _log_handled("[CONTEXT] shutdown | Socket shutdown failed")
            try:
                sock.close()
            except OSError:
                _log_handled("[CONTEXT] shutdown | Socket close failed")
