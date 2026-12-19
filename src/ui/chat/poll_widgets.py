"""Tampilan polling: isi bubble, dialog buat polling, dan aturan data yang dipakai bersama."""
import uuid

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QFrame, QHBoxLayout, QLineEdit, QProgressBar, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from appearance import qfont, scrollbar_stylesheet, theme
from appearance import styles as _styles
from ui.components.checkbox_style import checkbox_stylesheet

from .crop_dialog import _OverlayDialog
from .helpers import plain_label

MAX_OPTIONS = 12
FIELD_HEIGHT = 34
OPTION_GAP = 6
MAX_QUESTION_LEN = 255
MAX_OPTION_LEN = 100


def clean_poll(data) -> dict | None:
    """Validasi data polling dari jaringan. None kalau tidak layak."""
    if not isinstance(data, dict):
        return None
    try:
        raw_id = data["id"]
        raw_question = data["question"]
        raw_options = data["options"]
        if raw_id is None or raw_question is None or not isinstance(raw_options, list):
            return None
        if any(o is None for o in raw_options):
            return None
        poll_id = str(raw_id)[:64]
        question = str(raw_question).strip()[:MAX_QUESTION_LEN]
        options = [str(o).strip()[:MAX_OPTION_LEN] for o in raw_options]
        multi = bool(data["multi"])
        votes = {}
        for voter, picks in dict(data.get("votes") or {}).items():
            picks = clean_choices(picks, len(options), multi)
            if picks:
                votes[str(voter)[:64]] = picks
        rev = int(data.get("rev", 0))
        creator = str(data.get("creator", ""))[:64]
    except (KeyError, TypeError, ValueError):
        return None
    if (not poll_id or not question or not 2 <= len(options) <= MAX_OPTIONS
            or not all(options) or len(set(options)) != len(options)):
        return None
    return {"id": poll_id, "question": question, "options": options, "multi": multi,
            "votes": votes, "rev": rev, "creator": creator}


def clean_choices(picks, option_count: int, multi: bool) -> list:
    if not isinstance(picks, list):
        return []
    valid = sorted({p for p in picks if type(p) is int and 0 <= p < option_count})
    return valid if multi else valid[:1]


class PollWidget(QWidget):
    voted = Signal(list)          # pilihan lengkap milik kita setelah diklik
    view_votes = Signal()

    def __init__(self, poll: dict, my_id: str, online: bool, color: str, width: int, pending=None, members: int = 0, parent=None):
        super().__init__(parent)
        self.setFixedWidth(width)
        if pending is not None:       # tampilkan pilihan kita dulu, sambil menunggu ACK Admin
            votes = {k: v for k, v in poll["votes"].items() if k != my_id}
            if pending:
                votes[my_id] = pending
            poll = dict(poll, votes=votes)
        mine = poll["votes"].get(my_id, [])
        counts = [sum(i in v for v in poll["votes"].values()) for i in range(len(poll["options"]))]
        total = max(members, len(poll["votes"]), 1)     # bar = bagian anggota grup yang memilih opsi ini
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        def label(text, size=9, weight="Regular"):
            lbl = plain_label(text)
            lbl.setFont(qfont(weight, size))
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {color}; background: transparent;")
            layout.addWidget(lbl)
            return lbl

        label(poll["question"], 10, "SemiBold")
        label("Select one or more" if poll["multi"] else "Select one", 8)
        for index, option in enumerate(poll["options"]):
            layout.addSpacing(8)                       # jarak antar pilihan
            row = QHBoxLayout()
            box = QCheckBox()
            box.setChecked(index in mine)
            box.setEnabled(online and pending is None)
            box.setCursor(Qt.CursorShape.PointingHandCursor)
            box.setStyleSheet(
                f"QCheckBox::indicator {{ width: 14px; height: 14px; border-radius: 9px; border: 2px solid {color}; }}"
                f"QCheckBox::indicator:checked {{ background: {theme.accent.link}; border-color: {theme.accent.link}; }}")
            box.clicked.connect(lambda checked, i=index: self._toggle(i, checked, mine, poll["multi"]))
            row.addWidget(box, 0, Qt.AlignmentFlag.AlignTop)
            text = plain_label(option)                 # label terpisah supaya teks panjang bisa turun baris
            text.setWordWrap(True)
            text.setStyleSheet(f"color: {color}; background: transparent;")
            row.addWidget(text, 1)
            count = plain_label(str(counts[index]))
            count.setStyleSheet(f"color: {color}; background: transparent;")
            row.addWidget(count, 0, Qt.AlignmentFlag.AlignTop)
            layout.addLayout(row)
            bar = QProgressBar()
            bar.setRange(0, total)
            bar.setValue(counts[index])
            bar.setTextVisible(False)
            bar.setFixedHeight(6)
            bar.setStyleSheet(f"QProgressBar {{ background: {theme.border.divider}; border: none; border-radius: 3px; }}"
                              f"QProgressBar::chunk {{ background: {theme.accent.link}; border-radius: 3px; }}")
            layout.addWidget(bar)
        if pending is not None:
            label("Updating...", 8)
        elif not online:
            label("Waiting for the Admin to be online", 8)
        view = QPushButton("View votes")
        view.setCursor(Qt.CursorShape.PointingHandCursor)
        view.setStyleSheet(f"QPushButton {{ color: {color}; background: transparent; border: none; padding: 4px; }}")
        view.clicked.connect(self.view_votes)
        layout.addWidget(view)

    def _toggle(self, index, checked, mine, multi):
        picks = set(mine) if multi else set()
        picks.add(index) if checked else picks.discard(index)
        self.voted.emit(sorted(picks))


