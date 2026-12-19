"""Halaman Data Management: import/export semua data aplikasi, folder file yang diterima, batas
transfer file, dan retensi riwayat pesan.

Logika ada di data_transfer.py; halaman ini hanya meminta password, memilih file, menjalankan kerja
berat di thread terpisah, dan menampilkan hasilnya. Impor baru diterapkan saat aplikasi dijalankan
ulang (lihat data_transfer.apply_pending_import_early)."""
import os
import time

from PySide6.QtCore import QRectF, Qt, QThread, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QProgressDialog, QPushButton, QVBoxLayout, QWidget)

from config import reader as configreader
from data import data_transfer as data_transfer
from data import userdata as userdata
from data import storage_info as storage_info
from ui.chat import thumbnails as thumbnails
from ui.chat.password_dialog import PasswordDialog
from ui.pages.settings_widgets import _hint_label, _section_title, restart_application
from ui.components.step_slider import StepSlider
from appearance import qfont, theme

RETENTION_MODES = list(configreader.HISTORY_RETENTION_DAYS)      # urutan titik slider
RETENTION_LABELS = {"7d": "7 Days", "30d": "1 Month", "1y": "1 Year", "never": "Never"}
MAX_AUTO_DOWNLOAD_LIMIT_MB = 1_000_000
LOW_SPACE_BYTES = 1024 ** 3            # sisa disk di bawah ini (atau di bawah 5%) ditandai merah
LOW_SPACE_FRACTION = 0.05
STORAGE_RESCAN_SECONDS = 5.0           # buka ulang halaman dalam jeda ini tidak memindai ulang
TIMEOUT_RANGE = (5, 3600)      # 3600 = 1 jam = MAX_APPROVAL_TIMEOUT di networking/ft_helpers.py


