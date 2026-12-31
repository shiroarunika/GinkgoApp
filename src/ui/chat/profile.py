import os
from collections import OrderedDict

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from core import vault_media as vault_media
from data import userdata as userdata
from utils import icons as icons
from utils.icons import icon_path
from networking.sanitize import find_peer_photo
from appearance import resource_path, theme

from .crop_dialog import CropDialog, NameDialog, load_image_for_crop
from .default_avatar import (
    ensure_default_avatar_jpg,
    is_legacy_default_logo,
    remove_default_avatar_jpgs,
)
from .helpers import AVATAR_SIZE, round_pixmap, safe_message_box


class ProfileManager:
    MAX_CACHE_ITEMS = 256

    def __init__(self, my_id_getter, username_getter, on_username_changed,
                 on_picture_changed=None, on_missing_photo=None, peer_name_getter=None):
        self._my_id_getter = my_id_getter
        self._username_getter = username_getter
        self._on_username_changed = on_username_changed
        self._on_picture_changed = on_picture_changed
        self._on_missing_photo = on_missing_photo
        self._peer_name_getter = peer_name_getter
        self._cache = OrderedDict()
        self._peer_path = {}
        self._peer_is_default = set()
        self._peer_default_name = {}

    def _safe_my_id(self) -> str:
        try:
            return self._my_id_getter() or ""
        except Exception:
            return getattr(configreader, "my_uuid", "") or ""

    def _peer_display_name(self, peer_id: str, fallback: str = None) -> str:
        if fallback and fallback.strip():
            return fallback.strip()
        if self._peer_name_getter is not None:
            try:
                resolved = self._peer_name_getter(peer_id)
                if resolved and resolved.strip():
                    return resolved.strip()
            except Exception:
                _log_handled("[PROFILE] _peer_display_name | Peer name lookup failed")
        return peer_id

    def ensure_my_default_avatar(self) -> str:
        if configreader.has_custom_pp():
            return configreader.my_pp_path
        my_id = self._safe_my_id()
        try:
            name = (self._username_getter() or "").strip()
        except Exception:
            name = ""
        name = name or configreader.username
        generated = ensure_default_avatar_jpg(
            userdata.MY_PROFILE_DIR, "my_default", name, color_seed=my_id or name,
        )
        if generated:
            old = configreader.my_pp_path
            if old != generated:
                if old:
                    self._invalidate_cache(old)
                configreader.my_pp_path = generated
            return generated
        return configreader.my_pp_path

    def _invalidate_cache(self, filepath: str):
        for key in [k for k in self._cache if k[0] == filepath]:
            del self._cache[key]

    def clear_cache(self):
        self._cache.clear()

    def set_peer_photo(self, peer_id: str, filepath: str):
        old = self._peer_path.get(peer_id)
        if is_legacy_default_logo(filepath):
            if old:
                self._invalidate_cache(old)
            self._peer_path.pop(peer_id, None)
            self._peer_is_default.discard(peer_id)
            self._peer_default_name.pop(peer_id, None)
            return
        if old:
            self._invalidate_cache(old)
        self._invalidate_cache(filepath)
        self._peer_is_default.discard(peer_id)
        self._peer_default_name.pop(peer_id, None)
        remove_default_avatar_jpgs(userdata.DEFAULT_AVATAR_DIR, userdata.file_stem_for_id(peer_id))
        self._peer_path[peer_id] = filepath

    def forget_peer(self, peer_id: str):
        old = self._peer_path.pop(peer_id, None)
        self._peer_is_default.discard(peer_id)
        self._peer_default_name.pop(peer_id, None)
        remove_default_avatar_jpgs(userdata.DEFAULT_AVATAR_DIR, userdata.file_stem_for_id(peer_id))
        if old:
            self._invalidate_cache(old)

    @staticmethod
    def _host_window(parent_widget):
        return parent_widget.window() if parent_widget is not None else QApplication.activeWindow()

    def _remove_old_pictures(self, keep_path: str):
        folder = os.path.dirname(keep_path)
        keep = os.path.abspath(keep_path)
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            full = os.path.join(folder, "my_profile" + ext)
            if os.path.abspath(full) == keep or not os.path.exists(full):
                continue
            try:
                os.remove(full)
            except OSError:
                continue
            self._invalidate_cache(full)

    def get_pixmap(self, peer_id: str, size: int = AVATAR_SIZE, name: str = None) -> QPixmap:
        if peer_id == self._safe_my_id():
            filepath = configreader.my_pp_path if configreader.has_custom_pp() else self.ensure_my_default_avatar()
        else:
            filepath = self._peer_path.get(peer_id)
            if filepath is None:
                found = find_peer_photo(peer_id)
                is_legacy_logo = bool(found and is_legacy_default_logo(found))
                if found and not is_legacy_logo:
                    filepath = found
                    self._peer_path[peer_id] = filepath
                    self._peer_is_default.discard(peer_id)
                    self._peer_default_name.pop(peer_id, None)
                else:
                    display_name = self._peer_display_name(peer_id, fallback=name)
                    generated = ensure_default_avatar_jpg(
                        userdata.DEFAULT_AVATAR_DIR,
                        userdata.file_stem_for_id(peer_id),
                        display_name,
                        color_seed=peer_id,
                    )
                    filepath = generated or resource_path("assets/icons/icon_logo.png")
                    self._peer_path[peer_id] = filepath
                    self._peer_is_default.add(peer_id)
                    self._peer_default_name[peer_id] = display_name
                    if found is None and self._on_missing_photo is not None:
                        try:
                            self._on_missing_photo(peer_id)
                        except Exception as _exc:
                            userdata.log_ignored("on_missing_photo", _exc)
            elif peer_id in self._peer_is_default:
                display_name = self._peer_display_name(peer_id, fallback=name)
                if display_name != self._peer_default_name.get(peer_id):
                    generated = ensure_default_avatar_jpg(
                        userdata.DEFAULT_AVATAR_DIR,
                        userdata.file_stem_for_id(peer_id),
                        display_name,
                        color_seed=peer_id,
                    )
                    if generated and generated != filepath:
                        self._invalidate_cache(filepath)
                        filepath = generated
                        self._peer_path[peer_id] = filepath
                    self._peer_default_name[peer_id] = display_name

        key = (filepath, size)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached

        pixmap = vault_media.load_qpixmap(filepath)
        if pixmap.isNull():
            fallback = QPixmap(size, size)
            fallback.fill(Qt.GlobalColor.gray)
            return round_pixmap(fallback, size)
        rounded = round_pixmap(pixmap, size)
        self._cache[key] = rounded
        self._cache.move_to_end(key)
        while len(self._cache) > self.MAX_CACHE_ITEMS:
            self._cache.popitem(last=False)
        return rounded

    def get_group_pixmap(self, size: int = AVATAR_SIZE):
        path = icon_path("group_icon")
        if not path:
            return None
        tint = theme.text.primary
        key = (path, size, tint)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        pixmap = icons.pixmap("group_icon", size, tint=tint)
        if pixmap is None or pixmap.isNull():
            return None
        rounded = round_pixmap(pixmap, size)
        self._cache[key] = rounded
        return rounded

    def change_picture(self, parent_widget):
        filepath, _ = QFileDialog.getOpenFileName(
            parent_widget, "Choose new profile", "",
            "Image Files (*.png *.jpg *.jpeg *.webp)"
        )
        if not filepath:
            return
        try:
            host = self._host_window(parent_widget)
            if host is None:
                return
            source = load_image_for_crop(filepath)
            cropped = CropDialog(host, source).exec()
            if cropped is None:
                return

            ext, fmt = (".png", "PNG") if cropped.hasAlphaChannel() else (".jpg", "JPG")
            new_path = os.path.join(userdata.MY_PROFILE_DIR, "my_profile" + ext)
            os.makedirs(userdata.MY_PROFILE_DIR, exist_ok=True)
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            try:
                saved = cropped.save(buf, fmt) if fmt == "PNG" else cropped.save(buf, fmt, 90)
                raw_bytes = bytes(buf.data()) if saved else b""
            finally:
                buf.close()
            if not saved or not raw_bytes:
                raise OSError(f"Could not save the image to {new_path}")
            vault_media.write_encrypted(new_path, raw_bytes)

            cfg = configreader.config
            with configreader._config_lock:
                if not cfg.has_section("rootacc"):
                    cfg.add_section("rootacc")
                cfg.set("rootacc", "pp_path", new_path)
            configreader.save_config()

            configreader.my_pp_path = new_path
            self._remove_old_pictures(new_path)
            remove_default_avatar_jpgs(userdata.MY_PROFILE_DIR, "my_default")

            self._invalidate_cache(new_path)
            if self._on_picture_changed:
                self._on_picture_changed()

            safe_message_box(parent_widget, QMessageBox.Icon.Information, "Success",
                             "Profile photo updated successfully.")
        except Exception as e:
            safe_message_box(parent_widget, QMessageBox.Icon.Critical, "Error",
                             f"Failed to change the profile photo:\n{e}")

    def change_username(self, parent_widget):
        host = self._host_window(parent_widget)
        if host is None:
            return
        current = self._username_getter()
        new_name = NameDialog(host, current).exec()
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name or new_name == current:
            return
        try:
            cfg = configreader.config
            with configreader._config_lock:
                if not cfg.has_section("rootacc"):
                    cfg.add_section("rootacc")
                cfg.set("rootacc", "username", new_name)
            configreader.save_config()

            self._on_username_changed(new_name)

            safe_message_box(parent_widget, QMessageBox.Icon.Information, "Success",
                             "Name updated successfully.")
        except Exception as e:
            safe_message_box(parent_widget, QMessageBox.Icon.Critical, "Error",
                             f"Failed to change the name:\n{e}")
