import json
import os
import socket
import threading
import time
import uuid

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from data import userdata as userdata

from .cipher import FS_MAGIC
from .folder import scan_folder
from .ft_helpers import (BRIEF_PROGRESS_RESET_BYTES, BRIEF_RETRY_DELAYS, CHUNK_SIZE,
                         MAX_APPROVAL_TIMEOUT, MAX_BRIEF_DROPS, PROGRESS_INTERVAL,
                         RESULT_TIMEOUT, SEND_STALL_TIMEOUT, Throttle,
                         auto_resume_brief_enabled, auto_resume_long_enabled,
                         clamp_approval_timeout, get_file_sealer, reply_ip)
from .ft_resume import file_fingerprint
from core import vault_media as vault_media
from .sanitize import IMAGE_EXTENSIONS, clean_image_preview, looks_like_voicenote, sanitize_reply_to
from .shared import (FILE_PORT, MESSAGE_PORT, _send_framed_tcp, exchange_epk_tcp, get_channel,
                     my_pp_version, run_async, try_read_epk_response)

from . import _net_native


def _stream_send_bytes(sock: socket.socket, raw: bytes, sealer, progress_cb=None, offset: int = 0) -> int:
    size = len(raw)
    offset = int(offset or 0)
    if offset < 0 or offset > size:
        raise ValueError("invalid resume offset")
    if offset == size:
        if progress_cb:
            progress_cb(size)
        return size
    sent = offset
    last_cb = 0.0
    view = memoryview(raw)
    while sent < size:
        end = min(sent + CHUNK_SIZE, size)
        sock.sendall(sealer.seal(bytes(view[sent:end])))
        sent = end
        if progress_cb:
            now = time.monotonic()
            if sent >= size or (now - last_cb) >= PROGRESS_INTERVAL:
                last_cb = now
                progress_cb(sent)
    return sent


def _stream_send_native(sock: socket.socket, filepath: str, sealer, size: int,
                        progress_cb=None, label: str = "", offset: int = 0) -> int:
    offset = int(offset or 0)
    if offset < 0 or offset > size:
        raise ValueError("invalid resume offset")
    if offset == size:
        if progress_cb:
            progress_cb(size)
        return size

    getter = getattr(sealer, "native_stream_params", None)
    native_supports_offset = bool(getattr(_net_native, "STREAM_SUPPORTS_OFFSET", 0))
    if getter is not None and (offset == 0 or native_supports_offset):
        skey, aad_prefix, seq = getter()
        if offset > 0:
            status, sent_bytes, new_seq, err = _net_native.stream_send_file(
                sock.fileno(), filepath, skey, aad_prefix, seq, size,
                CHUNK_SIZE, progress_cb, int(SEND_STALL_TIMEOUT * 1000), offset,
            )
        else:
            status, sent_bytes, new_seq, err = _net_native.stream_send_file(
                sock.fileno(), filepath, skey, aad_prefix, seq, size,
                CHUNK_SIZE, progress_cb, int(SEND_STALL_TIMEOUT * 1000),
            )
        sealer.advance_seq(new_seq)
        if status != _net_native.STREAM_OK:
            raise OSError(err or f"{label or filepath!r} native stream send failed")
        return sent_bytes
    sent = offset
    last_cb = 0.0
    with open(filepath, "rb") as f:
        if offset > 0:
            f.seek(offset)
        while sent < size:
            chunk = f.read(min(CHUNK_SIZE, size - sent))
            if not chunk:
                raise OSError(f"{label or filepath!r} shrank while it was being sent")
            sock.sendall(sealer.seal(chunk))
            sent += len(chunk)
            if progress_cb:
                now = time.monotonic()
                if sent >= size or (now - last_cb) >= PROGRESS_INTERVAL:
                    last_cb = now
                    progress_cb(sent)
    return sent


class SendTracker:

    def __init__(self, emit_progress_fn, transfer_id, filepath, filesize, n_targets,
                 peer_id=None, is_group=False, group_id="", is_folder=False, incognito_id: str = ""):
        self._emit_progress = emit_progress_fn
        self.transfer_id = transfer_id
        self.filepath = filepath
        self.is_folder = is_folder
        self.name = os.path.basename(os.path.normpath(filepath)) or filepath
        self.filesize = filesize
        self.peer_id = peer_id
        self.is_group = is_group
        self.group_id = group_id
        self.incognito_id = incognito_id or ""
        self._done = [0] * n_targets
        self._outcome = [None] * n_targets
        self._transferring = False
        self.final_state = None
        self._final_emitted = False
        self._lock = threading.Lock()
        self._throttle = Throttle()
        self._emit("waiting", 0, self.filesize * len(self._done))

    def _emit(self, state: str, done: int = None, total: int = None, **extra):
        if done is None or total is None:
            with self._lock:
                done = sum(self._done)
                total = self.filesize * len(self._done)
        self._emit_progress(
            transfer_id=self.transfer_id, direction="send", state=state,
            done=done, total=total,
            name=self.name, peer_id=self.peer_id, is_group=self.is_group,
            group_id=self.group_id, incognito_id=self.incognito_id,
            path=self.filepath, is_folder=self.is_folder,
            **extra,
        )

    def progress(self, idx: int, done: int):
        with self._lock:
            self._done[idx] = done
            self._transferring = True
            ready = (not self._final_emitted) and self._throttle.ready()
            snap_done = sum(self._done) if ready else 0
            snap_total = self.filesize * len(self._done)
        if ready:
            self._emit("transferring", snap_done, snap_total)

    def reconnecting(self, idx: int):
        with self._lock:
            if self._final_emitted:
                return
            snap_done = sum(self._done)
            snap_total = self.filesize * len(self._done)
            emit_now = len(self._done) == 1
        if emit_now:
            self._emit("reconnecting", snap_done, snap_total)

    def finish(self, idx: int, outcome: str):
        emit_state = None
        emit_extra = {}
        snap_done = snap_total = 0
        with self._lock:
            self._outcome[idx] = outcome
            if outcome == "done":
                self._done[idx] = self.filesize
            finished = all(o is not None for o in self._outcome)
            if finished and not self._final_emitted:
                if "done" in self._outcome:
                    self.final_state = "done"
                elif all(o == "rejected" for o in self._outcome):
                    self.final_state = "rejected"
                elif any(isinstance(o, str) and o.startswith("cancelled") for o in self._outcome):
                    self.final_state = "cancelled"
                    first_c = next(o for o in self._outcome if isinstance(o, str) and o.startswith("cancelled"))
                    emit_extra["cancelled_by"] = first_c.split(":", 1)[1] if ":" in first_c else "me"
                elif any(isinstance(o, str) and o.startswith("paused") for o in self._outcome):
                    self.final_state = "paused"
                    first_p = next(o for o in self._outcome if isinstance(o, str) and o.startswith("paused"))
                    emit_extra["paused_by"] = first_p.split(":", 1)[1] if ":" in first_p else "me"
                else:
                    self.final_state = "failed"
                self._final_emitted = True
                emit_state = self.final_state
                snap_done = sum(self._done)
                snap_total = self.filesize * len(self._done)
            elif not finished and not self._final_emitted and self._throttle.ready():
                emit_state = "transferring" if self._transferring else "waiting"
                snap_done = sum(self._done)
                snap_total = self.filesize * len(self._done)
        if emit_state:
            self._emit(emit_state, snap_done, snap_total, **emit_extra)

    def fail_no_targets(self):
        with self._lock:
            if self._final_emitted:
                return
            self.final_state = "failed"
            self._final_emitted = True
            snap_done = sum(self._done)
            snap_total = self.filesize * len(self._done)
        self._emit("failed", snap_done, snap_total)


