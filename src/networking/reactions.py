"""Paket reaksi emoji (privat, grup, broadcast) beserta ACK-nya. Aturan ada di UI."""
from .sanitize import MAX_ID_LEN, clean_str

MAX_EMOJI_LEN = 32


class ReactionService:
    def __init__(self, ctx, messaging):
        self.ctx = ctx
        self.messaging = messaging

    def message_handlers(self) -> dict:
        return {"reaction": self._on_reaction}

    def send(self, target_ids: list, data: dict):
        self.messaging.send_control(target_ids, dict(data, type="reaction", id=self.ctx.my_id))

    def _on_reaction(self, packet, addr):
        callback = self.ctx.callbacks.on_reaction
        if callback:
            # "id" sudah diverifikasi IncomingRouter (GROUP_SENDER_FIELD)
            callback({"id": clean_str(packet.get("id"), MAX_ID_LEN),
                      "group_id": clean_str(packet.get("group_id"), MAX_ID_LEN),
                      "msg_id": clean_str(packet.get("msg_id"), MAX_ID_LEN),
                      "emoji": clean_str(packet.get("emoji"), MAX_EMOJI_LEN),
                      "req": clean_str(packet.get("req"), MAX_ID_LEN),
                      "ack": clean_str(packet.get("ack"), MAX_ID_LEN)})
