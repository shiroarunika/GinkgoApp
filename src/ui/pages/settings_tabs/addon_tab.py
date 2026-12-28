from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QMessageBox, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from appearance import qfont, theme
from appearance import styles as _styles
from core import addons as addons
from ui.components.peer_list_box import PeerListBox
from ui.components.toggle_switch import ToggleSwitch
from ui.pages.settings_widgets import _hint_label, make_scroll_pane, page_title
from utils import icons as icons

_BADGE_SIZE = 36


class AddonTabMixin:
    def _build_addon_page(self) -> QWidget:
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Add-on"))

        root.addWidget(_hint_label(
            "Manage optional add-ons installed alongside Ginkgo App. "
            "Add-ons can be added here when installed together with GinkgoApp Setup."
        ))

        self.box_addons = PeerListBox("Add-on", "No add-ons added yet.")
        self.box_available_addons = PeerListBox(
            "Available Add-ons", "All available add-ons have been added."
        )
        root.addWidget(self.box_addons)
        root.addWidget(self.box_available_addons)
        root.addStretch(1)
        return scroll

    def _addon_action_button(self, text: str, kind: str = "normal") -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=8, padding="5px 12px"))
        return btn

    def _make_addon_badge(self, entry: dict) -> QLabel:
        lbl = QLabel()
        lbl.setFixedSize(_BADGE_SIZE, _BADGE_SIZE)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet(
            f"background-color: {theme.settings_button.pressed}; color: {theme.text.primary};"
            f" border-radius: {_BADGE_SIZE // 2}px;"
        )
        pm = icons.pixmap(entry.get("icon_name") or "addon", 18, tint=theme.text.primary)
        if pm is not None and not pm.isNull():
            lbl.setPixmap(pm)
        else:
            lbl.setText((entry.get("name") or "A")[:1].upper())
            lbl.setFont(qfont("SemiBold", 11))
        return lbl

    def _make_addon_row(self, entry: dict) -> QWidget:
        added = bool(entry.get("added"))
        installed = bool(entry.get("installed"))
        enabled = bool(entry.get("enabled"))
        viewer_label = entry.get("viewer_label") or entry.get("executable") or ""

        if added:
            if not installed:
                subtitle = f"{entry['executable']} not found · Reinstall with GinkgoApp Setup"
                tooltip = f"{entry['description']}\n\nMissing executable: {entry['executable']}"
            elif enabled:
                subtitle = f"{viewer_label} · {entry['description']}"
                tooltip = f"{entry['description']}\n\nExecutable: {entry['exe_path']}"
            else:
                subtitle = f"{viewer_label} · Disabled"
                tooltip = f"{entry['description']}\n\nExecutable: {entry['exe_path']}"
        else:
            if installed:
                subtitle = f"{viewer_label} · {entry['description']}"
                tooltip = f"{entry['description']}\n\nInstalled at: {entry['exe_path']}"
            else:
                subtitle = f"Not installed · {entry['installer_note']}"
                tooltip = entry["installer_note"]

        row = QWidget()
        row.setObjectName("peerListRow")
        row.setStyleSheet("QWidget#peerListRow { background: transparent; }")
        row.setToolTip(tooltip)

        lay = QHBoxLayout(row)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(8)
        lay.addWidget(self._make_addon_badge(entry))

        texts = QVBoxLayout()
        texts.setSpacing(0)
        name = QLabel(entry["name"])
        name.setTextFormat(Qt.TextFormat.PlainText)
        name.setFont(qfont("SemiBold", 10))
        sub = QLabel(subtitle)
        sub.setTextFormat(Qt.TextFormat.PlainText)
        sub.setFont(qfont("Regular", 8))
        sub.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        for lbl in (name, sub):
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lbl.setMinimumWidth(0)
            texts.addWidget(lbl)
        lay.addLayout(texts, stretch=1)

        addon_id = entry["id"]
        if added:
            sw = ToggleSwitch()
            sw.setProperty("addon_id", addon_id)
            sw.blockSignals(True)
            sw.setChecked(enabled and installed)
            sw.blockSignals(False)
            sw.setEnabled(installed)
            sw.setToolTip(
                f"Enable or disable {entry['name']}" if installed else entry["installer_note"]
            )
            sw.toggled.connect(
                lambda checked, aid=addon_id, sub_lbl=sub, e=entry: self._on_toggle_addon(aid, checked, sub_lbl, e)
            )
            lay.addWidget(sw)

            btn_remove = self._addon_action_button("Remove", "danger")
            btn_remove.setProperty("addon_id", addon_id)
            btn_remove.clicked.connect(lambda _checked=False, aid=addon_id: self._on_remove_addon(aid))
            lay.addWidget(btn_remove)
        else:
            btn_add = self._addon_action_button("Add", "primary" if installed else "normal")
            btn_add.setProperty("addon_id", addon_id)
            btn_add.setEnabled(installed)
            btn_add.setToolTip(
                f"Add {entry['name']} to Ginkgo App" if installed else entry["installer_note"]
            )
            btn_add.clicked.connect(lambda _checked=False, aid=addon_id: self._on_add_addon(aid))
            lay.addWidget(btn_add)

        return row

    def _refresh_addon_tab(self):
        if not hasattr(self, "box_addons"):
            return
        entries = addons.get_addon_entries()
        added_rows = [self._make_addon_row(e) for e in entries if e["added"]]
        avail_rows = [self._make_addon_row(e) for e in entries if not e["added"]]
        self.box_addons.set_rows(added_rows)
        self.box_available_addons.set_rows(avail_rows)

    def _on_add_addon(self, addon_id: str):
        try:
            addons.add_addon(addon_id)
        except FileNotFoundError as exc:
            QMessageBox.warning(
                self,
                "Add-on not installed",
                f"{exc}\n\nPlease install this add-on together with GinkgoApp Setup.",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to add add-on:\n{exc}")
        self._refresh_addon_tab()

    def _on_remove_addon(self, addon_id: str):
        try:
            addons.remove_addon(addon_id)
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to remove add-on:\n{exc}")
        self._refresh_addon_tab()

    def _on_toggle_addon(self, addon_id: str, enabled: bool, sub_lbl=None, entry=None):
        try:
            addons.set_enabled(addon_id, enabled)
        except FileNotFoundError as exc:
            QMessageBox.warning(
                self,
                "Add-on not installed",
                f"{exc}\n\nPlease install this add-on together with GinkgoApp Setup.",
            )
            self._refresh_addon_tab()
            return
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to update add-on setting:\n{exc}")
            self._refresh_addon_tab()
            return
        if sub_lbl is not None and entry is not None:
            viewer_label = entry.get("viewer_label") or entry.get("executable") or ""
            if enabled:
                sub_lbl.setText(f"{viewer_label} · {entry['description']}")
            else:
                sub_lbl.setText(f"{viewer_label} · Disabled")
        else:
            self._refresh_addon_tab()
