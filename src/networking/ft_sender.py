"""Pengiriman file & folder terenkripsi (private, group, dan broadcast) beserta pelacak progres."""
import json
import os
import socket
import threading
import uuid

from config import reader as configreader
from data import userdata as userdata

from .cipher import FS_MAGIC
from .folder import scan_folder
from .ft_helpers import (CHUNK_SIZE, MAX_APPROVAL_TIMEOUT, SEND_STALL_TIMEOUT, Throttle,
                         clamp_approval_timeout, get_file_sealer)
from .sanitize import IMAGE_EXTENSIONS, clean_image_preview, looks_like_voicenote, sanitize_reply_to
from .shared import (FILE_PORT, MESSAGE_PORT, _send_framed_tcp, exchange_epk_tcp, get_channel,
                     my_pp_version, run_async, try_read_epk_response)

from . import _net_native


def _stream_send_native(sock: socket.socket, filepath: str, sealer, size: int,
                        progress_cb=None, label: str = "") -> int:
    getter = getattr(sealer, "native_stream_params", None)
    if getter is not None:
        skey, aad_prefix, seq = getter()
        status, sent_bytes, new_seq, err = _net_native.stream_send_file(
            sock.fileno(), filepath, skey, aad_prefix, seq, size,
            CHUNK_SIZE, progress_cb, int(SEND_STALL_TIMEOUT * 1000),
        )
        sealer.advance_seq(new_seq)
        if status != _net_native.STREAM_OK:
            raise OSError(err or f"{label or filepath!r} native stream send failed")
        return sent_bytes
    # Custom/mock sealer (e.g. unit-test FakeSealer without native_stream_params)
    sent = 0
    with open(filepath, "rb") as f:
        while sent < size:
            chunk = f.read(min(CHUNK_SIZE, size - sent))
            if not chunk:
                raise OSError(f"{label or filepath!r} shrank while it was being sent")
            sock.sendall(sealer.seal(chunk))
            sent += len(chunk)
            if progress_cb:
                progress_cb(sent)
    return sent