class CreatePollDialog(_OverlayDialog):
    """exec() -> dict polling baru atau None."""

    def __init__(self, host: QWidget):
        super().__init__(host, title="Create Poll", card_width=400)
        self._question = self._field("Ask question", MAX_QUESTION_LEN)
        self._options = []
        # Daftar opsi bisa digulir, supaya 12 opsi tetap muat di jendela kecil.
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet()
            + "QWidget#qt_scrollarea_vcontainer { background: transparent; }")   # jalur scrollbar tanpa warna latar
        content = QWidget()
        content.setObjectName("pollOptions")
        content.setStyleSheet("QWidget#pollOptions { background: transparent; }")
        self._scroll.viewport().setStyleSheet("background: transparent;")
        self._option_box = QVBoxLayout(content)
        self._option_box.setContentsMargins(0, 0, 0, 0)
        self._option_box.setSpacing(OPTION_GAP)
        self._scroll.setWidget(content)
        self._layout.addWidget(self._scroll)
        self._add_option()
        self._add_option()
        self._multi = QCheckBox("Allow multiple answers")
        self._multi.setChecked(True)
        self._multi.setStyleSheet(checkbox_stylesheet(theme) + "QCheckBox { background: transparent; }")
        self._layout.addWidget(self._multi)
        self._error = self._label("", size=11, subtle=False)
        self._error.hide()
        self._layout.addWidget(self._error)
        row = QHBoxLayout()
        row.addStretch(1)
        for text, kind, accept in (("Cancel", "normal", False), ("Send", "primary", True)):
            btn = QPushButton(text)
            btn.setAutoDefault(False)
            btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=10, padding="8px 18px"))
            btn.clicked.connect(lambda _=False, a=accept: self._finish(a))
            row.addWidget(btn)
        self._layout.addLayout(row)

    def _field(self, hint, max_len):
        edit = QLineEdit()
        edit.setPlaceholderText(hint)
        edit.setMaxLength(max_len)
        edit.setFixedHeight(FIELD_HEIGHT)
        edit.setStyleSheet(
            f"QLineEdit {{ background-color: {theme.dialog.input_background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: 17px; padding: 0 16px; }}"
            f"QLineEdit:focus {{ border-color: {theme.dialog.input_focus}; }}")
        self._layout.addWidget(edit)
        return edit

    def _add_option(self):
        """Seperti WhatsApp: kolom baru muncul saat kolom terakhir mulai diisi."""
        edit = self._field("+ Add option", MAX_OPTION_LEN)
        self._option_box.addWidget(edit)     # _field memasang ke kartu; dipindah ke daftar opsi
        self._options.append(edit)
        edit.textChanged.connect(self._grow)
        edit.show()
        self._fit_options()

    def _fit_options(self):
        count = len(self._options)
        wanted = count * FIELD_HEIGHT + (count - 1) * OPTION_GAP
        room = max(2 * FIELD_HEIGHT + OPTION_GAP, self._host.height() - 300)   # sisa tinggi untuk bagian lain
        self._scroll.setFixedHeight(min(wanted, room))
        self._layout.activate()

    def _grow(self, _text):
        if self._options[-1].text() and len(self._options) < MAX_OPTIONS:
            self._add_option()
            self._center_card()
            bar = self._scroll.verticalScrollBar()
            QTimer.singleShot(0, bar, lambda b=bar: b.setValue(b.maximum()))

    def _after_show(self):
        self._question.setFocus()

    def _values(self):
        return [e.text().strip() for e in self._options if e.text().strip()]

    def _can_accept(self) -> bool:
        options = self._values()
        error = ""
        if not self._question.text().strip():
            error = "Please enter a question."
        elif len(options) < 2:
            error = "Please add at least 2 options."
        elif len(set(options)) != len(options):
            error = "Options must be different."
        self._error.setText(error)
        self._error.setVisible(bool(error))
        if error:
            self._center_card()
        return not error

    def _build_result(self):
        return {"id": uuid.uuid4().hex, "question": self._question.text().strip(), "options": self._values(),
                "multi": self._multi.isChecked(), "votes": {}, "rev": 0, "creator": ""}
