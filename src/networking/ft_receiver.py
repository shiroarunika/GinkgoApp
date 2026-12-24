"""Penerima data file & folder terenkripsi lewat TCP (FILE_PORT)."""
import json
import os
import shutil
import socket
import threading
import uuid

from data import userdata as userdata

from .cipher import FS_FILE_PREFIX_LEN, FS_MAGIC, PREFIX_LEN, SecureChannelError, UnknownEpkError
from .folder import safe_relpath
from .ft_helpers import (LISTEN_MAX_ACCEPT_ERRORS, LISTEN_RETRY_MAX, LISTEN_RETRY_MIN,
                         MAX_CONCURRENT_RECEIVES, MAX_DATA_FRAME, MAX_HEADER_FRAME,
                         claim_unique_path, recv_frame, remove_stale_profile_files)
from .sanitize import MAX_ID_LEN, clean_str, looks_like_image, looks_like_voicenote, safe_filename
from .shared import (EPK_RESP_MAGIC, FILE_PORT, _recv_exact, exchange_epk_tcp, get_channel,
                     make_epk_bundle, prepare_listen_socket, run_async)

from . import _net_native


def _stream_recv_native(conn: socket.socket, tmp_path: str, opener, expected_size: int,
                        progress_cb=None, size_err_msg: str = "data exceeds the size promised in the header") -> int:
    getter = getattr(opener, "native_stream_params", None)
    if getter is not None:
        skey, aad_prefix, seq = getter()
        status, received, new_seq, err = _net_native.stream_recv_file(
            conn.fileno(), tmp_path, skey, aad_prefix, seq, expected_size,
            MAX_DATA_FRAME, progress_cb, 60000,
        )
        opener.advance_seq(new_seq)
        if status == _net_native.STREAM_AUTH_ERROR:
            raise SecureChannelError(err or "file frame failed authentication")
        if status == _net_native.STREAM_SIZE_ERROR:
            raise ValueError(err or size_err_msg)
        if status != _net_native.STREAM_OK:
            raise OSError(err or "native stream recv failed")
        return received
    # Custom/mock opener (e.g. unit-test FakeOpener without native_stream_params)
    received = 0
    with open(tmp_path, "wb") as f:
        while received < expected_size:
            chunk = opener.open(recv_frame(conn, MAX_DATA_FRAME))
            if received + len(chunk) > expected_size:
                raise ValueError(size_err_msg)
            f.write(chunk)
            received += len(chunk)
            if progress_cb:
                progress_cb(received)
    return received

EPK_DESYNC_LOG_INTERVAL = 15.0
EPK_RECOVERY_COOLDOWN = 5.0


_DANGEROUS_FOLDER_FILES = frozenset({"desktop.ini", "thumbs.db"})
_DANGEROUS_FOLDER_EXTS = frozenset({
    ".url", ".scf", ".library-ms", ".search-ms", ".settingcontent-ms",
})