class FileSender:

    def __init__(self, ctx, peers, offers, emit_progress_fn, resume_store=None):
        self._ctx = ctx
        self._peers = peers
        self._offers = offers
        self._emit_progress = emit_progress_fn
        self._resume_store = resume_store
        self._active_sends = set()
        self._active_lock = threading.Lock()

    def _acquire_active(self, transfer_id: str, peer_id) -> bool:
        key = (transfer_id, peer_id or "")
        with self._active_lock:
            if key in self._active_sends:
                return False
            self._active_sends.add(key)
            return True

    def _release_active(self, transfer_id: str, peer_id):
        key = (transfer_id, peer_id or "")
        with self._active_lock:
            self._active_sends.discard(key)

    def is_send_active(self, transfer_id: str) -> bool:
        if not transfer_id:
            return False
        with self._active_lock:
            return any(tid == transfer_id for tid, _pid in self._active_sends)

    @staticmethod
    def _verify_single_offset(filepath: str, filesize: int, checkpoint: dict) -> int:
        if not isinstance(checkpoint, dict):
            return 0
        try:
            off = int(checkpoint.get("offset") or 0)
        except (TypeError, ValueError):
            return 0
        fp = str(checkpoint.get("fp") or "")
        if off <= 0 or off > filesize or not fp:
            return 0
        local_fp = file_fingerprint(filepath, off)
        if local_fp and local_fp == fp:
            return off
        userdata.log(f"[INFO] Resume fingerprint mismatch for {os.path.basename(filepath)!r} at offset {off}; restarting from 0.")
        return 0

    def _confirm_stream_result(self, transfer_id: str, target_ip: str):
        if self._resume_store is None or not hasattr(self._offers, "await_result"):
            res = self._offers.confirm_result(transfer_id, target_ip)
            return res, False
        ok, reason = self._offers.await_result(transfer_id)
        if ok:
            return "done", False
        if ok is None:
            userdata.log(f"[WARN] No confirmation from {target_ip} for transfer {transfer_id} "
                         f"within {RESULT_TIMEOUT:.0f} seconds.")
            return "failed", True
        userdata.log(f"[WARN] Receiver {target_ip} reported that transfer {transfer_id} failed ({reason or 'no reason given'}).")
        retryable = reason in ("interrupted", "incomplete", "")
        return "failed", retryable

    def _brief_retry_probe(self, peer_id, fallback_ip: str, transfer_id: str, filesize: int,
                           is_folder: bool, tracker, idx: int):
        if tracker is not None:
            tracker.reconnecting(idx)
        for delay in BRIEF_RETRY_DELAYS:
            if self._ctx.wait(delay):
                return None, None
            cur_ip = (self._peers.reachable_ip(peer_id) if (peer_id and hasattr(self._peers, "reachable_ip")) else None) or fallback_ip
            if not cur_ip:
                continue
            status, data = self._offers.send_resume_probe(
                peer_id, cur_ip, transfer_id, filesize, is_folder, trigger="brief",
            )
            if status == "ok" and isinstance(data, dict):
                return cur_ip, data
            if status == "nack" and data in ("disabled", "no_state", "busy", "paused", "paused_by_peer", "cancelled", "pause", "cancel"):
                return None, None
        return None, None

    def _control_outcome(self, transfer_id: str, peer_id):
        if not hasattr(self._offers, "get_control_action"):
            return None
        ctrl = self._offers.get_control_action(transfer_id, peer_id or "")
        if not ctrl:
            return None
        act = ctrl.get("action")
        by = ctrl.get("by", "me")
        if act == "cancel":
            if peer_id and self._resume_store is not None:
                self._resume_store.remove("send", transfer_id, peer_id)
            return f"cancelled:{by}"
        if act == "pause":
            if peer_id and self._resume_store is not None:
                self._resume_store.set_paused("send", transfer_id, peer_id, True, paused_by=by)
            return f"paused:{by}"
        return None

    def _pairs_for_ips(self, target_ips: list) -> list:
        pairs = []
        for ip in dict.fromkeys(target_ips):
            peer_id = self._peers.peer_for_ip(ip)
            if peer_id is None:
                userdata.log(f"[WARN] Destination {ip} skipped: no peer with a verified key at that IP.")
                continue
            pairs.append((peer_id, ip))
        return pairs

    @staticmethod
    def approval_timeout() -> int:
        return clamp_approval_timeout(configreader.file_approval_timeout, default=MAX_APPROVAL_TIMEOUT)

    def offer_and_wait(self, target_ip, offer_payload, transfer_id, peer_id) -> str:
        timeout = self.approval_timeout()
        offer_payload.setdefault("approval_timeout", timeout)
        entry = {"event": threading.Event(), "status": "pending", "ip": target_ip, "peer_id": peer_id}
        with self._offers._offer_lock:
            self._offers.pending_offers[transfer_id] = entry
        try:
            if not _send_framed_tcp(target_ip, MESSAGE_PORT, offer_payload, peer_id=peer_id):
                userdata.log(f"[WARN] File offer to {target_ip} was not delivered (unreachable?).")
                return "failed"
            entry["event"].wait(timeout=timeout)
        finally:
            with self._offers._offer_lock:
                self._offers.pending_offers.pop(transfer_id, None)
                status = entry["status"]
        if status == "rejected":
            return "rejected"
        if status == "cancelled":
            ctrl = (self._offers.get_control_action(transfer_id, peer_id or "")
                    if hasattr(self._offers, "get_control_action") else None)
            return f"cancelled:{(ctrl or {}).get('by', 'me')}"
        if status != "accepted":
            userdata.log(f"[WARN] File offer to {target_ip} was not answered in time.")
            return "failed"
        return "accepted"

    def send_file(self, peer_id: str, filepath: str, is_pp: bool = False, transfer_id: str = None,
                  is_voicenote: bool = False, image_preview: str = "", reply_to=None,
                  incognito_id: str = "") -> bool:
        tracker = None
        if not is_pp:
            try:
                size = vault_media.logical_size(filepath)
            except OSError as e:
                userdata.log(f"[WARN] The file could not be read: {e}")
                size = 0
            tracker = SendTracker(self._emit_progress, transfer_id or uuid.uuid4().hex,
                                  filepath, size, 1, peer_id=peer_id, incognito_id=incognito_id)
        peer = self._peers.get(peer_id)
        ip = self._peers.reachable_ip(peer_id) if peer is not None else None
        if peer is None or ip is None:
            reason = "is unknown" if peer is None else "has no valid IP (blocked / its IP is used by another peer)"
            userdata.log(f"[WARN] Sending the file failed: peer {peer_id!r} {reason}.")
            if tracker:
                tracker.finish(0, "failed")
            return False
        offer_id = tracker.transfer_id if tracker is not None else None
        return self._run_one(ip, filepath, tracker, 0, is_pp=is_pp, peer_id=peer_id,
                             is_voicenote=is_voicenote, image_preview=image_preview,
                             offer_id=offer_id, reply_to=reply_to, incognito_id=incognito_id) == "done"

    def send_group_file(self, group_id: str, members_ids: list, filepath: str, transfer_id: str = None,
                        is_voicenote: bool = False, image_preview: str = ""):
        pairs, missing = self._peers.resolve_targets(members_ids, exclude_id=self._ctx.my_id)
        if missing:
            userdata.log(f"[WARN] {len(missing)} group member(s) have no known IP, skipped.")
        self._send_to_many(pairs, filepath, transfer_id, is_group=True, group_id=group_id,
                           is_voicenote=is_voicenote, image_preview=image_preview)

    def send_broadcast_file(self, target_ips: list, filepath: str, transfer_id: str = None,
                            is_voicenote: bool = False, image_preview: str = ""):
        self._send_to_many(self._pairs_for_ips(target_ips), filepath, transfer_id,
                           is_voicenote=is_voicenote, image_preview=image_preview)

    def _send_to_many(self, pairs: list, filepath: str, transfer_id, **kwargs):
        targets = [(pid, ip) for pid, ip in pairs if ip != self._ctx.local_ip]
        try:
            size = vault_media.logical_size(filepath)
        except OSError as e:
            userdata.log(f"[WARN] The file could not be read: {e}")
            size = 0
        tracker = SendTracker(self._emit_progress, transfer_id or uuid.uuid4().hex, filepath, size, len(targets),
                              is_group=kwargs.get("is_group", False), group_id=kwargs.get("group_id", ""))
        if not targets:
            tracker.fail_no_targets()
            return
        for idx, (pid, ip) in enumerate(targets):
            run_async(self._run_one, ip, filepath, tracker, idx, peer_id=pid, **kwargs)

    def _run_one(self, target_ip, filepath, tracker, idx, **kwargs) -> str:
        try:
            outcome = self.send_file_to_ip(target_ip, filepath, tracker=tracker, idx=idx, **kwargs)
        except Exception as e:
            userdata.log(f"[WARN] Sending a file to {target_ip} failed: {type(e).__name__}: {e}")
            outcome = "failed"
        if tracker:
            tracker.finish(idx, outcome)
        return outcome

    def send_file_to_ip(self, target_ip, filepath, is_pp=False, is_group=False, group_id="",
                        tracker=None, idx=0, peer_id=None, is_voicenote=False, image_preview="",
                        offer_id=None, reply_to=None, _holds_active: bool = False,
                        incognito_id: str = "") -> str:
        if is_voicenote and not looks_like_voicenote(filepath):
            userdata.log("[WARN] Voice message not sent: the file is not a valid 16 kHz mono 16-bit WAV.")
            return "failed"
        filename = os.path.basename(filepath)
        filesize = vault_media.logical_size(filepath)
        transfer_id = offer_id or uuid.uuid4().hex
        acquired = False
        if not is_pp and peer_id and not _holds_active:
            if not self._acquire_active(transfer_id, peer_id):
                return "failed"
            acquired = True
        try:
            offer_payload = {
                "type": "file_offer", "id": self._ctx.my_id, "name": filename,
                "size": filesize, "is_pp": is_pp, "transfer_id": transfer_id,
            }
            if not is_pp and os.path.splitext(filename)[1].lower() in IMAGE_EXTENSIONS:
                preview = clean_image_preview(image_preview)
                if preview:
                    offer_payload["image_preview"] = preview
            clean_rt = sanitize_reply_to(reply_to)
            if not is_pp and clean_rt:
                offer_payload["reply_to"] = clean_rt
            if is_voicenote:
                offer_payload["is_voicenote"] = True
            if is_group:
                offer_payload["is_group"] = True
                offer_payload["group_id"] = group_id
            elif incognito_id and not is_pp:
                offer_payload["incognito_id"] = incognito_id

            outcome = self.offer_and_wait(target_ip, offer_payload, transfer_id, peer_id)
            if outcome != "accepted":
                return outcome

            return self._stream_single_with_resume(
                target_ip, filepath, filesize, transfer_id,
                is_pp=is_pp, is_group=is_group, group_id=group_id,
                tracker=tracker, idx=idx, peer_id=peer_id,
                is_voicenote=is_voicenote, initial_checkpoint=None,
                incognito_id=incognito_id,
            )
        finally:
            if acquired:
                self._release_active(transfer_id, peer_id)

    def _stream_single_with_resume(self, target_ip, filepath, filesize, transfer_id,
                                   is_pp=False, is_group=False, group_id="",
                                   tracker=None, idx=0, peer_id=None,
                                   is_voicenote=False, initial_checkpoint=None,
                                   incognito_id: str = "") -> str:
        filename = os.path.basename(filepath)
        if not is_pp and peer_id and self._resume_store is not None:
            self._resume_store.save_send(
                transfer_id, peer_id,
                filepath=filepath, name=filename, size=filesize,
                is_folder=False, file_count=0, is_voicenote=bool(is_voicenote),
                is_group=bool(is_group), group_id=group_id,
                incognito_id=incognito_id or "",
            )

        cur_ip = target_ip
        cur_offset = self._verify_single_offset(filepath, filesize, initial_checkpoint)
        last_confirmed_offset = cur_offset
        drops_without_progress = 0

        while True:
            ctrl_out = self._control_outcome(transfer_id, peer_id)
            if ctrl_out is not None:
                return ctrl_out
            header_dict = {
                "id": self._ctx.my_id, "name": filename, "size": filesize,
                "is_pp": is_pp, "transfer_id": transfer_id,
            }
            if cur_offset > 0:
                header_dict["offset"] = cur_offset
                header_dict["resume"] = True
            if is_pp:
                header_dict["pp_ver"] = my_pp_version()
            if is_voicenote:
                header_dict["is_voicenote"] = True
            if is_group:
                header_dict["is_group"] = True
                header_dict["group_id"] = group_id

            sealer = self._prepare_file_sealer(cur_ip, peer_id)
            if sealer is None:
                return "failed"
            vault_raw = None
            f = None
            if vault_media.is_encrypted_file(filepath):
                try:
                    vault_raw = vault_media.read_bytes(filepath)
                except Exception as e:
                    userdata.log(f"[WARN] File {filename!r} could not be decrypted for sending: {e}")
                    return "failed"
            else:
                try:
                    f = open(filepath, "rb")
                except OSError as e:
                    userdata.log(f"[WARN] File {filename!r} could not be opened for sending: {e}")
                    return "failed"

            header = json.dumps(header_dict).encode("utf-8")
            last_progress = [cur_offset]
            if tracker and cur_offset > 0:
                tracker.progress(idx, cur_offset)

            self._offers.register_result(transfer_id, cur_ip, peer_id)
            io_failed = False
            try:
                try:
                    actual_size = len(vault_raw) if vault_raw is not None else os.fstat(f.fileno()).st_size
                    if actual_size != filesize:
                        userdata.log(f"[WARN] File {filename!r} changed size since it was offered; sending cancelled.")
                        if not is_pp and peer_id and self._resume_store is not None:
                            self._resume_store.remove("send", transfer_id, peer_id)
                        return "failed"
                    for attempt in range(2):
                        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        if hasattr(self._offers, "register_socket"):
                            self._offers.register_socket(transfer_id, peer_id or "", sock)
                        recovered = False
                        try:
                            sock.settimeout(3.0)
                            from .shared import get_bound_bind_ip
                            bind_ip = get_bound_bind_ip()
                            if bind_ip:
                                try:
                                    sock.bind((bind_ip, 0))
                                except OSError:
                                    pass
                            sock.connect((cur_ip, FILE_PORT))
                            sock.settimeout(SEND_STALL_TIMEOUT)
                            sock.sendall(sealer.prefix)
                            sock.sendall(sealer.seal(header))

                            def _cb(done, _lp=last_progress):
                                _lp[0] = done
                                if tracker:
                                    tracker.progress(idx, done)

                            if vault_raw is not None:
                                _stream_send_bytes(sock, vault_raw, sealer, _cb, offset=cur_offset)
                            else:
                                _stream_send_native(sock, filepath, sealer, filesize, _cb, filename, offset=cur_offset)
                            if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                                try:
                                    sock.shutdown(socket.SHUT_WR)
                                except OSError:
                                    _log_handled(
                                        "[FT_SENDER] _stream_single_with_resume | Socket write shutdown failed"
                                    )
                                if try_read_epk_response(sock, cur_ip, peer_id=peer_id, timeout=0.5):
                                    recovered = True
                        except OSError as exc:
                            if self._control_outcome(transfer_id, peer_id) is not None:
                                io_failed = True
                                break
                            if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                                if try_read_epk_response(sock, cur_ip, peer_id=peer_id, timeout=1.0):
                                    recovered = True
                                else:
                                    userdata.log(f"[WARN] File stream to {cur_ip} interrupted at {last_progress[0]}/{filesize}: "
                                                 f"{type(exc).__name__}: {exc}")
                                    io_failed = True
                                    break
                            else:
                                userdata.log(f"[WARN] File stream to {cur_ip} interrupted at {last_progress[0]}/{filesize}: "
                                             f"{type(exc).__name__}: {exc}")
                                io_failed = True
                                break
                        finally:
                            if hasattr(self._offers, "unregister_socket"):
                                self._offers.unregister_socket(transfer_id, peer_id or "", sock)
                            sock.close()
                        if recovered:
                            exchange_epk_tcp(cur_ip, peer_id=peer_id, timeout=2.5)
                            sealer = get_file_sealer(cur_ip, peer_id)
                            if sealer is None:
                                return "failed"
                            continue
                        break
                finally:
                    if f is not None:
                        f.close()
                ctrl_out = self._control_outcome(transfer_id, peer_id)
                if ctrl_out is not None:
                    return ctrl_out
                if not io_failed:
                    outcome, retryable = self._confirm_stream_result(transfer_id, cur_ip)
                    if outcome == "done":
                        if not is_pp and peer_id and self._resume_store is not None:
                            self._resume_store.remove("send", transfer_id, peer_id)
                        return "done"
                    if not retryable:
                        if not is_pp and peer_id and self._resume_store is not None:
                            self._resume_store.remove("send", transfer_id, peer_id)
                        return "failed"
            finally:
                self._offers.drop_result(transfer_id)

            ctrl_out = self._control_outcome(transfer_id, peer_id)
            if ctrl_out is not None:
                return ctrl_out
            if is_pp or not peer_id or self._resume_store is None or not auto_resume_brief_enabled() or not self._ctx.running:
                return "failed"
            if last_progress[0] - last_confirmed_offset >= BRIEF_PROGRESS_RESET_BYTES:
                drops_without_progress = 0
            else:
                drops_without_progress += 1
                if drops_without_progress > MAX_BRIEF_DROPS:
                    return "failed"
            new_ip, checkpoint = self._brief_retry_probe(
                peer_id, cur_ip, transfer_id, filesize, False, tracker, idx,
            )
            ctrl_out = self._control_outcome(transfer_id, peer_id)
            if ctrl_out is not None:
                return ctrl_out
            if checkpoint is None:
                return "failed"
            cur_ip = new_ip
            cur_offset = self._verify_single_offset(filepath, filesize, checkpoint)
            last_confirmed_offset = cur_offset
            userdata.log(f"[INFO] Resuming file {filename!r} to {cur_ip} from offset {cur_offset}/{filesize}.")

    @staticmethod
    def _prepare_file_sealer(target_ip: str, peer_id):
        if peer_id is not None:
            try:
                reg = getattr(get_channel(), "_registry", None)
                get_status = getattr(reg, "get_epk_status", None)
                can_probe = getattr(reg, "can_probe_epk", None)
                if get_status is not None and can_probe is not None:
                    if get_status(peer_id) == "epk" and can_probe(peer_id):
                        if not exchange_epk_tcp(target_ip, peer_id=peer_id, timeout=2.5):
                            reg.mark_epk_probe_failed(peer_id)
            except Exception:
                _log_handled("[FT_SENDER] _prepare_file_sealer | Key probe failed")
        return get_file_sealer(target_ip, peer_id)

    def send_folder(self, peer_id: str, folder: str, transfer_id: str = None, incognito_id: str = "") -> bool:
        scan = scan_folder(folder)
        tracker = SendTracker(self._emit_progress, transfer_id or uuid.uuid4().hex, folder, scan.total, 1,
                              peer_id=peer_id, is_folder=True, incognito_id=incognito_id)
        peer = self._peers.get(peer_id)
        ip = self._peers.reachable_ip(peer_id) if peer is not None else None
        if peer is None or ip is None or not scan.files or scan.too_many:
            userdata.log(f"[WARN] Sending the folder failed: peer {peer_id!r} is invalid, or the folder is empty / has too many files.")
            tracker.finish(0, "failed")
            return False
        return self._run_folder(ip, folder, scan, tracker, 0,
                                peer_id=peer_id, offer_id=tracker.transfer_id,
                                incognito_id=incognito_id) == "done"

    def send_group_folder(self, group_id: str, members_ids: list, folder: str, transfer_id: str = None):
        pairs, missing = self._peers.resolve_targets(members_ids, exclude_id=self._ctx.my_id)
        if missing:
            userdata.log(f"[WARN] {len(missing)} group member(s) have no known IP, skipped.")
        run_async(self._send_folder_to_many, pairs, folder, transfer_id, is_group=True, group_id=group_id)

    def send_broadcast_folder(self, target_ips: list, folder: str, transfer_id: str = None):
        run_async(self._send_folder_to_many, self._pairs_for_ips(target_ips), folder, transfer_id)

    def _send_folder_to_many(self, pairs: list, folder: str, transfer_id, **kwargs):
        targets = [(pid, ip) for pid, ip in pairs if ip != self._ctx.local_ip]
        scan = scan_folder(folder)
        tracker = SendTracker(self._emit_progress, transfer_id or uuid.uuid4().hex, folder, scan.total,
                              max(1, len(targets)), is_group=kwargs.get("is_group", False),
                              group_id=kwargs.get("group_id", ""), is_folder=True)
        if not targets or not scan.files or scan.too_many:
            tracker.fail_no_targets()
            return
        for idx, (pid, ip) in enumerate(targets):
            run_async(self._run_folder, ip, folder, scan, tracker, idx, peer_id=pid, **kwargs)

    def _run_folder(self, target_ip, folder, scan, tracker, idx, **kwargs) -> str:
        try:
            outcome = self._send_folder_to_ip(target_ip, folder, scan, tracker, idx, **kwargs)
        except Exception as e:
            userdata.log(f"[WARN] Sending a folder to {target_ip} failed: {type(e).__name__}: {e}")
            outcome = "failed"
        tracker.finish(idx, outcome)
        return outcome

    def _send_folder_to_ip(self, target_ip, folder, scan, tracker, idx, is_group=False, group_id="",
                           peer_id=None, offer_id=None, _holds_active: bool = False,
                           incognito_id: str = "") -> str:
        transfer_id = offer_id or uuid.uuid4().hex
        acquired = False
        if peer_id and not _holds_active:
            if not self._acquire_active(transfer_id, peer_id):
                return "failed"
            acquired = True
        try:
            name = tracker.name
            offer_payload = {"type": "file_offer", "id": self._ctx.my_id, "name": name, "size": scan.total,
                             "is_pp": False, "transfer_id": transfer_id,
                             "is_folder": True, "file_count": len(scan.files)}
            if is_group:
                offer_payload["is_group"] = True
                offer_payload["group_id"] = group_id
            elif incognito_id:
                offer_payload["incognito_id"] = incognito_id
            outcome = self.offer_and_wait(target_ip, offer_payload, transfer_id, peer_id)
            if outcome != "accepted":
                return outcome

            return self._stream_folder_with_resume(
                target_ip, folder, scan, tracker, idx, name, transfer_id,
                is_group=is_group, group_id=group_id, peer_id=peer_id,
                initial_checkpoint=None, incognito_id=incognito_id,
            )
        finally:
            if acquired:
                self._release_active(transfer_id, peer_id)

    def _stream_folder_with_resume(self, target_ip, folder, scan, tracker, idx, name, transfer_id,
                                   is_group=False, group_id="", peer_id=None,
                                   initial_checkpoint=None, incognito_id: str = "") -> str:
        if peer_id and self._resume_store is not None:
            self._resume_store.save_send(
                transfer_id, peer_id,
                filepath=folder, name=name, size=scan.total,
                is_folder=True, file_count=len(scan.files), is_voicenote=False,
                is_group=bool(is_group), group_id=group_id,
                incognito_id=incognito_id or "",
            )

        cur_ip = target_ip
        cur_cp = initial_checkpoint if isinstance(initial_checkpoint, dict) else None
        last_confirmed_bytes = 0
        drops_without_progress = 0

        while True:
            ctrl_out = self._control_outcome(transfer_id, peer_id)
            if ctrl_out is not None:
                return ctrl_out
            header_dict = {
                "id": self._ctx.my_id, "name": name, "size": scan.total, "is_pp": False,
                "transfer_id": transfer_id, "folder": True, "count": len(scan.files),
            }
            if cur_cp is not None:
                header_dict["resume"] = True
            if is_group:
                header_dict["is_group"] = True
                header_dict["group_id"] = group_id

            sealer = self._prepare_file_sealer(cur_ip, peer_id)
            if sealer is None:
                return "failed"

            done_files = (cur_cp.get("folder_done") or {}) if cur_cp else {}
            partial_rel = (cur_cp.get("partial_rel") or "") if cur_cp else ""
            partial_offset = int(cur_cp.get("partial_offset") or 0) if cur_cp else 0
            partial_fp = (cur_cp.get("partial_fp") or "") if cur_cp else ""

            pre_done_bytes = sum(
                size for _full, rel, size in scan.files
                if rel in done_files and done_files.get(rel) == size
            )
            last_progress = [pre_done_bytes]
            if tracker and pre_done_bytes > 0:
                tracker.progress(idx, pre_done_bytes)

            self._offers.register_result(transfer_id, cur_ip, peer_id)
            io_failed = False
            try:
                for attempt in range(2):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    if hasattr(self._offers, "register_socket"):
                        self._offers.register_socket(transfer_id, peer_id or "", sock)
                    recovered = False
                    try:
                        sock.settimeout(3.0)
                        from .shared import get_bound_bind_ip
                        bind_ip = get_bound_bind_ip()
                        if bind_ip:
                            try:
                                sock.bind((bind_ip, 0))
                            except OSError:
                                pass
                        sock.connect((cur_ip, FILE_PORT))
                        sock.settimeout(SEND_STALL_TIMEOUT)
                        sock.sendall(sealer.prefix)
                        sock.sendall(sealer.seal(json.dumps(header_dict).encode("utf-8")))

                        sent = pre_done_bytes
                        skipped = 0
                        for full, rel, size in scan.files:
                            if rel in done_files and done_files.get(rel) == size:
                                continue
                            try:
                                f = open(full, "rb")
                            except OSError:
                                skipped += 1
                                continue
                            with f:
                                if os.fstat(f.fileno()).st_size != size:
                                    skipped += 1
                                    continue
                                file_offset = 0
                                if rel == partial_rel and 0 < partial_offset <= size and partial_fp:
                                    if file_fingerprint(full, partial_offset) == partial_fp:
                                        file_offset = partial_offset
                                rec_hdr = {"rel": rel, "size": size}
                                if file_offset > 0:
                                    rec_hdr["offset"] = file_offset
                                sock.sendall(sealer.seal(json.dumps(rec_hdr).encode("utf-8")))
                                base_sent = sent

                                def _cb(done, b=base_sent, _lp=last_progress):
                                    cur = b + done
                                    _lp[0] = cur
                                    if tracker:
                                        tracker.progress(idx, cur)

                                _stream_send_native(sock, full, sealer, size, _cb, rel, offset=file_offset)
                                sent += size
                                last_progress[0] = sent
                        sock.sendall(sealer.seal(json.dumps({"end": True}).encode("utf-8")))
                        if skipped:
                            userdata.log(f"[WARN] Folder {name!r} to {cur_ip}: {skipped} file(s) skipped (changed/unreadable).")
                        if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                            try:
                                sock.shutdown(socket.SHUT_WR)
                            except OSError:
                                _log_handled("[FT_SENDER] _stream_folder_with_resume | Socket write shutdown failed")
                            if try_read_epk_response(sock, cur_ip, peer_id=peer_id, timeout=0.5):
                                recovered = True
                    except OSError as exc:
                        if self._control_outcome(transfer_id, peer_id) is not None:
                            io_failed = True
                            break
                        if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                            if try_read_epk_response(sock, cur_ip, peer_id=peer_id, timeout=1.0):
                                recovered = True
                            else:
                                userdata.log(f"[WARN] Folder stream to {cur_ip} interrupted at {last_progress[0]}/{scan.total}: "
                                             f"{type(exc).__name__}: {exc}")
                                io_failed = True
                                break
                        else:
                            userdata.log(f"[WARN] Folder stream to {cur_ip} interrupted at {last_progress[0]}/{scan.total}: "
                                         f"{type(exc).__name__}: {exc}")
                            io_failed = True
                            break
                    finally:
                        if hasattr(self._offers, "unregister_socket"):
                            self._offers.unregister_socket(transfer_id, peer_id or "", sock)
                        sock.close()
                    if recovered:
                        exchange_epk_tcp(cur_ip, peer_id=peer_id, timeout=2.5)
                        sealer = get_file_sealer(cur_ip, peer_id)
                        if sealer is None:
                            return "failed"
                        continue
                    break

                ctrl_out = self._control_outcome(transfer_id, peer_id)
                if ctrl_out is not None:
                    return ctrl_out
                if not io_failed:
                    outcome, retryable = self._confirm_stream_result(transfer_id, cur_ip)
                    if outcome == "done":
                        if peer_id and self._resume_store is not None:
                            self._resume_store.remove("send", transfer_id, peer_id)
                        return "done"
                    if not retryable:
                        if peer_id and self._resume_store is not None:
                            self._resume_store.remove("send", transfer_id, peer_id)
                        return "failed"
            finally:
                self._offers.drop_result(transfer_id)

            ctrl_out = self._control_outcome(transfer_id, peer_id)
            if ctrl_out is not None:
                return ctrl_out
            if not peer_id or self._resume_store is None or not auto_resume_brief_enabled() or not self._ctx.running:
                return "failed"
            if last_progress[0] - last_confirmed_bytes >= BRIEF_PROGRESS_RESET_BYTES:
                drops_without_progress = 0
            else:
                drops_without_progress += 1
                if drops_without_progress > MAX_BRIEF_DROPS:
                    return "failed"
            new_ip, checkpoint = self._brief_retry_probe(
                peer_id, cur_ip, transfer_id, scan.total, True, tracker, idx,
            )
            ctrl_out = self._control_outcome(transfer_id, peer_id)
            if ctrl_out is not None:
                return ctrl_out
            if checkpoint is None:
                return "failed"
            cur_ip = new_ip
            cur_cp = checkpoint
            last_confirmed_bytes = last_progress[0]
            userdata.log(f"[INFO] Resuming folder {name!r} to {cur_ip} ({len(cur_cp.get('folder_done') or {})} file(s) already done).")

    def on_resume_request(self, peer_id: str, ip: str, transfer_id: str, checkpoint: dict):
        if self._resume_store is None:
            reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                          "transfer_id": transfer_id, "reason": "no_state"}, peer_id)
            return
        trigger = (checkpoint or {}).get("trigger", "manual")
        hist = self._offers._lookup_history(peer_id, transfer_id) if hasattr(self._offers, "_lookup_history") else None
        if hist is not None:
            if hist.get("state") == "cancelled":
                reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                              "transfer_id": transfer_id, "reason": "cancelled"}, peer_id)
                return
            if hist.get("state") == "paused" and hist.get("by_self"):
                reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                              "transfer_id": transfer_id, "reason": "paused_by_peer"}, peer_id)
                return
            if hist.get("state") == "paused" and trigger == "long":
                reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                              "transfer_id": transfer_id, "reason": "paused"}, peer_id)
                return
        if trigger == "long" and not auto_resume_long_enabled():
            reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                          "transfer_id": transfer_id, "reason": "disabled"}, peer_id)
            return
        entry = self._resume_store.find_send(transfer_id, peer_id)
        if entry is None:
            reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                          "transfer_id": transfer_id, "reason": "no_state"}, peer_id)
            return
        if entry.get("paused"):
            if entry.get("paused_by") == "me":
                reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                              "transfer_id": transfer_id, "reason": "paused_by_peer"}, peer_id)
                return
            if trigger == "long":
                reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                              "transfer_id": transfer_id, "reason": "paused"}, peer_id)
                return
            self._resume_store.set_paused("send", transfer_id, peer_id, False)
        if hasattr(self._offers, "clear_control_action"):
            self._offers.clear_control_action(transfer_id, peer_id)
        if not self._acquire_active(transfer_id, peer_id):
            return
        run_async(self._run_resumed_send_worker, peer_id, ip, transfer_id, entry, checkpoint)

    def _run_resumed_send_worker(self, peer_id: str, ip: str, transfer_id: str, entry: dict, checkpoint: dict):
        tracker = None
        outcome = "failed"
        try:
            filepath = entry.get("filepath") or ""
            is_folder = bool(entry.get("is_folder"))
            is_group = bool(entry.get("is_group"))
            group_id = entry.get("group_id") or ""
            is_voicenote = bool(entry.get("is_voicenote"))
            incognito_id = entry.get("incognito_id") or ""

            if is_folder:
                if not os.path.isdir(filepath):
                    self._resume_store.remove("send", transfer_id, peer_id)
                    reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                                  "transfer_id": transfer_id, "reason": "missing_file"}, peer_id)
                    return
                scan = scan_folder(filepath)
                if not scan.files or scan.too_many:
                    self._resume_store.remove("send", transfer_id, peer_id)
                    reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                                  "transfer_id": transfer_id, "reason": "missing_file"}, peer_id)
                    return
                tracker = SendTracker(
                    self._emit_progress, transfer_id, filepath, scan.total, 1,
                    peer_id=None if is_group else peer_id,
                    is_group=is_group, group_id=group_id, is_folder=True,
                    incognito_id=incognito_id,
                )
                outcome = self._stream_folder_with_resume(
                    ip, filepath, scan, tracker, 0, tracker.name, transfer_id,
                    is_group=is_group, group_id=group_id, peer_id=peer_id,
                    initial_checkpoint=checkpoint, incognito_id=incognito_id,
                )
            else:
                if not os.path.isfile(filepath):
                    self._resume_store.remove("send", transfer_id, peer_id)
                    reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                                  "transfer_id": transfer_id, "reason": "missing_file"}, peer_id)
                    return
                size = os.path.getsize(filepath)
                expected = int(entry.get("size") or size)
                if size != expected:
                    self._resume_store.remove("send", transfer_id, peer_id)
                    reply_ip(ip, {"type": "file_resume_nack", "id": self._ctx.my_id,
                                  "transfer_id": transfer_id, "reason": "file_changed"}, peer_id)
                    return
                tracker = SendTracker(
                    self._emit_progress, transfer_id, filepath, size, 1,
                    peer_id=None if is_group else peer_id,
                    is_group=is_group, group_id=group_id, is_folder=False,
                    incognito_id=incognito_id,
                )
                outcome = self._stream_single_with_resume(
                    ip, filepath, size, transfer_id,
                    is_pp=False, is_group=is_group, group_id=group_id,
                    tracker=tracker, idx=0, peer_id=peer_id,
                    is_voicenote=is_voicenote, initial_checkpoint=checkpoint,
                    incognito_id=incognito_id,
                )
        except Exception as e:
            userdata.log(f"[WARN] Resumed send {transfer_id} to {ip} failed: {type(e).__name__}: {e}")
            outcome = "failed"
        finally:
            self._release_active(transfer_id, peer_id)
            if tracker is not None:
                tracker.finish(0, outcome)

    def resume_send(self, peer_id: str, transfer_id: str, trigger: str = "manual",
                    fallback_info: dict = None) -> bool:
        if not peer_id or not transfer_id:
            return False
        entry = self._resume_store.find_send(transfer_id, peer_id) if self._resume_store is not None else None
        if entry is None and trigger == "manual" and isinstance(fallback_info, dict):
            entry = dict(fallback_info)
            entry["transfer_id"] = transfer_id
            entry["peer_id"] = peer_id
        if entry is None:
            return False
        if entry.get("paused"):
            if entry.get("paused_by") == "peer":
                return False
            if trigger != "manual":
                return False
            if self._resume_store is not None:
                self._resume_store.set_paused("send", transfer_id, peer_id, False)
        if hasattr(self._offers, "clear_control_action"):
            self._offers.clear_control_action(transfer_id, peer_id)
        ip = self._peers.reachable_ip(peer_id) if hasattr(self._peers, "reachable_ip") else None
        if not ip:
            return False
        filepath = entry.get("filepath") or ""
        is_folder = bool(entry.get("is_folder"))
        if is_folder:
            if not os.path.isdir(filepath):
                if self._resume_store is not None:
                    self._resume_store.remove("send", transfer_id, peer_id)
                return False
            scan = scan_folder(filepath)
            if not scan.files or scan.too_many:
                return False
            probe_size = int(entry.get("size") or scan.total)
        else:
            if not os.path.isfile(filepath):
                if self._resume_store is not None:
                    self._resume_store.remove("send", transfer_id, peer_id)
                return False
            scan = None
            probe_size = os.path.getsize(filepath)

        if not self._acquire_active(transfer_id, peer_id):
            return False

        is_group = bool(entry.get("is_group"))
        group_id = entry.get("group_id") or ""
        is_voicenote = bool(entry.get("is_voicenote"))
        image_preview = entry.get("image_preview") or ""
        incognito_id = entry.get("incognito_id") or ""
        tracker = None
        outcome = "failed"
        try:
            if trigger == "manual":
                tracker = SendTracker(
                    self._emit_progress, transfer_id, filepath, probe_size, 1,
                    peer_id=None if is_group else peer_id,
                    is_group=is_group, group_id=group_id, is_folder=is_folder,
                    incognito_id=incognito_id,
                )
            status, data = self._offers.send_resume_probe(
                peer_id, ip, transfer_id, probe_size, is_folder, trigger=trigger,
            )
            if status == "ok" and isinstance(data, dict):
                if tracker is None:
                    tracker = SendTracker(
                        self._emit_progress, transfer_id, filepath, probe_size, 1,
                        peer_id=None if is_group else peer_id,
                        is_group=is_group, group_id=group_id, is_folder=is_folder,
                        incognito_id=incognito_id,
                    )
                if is_folder:
                    outcome = self._stream_folder_with_resume(
                        ip, filepath, scan, tracker, 0, tracker.name, transfer_id,
                        is_group=is_group, group_id=group_id, peer_id=peer_id,
                        initial_checkpoint=data, incognito_id=incognito_id,
                    )
                else:
                    outcome = self._stream_single_with_resume(
                        ip, filepath, probe_size, transfer_id,
                        is_pp=False, is_group=is_group, group_id=group_id,
                        tracker=tracker, idx=0, peer_id=peer_id,
                        is_voicenote=is_voicenote, initial_checkpoint=data,
                        incognito_id=incognito_id,
                    )
                return outcome == "done"

            if status == "nack" and data == "cancelled":
                if hasattr(self._offers, "apply_remote_cancel"):
                    self._offers.apply_remote_cancel(peer_id, transfer_id)
                outcome = "cancelled:peer"
                return False
            if status == "nack" and data == "paused_by_peer":
                if hasattr(self._offers, "apply_remote_pause"):
                    self._offers.apply_remote_pause(peer_id, transfer_id)
                outcome = "paused:peer"
                return False
            if status == "nack" and data == "no_state" and trigger == "manual":
                if is_folder:
                    outcome = self._send_folder_to_ip(
                        ip, filepath, scan, tracker, 0,
                        is_group=is_group, group_id=group_id,
                        peer_id=peer_id, offer_id=transfer_id, _holds_active=True,
                        incognito_id=incognito_id,
                    )
                else:
                    outcome = self.send_file_to_ip(
                        ip, filepath, is_pp=False, is_group=is_group, group_id=group_id,
                        tracker=tracker, idx=0, peer_id=peer_id,
                        is_voicenote=is_voicenote, image_preview=image_preview,
                        offer_id=transfer_id, _holds_active=True,
                        incognito_id=incognito_id,
                    )
                return outcome == "done"

            return False
        except Exception as e:
            userdata.log(f"[WARN] resume_send {transfer_id} to {ip} failed: {type(e).__name__}: {e}")
            outcome = "failed"
            return False
        finally:
            self._release_active(transfer_id, peer_id)
            if tracker is not None:
                tracker.finish(0, outcome)
