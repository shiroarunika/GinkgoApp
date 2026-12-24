"""Split-view Create Group modal dialog using theme tokens only."""

from __future__ import annotations

import math

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from appearance import qcolor_text, qfont, scrollbar_stylesheet, styles as _styles, theme
from data.fixed_groups import sanitize_group_settings
from ui.components.checkbox_style import checkbox_stylesheet
from utils import icons as icons

from .crop_dialog import MAX_NAME_LEN, _OverlayDialog
from .helpers import round_pixmap as _helpers_round_pixmap

AVATAR_SIZE = 36


def _checked_pixmap(size: int = AVATAR_SIZE) -> QPixmap:
    """Return assets/icons/checked.png scaled to size, or a theme-painted checkmark fallback."""
    pm = icons.pixmap("checked", size)
    if pm is not None and not pm.isNull():
        return pm
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    bg = QColor(*qcolor_text(theme.text.primary))
    fg = QColor(*qcolor_text(theme.window.background))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(bg)
    p.drawEllipse(1, 1, size - 2, size - 2)
    pen = QPen(fg, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawLine(int(size * 0.28), int(size * 0.52), int(size * 0.44), int(size * 0.68))
    p.drawLine(int(size * 0.44), int(size * 0.68), int(size * 0.72), int(size * 0.34))
    p.end()
    return out


def _circular_placeholder(name: str, size: int = AVATAR_SIZE) -> QPixmap:
    """Return a circular placeholder avatar using theme colors."""
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    bg = QColor(*qcolor_text(theme.popup.background))
    border = QColor(*qcolor_text(theme.border.divider))
    fg = QColor(*qcolor_text(theme.text.primary))
    p.setBrush(bg)
    p.setPen(QPen(border, 1))
    p.drawEllipse(1, 1, size - 2, size - 2)
    letter = (name.strip()[:1] or "?").upper()
    p.setPen(fg)
    p.setFont(qfont("SemiBold", 11))
    p.drawText(out.rect(), Qt.AlignmentFlag.AlignCenter, letter)
    p.end()
    return out


def _round_pixmap(pm: QPixmap, size: int = AVATAR_SIZE) -> QPixmap:
    return _helpers_round_pixmap(pm, size)


class _MemberRow(QFrame):
    """Clickable multi-select member row with circular avatar -> checked icon transition."""

    toggled = Signal(str, bool)

    def __init__(self, pid: str, name: str, avatar_pm: QPixmap, checked_pm: QPixmap, parent=None):
        super().__init__(parent)
        self.pid = pid
        self.display_name = name
        self._avatar_pm = avatar_pm
        self._checked_pm = checked_pm
        self._selected = False

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(48)
        self.setObjectName("createGroupMemberRow")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 10, 6)
        lay.setSpacing(10)

        self._avatar = QLabel()
        self._avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self._avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._avatar.setStyleSheet("background: transparent;")
        self._avatar.setPixmap(self._avatar_pm)
        lay.addWidget(self._avatar)

        self._name_lbl = QLabel()
        self._name_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._name_lbl.setText(name)
        self._name_lbl.setFont(qfont("Medium", 10))
        self._name_lbl.setStyleSheet(f"color: {theme.dialog.text}; background: transparent;")
        lay.addWidget(self._name_lbl, 1)

        self._apply_style()

    def is_selected(self) -> bool:
        return self._selected

    def set_selected(self, value: bool) -> None:
        value = bool(value)
        if self._selected == value:
            return
        self._selected = value
        self._avatar.setPixmap(self._checked_pm if value else self._avatar_pm)
        self._apply_style()

    def _apply_style(self) -> None:
        bg = theme.settings_button.hover if self._selected else "transparent"
        self.setStyleSheet(
            f"QFrame#createGroupMemberRow {{ background-color: {bg}; border-radius: 10px; }}"
            f"QFrame#createGroupMemberRow:hover {{ background-color: {theme.settings_button.hover}; }}"
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.set_selected(not self._selected)
            self.toggled.emit(self.pid, self._selected)
            event.accept()
            return
        super().mousePressEvent(event)


class _MemberDialog(_OverlayDialog):
    """Bagian bersama dialog grup dan broadcast: kartu pilih peer (pencarian + baris avatar)."""

    def _build_members_card(self, peers: dict, avatar_fn=None) -> QFrame:
        self._rows: list[_MemberRow] = []
        self._checked_pm = _checked_pixmap(AVATAR_SIZE)

        left_card = QFrame()
        left_card.setObjectName("createGroupMembersCard")
        left_card.setStyleSheet(
            f"QFrame#createGroupMembersCard {{ background-color: {theme.dialog.input_background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
        )
        left_lay = QVBoxLayout(left_card)
        left_lay.setContentsMargins(16, 16, 16, 14)
        left_lay.setSpacing(10)

        left_title = self._label("Select Members", size=15, subtle=False, bold=True)
        left_lay.addWidget(left_title)

        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search name")
        self._search_input.setFixedHeight(34)
        self._search_input.setStyleSheet(self._pill_input_style())
        self._search_input.textChanged.connect(self._filter_members)
        left_lay.addWidget(self._search_input)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(280)
        self._scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#createGroupListBody { background: transparent; }"
            + scrollbar_stylesheet()
        )
        list_body = QWidget()
        list_body.setObjectName("createGroupListBody")
        self._list_lay = QVBoxLayout(list_body)
        self._list_lay.setContentsMargins(0, 0, 4, 0)
        self._list_lay.setSpacing(4)

        sorted_peers = sorted(
            (peers or {}).items(),
            key=lambda kv: (kv[1].get("username") or kv[0]).lower(),
        )
        for pid, info in sorted_peers:
            uname = info.get("username") or pid
            pm = avatar_fn(pid, AVATAR_SIZE) if callable(avatar_fn) else None
            if pm is None or pm.isNull():
                pm = _circular_placeholder(uname, AVATAR_SIZE)
            else:
                pm = _round_pixmap(pm, AVATAR_SIZE)
            row = _MemberRow(pid, uname, pm, self._checked_pm)
            row.toggled.connect(self._clear_error)
            self._rows.append(row)
            self._list_lay.addWidget(row)

        self._empty_lbl = self._label("No members found", size=12, subtle=True)
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_lbl.setVisible(len(self._rows) == 0)
        self._list_lay.addWidget(self._empty_lbl)
        self._list_lay.addStretch(1)

        self._scroll.setWidget(list_body)
        left_lay.addWidget(self._scroll, 1)
        return left_card

    def _pill_input_style(self) -> str:
        d = theme.dialog
        return (
            f"QLineEdit {{ background-color: {d.input_background}; color: {d.text};"
            f" border: 1px solid {d.border}; border-radius: 17px; padding: 0 14px; font-size: 13px; }}"
            f"QLineEdit:focus {{ border-color: {theme.dialog.input_focus}; }}"
        )

    def _filter_members(self, text: str) -> None:
        needle = text.strip().lower()
        visible = 0
        for row in self._rows:
            match = not needle or needle in row.display_name.lower()
            row.setVisible(match)
            if match:
                visible += 1
        self._empty_lbl.setVisible(visible == 0)

    def _clear_error(self, *_args) -> None:
        self._error_lbl.hide()

    def _selected_member_ids(self) -> list[str]:
        return [row.pid for row in self._rows if row.is_selected()]


