import copy
import hashlib
import json
import os
import shutil
import threading
import time

from core import vault as vault
from data import userdata as userdata

RESUME_TTL = 24 * 3600.0
MAX_RESUME_ENTRIES = 100
FINGERPRINT_WINDOW = 65536


def part_path_for(dest_path: str, transfer_id: str) -> str:
    tag = hashlib.sha256(str(transfer_id or "").encode("utf-8", "replace")).hexdigest()[:12]
    return f"{dest_path}.{tag}.part"


def file_fingerprint(filepath: str, up_to: int) -> str:
    if not filepath or up_to <= 0:
        return ""
    try:
        with open(filepath, "rb") as f:
            st = os.fstat(f.fileno())
            if st.st_size < up_to:
                return ""
            h = hashlib.sha256()
            h.update(int(up_to).to_bytes(8, "big"))
            head_len = min(up_to, FINGERPRINT_WINDOW)
            head = f.read(head_len)
            if len(head) != head_len:
                return ""
            h.update(head)
            if up_to > FINGERPRINT_WINDOW:
                tail_start = up_to - FINGERPRINT_WINDOW
                f.seek(tail_start)
                tail = f.read(FINGERPRINT_WINDOW)
                if len(tail) != FINGERPRINT_WINDOW:
                    return ""
                h.update(tail)
            return h.hexdigest()
    except OSError:
        return ""


def _safe_remove_file(path: str):
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError as exc:
        userdata.log_ignored("ft_resume._safe_remove_file", exc)


def _cleanup_entry_files(entry: dict, remove_folder_root: bool = False):
    if not isinstance(entry, dict) or entry.get("direction") != "receive":
        return
    if entry.get("is_folder"):
        partial = entry.get("folder_partial")
        if isinstance(partial, dict):
            _safe_remove_file(partial.get("tmp_path"))
        if remove_folder_root:
            root = entry.get("save_path") or ""
            if root and os.path.isdir(root):
                try:
                    shutil.rmtree(root, ignore_errors=True)
                except OSError as exc:
                    userdata.log_ignored("ft_resume._cleanup_entry_files", exc)
    else:
        _safe_remove_file(entry.get("tmp_path"))


