"""One-time Windows profile relocation. This module must not import userdata."""
from contextlib import closing, contextmanager
from pathlib import Path
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile

from data import profile_settings

FILES = {"vault.dat", "secrets.dat", "secrets.conf", "secrets.conf.bak", "peers.json",
         "fixed_groups.json", "peer_prefs.json", "storage.json", "window_state.json",
         ".legacy_migrated"}
FOLDERS = {"history", "profile", "peer_photos", "default_avatars", "downloads", "clipboard",
           "voicenotes", "notification_sounds", "call_ringtone", "logs", "transfers",
           "thumbs", "cache", "import_pending", "backups"}
MARKER = ".profile-v1.json"


def known_folder(local):
    import ctypes
    import uuid
    shell = ctypes.WinDLL("shell32")
    ole = ctypes.WinDLL("ole32")
    guid = uuid.UUID("F1B32785-6FBA-4FCF-9D55-7B8E7F157091" if local else
                     "3EB685DB-65F9-4CF6-A03A-E3EF65729F3D")
    result = ctypes.c_void_p()
    if shell.SHGetKnownFolderPath(guid.bytes_le, 0, None, ctypes.byref(result)):
        raise OSError("Windows profile folder is unavailable.")
    try:
        return Path(ctypes.wstring_at(result))
    finally:
        ole.CoTaskMemFree(result)


