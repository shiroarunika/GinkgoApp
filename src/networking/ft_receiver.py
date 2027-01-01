import json
import os
import shutil
import socket
import threading
import time
import uuid

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from data import userdata as userdata

from .cipher import FS_FILE_PREFIX_LEN, FS_MAGIC, PREFIX_LEN, SecureChannelError, UnknownEpkError
from .folder import safe_relpath
from .ft_helpers import (BRIEF_RECEIVER_GRACE, LISTEN_MAX_ACCEPT_ERRORS, LISTEN_RETRY_MAX,
                         LISTEN_RETRY_MIN, MAX_CONCURRENT_RECEIVES, MAX_DATA_FRAME,
                         MAX_HEADER_FRAME, PROGRESS_INTERVAL, auto_resume_brief_enabled,
                         claim_unique_path, recv_frame, remove_stale_profile_files)
from .ft_resume import part_path_for
from core import vault_media as vault_media
from .sanitize import (MAX_ID_LEN, clean_str, looks_like_image, looks_like_image_bytes,
                       looks_like_voicenote, parse_voicenote_bytes, safe_filename)
from .shared import (EPK_RESP_MAGIC, FILE_PORT, _recv_exact, exchange_epk_tcp, get_channel,
                     make_epk_bundle, prepare_listen_socket, run_async)

from . import _net_native


def _stream_recv_bytes(conn: socket.socket, opener, expected_size: int,
                       progress_cb=None, size_err_msg: str = "data exceeds the size promised in the header") -> bytes:
    buf = bytearray()
    received = 0
    last_cb = 0.0
    while received < expected_size:
        chunk = opener.open(recv_frame(conn, MAX_DATA_FRAME))
        if received + len(chunk) > expected_size:
            raise ValueError(size_err_msg)
        buf.extend(chunk)
        received += len(chunk)
        if progress_cb:
            now = time.monotonic()
            if received >= expected_size or (now - last_cb) >= PROGRESS_INTERVAL:
                last_cb = now
                progress_cb(received)
    return bytes(buf)


def _stream_recv_native(conn: socket.socket, tmp_path: str, opener, expected_size: int,
                        progress_cb=None, size_err_msg: str = "data exceeds the size promised in the header",
                        offset: int = 0) -> int:
    offset = int(offset or 0)
    if offset < 0 or offset > expected_size:
        raise ValueError("invalid resume offset")
    if offset == expected_size:
        if offset == 0:
            with open(tmp_path, "wb"):
                pass
        if progress_cb:
            progress_cb(expected_size)
        return expected_size

    getter = getattr(opener, "native_stream_params", None)
    native_supports_offset = bool(getattr(_net_native, "STREAM_SUPPORTS_OFFSET", 0))
    if getter is not None and (offset == 0 or native_supports_offset):
        skey, aad_prefix, seq = getter()
        if offset > 0:
            status, received, new_seq, err = _net_native.stream_recv_file(
                conn.fileno(), tmp_path, skey, aad_prefix, seq, expected_size,
                MAX_DATA_FRAME, progress_cb, 60000, offset,
            )
        else:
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
    received = offset
    mode = "r+b" if (offset > 0 and os.path.exists(tmp_path)) else "wb"
    last_cb = 0.0
    with open(tmp_path, mode) as f:
        if offset > 0:
            f.seek(offset)
            f.truncate(offset)
        while received < expected_size:
            chunk = opener.open(recv_frame(conn, MAX_DATA_FRAME))
            if received + len(chunk) > expected_size:
                raise ValueError(size_err_msg)
            f.write(chunk)
            received += len(chunk)
            if progress_cb:
                now = time.monotonic()
                if received >= expected_size or (now - last_cb) >= PROGRESS_INTERVAL:
                    last_cb = now
                    progress_cb(received)
    return received

EPK_DESYNC_LOG_INTERVAL = 15.0
EPK_RECOVERY_COOLDOWN = 5.0


_DANGEROUS_FOLDER_FILES = frozenset({"desktop.ini", "thumbs.db"})
_DANGEROUS_FOLDER_EXTS = frozenset({
    ".url", ".scf", ".library-ms", ".search-ms", ".settingcontent-ms",
})


