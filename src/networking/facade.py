import threading
import time

from data.handled_log import log_handled as _log_handled

from .calls import CallService
from .context import CALLBACK_NAMES, Callbacks, NodeContext
from .discovery import DiscoveryService
from .file_transfer import FileTransferService
from .groups import GroupService
from .incognito import IncognitoService
from .messaging import MessageService
from .peers import PeerRegistry
from .polls import PollService
from .reactions import ReactionService
from .presence import PresenceService
from .cipher import SecureChannel
from .shared import (INVITE_FP_SOURCE, NET_WATCH_INTERVAL, PEERS_FILE, set_channel,
                     check_ports_available, exchange_epk_tcp, force_disable_ephemeral_key, forward_secrecy_strict,
                     get_broadcast_addr, get_local_ip, get_netmask,
                     fingerprint_hex, identity_available, identity_error, is_any_local_lan_ip,
                     is_usable_ip, make_invite_token,
                     my_public_key_b64, parse_fingerprint, parse_invite_token, run_async)

from config import reader as configreader
from data import userdata as userdata


class LANMessenger:
    def __init__(self, username: str, on_peer_found=None, on_peer_left=None,
                 on_message=None, on_file_received=None, **other_callbacks):
        self.callbacks = Callbacks(
            on_peer_found=on_peer_found, on_peer_left=on_peer_left,
            on_message=on_message, on_file_received=on_file_received,
            **other_callbacks,
        )

        local_ip = get_local_ip()
        self.ctx = NodeContext(
            username=username,
            my_id=configreader.my_uuid,
            local_ip=local_ip,
            broadcast_addr=get_broadcast_addr(local_ip, get_netmask(local_ip)),
            callbacks=self.callbacks,
        )

        userdata.ensure_dirs()

        self._lan_mask = None
        self.registry = PeerRegistry(PEERS_FILE)
        self.registry.lan_provider = self._lan_info
        self.registry._presence.all_lan_provider = is_any_local_lan_ip
        self.channel = SecureChannel(
            self.ctx.my_id,
            self.registry,
            strict_fs_fn=forward_secrecy_strict,
            disable_ephemeral_fn=force_disable_ephemeral_key,
        )
        set_channel(self.channel)
        self.files = FileTransferService(self.ctx, self.registry)
        self.discovery = DiscoveryService(self.ctx, self.registry, on_pp_stale=self.files.request_pp_if_stale)
        self.messaging = MessageService(self.ctx, self.registry)
        self.presence = PresenceService(self.ctx, self.registry)
        self.ctx.on_peer_activity = self.presence.note_activity
        self.groups = GroupService(self.ctx, self.registry, self.messaging)
        self.polls = PollService(self.ctx, self.messaging)
        self.reactions = ReactionService(self.ctx, self.messaging)
        self.calls = CallService(self.ctx, self.registry)
        self.incognito = IncognitoService(self.ctx, self.registry)
        self.ctx.incognito_lookup = self.incognito.is_active_with
        self._net_state = None
        self._net_lock = threading.Lock()
        self._net_changed_at = 0.0

        for msg_type, handler in self.files.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.presence.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.groups.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.reactions.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.polls.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.calls.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.incognito.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)



    @property
    def username(self) -> str:
        return self.ctx.username

    @username.setter
    def username(self, value: str):
        self.ctx.username = value

    @property
    def my_id(self):
        return self.ctx.my_id

    @property
    def local_ip(self) -> str:
        return self.ctx.local_ip if is_usable_ip(self.ctx.local_ip) else ""

    @property
    def broadcast_addr(self) -> str:
        return self.ctx.broadcast_addr

    @property
    def peers(self) -> dict:
        return self.registry.peers

    @property
    def peers_lock(self):
        return self.registry.lock

    @property
    def group_lookup(self):
        return self.ctx.group_lookup

    @group_lookup.setter
    def group_lookup(self, fn):
        self.ctx.group_lookup = fn

    @property
    def group_snapshot(self):
        return self.ctx.group_snapshot

    @group_snapshot.setter
    def group_snapshot(self, fn):
        self.ctx.group_snapshot = fn

    @property
    def file_history_lookup(self):
        return self.ctx.file_history_lookup

    @file_history_lookup.setter
    def file_history_lookup(self, fn):
        self.ctx.file_history_lookup = fn

    def start(self) -> list:
        if self.ctx.running:
            return []
        self.ctx.begin()
        errors = check_ports_available()
        if not identity_available() or not self.channel.available():
            errors.append("The Ed25519/X25519 identity is inactive; messages and files CANNOT be "
                          f"encrypted, so nothing will be sent or received: {identity_error()}")
        self._net_state = self._current_ip()
        self.discovery.start()
        self.messaging.start()
        self.files.start()
        self.presence.start()
        self.groups.start()
        self.incognito.start()
        self.ctx.spawn(self._net_watch)
        return errors

    def stop(self):
        try:
            self.incognito.stop()
        except Exception as e:
            userdata.log_exception("ending incognito session failed", e, "WARN")
        try:
            self.calls.stop()
        except Exception as e:
            userdata.log_exception("ending the call failed", e, "WARN")
        try:
            self.discovery.say_goodbye()
        except Exception as e:
            userdata.log_exception("say_goodbye failed", e, "WARN")
        self.ctx.shutdown()
        self.messaging.stop()
        self.groups.stop()
        self.files.stop()
        self.registry.flush()

    def start_call(self, peer_id):
        return self.calls.start_call(peer_id)

    def accept_call(self, call_id):
        return self.calls.accept_call(call_id)

    def reject_call(self, call_id):
        self.calls.reject_call(call_id)

    def hang_up_call(self, call_id=None):
        self.calls.hang_up(call_id)

    def start_screen_share(self, codec: int, width: int, height: int, fps: int,
                           has_audio: bool = False, audio_rate: int = 48000, audio_channels: int = 2):
        return self.calls.start_screen_share(codec, width, height, fps, has_audio, audio_rate, audio_channels)

    def stop_screen_share(self, notify: bool = True):
        self.calls.stop_screen_share(notify=notify)

    def stop_incoming_screen(self):
        self.calls.stop_incoming_screen()

    def start_incognito_invite(self, peer_id: str):
        return self.incognito.start_invite(peer_id)

    def accept_incognito_invite(self, session_id: str) -> bool:
        return self.incognito.accept_invite(session_id)

    def reject_incognito_invite(self, session_id: str, reason: str = "declined") -> bool:
        return self.incognito.reject_invite(session_id, reason=reason)

    def end_incognito_session(self, session_id: str = None, reason: str = "ended") -> bool:
        return self.incognito.end_session(session_id, reason=reason, notify_peer=True)

    def notify_incognito_peer_offline(self, peer_id: str):
        self.incognito.on_peer_offline(peer_id)

    def send_incognito_message(self, session_id: str, text: str, msg_id: str = None, reply_to=None):
        return self.incognito.send_message(session_id, text, msg_id=msg_id, reply_to=reply_to)

    def current_incognito_session(self):
        return self.incognito.current_session()

    def cancel_incognito_transfers(self, incognito_id: str):
        return self.files.cancel_incognito_transfers(incognito_id)

    def announce(self):
        self.discovery.announce()

    def _current_ip(self):
        ip = get_local_ip()
        return ip if is_usable_ip(ip) else None

    def _check_network_change(self) -> bool:
        with self._net_lock:
            ip = self._current_ip()
            previous, self._net_state = self._net_state, ip
            if ip != previous:
                self._net_changed_at = time.time()
            if previous is not None and ip != previous:
                callback = self.callbacks.on_network_lost
                if callback:
                    try:
                        callback()
                    except Exception as e:
                        userdata.log_exception("Callback on_network_lost error", e, "ERROR")
                self.incognito.on_network_lost()
            if ip is None:
                return False
            broadcast = get_broadcast_addr(ip, get_netmask(ip))
            if (ip == previous and ip == self.ctx.local_ip
                    and broadcast == self.ctx.broadcast_addr):
                return False
            self.ctx.update_network(ip, broadcast)
        self.channel.ephemeral.rotate()
        if self.discovery.restart_sockets():
            self.discovery.announce()
        return True

    def _net_watch(self):
        while not self.ctx.wait(NET_WATCH_INTERVAL):
            try:
                self._check_network_change()
                if self.channel.ephemeral.maybe_rotate():
                    userdata.log("[INFO] Forward Secrecy ephemeral key rotated (1h interval).")
            except Exception as e:
                userdata.log_exception("Network monitor failed", e, "WARN")

    def refresh_network(self) -> bool:
        return self._check_network_change()

    def rebind_adapter(self) -> None:
        from core import security_events
        from .shared import get_bound_adapter_info
        info = get_bound_adapter_info()
        ip = self._current_ip()
        if ip:
            bcast = get_broadcast_addr(ip, get_netmask(ip))
            self.ctx.update_network(ip, bcast)
        transport = getattr(self.messaging, "_transport", None)
        if transport is not None and hasattr(transport, "rebind"):
            transport.rebind()
        receiver = getattr(self.files, "_receiver", None)
        if receiver is not None and hasattr(receiver, "rebind"):
            receiver.rebind()
        if hasattr(self.discovery, "restart_sockets"):
            if self.discovery.restart_sockets():
                self.discovery.announce(repeat=False)
        if info:
            iface_name = info.get("iface") or info.get("name") or info.get("ip", "")
            label = f"{iface_name} ({info.get('ip', '')})"
        else:
            label = "Auto (All Interfaces)"
        userdata.log(f"[INFO] Network adapter binding updated: {label}")
        security_events.emit("NETWORK", "adapter_rebind", f"Bound to {label}")

    def refresh_discovery(self):
        run_async(self._refresh_discovery)

    def _refresh_discovery(self):
        try:
            net_changed = False
            with self._net_lock:
                self._lan_mask = None
                ip = self._current_ip()
                previous, self._net_state = self._net_state, ip
                if ip != previous:
                    self._net_changed_at = time.time()
                    net_changed = True
                if previous is not None and ip != previous:
                    callback = self.callbacks.on_network_lost
                    if callback:
                        try:
                            callback()
                        except Exception as e:
                            userdata.log_exception("Callback on_network_lost error", e, "ERROR")
                if ip is not None:
                    self.ctx.update_network(ip, get_broadcast_addr(ip, get_netmask(ip)))
            if net_changed and ip is not None:
                self.channel.ephemeral.rotate()
            if self.discovery.restart_sockets():
                self.discovery.announce()
        except Exception as e:
            userdata.log_exception("Discovery refresh failed", e, "WARN")

    def on_app_focused(self):
        run_async(self._on_app_focused)

    def announce_on_restore(self) -> bool:
        return self.discovery.announce_on_restore()

    def _on_app_focused(self):
        try:
            self.refresh_network()
            self.presence.recheck_active()
        except Exception as e:
            userdata.log_exception("on_app_focused failed", e, "WARN")

    def trust_new_key(self, peer_id: str, fingerprint: str) -> bool:
        if not self.registry.promote_pending(peer_id, fingerprint):
            return False
        self.registry.save(immediate=True)
        return True

    def verify_peer_key(self, peer_id: str, text: str) -> str:
        fp_hex = parse_fingerprint(text)
        if not fp_hex:
            return "invalid"
        verdict = self.registry.verify_key(peer_id, fp_hex)
        if verdict in ("trusted_new_key", "unblocked", "verified", "matches_old_key"):
            self.registry.save(immediate=True)
        return verdict

    def make_invite_token(self, ip: str) -> str:
        if not identity_available():
            return ""
        token = make_invite_token((ip or "").strip(), self.ctx.my_id, fingerprint_hex(my_public_key_b64()))
        return token if parse_invite_token(token) is not None else ""

    def connect_with_token(self, text: str):
        token = parse_invite_token(text)
        if token is None:
            return "invalid", ""
        if token["id"] == self.ctx.my_id:
            return "self", ""
        if not identity_available():
            return "no_identity", ""
        known = self.registry.get(token["id"]) or {}
        name = known.get("username") or token["id"][:8]
        if known.get("blocked"):
            return "blocked", name
        mismatches = self.registry.expect_fingerprints(INVITE_FP_SOURCE, {token["id"]: token["fp"]})
        if mismatches:
            return "fingerprint_conflict", name
        if self.registry.mark_invited(token["id"], token["ip"]):
            callback = self.callbacks.on_peer_status_changed
            if callback:
                try:
                    callback(token["id"], known.get("status") or "unknown")
                except Exception as e:
                    userdata.log_exception("Callback on_peer_status_changed error", e, "ERROR")
        self.discovery.hello_to(token["ip"])
        return "sent", token["ip"]

    def trust_new_ip(self, peer_id: str, ip: str) -> bool:
        if not self.registry.promote_pending_ip(peer_id, ip):
            return False
        self.registry.save(immediate=True)
        callback = self.callbacks.on_peer_status_changed
        if callback:
            try:
                callback(peer_id, (self.registry.get(peer_id) or {}).get("status") or "unknown")
            except Exception as e:
                userdata.log_exception("Callback on_peer_status_changed error", e, "ERROR")
        return True

    def block_peer(self, peer_id: str) -> bool:
        found, was_online = self.registry.block(peer_id)
        if not found:
            return False
        self.registry.save(immediate=True)
        callback = self.callbacks.on_peer_left
        if was_online and callback:
            try:
                callback(peer_id)
            except Exception as e:
                userdata.log_exception("Callback on_peer_left error", e, "ERROR")
        return True

    def update_peer_identity(self, old_id: str, new_id: str) -> bool:
        info = self.registry.resolve_id_change_update(old_id, new_id)
        if info is None:
            return False
        cb = self.callbacks.on_peer_discovered
        if cb:
            try:
                cb(new_id, info)
            except Exception as e:
                userdata.log_exception("Callback on_peer_discovered error", e, "ERROR")
        return True

    def keep_peer_identity_separate(self, old_id: str, new_id: str) -> bool:
        info = self.registry.resolve_id_change_separate(old_id, new_id)
        if info is None:
            return False
        cb = self.callbacks.on_peer_discovered
        if cb:
            try:
                cb(new_id, info)
            except Exception as e:
                userdata.log_exception("Callback on_peer_discovered error", e, "ERROR")
        return True

    def block_peer_id_change(self, old_id: str, new_id: str) -> bool:
        found, was_online = self.registry.resolve_id_change_block(old_id, new_id)
        if not found:
            return False
        cb = self.callbacks.on_peer_left
        if was_online and cb:
            try:
                cb(old_id)
            except Exception as e:
                userdata.log_exception("Callback on_peer_left error", e, "ERROR")
        return True

    def unblock_peer(self, peer_id: str) -> bool:
        if not self.registry.unblock(peer_id):
            return False
        self.registry.save(immediate=True)
        return True

    def remove_peer(self, peer_id: str) -> bool:
        removed = self.registry.remove(peer_id)
        self.files.forget_peer(peer_id)
        return removed

    def is_idle_new(self, peer_id: str) -> bool:
        return self.registry.is_idle_new(peer_id)

    def mark_engaged(self, peer_ids):
        self.registry.mark_engaged(peer_ids)

    def remove_idle_peer(self, peer_id: str) -> bool:
        ip = self._current_ip()
        if ip is None or ip != self.ctx.local_ip:
            return False
        if not self.registry.remove_idle(peer_id, seen_since=self._net_changed_at):
            return False
        self.files.forget_peer(peer_id)
        return True

    def purge_idle_new_peers(self, has_history) -> list:
        removed = []
        for peer_id in self.registry.idle_new_ids():
            if has_history(peer_id):
                self.registry.mark_engaged([peer_id])
            elif self.registry.remove_idle(peer_id, require_offline=False):
                self.files.forget_peer(peer_id)
                removed.append(peer_id)
        if configreader.get_remove_stale_peers_30d():
            for peer_id in self.registry.purge_stale(30):
                self.files.forget_peer(peer_id)
                removed.append(peer_id)
        return removed

    def _engage_ips(self, ips):
        self.registry.mark_engaged([self.registry.peer_for_ip(ip) for ip in ips])

    def is_checking(self, peer_id) -> bool:
        return self.presence.is_checking(peer_id)

    def check_peers(self, peer_ids) -> dict:
        ids = [p for p in dict.fromkeys(peer_ids) if p != self.ctx.my_id]
        if ids:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(16, len(ids))) as pool:
                list(pool.map(self.presence.check_peer, ids))
        snap = self.registry.snapshot()
        return {pid: (snap.get(pid) or {}).get("status") == "online" for pid in ids}

    def set_active_peer(self, peer_id):
        return self.presence.set_active_peer(peer_id)

    def get_key_info(self, peer_id: str):
        return self.registry.get_key_info(peer_id)

    def get_identity_peers(self) -> list:
        return self.registry.list_identity_peers()

    def set_force_disable_ephemeral_key(self, disabled: bool) -> None:
        if disabled:
            self.channel.ephemeral.clear()
            userdata.log("[INFO] Ephemeral keys force-disabled (static X25519 identity keys only).")
        else:
            self.channel.ephemeral.rotate()
            userdata.log("[INFO] Ephemeral keys re-enabled; fresh Forward Secrecy key generated.")
        if self.ctx.running and hasattr(self.discovery, "announce"):
            self.discovery.announce(repeat=False)

    def get_peer_security_status(self, peer_id: str) -> dict:
        info = self.registry.get_key_info(peer_id)
        if not info:
            return {
                "ed25519": False,
                "forward_secrecy": False,
                "e2e_ip_id": False,
                "fs_bypass": False,
                "fs_unverified": False,
                "fs_verify_failed": False,
            }
        ed_ok = info["state"] == "trusted"
        epk_disabled = force_disable_ephemeral_key()
        has_fs = bool(info.get("has_fs")) and not epk_disabled
        fs_bypass = bool(info.get("fs_bypass"))
        fs_verify_failed = bool(info.get("fs_verify_failed"))
        e2e_ok = bool(ed_ok and info.get("has_xpk") and info.get("ip_valid"))
        strict = forward_secrecy_strict()
        fs_unverified = bool(strict and not fs_bypass and (not ed_ok or not has_fs))
        return {
            "ed25519": ed_ok,
            "forward_secrecy": bool(ed_ok and has_fs and not fs_bypass),
            "e2e_ip_id": e2e_ok,
            "fs_bypass": fs_bypass,
            "fs_unverified": fs_unverified,
            "fs_verify_failed": fs_verify_failed,
        }

    def verify_peer_secrecy(self, peer_id: str) -> bool:
        if force_disable_ephemeral_key():
            return False
        self.registry.set_fs_bypass(peer_id, False)
        ip = self.registry.reachable_ip(peer_id)
        if ip:
            try:
                self.discovery.hello_to(ip, invited=False)
            except Exception:
                _log_handled("[FACADE] verify_peer_secrecy | Could not send discovery request")
            if exchange_epk_tcp(ip, peer_id=peer_id, timeout=3.0):
                _epk, _prev, _bypass, trusted = self.registry.get_fs_info(peer_id)
                if trusted and _epk:
                    self.registry.set_fs_verify_failed(peer_id, False)
                    return True
        self.registry.set_fs_verify_failed(peer_id, True)
        return False

    def allow_chat_without_fs(self, peer_id: str) -> bool:
        return self.registry.set_fs_bypass(peer_id, True)

    def allow_fs_downgrade(self, peer_id: str) -> bool:
        return self.registry.allow_fs_downgrade(peer_id)

    def set_presence_paused(self, paused: bool):
        self.presence.set_paused(paused)
        self.groups.set_paused(paused)

    def set_group_check_paused(self, paused: bool):
        self.groups.set_paused(paused)

    def get_peers(self) -> dict:
        return self.registry.view()

    def _lan_info(self):
        ip = self.ctx.local_ip
        if not is_usable_ip(ip):
            return "", ""
        cached = self._lan_mask
        if cached is None or cached[0] != ip:
            cached = (ip, get_netmask(ip, default=""))
            self._lan_mask = cached
        return cached

    def prepare_message_id(self, peer_id):
        return self.messaging.prepare_message_id(peer_id)

    def send_message(self, peer_id, text, msg_id=None, reply_to=None, urgent: bool = False):
        self.mark_engaged([peer_id])
        return self.messaging.send_message(peer_id, text, msg_id, reply_to, urgent=urgent)

    def send_typing(self, peer_id, active):
        return self.messaging.send_typing(peer_id, active)

    def send_group_invite(self, group_id, group_name, members_ids, target_ids=None, **kwargs):
        self.mark_engaged(members_ids if target_ids is None else target_ids)
        return self.messaging.send_group_invite(group_id, group_name, members_ids, target_ids, **kwargs)

    def send_group_update(self, group_id, members_ids, target_ids, **kwargs):
        return self.groups.send_update(group_id, members_ids, target_ids, **kwargs)

    def send_reaction(self, target_ids, data):
        return self.reactions.send(target_ids, data)

    def send_group_poll(self, group_id, target_ids, action, data):
        return self.polls.send(group_id, target_ids, action, data)

    def send_group_kick(self, group_id, target_id, kicked_id):
        return self.messaging.send_group_kick(group_id, target_id, kicked_id)

    def send_group_invite_request(self, group_id, admin_id, new_member_ids):
        return self.messaging.send_group_invite_request(group_id, admin_id, new_member_ids)

    def sign_group_heartbeat(self, group_id, ts=None):
        return self.groups.sign_heartbeat(group_id, ts)

    def check_groups_now(self, group_id=None):
        return self.groups.check_now(group_id)

    def set_active_group(self, group_id):
        return self.groups.set_active_group(group_id)

    def note_group_activity(self, group_id: str):
        return self.groups.note_group_activity(group_id)

    def send_group_message(self, group_id, members_ids, text, msg_id=None, reply_to=None):
        self.mark_engaged(members_ids)
        self.groups.note_group_activity(group_id)
        return self.messaging.send_group_message(group_id, members_ids, text, msg_id, reply_to)

    def get_group_delivery(self, msg_id):
        return self.messaging.get_group_delivery(msg_id)

    def send_leave_group(self, group_id, members_ids):
        return self.messaging.send_leave_group(group_id, members_ids)

    def send_broadcast_message(self, target_ips, text, msg_id=None, reply_to=None):
        self._engage_ips(target_ips)
        return self.messaging.send_broadcast_message(target_ips, text, msg_id, reply_to)

    def request_pp(self, peer_id):
        return self.files.request_pp(peer_id)

    def retry_missing_pp_once(self, peer_id) -> bool:
        return self.files.retry_missing_pp_once(peer_id)

    def accept_file_offer(self, peer_id, transfer_id, save_path, claim_unique: bool = False):
        return self.files.accept_file_offer(peer_id, transfer_id, save_path, claim_unique=claim_unique)

    def reject_file_offer(self, peer_id, transfer_id):
        return self.files.reject_file_offer(peer_id, transfer_id)

    def request_file(self, peer_id, transfer_id):
        self.mark_engaged([peer_id])
        return self.files.request_file(peer_id, transfer_id)

    def resume_receive(self, peer_id, transfer_id, trigger: str = "manual") -> bool:
        self.mark_engaged([peer_id])
        return self.files.resume_receive(peer_id, transfer_id, trigger=trigger)

    def resume_send(self, peer_id, transfer_id, trigger: str = "manual", fallback_info: dict = None) -> bool:
        self.mark_engaged([peer_id])
        return self.files.resume_send(peer_id, transfer_id, trigger=trigger, fallback_info=fallback_info)

    def list_resumable_for_peer(self, peer_id, include_paused: bool = False) -> list:
        return self.files.list_resumable_for_peer(peer_id, include_paused=include_paused)

    def pause_transfer(self, transfer_id: str, peer_ids: list, direction: str) -> bool:
        return self.files.pause_transfer(transfer_id, peer_ids, direction)

    def cancel_transfer(self, transfer_id: str, peer_ids: list, direction: str) -> bool:
        return self.files.cancel_transfer(transfer_id, peer_ids, direction)

    def query_transfer_status(self, peer_id: str, transfer_id: str, timeout: float = 3.0):
        return self.files.query_transfer_status(peer_id, transfer_id, timeout=timeout)

    def apply_remote_pause(self, peer_id: str, transfer_id: str):
        return self.files.apply_remote_pause(peer_id, transfer_id)

    def apply_remote_cancel(self, peer_id: str, transfer_id: str):
        return self.files.apply_remote_cancel(peer_id, transfer_id)

    def find_resumable_sends(self, transfer_id) -> list:
        return self.files.find_resumable_sends(transfer_id)

    def has_resume_state(self, direction: str, transfer_id: str, peer_id: str = None) -> bool:
        return self.files.has_resume_state(direction, transfer_id, peer_id=peer_id)

    def is_transfer_active(self, transfer_id: str) -> bool:
        return self.files.is_transfer_active(transfer_id)

    def send_file(self, peer_id, filepath, is_pp=False, transfer_id=None, is_voicenote=False,
                  image_preview="", reply_to=None, incognito_id: str = ""):
        if not is_pp and not incognito_id:
            self.mark_engaged([peer_id])
        return self.files.send_file(peer_id, filepath, is_pp, transfer_id,
                                    is_voicenote=is_voicenote, image_preview=image_preview,
                                    reply_to=reply_to, incognito_id=incognito_id)

    def send_group_file(self, group_id, members_ids, filepath, transfer_id=None, is_voicenote=False,
                        image_preview=""):
        self.mark_engaged(members_ids)
        return self.files.send_group_file(group_id, members_ids, filepath, transfer_id,
                                          is_voicenote=is_voicenote, image_preview=image_preview)

    def send_broadcast_file(self, target_ips, filepath, transfer_id=None, is_voicenote=False,
                            image_preview=""):
        self._engage_ips(target_ips)
        return self.files.send_broadcast_file(target_ips, filepath, transfer_id,
                                             is_voicenote=is_voicenote, image_preview=image_preview)

    def send_folder(self, peer_id, folder, transfer_id=None, incognito_id: str = ""):
        if not incognito_id:
            self.mark_engaged([peer_id])
        return self.files.send_folder(peer_id, folder, transfer_id, incognito_id=incognito_id)

    def send_group_folder(self, group_id, members_ids, folder, transfer_id=None):
        self.mark_engaged(members_ids)
        return self.files.send_group_folder(group_id, members_ids, folder, transfer_id)

    def send_broadcast_folder(self, target_ips, folder, transfer_id=None):
        self._engage_ips(target_ips)
        return self.files.send_broadcast_folder(target_ips, folder, transfer_id)

    def broadcast_pp_update(self):
        return self.files.broadcast_pp_update()

def _callback_property(name: str) -> property:
    def getter(self):
        return getattr(self.callbacks, name)

    def setter(self, value):
        setattr(self.callbacks, name, value)

    return property(getter, setter, doc=f"Callback UI `{name}` (stored in self.callbacks).")


for _name in CALLBACK_NAMES:
    setattr(LANMessenger, _name, _callback_property(_name))
del _name
