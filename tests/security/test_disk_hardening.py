"""Security tests for disk plaintext hardening (Phases 1-4)."""
import atexit
import base64
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

if not os.environ.get("GINKGO_DATA_DIR"):
    _ISOLATED_DIR = tempfile.mkdtemp(prefix="ginkgo_disk_test_")
    os.environ["GINKGO_DATA_DIR"] = _ISOLATED_DIR
    atexit.register(shutil.rmtree, _ISOLATED_DIR, True)

from cryptography.fernet import Fernet


def _make_wav_bytes(sample_rate: int = 8000, duration_ms: int = 600) -> bytes:
    n_samples = sample_rate * duration_ms // 1000
    pcm = struct.pack("<" + "h" * n_samples, *([1000, -1000] * (n_samples // 2)))
    n = len(pcm)
    header = (
        b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
        + b"data" + struct.pack("<I", n)
    )
    return header + pcm


class _FakeWindow:
    def __init__(self):
        class _Geo:
            def x(self): return 100
            def y(self): return 120
            def width(self): return 900
            def height(self): return 640
        self._g = _Geo()

    def isMaximized(self): return False
    def isFullScreen(self): return False
    def geometry(self): return self._g
    def normalGeometry(self): return self._g


class DiskHardeningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        from data import userdata
        from core import vault, vault_media, window_state
        from networking import ft_resume

        self._saved_dirs = {
            "DATA_DIR": userdata.DATA_DIR,
            "VOICE_DIR": userdata.VOICE_DIR,
            "CLIPBOARD_DIR": userdata.CLIPBOARD_DIR,
            "MY_PROFILE_DIR": userdata.MY_PROFILE_DIR,
            "PEER_PHOTO_DIR": userdata.PEER_PHOTO_DIR,
            "DEFAULT_AVATAR_DIR": userdata.DEFAULT_AVATAR_DIR,
            "TRANSFERS_DIR": userdata.TRANSFERS_DIR,
            "LOG_DIR": userdata.LOG_DIR,
            "LOG_FILE": userdata.LOG_FILE,
            "STATE_FILE": window_state.STATE_FILE,
        }
        userdata.DATA_DIR = str(self.base)
        userdata.VOICE_DIR = str(self.base / "voicenotes")
        userdata.CLIPBOARD_DIR = str(self.base / "clipboard")
        userdata.MY_PROFILE_DIR = str(self.base / "profile")
        userdata.PEER_PHOTO_DIR = str(self.base / "peer_photos")
        userdata.DEFAULT_AVATAR_DIR = str(self.base / "default_avatars")
        userdata.TRANSFERS_DIR = str(self.base / "transfers")
        userdata.LOG_DIR = str(self.base / "logs")
        userdata.LOG_FILE = str(self.base / "logs" / "ginkgo.log")
        window_state.STATE_FILE = str(self.base / "window_state.json")

        self._saved_fernet = vault._fernet
        self._saved_raw32 = vault._raw_key_32
        self._fk = Fernet.generate_key()
        self._raw32 = base64.urlsafe_b64decode(self._fk)
        vault._fernet = Fernet(self._fk)
        vault._raw_key_32 = self._raw32
        vault_media.wipe_ram_caches()
        self._ft_resume = ft_resume

    def tearDown(self):
        from data import userdata
        from core import vault, vault_media, window_state

        vault_media.wipe_ram_caches()
        vault._fernet = self._saved_fernet
        vault._raw_key_32 = self._saved_raw32
        for k, v in self._saved_dirs.items():
            if k == "STATE_FILE":
                window_state.STATE_FILE = v
            else:
                setattr(userdata, k, v)
        self._tmp.cleanup()

    # ---- Phase 1: ResumeStore & Backup export ----

    def test_resume_store_encrypts_and_migrates_legacy(self):
        path = self.base / "transfers" / "resume_state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = {
            "send:tid-secret-99:peer-alice-77": {
                "direction": "send",
                "transfer_id": "tid-secret-99",
                "peer_id": "peer-alice-77",
                "name": "secret_contract.pdf",
                "updated_at": 1e12,
            }
        }
        path.write_text(json.dumps(legacy), encoding="utf-8")

        store = self._ft_resume.ResumeStore(str(path))
        disk_bytes = path.read_bytes()
        self.assertTrue(disk_bytes.startswith(b"gAAAA"))
        self.assertNotIn(b"secret_contract.pdf", disk_bytes)
        self.assertNotIn(b"peer-alice-77", disk_bytes)

        store2 = self._ft_resume.ResumeStore(str(path))
        entry = store2.get("send", "tid-secret-99", "peer-alice-77")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["name"], "secret_contract.pdf")

    def test_export_data_empty_password_creates_plain_zip(self):
        from data import data_transfer

        dest = str(self.base / "out.zip")
        res = data_transfer.export_data(dest, "")
        self.assertFalse(res["encrypted"])
        self.assertTrue(os.path.isfile(dest))
        self.assertEqual(data_transfer.detect_format(dest), "plain")
        with data_transfer.Archive(dest, "") as arc:
            self.assertFalse(arc.encrypted)
            self.assertEqual(arc.manifest["app"], data_transfer.APP_NAME)

    # ---- Phase 2: Managed media encryption & migration ----

    def test_voicenote_and_image_encrypted_on_disk_and_readable(self):
        from core import vault_media
        from networking import sanitize

        wav_path = str(self.base / "voicenotes" / "voice_test.wav")
        wav_raw = _make_wav_bytes(8000, 1000)
        vault_media.write_encrypted(wav_path, wav_raw)

        raw_disk = Path(wav_path).read_bytes()
        self.assertTrue(raw_disk.startswith(b"gAAAA"))
        self.assertNotIn(b"RIFF", raw_disk)
        self.assertNotIn(b"WAVE", raw_disk)
        self.assertTrue(sanitize.looks_like_voicenote(wav_path))
        self.assertEqual(sanitize.voicenote_sample_rate(wav_path), 8000)
        self.assertEqual(sanitize.voicenote_duration_ms(wav_path), 1000)
        self.assertEqual(vault_media.logical_size(wav_path), len(wav_raw))
        self.assertEqual(vault_media.read_bytes(wav_path), wav_raw)

        png_path = str(self.base / "clipboard" / "clipboard_paste_abc12345.png")
        png_raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        vault_media.write_encrypted(png_path, png_raw)
        disk_png = Path(png_path).read_bytes()
        self.assertTrue(disk_png.startswith(b"gAAAA"))
        self.assertNotIn(b"\x89PNG", disk_png)
        self.assertTrue(sanitize.looks_like_image(png_path))
        self.assertEqual(vault_media.logical_size(png_path), len(png_raw))

        tmp = vault_media.materialize_temp_file(png_path)
        self.assertTrue(os.path.isfile(tmp))
        self.assertEqual(Path(tmp).read_bytes(), png_raw)
        vault_media.wipe_ram_caches()
        self.assertFalse(os.path.exists(tmp))

    def test_migrate_legacy_media_reencrypts_plaintext_files(self):
        from core import vault_media

        vp = self.base / "voicenotes" / "old.wav"
        cp = self.base / "clipboard" / "clipboard_paste_old.png"
        pp = self.base / "peer_photos" / "alice.jpg"
        for p, data in (
            (vp, _make_wav_bytes(8000, 600)),
            (cp, b"\x89PNG\r\n\x1a\nlegacy_png"),
            (pp, b"\xff\xd8\xff\xe0legacy_jpg"),
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        migrated = vault_media.migrate_legacy_media()
        self.assertEqual(migrated, 3)
        for p in (vp, cp, pp):
            self.assertTrue(p.read_bytes().startswith(b"gAAAA"))
        self.assertEqual(vault_media.read_bytes(str(cp)), b"\x89PNG\r\n\x1a\nlegacy_png")
        self.assertEqual(vault_media.read_bytes(str(pp)), b"\xff\xd8\xff\xe0legacy_jpg")
        # Second pass should be a no-op
        self.assertEqual(vault_media.migrate_legacy_media(), 0)

    # ---- Phase 3: Log redaction & encrypted window_state ----

    def test_log_redaction_hides_ips_ids_groups_and_home_preserves_versions(self):
        from data import userdata

        home = os.path.expanduser("~")
        raw = (
            f"Ginkgo App 1.01.3 Python 3.10.11 transfer 0123456789abcdef0123456789abcdef "
            f"from 192.168.1.42 group GROUP-Alpha99 in {home}\\Downloads\\doc.pdf"
        )
        redacted = userdata.redact_log_text(raw)
        self.assertIn("1.01.3", redacted)
        self.assertIn("3.10.11", redacted)
        self.assertNotIn("192.168.1.42", redacted)
        self.assertNotIn("0123456789abcdef0123456789abcdef", redacted)
        self.assertNotIn("GROUP-Alpha99", redacted)
        if len(home) > 3:
            self.assertNotIn(home, redacted)
            self.assertIn("<USER_HOME>", redacted)
        self.assertIn("<IP:", redacted)
        self.assertIn("<ID:", redacted)
        self.assertIn("<GROUP:", redacted)

    def test_window_state_encrypted_and_migrates_legacy(self):
        from core import window_state

        p = Path(window_state.STATE_FILE)
        p.write_text(json.dumps({"x": 50, "y": 60, "w": 800, "h": 600, "maximized": False}), encoding="utf-8")
        loaded = window_state.load()
        self.assertEqual(loaded["w"], 800)
        self.assertTrue(p.read_bytes().startswith(b"gAAAA"))

        window_state.save(_FakeWindow(), 260)
        self.assertTrue(p.read_bytes().startswith(b"gAAAA"))
        loaded2 = window_state.load()
        self.assertEqual(loaded2["w"], 900)
        self.assertEqual(loaded2["sidebar"], 260)

    # ---- Phase 4: history.db blind-indexed metadata & v1 -> v2 migration ----

    def test_history_db_blind_indexes_hide_metadata_and_preserve_all_ops(self):
        from data import _history_native as h

        db_path = str(self.base / "history.db")
        eng = h.engine_open(db_path, self._raw32, 15, 300, 32 * 1024 * 1024)
        try:
            peer_id = "peer-secret-uuid-9988"
            group_id = "GROUP-SecretTeam42"
            exact_ep1 = 1735689123.456
            exact_ep2 = 1735775555.789
            m1 = {"msg_id": "mid-secret-001", "type": "text", "epoch": exact_ep1, "content": "halo rahasia"}
            m2 = {"msg_id": "mid-secret-002", "type": "image", "epoch": exact_ep2, "content": "foto.png", "caption": "pantai"}
            m3 = {"msg_id": "mid-secret-003", "type": "voicenote", "epoch": exact_ep2 + 10, "content": "vn.wav"}
            mg = {"msg_id": "mid-grp-001", "type": "text", "epoch": exact_ep2, "content": "pesan grup"}

            h.engine_apply_ops(eng, peer_id, "peer-secret-uuid-9988", [
                (h.OP_APPEND, 0, m1),
                (h.OP_APPEND, 1, m2),
                (h.OP_APPEND, 2, m3),
            ])
            h.engine_apply_ops(eng, group_id, "group-secretteam42", [
                (h.OP_APPEND, 0, mg),
            ])

            total, recent = h.engine_get_recent(eng, peer_id, 15)
            self.assertEqual(total, 3)
            self.assertEqual([r[1]["msg_id"] for r in recent], ["mid-secret-001", "mid-secret-002", "mid-secret-003"])

            found_msg = h.engine_find_message(eng, peer_id, "mid-secret-002", True)
            self.assertIsNotNone(found_msg)
            self.assertEqual(found_msg["caption"], "pantai")

            hits = h.engine_search_disk(eng, peer_id, "rahasia", False)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][1], "mid-secret-001")

            gallery = h.engine_gallery_disk(eng, peer_id)
            self.assertEqual(len(gallery), 1)
            self.assertEqual(gallery[0][1]["msg_id"], "mid-secret-002")

            exported = dict(h.engine_export_all(eng))
            self.assertIn("peer-secret-uuid-9988", exported)
            self.assertIn("group-secretteam42", exported)
            self.assertEqual(len(exported["peer-secret-uuid-9988"]), 3)

            # Rename target
            self.assertTrue(h.engine_rename_target(eng, peer_id, "peer-renamed-1111", "peer-renamed-1111"))
            self.assertEqual(h.engine_total_count(eng, peer_id), 0)
            self.assertEqual(h.engine_total_count(eng, "peer-renamed-1111"), 3)

            # Purge older than exact_ep1 + 100 should only drop m1, not m2/m3
            cnt, dropped = h.engine_purge_older(eng, exact_ep1 + 100.0, [])
            self.assertEqual(cnt, 1)
            self.assertEqual(dropped[0]["msg_id"], "mid-secret-001")

            # Purge groups not in keep set
            removed_grps = h.engine_purge_groups(eng, [])
            self.assertEqual(removed_grps, 1)
            self.assertEqual(h.engine_total_count(eng, group_id), 0)
        finally:
            h.engine_close(eng)

        # Verify raw DB + WAL bytes leak NO plaintext metadata & epoch is day-bucketed
        conn = sqlite3.connect(db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            rows = conn.execute("SELECT target_id, stem, msg_id, epoch, msg_type FROM messages").fetchall()
            self.assertEqual(len(rows), 2)
            for tid, stem, mid, ep, mtype in rows:
                self.assertEqual(len(tid), 32)
                self.assertEqual(len(stem), 32)
                self.assertEqual(len(mid), 32)
                self.assertEqual(len(mtype), 32)
                self.assertEqual(ep % 86400.0, 0.0)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
        finally:
            conn.close()

        raw_db = Path(db_path).read_bytes()
        for forbidden in (
            b"peer-secret-uuid-9988", b"peer-renamed-1111", b"GROUP-SecretTeam42",
            b"group-secretteam42", b"mid-secret-001", b"mid-secret-002", b"mid-secret-003",
            b"voicenote", b"halo rahasia", b"pantai",
        ):
            self.assertNotIn(forbidden, raw_db, f"Plaintext metadata leaked in history.db: {forbidden!r}")

    def test_history_db_v1_to_v2_migration_purges_plaintext_metadata(self):
        from data import _history_native as h

        db_path = str(self.base / "legacy_v1.db")
        f = Fernet(self._fk)
        msg = {"msg_id": "legacy-mid-777", "type": "image", "epoch": 1735689123.5, "content": "old.png", "caption": "sunset"}
        payload = f.encrypt(json.dumps(msg).encode("utf-8"))

        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE messages (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  target_id TEXT NOT NULL,
                  stem TEXT NOT NULL,
                  seq INTEGER NOT NULL,
                  msg_id TEXT,
                  epoch REAL,
                  msg_type TEXT DEFAULT '',
                  payload BLOB NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, msg_type, payload) VALUES (?,?,?,?,?,?,?)",
                ("legacy-peer-bob", "legacy-peer-bob", 0, "legacy-mid-777", 1735689123.5, "image", payload),
            )
            conn.commit()
        finally:
            conn.close()

        # Pre-condition: legacy file actually contains plaintext metadata
        self.assertIn(b"legacy-peer-bob", Path(db_path).read_bytes())

        eng = h.engine_open(db_path, self._raw32, 15, 300, 32 * 1024 * 1024)
        try:
            total, rows = h.engine_get_recent(eng, "legacy-peer-bob", 15)
            self.assertEqual(total, 1)
            self.assertEqual(rows[0][1]["caption"], "sunset")
            self.assertEqual(len(h.engine_gallery_disk(eng, "legacy-peer-bob")), 1)
            exported = dict(h.engine_export_all(eng))
            self.assertIn("legacy-peer-bob", exported)
            self.assertEqual(len(exported["legacy-peer-bob"]), 1)
        finally:
            h.engine_close(eng)

        raw_migrated = Path(db_path).read_bytes()
        for forbidden in (b"legacy-peer-bob", b"legacy-mid-777", b"sunset"):
            self.assertNotIn(forbidden, raw_migrated, f"Legacy plaintext remained after v1->v2 migration: {forbidden!r}")


if __name__ == "__main__":
    unittest.main()
