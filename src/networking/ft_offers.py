import os
import socket
import threading
import time

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from data import userdata as userdata

from .folder import MAX_FOLDER_FILES
from .ft_helpers import (BRIEF_PROBE_TIMEOUT, MAX_OFFERS_PER_SENDER, MAX_OFFERS_TOTAL, OFFER_TTL,
                         RESULT_RETRY_DELAY, RESULT_SEND_ATTEMPTS, RESULT_TIMEOUT,
                         TRANSFER_TTL, auto_accept_safe_files_enabled, auto_resume_brief_enabled,
                         auto_resume_long_enabled, claim_unique_dir, clamp_approval_timeout,
                         default_save_path, reply_ip)
from .sanitize import (AUTO_ACCEPT_EXTENSIONS, IMAGE_EXTENSIONS, MAX_ID_LEN, PP_EXTENSIONS,
                       VOICE_HEADER_BYTES, VOICE_MAX_BYTES, clean_group_id, clean_image_preview,
                       clean_str, safe_filename, sanitize_reply_to)
from .shared import MAX_PP_BYTES, MESSAGE_PORT, _send_framed_tcp, allow_ip_roaming, run_async


class OfferManager:

    def __init__(self, ctx, peers, allow_roaming_fn=None, resume_store=None, emit_progress_fn=None):
        self._ctx = ctx
        self._peers = peers
        self._allow_roaming = allow_roaming_fn or allow_ip_roaming
        self._resume_store = resume_store
        self._emit_progress = emit_progress_fn
        self.pending_offers = {}
        self._offered = {}
        self._offer_lock = threading.Lock()
        self.pending_transfers = {}
        self._results = {}
        self._results_lock = threading.Lock()
        self._probe_waiters = {}
        self._probe_lock = threading.Lock()
        self._brief_waiters = {}
        self._brief_lock = threading.Lock()
        self._active_receives = set()
        self._active_recv_lock = threading.Lock()
        self._on_resume_req = None
        self._ctrl_lock = threading.Lock()
        self._active_sockets = {}
        self._control_actions = {}
        self._status_waiters = {}
        self._status_lock = threading.Lock()

    def _ip_matches(self, expected_ip: str, actual_ip: str, expected_peer_id, actual_peer_id) -> bool:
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
        incognito_id = ""
        if not is_pp and not is_group:
            raw_incog = clean_str(packet.get("incognito_id"), 48)
            if raw_incog:
                lookup = getattr(self._ctx, "incognito_lookup", None)
                if not (callable(lookup) and lookup(raw_incog, sender_id)):
                    userdata.log(f"[WARN] Incognito file offer from {addr[0]} ignored: no active matching incognito session.")
                    reply_ip(addr[0], {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                             sender_id)
                    return
                incognito_id = raw_incog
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
        if not is_pp and not is_voicenote and not is_folder and configreader.get_block_executable_files():
            from .sanitize import is_executable_name
            if is_executable_name(name):
                from core import security_events
                userdata.log(f"[SECURITY] Blocked executable file offer {name!r} from {addr[0]}.")
                security_events.emit("TRANSFER", "blocked_executable_offer", f"Rejected {name} from {addr[0]}", "ALERT")
                reply_ip(addr[0], {"type": "file_reject", "id": self._ctx.my_id, "transfer_id": transfer_id},
                         sender_id)
                return
        preview = ""
        if not is_folder and not is_pp and ext in IMAGE_EXTENSIONS:
            preview = clean_image_preview(packet.get("image_preview"))
        reply_to = None if is_pp else sanitize_reply_to(packet.get("reply_to"))
        max_size_bytes = configreader.max_auto_download_mb * 1024 * 1024
        if not self.remember_offer(transfer_id, filesize, is_pp, sender_id, is_group, group_id, addr[0],
                                   name=name, is_folder=is_folder, file_count=file_count,
                                   is_voicenote=is_voicenote, image_preview=preview, reply_to=reply_to,
                                   incognito_id=incognito_id):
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
                                     "reply_to": reply_to, "incognito_id": incognito_id,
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
            if old and old.get("is_folder") and not old.get("resume"):
                try:
                    os.rmdir(old["path"])
                except OSError as _exc:
                    userdata.log_ignored("_purge_locked", _exc)

    def remember_offer(self, transfer_id: str, size: int, is_pp: bool, sender_id: str,
                       is_group: bool, group_id: str, ip: str, name: str = "",
                       is_folder: bool = False, file_count: int = 0, is_voicenote: bool = False,
                       image_preview: str = "", reply_to=None, incognito_id: str = "") -> bool:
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
                                          "reply_to": reply_to, "incognito_id": incognito_id}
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
                "incognito_id": offer.get("incognito_id", ""),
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

    def set_resume_request_handler(self, fn):
        self._on_resume_req = fn

    def mark_receive_active(self, transfer_id: str):
        if transfer_id:
            with self._active_recv_lock:
                self._active_receives.add(transfer_id)

    def unmark_receive_active(self, transfer_id: str):
        if transfer_id:
            with self._active_recv_lock:
                self._active_receives.discard(transfer_id)

    def is_receive_active(self, transfer_id: str) -> bool:
        if not transfer_id:
            return False
        with self._active_recv_lock:
            return transfer_id in self._active_receives

    def register_brief_recv_waiter(self, transfer_id: str) -> threading.Event:
        ev = threading.Event()
        with self._brief_lock:
            self._brief_waiters[transfer_id] = ev
        return ev

    def wake_brief_recv_waiter(self, transfer_id: str) -> bool:
        with self._brief_lock:
            ev = self._brief_waiters.pop(transfer_id, None)
        if ev is not None:
            ev.set()
            return True
        return False

    def drop_brief_recv_waiter(self, transfer_id: str, ev: threading.Event):
        with self._brief_lock:
            if self._brief_waiters.get(transfer_id) is ev:
                self._brief_waiters.pop(transfer_id, None)

    def _checkpoint_to_wire(self, checkpoint: dict, transfer_id: str, trigger: str = "manual") -> dict:
        if checkpoint.get("is_folder"):
            return {
                "type": "file_resume_req",
                "id": self._ctx.my_id,
                "transfer_id": transfer_id,
                "is_folder": True,
                "folder_done": dict(checkpoint.get("folder_done") or {}),
                "partial_rel": str(checkpoint.get("partial_rel") or ""),
                "partial_offset": int(checkpoint.get("partial_offset") or 0),
                "partial_fp": str(checkpoint.get("partial_fp") or ""),
                "trigger": trigger,
            }
        return {
            "type": "file_resume_req",
            "id": self._ctx.my_id,
            "transfer_id": transfer_id,
            "is_folder": False,
            "offset": int(checkpoint.get("offset") or 0),
            "fp": str(checkpoint.get("fp") or ""),
            "trigger": trigger,
        }

    @staticmethod
    def _parse_checkpoint_from_packet(packet: dict) -> dict:
        trigger = clean_str(packet.get("trigger"), 16)
        if trigger not in ("brief", "long", "manual"):
            trigger = "manual"
        is_folder = bool(packet.get("is_folder", False))
        if is_folder:
            raw_done = packet.get("folder_done")
            folder_done = {}
            if isinstance(raw_done, dict):
                for k, v in raw_done.items():
                    if len(folder_done) >= MAX_FOLDER_FILES:
                        break
                    if not isinstance(k, str) or not k or len(k) > 1024:
                        continue
                    try:
                        sz = int(v)
                    except (TypeError, ValueError):
                        continue
                    if sz >= 0:
                        folder_done[k] = sz
            try:
                poff = max(0, int(packet.get("partial_offset") or 0))
            except (TypeError, ValueError):
                poff = 0
            return {
                "is_folder": True,
                "folder_done": folder_done,
                "partial_rel": clean_str(packet.get("partial_rel"), 1024),
                "partial_offset": poff,
                "partial_fp": clean_str(packet.get("partial_fp"), 64),
                "trigger": trigger,
            }
        try:
            off = max(0, int(packet.get("offset") or 0))
        except (TypeError, ValueError):
            off = 0
        return {
            "is_folder": False,
            "offset": off,
            "fp": clean_str(packet.get("fp"), 64),
            "trigger": trigger,
        }

    def arm_resume_transfer(self, entry: dict, checkpoint: dict, ip_override: str = None):
        tid = entry["transfer_id"]
        sender_id = entry["peer_id"]
        cur_ip = ip_override
        if not cur_ip and hasattr(self._peers, "reachable_ip"):
            cur_ip = self._peers.reachable_ip(sender_id)
        if not cur_ip:
            cur_ip = entry.get("ip", "")
        with self._offer_lock:
            self.pending_transfers[tid] = {
                "path": entry["save_path"],
                "size": int(entry.get("size") or 0),
                "is_pp": False,
                "auto": bool(entry.get("auto", False)),
                "claim_unique": bool(entry.get("claim_unique", False)),
                "sender_id": sender_id,
                "is_group": bool(entry.get("is_group", False)),
                "group_id": entry.get("group_id", ""),
                "ip": cur_ip,
                "t": time.monotonic(),
                "name": entry.get("name", ""),
                "is_folder": bool(entry.get("is_folder", False)),
                "count": int(entry.get("count") or 0),
                "is_voicenote": bool(entry.get("is_voicenote", False)),
                "image_preview": "",
                "reply_to": None,
                "incognito_id": entry.get("incognito_id", ""),
                "resume": True,
                "checkpoint": checkpoint,
            }

    def _emit_resume_waiting(self, entry: dict, done_bytes: int):
        if not self._emit_progress:
            return
        self._emit_progress(
            transfer_id=entry["transfer_id"],
            direction="receive",
            state="waiting",
            done=int(done_bytes or 0),
            total=int(entry.get("size") or 0),
            name=entry.get("name") or os.path.basename(entry.get("save_path", "")),
            peer_id=entry["peer_id"],
            is_group=bool(entry.get("is_group", False)),
            group_id=entry.get("group_id", ""),
            incognito_id=entry.get("incognito_id", ""),
            path=entry.get("save_path", ""),
            is_folder=bool(entry.get("is_folder", False)),
            is_voicenote=bool(entry.get("is_voicenote", False)),
        )

    def send_resume_probe(self, peer_id: str, ip: str, transfer_id: str, size: int,
                          is_folder: bool, trigger: str = "brief",
                          timeout: float = BRIEF_PROBE_TIMEOUT):
        key = (transfer_id, peer_id)
        waiter = {"event": threading.Event(), "checkpoint": None, "nack": None, "ip": ip}
        with self._probe_lock:
            self._probe_waiters[key] = waiter
        try:
            payload = {
                "type": "file_resume_probe",
                "id": self._ctx.my_id,
                "transfer_id": transfer_id,
                "size": int(size),
                "is_folder": bool(is_folder),
                "trigger": trigger,
            }
            if not _send_framed_tcp(ip, MESSAGE_PORT, payload, timeout=5.0, peer_id=peer_id):
                return "timeout", None
            waiter["event"].wait(timeout=timeout)
            if waiter["checkpoint"] is not None:
                return "ok", waiter["checkpoint"]
            if waiter["nack"] is not None:
                return "nack", waiter["nack"]
            return "timeout", None
        finally:
            with self._probe_lock:
                if self._probe_waiters.get(key) is waiter:
                    self._probe_waiters.pop(key, None)

    def on_file_resume_probe(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not sender_id or not tid:
            return
        try:
            size = int(packet.get("size", -1))
        except (TypeError, ValueError):
            size = -1
        is_folder = bool(packet.get("is_folder", False))
        trigger = clean_str(packet.get("trigger"), 16)
        if trigger not in ("brief", "long", "manual"):
            trigger = "manual"

        def _nack(reason: str):
            reply_ip(addr[0], {
                "type": "file_resume_nack",
                "id": self._ctx.my_id,
                "transfer_id": tid,
                "reason": reason,
            }, sender_id)

        if self.is_receive_active(tid):
            _nack("busy")
            return

        with self._offer_lock:
            armed = self.pending_transfers.get(tid)
            if (armed and armed.get("resume") and armed.get("sender_id") == sender_id
                    and int(armed.get("size", -1)) == size
                    and bool(armed.get("is_folder")) == is_folder):
                cp = armed.get("checkpoint")
            else:
                cp = None
        if cp is not None:
            reply_ip(addr[0], self._checkpoint_to_wire(cp, tid, trigger=trigger), sender_id)
            return

        if self._resume_store is None:
            _nack("no_state")
            return

        hist = self._lookup_history(sender_id, tid)
        if hist is not None:
            if hist.get("state") == "cancelled":
                _nack("cancelled")
                return
            if hist.get("state") == "paused" and hist.get("by_self"):
                _nack("paused_by_peer")
                return
            if hist.get("state") == "paused" and trigger in ("brief", "long"):
                _nack("paused")
                return

        if trigger == "brief" and not auto_resume_brief_enabled():
            _nack("disabled")
            return
        if trigger == "long" and not auto_resume_long_enabled():
            _nack("disabled")
            return

        entry, checkpoint = self._resume_store.build_receive_checkpoint(tid, sender_id)
        if (entry is None or int(entry.get("size", -1)) != size
                or bool(entry.get("is_folder")) != is_folder):
            _nack("no_state")
            return

        if entry.get("paused"):
            if entry.get("paused_by") == "me":
                _nack("paused_by_peer")
                return
            if trigger in ("brief", "long"):
                _nack("paused")
                return
            self._resume_store.set_paused("receive", tid, sender_id, False)
            self.clear_control_action(tid, sender_id)

        self.wake_brief_recv_waiter(tid)
        self.arm_resume_transfer(entry, checkpoint, ip_override=addr[0])
        if trigger != "brief":
            self._emit_resume_waiting(entry, checkpoint.get("done_bytes", 0))
        reply_ip(addr[0], self._checkpoint_to_wire(checkpoint, tid, trigger=trigger), sender_id)

    def on_file_resume_req(self, packet, addr):
        peer_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not peer_id or not tid:
            return
        checkpoint = self._parse_checkpoint_from_packet(packet)
        key = (tid, peer_id)
        waiter = None
        with self._probe_lock:
            cand = self._probe_waiters.get(key)
            if cand is not None and self._ip_matches(cand.get("ip", ""), addr[0], peer_id, peer_id):
                cand["checkpoint"] = checkpoint
                waiter = cand
        if waiter is not None:
            waiter["event"].set()
            return
        handler = self._on_resume_req
        if handler is not None:
            handler(peer_id, addr[0], tid, checkpoint)

    def on_file_resume_nack(self, packet, addr):
        peer_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not peer_id or not tid:
            return
        reason = clean_str(packet.get("reason"), 32) or "rejected"
        key = (tid, peer_id)
        waiter = None
        with self._probe_lock:
            cand = self._probe_waiters.get(key)
            if cand is not None:
                cand["nack"] = reason
                waiter = cand
        if waiter is not None:
            waiter["event"].set()
            return
        if reason == "cancelled":
            self.apply_remote_cancel(peer_id, tid)
        elif reason == "paused_by_peer":
            self.apply_remote_pause(peer_id, tid)

    def initiate_receive_resume(self, peer_id: str, transfer_id: str, trigger: str = "manual") -> bool:
        if self._resume_store is None or not peer_id or not transfer_id:
            return False
        if self.is_receive_active(transfer_id):
            return False
        ip = self._peers.reachable_ip(peer_id) if hasattr(self._peers, "reachable_ip") else None
        if not ip:
            return False
        entry, checkpoint = self._resume_store.build_receive_checkpoint(transfer_id, peer_id)
        if entry is None or checkpoint is None:
            return False
        if entry.get("paused"):
            if entry.get("paused_by") == "peer":
                return False
            if trigger != "manual":
                return False
            self._resume_store.set_paused("receive", transfer_id, peer_id, False)
        self.clear_control_action(transfer_id, peer_id)
        self.wake_brief_recv_waiter(transfer_id)
        self.arm_resume_transfer(entry, checkpoint, ip_override=ip)
        self._emit_resume_waiting(entry, checkpoint.get("done_bytes", 0))
        reply_ip(ip, self._checkpoint_to_wire(checkpoint, transfer_id, trigger=trigger), peer_id)
        return True

    def register_socket(self, transfer_id: str, peer_id: str, sock: socket.socket):
        if not transfer_id or sock is None:
            return
        key = (transfer_id, peer_id or "")
        with self._ctrl_lock:
            self._active_sockets.setdefault(key, set()).add(sock)

    def unregister_socket(self, transfer_id: str, peer_id: str, sock: socket.socket):
        if not transfer_id or sock is None:
            return
        key = (transfer_id, peer_id or "")
        with self._ctrl_lock:
            s = self._active_sockets.get(key)
            if s is not None:
                s.discard(sock)
                if not s:
                    self._active_sockets.pop(key, None)

    def get_control_action(self, transfer_id: str, peer_id: str = ""):
        if not transfer_id:
            return None
        with self._ctrl_lock:
            act = self._control_actions.get((transfer_id, peer_id or ""))
            if act is not None:
                return dict(act)
            act = self._control_actions.get((transfer_id, ""))
            return dict(act) if act is not None else None

    def clear_control_action(self, transfer_id: str, peer_id: str = ""):
        if not transfer_id:
            return
        with self._ctrl_lock:
            self._control_actions.pop((transfer_id, peer_id or ""), None)
            self._control_actions.pop((transfer_id, ""), None)

    def _abort_sockets(self, transfer_id: str, peer_id: str = ""):
        to_close = []
        with self._ctrl_lock:
            for (tid, pid), socks in list(self._active_sockets.items()):
                if tid != transfer_id:
                    continue
                if peer_id and pid and pid != peer_id:
                    continue
                to_close.extend(socks)
        for sock in to_close:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                _log_handled("[FT_OFFERS] _abort_sockets | Socket shutdown failed")
            try:
                sock.close()
            except OSError:
                _log_handled("[FT_OFFERS] _abort_sockets | Socket close failed")

    def set_control_action(self, transfer_id: str, action: str, by: str, peer_id: str = ""):
        if not transfer_id:
            return
        with self._ctrl_lock:
            self._control_actions[(transfer_id, peer_id or "")] = {"action": action, "by": by}
        self.wake_brief_recv_waiter(transfer_id)
        with self._probe_lock:
            for (tid, pid), w in list(self._probe_waiters.items()):
                if tid == transfer_id and (not peer_id or pid == peer_id):
                    w["nack"] = action
                    w["event"].set()
        if action == "cancel":
            ev = None
            with self._offer_lock:
                po = self.pending_offers.get(transfer_id)
                if po is not None and (not peer_id or po.get("peer_id") == peer_id):
                    po["status"] = "cancelled"
                    ev = po["event"]
                self._offered.pop(transfer_id, None)
                self.pending_transfers.pop(transfer_id, None)
            if ev is not None:
                ev.set()
        else:
            with self._offer_lock:
                self.pending_transfers.pop(transfer_id, None)
        self._abort_sockets(transfer_id, peer_id)

    def pause_transfer(self, transfer_id: str, peer_ids: list, direction: str) -> bool:
        if not transfer_id:
            return False
        pids = [p for p in (peer_ids or ()) if p]
        target_key = pids[0] if len(pids) == 1 else ""
        self.set_control_action(transfer_id, "pause", by="me", peer_id=target_key)
        if self._resume_store is not None:
            for pid in pids:
                self._resume_store.set_paused(direction, transfer_id, pid, True, paused_by="me")
        for pid in pids:
            ip = self._peers.reachable_ip(pid) if hasattr(self._peers, "reachable_ip") else None
            if ip:
                reply_ip(ip, {"type": "file_pause", "id": self._ctx.my_id, "transfer_id": transfer_id}, pid)
        return True

    def cancel_transfer(self, transfer_id: str, peer_ids: list, direction: str) -> bool:
        if not transfer_id:
            return False
        pids = [p for p in (peer_ids or ()) if p]
        target_key = pids[0] if len(pids) == 1 else ""
        self.set_control_action(transfer_id, "cancel", by="me", peer_id=target_key)
        if self._resume_store is not None:
            if direction == "receive":
                self._resume_store.remove_all_for_transfer(
                    "receive", transfer_id, cleanup_files=True, remove_folder_root=True,
                )
            else:
                self._resume_store.remove_all_for_transfer("send", transfer_id, cleanup_files=False)
        for pid in pids:
            ip = self._peers.reachable_ip(pid) if hasattr(self._peers, "reachable_ip") else None
            if ip:
                reply_ip(ip, {"type": "file_cancel", "id": self._ctx.my_id, "transfer_id": transfer_id}, pid)
        return True

    def cancel_incognito_transfers(self, incognito_id: str):
        if not incognito_id:
            return
        tids = set()
        with self._offer_lock:
            for tid, o in list(self._offered.items()):
                if o.get("incognito_id") == incognito_id:
                    tids.add((tid, o.get("sender_id") or "", "receive"))
                    self._offered.pop(tid, None)
            for tid, o in list(self.pending_transfers.items()):
                if o.get("incognito_id") == incognito_id:
                    tids.add((tid, o.get("sender_id") or "", "receive"))
                    self.pending_transfers.pop(tid, None)
        if self._resume_store is not None:
            with self._resume_store._lock:
                for entry in list(self._resume_store._entries.values()):
                    if entry.get("incognito_id") == incognito_id:
                        tids.add((entry.get("transfer_id") or "", entry.get("peer_id") or "",
                                  entry.get("direction") or "receive"))
        for tid, pid, direction in tids:
            if tid:
                self.cancel_transfer(tid, [pid] if pid else [], direction)

    def apply_remote_pause(self, peer_id: str, transfer_id: str):
        self.set_control_action(transfer_id, "pause", by="peer", peer_id=peer_id)
        entry = None
        direction = None
        if self._resume_store is not None:
            if self._resume_store.set_paused("receive", transfer_id, peer_id, True, paused_by="peer"):
                entry = self._resume_store.get("receive", transfer_id, peer_id)
                direction = "receive"
            if self._resume_store.set_paused("send", transfer_id, peer_id, True, paused_by="peer"):
                if entry is None:
                    entry = self._resume_store.get("send", transfer_id, peer_id)
                    direction = "send"
        if self._emit_progress:
            ev = dict(
                transfer_id=transfer_id,
                direction=direction or "receive",
                state="paused",
                paused_by="peer",
                peer_id=peer_id,
                done=None,
            )
            if entry is not None:
                ev["is_group"] = bool(entry.get("is_group", False))
                ev["group_id"] = entry.get("group_id", "")
                ev["incognito_id"] = entry.get("incognito_id", "")
                ev["total"] = int(entry.get("size") or 0)
                if entry.get("received") is not None:
                    ev["done"] = int(entry["received"])
            self._emit_progress(**ev)

    def apply_remote_cancel(self, peer_id: str, transfer_id: str):
        self.set_control_action(transfer_id, "cancel", by="peer", peer_id=peer_id)
        entry = None
        direction = None
        if self._resume_store is not None:
            recv_e = self._resume_store.get("receive", transfer_id, peer_id)
            if recv_e is not None:
                entry = recv_e
                direction = "receive"
                self._resume_store.remove(
                    "receive", transfer_id, peer_id, cleanup_files=True, remove_folder_root=True,
                )
            send_e = self._resume_store.get("send", transfer_id, peer_id)
            if send_e is not None:
                if entry is None:
                    entry = send_e
                    direction = "send"
                self._resume_store.remove("send", transfer_id, peer_id, cleanup_files=False)
        if self._emit_progress:
            ev = dict(
                transfer_id=transfer_id,
                direction=direction or "receive",
                state="cancelled",
                cancelled_by="peer",
                peer_id=peer_id,
                done=0,
            )
            if entry is not None:
                ev["is_group"] = bool(entry.get("is_group", False))
                ev["group_id"] = entry.get("group_id", "")
                ev["incognito_id"] = entry.get("incognito_id", "")
                ev["total"] = int(entry.get("size") or 0)
            self._emit_progress(**ev)

    def on_file_pause(self, packet, addr):
        peer_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not peer_id or not tid:
            return
        userdata.log(f"[INFO] file_pause received from {peer_id!r} ({addr[0]}) for transfer {tid}")
        self.apply_remote_pause(peer_id, tid)

    def on_file_cancel(self, packet, addr):
        peer_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not peer_id or not tid:
            return
        userdata.log(f"[INFO] file_cancel received from {peer_id!r} ({addr[0]}) for transfer {tid}")
        self.apply_remote_cancel(peer_id, tid)

    def _lookup_history(self, peer_id: str, transfer_id: str):
        fn = getattr(self._ctx, "file_history_lookup", None)
        if not callable(fn):
            return None
        try:
            res = fn(peer_id, transfer_id)
            return res if isinstance(res, dict) else None
        except Exception as exc:
            userdata.log_ignored("OfferManager._lookup_history", exc)
            return None

    def query_transfer_status(self, peer_id: str, transfer_id: str, timeout: float = 3.0):
        if not peer_id or not transfer_id:
            return None
        ip = self._peers.reachable_ip(peer_id) if hasattr(self._peers, "reachable_ip") else None
        if not ip:
            return None
        key = (transfer_id, peer_id)
        waiter = {"event": threading.Event(), "reply": None}
        with self._status_lock:
            self._status_waiters[key] = waiter
        try:
            payload = {
                "type": "file_status_query",
                "id": self._ctx.my_id,
                "transfer_id": transfer_id,
            }
            if not _send_framed_tcp(ip, MESSAGE_PORT, payload, timeout=5.0, peer_id=peer_id):
                return None
            waiter["event"].wait(timeout=timeout)
            return waiter["reply"]
        finally:
            with self._status_lock:
                if self._status_waiters.get(key) is waiter:
                    self._status_waiters.pop(key, None)

    def on_file_status_query(self, packet, addr):
        peer_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not peer_id or not tid:
            return
        state = "unknown"
        by_self = False

        ctrl = self.get_control_action(tid, peer_id)
        if ctrl is not None:
            if ctrl.get("action") == "cancel":
                state = "cancelled"
                by_self = (ctrl.get("by") == "me")
            elif ctrl.get("action") == "pause":
                state = "paused"
                by_self = (ctrl.get("by") == "me")

        if state == "unknown":
            hist = self._lookup_history(peer_id, tid)
            if hist is not None:
                h_state = clean_str(hist.get("state"), 24)
                if h_state in ("cancelled", "paused", "done", "active", "failed", "rejected"):
                    state = h_state
                    by_self = bool(hist.get("by_self"))

        if state == "unknown" and self._resume_store is not None:
            for direction in ("receive", "send"):
                entry = self._resume_store.get(direction, tid, peer_id)
                if entry is not None:
                    if entry.get("paused"):
                        state = "paused"
                        by_self = (entry.get("paused_by") == "me")
                    else:
                        state = "failed"
                    break

        reply_ip(addr[0], {
            "type": "file_status_reply",
            "id": self._ctx.my_id,
            "transfer_id": tid,
            "state": state,
            "by_peer": bool(by_self),
        }, peer_id)

    def on_file_status_reply(self, packet, addr):
        peer_id = clean_str(packet.get("id"), MAX_ID_LEN)
        tid = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not peer_id or not tid:
            return
        state = clean_str(packet.get("state"), 24) or "unknown"
        by_peer = bool(packet.get("by_peer", False))
        key = (tid, peer_id)
        waiter = None
        with self._status_lock:
            cand = self._status_waiters.get(key)
            if cand is not None:
                cand["reply"] = {"state": state, "by_peer": by_peer}
                waiter = cand
        if waiter is not None:
            waiter["event"].set()
