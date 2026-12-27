import json
import os

from PySide6.QtCore import QEventLoop, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QFrame, QGraphicsDropShadowEffect, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from appearance import styles as _styles
from ui.components.checkbox_style import _check_png, checkbox_stylesheet
from appearance import qcolor_text, qfont, resource_path, scrollbar_stylesheet, theme
from utils import icons

from .crop_dialog import MAX_NAME_LEN, _OverlayDialog
from .helpers import plain_tooltip
from .peer_gallery import GalleryItem, PeerGalleryWidget
from .peer_prefs import MAX_NOTE_LEN

LIST_HEIGHT = 220


class MemberPickerDialog(_OverlayDialog):

    def __init__(self, host: QWidget, title: str, name_label: str, peers: dict,
                 min_members: int = 1, select_all: bool = False, ask_name: bool = True,
                 confirm_text: str = "Create"):
        super().__init__(host, title, card_width=380)
        self._ask_name = ask_name
        self._min_members = min_members

        self._name_entry = QLineEdit(self)
        self._name_entry.setMaxLength(MAX_NAME_LEN)
        self._name_entry.setStyleSheet(self._edit_style())
        if ask_name:
            self._layout.addWidget(self._label(name_label))
            self._layout.addWidget(self._name_entry)
        else:
            self._name_entry.hide()

        self._layout.addWidget(self._label("Select members:"))
        self._checks = {}
        self._select_all = None
        if select_all and peers:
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

        self._add_buttons(confirm_text)
        self._name_entry.textChanged.connect(self._refresh)
        self._name_entry.returnPressed.connect(lambda: self._finish(True))
        self._refresh()

    def _edit_style(self) -> str:
        return _styles.dialog_input(theme)

    def _check_style(self, bold: bool = False) -> str:
        weight = " font-weight: 600;" if bold else ""
        return (checkbox_stylesheet(theme)
                + f"QCheckBox {{ background: transparent; color: {self._text}; padding: 3px 0;{weight} }}")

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
        if self._ask_name and not self._name_entry.text().strip():
            return "The name cannot be empty."
        if len(self._selected()) < self._min_members:
            plural = "" if self._min_members == 1 else "s"
            return f"Select at least {self._min_members} member{plural}."
        return None

    def _finish(self, accepted: bool):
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

class ChoiceDialog(_OverlayDialog):

    def __init__(self, host: QWidget, title: str, message: str, choices: list, card_width: int = 380):
        super().__init__(host, title, card_width=card_width)
        self._picked = None
        msg = self._label(message, size=13, subtle=False)
        msg.setTextFormat(Qt.TextFormat.PlainText)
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


