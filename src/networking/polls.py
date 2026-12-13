"""Paket polling grup. Admin Fixed Group adalah satu-satunya sumber kebenaran; aturan ada di UI."""
from data import userdata as userdata

from .sanitize import MAX_ID_LEN, clean_group_id, clean_str

POLL_ACTIONS = ("create", "vote", "sync", "state")


class PollService:
    def __init__(self, ctx, messaging):
        self.ctx = ctx
        self.messaging = messaging

    def message_handlers(self) -> dict:
        return {"group_poll": self._on_poll}

    def send(self, group_id: str, target_ids: list, action: str, data: dict):
        payload = {"type": "group_poll", "group_id": group_id, "id": self.ctx.my_id,
                   "action": action, "data": data}
        self.messaging.send_control(target_ids, payload)

    def _on_poll(self, packet, addr):
        group_id = clean_group_id(packet.get("group_id"))
        action = clean_str(packet.get("action"), 16)
        data = packet.get("data")
        if not group_id or action not in POLL_ACTIONS or not isinstance(data, dict):
            userdata.log(f"[WARN] Poll packet from {addr[0]} is invalid, dropped.")
            return
        callback = self.ctx.callbacks.on_group_poll
        if callback:
            # "id" sudah diverifikasi IncomingRouter (GROUP_SENDER_FIELD)
            callback({"group_id": group_id, "id": clean_str(packet.get("id"), MAX_ID_LEN),
                      "action": action, "data": data})
