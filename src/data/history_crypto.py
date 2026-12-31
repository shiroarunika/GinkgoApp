import json
import os

from data import userdata as userdata
from core import vault as vault


def serialize_history(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def save_history_encrypted(filepath: str, data: dict) -> None:
    write_serialized(filepath, serialize_history(data))


def write_serialized(filepath, payload) -> None:
    if isinstance(filepath, tuple) and len(filepath) == 2 and hasattr(filepath[0], "apply_ops"):
        store, target_id = filepath
        store.apply_ops(target_id, payload)
        return
    userdata.atomic_write_bytes(filepath, vault.encrypt(payload, domain="history"))


def _valid_history(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("messages", []), list)


def load_history_decrypted(filepath: str) -> dict:
    try:
        with open(filepath, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {"messages": []}
    if not raw.strip():
        return {"messages": []}

    try:
        payload, _needs_reencrypt = vault.decode_stored(raw, domain="history")
        data = json.loads(payload.decode("utf-8-sig"))
        if _valid_history(data):
            data.setdefault("messages", [])
            return data
    except OSError:
        raise
    except Exception as _exc:
        userdata.log_ignored("load_history_decrypted", _exc)

    moved = userdata.quarantine_corrupt(filepath, "history could not be decrypted/read")
    userdata.add_notice(
        f"Chat history '{os.path.basename(filepath)}' could not be read (different encryption key or "
        "corrupted file)." + (f" The file was moved to {os.path.basename(moved)} so it is not overwritten." if moved else ""))
    return {"messages": []}