class UncPastePopup(QWidget):
    def __init__(self, parent: QWidget = None, unc_preview: str = ""):
        super().__init__(
            parent,
            Qt.WindowType.Popup
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._picked = None
        self._loop = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(0)

        self._card = QFrame()
        self._card.setObjectName("uncPasteCard")
        self._card.setStyleSheet(
            f"QFrame#uncPasteCard {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 6px; }}"
        )
        shadow = QGraphicsDropShadowEffect(self._card)
        shadow.setBlurRadius(14)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(0, 0, 0, 95))
        self._card.setGraphicsEffect(shadow)
        outer.addWidget(self._card)

        row = QHBoxLayout(self._card)
        row.setContentsMargins(6, 5, 6, 5)
        row.setSpacing(6)

        icon_lbl = QLabel()
        icon_lbl.setFixedSize(45, 45)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        pm = icons.pixmap("command", 40, tint=theme.text.primary)
        if pm is not None:
            icon_lbl.setPixmap(pm)
        else:
            icon_lbl.setFont(qfont("SemiBold", 16))
            icon_lbl.setText("⌘")
        row.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(4)

        lbl = QLabel("UNC Link Found")
        lbl.setFont(qfont("SemiBold", 8.5))
        lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        col.addWidget(lbl)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(4)

        b = theme.dialog_button
        primary_qss = (
            f"QPushButton {{ background-color: {b.primary_background}; color: {b.primary_text};"
            f" border: none; border-radius: 4px; padding: 0px 8px; }}"
            f"QPushButton:hover {{ background-color: {b.primary_hover}; }}"
            f"QPushButton:pressed {{ background-color: {getattr(b, 'primary_pressed', b.primary_background)}; }}"
        )
        normal_qss = (
            f"QPushButton {{ background-color: {b.background}; color: {b.text};"
            f" border: none; border-radius: 4px; padding: 0px 8px; }}"
            f"QPushButton:hover {{ background-color: {b.hover}; }}"
            f"QPushButton:pressed {{ background-color: {b.pressed}; }}"
        )

        self.btn_unc = QPushButton("Paste")
        self.btn_unc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_unc.setFont(qfont("SemiBold", 8.5))
        self.btn_unc.setStyleSheet(primary_qss)
        if unc_preview:
            self.btn_unc.setToolTip(plain_tooltip(unc_preview))
        self.btn_unc.clicked.connect(lambda: self._choose("unc"))
        btn_row.addWidget(self.btn_unc)

        self.btn_orig = QPushButton("Keep")
        self.btn_orig.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_orig.setFont(qfont("Regular", 8.5))
        self.btn_orig.setStyleSheet(normal_qss)
        self.btn_orig.clicked.connect(lambda: self._choose("orig"))
        btn_row.addWidget(self.btn_orig)
        for btn in (self.btn_unc, self.btn_orig):
            tw = QFontMetrics(btn.font()).horizontalAdvance(btn.text())
            btn.setFixedSize(tw + 18, 22)
        btn_row.addStretch(1)

        col.addLayout(btn_row)
        row.addLayout(col)

        self.setFixedSize(self.sizeHint())

    def _choose(self, value: str):
        self._picked = value
        self.hide()

    def _quit_loop(self):
        if self._loop is not None and self._loop.isRunning():
            self._loop.quit()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._quit_loop()

    def closeEvent(self, event):
        super().closeEvent(event)
        self._quit_loop()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._picked = None
            self.hide()
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return
        super().keyPressEvent(event)

    def exec_above(self, anchor_widget: QWidget):
        self.adjustSize()
        if anchor_widget is not None:
            if hasattr(anchor_widget, "cursorRect") and hasattr(anchor_widget, "viewport"):
                caret_top = anchor_widget.viewport().mapToGlobal(anchor_widget.cursorRect().topLeft())
                anchor_pt = caret_top
            else:
                anchor_pt = anchor_widget.mapToGlobal(QPoint(0, 0))
            x = anchor_pt.x() - 8
            y = anchor_pt.y() - self.height() + 2
        else:
            x, y = 0, 0

        screen = QGuiApplication.screenAt(QPoint(x, y)) or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = max(avail.left(), min(x, avail.right() - self.width() + 1))
            y = max(avail.top(), min(y, avail.bottom() - self.height() + 1))

        self.move(x, y)
        loop = QEventLoop(self)
        self._loop = loop
        self.destroyed.connect(loop.quit)
        self.show()
        loop.exec()
        self._loop = None
        self.deleteLater()
        return self._picked

class ListDialog(_OverlayDialog):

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
                    self._pending_action = cb
                    self._finish(False)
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

    def exec(self):
        self._pending_action = None
        result = super().exec()
        cb = self._pending_action
        self._pending_action = None
        if callable(cb):
            cb()
        return result


FIRST_NAME_MAX_CHARS = 8


def format_first_name_title(full_name: str, suffix: str, max_chars: int = FIRST_NAME_MAX_CHARS) -> str:
    raw = (full_name or "").strip()
    first = raw.split()[0] if raw else "Peer"
    if len(first) > max_chars:
        first = first[:max_chars] + "..."
    return f"{first} {suffix}"