class ResumeStore:

    def __init__(self, state_file: str = None):
        self._path = state_file or os.path.join(userdata.TRANSFERS_DIR, "resume_state.json")
        self._lock = threading.Lock()
        self._entries = {}
        self._load()

    @staticmethod
    def _key(direction: str, transfer_id: str, peer_id: str) -> str:
        return f"{direction}:{transfer_id}:{peer_id}"

    def _load(self):
        if not os.path.isfile(self._path):
            return
        try:
            payload, legacy = vault.read_file(self._path, allow_plaintext=True, domain="state")
            raw = json.loads(payload.decode("utf-8-sig"))
            if isinstance(raw, dict):
                self._entries = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}
                if legacy and self._entries:
                    self._save_locked()
        except (OSError, ValueError, vault.VaultError) as exc:
            userdata.log_ignored("ResumeStore._load", exc)
            self._entries = {}

    def _save_locked(self):
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            vault.write_file(self._path, json.dumps(self._entries, ensure_ascii=False).encode("utf-8"), domain="state")
        except (OSError, vault.VaultError) as exc:
            userdata.log_ignored("ResumeStore._save_locked", exc)

    def _prune_locked(self, now: float, cleanup_files: bool = True) -> bool:
        changed = False
        expired = [k for k, v in self._entries.items()
                   if now - float(v.get("updated_at") or 0.0) > RESUME_TTL]
        for k in expired:
            old = self._entries.pop(k, None)
            changed = True
            if cleanup_files and old:
                _cleanup_entry_files(old)
        if len(self._entries) > MAX_RESUME_ENTRIES:
            ordered = sorted(self._entries.items(), key=lambda kv: float(kv[1].get("updated_at") or 0.0))
            for k, old in ordered[:len(self._entries) - MAX_RESUME_ENTRIES]:
                self._entries.pop(k, None)
                changed = True
                if cleanup_files and old:
                    _cleanup_entry_files(old)
        return changed

    def purge_expired(self, cleanup_files: bool = True):
        with self._lock:
            if self._prune_locked(time.time(), cleanup_files=cleanup_files):
                self._save_locked()

    def save_receive(self, transfer_id: str, peer_id: str, **fields):
        if not transfer_id or not peer_id:
            return
        now = time.time()
        key = self._key("receive", transfer_id, peer_id)
        with self._lock:
            existing = dict(self._entries.get(key) or {})
            existing.update(fields)
            existing["transfer_id"] = transfer_id
            existing["direction"] = "receive"
            existing["peer_id"] = peer_id
            existing["updated_at"] = now
            self._entries[key] = existing
            self._prune_locked(now, cleanup_files=True)
            self._save_locked()

    def save_send(self, transfer_id: str, peer_id: str, **fields):
        if not transfer_id or not peer_id:
            return
        now = time.time()
        key = self._key("send", transfer_id, peer_id)
        with self._lock:
            existing = dict(self._entries.get(key) or {})
            existing.update(fields)
            existing["transfer_id"] = transfer_id
            existing["direction"] = "send"
            existing["peer_id"] = peer_id
            existing["updated_at"] = now
            self._entries[key] = existing
            self._prune_locked(now, cleanup_files=True)
            self._save_locked()

    def get(self, direction: str, transfer_id: str, peer_id: str):
        if not transfer_id or not peer_id:
            return None
        now = time.time()
        key = self._key(direction, transfer_id, peer_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if now - float(entry.get("updated_at") or 0.0) > RESUME_TTL:
                old = self._entries.pop(key, None)
                self._save_locked()
                if old:
                    _cleanup_entry_files(old)
                return None
            return copy.deepcopy(entry)

    def find_receive(self, transfer_id: str, peer_id: str = None):
        if not transfer_id:
            return None
        if peer_id:
            return self.get("receive", transfer_id, peer_id)
        now = time.time()
        with self._lock:
            for entry in self._entries.values():
                if entry.get("direction") == "receive" and entry.get("transfer_id") == transfer_id:
                    if now - float(entry.get("updated_at") or 0.0) <= RESUME_TTL:
                        return copy.deepcopy(entry)
        return None

    def find_send(self, transfer_id: str, peer_id: str):
        return self.get("send", transfer_id, peer_id)

    def find_sends_by_transfer(self, transfer_id: str) -> list:
        if not transfer_id:
            return []
        now = time.time()
        out = []
        with self._lock:
            for entry in self._entries.values():
                if entry.get("direction") == "send" and entry.get("transfer_id") == transfer_id:
                    if now - float(entry.get("updated_at") or 0.0) <= RESUME_TTL:
                        out.append(copy.deepcopy(entry))
        return out

    def set_paused(self, direction: str, transfer_id: str, peer_id: str, paused: bool, paused_by: str = ""):
        if not transfer_id or not peer_id:
            return False
        key = self._key(direction, transfer_id, peer_id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False
            entry["paused"] = bool(paused)
            entry["paused_by"] = str(paused_by or "") if paused else ""
            entry["updated_at"] = time.time()
            self._save_locked()
            return True

    def list_for_peer(self, peer_id: str, include_paused: bool = False) -> list:
        if not peer_id:
            return []
        now = time.time()
        out = []
        with self._lock:
            for entry in self._entries.values():
                if entry.get("peer_id") != peer_id:
                    continue
                if now - float(entry.get("updated_at") or 0.0) > RESUME_TTL:
                    continue
                if not include_paused and entry.get("paused"):
                    continue
                out.append(copy.deepcopy(entry))
        out.sort(key=lambda e: float(e.get("updated_at") or 0.0))
        return out

    def remove(self, direction: str, transfer_id: str, peer_id: str,
               cleanup_files: bool = False, remove_folder_root: bool = False):
        if not transfer_id or not peer_id:
            return
        key = self._key(direction, transfer_id, peer_id)
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._save_locked()
        if cleanup_files and old:
            _cleanup_entry_files(old, remove_folder_root=remove_folder_root)

    def remove_all_for_transfer(self, direction: str, transfer_id: str,
                                cleanup_files: bool = False, remove_folder_root: bool = False):
        if not transfer_id:
            return
        removed = []
        with self._lock:
            keys = [k for k, v in self._entries.items()
                    if v.get("direction") == direction and v.get("transfer_id") == transfer_id]
            for k in keys:
                old = self._entries.pop(k, None)
                if old:
                    removed.append(old)
            if removed:
                self._save_locked()
        if cleanup_files:
            for old in removed:
                _cleanup_entry_files(old, remove_folder_root=remove_folder_root)

    def build_receive_checkpoint(self, transfer_id: str, peer_id: str):
        entry = self.get("receive", transfer_id, peer_id)
        if entry is None:
            return None, None

        if entry.get("is_folder"):
            root = entry.get("save_path") or ""
            raw_done = entry.get("folder_done") or {}
            verified_done = {}
            verified_paths = {}
            done_bytes = 0
            if root and os.path.isdir(root) and isinstance(raw_done, dict):
                for rel, meta in raw_done.items():
                    if not isinstance(rel, str) or not isinstance(meta, dict):
                        continue
                    try:
                        expected = int(meta.get("size", -1))
                    except (TypeError, ValueError):
                        continue
                    final_path = meta.get("final") or ""
                    if expected < 0 or not final_path or not os.path.isfile(final_path):
                        continue
                    try:
                        if os.path.getsize(final_path) == expected:
                            verified_done[rel] = expected
                            verified_paths[rel] = final_path
                            done_bytes += expected
                    except OSError:
                        continue

            partial_rel = ""
            partial_offset = 0
            partial_fp = ""
            raw_partial = entry.get("folder_partial")
            if root and os.path.isdir(root) and isinstance(raw_partial, dict):
                prel = raw_partial.get("rel") or ""
                ptmp = raw_partial.get("tmp_path") or ""
                try:
                    psize = int(raw_partial.get("size", 0))
                except (TypeError, ValueError):
                    psize = 0
                if prel and prel not in verified_done and ptmp and os.path.isfile(ptmp) and psize > 0:
                    try:
                        actual = os.path.getsize(ptmp)
                    except OSError:
                        actual = 0
                    if 0 < actual <= psize:
                        fp = file_fingerprint(ptmp, actual)
                        if fp:
                            partial_rel = prel
                            partial_offset = actual
                            partial_fp = fp
                            done_bytes += actual

            checkpoint = {
                "is_folder": True,
                "folder_done": verified_done,
                "folder_done_paths": verified_paths,
                "partial_rel": partial_rel,
                "partial_offset": partial_offset,
                "partial_fp": partial_fp,
                "done_bytes": done_bytes,
            }
            return entry, checkpoint

        total_size = int(entry.get("size") or 0)
        tmp_path = entry.get("tmp_path") or part_path_for(entry.get("save_path") or "", transfer_id)
        offset = 0
        fp = ""
        if tmp_path and os.path.isfile(tmp_path) and total_size > 0:
            try:
                actual = os.path.getsize(tmp_path)
            except OSError:
                actual = 0
            if 0 < actual <= total_size:
                computed = file_fingerprint(tmp_path, actual)
                if computed:
                    offset = actual
                    fp = computed
        checkpoint = {
            "is_folder": False,
            "offset": offset,
            "fp": fp,
            "done_bytes": offset,
        }
        return entry, checkpoint