class FileReceiver:

    def __init__(self, ctx, peers, offers, emit_progress_fn, resume_store=None):
        self._ctx = ctx
        self._peers = peers
        self._offers = offers
        self._emit_progress = emit_progress_fn
        self._resume_store = resume_store
        self._listen_error = None
        self._recv_sem = threading.BoundedSemaphore(MAX_CONCURRENT_RECEIVES)
        self._epk_desync_logged = {}
        self._epk_recovery_at = {}
        self._epk_lock = threading.Lock()

    def open_listen_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            prepare_listen_socket(sock)
            from .shared import get_bound_bind_ip
            bind_ip = get_bound_bind_ip() or ""
            sock.bind((bind_ip, FILE_PORT))
            sock.listen(100)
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
                    _log_handled("[FT_RECEIVER] listen | Listener close failed")
            if not self._ctx.running:
                return
            if getattr(self, "_rebind_requested", False):
                self._rebind_requested = False
                continue
            userdata.log("[WARN] File listener stopped because accept() kept failing; the socket is being rebuilt.")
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
                _log_handled("[FT_RECEIVER] _decrypt_header | Key response failed", throttle=True)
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

    def _wait_brief_resume(self, transfer_id: str, base_event: dict, done_bytes: int) -> bool:
        if not auto_resume_brief_enabled() or not self._ctx.running:
            return False
        if base_event:
            self._emit_progress(state="reconnecting", done=done_bytes, **base_event)
        ev = self._offers.register_brief_recv_waiter(transfer_id)
        deadline = time.monotonic() + BRIEF_RECEIVER_GRACE
        try:
            while self._ctx.running:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                if ev.wait(min(0.5, rem)):
                    return True
            return ev.is_set()
        finally:
            self._offers.drop_brief_recv_waiter(transfer_id, ev)

    def receive_file_locked(self, conn: socket.socket, addr):
        save_path = None
        complete = False
        base_event = None
        result_to = None
        active_tid = None
        active_sender = ""
        ok, reason = False, "error"
        interrupted = False
        interrupted_done = 0
        ctrl_stop = None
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
            active_tid = transfer_id
            active_sender = sender_id
            self._offers.mark_receive_active(active_tid)
            if hasattr(self._offers, "register_socket"):
                self._offers.register_socket(active_tid, active_sender, conn)
            is_group = entry["is_group"]
            group_id = entry["group_id"]
            incognito_id = entry.get("incognito_id", "")
            save_path = entry["path"]
            if entry.get("is_folder"):
                folder_base = dict(
                    transfer_id=transfer_id, direction="receive",
                    name=entry.get("name") or os.path.basename(save_path),
                    peer_id=sender_id, is_group=is_group, group_id=group_id,
                    incognito_id=incognito_id,
                    path=save_path, is_folder=True, total=entry["size"],
                )
                status, detail_done = self.receive_folder(conn, opener, entry, transfer_id, addr)
                if status == "done":
                    ok, reason = True, ""
                elif status == "paused":
                    base_event = folder_base
                    ctrl = self._offers.get_control_action(transfer_id, sender_id) if hasattr(self._offers, "get_control_action") else None
                    ctrl_stop = ("pause", (ctrl or {}).get("by", "me"), int(detail_done or 0))
                    reason = "paused"
                elif status == "cancelled":
                    base_event = folder_base
                    ctrl = self._offers.get_control_action(transfer_id, sender_id) if hasattr(self._offers, "get_control_action") else None
                    ctrl_stop = ("cancel", (ctrl or {}).get("by", "me"), 0)
                    reason = "cancelled"
                elif status == "interrupted":
                    base_event = folder_base
                    interrupted = True
                    interrupted_done = int(detail_done or 0)
                    reason = "interrupted"
                else:
                    ok, reason = False, "incomplete"
                return

            req_offset = int(header.get("offset") or 0)
            if req_offset < 0 or req_offset > filesize:
                raise ValueError("invalid resume offset in file header")

            in_memory_media = bool((is_pp or entry.get("is_voicenote")) and req_offset == 0)
            tmp_path = (f"{save_path}.{uuid.uuid4().hex[:8]}.part"
                        if is_pp else part_path_for(save_path, transfer_id))
            os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
            if req_offset > 0:
                if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < req_offset:
                    raise ValueError("partial file missing for requested resume offset")

            if not is_pp:
                base_event = dict(
                    transfer_id=transfer_id, direction="receive",
                    name=entry.get("name") or safe_filename(filename),
                    peer_id=sender_id, is_group=is_group, group_id=group_id,
                    incognito_id=incognito_id,
                    path=save_path, total=filesize,
                    is_voicenote=bool(entry.get("is_voicenote")),
                )
                if self._resume_store is not None and not in_memory_media:
                    self._resume_store.save_receive(
                        transfer_id, sender_id,
                        ip=addr[0], save_path=save_path, tmp_path=tmp_path,
                        size=filesize, name=base_event["name"],
                        is_folder=False, count=0,
                        is_voicenote=bool(entry.get("is_voicenote")),
                        is_group=is_group, group_id=group_id,
                        incognito_id=incognito_id,
                        auto=bool(entry.get("auto")),
                        claim_unique=bool(entry.get("claim_unique")),
                        received=req_offset,
                    )
                self._emit_progress(state="transferring", done=req_offset,
                                    image_preview=entry.get("image_preview", ""),
                                    reply_to=entry.get("reply_to"), **base_event)

            conn.settimeout(60.0)
            received = req_offset
            keep_partial = False
            mem_bytes = None
            try:
                cb = (
                    (lambda done: self._emit_progress(state="transferring", done=done, **base_event))
                    if base_event else None
                )
                if in_memory_media:
                    mem_bytes = _stream_recv_bytes(conn, opener, filesize, cb)
                    received = len(mem_bytes)
                else:
                    received = _stream_recv_native(conn, tmp_path, opener, filesize, cb, offset=req_offset)
                complete = received >= filesize
            except (OSError, EOFError) as io_exc:
                ctrl = (self._offers.get_control_action(transfer_id, sender_id)
                        if hasattr(self._offers, "get_control_action") else None)
                if ctrl and ctrl.get("action") == "cancel":
                    keep_partial = False
                    if self._resume_store is not None and not is_pp:
                        self._resume_store.remove("receive", transfer_id, sender_id, cleanup_files=True)
                    ctrl_stop = ("cancel", ctrl.get("by", "me"), 0)
                    reason = "cancelled"
                    return
                if not is_pp and not in_memory_media and self._resume_store is not None:
                    keep_partial = True
                    actual_done = 0
                    if os.path.isfile(tmp_path):
                        try:
                            actual_done = min(filesize, os.path.getsize(tmp_path))
                        except OSError:
                            actual_done = received
                    if ctrl and ctrl.get("action") == "pause":
                        self._resume_store.save_receive(
                            transfer_id, sender_id,
                            ip=addr[0], tmp_path=tmp_path, received=actual_done,
                            paused=True, paused_by=ctrl.get("by", "me"),
                        )
                        ctrl_stop = ("pause", ctrl.get("by", "me"), actual_done)
                        reason = "paused"
                        return
                    self._resume_store.save_receive(
                        transfer_id, sender_id,
                        ip=addr[0], tmp_path=tmp_path, received=actual_done,
                        paused=False, paused_by="",
                    )
                    userdata.log(f"[WARN] File receive from {addr[0]} interrupted at {actual_done}/{filesize} bytes: "
                                 f"{type(io_exc).__name__}: {io_exc}")
                    interrupted = True
                    interrupted_done = actual_done
                    reason = "interrupted"
                    return
                raise
            finally:
                if not complete and not keep_partial and not in_memory_media:
                    try:
                        os.remove(tmp_path)
                    except OSError as _exc:
                        userdata.log_ignored("_receive_file_locked", _exc)

            final_path = save_path
            claimed = False
            if (entry["auto"] or entry.get("claim_unique")) and not is_pp:
                final_path = claim_unique_path(save_path)
                claimed = True
            if in_memory_media:
                if entry.get("is_voicenote") and parse_voicenote_bytes(mem_bytes) is None:
                    if claimed:
                        self._cleanup_rejected_files(None, final_path)
                    if self._resume_store is not None:
                        self._resume_store.remove("receive", transfer_id, sender_id)
                    userdata.log(f"[WARN] Voice message from {addr[0]} is not a valid 16 kHz mono WAV, discarded.")
                    reason = "invalid_voicenote"
                    if base_event:
                        self._emit_progress(state="failed", done=received, **base_event)
                        base_event = None
                    return
                if is_pp and not looks_like_image_bytes(mem_bytes):
                    userdata.log(f"[WARN] Profile photo from {addr[0]} is not a JPEG/PNG/WEBP image, discarded.")
                    reason = "invalid_image"
                    return
                try:
                    vault_media.write_encrypted(final_path, mem_bytes)
                except OSError:
                    if claimed:
                        self._cleanup_rejected_files(None, final_path)
                    raise
            else:
                if entry.get("is_voicenote") and not looks_like_voicenote(tmp_path):
                    self._cleanup_rejected_files(tmp_path, final_path if claimed else None)
                    if self._resume_store is not None:
                        self._resume_store.remove("receive", transfer_id, sender_id)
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
                if not is_pp and not entry.get("is_voicenote") and configreader.get_block_executable_files():
                    from .sanitize import is_executable_file, is_executable_name
                    if is_executable_name(final_path) or is_executable_file(tmp_path):
                        from core import security_events
                        self._cleanup_rejected_files(tmp_path, final_path if claimed else None)
                        if self._resume_store is not None:
                            self._resume_store.remove("receive", transfer_id, sender_id)
                        userdata.log(f"[SECURITY] Discarded received executable payload from {addr[0]}.")
                        security_events.emit("TRANSFER", "blocked_executable_payload", f"Discarded executable payload from {addr[0]}", "ALERT")
                        reason = "blocked_executable"
                        if base_event:
                            self._emit_progress(state="failed", done=received, **base_event)
                            base_event = None
                        return
                try:
                    if entry.get("is_voicenote") or is_pp:
                        with open(tmp_path, "rb") as fh:
                            raw_tmp = fh.read()
                        vault_media.write_encrypted(final_path, raw_tmp)
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    else:
                        userdata.replace_file(tmp_path, final_path)
                except OSError:
                    self._cleanup_rejected_files(tmp_path, final_path if claimed else None)
                    raise
            if self._resume_store is not None and not is_pp:
                self._resume_store.remove("receive", transfer_id, sender_id)
            save_path = final_path
            ok, reason = True, ""
            if base_event:
                base_event["path"] = save_path
                self._emit_progress(state="done", done=filesize, **base_event)
                base_event = None

            if not incognito_id:
                self._notify_received(sender_id, save_path, is_pp, pp_ver, is_group, group_id)
        except Exception as e:
            userdata.log(f"[WARN] Failed to receive a file from {addr[0]}: {type(e).__name__}: {e}")
            if self._resume_store is not None and result_to is not None:
                self._resume_store.remove("receive", result_to[1], result_to[0], cleanup_files=True)
            if base_event:
                self._emit_progress(state="failed", done=0, **base_event)
        finally:
            if active_tid is not None and hasattr(self._offers, "unregister_socket"):
                self._offers.unregister_socket(active_tid, active_sender, conn)
            try:
                conn.close()
            except OSError:
                _log_handled("[FT_RECEIVER] receive_file_locked | Connection close failed")
            if active_tid is not None:
                self._offers.unmark_receive_active(active_tid)
            if ctrl_stop is not None and result_to is not None:
                c_act, c_by, c_done = ctrl_stop
                if base_event:
                    if c_act == "pause":
                        self._emit_progress(state="paused", done=c_done, paused_by=c_by, **base_event)
                    else:
                        self._emit_progress(state="cancelled", done=0, cancelled_by=c_by, **base_event)
                self._offers.send_result(result_to[0], addr[0], result_to[1], False, reason)
            elif interrupted and result_to is not None:
                resumed = self._wait_brief_resume(result_to[1], base_event, interrupted_done)
                if not resumed:
                    ctrl = (self._offers.get_control_action(result_to[1], result_to[0])
                            if hasattr(self._offers, "get_control_action") else None)
                    if ctrl and ctrl.get("action") == "pause":
                        if base_event:
                            self._emit_progress(state="paused", done=interrupted_done,
                                                paused_by=ctrl.get("by", "me"), **base_event)
                    elif ctrl and ctrl.get("action") == "cancel":
                        if base_event:
                            self._emit_progress(state="cancelled", done=0,
                                                cancelled_by=ctrl.get("by", "me"), **base_event)
                    else:
                        if base_event:
                            self._emit_progress(state="failed", done=interrupted_done, resumable=True, **base_event)
                        self._offers.send_result(result_to[0], addr[0], result_to[1], False, reason)
            elif result_to is not None:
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
        root = entry["path"]
        total, max_files = entry["size"], entry["count"]
        sender_id, is_group, group_id = entry["sender_id"], entry["is_group"], entry["group_id"]
        incognito_id = entry.get("incognito_id", "")
        base_event = dict(
            transfer_id=transfer_id, direction="receive", name=entry.get("name") or os.path.basename(root),
            peer_id=sender_id, is_group=is_group, group_id=group_id, incognito_id=incognito_id,
            path=root, is_folder=True,
        )
        os.makedirs(root, exist_ok=True)

        done_map = {}
        got_bytes = 0
        got_files = 0
        initial_done = 0
        if entry.get("resume") and isinstance(entry.get("checkpoint"), dict):
            cp = entry["checkpoint"]
            cp_done = cp.get("folder_done") or {}
            cp_paths = cp.get("folder_done_paths") or {}
            for rel, sz in cp_done.items():
                final_p = cp_paths.get(rel)
                if final_p and os.path.isfile(final_p):
                    done_map[rel] = {"size": int(sz), "final": final_p}
                    got_bytes += int(sz)
                    got_files += 1
            initial_done = int(cp.get("done_bytes") or got_bytes)

        def _persist_folder(partial_info=None, recv_bytes=None):
            if self._resume_store is None:
                return
            self._resume_store.save_receive(
                transfer_id, sender_id,
                ip=addr[0], save_path=root, tmp_path="",
                size=total, name=base_event["name"],
                is_folder=True, count=max_files, is_voicenote=False,
                is_group=is_group, group_id=group_id, incognito_id=incognito_id,
                auto=bool(entry.get("auto")), claim_unique=bool(entry.get("claim_unique")),
                folder_done=done_map,
                folder_partial=partial_info,
                received=got_bytes if recv_bytes is None else int(recv_bytes),
            )

        _persist_folder(partial_info=None, recv_bytes=initial_done)
        complete = False
        interrupted = False
        current_partial = None
        tmp_path = None
        last_persist = time.monotonic()
        conn.settimeout(60.0)
        self._emit_progress(state="transferring", done=initial_done, total=total, **base_event)
        try:
            while True:
                rec = json.loads(opener.open(recv_frame(conn, MAX_HEADER_FRAME)).decode("utf-8"))
                if not isinstance(rec, dict):
                    raise ValueError("catatan file bukan objek")
                if rec.get("end"):
                    complete = True
                    break
                rel = rec["rel"]
                size = int(rec["size"])
                rec_offset = int(rec.get("offset") or 0)
                if size < 0 or rec_offset < 0 or rec_offset > size:
                    raise ValueError("invalid file size or resume offset in folder record")

                existing_done = done_map.get(rel)
                if existing_done is not None:
                    got_bytes = max(0, got_bytes - int(existing_done["size"]))
                    got_files = max(0, got_files - 1)

                got_files += 1
                if got_files > max_files:
                    raise ValueError("file count exceeds what was promised")
                if got_bytes + size > total:
                    raise ValueError("file size exceeds the promised total")

                dest = safe_relpath(root, rel)
                base_lower = os.path.basename(dest).lower()
                ext_lower = os.path.splitext(base_lower)[1]
                block_exec_folder = configreader.get_block_executable_files()
                exec_name_blocked = False
                if block_exec_folder:
                    from .sanitize import is_executable_name
                    exec_name_blocked = is_executable_name(base_lower)
                if base_lower in _DANGEROUS_FOLDER_FILES or ext_lower in _DANGEROUS_FOLDER_EXTS or exec_name_blocked:
                    userdata.log(f"[SECURITY] Skipped blocked file {rel!r} inside folder transfer from {addr[0]}.")
                    if exec_name_blocked:
                        from core import security_events
                        security_events.emit("TRANSFER", "blocked_executable_folder_item", f"Skipped {rel} from {addr[0]}", "ALERT")
                    received = rec_offset
                    while received < size:
                        chunk = opener.open(recv_frame(conn, MAX_DATA_FRAME))
                        if received + len(chunk) > size:
                            raise ValueError("data exceeds the file size in its record")
                        received += len(chunk)
                    got_bytes += size
                    continue

                os.makedirs(os.path.dirname(dest), exist_ok=True)
                tmp_path = part_path_for(dest, transfer_id)
                if rec_offset > 0:
                    if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < rec_offset:
                        raise ValueError("partial file missing for folder resume offset")

                current_partial = {"rel": rel, "tmp_path": tmp_path, "size": size}
                base_got = got_bytes
                cb = lambda done, b=base_got: self._emit_progress(
                    state="transferring", done=b + done, total=total, **base_event)
                _stream_recv_native(
                    conn, tmp_path, opener, size, cb,
                    size_err_msg="data exceeds the file size in its record",
                    offset=rec_offset,
                )
                if existing_done is not None and existing_done.get("final"):
                    final = existing_done["final"]
                else:
                    final = claim_unique_path(dest)
                try:
                    userdata.replace_file(tmp_path, final)
                except OSError:
                    if existing_done is None:
                        try:
                            os.remove(final)
                        except OSError as _exc:
                            userdata.log_ignored("_receive_folder", _exc)
                    raise
                done_map[rel] = {"size": size, "final": final}
                tmp_path = None
                current_partial = None
                got_bytes += size
                now = time.monotonic()
                if now - last_persist >= 1.0:
                    _persist_folder(partial_info=None, recv_bytes=got_bytes)
                    last_persist = now
        except (OSError, EOFError) as e:
            ctrl = (self._offers.get_control_action(transfer_id, sender_id)
                    if hasattr(self._offers, "get_control_action") else None)
            if ctrl and ctrl.get("action") == "cancel":
                if self._resume_store is not None:
                    self._resume_store.remove("receive", transfer_id, sender_id,
                                              cleanup_files=True, remove_folder_root=True)
                try:
                    shutil.rmtree(root, ignore_errors=True)
                except OSError as _exc:
                    userdata.log_ignored("_receive_folder", _exc)
                return "cancelled", 0
            partial_actual = 0
            partial_rec = None
            if current_partial and current_partial.get("tmp_path") and os.path.isfile(current_partial["tmp_path"]):
                try:
                    partial_actual = min(int(current_partial["size"]), os.path.getsize(current_partial["tmp_path"]))
                except OSError:
                    partial_actual = 0
                if partial_actual > 0:
                    partial_rec = {**current_partial, "received": partial_actual}
            total_saved = got_bytes + partial_actual
            if self._resume_store is not None:
                _persist_folder(partial_info=partial_rec, recv_bytes=total_saved)
                if ctrl and ctrl.get("action") == "pause":
                    self._resume_store.set_paused("receive", transfer_id, sender_id, True,
                                                  paused_by=ctrl.get("by", "me"))
                    interrupted = True
                    return "paused", total_saved
                userdata.log(f"[WARN] Folder receive from {addr[0]} interrupted ({got_files} files, {total_saved}/{total} bytes): "
                             f"{type(e).__name__}: {e}")
                interrupted = True
                return "interrupted", total_saved
            userdata.log(f"[WARN] Receiving a folder from {addr[0]} failed ({got_files} files, {got_bytes} bytes): "
                         f"{type(e).__name__}: {e}")
            complete = False
        except Exception as e:
            userdata.log(f"[WARN] Receiving a folder from {addr[0]} failed ({got_files} files, {got_bytes} bytes): "
                         f"{type(e).__name__}: {e}")
            complete = False
        finally:
            if tmp_path and not interrupted:
                try:
                    os.remove(tmp_path)
                except OSError as _exc:
                    userdata.log_ignored("_receive_folder", _exc)
        if not complete:
            if self._resume_store is not None:
                self._resume_store.remove("receive", transfer_id, sender_id, cleanup_files=True)
            try:
                shutil.rmtree(root, ignore_errors=True)
            except OSError as _exc:
                userdata.log_ignored("_receive_folder", _exc)
            self._emit_progress(state="failed", done=got_bytes, total=total, **base_event)
            return "fatal", got_bytes
        if self._resume_store is not None:
            self._resume_store.remove("receive", transfer_id, sender_id)
        self._emit_progress(state="done", done=got_bytes, total=got_bytes, **base_event)
        if not incognito_id:
            callbacks = self._ctx.callbacks
            if is_group:
                if callbacks.on_group_file:
                    callbacks.on_group_file(sender_id, group_id, root)
            elif callbacks.on_file_received:
                callbacks.on_file_received(sender_id, root)
        return "done", got_bytes
