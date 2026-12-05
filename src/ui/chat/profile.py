"""ProfileManager: foto profil (dengan cache) dan penggantian foto/username.

Terikat ke configreader (menyimpan setting), tapi tidak tahu apa pun soal
LanChatUI. Semua efek ke UI dilakukan lewat callback yang diberikan pemanggil.
"""
import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from config import reader as configreader
from data import userdata as userdata
from utils.icons import icon_path
from networking.sanitize import find_peer_photo
from appearance import resource_path

from .crop_dialog import CropDialog, NameDialog, load_image_for_crop
from .helpers import AVATAR_SIZE, round_pixmap


class ProfileManager:
    def __init__(self, my_id_getter, username_getter, on_username_changed, on_picture_changed=None):
        """
        my_id_getter        : () -> id peer milik kita (untuk tahu mana foto sendiri)
        username_getter     : () -> username saat ini
        on_username_changed : (nama_baru) -> terapkan nama baru ke UI dan jaringan
        on_picture_changed  : () -> (opsional) segarkan UI setelah foto diganti
        """
        self._my_id_getter = my_id_getter
        self._username_getter = username_getter
        self._on_username_changed = on_username_changed
        self._on_picture_changed = on_picture_changed
        self._cache = {}  # (filepath, ukuran) -> QPixmap bulat (sudah dibulatkan; dibuat SEKALI per file)
        # peer_id -> path foto peer itu, dicari di disk SEKALI lalu diingat. Daftar peer
        # dirender ulang sering; tanpa ini tiap render memanggil listdir + getmtime per peer.
        self._peer_path = {}

    def _invalidate_cache(self, filepath: str):
        for key in [k for k in self._cache if k[0] == filepath]:   # semua ukuran file ini
            del self._cache[key]

    def set_peer_photo(self, peer_id: str, filepath: str):
        """Foto peer baru diterima (satu-satunya saat foto peer berubah): perbarui path
        dan buang pixmap lama supaya dimuat ulang."""
        old = self._peer_path.get(peer_id)
        if old:
            self._invalidate_cache(old)
        self._invalidate_cache(filepath)
        self._peer_path[peer_id] = filepath

    def forget_peer(self, peer_id: str):
        """Peer dihapus: lupakan path dan pixmap-nya (file fotonya dihapus oleh jaringan)."""
        old = self._peer_path.pop(peer_id, None)
        if old:
            self._invalidate_cache(old)

    @staticmethod
    def _host_window(parent_widget):
        return parent_widget.window() if parent_widget is not None else QApplication.activeWindow()

    def _remove_old_pictures(self, keep_path: str):
        """Hapus foto profil lama sendiri (my_profile.*) yang ekstensinya beda dari `keep_path`
        (mis. my_profile.png lama saat yang baru my_profile.jpg)."""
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

    def get_pixmap(self, peer_id: str, size: int = AVATAR_SIZE) -> QPixmap:
        if peer_id == self._my_id_getter():
            filepath = configreader.my_pp_path
        else:
            filepath = self._peer_path.get(peer_id)
            if filepath is None:
                # Dicocokkan PERSIS lewat nama file turunan id peer (bukan awalan), dan hanya
                # sekali; selanjutnya dari memori sampai ada foto baru yang diterima.
                filepath = find_peer_photo(peer_id) or resource_path("assets/icons/icon_logo.png")
                self._peer_path[peer_id] = filepath

        cached = self._cache.get((filepath, size))
        if cached is not None:
            return cached

        pixmap = QPixmap(filepath)
        if pixmap.isNull():
            pixmap = QPixmap(size, size)
            pixmap.fill(Qt.GlobalColor.gray)
        rounded = round_pixmap(pixmap, size)
        self._cache[(filepath, size)] = rounded
        return rounded

    def get_group_pixmap(self, size: int = AVATAR_SIZE):
        """Gambar profil grup dari supportfile/grub_profile.png (bulat). None bila file belum ada."""
        path = icon_path("grub_profile")
        if not path:
            return None
        cached = self._cache.get((path, size))
        if cached is not None:
            return cached
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return None
        rounded = round_pixmap(pixmap, size)
        self._cache[(path, size)] = rounded
        return rounded

    def change_picture(self, parent_widget):
        filepath, _ = QFileDialog.getOpenFileName(
            parent_widget, "Choose new profile", "",
            "Image Files (*.png *.jpg *.jpeg *.webp)"
        )
        if not filepath:
            return
        try:
            source = load_image_for_crop(filepath)
            cropped = CropDialog(self._host_window(parent_widget), source).exec()   # 1:1, sudah 200x200
            if cropped is None:
                return  # dibatalkan

            # Foto polos -> JPEG (kecil); punya transparansi -> PNG.
            ext, fmt = (".png", "PNG") if cropped.hasAlphaChannel() else (".jpg", "JPG")
            # Disimpan di folder data pengguna (bukan folder instalasi), dengan nama tetap
            # tanpa username. Ditulis ke file sementara dulu lalu dipindah, supaya foto lama
            # tidak rusak kalau penyimpanan gagal di tengah jalan.
            new_path = os.path.join(userdata.MY_PROFILE_DIR, "my_profile" + ext)
            os.makedirs(userdata.MY_PROFILE_DIR, exist_ok=True)
            tmp_path = new_path + ".tmp" + ext     # ekstensi akhir tetap gambar supaya Qt tahu formatnya
            saved = cropped.save(tmp_path, fmt) if fmt == "PNG" else cropped.save(tmp_path, fmt, 90)
            if not saved:
                try:
                    os.remove(tmp_path)
                except OSError as _exc:
                    userdata.log_ignored("change_picture", _exc)
                raise OSError(f"Could not save the image to {new_path}")
            userdata.replace_file(tmp_path, new_path)

            cfg = configreader.config
            if not cfg.has_section("rootacc"):
                cfg.add_section("rootacc")
            cfg.set("rootacc", "pp_path", new_path)
            configreader.save_config()

            configreader.my_pp_path = new_path
            self._remove_old_pictures(new_path)

            # Bersihkan cache lama supaya foto baru benar-benar dimuat
            # ulang, bukan menampilkan foto lama yang sudah di-cache.
            self._invalidate_cache(new_path)
            if self._on_picture_changed:
                self._on_picture_changed()

            QMessageBox.information(parent_widget, "Success", "Profile photo updated successfully.")
        except Exception as e:
            QMessageBox.critical(parent_widget, "Error", f"Failed to change the profile photo:\n{e}")

    def change_username(self, parent_widget):
        current = self._username_getter()
        new_name = NameDialog(self._host_window(parent_widget), current).exec()
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name or new_name == current:
            return
        try:
            cfg = configreader.config
            if not cfg.has_section("rootacc"):
                cfg.add_section("rootacc")
            cfg.set("rootacc", "username", new_name)
            configreader.save_config()

            # PENTING: identitas peer (my_id) berbasis UUID permanen, BUKAN dari
            # username - jadi ganti nama di sini TIDAK memutus histori chat
            # siapa pun, konsisten dengan keputusan arsitektur UUID.
            self._on_username_changed(new_name)

            QMessageBox.information(parent_widget, "Success", "Name updated successfully.")
        except Exception as e:
            QMessageBox.critical(parent_widget, "Error", f"Failed to change the name:\n{e}")