class CreateGroupDialog(_MemberDialog):
    """Two-column split-view modal for creating Fixed or Temporary groups."""

    def __init__(self, host: QWidget, peers: dict, avatar_fn=None):
        super().__init__(host, title="", card_width=700)
        # Remove the default header title label added by _OverlayDialog so the split layout owns the top edge.
        if self._layout.count() > 0:
            top_item = self._layout.takeAt(0)
            if top_item and top_item.widget() is not None:
                top_item.widget().deleteLater()
        self._layout.setContentsMargins(24, 24, 24, 24)
        self._layout.setSpacing(0)

        self._group_type = "fixed"

        split = QHBoxLayout()
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(20)
        self._layout.addLayout(split)

        split.addWidget(self._build_members_card(peers, avatar_fn), 45)

        # ---- Right Panel (~55%): Group Settings form ----
        right_panel = QWidget()
        right_panel.setStyleSheet("background: transparent;")
        right_lay = QVBoxLayout(right_panel)
        right_lay.setContentsMargins(0, 4, 0, 0)
        right_lay.setSpacing(10)

        right_lay.addWidget(self._label("Group settings", size=15, subtle=False, bold=True))

        self._name_input = QLineEdit()
        self._name_input.setMaxLength(MAX_NAME_LEN)
        self._name_input.setPlaceholderText("Group name")
        self._name_input.setFixedHeight(34)
        self._name_input.setStyleSheet(self._pill_input_style())
        self._name_input.textChanged.connect(self._clear_error)
        self._name_input.returnPressed.connect(lambda: self._finish(True))
        right_lay.addWidget(self._name_input)

        right_lay.addWidget(self._label("Group type", size=12, subtle=False, bold=True))

        seg_box = QFrame()
        seg_box.setObjectName("groupTypeSegment")
        seg_box.setFixedHeight(38)
        seg_box.setStyleSheet(
            f"QFrame#groupTypeSegment {{ background-color: {theme.dialog.input_background};"
            f" border: 1px solid {theme.dialog.border}; border-radius: 19px; }}"
        )
        seg_lay = QHBoxLayout(seg_box)
        seg_lay.setContentsMargins(3, 3, 3, 3)
        seg_lay.setSpacing(4)

        self._btn_fixed = QPushButton("Fixed Group")
        self._btn_temp = QPushButton("Temporary Group")
        for btn, kind in ((self._btn_fixed, "fixed"), (self._btn_temp, "temporary")):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(30)
            btn.clicked.connect(lambda _=False, k=kind: self._set_group_type(k))
            seg_lay.addWidget(btn, 1)
        right_lay.addWidget(seg_box)
        self._refresh_type_buttons()

        right_lay.addWidget(self._label("Advanced settings", size=12, subtle=False, bold=True))

        cb_css = checkbox_stylesheet(theme)
        self._cb_invite = QCheckBox("Allow members to invite")
        self._cb_files = QCheckBox("Allow file sharing")
        self._cb_slow = QCheckBox("Slow mode (5s cooldown)")
        self._cb_invite.setChecked(True)
        self._cb_files.setChecked(True)
        self._cb_slow.setChecked(False)
        for cb in (self._cb_invite, self._cb_files, self._cb_slow):
            cb.setCursor(Qt.CursorShape.PointingHandCursor)
            cb.setStyleSheet(cb_css)
            right_lay.addWidget(cb)

        right_lay.addWidget(self._label("Max file size limit:", size=12, subtle=False, bold=True))

        self._max_size_input = QLineEdit()
        self._max_size_input.setPlaceholderText("MB")
        self._max_size_input.setFixedHeight(34)
        self._max_size_input.setStyleSheet(self._rect_input_style())
        self._max_size_input.textChanged.connect(self._clear_error)
        self._max_size_input.returnPressed.connect(lambda: self._finish(True))
        right_lay.addWidget(self._max_size_input)

        right_lay.addWidget(self._label("*blank is no file size limit", size=11, subtle=True))

        self._error_lbl = self._label("", size=11, subtle=False)
        self._error_lbl.setStyleSheet(
            f"background: transparent; color: {theme.status.failed}; font-size: 11px; font-weight: 600;"
        )
        self._error_lbl.hide()
        right_lay.addWidget(self._error_lbl)

        right_lay.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        create_btn = QPushButton("Create")
        create_btn.setDefault(True)
        for btn, kind in ((cancel_btn, "normal"), (create_btn, "primary")):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=10, padding="8px 18px"))
        cancel_btn.clicked.connect(lambda: self._finish(False))
        create_btn.clicked.connect(lambda: self._finish(True))
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(create_btn)
        right_lay.addLayout(btn_row)

        split.addWidget(right_panel, 55)

    def _rect_input_style(self) -> str:
        d = theme.dialog
        return (
            f"QLineEdit {{ background-color: {d.input_background}; color: {d.text};"
            f" border: 1px solid {d.border}; border-radius: 8px; padding: 0 10px; font-size: 13px; }}"
            f"QLineEdit:focus {{ border-color: {theme.dialog.input_focus}; }}"
        )

    def _set_group_type(self, kind: str) -> None:
        self._group_type = "fixed" if kind == "fixed" else "temporary"
        self._refresh_type_buttons()

    def _refresh_type_buttons(self) -> None:
        active_css = (
            f"QPushButton {{ background-color: {theme.text.primary}; color: {theme.window.background};"
            " border: none; border-radius: 15px; font-weight: 600; font-size: 12px; padding: 0 10px; }"
        )
        inactive_css = (
            f"QPushButton {{ background-color: {theme.dialog.background}; color: {theme.dialog.subtle};"
            " border: none; border-radius: 15px; font-weight: 500; font-size: 12px; padding: 0 10px; }"
            f"QPushButton:hover {{ color: {theme.dialog.text}; }}"
        )
        is_fixed = self._group_type == "fixed"
        self._btn_fixed.setStyleSheet(active_css if is_fixed else inactive_css)
        self._btn_temp.setStyleSheet(inactive_css if is_fixed else active_css)

    def _after_show(self) -> None:
        self._name_input.setFocus()

    def _can_accept(self) -> bool:
        if not self._name_input.text().strip():
            self._error_lbl.setText("Please enter a group name.")
            self._error_lbl.show()
            self._center_card()
            self._name_input.setFocus()
            return False
        if not self._selected_member_ids():
            self._error_lbl.setText("Please select at least 1 member.")
            self._error_lbl.show()
            self._center_card()
            return False
        raw_limit = self._max_size_input.text().strip()
        if raw_limit:
            try:
                val = float(raw_limit)
                if not math.isfinite(val) or val <= 0:
                    raise ValueError
            except ValueError:
                self._error_lbl.setText("Max file size limit must be a positive number.")
                self._error_lbl.show()
                self._center_card()
                self._max_size_input.setFocus()
                return False
        return True

    def _build_result(self) -> dict:
        raw_limit = self._max_size_input.text().strip()
        settings = sanitize_group_settings({
            "allow_members_invite": self._cb_invite.isChecked(),
            "allow_file_sharing": self._cb_files.isChecked(),
            "slow_mode": self._cb_slow.isChecked(),
            "max_file_size_mb": raw_limit if raw_limit else None,
        })
        return {
            "name": self._name_input.text().strip(),
            "members": self._selected_member_ids(),
            "group_type": self._group_type,
            "settings": settings,
        }


