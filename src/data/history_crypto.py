import json
import os

from data import userdata as userdata
from core import vault as vault


def serialize_history(data: dict) -> bytes:
    """dict -> JSON ringkas (tanpa indentasi: file lebih kecil, tulis lebih cepat)."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def save_history_encrypted(filepath: str, data: dict) -> None:
    """Serialize dict jadi JSON, enkripsi dengan kunci data (selalu aktif), tulis atomik:
    file lama tetap utuh kalau proses mati di tengah jalan."""
    write_serialized(filepath, serialize_history(data))


def write_serialized(filepath, payload) -> None:
    """Simpan histori yang sudah diserialisasi:
    - Jika `filepath` adalah `(HistoryStore, target_id)`, jalankan transaksi SQLite terenkripsi.
    - Selain itu, enkripsi payload JSON dan tulis atomik ke file."""
    if isinstance(filepath, tuple) and len(filepath) == 2 and hasattr(filepath[0], "apply_ops"):
        store, target_id = filepath
        store.apply_ops(target_id, payload)
        return
    userdata.atomic_write_bytes(filepath, vault.encrypt(payload))


def _valid_history(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("messages", []), list)


def load_history_decrypted(filepath: str) -> dict:
    """Baca file histori terenkripsi (file lama JSON polos / kunci lama dibuka sekali dan
    disimpan ulang terenkripsi oleh migrasi di configreader).

    - File tidak ada / kosong      -> {"messages": []}
    - OSError saat MEMBACA         -> diteruskan ke pemanggil (file mungkin sehat tetapi terkunci;
                                      pemanggil tidak boleh menimpanya)
    - Isi tidak bisa dibaca sama sekali (kunci berbeda, file rusak) -> file DIPINDAH ke
      '<nama>.corrupt-<waktu>' lalu {"messages": []}, supaya penyimpanan berikutnya tidak
      menimpanya."""
    try:
        with open(filepath, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {"messages": []}
    if not raw.strip():
        return {"messages": []}

    try:
        payload, _needs_reencrypt = vault.decode_stored(raw)
        data = json.loads(payload.decode("utf-8-sig"))
        if _valid_history(data):
            data.setdefault("messages", [])
            return data
    except Exception as _exc:
        userdata.log_ignored("load_history_decrypted", _exc)

    moved = userdata.quarantine_corrupt(filepath, "history could not be decrypted/read")
    userdata.add_notice(
        f"Chat history '{os.path.basename(filepath)}' could not be read (different encryption key or "
        "corrupted file)." + (f" The file was moved to {os.path.basename(moved)} so it is not overwritten." if moved else ""))
    return {"messages": []}