class PeerProfileDialog(_OverlayDialog):
    CARD_WIDTH = 740
    CARD_HEIGHT = 480
    LEFT_COL_WIDTH = 246
    NOTE_SAVE_DELAY_MS = 350

    def __init__(self, host: QWidget, name: str, pixmap, show_notification: bool,
                 hide_toast: bool, notification_sound: bool, on_change, global_off: bool = False,
                 close_text: str = "Close", security_status: dict = None,
                 quick_reply: bool = True, quick_reply_off: bool = False, note: str = "",
                 gallery_items: list = None, on_open_image=None, on_open_file=None):
        card_w = self.CARD_WIDTH
        card_h = self.CARD_HEIGHT
        if host is not None and host.width() > 0 and host.height() > 0:
            card_w = min(self.CARD_WIDTH, max(540, host.width() - 48))
            card_h = min(self.CARD_HEIGHT, max(420, host.height() - 48))
        super().__init__(host, "", card_width=card_w)
        self._card.setFixedSize(card_w, card_h)

        first = self._layout.takeAt(0)
        if first is not None and first.widget() is not None:
            first.widget().deleteLater()
        self._layout.setContentsMargins(24, 20, 22, 20)
        self._layout.setSpacing(0)

        self._on_change = on_change
        self._on_open_image = on_open_image
        self._on_open_file = on_open_file
        self._last_saved_note = str(note or "")[:MAX_NOTE_LEN]
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(self.NOTE_SAVE_DELAY_MS)
        self._note_timer.timeout.connect(self._flush_note)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(20)
        self._layout.addLayout(body, 1)

        left_wrap = QWidget(self._card)
        left_wrap.setFixedWidth(self.LEFT_COL_WIDTH)
        left_wrap.setStyleSheet("background: transparent;")
        left = QVBoxLayout(left_wrap)
        left.setContentsMargins(0, 2, 0, 0)
        left.setSpacing(10)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)

        self.btn_close = QPushButton()
        self.btn_close.setToolTip(close_text)
        exit_icon = icons.icon("exit", 18, tint=self._text)
        if exit_icon is not None:
            self.btn_close.setIcon(exit_icon)
            self.btn_close.setIconSize(QSize(18, 18))
        else:
            self.btn_close.setText("←")
        self.btn_close.setFixedSize(28, 28)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 14px;
                color: {self._text}; font-size: 14px; font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme.dialog_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.dialog_button.pressed}; }}
        """)
        self.btn_close.clicked.connect(lambda: self._finish(False))
        header_row.addWidget(self.btn_close, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.profile_title_label = QLabel()
        self.profile_title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.profile_title_label.setText(format_first_name_title(name, "Profile"))
        self.profile_title_label.setFont(qfont("Bold", 13))
        self.profile_title_label.setStyleSheet(f"background: transparent; color: {self._text};")
        self.profile_title_label.setToolTip(plain_tooltip(name))
        header_row.addWidget(self.profile_title_label, 1, alignment=Qt.AlignmentFlag.AlignVCenter)
        left.addLayout(header_row)

        photo = QLabel()
        photo.setPixmap(pixmap)
        photo.setStyleSheet("background: transparent;")
        left.addWidget(photo, alignment=Qt.AlignmentFlag.AlignLeft)

        self.name_label = QLabel()
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)
        name_font = qfont("Bold", 14)
        self.name_label.setFont(name_font)
        self.name_label.setStyleSheet(f"background: transparent; color: {self._text};")
        elided_name = QFontMetrics(name_font).elidedText(
            name or "", Qt.TextElideMode.ElideRight, self.LEFT_COL_WIDTH - 4
        )
        self.name_label.setText(elided_name)
        self.name_label.setToolTip(plain_tooltip(name or ""))
        left.addWidget(self.name_label)

        if security_status is not None:
            sec_box = QFrame()
            sec_box.setStyleSheet("QFrame { background: transparent; border: none; }")
            sec_grid = QGridLayout(sec_box)
            sec_grid.setContentsMargins(0, 0, 0, 2)
            sec_grid.setHorizontalSpacing(14)
            sec_grid.setVerticalSpacing(2)
            sec_grid.setColumnMinimumWidth(0, 102)
            sec_grid.setColumnStretch(1, 1)

            ed_txt = "Verified" if security_status.get("ed25519") else "Unverified"
            if security_status.get("forward_secrecy"):
                fs_txt = "Verified"
            elif security_status.get("fs_bypass"):
                fs_txt = "Allowed"
            else:
                fs_txt = "Unverified"
            e2e_txt = "Verified" if security_status.get("e2e_ip_id") else "Unverified"

            for row_i, (item_name, item_val) in enumerate((
                ("Ed25519", ed_txt),
                ("Ephemeral Key", fs_txt),
                ("IPID Config", e2e_txt),
            )):
                k_lbl = self._label(item_name, size=11, subtle=True)
                v_lbl = self._label(item_val, size=11, subtle=True)
                k_lbl.setWordWrap(False)
                v_lbl.setWordWrap(False)
                sec_grid.addWidget(k_lbl, row_i, 0, alignment=Qt.AlignmentFlag.AlignLeft)
                sec_grid.addWidget(v_lbl, row_i, 1, alignment=Qt.AlignmentFlag.AlignLeft)
            left.addWidget(sec_box)

        chk_wrap = QVBoxLayout()
        chk_wrap.setContentsMargins(0, 2, 0, 2)
        chk_wrap.setSpacing(3)

        self.chk_show = QCheckBox("Notification")
        self.chk_toast = QCheckBox("Notification Toast")
        self.chk_sound = QCheckBox("Notification Sound")
        self.chk_quick_reply = QCheckBox("Quick Reply")

        self.chk_show.setToolTip(
            "Notifications are turned off in Settings"
            if global_off else "Windows notification and taskbar flash for new messages"
        )
        self.chk_toast.setToolTip(
            "Notifications are turned off in Settings"
            if global_off else "Show Windows toast popup for new messages"
        )
        self.chk_sound.setToolTip(
            "Notifications are turned off in Settings"
            if global_off else "Play a sound for new messages"
        )
        self.chk_quick_reply.setToolTip(
            "Quick Reply is turned off in Settings"
            if quick_reply_off else "Allow Quick Reply popup for this contact"
        )

        chk_style = self._check_style()
        checkbox_specs = (
            (self.chk_show, "notify", bool(show_notification), not global_off, False),
            (self.chk_toast, "hide_toast", not bool(hide_toast), not global_off, True),
            (self.chk_sound, "sound", bool(notification_sound), not global_off, False),
            (self.chk_quick_reply, "quick_reply", bool(quick_reply), not quick_reply_off, False),
        )
        for chk, key, checked, enabled, invert in checkbox_specs:
            chk.setStyleSheet(chk_style)
            chk.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)
            chk.setChecked(checked)
            chk.setEnabled(enabled)
            if invert:
                chk.toggled.connect(lambda state, k=key: self._emit_change(k, not state))
            else:
                chk.toggled.connect(lambda state, k=key: self._emit_change(k, state))
            chk_wrap.addWidget(chk)
        left.addLayout(chk_wrap)

        self.note_edit = QPlainTextEdit()
        self.note_edit.setPlaceholderText("Note, only for you")
        self.note_edit.setPlainText(self._last_saved_note)
        self.note_edit.setMinimumHeight(74)
        self.note_edit.setMaximumHeight(96)
        self.note_edit.setStyleSheet(self._note_style())
        self.note_edit.textChanged.connect(self._on_note_changed)
        left.addWidget(self.note_edit, 1)

        body.addWidget(left_wrap)

        gallery_panel = QFrame(self._card)
        gallery_panel.setObjectName("peerGalleryPanel")
        gallery_panel.setStyleSheet(
            f"QFrame#peerGalleryPanel {{ background-color: {self._gallery_panel_bg()}; "
            f"border: none; border-radius: 12px; }}"
        )
        right = QVBoxLayout(gallery_panel)
        right.setContentsMargins(16, 14, 12, 12)
        right.setSpacing(10)

        self.gallery_title_label = QLabel()
        self.gallery_title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.gallery_title_label.setText(format_first_name_title(name, "Gallery"))
        self.gallery_title_label.setFont(qfont("Bold", 13))
        self.gallery_title_label.setStyleSheet(f"background: transparent; color: {self._text};")
        right.addWidget(self.gallery_title_label)

        self.gallery = PeerGalleryWidget(gallery_items or [], parent=gallery_panel)
        self.gallery.item_clicked.connect(self._on_gallery_item_clicked)
        right.addWidget(self.gallery, 1)

        body.addWidget(gallery_panel, 1)

    @staticmethod
    def _gallery_panel_bg() -> str:
        card_bg = QColor(*qcolor_text(theme.dialog.background))
        if card_bg.lightness() < 128:
            return card_bg.darker(165).name()
        return theme.dialog.input_background

    def _emit_change(self, key: str, value):
        if callable(self._on_change):
            self._on_change(key, value)

    def _on_note_changed(self):
        text = self.note_edit.toPlainText()
        if len(text) > MAX_NOTE_LEN:
            cursor = self.note_edit.textCursor()
            pos = min(cursor.position(), MAX_NOTE_LEN)
            self.note_edit.blockSignals(True)
            self.note_edit.setPlainText(text[:MAX_NOTE_LEN])
            cursor = self.note_edit.textCursor()
            cursor.setPosition(pos)
            self.note_edit.setTextCursor(cursor)
            self.note_edit.blockSignals(False)
        self._note_timer.start()

    def _flush_note(self):
        if self._note_timer.isActive():
            self._note_timer.stop()
        text = self.note_edit.toPlainText()[:MAX_NOTE_LEN]
        if text != self._last_saved_note:
            self._last_saved_note = text
            self._emit_change("note", text)

    def _on_gallery_item_clicked(self, item: GalleryItem):
        if item is None:
            return
        if item.kind == "image" and callable(self._on_open_image):
            self._on_open_image(item.path)
        elif callable(self._on_open_file):
            self._on_open_file(item.path)

    def _check_style(self) -> str:
        disabled = theme.dialog_button.disabled_text
        disabled_png = _check_png(disabled)
        escaped = disabled_png.replace(os.sep, "/").replace('"', '\\"') if disabled_png else ""
        disabled_checked = f'image: url("{escaped}");' if escaped else ""
        return (
            checkbox_stylesheet(theme)
            + f"""
            QCheckBox {{ background: transparent; color: {self._text}; padding: 2px 0; }}
            QCheckBox:disabled {{ color: {disabled}; }}
            QCheckBox::indicator:disabled {{
                background-color: {theme.dialog.background};
                border: 1px solid {disabled};
            }}
            QCheckBox::indicator:checked:disabled {{
                background-color: {theme.dialog.background};
                border: 1px solid {disabled};
                {disabled_checked}
            }}
            """
        )

    def _note_style(self) -> str:
        d = theme.dialog
        return f"""
            QPlainTextEdit {{
                background-color: {d.input_background};
                color: {d.text};
                border: 1px solid {d.input_border};
                border-radius: 8px;
                padding: 6px 8px;
                font-size: 11px;
            }}
            QPlainTextEdit:focus {{
                border: 1px solid {d.input_focus};
            }}
        """ + scrollbar_stylesheet()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._finish(False)
            return
        super(_OverlayDialog, self).keyPressEvent(event)

    def mousePressEvent(self, event):
        if not self._card.geometry().contains(event.position().toPoint()):
            self._finish(False)
        event.accept()

    def _center_card(self):
        if self.width() > 0 and self.height() > 0:
            card_w = min(self.CARD_WIDTH, max(480, self.width() - 48))
            card_h = min(self.CARD_HEIGHT, max(380, self.height() - 48))
            if self._card.width() != card_w or self._card.height() != card_h:
                self._card.setFixedSize(card_w, card_h)
        super()._center_card()

    def _finish(self, accepted: bool):
        if not self._done:
            self._flush_note()
            if hasattr(self, "gallery"):
                self.gallery.shutdown()
        super()._finish(accepted)

    def closeEvent(self, event):
        self._flush_note()
        if hasattr(self, "gallery"):
            self.gallery.shutdown()
        super().closeEvent(event)

    def _build_result(self):
        return None


def load_about_info() -> tuple:
    path = resource_path("about.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            return "", []
        app_name = str(loaded.get("app_name") or "").strip()
        raw_fields = loaded.get("fields")
        if isinstance(raw_fields, dict):
            items = [(str(k), str(v)) for k, v in raw_fields.items()]
        else:
            items = [(str(k), str(v)) for k, v in loaded.items() if k != "app_name"]
        return app_name, items
    except Exception:
        return "", []


class AboutDialog(_OverlayDialog):

    def __init__(self, host: QWidget):
        super().__init__(host, "", card_width=400)
        first = self._layout.takeAt(0)
        if first and first.widget() is not None:
            first.widget().deleteLater()

        app_name, fields = load_about_info()

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 2)
        header.setSpacing(10)
        logo_pm = icons.pixmap("icon_logo", 34)
        if logo_pm is not None:
            logo_lbl = QLabel()
            logo_lbl.setPixmap(logo_pm)
            logo_lbl.setFixedSize(36, 36)
            logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            logo_lbl.setStyleSheet("background: transparent;")
            header.addWidget(logo_lbl)
        title_lbl = QLabel(app_name or "About")
        title_lbl.setTextFormat(Qt.TextFormat.PlainText)
        title_lbl.setStyleSheet(
            f"background: transparent; color: {self._text}; font-size: 19px; font-weight: 700;"
        )
        header.addWidget(title_lbl, stretch=1)
        self._layout.addLayout(header)

        if fields:
            grid = QGridLayout()
            grid.setContentsMargins(0, 4, 0, 6)
            grid.setHorizontalSpacing(14)
            grid.setVerticalSpacing(7)
            for row_idx, (label_text, val_text) in enumerate(fields):
                k_lbl = QLabel(f"{label_text}:")
                k_lbl.setTextFormat(Qt.TextFormat.PlainText)
                k_lbl.setStyleSheet(
                    f"background: transparent; color: {self._subtle}; font-size: 12px; font-weight: 600;"
                )
                v_lbl = QLabel(val_text)
                v_lbl.setTextFormat(Qt.TextFormat.PlainText)
                v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                v_lbl.setStyleSheet(
                    f"background: transparent; color: {self._text}; font-size: 12px;"
                )
                grid.addWidget(k_lbl, row_idx, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                grid.addWidget(v_lbl, row_idx, 1, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            grid.setColumnStretch(1, 1)
            self._layout.addLayout(grid)
        else:
            empty_lbl = QLabel("about.json could not be loaded.")
            empty_lbl.setTextFormat(Qt.TextFormat.PlainText)
            empty_lbl.setStyleSheet(f"background: transparent; color: {self._subtle}; font-size: 12px;")
            self._layout.addWidget(empty_lbl)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 0)
        btn_row.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(_styles.dialog_button(theme, "primary"))
        close_btn.clicked.connect(lambda: self._finish(False))
        btn_row.addWidget(close_btn)
        self._layout.addLayout(btn_row)

    def mousePressEvent(self, event):
        if not self._card.geometry().contains(event.position().toPoint()):
            self._finish(False)
        event.accept()

    def _build_result(self):
        return None
