"""Dialog "Verify Key": tempel sidik jari yang dikirim peer lewat jalur lain (WhatsApp, Discord, tatap muka).

Begitu isi tempelan terbaca sebagai sidik jari yang utuh, dialog langsung mencocokkannya (tanpa
perlu mengetik/menekan apa pun); user tidak perlu membandingkan huruf satu per satu. Yang dilakukan
saat cocok ditentukan pemanggil lewat `verify(text) -> verdict` (lihat LANMessenger.verify_peer_key).
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout)

from networking.shared import parse_fingerprint
from appearance import qfont, theme
from appearance import styles as _styles

# verdict -> (teks untuk user, "ok" | "warn" | "bad")
_RESULTS = {
    "trusted_new_key": ("Match. The new key was trusted and marked as verified.", "ok"),
    "unblocked": ("Match. The peer was unblocked and is trusted again.", "ok"),
    "verified": ("Match. This peer's key is now marked as verified.", "ok"),
    "matches_old_key": ("This matches the OLD key, not the pending one. The peer still holds the old key, so "
                        "whoever sent the pending key is probably an impostor. Consider blocking it.", "warn"),
    "mismatch": ("Does not match any key on record for this peer. Do not trust it until you have "
                 "checked the fingerprint with the peer again.", "bad"),
    "no_key": ("There is no key on record for this peer yet.", "bad"),
    "no_peer": ("This peer is no longer in the list.", "bad"),
    "invalid": ("Not a valid fingerprint. Paste the 32-character fingerprint (spaces are fine), "
                "a public key, or an invite token.", "bad"),
}
_SUCCESS = {"trusted_new_key", "unblocked", "verified", "matches_old_key"}


class VerifyKeyDialog(QDialog):
    def __init__(self, parent, peer_name: str, verify, details=()):
        """
        verify  : (text) -> verdict (str)
        details : [(label, fingerprint)] kunci yang sedang tercatat, ditampilkan untuk dibandingkan
        """
        super().__init__(parent)
        self._verify = verify
        self._last_attempt = ""
        self.changed = False          # True kalau ada keputusan yang tersimpan (pemanggil menyegarkan daftar)
        self.setWindowTitle("Verify Key")
        self.setModal(True)
        self.setMinimumWidth(420)

        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        title = QLabel(f"Verify the key of \"{peer_name}\"")
        title.setTextFormat(Qt.TextFormat.PlainText)         # nama berasal dari jaringan
        title.setFont(qfont("Bold", 11))
        title.setWordWrap(True)
        lay.addWidget(title)

        hint = QLabel("Ask the peer to send you their fingerprint through another channel "
                      "(WhatsApp, Discord, in person) and paste it here. It is checked automatically.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.text.muted};")
        lay.addWidget(hint)

        for label, fingerprint in details:
            row = QLabel(f"{label}: {fingerprint or '-'}")
            row.setTextFormat(Qt.TextFormat.PlainText)
            row.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row.setFont(qfont("Regular", 9))
            row.setWordWrap(True)
            lay.addWidget(row)

        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Paste fingerprint here…")
        self.edit.textChanged.connect(self._on_text_changed)
        self.edit.returnPressed.connect(self._attempt)
        lay.addWidget(self.edit)

        self.result = QLabel("")
        self.result.setWordWrap(True)
        lay.addWidget(self.result)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.btn_verify = QPushButton("Verify")
        self.btn_verify.setStyleSheet(_styles.dialog_button(theme, "primary", radius=8, padding="6px 16px"))
        self.btn_verify.clicked.connect(self._attempt)
        self.btn_close = QPushButton("Close")
        self.btn_close.setStyleSheet(_styles.dialog_button(theme, "normal", radius=8, padding="6px 16px"))
        self.btn_close.clicked.connect(self.reject)
        buttons.addWidget(self.btn_verify)
        buttons.addWidget(self.btn_close)
        lay.addLayout(buttons)

    # ------------------------------------------------------------------
    def _on_text_changed(self, text: str):
        """Otomatis: begitu tempelan terbaca utuh sebagai sidik jari, langsung dicocokkan."""
        normalized = parse_fingerprint(text)
        if not normalized or normalized != self._last_attempt:
            self._last_attempt = None
            self.result.setText("")
        if normalized:
            self._attempt()

    def _attempt(self):
        text = self.edit.text().strip()
        normalized = parse_fingerprint(text)
        if normalized and normalized == self._last_attempt and self.result.text():
            return                       # tempelan yang sama sudah diproses (cegah aksi ganda)
        self._last_attempt = normalized
        verdict = self._verify(text) if normalized else "invalid"
        message, level = _RESULTS.get(verdict, ("Unexpected result.", "bad"))
        color = {"ok": theme.status.online, "warn": theme.status.unread}.get(level, theme.status.failed)
        self.result.setStyleSheet(f"color: {color};")
        self.result.setText(message)
        if verdict in _SUCCESS:
            self.changed = True
        if level == "ok":
            self.btn_verify.setEnabled(False)
            self.edit.setReadOnly(True)
            self.btn_close.setText("Done")
