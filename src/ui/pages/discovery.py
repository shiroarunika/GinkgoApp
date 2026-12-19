"""Discovery page: Invite Token (VPN / Direct Connect) moved out of Security Settings."""
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from appearance import qfont, theme
from appearance import styles as _styles
from networking.shared import (
    identity_available, my_public_key_b64, parse_invite_token,
)
from ui.pages.settings_widgets import _begin_section, _centered_scroll_page, _divider, _hint_label
from utils import icons as icons


class DiscoveryUI(QWidget):
    """Direct peer discovery via Invite Token (VPN / Direct Connect)."""

    def __init__(self, parent=None, get_net=None):
        super().__init__(parent)
        self._get_net = get_net
        self._my_pk = ""
        self._last_token = ""
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._build()

    def _net(self):
        return self._get_net() if callable(self._get_net) else None

    def _build(self):
        root = _centered_scroll_page(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(10)

        head = QHBoxLayout()
        self.btn_back = QPushButton()
        back_icon = icons.icon("exit_setting", 22, tint=theme.text.primary)
        if back_icon is not None:
            self.btn_back.setIcon(back_icon)
            self.btn_back.setIconSize(QSize(22, 22))
        else:
            self.btn_back.setText("←")
        self.btn_back.setFixedSize(32, 32)
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.text.primary};"
            f" font-size: 16pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.settings_button.pressed}; border-radius: 16px; }}"
        )
        head.addWidget(self.btn_back)
        title = QLabel("Discovery")
        title.setFont(qfont("Bold", 14))
        head.addWidget(title)
        head.addStretch(1)
        root.addLayout(head)
        root.addWidget(_divider())

        sec_invite = _begin_section(root, "Invite Token (VPN / Direct Connect)", add_divider=False)
        sec_invite.addWidget(_hint_label(
            "Connect directly to a peer over VPN or another subnet when UDP broadcast cannot reach them."
        ))

        card = QFrame()
        card.setObjectName("inviteCard")
        card.setStyleSheet(
            f"QFrame#inviteCard {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 12px; }}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(6)

        lbl_addr = QLabel("Your address in the invite (use your VPN IP, e.g. 100.x.x.x, when connecting over a VPN)")
        lbl_addr.setFont(qfont("Regular", 9))
        lbl_addr.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        lbl_addr.setWordWrap(True)
        lay.addWidget(lbl_addr)

        self.edit_invite_ip = QLineEdit()
        self.edit_invite_ip.setPlaceholderText("Your IP address")
        lay.addWidget(self.edit_invite_ip)

        row = QHBoxLayout()
        row.setContentsMargins(0, 4, 0, 2)
        self.btn_copy_token = QPushButton("Copy invite token")
        self.btn_copy_token.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy_token.clicked.connect(self._copy_invite_token)
        row.addWidget(self.btn_copy_token)
        row.addStretch(1)
        lay.addLayout(row)

        self.lbl_invite_status = QLabel(
            "The token holds your IP, your ID and your key fingerprint (nothing secret). Send it to your colleague."
        )
        self.lbl_invite_status.setFont(qfont("Regular", 8))
        self.lbl_invite_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        self.lbl_invite_status.setWordWrap(True)
        lay.addWidget(self.lbl_invite_status)

        div = QFrame()
        div.setFrameShape(QFrame.Shape.HLine)
        div.setFixedHeight(1)
        div.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
        lay.addWidget(div)

        lbl_paste = QLabel("Connect with a colleague's invite token")
        lbl_paste.setFont(qfont("Regular", 9))
        lbl_paste.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        lay.addWidget(lbl_paste)

        token_row = QHBoxLayout()
        self.edit_token = QLineEdit()
        self.edit_token.setPlaceholderText("Paste ginkgo://… token")
        self.edit_token.textChanged.connect(self._on_token_text_changed)
        self.edit_token.returnPressed.connect(self._connect_with_token)
        token_row.addWidget(self.edit_token, stretch=1)

        self.btn_connect = QPushButton("Connect")
        self.btn_connect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect.setStyleSheet(_styles.dialog_button(theme, "primary", radius=8, padding="6px 14px"))
        self.btn_connect.clicked.connect(self._connect_with_token)
        token_row.addWidget(self.btn_connect)
        lay.addLayout(token_row)

        self.lbl_connect_status = QLabel("")
        self.lbl_connect_status.setFont(qfont("Regular", 8))
        self.lbl_connect_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        self.lbl_connect_status.setWordWrap(True)
        lay.addWidget(self.lbl_connect_status)

        sec_invite.addWidget(card)
        root.addStretch(1)
        self._refresh_identity()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_identity()

    def _refresh_identity(self):
        self._my_pk = my_public_key_b64() if identity_available() else ""
        self.btn_copy_token.setEnabled(bool(self._my_pk))
        net = self._net()
        if net is not None and not self.edit_invite_ip.text().strip():
            self.edit_invite_ip.setText(net.local_ip)

    def _copy_invite_token(self):
        net = self._net()
        token = net.make_invite_token(self.edit_invite_ip.text()) if net is not None else ""
        if not token:
            self.lbl_invite_status.setText(
                "Enter a valid IPv4 address (not 127.x or 0.0.0.0). The identity key must also be available."
            )
            return
        QApplication.clipboard().setText(token)
        original = self.btn_copy_token.property("orig_text")
        if not original:
            original = self.btn_copy_token.text()
            self.btn_copy_token.setProperty("orig_text", original)
        self.btn_copy_token.setText("Copied ✓")
        QTimer.singleShot(1500, self.btn_copy_token, lambda b=self.btn_copy_token, t=original: b.setText(t))
        self.lbl_invite_status.setText(
            "Token copied. Send it to your colleague; they paste it under \"Connect with a colleague's invite token\"."
        )

    def _on_token_text_changed(self, text: str):
        self.lbl_connect_status.setText("")
        if parse_invite_token(text) is not None and text.strip() != self._last_token:
            self._connect_with_token()

    def _connect_with_token(self):
        net = self._net()
        text = self.edit_token.text().strip()
        if net is None:
            return
        self._last_token = text
        status, detail = net.connect_with_token(text)
        self.lbl_connect_status.setText({
            "sent": (
                f"Connecting to {detail}… The expected key fingerprint is registered, so a different "
                "key claiming this ID is rejected from the first packet. The peer appears in your "
                "contact list once it answers."
            ),
            "invalid": "Not a valid invite token. It looks like ginkgo://<ip>|<id>|<fingerprint>.",
            "self": "That is your own invite token.",
            "no_identity": "Your identity key is not available, so no secure connection can be made.",
            "blocked": f"\"{detail}\" is blocked. Unblock the peer first.",
            "fingerprint_conflict": (
                f"The fingerprint in this token differs from the key you already trust "
                f"for \"{detail}\". Nothing was sent. Check with your colleague."
            ),
        }.get(status, "Unexpected result."))