def _check(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
        raise OSError(f"Profile contains a linked path: {path.name}")


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _inventory(root):
    def visit(path):
        _check(path)
        if path.is_dir():
            for child in path.iterdir():
                yield from visit(child)
        elif path.is_file():
            yield path

    for item in root.iterdir():
        name = item.name
        stale_temp = name.endswith(".tmp") and any(name.startswith(n + ".") for n in FILES | {"config.conf", "theme.json"})
        if stale_temp or name in FILES | FOLDERS or name.startswith("import_failed-") or any(
                name.startswith(n + ".corrupt-") for n in FILES | {"config.conf", "theme.json"}):
            yield from visit(item)
        elif name in {"themes", "theme.json"}:
            for path in visit(item):
                if path.suffix.lower() != ".json" or not profile_settings.portable_theme(path):
                    yield path


def _remap(value, old, new):
    if isinstance(value, str):
        prefix = str(old)
        if (os.path.normcase(value[:len(prefix)]) == os.path.normcase(prefix)
                and value[len(prefix):len(prefix)+1] in ("", "/", "\\")):
            return str(new) + value[len(prefix):]
    if isinstance(value, dict):
        return {k: _remap(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_remap(v, old, new) for v in value]
    return value


def _copy(source, target, old, new):
    parent = new
    for part in target.parent.relative_to(new).parts:
        parent = parent / part
        parent.mkdir(exist_ok=True)
        _check(parent)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        if source == old / "import_pending/staged/config.conf":
            parsed = profile_settings.parse(source.read_text(encoding="utf-8-sig"))
            for section in parsed.sections():
                for key, value in parsed.items(section):
                    parsed.set(section, key, _remap(value, old, new))
            tmp.write_text(profile_settings.dump(parsed), encoding="utf-8")
        elif source == old / "storage.json" or (
                source == old / "transfers/resume_state.json" and not source.read_bytes().lstrip().startswith(b"gAAAA")):
            try:
                data = json.loads(source.read_text(encoding="utf-8-sig"))
            except ValueError:
                shutil.copyfile(source, tmp)
            else:
                tmp.write_text(json.dumps(_remap(data, old, new)), encoding="utf-8")
        else:
            shutil.copyfile(source, tmp)
            if _digest(source) != _digest(tmp):
                raise OSError("Profile copy verification failed.")
        with tmp.open("rb+") as handle:
            os.fsync(handle.fileno())
        if target.exists():
            _check(target)
            if _digest(target) != _digest(tmp):
                raise OSError(f"Conflicting local data: {target.name}. Both copies kept.")
        else:
            tmp.rename(target)
    finally:
        tmp.unlink(missing_ok=True)


def verify_profile(root, bound=False):
    vault = root / "vault.dat"
    db = root / "history" / "history.db"
    secrets = root / "secrets.dat"
    cipher = None
    if vault.exists():
        from cryptography.fernet import Fernet
        from core.windows_dpapi import dpapi
        raw = vault.read_bytes()
        if not raw.startswith(b"DPAPI1:"):
            raise OSError("Unrecognized legacy vault. Migration paused.")
        if bound:
            from core.bound_vault import BoundVault
            cipher = BoundVault(raw)
        else:
            cipher = Fernet(dpapi(raw[7:], False))
        for name in ("secrets.dat", "peers.json", "fixed_groups.json", "peer_prefs.json",
                     "transfers/resume_state.json", "window_state.json"):
            path = root / name
            if path.is_file() and (name == "secrets.dat" or path.read_bytes().lstrip()[:5] == b"gAAAA"):
                cipher.decrypt(path.read_bytes())
    elif db.exists() or secrets.exists():
        raise OSError("Missing legacy vault. Restore vault.dat before migration.")
    if not db.exists():
        return
    # Recover WAL/journal only on a private copy. Leave both profile trees unchanged.
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        for suffix in ("", "-wal", "-journal"):
            part = db.with_name(db.name + suffix)
            if part.exists():
                shutil.copyfile(part, Path(scratch) / part.name)
        with closing(sqlite3.connect(Path(scratch) / db.name)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise OSError("History database integrity check failed.")
            for row in conn.execute("SELECT min(id), max(id), count(*) FROM messages GROUP BY target_id"):
                for number in set(row[:2]):
                    cipher.decrypt(conn.execute("SELECT payload FROM messages WHERE id=?", (number,)).fetchone()[0])


@contextmanager
def _exclusive(local, old):
    from PySide6.QtCore import QLockFile
    lock = QLockFile(str(local / ".migration.lock"))
    if not lock.tryLock(10000):
        raise OSError("Another Ginkgo profile migration is active.")
    try:
        if (old / "ginkgo.lock").exists():
            legacy = QLockFile(str(old / "ginkgo.lock"))
            if not legacy.tryLock(0):
                raise OSError("Close the older GinkgoApp before migrating.")
        yield
    finally:
        if "legacy" in locals() and legacy.isLocked():
            legacy.unlock()
        lock.unlock()


def migrate(old, local, write, verify=verify_profile):
    """Journal only file hashes, never credentials. Resume after any interrupted copy."""
    old, local = Path(old), Path(local)
    old.mkdir(parents=True, exist_ok=True)
    local.mkdir(parents=True, exist_ok=True)
    for path in (old, local):
        _check(path)
    if old.resolve() == local.resolve() or old.resolve() in local.resolve().parents or local.resolve() in old.resolve().parents:
        raise OSError("Roaming and Local must be separate profile folders.")
    marker = local / MARKER
    config = old / "config.conf"
    device = local / "device.conf"
    with _exclusive(local, old):
        state = json.loads(marker.read_text()) if marker.exists() else {}
        if state.get("phase") == "done":
            if (old / "vault.dat").exists() or (old / "secrets.dat").exists():
                raise OSError("Another Roaming profile appeared. Local data has not been replaced.")
            return
        if os.name == "nt":
            import ctypes
            if ctypes.windll.kernel32.GetDriveTypeW(str(old.anchor)) == 4 and any(
                    (old / name).exists() for name in FILES | FOLDERS):
                raise OSError("Shared legacy profile requires manual recovery on the original PC.")
        paths = list(_inventory(old))
        if config.exists():
            _check(config)
        if not state:
            if any((local / name).exists() for name in ("vault.dat", "secrets.dat", "history", "device.conf")):
                raise OSError("Existing Local profile without migration record. Both profiles kept.")
            required = sum(p.stat().st_size for p in paths)
            if shutil.disk_usage(local).free < required + sum(p.stat().st_size for p in paths if p.name.startswith("history.db")):
                raise OSError("Insufficient free space to migrate GinkgoApp.")
            state = {"phase": "copy", "files": {str(p.relative_to(old)): _digest(p) for p in paths},
                     "config": _digest(config) if config.exists() else None}
            write(str(marker), json.dumps(state))
        sources = {str(p.relative_to(old)): p for p in paths}
        if state["phase"] == "copy":
            if set(sources) != set(state["files"]):
                raise OSError("Roaming profile changed during migration.")
            state["targets"] = {}
            for rel, path in sources.items():
                if _digest(path) != state["files"][rel]:
                    raise OSError("Source file changed during migration.")
                _copy(path, local / rel, old, local)
                state["targets"][rel] = _digest(local / rel)
            if config.exists() != (state["config"] is not None):
                raise OSError("Configuration changed during migration.")
            if config.exists():
                if _digest(config) != state["config"]:
                    raise OSError("Configuration changed during migration.")
                parser = profile_settings.parse(config.read_text(encoding="utf-8-sig"))
                for section in parser.sections():
                    for key, value in parser.items(section):
                        parser.set(section, key, _remap(value, old, local))
                portable, values = profile_settings.split(parser)
                write(str(device), values)
                state["device"] = _digest(device)
                state["portable"] = hashlib.sha256(portable.encode()).hexdigest()
            verify(local)
            state["phase"] = "verified"
            write(str(marker), json.dumps(state))
        if state["phase"] != "verified":
            raise OSError("Unsupported migration record.")
        # Verify all destinations before removing even the first original.
        for rel, digest in state["targets"].items():
            parts = Path(rel).parts
            if not parts or Path(rel).anchor or ".." in parts:
                raise OSError("Invalid migration journal.")
            path = local
            for part in parts:
                path = path / part
                _check(path)
            if _digest(path) != digest:
                raise OSError("Migrated data changed. Recovery required.")
        if state.get("device") and _digest(device) != state["device"]:
            raise OSError("Device preferences changed before activation.")
        if state.get("portable") and _digest(config) != state["portable"]:
            if _digest(config) != state["config"]:
                raise OSError("Configuration changed before activation.")
            portable, _ = profile_settings.split(profile_settings.parse(config.read_text(encoding="utf-8-sig")))
            write(str(config), portable)
        for rel, path in sources.items():
            if rel not in state["files"] or _digest(path) != state["files"][rel]:
                raise OSError("Unexpected changes in Roaming. Original retained.")
            if not (local / rel).is_file():
                raise OSError("Missing migrated file. Original retained.")
            path.unlink()
        for folder in sorted({d for path in paths for d in path.parents if old in d.parents},
                             key=lambda d: len(d.parts), reverse=True):
            try:
                folder.rmdir()
            except OSError:
                pass
        for name in FOLDERS:
            try:
                (old / name).rmdir()
            except OSError:
                pass
        write(str(marker), json.dumps({"phase": "done"}))