class SendTracker:
    """Satu transfer yang terlihat di UI; menggabungkan progres semua tujuan."""

    def __init__(self, emit_progress_fn, transfer_id, filepath, filesize, n_targets,
                 peer_id=None, is_group=False, group_id="", is_folder=False):
        self._emit_progress = emit_progress_fn
        self.transfer_id = transfer_id
        self.filepath = filepath
        self.is_folder = is_folder
        self.name = os.path.basename(os.path.normpath(filepath)) or filepath
        self.filesize = filesize
        self.peer_id = peer_id
        self.is_group = is_group
        self.group_id = group_id
        self._done = [0] * n_targets
        self._outcome = [None] * n_targets
        self._transferring = False
        self.final_state = None
        self._final_emitted = False
        self._lock = threading.Lock()
        self._throttle = Throttle()
        self._emit("waiting", 0, self.filesize * len(self._done))

    def _emit(self, state: str, done: int = None, total: int = None):
        if done is None or total is None:
            with self._lock:
                done = sum(self._done)
                total = self.filesize * len(self._done)
        self._emit_progress(
            transfer_id=self.transfer_id, direction="send", state=state,
            done=done, total=total,
            name=self.name, peer_id=self.peer_id, is_group=self.is_group,
            group_id=self.group_id, path=self.filepath, is_folder=self.is_folder,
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

    def finish(self, idx: int, outcome: str):
        emit_state = None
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
            self._emit(emit_state, snap_done, snap_total)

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
    """Mengelola pengiriman file dan folder ke satu peer, grup, atau broadcast."""

    def __init__(self, ctx, peers, offers, emit_progress_fn):
        self._ctx = ctx
        self._peers = peers
        self._offers = offers
        self._emit_progress = emit_progress_fn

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
        """Berapa lama tawaran menunggu jawaban (detik, paling lama 1 jam)."""
        return clamp_approval_timeout(configreader.file_approval_timeout, default=MAX_APPROVAL_TIMEOUT)

    def offer_and_wait(self, target_ip, offer_payload, transfer_id, peer_id) -> str:
        """Kirim tawaran lalu tunggu Accept/Reject. Status di UI pengirim selama menunggu adalah
        "offered" (menunggu penerima), bukan "sending": belum ada byte yang mengalir. Batas waktunya
        ikut dikirim di paket supaya penerima menutup tawaran pada saat yang sama dengan pengirim."""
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
        if status != "accepted":
            userdata.log(f"[WARN] File offer to {target_ip} was not answered in time.")
            return "failed"
        return "accepted"

    def send_file(self, peer_id: str, filepath: str, is_pp: bool = False, transfer_id: str = None,
                  is_voicenote: bool = False, image_preview: str = "", reply_to=None) -> bool:
        tracker = None
        if not is_pp:
            try:
                size = os.path.getsize(filepath)
            except OSError as e:
                userdata.log(f"[WARN] The file could not be read: {e}")
                size = 0
            tracker = SendTracker(self._emit_progress, transfer_id or uuid.uuid4().hex,
                                  filepath, size, 1, peer_id=peer_id)
        peer = self._peers.get(peer_id)
        ip = self._peers.reachable_ip(peer_id) if peer is not None else None
        if peer is None or ip is None:
            reason = "is unknown" if peer is None else "has no valid IP (blocked / its IP is used by another peer)"
            userdata.log(f"[WARN] Sending the file failed: peer {peer_id!r} {reason}.")
            if tracker:
                tracker.finish(0, "failed")
            return False
        # Request mengacu ke ID tawaran, yang juga dipakai bubble di chat pribadi.
        offer_id = tracker.transfer_id if tracker is not None else None
        return self._run_one(ip, filepath, tracker, 0, is_pp=is_pp, peer_id=peer_id,
                             is_voicenote=is_voicenote, image_preview=image_preview,
                             offer_id=offer_id, reply_to=reply_to) == "done"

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
            size = os.path.getsize(filepath)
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
                        offer_id=None, reply_to=None) -> str:
        if is_voicenote and not looks_like_voicenote(filepath):
            userdata.log("[WARN] Voice message not sent: the file is not a valid 16 kHz mono 16-bit WAV.")
            return "failed"
        filename = os.path.basename(filepath)
        filesize = os.path.getsize(filepath)
        transfer_id = offer_id or uuid.uuid4().hex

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

        outcome = self.offer_and_wait(target_ip, offer_payload, transfer_id, peer_id)
        if outcome != "accepted":
            return outcome

        header_dict = {"id": self._ctx.my_id, "name": filename, "size": filesize,
                       "is_pp": is_pp, "transfer_id": transfer_id}
        if is_pp:
            header_dict["pp_ver"] = my_pp_version()
        if is_voicenote:
            header_dict["is_voicenote"] = True
        if is_group:
            header_dict["is_group"] = True
            header_dict["group_id"] = group_id

        sealer = self._prepare_file_sealer(target_ip, peer_id)
        if sealer is None:
            return "failed"
        try:
            f = open(filepath, "rb")
        except OSError as e:
            userdata.log(f"[WARN] File {filename!r} could not be opened for sending: {e}")
            return "failed"

        header = json.dumps(header_dict).encode("utf-8")
        self._offers.register_result(transfer_id, target_ip, peer_id)
        try:
            with f:
                if os.fstat(f.fileno()).st_size != filesize:
                    userdata.log(f"[WARN] File {filename!r} changed size since it was offered; sending cancelled.")
                    return "failed"
                for attempt in range(2):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    recovered = False
                    try:
                        sock.settimeout(3.0)
                        sock.connect((target_ip, FILE_PORT))
                        sock.settimeout(SEND_STALL_TIMEOUT)
                        sock.sendall(sealer.prefix)
                        sock.sendall(sealer.seal(header))
                        cb = (lambda done: tracker.progress(idx, done)) if tracker else None
                        _stream_send_native(sock, filepath, sealer, filesize, cb, filename)
                        if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                            try:
                                sock.shutdown(socket.SHUT_WR)
                            except OSError:
                                pass
                            if try_read_epk_response(sock, target_ip, peer_id=peer_id, timeout=0.5):
                                recovered = True
                    except OSError:
                        if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                            if try_read_epk_response(sock, target_ip, peer_id=peer_id, timeout=1.0):
                                recovered = True
                            else:
                                raise
                        else:
                            raise
                    finally:
                        sock.close()
                    if recovered:
                        exchange_epk_tcp(target_ip, peer_id=peer_id, timeout=2.5)
                        sealer = get_file_sealer(target_ip, peer_id)
                        if sealer is None:
                            return "failed"
                        continue
                    break
            return self._offers.confirm_result(transfer_id, target_ip)
        finally:
            self._offers.drop_result(transfer_id)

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
                pass
        return get_file_sealer(target_ip, peer_id)

    # ------------------------------------------------------------------
    # Pengiriman folder
    def send_folder(self, peer_id: str, folder: str, transfer_id: str = None) -> bool:
        scan = scan_folder(folder)
        tracker = SendTracker(self._emit_progress, transfer_id or uuid.uuid4().hex, folder, scan.total, 1,
                              peer_id=peer_id, is_folder=True)
        peer = self._peers.get(peer_id)
        ip = self._peers.reachable_ip(peer_id) if peer is not None else None
        if peer is None or ip is None or not scan.files or scan.too_many:
            userdata.log(f"[WARN] Sending the folder failed: peer {peer_id!r} is invalid, or the folder is empty / has too many files.")
            tracker.finish(0, "failed")
            return False
        return self._run_folder(ip, folder, scan, tracker, 0,
                                peer_id=peer_id, offer_id=tracker.transfer_id) == "done"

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
                           peer_id=None, offer_id=None) -> str:
        transfer_id = offer_id or uuid.uuid4().hex
        name = tracker.name
        offer_payload = {"type": "file_offer", "id": self._ctx.my_id, "name": name, "size": scan.total,
                         "is_pp": False, "transfer_id": transfer_id,
                         "is_folder": True, "file_count": len(scan.files)}
        if is_group:
            offer_payload["is_group"] = True
            offer_payload["group_id"] = group_id
        outcome = self.offer_and_wait(target_ip, offer_payload, transfer_id, peer_id)
        if outcome != "accepted":
            return outcome

        header_dict = {"id": self._ctx.my_id, "name": name, "size": scan.total, "is_pp": False,
                       "transfer_id": transfer_id, "folder": True, "count": len(scan.files)}
        if is_group:
            header_dict["is_group"] = True
            header_dict["group_id"] = group_id
        sealer = self._prepare_file_sealer(target_ip, peer_id)
        if sealer is None:
            return "failed"

        self._offers.register_result(transfer_id, target_ip, peer_id)
        try:
            return self._stream_folder(target_ip, folder, scan, tracker, idx, sealer, header_dict,
                                       name, transfer_id, peer_id=peer_id)
        finally:
            self._offers.drop_result(transfer_id)

    def _stream_folder(self, target_ip, folder, scan, tracker, idx, sealer, header_dict, name,
                       transfer_id, peer_id=None) -> str:
        for attempt in range(2):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            recovered = False
            try:
                sock.settimeout(3.0)
                sock.connect((target_ip, FILE_PORT))
                sock.settimeout(SEND_STALL_TIMEOUT)
                sock.sendall(sealer.prefix)
                sock.sendall(sealer.seal(json.dumps(header_dict).encode("utf-8")))

                sent = skipped = 0
                for full, rel, size in scan.files:
                    try:
                        f = open(full, "rb")
                    except OSError:
                        skipped += 1
                        continue
                    with f:
                        if os.fstat(f.fileno()).st_size != size:
                            skipped += 1
                            continue
                        sock.sendall(sealer.seal(json.dumps({"rel": rel, "size": size}).encode("utf-8")))
                        base_sent = sent
                        cb = lambda done, b=base_sent: tracker.progress(idx, b + done)
                        sent += _stream_send_native(sock, full, sealer, size, cb, rel)
                sock.sendall(sealer.seal(json.dumps({"end": True}).encode("utf-8")))
                if skipped:
                    userdata.log(f"[WARN] Folder {name!r} to {target_ip}: {skipped} file(s) skipped (changed/unreadable).")
                if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    if try_read_epk_response(sock, target_ip, peer_id=peer_id, timeout=0.5):
                        recovered = True
            except OSError:
                if attempt == 0 and sealer.prefix[:4] == FS_MAGIC:
                    if try_read_epk_response(sock, target_ip, peer_id=peer_id, timeout=1.0):
                        recovered = True
                    else:
                        raise
                else:
                    raise
            finally:
                sock.close()
            if recovered:
                exchange_epk_tcp(target_ip, peer_id=peer_id, timeout=2.5)
                sealer = get_file_sealer(target_ip, peer_id)
                if sealer is None:
                    return "failed"
                continue
            break
        return self._offers.confirm_result(transfer_id, target_ip)
