from data import userdata as userdata

from .ft_helpers import (CHUNK_SIZE, LISTEN_MAX_ACCEPT_ERRORS, LISTEN_RETRY_MAX,
                         LISTEN_RETRY_MIN, MAX_CONCURRENT_RECEIVES, MAX_DATA_FRAME,
                         MAX_HEADER_FRAME, MAX_OFFERS_PER_SENDER, MAX_OFFERS_TOTAL,
                         OFFER_TTL, PP_PUSH_WORKERS, PP_REQUEST_COOLDOWN,
                         PP_SERVE_COOLDOWN, PP_SERVE_WORKERS, PROGRESS_INTERVAL,
                         RESULT_RETRY_DELAY, RESULT_SEND_ATTEMPTS, RESULT_TIMEOUT,
                         SEND_STALL_TIMEOUT, TRANSFER_TTL, Throttle,
                         auto_accept_safe_files_enabled, claim_unique_dir,
                         claim_unique_path, recv_frame)
from .ft_offers import OfferManager
from .ft_profile import ProfilePhotoManager
from .ft_receiver import FileReceiver
from .ft_resume import ResumeStore
from .ft_sender import FileSender, SendTracker

_recv_frame = recv_frame
_claim_unique_path = claim_unique_path
_claim_unique_dir = claim_unique_dir
_Throttle = Throttle
_SendTracker = SendTracker