def _fmt_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def _message_of(exc: Exception) -> str:
    if isinstance(exc, data_transfer.DataTransferError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


class _Job(QThread):
    """Menjalankan fn() di thread terpisah (scrypt dan kompresi bisa memakan beberapa detik)."""
    succeeded = Signal(object)
    failed = Signal(object)          # instance Exception

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            result = self._fn()
        except Exception as exc:     # noqa: BLE001 - diteruskan ke UI apa adanya
            self.failed.emit(exc)
            return
        self.succeeded.emit(result)


class _UsageBar(QWidget):
    """Batang tipis pemakaian disk: bagian terisi = terpakai; merah kalau sisa ruang menipis."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(8)
        self._fraction = 0.0
        self._warn = False

    def set_usage(self, fraction: float, warn: bool = False):
        self._fraction = max(0.0, min(1.0, fraction))
        self._warn = warn
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        rect = QRectF(self.rect())
        radius = rect.height() / 2
        p.setBrush(QColor(theme.dialog.input_border))
        p.drawRoundedRect(rect, radius, radius)
        if self._fraction > 0:
            width = max(rect.height(), rect.width() * self._fraction)
            p.setBrush(QColor(theme.status.failed if self._warn else theme.dialog.input_focus))
            p.drawRoundedRect(QRectF(rect.x(), rect.y(), width, rect.height()), radius, radius)
        p.end()


class DataUI(QWidget):
    """Halaman Data Management. `btn_back` dihubungkan oleh MainWindow (kembali ke Lan Chat).

    on_before_export: dipanggil sebelum ekspor (mis. menulis histori yang masih tertunda ke disk).
    on_retention_changed: dipanggil sesudah pilihan retensi disimpan (langsung membersihkan histori)."""

    MIN_PASSWORD = 8

    def __init__(self, on_before_export=None, on_retention_changed=None, embedded: bool = True, parent=None):
        super().__init__(parent)
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._on_before_export = on_before_export
        self._on_retention_changed = on_retention_changed
        self._embedded = embedded
        self._jobs = set()           # jaga thread tetap direferensikan sampai selesai
        self._job_busy = False
        self._closing = False
        self._storage_busy = False
        self._storage_rerun = False
        self._storage_scanned_at = 0.0
        self._build()

    # ------------------------------------------------------------------
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # Impor yang sudah disiapkan tapi belum diterapkan (hanya tampil bila ada)
        self.pending_box = QFrame()
        self.pending_box.setObjectName("pendingBox")
        self.pending_box.setStyleSheet(
            f"QFrame#pendingBox {{ background-color: {theme.dialog.input_background}; border-radius: 8px; }}")
        pend = QHBoxLayout(self.pending_box)
        pend.setContentsMargins(12, 8, 12, 8)
        self.pending_label = QLabel()
        self.pending_label.setWordWrap(True)
        self.pending_label.setStyleSheet("background: transparent;")
        pend.addWidget(self.pending_label, stretch=1)
        self.btn_restart = QPushButton("Restart now")
        self.btn_restart.clicked.connect(restart_application)
        pend.addWidget(self.btn_restart)
        self.btn_discard = QPushButton("Discard")
        self.btn_discard.clicked.connect(self._discard_pending)
        pend.addWidget(self.btn_discard)
        self.pending_box.hide()
        root.addWidget(self.pending_box)

        # --- Import / Export ---
        root.addWidget(_section_title("Import/Export Data:"))
        row = QHBoxLayout()
        self.btn_import = QPushButton("Import")
        self.btn_import.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_import.setToolTip("Restore chats, contacts, identity and settings from a backup file")
        self.btn_import.clicked.connect(self._import_clicked)
        row.addWidget(self.btn_import)
        self.btn_export = QPushButton("Export")
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.setToolTip("Save chats, contacts, identity and settings to one file (password optional)")
        self.btn_export.clicked.connect(self._export_clicked)
        row.addWidget(self.btn_export)
        row.addStretch(1)
        root.addLayout(row)

        root.addSpacing(12)

        # --- Folder file yang diterima ---
        root.addWidget(_section_title("Saved files:"))
        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setReadOnly(True)
        row.addWidget(self.path_edit, stretch=1)
        self.btn_change = QPushButton("Change...")
        self.btn_change.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_change.setToolTip("New files are saved here. Files you already received stay where they are.")
        self.btn_change.clicked.connect(self._change_saved_folder)
        row.addWidget(self.btn_change)
        root.addLayout(row)

        root.addSpacing(12)

        # --- Penyimpanan: pemakaian, sisa disk, cache ---
        root.addWidget(_section_title("Storage:"))
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(4)
        self.lbl_saved_size = self._add_storage_row(grid, 0, "Saved files:")
        self.lbl_disk_free = self._add_storage_row(grid, 1, "Free space on disk:")
        self.disk_bar = _UsageBar()
        grid.addWidget(self.disk_bar, 2, 1)
        self.lbl_app_data = self._add_storage_row(grid, 3, "App data (chats, contacts, voice notes):")
        self.lbl_cache = self._add_storage_row(grid, 4, "Image cache:")
        root.addLayout(grid)
        row = QHBoxLayout()
        self.btn_clear_cache = QPushButton("Clear cache")
        self.btn_clear_cache.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear_cache.setToolTip("Delete the image thumbnails stored by the app. They are rebuilt when needed.")
        self.btn_clear_cache.clicked.connect(self._clear_cache)
        row.addWidget(self.btn_clear_cache)
        self.btn_refresh_storage = QPushButton("Refresh")
        self.btn_refresh_storage.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_storage.clicked.connect(lambda: self._refresh_storage(force=True))
        row.addWidget(self.btn_refresh_storage)
        row.addStretch(1)
        root.addLayout(row)
        root.addWidget(_hint_label(
            "*Free space is the disk that holds your saved files folder. The image cache is rebuilt "
            "automatically; clearing it never deletes your files or chats."))

        root.addSpacing(12)

        # --- Batas transfer file ---
        root.addWidget(_section_title("File transfer:"))
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        self.entry_max_dl = self._add_grid_input(grid, 0, "Max Auto Download (MB):")
        self.entry_timeout = self._add_grid_input(grid, 1, "File Request Timeout (seconds):")
        self.entry_timeout.setToolTip(
            "How long a file you send stays offered while waiting for the receiver to accept, "
            "from 5 to 3600 seconds (3600 = 1 hour). The receiver closes the offer at the same time.")
        root.addLayout(grid)
        self.btn_save_transfer = QPushButton("Save")
        self.btn_save_transfer.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save_transfer.clicked.connect(self._save_transfer_limits)
        root.addWidget(self.btn_save_transfer, alignment=Qt.AlignmentFlag.AlignLeft)

        root.addSpacing(12)

        # --- Retensi riwayat pesan ---
        root.addWidget(_section_title("Chat History & Auto-Cleanup:"))
        root.addWidget(QLabel("Auto-Delete / Message Retention"))
        self.retention_slider = StepSlider([RETENTION_LABELS[m] for m in RETENTION_MODES])
        self.retention_slider.committed.connect(self._retention_selected)
        root.addWidget(self.retention_slider, alignment=Qt.AlignmentFlag.AlignLeft)
        root.addWidget(_hint_label(
            "*Messages and file bubbles older than the selected period are removed from your chats. "
            "Takes effect immediately and cannot be undone. Files saved on this PC are not deleted."))

        root.addStretch(1)
        self._refresh_transfer_limits()
        self._refresh_retention()

    def _add_grid_input(self, grid: QGridLayout, row: int, label_text: str) -> QLineEdit:
        lbl = QLabel(label_text)
        lbl.setFont(qfont("Regular", 9))
        entry = QLineEdit()
        entry.setFixedWidth(150)
        grid.addWidget(lbl, row, 0)
        grid.addWidget(entry, row, 1, alignment=Qt.AlignmentFlag.AlignLeft)
        return entry

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_pending()
        self._refresh_path()
        self._refresh_storage()
        self._refresh_transfer_limits()
        self._refresh_retention()

    # ------------------------------------------------------------------
    # Batas transfer file
    def _refresh_transfer_limits(self):
        self.entry_max_dl.setText(str(configreader.max_auto_download_mb))
        self.entry_timeout.setText(str(configreader.file_approval_timeout))

    def _save_transfer_limits(self):
        max_dl = self.entry_max_dl.text().strip()
        timeout = self.entry_timeout.text().strip()
        if not (max_dl.isdecimal() and int(max_dl) <= MAX_AUTO_DOWNLOAD_LIMIT_MB):
            QMessageBox.critical(self, "Error", "Max Auto Download must be a whole number from "
                                 f"0 to {MAX_AUTO_DOWNLOAD_LIMIT_MB}.")
            return
        low, high = TIMEOUT_RANGE
        if not (timeout.isdecimal() and low <= int(timeout) <= high):
            QMessageBox.critical(self, "Error", f"File Request Timeout must be a whole number from {low} to {high}.")
            return
        try:
            configreader.set_transfer_limits(int(max_dl), int(timeout))
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the settings:\n{e}")
            return
        self._refresh_transfer_limits()
        QMessageBox.information(self, "Success", "File transfer settings saved successfully.")

    # ------------------------------------------------------------------
    # Retensi riwayat pesan
    def _refresh_retention(self):
        try:
            idx = RETENTION_MODES.index(configreader.history_retention)
        except ValueError:
            idx = 0
        self.retention_slider.set_index(idx)

    def _retention_selected(self, index: int):
        try:
            configreader.set_history_retention(RETENTION_MODES[index])
        except Exception as e:
            self._refresh_retention()
            QMessageBox.critical(self, "Error", f"Failed to save the retention setting:\n{e}")
            return
        if self._on_retention_changed is not None:
            self._on_retention_changed()

    # ------------------------------------------------------------------
    # Folder file yang diterima (file lama tidak dipindahkan)
    def _refresh_path(self):
        self.path_edit.setText(userdata.DOWNLOAD_DIR)
        self.path_edit.setToolTip(userdata.DOWNLOAD_DIR)
        self.path_edit.setCursorPosition(0)

    def _change_saved_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose the folder for saved files", userdata.DOWNLOAD_DIR)
        if not folder:
            return
        try:
            userdata.set_download_dir(folder)
        except OSError as exc:
            QMessageBox.warning(self, "Saved files", f"This folder cannot be used:\n{exc}")
            return
        self._refresh_path()
        self._refresh_storage(force=True)

    # ------------------------------------------------------------------
    # Penyimpanan
    def _add_storage_row(self, grid: QGridLayout, row: int, label_text: str) -> QLabel:
        lbl = QLabel(label_text)
        lbl.setFont(qfont("Regular", 9))
        value = QLabel("Calculating...")
        value.setFont(qfont("Regular", 9))
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        grid.addWidget(lbl, row, 0)
        grid.addWidget(value, row, 1, alignment=Qt.AlignmentFlag.AlignLeft)
        return value

    @staticmethod
    def _scan_storage(saved_dir: str) -> dict:
        """Berjalan di thread latar: hanya operasi file, tidak menyentuh widget."""
        data_dir = userdata.DATA_DIR
        return {
            "saved_dir": saved_dir,
            # folder data aplikasi bisa berada di dalam folder simpanan (atau sebaliknya): jangan dihitung dua kali
            "saved": storage_info.dir_size(saved_dir, skip=[data_dir]),
            "app": storage_info.dir_size(data_dir, skip=[thumbnails.THUMB_DIR, saved_dir]),
            "cache": thumbnails.disk_cache_stats(),
            "disk": storage_info.disk_usage_of(saved_dir),
            "disk_label": storage_info.disk_label(saved_dir),
        }

    def _refresh_storage(self, force: bool = False):
        if self._storage_busy:
            self._storage_rerun = self._storage_rerun or force
            return
        if not force and time.monotonic() - self._storage_scanned_at < STORAGE_RESCAN_SECONDS:
            return
        self._storage_busy = True
        saved_dir = userdata.DOWNLOAD_DIR
        job = _Job(lambda: self._scan_storage(saved_dir), self)
        self._jobs.add(job)
        job.succeeded.connect(self._storage_done)
        job.failed.connect(self._storage_failed)
        job.finished.connect(lambda: self._storage_finished(job))
        job.finished.connect(job.deleteLater)
        job.start()

    def _storage_finished(self, job):
        self._jobs.discard(job)
        self._storage_busy = False
        self._storage_scanned_at = time.monotonic()
        if self._storage_rerun:
            self._storage_rerun = False
            self._refresh_storage(force=True)

    def _storage_failed(self, exc):
        for lbl in (self.lbl_saved_size, self.lbl_disk_free, self.lbl_app_data, self.lbl_cache):
            lbl.setText("Unavailable")

    @staticmethod
    def _size_text(measured) -> str:
        size, files, complete = measured
        text = f"{_fmt_size(size)}  \u00b7  {files:,} file{'s' if files != 1 else ''}"
        return text if complete else f"at least {text} (scan stopped early)"

    def _storage_done(self, info: dict):
        if info["saved_dir"] != userdata.DOWNLOAD_DIR:
            return                      # folder diganti selama pemindaian: hasil ini sudah basi
        self.lbl_saved_size.setText(self._size_text(info["saved"]))
        self.lbl_app_data.setText(_fmt_size(info["app"][0]))
        cache_files, cache_bytes = info["cache"]
        self.lbl_cache.setText(
            f"{_fmt_size(cache_bytes)} of {_fmt_size(thumbnails.DISK_CACHE_MAX_BYTES)} limit"
            f"  \u00b7  {cache_files:,} file{'s' if cache_files != 1 else ''}")
        self.btn_clear_cache.setEnabled(cache_files > 0)
        disk = info["disk"]
        if disk is None:
            self.lbl_disk_free.setText("Unavailable")
            self.lbl_disk_free.setStyleSheet("")
            self.disk_bar.set_usage(0.0)
            return
        total, used, free = disk
        low = free < LOW_SPACE_BYTES or (total > 0 and free / total < LOW_SPACE_FRACTION)
        self.lbl_disk_free.setText(f"{_fmt_size(free)} free of {_fmt_size(total)}  ({info['disk_label']})")
        self.lbl_disk_free.setStyleSheet(f"color: {theme.status.failed};" if low else "")
        self.disk_bar.set_usage(used / total if total > 0 else 0.0, warn=low)

    def _clear_cache(self):
        thumbnails.clear_cache()
        try:
            from utils import notif_helper
            notif_helper.clear_avatar_cache()
        except Exception:
            pass
        self._refresh_storage(force=True)

    def stop_jobs(self, timeout_ms: int = 5000):
        self._closing = True
        self._storage_rerun = False
        for job in list(self._jobs):
            try:
                if job.isRunning():
                    job.wait(timeout_ms)
            except RuntimeError:
                pass
        self._jobs.clear()

    def closeEvent(self, event):
        self.stop_jobs()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Pekerjaan di latar belakang
    def _run_job(self, label: str, fn, on_done, on_fail=None) -> bool:
        if self._job_busy or self._closing:
            return False
        self._job_busy = True

        class _LockedProgressDialog(QProgressDialog):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._allow_close = False

            def closeEvent(self, event):
                if not self._allow_close:
                    event.ignore()
                    return
                super().closeEvent(event)

            def keyPressEvent(self, event):
                if event.key() == Qt.Key.Key_Escape and not self._allow_close:
                    event.ignore()
                    return
                super().keyPressEvent(event)

        dlg = _LockedProgressDialog(label, "", 0, 0, self)
        dlg.setCancelButton(None)
        dlg.setWindowFlags(
            (dlg.windowFlags() | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint)
            & ~Qt.WindowType.WindowCloseButtonHint
        )
        dlg.setWindowTitle("Ginkgo App")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.show()

        job = _Job(fn, self)
        self._jobs.add(job)

        def finish():
            self._job_busy = False
            dlg._allow_close = True
            dlg.close()
            dlg.deleteLater()

        def ok(result):
            finish()
            if not self._closing:
                on_done(result)

        def fail(exc):
            finish()
            if not self._closing:
                (on_fail or self._show_error)(exc)

        job.succeeded.connect(ok)
        job.failed.connect(fail)
        job.finished.connect(lambda j=job: self._jobs.discard(j))
        job.finished.connect(job.deleteLater)
        job.start()
        return True

    def _show_error(self, exc):
        QMessageBox.warning(self, "Ginkgo App", _message_of(exc))

    @staticmethod
    def _start_dir() -> str:
        return userdata._documents_dir()

    # ------------------------------------------------------------------
    # EKSPOR
    def _ask_export_password(self):
        """Password ekspor, di dalam jendela. None = dibatalkan, '' = tanpa enkripsi (setelah peringatan)."""
        return PasswordDialog(
            self.window(), "Export data",
            "Enter a password to encrypt the backup. Leave it empty to export without encryption.",
            confirm=True, allow_empty=True, min_length=self.MIN_PASSWORD).exec()

    def _export_clicked(self):
        password = self._ask_export_password()
        if password is None:
            return
        encrypted = bool(password)
        ext = data_transfer.EXT_ENCRYPTED if encrypted else data_transfer.EXT_PLAIN
        suggested = os.path.join(self._start_dir(), f"GinkgoApp-backup-{time.strftime('%Y%m%d-%H%M')}{ext}")
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export data", suggested,
            "Encrypted backup (*.ginkgobak)" if encrypted else "Zip archive (*.zip)")
        if not dest:
            return
        if not dest.lower().endswith(ext):
            dest += ext
        if self._on_before_export is not None:
            try:
                self._on_before_export()
            except Exception as exc:   # noqa: BLE001 - gagal menulis ulang histori tidak boleh menghalangi ekspor
                userdata.log(f"[WARN] Export preparation: {type(exc).__name__}: {exc}")
        self._run_job("Exporting data...", lambda: data_transfer.export_data(dest, password),
                      self._export_done)

    def _export_done(self, result: dict):
        text = (f"Exported {result['files']} files ({_fmt_size(result['bytes'])}) to:\n{result['path']}\n\n")
        if result["encrypted"]:
            text += "The file is encrypted. You need the password to import it, and it cannot be recovered."
        else:
            text += "The file is NOT encrypted. Keep it private: it contains your chats and identity key."
        if result["skipped"]:
            text += "\n\nCould not be read and left out:\n" + "\n".join(
                f"- {rel} ({why})" for rel, why in result["skipped"][:10])
        QMessageBox.information(self, "Export data", text)

    # ------------------------------------------------------------------
    # IMPOR
    def _ask_import_password(self, error: str = ""):
        """Password cadangan, di dalam jendela. `error` (mis. password salah) tampil di dalam kartu."""
        return PasswordDialog(self.window(), "Import data", "This backup is encrypted. Enter its password.",
                              error=error).exec()

    def _import_clicked(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import data", self._start_dir(), "Ginkgo backup (*.ginkgobak *.zip);;All files (*)")
        if not path:
            return
        try:
            kind = data_transfer.detect_format(path)
        except data_transfer.DataTransferError as exc:
            self._show_error(exc)
            return
        password = ""
        if kind == "encrypted":
            password = self._ask_import_password()
            if password is None:
                return
        self._open_archive(path, password)

    def _open_archive(self, path: str, password: str):
        self._run_job("Opening backup...", lambda: data_transfer.Archive(path, password),
                      self._confirm_import, on_fail=lambda exc: self._open_failed(path, exc))

    def _open_failed(self, path: str, exc):
        if isinstance(exc, data_transfer.WrongPasswordError):
            password = self._ask_import_password(error=str(exc))      # kesalahan tampil di kartu yang sama
            if password is not None:
                self._open_archive(path, password)
            return
        self._show_error(exc)

    def _confirm_import(self, archive):
        info = archive.info
        what = [f"{info['chats']} chats"]
        if info["contacts"]:
            what.append("contacts")
        if info["identity"]:
            what.append("identity key")
        answer = QMessageBox.question(
            self, "Import data",
            f"Backup made: {info['created'] or 'unknown'}\n"
            f"Contents: {', '.join(what)} ({info['files']} files, {_fmt_size(info['bytes'])})\n\n"
            "Importing REPLACES your current chats, contacts, identity and settings. "
            f"A copy of the current data is kept in:\n{data_transfer.BACKUPS_DIR}\n\n"
            "Ginkgo needs to restart to finish. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            archive.close()
            return

        def done(_result):
            archive.close()
            self._refresh_pending()
            self._offer_restart()

        def fail(exc):
            archive.close()
            self._show_error(exc)

        if not self._run_job("Preparing import...", archive.stage, done, on_fail=fail):
            archive.close()

    def _offer_restart(self):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Import data")
        box.setText("The backup is ready. Ginkgo must restart to apply it.")
        restart = box.addButton("Restart now", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is restart:
            restart_application()

    # ------------------------------------------------------------------
    # Impor yang menunggu
    def _refresh_pending(self):
        info = data_transfer.pending_import_info()
        if info is None:
            self.pending_box.hide()
            return
        self.pending_label.setText(
            f"An imported backup ({info['backup_created'] or 'unknown date'}) is waiting. "
            "It will be applied the next time Ginkgo starts.")
        self.pending_box.show()

    def _discard_pending(self):
        data_transfer.discard_pending_import()
        self._refresh_pending()
