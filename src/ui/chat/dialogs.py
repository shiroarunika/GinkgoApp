"""Popup pilih anggota grup/broadcast. Tampil DI DALAM jendela aplikasi (overlay dengan latar
blur, sama seperti dialog ganti foto/nama di chat/crop_dialog.py), bukan jendela baru.

    result = MemberPickerDialog(self.window(), "Buat Grup", "Nama Grup:", peers, 1).exec()
    # result = (nama, [peer_id, ...]) atau None kalau dibatalkan
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from appearance import styles as _styles
from ui.components.checkbox_style import checkbox_stylesheet
from appearance import scrollbar_stylesheet, theme

from .crop_dialog import MAX_NAME_LEN, _OverlayDialog

LIST_HEIGHT = 220


class MemberPickerDialog(_OverlayDialog):
    """Isi nama + centang anggota. Dipakai untuk grup dan daftar broadcast."""

    def __init__(self, host: QWidget, title: str, name_label: str, peers: dict,
                 min_members: int = 1, select_all: bool = False, ask_name: bool = True,
                 confirm_text: str = "Create"):
        super().__init__(host, title, card_width=380)
        self._ask_name = ask_name
        self._min_members = min_members

        self._name_entry = QLineEdit()
        self._name_entry.setMaxLength(MAX_NAME_LEN)
        self._name_entry.setStyleSheet(self._edit_style())
        if ask_name:
            self._layout.addWidget(self._label(name_label))
            self._layout.addWidget(self._name_entry)
        # tanpa nama (mis. Add Person): kotak isian tetap ada tetapi tidak dipasang di tata letak

        self._layout.addWidget(self._label("Select members:"))
        self._checks = {}
        self._select_all = None
        if select_all and peers:
            # Satu kotak untuk mencentang/mengosongkan semua anggota sekaligus.
            self._select_all = QCheckBox("Select all")
            self._select_all.setStyleSheet(self._check_style(bold=True))
            self._select_all.clicked.connect(self._on_select_all)
            self._layout.addWidget(self._select_all)
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(4)
        for pid, info in peers.items():
            # "&" di QCheckBox dianggap penanda mnemonic; nama dari jaringan harus tampil apa adanya
            chk = QCheckBox(str(info.get("username", pid)).replace("&", "&&"))
            chk.setStyleSheet(self._check_style())
            chk.toggled.connect(self._refresh)
            box.addWidget(chk)
            self._checks[pid] = chk
        box.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setFixedHeight(LIST_HEIGHT)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; }" + scrollbar_stylesheet())
        scroll.viewport().setStyleSheet("background: transparent;")
        scroll.setWidget(container)
        self._layout.addWidget(scroll)

        self._count = QLabel("")
        self._count.setStyleSheet(f"background: transparent; color: {self._subtle}; font-size: 11px;")
        self._layout.addWidget(self._count)

        self._save = self._add_buttons(confirm_text)
        self._name_entry.textChanged.connect(self._refresh)
        self._name_entry.returnPressed.connect(lambda: self._finish(True))
        self._refresh()

    def _edit_style(self) -> str:
        return _styles.dialog_input(theme)

    def _check_style(self, bold: bool = False) -> str:
        weight = " font-weight: 600;" if bold else ""
        return (f"QCheckBox {{ background: transparent; color: {self._text}; padding: 3px 0;{weight} }}"
                f"QCheckBox::indicator {{ width: 14px; height: 14px; border-radius: 4px;"
                f" border: 1px solid {theme.dialog.input_border}; background: {theme.dialog.input_background}; }}"
                f"QCheckBox::indicator:checked {{ background: {theme.dialog.input_focus};"
                f" border: 1px solid {theme.dialog.input_focus}; }}")

    def _on_select_all(self, checked: bool):
        for chk in self._checks.values():
            chk.blockSignals(True)
            chk.setChecked(checked)
            chk.blockSignals(False)
        self._refresh()

    def _selected(self) -> list:
        return [pid for pid, chk in self._checks.items() if chk.isChecked()]

    def _refresh(self, *_):
        n = len(self._selected())
        self._count.setText(f"{n} selected (minimum {self._min_members})")
        if self._select_all is not None:
            self._select_all.setChecked(bool(self._checks) and n == len(self._checks))

    def _validation_error(self):
        """Pesan kesalahan bila isian belum lengkap, atau None bila sudah benar."""
        if self._ask_name and not self._name_entry.text().strip():
            return "The name cannot be empty."
        if len(self._selected()) < self._min_members:
            plural = "" if self._min_members == 1 else "s"
            return f"Select at least {self._min_members} member{plural}."
        return None

    def _finish(self, accepted: bool):
        # Tombol Create selalu aktif; isian yang salah dijelaskan lewat popup, bukan tombol mati.
        if accepted and not self._done:
            error = self._validation_error()
            if error:
                ChoiceDialog(self._host, "Cannot continue", error, [("OK", None, False)]).exec()
                self.setFocus()
                if self._ask_name:
                    self._name_entry.setFocus()
                return
        super()._finish(accepted)

    def _build_result(self):
        return (self._name_entry.text().strip(), self._selected())

    def _after_show(self):
        if self._ask_name:
            self._name_entry.setFocus()


# ----------------------------------------------------------------------
# Popup pilihan + popup daftar (juga overlay di dalam jendela)

class ChoiceDialog(_OverlayDialog):
    """Pesan + beberapa tombol pilihan.

        value = ChoiceDialog(host, "Hapus peer", "Hapus Budi?",
                             [("Hapus", "del", True), ("Batal", None, False)]).exec()

    Setiap pilihan = (teks, nilai, berbahaya?). exec() mengembalikan nilai yang dipilih,
    atau None kalau ditutup dengan Esc. Enter TIDAK memilih apa pun (hindari hapus tak sengaja)."""

    def __init__(self, host: QWidget, title: str, message: str, choices: list, card_width: int = 380):
        super().__init__(host, title, card_width=card_width)
        self._picked = None
        msg = self._label(message, size=13, subtle=False)
        msg.setTextFormat(Qt.TextFormat.PlainText)      # teks bisa memuat nama dari jaringan
        self._layout.addWidget(msg)
        for text, value, danger in choices:
            btn = QPushButton(text)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(self._button_style(danger))
            btn.clicked.connect(lambda _=False, v=value: self._pick(v))
            self._layout.addWidget(btn)

    def _button_style(self, danger: bool) -> str:
        return _styles.dialog_button(theme, "danger" if danger else "normal")

    def _pick(self, value):
        self._picked = value
        self._finish(True)

    def _build_result(self):
        return self._picked

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return
        super().keyPressEvent(event)


class ListDialog(_OverlayDialog):
    """Daftar baris (teks utama + keterangan) dengan satu tombol tutup. exec() -> None."""

    def __init__(self, host: QWidget, title: str, rows: list, subtitle: str = "",
                 close_text: str = "Close"):
        super().__init__(host, title, card_width=380)
        if subtitle:
            sub = self._label(subtitle)
            sub.setTextFormat(Qt.TextFormat.PlainText)
            self._layout.addWidget(sub)

        container = QWidget()
        container.setStyleSheet("background: transparent;")
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        for item in rows:
            if isinstance(item, dict):
                main = item.get("main", "")
                note = item.get("note", "")
                badge = item.get("badge", "")
                action_text = item.get("action_text", "")
                on_action = item.get("on_action")
            else:
                main, note = item
                badge = ""
                action_text = ""
                on_action = None

            line = QWidget()
            line.setStyleSheet("background: transparent;")
            outer_row = QHBoxLayout(line)
            outer_row.setContentsMargins(0, 0, 0, 0)
            outer_row.setSpacing(8)

            lay = QVBoxLayout()
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(0)

            top_line = QHBoxLayout()
            top_line.setContentsMargins(0, 0, 0, 0)
            top_line.setSpacing(6)
            name = self._label(main, size=13, subtle=False, bold=True)
            name.setTextFormat(Qt.TextFormat.PlainText)
            top_line.addWidget(name)
            if badge:
                badge_lbl = QLabel(badge)
                badge_lbl.setTextFormat(Qt.TextFormat.PlainText)
                badge_lbl.setStyleSheet(
                    f"background-color: {theme.dialog.input_background};"
                    f" color: {theme.dialog.text};"
                    f" border: 1px solid {theme.dialog.border};"
                    " border-radius: 6px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
                )
                top_line.addWidget(badge_lbl)
            top_line.addStretch(1)
            lay.addLayout(top_line)

            if note:
                n = self._label(note, size=11)
                n.setTextFormat(Qt.TextFormat.PlainText)
                lay.addWidget(n)
            outer_row.addLayout(lay, 1)

            if action_text and callable(on_action):
                act_btn = QPushButton(action_text)
                act_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                act_btn.setStyleSheet(_styles.dialog_button(theme, "normal", radius=8, padding="4px 10px"))
                def _trigger(_checked=False, cb=on_action):
                    self._finish(False)
                    cb()
                act_btn.clicked.connect(_trigger)
                outer_row.addWidget(act_btn, 0, Qt.AlignmentFlag.AlignVCenter)

            box.addWidget(line)
        box.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setFixedHeight(min(280, 14 + 38 * max(1, len(rows))))
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { background: transparent; }" + scrollbar_stylesheet())
        scroll.viewport().setStyleSheet("background: transparent;")
        scroll.setWidget(container)
        self._layout.addWidget(scroll)

        close = QPushButton(close_text)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(_styles.dialog_button(theme, "normal"))
        close.clicked.connect(lambda: self._finish(False))
        self._layout.addWidget(close)

    def _build_result(self):
        return None


class PeerProfileDialog(_OverlayDialog):
    """Profil kontak (chat pribadi): foto bulat di tengah atas, nama di tengah bawah foto, lalu
    dua pilihan notifikasi rata kiri. Perubahan langsung disimpan lewat on_change(key, checked)
    dengan key "notify" / "hide_toast" / "sound"; tidak ada tombol Save. exec() -> None."""

    CLOSE_WIDTH = 56          # sekitar 1/5 lebar tombol penuh (kartu 340 - margin 60 = 280)

    def __init__(self, host: QWidget, name: str, pixmap, show_notification: bool,
                 hide_toast: bool, notification_sound: bool, on_change, global_off: bool = False,
                 close_text: str = "Close", security_status: dict = None):
        super().__init__(host, "", card_width=340)
        # Judul bawaan basis tidak dipakai: foto harus paling atas.
        first = self._layout.takeAt(0)
        if first is not None and first.widget() is not None:
            first.widget().deleteLater()
        self._on_change = on_change

        photo = QLabel()
        photo.setPixmap(pixmap)
        photo.setStyleSheet("background: transparent;")
        self._layout.addWidget(photo, alignment=Qt.AlignmentFlag.AlignHCenter)

        label = self._label(name, size=16, subtle=False, bold=True)
        label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._layout.addWidget(label)
        self._layout.addSpacing(4)

        self.chk_show = QCheckBox("Show Notification")
        self.chk_hide_toast = QCheckBox("Hide Windows Toast")
        self.chk_sound = QCheckBox("Notification sound")
        self.chk_show.setToolTip("Windows toast and taskbar flash for new messages")
        self.chk_hide_toast.setToolTip("Stop the Windows toast popup (the taskbar flash stays)")
        self.chk_sound.setToolTip("Play a sound for new messages")
        for chk, key, checked in ((self.chk_show, "notify", show_notification),
                                  (self.chk_hide_toast, "hide_toast", hide_toast),
                                  (self.chk_sound, "sound", notification_sound)):
            chk.setStyleSheet(self._check_style())
            chk.setCursor(Qt.CursorShape.PointingHandCursor)
            chk.setChecked(checked)                 # sebelum connect: pengaturan awal tidak disimpan ulang
            chk.toggled.connect(lambda state, k=key: self._on_change(k, state))
            self._layout.addWidget(chk)

        if global_off:
            self._layout.addWidget(self._label(
                "Notifications are turned off in Settings, so these options have no effect.", size=11))

        if security_status is not None:
            self._layout.addSpacing(4)
            sec_box = QFrame()
            sec_box.setStyleSheet("QFrame { background: transparent; border: none; }")
            sec_lay = QVBoxLayout(sec_box)
            sec_lay.setContentsMargins(0, 4, 0, 0)
            sec_lay.setSpacing(4)
            title_lbl = self._label("Verified Security", size=11, subtle=False, bold=True)
            sec_lay.addWidget(title_lbl)

            ed_txt = "Verified" if security_status.get("ed25519") else "Unverified"
            if security_status.get("forward_secrecy"):
                fs_txt = "Verified"
            elif security_status.get("fs_bypass"):
                fs_txt = "Allowed"
            else:
                fs_txt = "Unverified"
            e2e_txt = "Verified" if security_status.get("e2e_ip_id") else "Unverified"

            for item_name, item_val in (
                ("Ed25519", ed_txt),
                ("Forward Secrecy", fs_txt),
                ("E2E IP + ID", e2e_txt),
            ):
                row_l = QHBoxLayout()
                row_l.setContentsMargins(0, 0, 0, 0)
                k_lbl = self._label(item_name, size=11, subtle=True)
                v_lbl = self._label(item_val, size=11, subtle=False)
                row_l.addWidget(k_lbl)
                row_l.addStretch(1)
                row_l.addWidget(v_lbl)
                sec_lay.addLayout(row_l)
            self._layout.addWidget(sec_box)

        close = QPushButton(close_text)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(_styles.dialog_button(theme, "normal", radius=8, padding="5px 0"))
        close.setFixedWidth(self.CLOSE_WIDTH)
        close.clicked.connect(lambda: self._finish(False))
        self._layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignLeft)

    def _check_style(self) -> str:
        # Kotak centang yang sama dengan halaman Settings (tanda centang di dalam kotak).
        return (checkbox_stylesheet(theme)
                + f"QCheckBox {{ background: transparent; color: {self._text}; padding: 3px 0; }}")

    def _build_result(self):
        return None
