"""Encrypted SQLite chat history store (WAL mode, per-message vault encryption, O(1) append/update/delete).

Replaces full-file encrypted JSON rewrites with an indexed SQLite database (`history.db`).
Legacy `<stem>.json` files in `base_dir` are automatically migrated once on first access and
removed only after the SQLite transaction commits.
"""
import json
import os
import sqlite3
import threading

from core import vault as vault
from data import history_crypto as history_crypto
from data import userdata as userdata

DB_FILENAME = "history.db"
DB_SIDECARS = (DB_FILENAME, f"{DB_FILENAME}-wal", f"{DB_FILENAME}-shm", f"{DB_FILENAME}-journal")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id TEXT NOT NULL,
    stem      TEXT NOT NULL,
    seq       INTEGER NOT NULL,
    msg_id    TEXT,
    epoch     REAL,
    payload   BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_target_seq ON messages(target_id, seq);
CREATE INDEX IF NOT EXISTS idx_messages_stem ON messages(stem);
CREATE INDEX IF NOT EXISTS idx_messages_epoch ON messages(epoch) WHERE epoch IS NOT NULL AND epoch > 0;
"""


def _encode_msg(msg: dict) -> bytes:
    raw = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return vault.encrypt(raw)


def _decode_msg(blob: bytes):
    raw, _legacy = vault.decode_stored(bytes(blob), allow_plaintext=False)
    obj = json.loads(raw.decode("utf-8-sig"))
    return obj if isinstance(obj, dict) else None


def _msg_epoch(msg: dict):
    ep = msg.get("epoch") if isinstance(msg, dict) else None
    return float(ep) if isinstance(ep, (int, float)) and ep > 0 else None


def _msg_id(msg: dict):
    mid = msg.get("msg_id") if isinstance(msg, dict) else None
    return str(mid) if mid else None


class HistoryStore:
    """Thread-safe encrypted SQLite store for chat messages."""

    def __init__(self, base_dir: str = userdata.HISTORY_DIR):
        self.base_dir = base_dir
        self.db_path = os.path.join(base_dir, DB_FILENAME)
        self._lock = threading.RLock()
        self._conn = None

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is not None:
                return self._conn
            os.makedirs(self.base_dir, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.executescript(_SCHEMA)
            self._conn = conn
            return conn

    def close(self):
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error as _exc:
                    userdata.log_ignored("HistoryStore.close", _exc)

    # ------------------------------------------------------------------
    # Legacy JSON -> SQLite automatic one-time migration
    def _legacy_json_candidates(self, target_id: str) -> list[str]:
        stem = userdata.file_stem_for_id(target_id)
        out = [os.path.join(self.base_dir, f"{stem}.json")]
        legacy = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(target_id))
        old_path = os.path.join(self.base_dir, f"{legacy}.json")
        if os.path.normcase(old_path) != os.path.normcase(out[0]):
            out.append(old_path)
        return out

    def _migrate_legacy_for_target(self, target_id: str):
        stem = userdata.file_stem_for_id(target_id)
        for path in self._legacy_json_candidates(target_id):
            if not os.path.isfile(path):
                continue
            data = history_crypto.load_history_decrypted(path)
            msgs = data.get("messages") or []
            conn = self._connect()
            with self._lock:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), -1) FROM messages WHERE target_id = ?",
                    (target_id,),
                ).fetchone()
                next_seq = (row[0] + 1) if row else 0
                rows = [
                    (target_id, stem, next_seq + i, _msg_id(m), _msg_epoch(m), _encode_msg(m))
                    for i, m in enumerate(msgs) if isinstance(m, dict)
                ]
                with conn:
                    if rows:
                        conn.executemany(
                            "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, payload) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            rows,
                        )
            try:
                os.remove(path)
            except OSError as _exc:
                userdata.log_ignored("HistoryStore.migrate_remove", _exc)

    # ------------------------------------------------------------------
    # Read / Write
    def load_chat(self, target_id: str) -> tuple[list[dict], list[int]]:
        """Load all messages for `target_id` ordered by seq. Auto-migrates legacy JSON if present."""
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            conn = self._connect()
            cur = conn.execute(
                "SELECT seq, payload FROM messages WHERE target_id = ? ORDER BY seq ASC",
                (target_id,),
            )
            msgs, seqs = [], []
            corrupt = 0
            for seq, blob in cur:
                try:
                    msg = _decode_msg(blob)
                except Exception:
                    corrupt += 1
                    continue
                if msg is not None:
                    msgs.append(msg)
                    seqs.append(int(seq))
            if corrupt:
                userdata.log(f"[WARN] History {target_id!r}: {corrupt} corrupted row(s) skipped.")
            return msgs, seqs

    def apply_ops(self, target_id: str, ops: list) -> None:
        """Apply a batch of pre-serialized/pre-encrypted operations in a single SQLite transaction.

        Each op is one of:
          ("append", seq, msg_id, epoch, encrypted_blob)
          ("update", seq, msg_id, epoch, encrypted_blob)
          ("delete", seq)
          ("replace", [(seq, msg_id, epoch, encrypted_blob), ...])
        """
        if not ops:
            return
        stem = userdata.file_stem_for_id(target_id)
        conn = self._connect()
        with self._lock:
            with conn:
                for op in ops:
                    kind = op[0]
                    if kind == "append":
                        _, seq, mid, ep, blob = op
                        conn.execute(
                            "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, payload) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (target_id, stem, seq, mid, ep, blob),
                        )
                    elif kind == "update":
                        _, seq, mid, ep, blob = op
                        cur = conn.execute(
                            "UPDATE messages SET msg_id = ?, epoch = ?, payload = ? "
                            "WHERE target_id = ? AND seq = ?",
                            (mid, ep, blob, target_id, seq),
                        )
                        if cur.rowcount == 0:
                            conn.execute(
                                "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, payload) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                (target_id, stem, seq, mid, ep, blob),
                            )
                    elif kind == "delete":
                        _, seq = op
                        conn.execute(
                            "DELETE FROM messages WHERE target_id = ? AND seq = ?",
                            (target_id, seq),
                        )
                    elif kind == "replace":
                        _, rows = op
                        conn.execute("DELETE FROM messages WHERE target_id = ?", (target_id,))
                        if rows:
                            conn.executemany(
                                "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, payload) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                [(target_id, stem, s, mid, ep, blob) for (s, mid, ep, blob) in rows],
                            )

    @staticmethod
    def prepare_ops(raw_ops: list) -> list:
        """Encrypt message dicts outside the HistoryManager memory lock."""
        prepared = []
        for op in raw_ops:
            kind = op[0]
            if kind in ("append", "update"):
                _, seq, msg = op
                prepared.append((kind, seq, _msg_id(msg), _msg_epoch(msg), _encode_msg(msg)))
            elif kind == "delete":
                prepared.append(op)
            elif kind == "replace":
                _, pairs = op
                prepared.append((
                    "replace",
                    [(seq, _msg_id(m), _msg_epoch(m), _encode_msg(m)) for seq, m in pairs if isinstance(m, dict)],
                ))
        return prepared

    # ------------------------------------------------------------------
    # Maintenance & Retention
    def purge_older_than(self, cutoff: float, exclude_targets=()) -> tuple[int, list[dict]]:
        """Delete messages older than `cutoff` for uncached chats via indexed SQL query."""
        dropped = []
        with self._lock:
            conn = self._connect()
            excl = list(exclude_targets)
            if excl:
                ph = ",".join("?" for _ in excl)
                sql = (
                    f"SELECT id, payload FROM messages "
                    f"WHERE epoch IS NOT NULL AND epoch > 0 AND epoch < ? AND target_id NOT IN ({ph})"
                )
                params = [float(cutoff), *excl]
            else:
                sql = "SELECT id, payload FROM messages WHERE epoch IS NOT NULL AND epoch > 0 AND epoch < ?"
                params = [float(cutoff)]
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return 0, dropped
            ids = []
            for row_id, blob in rows:
                ids.append((row_id,))
                try:
                    msg = _decode_msg(blob)
                    if msg is not None:
                        dropped.append(msg)
                except Exception:
                    pass
            with conn:
                conn.executemany("DELETE FROM messages WHERE id = ?", ids)
            return len(ids), dropped

    def purge_groups(self, keep_stems: set[str]) -> int:
        """Delete temporary group chats (`stem` starting with 'group-' and not in `keep_stems`)."""
        removed = 0
        with self._lock:
            conn = self._connect()
            stems = [
                r[0] for r in conn.execute(
                    "SELECT DISTINCT stem FROM messages WHERE lower(stem) LIKE 'group-%'"
                ).fetchall()
            ]
            drop_stems = [s for s in stems if s.lower() not in keep_stems]
            if drop_stems:
                with conn:
                    conn.executemany("DELETE FROM messages WHERE stem = ?", [(s,) for s in drop_stems])
                removed += len(drop_stems)
        return removed

    def delete_chat(self, target_id: str) -> tuple[bool, list[dict]]:
        """Delete all rows for `target_id` and return (existed, dropped_messages)."""
        dropped = []
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            conn = self._connect()
            rows = conn.execute(
                "SELECT payload FROM messages WHERE target_id = ?",
                (target_id,),
            ).fetchall()
            for (blob,) in rows:
                try:
                    msg = _decode_msg(blob)
                    if msg is not None:
                        dropped.append(msg)
                except Exception:
                    pass
            with conn:
                cur = conn.execute("DELETE FROM messages WHERE target_id = ?", (target_id,))
            return cur.rowcount > 0, dropped

    def export_all_chats(self) -> list[tuple[str, bytes]]:
        """Export every chat as (stem, json_bytes) for portable backup archives."""
        if not os.path.isfile(self.db_path):
            return []
        out = []
        with self._lock:
            conn = self._connect()
            targets = conn.execute(
                "SELECT DISTINCT target_id, stem FROM messages ORDER BY stem ASC"
            ).fetchall()
            for target_id, stem in targets:
                cur = conn.execute(
                    "SELECT payload FROM messages WHERE target_id = ? ORDER BY seq ASC",
                    (target_id,),
                )
                msgs = []
                for (blob,) in cur:
                    try:
                        msg = _decode_msg(blob)
                        if msg is not None:
                            msgs.append(msg)
                    except Exception:
                        continue
                payload = history_crypto.serialize_history({"messages": msgs})
                out.append((stem, payload))
        return out
