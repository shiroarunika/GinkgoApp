"""Opt-in Windows observations for AstraCodeAudit261231. No live peers or OS toasts."""
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def memory(label):
    import win32api
    import win32process

    info = win32process.GetProcessMemoryInfo(win32api.GetCurrentProcess())
    print(label, "working set / peak MiB",
          *(round(info[k] / 2**20, 1) for k in ("WorkingSetSize", "PeakWorkingSetSize")))


def startup(profile):
    from data import userdata

    assert Path(userdata.DATA_DIR) == profile
    stale = profile / "cache/view_tmp/view_12345678_sample.png"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"synthetic external preview")
    legacy = Path(userdata.CLIPBOARD_DIR) / "sample.bin"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"a" * (8 * 2**20))
    memory("Before config import")
    from config import reader
    from core import vault, vault_media

    memory("After config import")
    assert vault_media.is_encrypted_file(str(legacy))
    assert vault_media.read_bytes(str(legacy)) == b"a" * (8 * 2**20)
    print("Context enabled", reader.get_show_notification_context(),
          "old preview exists after config import", stale.exists())
    print("Temp files removed by explicit cleanup", vault_media.cleanup_temp_files())
    assert not stale.exists()
    pending = legacy.with_name("pending.bin")
    pending.write_bytes(b"synthetic pending media")
    with patch.object(vault_media, "write_encrypted", side_effect=OSError("test only")) as write:
        failures = vault.reencrypt_legacy_files()
        assert write.called
    print("Reported failures", failures, "plaintext remains", pending.read_bytes() == b"synthetic pending media")
    vault.reencrypt_legacy_files()
    assert vault_media.is_encrypted_file(str(pending))


def receive(ui, app):
    from config import reader
    from networking.msg_incoming import IncomingRouter
    from utils import notif_helper as toast

    ctx = SimpleNamespace(callbacks=SimpleNamespace(on_message=ui._on_message_threadsafe))
    submit = Mock()
    router = IncomingRouter(ctx, {}, submit, None, Mock(), None, None, None, lambda: (1800, 8192))
    packet = dict(id="peer", text="synthetic text", msg_id="one")
    ready = threading.Event()
    show = Mock(side_effect=lambda *args: ready.set())
    with patch.object(reader, "notification_enabled", True), \
            patch.multiple(toast, _show_now=show, flash_taskbar=Mock(), _sound_plan=lambda _: None), \
            patch.object(ui, "_refresh_peer_list") as refresh, \
            patch.object(ui, "_bump_peer_order") as bump:
        with ThreadPoolExecutor(1) as pool:
            pool.submit(router.on_message, packet, ("127.0.0.1", 0)).result(timeout=5)
        print("Before Qt events: ACK submissions", submit.call_count,
              "cached messages", ui.history.cached_message_count("peer"))
        app.processEvents()
        assert ready.wait(3)
        title, body, _, icon, _ = show.call_args.args
        print("Toast", title, body, "avatar present", bool(icon))
        assert body == toast.HIDDEN_CONTEXT_TEXT
        print("Sidebar refresh / reorder requests", refresh.call_count, bump.call_count)
    ui.history.flush()
    assert ui.history.cached_message_count("peer") == 1
    assert len(ui.history.search_messages("peer", "synthetic")) == 1


def cache(ui):
    from PySide6.QtGui import QPixmap
    from ui.chat import thumbnails

    history = ui.history
    ui._open_chat_with("peer")
    ui._close_active_chat()
    history.evict_idle(ttl_seconds=0)
    print("After close: UI / native active, cached", ui.active_peer_id,
          history.cache_stats()["active_peer"], history.cached_message_count("peer"))
    history.set_active_peer("")
    history.evict_idle(ttl_seconds=0)
    print("After clearing active + eviction", history.cached_message_count("peer"))
    ui._open_chat_with("peer")
    memory("Chat open")
    if "--small-cache" in sys.argv:
        thumbnails.MEM_CACHE_ITEMS = 24
    print("Thumbnail limit", thumbnails.MEM_CACHE_ITEMS)
    for i in range(300):
        pm = QPixmap(400, 400)
        pm.fill()
        pm.setDevicePixelRatio(2)
        thumbnails._mem_put(str(i), pm, pm.size(), fast_key=i)
        if i in (23, 299):
            memory(f"{i + 1} synthetic thumbnails")
    ui.wipe_sensitive_ram()
    print("After wipe: messages, avatar, thumbnail, fast", history.cached_message_count("peer"),
          len(ui.profile._cache), len(thumbnails._mem), len(thumbnails._mem_fast))
    memory("After wipe")
    ui._append_message("peer", "Demo", "text", "synthetic hidden", msg_id="two")
    history.flush()
    print("Hidden append: cached messages", history.cached_message_count("peer"))
    ui.restore_after_ram_wipe()
    assert len(history.search_messages("peer", "synthetic")) == 2


def search_and_export(ui, profile):
    from data import data_transfer

    history = ui.history
    for i in range(998):
        history.append("peer", dict(type="text", content="synthetic", msg_id=f"extra{i}"))
    history.flush()
    with patch.object(history, "search_messages", wraps=history.search_messages) as search, \
            patch.object(ui, "_jump_to_search_match"):
        for query in ("s", "sy", "syn", "synt"):
            ui.chat_search_bar.input.setText(query)
        print("Four edits: searches, final results", search.call_count, len(ui._search_matches))
    memory("Before export")
    result = data_transfer.export_data(str(profile / "audit.ginkgobak"), os.urandom(16).hex())
    assert result["encrypted"] and not result["skipped"]
    memory("After export")


def check_crypto():
    from networking import shared
    from networking.cipher import FileOpener, FileSealer, SecureChannelError, new_stream_salt

    fields = {"id": "demo", "username": "Demo"}
    sig = shared.sign_discovery(fields)
    assert shared.verify_discovery(fields, sig, shared.my_public_key_b64())
    assert not shared.verify_discovery(dict(fields, username="Other"), sig, shared.my_public_key_b64())
    print("Discovery verified, edited name rejected, signed required", shared.require_signed_discovery())
    args = os.urandom(32), new_stream_salt(), "alice", "bob"
    writer, reader = FileSealer(*args), FileOpener(*args)
    for data in (b"first", b"second"):
        frame = writer.seal(data)
        assert int.from_bytes(frame[:4], "big") == len(frame) - 4
        assert reader.open(frame[4:]) == data
    try:
        reader.open(frame[4:])
    except SecureChannelError:
        print("Two frames decoded, repeated frame rejected")
    else:
        raise AssertionError("Repeated frame accepted")


def run(profile):
    os.environ.update(GINKGO_DATA_DIR=str(profile), QT_QPA_PLATFORM="offscreen")
    os.environ.pop("GINKGO_SETUP_MODE", None)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    startup(profile)
    from PySide6.QtWidgets import QApplication
    from ui.pages.lan_chat import LanChatUI

    app = QApplication([])
    with patch("utils.unc_paths.refresh_async"):
        ui = LanChatUI("Demo", defer_network=True)
    ui.net = Mock(my_id="me")
    ui.net.get_peers.return_value = {"peer": dict(username="Demo", status="online", key_state="trusted")}
    ui.net.get_peer_security_status.return_value = {}
    ui.net.get_key_info.return_value = {}
    try:
        receive(ui, app)
        with patch("utils.notif_helper.flash_taskbar"):
            cache(ui)
        search_and_export(ui, profile)
        check_crypto()
    finally:
        ui.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        run(Path(folder))
