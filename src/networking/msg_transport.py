import json
import socket
import threading
import time

from data.handled_log import log_handled as _log_handled

from data import userdata as userdata

from .cipher import ForwardSecrecyRequiredError, NoMatchingKeyError, StaleMessageError, UnknownEpkError
from .shared import (EPK_REQ_MAGIC, EPK_RESP_MAGIC, MAX_CONNECTIONS_PER_IP, MAX_MESSAGE_SIZE,
                     MESSAGE_FRAME_DEADLINE, MESSAGE_PORT, allow_broadcast_discovery,
                     exchange_epk_tcp, get_channel, ignore_key_change, make_epk_bundle,
                     prepare_listen_socket, require_signed_discovery, run_async, verify_epk_bundle)

LISTEN_BACKLOG = 128
LISTEN_RETRY_MIN = 0.5
LISTEN_RETRY_MAX = 10.0
LISTEN_MAX_ACCEPT_ERRORS = 5
STALE_LOG_INTERVAL = 30.0
EPK_DESYNC_LOG_INTERVAL = 15.0
EPK_RECOVERY_COOLDOWN = 5.0

ROAMING_MAX_FRAME = 512 * 1024
ROAMING_MAX_PARALLEL = 4
ROAMING_FAIL_WINDOW = 60.0
ROAMING_FAILS_PER_IP = 5
ROAMING_FAILS_TOTAL = 30