class CreateBroadcastDialog(_MemberDialog):
    """Buat daftar broadcast. exec() -> (nama, [peer_id, ...]) atau None."""

    def __init__(self, host: QWidget, peers: dict, avatar_fn=None):
        super().__init__(host, title="Create Broadcast List", card_width=400)

        self._name_input = QLineEdit()
        self._name_input.setMaxLength(MAX_NAME_LEN)
        self._name_input.setPlaceholderText("Broadcast list name")
        self._name_input.setFixedHeight(34)
        self._name_input.setStyleSheet(self._pill_input_style())
        self._name_input.textChanged.connect(self._clear_error)
        self._name_input.returnPressed.connect(lambda: self._finish(True))
        self._layout.addWidget(self._name_input)
        self._layout.addWidget(self._build_members_card(peers, avatar_fn))

        self._error_lbl = self._label("", size=11, subtle=False)
        self._error_lbl.setStyleSheet(
            f"background: transparent; color: {theme.status.failed}; font-size: 11px; font-weight: 600;"
        )
        self._error_lbl.hide()
        self._layout.addWidget(self._error_lbl)

        btn_row = QHBoxLayout()
        self._select_btn = QPushButton("Select all")
        self._select_btn.setMinimumWidth(120)
        cancel_btn = QPushButton("Cancel")
        create_btn = QPushButton("Create")
        for btn, kind in ((self._select_btn, "normal"), (cancel_btn, "normal"), (create_btn, "primary")):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAutoDefault(False)
            btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=10, padding="8px 18px"))
        self._select_btn.clicked.connect(self._toggle_select_all)
        cancel_btn.clicked.connect(lambda: self._finish(False))
        create_btn.clicked.connect(lambda: self._finish(True))
        btn_row.addWidget(self._select_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(create_btn)
        self._layout.addLayout(btn_row)
        for row in self._rows:
            row.toggled.connect(self._refresh_select_button)

    def _all_selected(self) -> bool:
        return bool(self._rows) and all(row.is_selected() for row in self._rows)

    def _toggle_select_all(self) -> None:
        value = not self._all_selected()
        for row in self._rows:
            row.set_selected(value)
        self._clear_error()
        self._refresh_select_button()

    def _refresh_select_button(self, *_args) -> None:
        self._select_btn.setText("Deselect all" if self._all_selected() else "Select all")

    def _after_show(self) -> None:
        self._name_input.setFocus()

    def _can_accept(self) -> bool:
        error = ""
        if not self._name_input.text().strip():
            error = "Please enter a list name."
            self._name_input.setFocus()
        elif not self._selected_member_ids():
            error = "Please select at least 1 member."
        self._error_lbl.setText(error)
        self._error_lbl.setVisible(bool(error))
        if error:
            self._center_card()
        return not error

    def _build_result(self):
        return (self._name_input.text().strip(), self._selected_member_ids())


class ForwardMessageDialog(_MemberDialog):
    """Pilih satu atau beberapa peer untuk meneruskan pesan (UI mirip broadcast).
    exec() -> [peer_id, ...] atau None."""

    def __init__(self, host: QWidget, peers: dict, avatar_fn=None):
        super().__init__(host, title="Forward Message", card_width=400)

        self._layout.addWidget(self._build_members_card(peers, avatar_fn))

        self._error_lbl = self._label("", size=11, subtle=False)
        self._error_lbl.setStyleSheet(
            f"background: transparent; color: {theme.status.failed}; font-size: 11px; font-weight: 600;"
        )
        self._error_lbl.hide()
        self._layout.addWidget(self._error_lbl)

        btn_row = QHBoxLayout()
        self._select_btn = QPushButton("Select all")
        self._select_btn.setMinimumWidth(120)
        cancel_btn = QPushButton("Cancel")
        forward_btn = QPushButton("Forward")
        for btn, kind in ((self._select_btn, "normal"), (cancel_btn, "normal"), (forward_btn, "primary")):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAutoDefault(False)
            btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=10, padding="8px 18px"))
        self._select_btn.clicked.connect(self._toggle_select_all)
        cancel_btn.clicked.connect(lambda: self._finish(False))
        forward_btn.clicked.connect(lambda: self._finish(True))
        btn_row.addWidget(self._select_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(forward_btn)
        self._layout.addLayout(btn_row)
        for row in self._rows:
            row.toggled.connect(self._refresh_select_button)

    def _all_selected(self) -> bool:
        return bool(self._rows) and all(row.is_selected() for row in self._rows)

    def _toggle_select_all(self) -> None:
        value = not self._all_selected()
        for row in self._rows:
            row.set_selected(value)
        self._clear_error()
        self._refresh_select_button()

    def _refresh_select_button(self, *_args) -> None:
        self._select_btn.setText("Deselect all" if self._all_selected() else "Select all")

    def _after_show(self) -> None:
        self._search_input.setFocus()

    def _can_accept(self) -> bool:
        error = "" if self._selected_member_ids() else "Please select at least 1 peer."
        self._error_lbl.setText(error)
        self._error_lbl.setVisible(bool(error))
        if error:
            self._center_card()
        return not error

    def _build_result(self):
        return self._selected_member_ids()
