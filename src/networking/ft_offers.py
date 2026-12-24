"""Negosiasi tawaran file (offer/accept/reject/request) dan konfirmasi hasil akhir."""
import os
import threading
import time

from config import reader as configreader
from data import userdata as userdata

from .folder import MAX_FOLDER_FILES
from .ft_helpers import (MAX_OFFERS_PER_SENDER, MAX_OFFERS_TOTAL, OFFER_TTL,
                         RESULT_RETRY_DELAY, RESULT_SEND_ATTEMPTS, RESULT_TIMEOUT,
                         TRANSFER_TTL, auto_accept_safe_files_enabled, claim_unique_dir,
                         clamp_approval_timeout, default_save_path, reply_ip)
from .sanitize import (AUTO_ACCEPT_EXTENSIONS, IMAGE_EXTENSIONS, MAX_ID_LEN, PP_EXTENSIONS,
                       VOICE_HEADER_BYTES, VOICE_MAX_BYTES, clean_group_id, clean_image_preview,
                       clean_str, safe_filename, sanitize_reply_to)
from .shared import MAX_PP_BYTES, MESSAGE_PORT, _send_framed_tcp, allow_ip_roaming, run_async


class OfferManager:
    """Mengelola state tawaran file masuk/keluar serta konfirmasi `file_result`."""

    def __init__(self, ctx, peers, allow_roaming_fn=None):
        self._ctx = ctx
        self._peers = peers
        self._allow_roaming = allow_roaming_fn or allow_ip_roaming
        self.pending_offers = {}      # transfer_id -> {"event", "status", "ip", "peer_id"}
        self._offered = {}            # transfer_id -> tawaran masuk yang belum dijawab
        self._offer_lock = threading.Lock()
        self.pending_transfers = {}   # transfer_id -> tawaran masuk yang sudah disetujui
        self._results = {}            # transfer_id -> {"event", "ok", "reason", "ip", "peer_id"}
        self._results_lock = threading.Lock()

    def _ip_matches(self, expected_ip: str, actual_ip: str, expected_peer_id, actual_peer_id) -> bool:
        """Cocokkan peer_id + IP; izinkan IP berubah bila peer_id terverifikasi cocok dan roaming aktif."""
        if expected_peer_id is not None and actual_peer_id != expected_peer_id:
            return False
        if expected_ip == actual_ip:
            return True
        return expected_peer_id is not None and bool(self._allow_roaming())

    def _sender_in_group(self, sender_id: str, group_id: str) -> bool:
        lookup = self._ctx.group_lookup
        if not group_id or lookup is None:
            return False
        try:
            info = lookup(group_id)
        except Exception as _exc:
            userdata.log_ignored("_sender_in_group", _exc)
            return False
        return bool(info) and sender_id in (info.get("members") or ())

    def on_file_offer(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        if not sender_id:
            userdata.log(f"[WARN] File offer from {addr[0]} has no sender id, ignored.")
            return
        is_group = bool(packet.get("is_group", False))
        group_id = ""
        if is_group:
            group_id = clean_group_id(packet.get("group_id"))
            if not self._sender_in_group(sender_id, group_id):
                userdata.log(f"[WARN] Group file offer from {addr[0]} ignored: unknown group or the sender is not a member.")
                return
        transfer_id = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not transfer_id:
            userdata.log(f"[WARN] File offer from {addr[0]} has no transfer_id, ignored.")
            return
        try:
            filesize = int(packet.get("size", 0))
        except (TypeError, ValueError):
            userdata.log(f"[WARN] File offer from {addr[0]} has an invalid size, ignored.")
            return
        if filesize < 0:
            userdata.log(f"[WARN] File offer from {addr[0]} has a negative size, ignored.")
            return
        is_pp = bool(packet.get("is_pp", False))
        is_voicenote = bool(packet.get("is_voicenote", False))
        name = safe_filename(packet.get("name"))
        is_folder = bool(packet.get("is_folder", False))
        file_count = 0
        if is_folder:
            try:
                file_count = int(packet.get("file_count", 0))
            except (TypeError, ValueError):
                file_count = 0
            if is_pp or file_count < 1 or file_count > MAX_FOLDER_FILES:
                userdata.log(f"[WARN] Folder offer from {addr[0]} rejected (invalid file count).")
                reply_ip(addr[0], {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                         sender_id)
                return
        if is_pp:
            if is_group or filesize <= 0 or filesize > MAX_PP_BYTES \
                    or os.path.splitext(name)[1].lower() not in PP_EXTENSIONS:
                userdata.log(f"[WARN] Profile photo from {addr[0]} rejected (invalid size/type).")
                reply_ip(addr[0], {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                         sender_id)
                return
        if is_voicenote:
            if (is_pp or is_folder or filesize <= VOICE_HEADER_BYTES or filesize > VOICE_MAX_BYTES
                    or os.path.splitext(name)[1].lower() != ".wav"):
                userdata.log(f"[WARN] Voice message from {addr[0]} rejected (invalid size/type).")
                reply_ip(addr[0], {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                         sender_id)
                return
        ext = os.path.splitext(name)[1].lower()
        preview = ""
        if not is_folder and not is_pp and ext in IMAGE_EXTENSIONS:
            preview = clean_image_preview(packet.get("image_preview"))
        reply_to = None if is_pp else sanitize_reply_to(packet.get("reply_to"))
        max_size_bytes = configreader.max_auto_download_mb * 1024 * 1024
        if not self.remember_offer(transfer_id, filesize, is_pp, sender_id, is_group, group_id, addr[0],
                                   name=name, is_folder=is_folder, file_count=file_count,
                                   is_voicenote=is_voicenote, image_preview=preview, reply_to=reply_to):
            userdata.log(f"[WARN] Too many pending file offers from {addr[0]}, new offer rejected.")
            reply_ip(addr[0], {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                     sender_id)
            return

        peer_info = self._peers.get(sender_id) if hasattr(self._peers, "get") else None
        allow_pp = is_pp and peer_info is not None and not peer_info.get("blocked")
        if not is_folder and (allow_pp or (auto_accept_safe_files_enabled() and filesize <= max_size_bytes
                                           and (ext in AUTO_ACCEPT_EXTENSIONS or is_voicenote))):
            save_path = default_save_path(sender_id, name, is_pp, is_voicenote)
            if not is_pp:
                save_path = userdata.unique_path(save_path)
            self.accept_file_offer(sender_id, transfer_id, save_path, auto=True)
        else:
            callback = self._ctx.callbacks.on_file_offer
            if callback:
                callback(sender_id, {**packet, "name": name, "size": filesize, "image_preview": preview,
                                     "reply_to": reply_to,
                                     "is_folder": is_folder, "file_count": file_count,
                                     "approval_timeout": clamp_approval_timeout(packet.get("approval_timeout"))})

    def answer_offer(self, packet, addr, status: str):
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        ev = None
        with self._offer_lock:
            offer = self.pending_offers.get(tid)
            if offer and self._ip_matches(offer.get("ip", ""), addr[0], offer.get("peer_id"), packet.get("id")):
                offer["status"] = status
                ev = offer["event"]
        if ev is not None:
            ev.set()

    def on_file_accept(self, packet, addr):
        self.answer_offer(packet, addr, "accepted")

    def on_file_reject(self, packet, addr):
        self.answer_offer(packet, addr, "rejected")

    def on_file_request(self, packet, addr):
        transfer_id = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        peer_id = packet.get("id")
        if not transfer_id or not isinstance(peer_id, str):
            userdata.log(f"[WARN] file_request without a valid transfer_id/id from {addr[0]}, ignored.")
            return
        userdata.log(f"[INFO] file_request received from {peer_id!r} ({addr[0]}) for transfer {transfer_id}")
        callback = self._ctx.callbacks.on_file_request
        if callback:
            try:
                callback({"id": peer_id, "transfer_id": transfer_id})
            except Exception as e:
                userdata.log_exception("Callback on_file_request error", e, "ERROR")

    def request_file(self, peer_id: str, transfer_id: str) -> bool:
        peer = self._peers.get(peer_id)
        ip = self._peers.reachable_ip(peer_id) if peer is not None else None
        if ip is None:
            userdata.log(f"[WARN] request_file: peer {peer_id!r} is unknown or has no valid IP.")
            return False
        userdata.log(f"[INFO] request_file: requesting transfer {transfer_id} from {peer_id!r} ({ip})")
        reply_ip(ip, {"type": "file_request", "id": self._ctx.my_id, "transfer_id": transfer_id}, peer_id)
        return True

    def register_result(self, transfer_id: str, ip: str, peer_id):
        with self._results_lock:
            self._results[transfer_id] = {"event": threading.Event(), "ok": None, "reason": "",
                                          "ip": ip, "peer_id": peer_id}

    def drop_result(self, transfer_id: str):
        with self._results_lock:
            self._results.pop(transfer_id, None)

    def await_result(self, transfer_id: str, timeout: float = RESULT_TIMEOUT):
        with self._results_lock:
            entry = self._results.get(transfer_id)
        if entry is None:
            return None, "not registered"
        entry["event"].wait(timeout)
        with self._results_lock:
            return entry["ok"], entry["reason"]

    def on_file_result(self, packet, addr):
        transfer_id = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        with self._results_lock:
            entry = self._results.get(transfer_id)
            if entry is None or not self._ip_matches(entry["ip"], addr[0], entry["peer_id"], packet.get("id")):
                return
            entry["ok"] = bool(packet.get("ok"))
            entry["reason"] = clean_str(packet.get("reason"), 40)
        entry["event"].set()

    def send_result(self, sender_id: str, ip: str, transfer_id: str, ok: bool, reason: str = ""):
        payload = {"type": "file_result", "id": self._ctx.my_id, "transfer_id": transfer_id, "ok": bool(ok)}
        if reason:
            payload["reason"] = reason

        def worker():
            for attempt in range(RESULT_SEND_ATTEMPTS):
                if _send_framed_tcp(ip, MESSAGE_PORT, payload, 5.0, sender_id):
                    return
                if attempt + 1 < RESULT_SEND_ATTEMPTS and self._ctx.wait(RESULT_RETRY_DELAY):
                    return
            userdata.log(f"[WARN] The result of transfer {transfer_id} could not be sent to {ip}.")
        run_async(worker)

    def confirm_result(self, transfer_id: str, target_ip: str) -> str:
        ok, reason = self.await_result(transfer_id)
        if ok:
            return "done"
        if ok is None:
            userdata.log(f"[WARN] No confirmation from {target_ip} for transfer {transfer_id} "
                         f"within {RESULT_TIMEOUT:.0f} seconds; treated as failed.")
        else:
            userdata.log(f"[WARN] Receiver {target_ip} reported that transfer {transfer_id} failed ({reason or 'no reason given'}).")
        return "failed"

    def purge_locked(self, now: float):
        for tid in [t for t, o in self._offered.items() if now - o["t"] > OFFER_TTL]:
            self._offered.pop(tid, None)
        for tid in [t for t, o in self.pending_transfers.items() if now - o["t"] > TRANSFER_TTL]:
            old = self.pending_transfers.pop(tid, None)
            if old and old.get("is_folder"):
                try:
                    os.rmdir(old["path"])
                except OSError as _exc:
                    userdata.log_ignored("_purge_locked", _exc)

    def remember_offer(self, transfer_id: str, size: int, is_pp: bool, sender_id: str,
                       is_group: bool, group_id: str, ip: str, name: str = "",
                       is_folder: bool = False, file_count: int = 0, is_voicenote: bool = False,
                       image_preview: str = "", reply_to=None) -> bool:
        now = time.monotonic()
        with self._offer_lock:
            self.purge_locked(now)
            if transfer_id in self._offered or transfer_id in self.pending_transfers:
                return False
            if len(self._offered) >= MAX_OFFERS_TOTAL:
                return False
            if sum(1 for o in self._offered.values() if o["sender_id"] == sender_id) >= MAX_OFFERS_PER_SENDER:
                return False
            self._offered[transfer_id] = {"size": size, "is_pp": is_pp, "t": now, "ip": ip,
                                          "sender_id": sender_id, "is_group": is_group, "group_id": group_id,
                                          "name": name, "is_folder": is_folder, "count": file_count,
                                          "is_voicenote": is_voicenote, "image_preview": image_preview,
                                          "reply_to": reply_to}
        return True

    def accept_file_offer(self, peer_id: str, transfer_id: str, save_path: str,
                          auto: bool = False, claim_unique: bool = False):
        now = time.monotonic()
        with self._offer_lock:
            existing = self._offered.get(transfer_id)
            if existing is None or (peer_id and existing["sender_id"] != peer_id):
                offer = None
            else:
                offer = self._offered.pop(transfer_id, None)
        if offer is None:
            userdata.log(f"[WARN] Accepting offer {transfer_id!r} cancelled: the offer is unknown or has expired.")
            return None
        if offer.get("is_folder"):
            try:
                save_path = claim_unique_dir(save_path)
            except OSError as e:
                userdata.log(f"[WARN] The destination folder could not be created ({type(e).__name__}: {e}), folder offer rejected.")
                reply_ip(offer["ip"], {"type": "file_reject", "id": self._ctx.my_id,
                                       "transfer_id": transfer_id}, offer["sender_id"])
                return None
        with self._offer_lock:
            self.pending_transfers[transfer_id] = {
                "path": save_path, "size": offer["size"], "is_pp": offer["is_pp"], "auto": auto,
                "claim_unique": bool(claim_unique),
                "sender_id": offer["sender_id"], "is_group": offer["is_group"],
                "group_id": offer["group_id"], "ip": offer["ip"], "t": now,
                "name": offer.get("name", ""), "is_folder": offer.get("is_folder", False),
                "count": offer.get("count", 0), "is_voicenote": offer.get("is_voicenote", False),
                "image_preview": offer.get("image_preview", ""),
                "reply_to": offer.get("reply_to"),
            }
        reply_ip(offer["ip"], {"type": "file_accept", "id": self._ctx.my_id, "transfer_id": transfer_id},
                 offer["sender_id"])
        return save_path

    def reject_file_offer(self, peer_id: str, transfer_id: str):
        with self._offer_lock:
            existing = self._offered.get(transfer_id)
            if existing is None or (peer_id and existing["sender_id"] != peer_id):
                offer = None
            else:
                offer = self._offered.pop(transfer_id, None)
        ip = offer["ip"] if offer else None
        if ip:
            reply_ip(ip, {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                     offer["sender_id"])

    def has_pending_from(self, ip: str) -> bool:
        with self._offer_lock:
            self.purge_locked(time.monotonic())
            if any(o["ip"] == ip for o in self.pending_transfers.values()):
                return True
            if not self._allow_roaming():
                return False
            senders = {o["sender_id"] for o in self.pending_transfers.values() if o.get("sender_id")}
        getter = getattr(self._peers, "get", None)
        if getter is None:
            return False
        for sid in senders:
            info = getter(sid)
            if info and not info.get("blocked") and info.get("ip") == ip:
                return True
        return False

    def pop_matching_transfer(self, transfer_id: str, ip: str, filesize: int, is_pp: bool,
                              sender_id: str, authed_id: str, is_folder: bool, is_voicenote: bool):
        """Ambil transfer yang cocok dengan header, atau None bila tidak valid."""
        with self._offer_lock:
            entry = self.pending_transfers.get(transfer_id) if transfer_id else None
            if entry is None:
                userdata.log(f"[WARN] File data from {ip} has no approved offer, connection rejected.")
                return None
            if (not self._ip_matches(entry["ip"], ip, entry["sender_id"], authed_id)
                    or filesize != entry["size"] or is_pp != entry["is_pp"]
                    or sender_id != entry["sender_id"] or sender_id != authed_id
                    or bool(is_folder) != bool(entry.get("is_folder"))
                    or bool(is_voicenote) != bool(entry.get("is_voicenote"))):
                userdata.log(f"[WARN] File header from {ip} does not match its offer, connection rejected.")
                return None
            return self.pending_transfers.pop(transfer_id, None)