def recv_exact_by(conn: socket.socket, n: int, deadline: float) -> bytes:
    chunks, remaining = [], n
    while remaining > 0:
        left = deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout("timed out while reading the frame")
        conn.settimeout(min(left, 10.0))
        chunk = conn.recv(min(remaining, 65536))
        if not chunk:
            raise ConnectionError("Connection closed before all data was received.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class MessageTransport:

    def __init__(self, ctx, peers, submit_fn, recv_pool, on_packet, allow_roaming_fn):
        self._ctx = ctx
        self._peers = peers
        self._submit = submit_fn
        self._recv_pool = recv_pool
        self._on_packet = on_packet
        self._allow_roaming = allow_roaming_fn
        self._roaming_fails = []
        self._roaming_lock = threading.Lock()
        self._roaming_slots = threading.BoundedSemaphore(ROAMING_MAX_PARALLEL)
        self._conn_counts = {}
        self._conn_lock = threading.Lock()
        self._unknown_logged = {}
        self._stale_logged = {}
        self._epk_desync_logged = {}
        self._epk_recovery_at = {}
        self._log_lock = threading.Lock()
        self._listen_error = None

    def open_listen_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            prepare_listen_socket(sock)
            from .shared import get_bound_bind_ip
            bind_ip = get_bound_bind_ip() or ""
            sock.bind((bind_ip, MESSAGE_PORT))
            sock.listen(LISTEN_BACKLOG)
        except OSError as e:
            sock.close()
            self._listen_error = e
            return None
        self._active_sock = sock
        return sock

    def rebind(self):
        self._rebind_requested = True
        sock = getattr(self, "_active_sock", None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def listen(self):
        delay = LISTEN_RETRY_MIN
        failures = 0
        while self._ctx.running:
            sock = self.open_listen_socket()
            if sock is None:
                failures += 1
                if failures == 1 or failures % 6 == 0:
                    userdata.log(f"[ERROR] Failed to bind message port {MESSAGE_PORT}: {self._listen_error}. "
                                 "The port may be in use by another process; retrying automatically.")
                if self._ctx.wait(delay):
                    return
                delay = min(delay * 2, LISTEN_RETRY_MAX)
                continue
            userdata.log(f"[INFO] Message listener (TCP) is active{' again' if failures else ''} on port {MESSAGE_PORT}.")
            failures, delay = 0, LISTEN_RETRY_MIN
            self._ctx.register_socket(sock)
            try:
                self.accept_loop(sock)
            finally:
                self._ctx.unregister_socket(sock)
                try:
                    sock.close()
                except OSError:
                    _log_handled("[MSG_TRANSPORT] listen | Listener close failed")
            if not self._ctx.running:
                return
            if getattr(self, "_rebind_requested", False):
                self._rebind_requested = False
                continue
            userdata.log("[WARN] Message listener stopped because accept() kept failing; the socket is being rebuilt.")
            if self._ctx.wait(LISTEN_RETRY_MIN):
                return

    def accept_loop(self, sock):
        errors = 0
        while self._ctx.running:
            try:
                conn, addr = sock.accept()
            except OSError as e:
                if not self._ctx.running or getattr(self, "_rebind_requested", False):
                    return
                errors += 1
                if errors >= LISTEN_MAX_ACCEPT_ERRORS:
                    userdata.log(f"[WARN] accept() failed {errors} times in a row: {type(e).__name__}: {e}")
                    return
                if self._ctx.wait(0.2):
                    return
                continue
            errors = 0
            if not self._submit(self._recv_pool, self.handle_connection, conn, addr):
                conn.close()
                return

    def _enter_connection(self, ip: str) -> bool:
        with self._conn_lock:
            count = self._conn_counts.get(ip, 0)
            if count >= MAX_CONNECTIONS_PER_IP:
                return False
            self._conn_counts[ip] = count + 1
            return True

    def _leave_connection(self, ip: str):
        with self._conn_lock:
            count = self._conn_counts.get(ip, 0) - 1
            if count > 0:
                self._conn_counts[ip] = count
            else:
                self._conn_counts.pop(ip, None)

    def _log_unknown_ip(self, ip: str):
        now = time.monotonic()
        with self._log_lock:
            last = self._unknown_logged.get(ip)
            if last is not None and now - last < 30.0:
                return
            if len(self._unknown_logged) > 256:
                self._unknown_logged = {k: t for k, t in self._unknown_logged.items() if now - t < 30.0}
            self._unknown_logged[ip] = now
        userdata.log(f"[WARN] Message connection from {ip} closed: not a known peer (it needs a key and must not be blocked).")

    def _log_stale(self, peer_id: str, error: StaleMessageError):
        now = time.monotonic()
        with self._log_lock:
            last = self._stale_logged.get(peer_id)
            if last is not None and now - last < STALE_LOG_INTERVAL:
                return
            if len(self._stale_logged) > 256:
                self._stale_logged = {k: t for k, t in self._stale_logged.items() if now - t < STALE_LOG_INTERVAL}
            self._stale_logged[peer_id] = now
        userdata.log(f"[WARN] {error}. Check the Windows clock on both PCs.")

    def _roaming_allowed(self, ip: str) -> bool:
        now = time.monotonic()
        with self._roaming_lock:
            self._roaming_fails = [f for f in self._roaming_fails if now - f[0] < ROAMING_FAIL_WINDOW]
            return (len(self._roaming_fails) < ROAMING_FAILS_TOTAL
                    and sum(1 for _t, i in self._roaming_fails if i == ip) < ROAMING_FAILS_PER_IP)

    def open_packet(self, ip: str, data: bytes):
        try:
            return get_channel().open_from_ip(ip, data)
        except NoMatchingKeyError:
            if len(data) > ROAMING_MAX_FRAME or not self._allow_roaming() or not self._roaming_allowed(ip):
                raise
        try:
            return get_channel().open_from_any(data)
        except NoMatchingKeyError:
            with self._roaming_lock:
                self._roaming_fails.append((time.monotonic(), ip))
            raise

    def _log_epk_desync(self, ip: str, error):
        now = time.monotonic()
        with self._log_lock:
            last = self._epk_desync_logged.get(ip)
            if last is not None and now - last < EPK_DESYNC_LOG_INTERVAL:
                return
            if len(self._epk_desync_logged) > 256:
                self._epk_desync_logged = {
                    k: t for k, t in self._epk_desync_logged.items() if now - t < EPK_DESYNC_LOG_INTERVAL
                }
            self._epk_desync_logged[ip] = now
        userdata.log(f"[INFO] EPK desync from {ip}: {error}; sending fresh EPK for recovery.")

    def _trigger_epk_sync(self, ip: str):
        if not self._ctx.running:
            return
        now = time.monotonic()
        with self._log_lock:
            last = self._epk_recovery_at.get(ip)
            if last is not None and now - last < EPK_RECOVERY_COOLDOWN:
                return
            if len(self._epk_recovery_at) > 256:
                self._epk_recovery_at = {
                    k: t for k, t in self._epk_recovery_at.items() if now - t < EPK_RECOVERY_COOLDOWN
                }
            self._epk_recovery_at[ip] = now
        run_async(exchange_epk_tcp, ip, None, 2.5)

    def _send_epk_response(self, conn: socket.socket):
        try:
            ch = get_channel()
            epk_b64 = ch.ephemeral.current_public_b64()
            if not epk_b64:
                return
            body = EPK_RESP_MAGIC + make_epk_bundle(ch._my_id, epk_b64)
            conn.sendall(len(body).to_bytes(4, "big") + body)
        except Exception:
            _log_handled("[MSG_TRANSPORT] _send_epk_response | Key response failed", throttle=True)

    def handle_connection(self, conn: socket.socket, addr):
        ip = addr[0]
        if not self._enter_connection(ip):
            conn.close()
            return
        slot = False
        try:
            deadline = time.monotonic() + MESSAGE_FRAME_DEADLINE
            conn.settimeout(10.0)
            first = conn.recv(4)
            if not first:
                return
            if len(first) < 4:
                first += recv_exact_by(conn, 4 - len(first), deadline)
            length = int.from_bytes(first, "big")
            unknown_ip = not self._peers.keyed_peers_by_ip(ip)
            if unknown_ip:
                if self._allow_roaming() and self._roaming_allowed(ip):
                    slot = self._roaming_slots.acquire(blocking=False)
                if not slot:
                    if length <= 0 or length > 16384:
                        self._log_unknown_ip(ip)
                        return
            if length <= 0 or length > (ROAMING_MAX_FRAME if unknown_ip else MAX_MESSAGE_SIZE):
                userdata.log(f"[WARN] Message from {ip} declares an unreasonable length ({length} bytes), rejected.")
                return
            data = recv_exact_by(conn, length, deadline)
            if data[:4] == EPK_REQ_MAGIC:
                bundle = verify_epk_bundle(data[4:])
                if bundle is None:
                    userdata.log(f"[WARN] Invalid EPK bundle from {ip}, rejected.")
                    return
                bid = bundle.get("id")
                get_peer = getattr(self._peers, "get", None)
                is_expected = getattr(self._peers, "is_expected_peer", None)
                known_or_invited = bool(
                    (get_peer and get_peer(bid) is not None)
                    or (is_expected and is_expected(bid))
                )
                if unknown_ip and not known_or_invited and not allow_broadcast_discovery():
                    self._log_unknown_ip(ip)
                    return
                if self._peers.apply_epk_bundle(
                    bundle, ip,
                    require_signed=require_signed_discovery(),
                    allow_roaming=self._allow_roaming(),
                    ignore_key_change=ignore_key_change(),
                ):
                    self._send_epk_response(conn)
                return
            if unknown_ip and not slot:
                self._log_unknown_ip(ip)
                return
            try:
                authed_id, data = self.open_packet(ip, data)
            except UnknownEpkError as e:
                self._log_epk_desync(ip, e)
                self._send_epk_response(conn)
                if getattr(e, "sender_unknown", False):
                    self._trigger_epk_sync(ip)
                return
            except ForwardSecrecyRequiredError as e:
                userdata.log(f"[WARN] Forward Secrecy policy blocked packet from {ip}: {e}")
                return
            except StaleMessageError as e:
                self._log_stale(e.peer_id, e)
                return
            except Exception as e:
                userdata.log(f"[WARN] Packet from {ip} dropped: {e}")
                return
            packet = json.loads(data.decode("utf-8"))
            self._on_packet(packet, addr, authed_id)
        except (ConnectionError, socket.timeout, OSError) as e:
            userdata.log(f"[WARN] Message connection from {ip} had a problem: {e}")
        except json.JSONDecodeError:
            userdata.log(f"[WARN] Message from {ip} is not valid JSON, ignored.")
        except Exception as e:
            userdata.log_exception(f"Unexpected error while handling a message from {ip}", e, "ERROR")
        finally:
            if slot:
                self._roaming_slots.release()
            self._leave_connection(ip)
            conn.close()