class FileTransferService:
    def __init__(self, ctx, peers):
        self.ctx = ctx
        self.peers = peers
        self._resume_store = ResumeStore()
        self._offers = OfferManager(ctx, peers, resume_store=self._resume_store,
                                    emit_progress_fn=self._emit_progress)
        self._sender = FileSender(ctx, peers, self._offers, self._emit_progress,
                                  resume_store=self._resume_store)
        self._receiver = FileReceiver(ctx, peers, self._offers, self._emit_progress,
                                      resume_store=self._resume_store)
        self._offers.set_resume_request_handler(self._sender.on_resume_request)
        self._profile = ProfilePhotoManager(
            ctx, peers,
            send_file_fn=self.send_file,
            send_file_to_ip_fn=self._sender.send_file_to_ip,
        )

    @property
    def pending_offers(self):
        return self._offers.pending_offers

    @property
    def pending_transfers(self):
        return self._offers.pending_transfers

    def message_handlers(self) -> dict:
        return {
            "file_offer": self._offers.on_file_offer,
            "file_accept": self._offers.on_file_accept,
            "file_reject": self._offers.on_file_reject,
            "file_request": self._offers.on_file_request,
            "file_result": self._offers.on_file_result,
            "file_resume_probe": self._offers.on_file_resume_probe,
            "file_resume_req": self._offers.on_file_resume_req,
            "file_resume_nack": self._offers.on_file_resume_nack,
            "file_pause": self._offers.on_file_pause,
            "file_cancel": self._offers.on_file_cancel,
            "file_status_query": self._offers.on_file_status_query,
            "file_status_reply": self._offers.on_file_status_reply,
            "req_pp": self._profile.on_req_pp,
        }

    def start(self):
        self._resume_store.purge_expired(cleanup_files=True)
        self.ctx.spawn(self._receiver.listen)

    def stop(self):
        self._profile.stop()

    def _emit_progress(self, **event):
        peer_id = event.get("peer_id")
        if peer_id and event.get("state") in ("transferring", "done"):
            self.ctx.note_peer_activity(peer_id)
        callback = self.ctx.callbacks.on_file_progress
        if callback:
            try:
                callback(event)
            except Exception as e:
                userdata.log_exception("Callback on_file_progress error", e, "ERROR")

    def request_file(self, peer_id: str, transfer_id: str) -> bool:
        return self._offers.request_file(peer_id, transfer_id)

    def accept_file_offer(self, peer_id: str, transfer_id: str, save_path: str,
                          auto: bool = False, claim_unique: bool = False):
        return self._offers.accept_file_offer(peer_id, transfer_id, save_path,
                                              auto=auto, claim_unique=claim_unique)

    def reject_file_offer(self, peer_id: str, transfer_id: str):
        return self._offers.reject_file_offer(peer_id, transfer_id)

    def resume_receive(self, peer_id: str, transfer_id: str, trigger: str = "manual") -> bool:
        return self._offers.initiate_receive_resume(peer_id, transfer_id, trigger=trigger)

    def resume_send(self, peer_id: str, transfer_id: str, trigger: str = "manual",
                    fallback_info: dict = None) -> bool:
        return self._sender.resume_send(peer_id, transfer_id, trigger=trigger,
                                        fallback_info=fallback_info)

    def list_resumable_for_peer(self, peer_id: str, include_paused: bool = False) -> list:
        return self._resume_store.list_for_peer(peer_id, include_paused=include_paused)

    def pause_transfer(self, transfer_id: str, peer_ids: list, direction: str) -> bool:
        return self._offers.pause_transfer(transfer_id, peer_ids, direction)

    def cancel_transfer(self, transfer_id: str, peer_ids: list, direction: str) -> bool:
        return self._offers.cancel_transfer(transfer_id, peer_ids, direction)

    def query_transfer_status(self, peer_id: str, transfer_id: str, timeout: float = 3.0):
        return self._offers.query_transfer_status(peer_id, transfer_id, timeout=timeout)

    def apply_remote_pause(self, peer_id: str, transfer_id: str):
        return self._offers.apply_remote_pause(peer_id, transfer_id)

    def apply_remote_cancel(self, peer_id: str, transfer_id: str):
        return self._offers.apply_remote_cancel(peer_id, transfer_id)

    def find_resumable_sends(self, transfer_id: str) -> list:
        return self._resume_store.find_sends_by_transfer(transfer_id)

    def has_resume_state(self, direction: str, transfer_id: str, peer_id: str = None) -> bool:
        if direction == "receive":
            return self._resume_store.find_receive(transfer_id, peer_id) is not None
        if peer_id:
            return self._resume_store.find_send(transfer_id, peer_id) is not None
        return bool(self._resume_store.find_sends_by_transfer(transfer_id))

    def is_transfer_active(self, transfer_id: str) -> bool:
        return self._offers.is_receive_active(transfer_id) or self._sender.is_send_active(transfer_id)

    def cancel_incognito_transfers(self, incognito_id: str):
        return self._offers.cancel_incognito_transfers(incognito_id)

    def request_pp(self, peer_id: str):
        self._profile.request_pp(peer_id)

    def request_pp_if_stale(self, peer_id: str):
        self._profile.request_pp_if_stale(peer_id)

    def retry_missing_pp_once(self, peer_id: str) -> bool:
        return self._profile.retry_missing_pp_once(peer_id)

    def broadcast_pp_update(self):
        self._profile.broadcast_pp_update()

    def forget_peer(self, peer_id: str):
        self._profile.forget_peer(peer_id)

    def send_file(self, peer_id: str, filepath: str, is_pp: bool = False, transfer_id: str = None,
                  is_voicenote: bool = False, image_preview: str = "", reply_to=None,
                  incognito_id: str = "") -> bool:
        return self._sender.send_file(peer_id, filepath, is_pp=is_pp, transfer_id=transfer_id,
                                      is_voicenote=is_voicenote, image_preview=image_preview,
                                      reply_to=reply_to, incognito_id=incognito_id)

    def send_group_file(self, group_id: str, members_ids: list, filepath: str, transfer_id: str = None,
                        is_voicenote: bool = False, image_preview: str = ""):
        self._sender.send_group_file(group_id, members_ids, filepath, transfer_id=transfer_id,
                                     is_voicenote=is_voicenote, image_preview=image_preview)

    def send_broadcast_file(self, target_ips: list, filepath: str, transfer_id: str = None,
                            is_voicenote: bool = False, image_preview: str = ""):
        self._sender.send_broadcast_file(target_ips, filepath, transfer_id=transfer_id,
                                         is_voicenote=is_voicenote, image_preview=image_preview)

    def send_folder(self, peer_id: str, folder: str, transfer_id: str = None, incognito_id: str = "") -> bool:
        return self._sender.send_folder(peer_id, folder, transfer_id=transfer_id, incognito_id=incognito_id)

    def send_group_folder(self, group_id: str, members_ids: list, folder: str, transfer_id: str = None):
        self._sender.send_group_folder(group_id, members_ids, folder, transfer_id=transfer_id)

    def send_broadcast_folder(self, target_ips: list, folder: str, transfer_id: str = None):
        self._sender.send_broadcast_folder(target_ips, folder, transfer_id=transfer_id)