class FileReceiver:
    """Listener TCP FILE_PORT dan pembaca stream file/folder terenkripsi."""

    def __init__(self, ctx, peers, offers, emit_progress_fn):
        self._ctx = ctx
        self._peers = peers
        self._offers = offers
        self._emit_progress = emit_progress_fn
        self._listen_error = None
        self._recv_sem = threading.BoundedSemaphore(MAX_CONCURRENT_RECEIVES)
        self._epk_desync_logged = {}
        self._epk_recovery_at = {}
        self._epk_lock = threading.Lock()

    def open_listen_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            prepare_listen_socket(sock)
            sock.bind(("", FILE_PORT))
            sock.listen(100)
        except OSError as e:
            sock.close()
            self._listen_error = e
            return None
        return sock

    def listen(self):
        delay, failures = LISTEN_RETRY_MIN, 0
        while self._ctx.running:
            sock = self.open_listen_socket()
            if sock is None:
                failures += 1
                if failures == 1 or failures % 6 == 0:
                    userdata.log(f"[ERROR] Failed to bind file port {FILE_PORT}: {self._listen_error}. "
                                 "The port may be in use by another process; retrying automatically.")
                if self._ctx.wait(delay):
                    return
                delay = min(delay * 2, LISTEN_RETRY_MAX)
                continue
            if failures:
                userdata.log(f"[INFO] File listener (TCP) is active again on port {FILE_PORT}.")
            failures, delay = 0, LISTEN_RETRY_MIN
            self._ctx.register_socket(sock)
            try:
                self.accept_loop(sock)
            finally:
                self._ctx.unregister_socket(sock)
                try:
                    sock.close()
                except OSError:
                    pass
            if not self._ctx.running:
                return
            userdata.log("[WARN] File listener stopped because accept() kept failing; the socket is being rebuilt.")
            if self._ctx.wait(LISTEN_RETRY_MIN):
                return

    def accept_loop(self, sock):
        errors = 0
        while self._ctx.running:
            try:
                conn, addr = sock.accept()
            except OSError as e:
                if not self._ctx.running:
                    return
                errors += 1
                if errors >= LISTEN_MAX_ACCEPT_ERRORS:
                    userdata.log(f"[WARN] accept() for file data failed {errors} times in a row: {type(e).__name__}: {e}")
                    return
                if self._ctx.wait(0.2):
                    return
                continue
            errors = 0
            run_async(self.receive_file, conn, addr)

    def receive_file(self, conn: socket.socket, addr):
        if not self._offers.has_pending_from(addr[0]):
            userdata.log(f"[WARN] File data connection from {addr[0]} has no approved offer, closed.")
            conn.close()
            return
        if not self._recv_sem.acquire(blocking=False):
            userdata.log(f"[WARN] Too many simultaneous file receptions, connection from {addr[0]} closed.")
            conn.close()
            return
        try:
            self.receive_file_locked(conn, addr)
        finally:
            self._recv_sem.release()

    def _decrypt_header(self, conn: socket.socket, ip: str):
        prefix = _recv_exact(conn, PREFIX_LEN)
        if prefix[:4] == FS_MAGIC:
            prefix += _recv_exact(conn, FS_FILE_PREFIX_LEN - PREFIX_LEN)
        header_ct = recv_frame(conn, MAX_HEADER_FRAME)
        try:
            candidates = get_channel().file_openers_for_ip(ip, prefix)
        except UnknownEpkError as e:
            now = time.monotonic()
            should_log = False
            should_sync = False
            with self._epk_lock:
                last_log = self._epk_desync_logged.get(ip)
                if last_log is None or now - last_log >= EPK_DESYNC_LOG_INTERVAL:
                    if len(self._epk_desync_logged) > 256:
                        self._epk_desync_logged = {
                            k: t for k, t in self._epk_desync_logged.items() if now - t < EPK_DESYNC_LOG_INTERVAL
                        }
                    self._epk_desync_logged[ip] = now
                    should_log = True
                if getattr(e, "sender_unknown", False) and self._ctx.running:
                    last_sync = self._epk_recovery_at.get(ip)
                    if last_sync is None or now - last_sync >= EPK_RECOVERY_COOLDOWN:
                        if len(self._epk_recovery_at) > 256:
                            self._epk_recovery_at = {
                                k: t for k, t in self._epk_recovery_at.items() if now - t < EPK_RECOVERY_COOLDOWN
                            }
                        self._epk_recovery_at[ip] = now
                        should_sync = True
            if should_log:
                userdata.log(f"[INFO] File EPK desync from {ip}: {e}; sending fresh EPK.")
            try:
                ch = get_channel()
                epk_b64 = ch.ephemeral.current_public_b64()
                if epk_b64:
                    body = EPK_RESP_MAGIC + make_epk_bundle(ch._my_id, epk_b64)
                    conn.sendall(len(body).to_bytes(4, "big") + body)
            except Exception:
                pass
            if should_sync:
                run_async(exchange_epk_tcp, ip, None, 2.5)
            return None, None, None
        except Exception as e:
            userdata.log(f"[WARN] File data connection from {ip} rejected: {e}")
            return None, None, None
        for cand_id, cand_opener in candidates:
            try:
                header_data = cand_opener.open(header_ct)
                return cand_opener, cand_id, json.loads(header_data.decode("utf-8"))
            except Exception:
                continue
        userdata.log(f"[WARN] File header from {ip} could not be decrypted, connection rejected.")
        return None, None, None

    def receive_file_locked(self, conn: socket.socket, addr):
        save_path = None
        complete = False
        base_event = None
        result_to = None
        ok, reason = False, "error"
        try:
            conn.settimeout(15.0)
            opener, authed_id, header = self._decrypt_header(conn, addr[0])
            if opener is None:
                return

            filename = header["name"]
            sender_id = clean_str(header["id"], MAX_ID_LEN)
            filesize = int(header["size"])
            if filesize < 0:
                raise ValueError("negative file size")
            is_pp = bool(header.get("is_pp", False))
            transfer_id = clean_str(str(header.get("transfer_id") or ""), MAX_ID_LEN)
            pp_ver = clean_str(header.get("pp_ver", ""), 40) if is_pp else ""

            entry = self._offers.pop_matching_transfer(
                transfer_id, addr[0], filesize, is_pp, sender_id, authed_id,
                bool(header.get("folder", False)), bool(header.get("is_voicenote", False)))
            if entry is None:
                return
            result_to = (sender_id, transfer_id)
            is_group = entry["is_group"]
            group_id = entry["group_id"]
            save_path = entry["path"]
            if entry.get("is_folder"):
                ok = bool(self.receive_folder(conn, opener, entry, transfer_id, addr))
                reason = "" if ok else "incomplete"
                return

            tmp_path = f"{save_path}.{uuid.uuid4().hex[:8]}.part"
            os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
            if not is_pp:
                base_event = dict(
                    transfer_id=transfer_id, direction="receive", name=entry.get("name") or safe_filename(filename),
                    peer_id=sender_id, is_group=is_group, group_id=group_id,
                    path=save_path, total=filesize,
                )
                self._emit_progress(state="transferring", done=0,
                                    image_preview=entry.get("image_preview", ""),
                                    reply_to=entry.get("reply_to"), **base_event)

            conn.settimeout(60.0)
            received = 0
            try:
                cb = (
                    (lambda done: self._emit_progress(state="transferring", done=done, **base_event))
                    if base_event else None
                )
                received = _stream_recv_native(conn, tmp_path, opener, filesize, cb)
                complete = received >= filesize
            finally:
                if not complete:
                    try:
                        os.remove(tmp_path)
                    except OSError as _exc:
                        userdata.log_ignored("_receive_file_locked", _exc)

            final_path = save_path
            claimed = False
            if (entry["auto"] or entry.get("claim_unique")) and not is_pp:
                final_path = claim_unique_path(save_path)
                claimed = True
            if entry.get("is_voicenote") and not looks_like_voicenote(tmp_path):
                self._cleanup_rejected_files(tmp_path, final_path if claimed else None)
                userdata.log(f"[WARN] Voice message from {addr[0]} is not a valid 16 kHz mono WAV, discarded.")
                reason = "invalid_voicenote"
                if base_event:
                    self._emit_progress(state="failed", done=received, **base_event)
                    base_event = None
                return
            if is_pp and not looks_like_image(tmp_path):
                self._cleanup_rejected_files(tmp_path, None)
                userdata.log(f"[WARN] Profile photo from {addr[0]} is not a JPEG/PNG/WEBP image, discarded.")
                reason = "invalid_image"
                return
            try:
                userdata.replace_file(tmp_path, final_path)
            except OSError:
                self._cleanup_rejected_files(tmp_path, final_path if claimed else None)
                raise
            save_path = final_path
            ok, reason = True, ""
            if base_event:
                base_event["path"] = save_path
                self._emit_progress(state="done", done=filesize, **base_event)
                base_event = None

            self._notify_received(sender_id, save_path, is_pp, pp_ver, is_group, group_id)
        except Exception as e:
            userdata.log(f"[WARN] Failed to receive a file from {addr[0]}: {type(e).__name__}: {e}")
            if base_event:
                self._emit_progress(state="failed", done=0, **base_event)
        finally:
            conn.close()
            if result_to is not None:
                self._offers.send_result(result_to[0], addr[0], result_to[1], ok, reason)

    @staticmethod
    def _cleanup_rejected_files(tmp_path: str, claimed_path):
        for p in (tmp_path, claimed_path):
            if p:
                try:
                    os.remove(p)
                except OSError as _exc:
                    userdata.log_ignored("_receive_file_locked", _exc)

    def _notify_received(self, sender_id: str, save_path: str, is_pp: bool,
                         pp_ver: str, is_group: bool, group_id: str):
        callbacks = self._ctx.callbacks
        if is_pp:
            remove_stale_profile_files(sender_id, save_path)
            if pp_ver:
                self._peers.set_field(sender_id, "pp_ver_have", pp_ver)
                self._peers.save()
            if callbacks.on_pp_received:
                callbacks.on_pp_received(sender_id, save_path)
        elif is_group:
            if callbacks.on_group_file:
                callbacks.on_group_file(sender_id, group_id, save_path)
        else:
            if callbacks.on_file_received:
                callbacks.on_file_received(sender_id, save_path)

    def receive_folder(self, conn: socket.socket, opener, entry: dict, transfer_id: str, addr):
        """Terima isi folder file demi file di bawah `entry['path']`."""
        root = entry["path"]
        total, max_files = entry["size"], entry["count"]
        sender_id, is_group, group_id = entry["sender_id"], entry["is_group"], entry["group_id"]
        base_event = dict(
            transfer_id=transfer_id, direction="receive", name=entry.get("name") or os.path.basename(root),
            peer_id=sender_id, is_group=is_group, group_id=group_id, path=root, is_folder=True,
        )
        got_bytes = got_files = 0
        complete = False
        tmp_path = None
        conn.settimeout(60.0)
        self._emit_progress(state="transferring", done=0, total=total, **base_event)
        try:
            while True:
                rec = json.loads(opener.open(recv_frame(conn, MAX_HEADER_FRAME)).decode("utf-8"))
                if not isinstance(rec, dict):
                    raise ValueError("catatan file bukan objek")
                if rec.get("end"):
                    complete = True
                    break
                got_files += 1
                if got_files > max_files:
                    raise ValueError("file count exceeds what was promised")
                size = int(rec["size"])
                if size < 0 or got_bytes + size > total:
                    raise ValueError("file size exceeds the promised total")
                dest = safe_relpath(root, rec["rel"])
                base_lower = os.path.basename(dest).lower()
                ext_lower = os.path.splitext(base_lower)[1]
                if base_lower in _DANGEROUS_FOLDER_FILES or ext_lower in _DANGEROUS_FOLDER_EXTS:
                    userdata.log(f"[SECURITY] Skipped dangerous Windows shell-trigger file {rec['rel']!r} "
                                 f"inside folder transfer from {addr[0]}.")
                    received = 0
                    while received < size:
                        chunk = opener.open(recv_frame(conn, MAX_DATA_FRAME))
                        if received + len(chunk) > size:
                            raise ValueError("data exceeds the file size in its record")
                        received += len(chunk)
                    got_bytes += size
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                tmp_path = f"{dest}.{uuid.uuid4().hex[:8]}.part"
                base_got = got_bytes
                cb = lambda done, b=base_got: self._emit_progress(
                    state="transferring", done=b + done, total=total, **base_event)
                _stream_recv_native(
                    conn, tmp_path, opener, size, cb,
                    size_err_msg="data exceeds the file size in its record",
                )
                final = claim_unique_path(dest)
                try:
                    userdata.replace_file(tmp_path, final)
                except OSError:
                    try:
                        os.remove(final)
                    except OSError as _exc:
                        userdata.log_ignored("_receive_folder", _exc)
                    raise
                tmp_path = None
                got_bytes += size
        except Exception as e:
            userdata.log(f"[WARN] Receiving a folder from {addr[0]} failed ({got_files} files, {got_bytes} bytes): "
                         f"{type(e).__name__}: {e}")
            complete = False
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError as _exc:
                    userdata.log_ignored("_receive_folder", _exc)
        if not complete:
            try:
                shutil.rmtree(root, ignore_errors=True)
            except OSError as _exc:
                userdata.log_ignored("_receive_folder", _exc)
            self._emit_progress(state="failed", done=got_bytes, total=total, **base_event)
            return False
        self._emit_progress(state="done", done=got_bytes, total=got_bytes, **base_event)
        callbacks = self._ctx.callbacks
        if is_group:
            if callbacks.on_group_file:
                callbacks.on_group_file(sender_id, group_id, root)
        elif callbacks.on_file_received:
            callbacks.on_file_received(sender_id, root)
        return True
