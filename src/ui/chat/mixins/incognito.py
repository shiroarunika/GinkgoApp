from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from appearance import theme
from config import reader as configreader
from utils import icons, notif_helper

from ..dialogs import AboutDialog, ChoiceDialog
from ..helpers import AVATAR_SIZE

INCOGNITO_TRIGGER = "Start:Incognito"
ABOUT_TRIGGER = "start:about"
ADVANCED_SETTINGS_TRIGGER = "start:advancedsettings"
SECURITY_MONITORING_TRIGGER = "start:securitymonitoring"


class IncognitoMixin:

    @staticmethod
    def _incognito_target_id(session_id: str) -> str:
        return f"INCOGNITO-{session_id}"

    @staticmethod
    def _incognito_session_id(target_id: str) -> str:
        if isinstance(target_id, str) and target_id.startswith("INCOGNITO-"):
            return target_id[len("INCOGNITO-"):]
        return ""

    def _incognito_peer_for_target(self, target_id: str):
        sess = getattr(self, "_incognito_session", None)
        if not sess or sess.get("state") != "active":
            return None
        if sess.get("target_id") == target_id:
            return sess.get("peer_id")
        return None

    def _incognito_avatar_pixmap(self, size: int = AVATAR_SIZE):
        return icons.pixmap("privacy", max(18, size - 10), tint=theme.accent.link)

    def _on_peer_search_changed(self, text: str):
        norm = text.strip().casefold()
        if norm in (ABOUT_TRIGGER, ADVANCED_SETTINGS_TRIGGER, SECURITY_MONITORING_TRIGGER):
            if getattr(self, "_incognito_select_mode", False):
                self._incognito_select_mode = False
                self._incognito_selected_peer = None
                if hasattr(self, "incognito_select_bar"):
                    self.incognito_select_bar.hide()
            if hasattr(self, "peer_search"):
                self.peer_search.clear()
            if norm == ABOUT_TRIGGER:
                QTimer.singleShot(0, self._open_about_dialog)
            elif norm == ADVANCED_SETTINGS_TRIGGER:
                QTimer.singleShot(0, self._open_advanced_settings_window)
            elif norm == SECURITY_MONITORING_TRIGGER:
                QTimer.singleShot(0, self._open_security_monitoring_window)
            return
        is_trigger = (norm == INCOGNITO_TRIGGER.casefold())
        if is_trigger:
            self.open_incognito_selection(clear_search=False)
            return

        if getattr(self, "_incognito_select_mode", False):
            self._incognito_select_mode = False
            self._incognito_selected_peer = None
            if hasattr(self, "incognito_select_bar"):
                self.incognito_select_bar.hide()
        self._refresh_peer_list(immediate=True)

    def open_incognito_selection(self, *, clear_search: bool = True):
        if clear_search and hasattr(self, "peer_search") and self.peer_search.text():
            prev = self.peer_search.blockSignals(True)
            self.peer_search.clear()
            self.peer_search.blockSignals(prev)
        if not getattr(self, "_incognito_select_mode", False):
            self._incognito_select_mode = True
            self._incognito_selected_peer = None
        if hasattr(self, "incognito_select_bar"):
            self.incognito_select_bar.show()
        self._sync_incognito_select_bar()
        self._refresh_peer_list(immediate=True)

    def _open_about_dialog(self):
        if getattr(self, "_about_dialog_open", False):
            return
        self._about_dialog_open = True
        try:
            AboutDialog(self.window()).exec()
        finally:
            self._about_dialog_open = False

    def _open_advanced_settings_window(self):
        win = self.window()
        if hasattr(win, "open_advanced_settings"):
            win.open_advanced_settings()

    def _open_security_monitoring_window(self):
        win = self.window()
        if hasattr(win, "open_security_monitoring"):
            win.open_security_monitoring()

    def _sync_incognito_select_bar(self):
        if not hasattr(self, "lbl_incog_select"):
            return
        if getattr(self, "_incognito_session", None) is not None:
            self.lbl_incog_select.setText("Only 1 Incognito session is allowed at a time")
            self.btn_incog_start.setEnabled(False)
            return
        pid = getattr(self, "_incognito_selected_peer", None)
        if pid:
            pinfo = self.net.get_peers().get(pid) if getattr(self, "net", None) is not None else None
            if pinfo and pinfo.get("status") == "online":
                self.lbl_incog_select.setText(f"Incognito · {pinfo.get('username') or pid}")
                self.btn_incog_start.setEnabled(True)
                return
            self._incognito_selected_peer = None
        self.lbl_incog_select.setText("Incognito · Select 1 online peer")
        self.btn_incog_start.setEnabled(False)

    def _toggle_incognito_select_peer(self, peer_id: str):
        if getattr(self, "_incognito_session", None) is not None:
            return
        pinfo = self.net.get_peers().get(peer_id) if getattr(self, "net", None) is not None else None
        if not pinfo or pinfo.get("status") != "online":
            return
        if getattr(self, "_incognito_selected_peer", None) == peer_id:
            self._incognito_selected_peer = None
        else:
            self._incognito_selected_peer = peer_id
        self._sync_incognito_select_bar()
        self._refresh_peer_list(immediate=True)

    def _cancel_incognito_selection(self):
        self._incognito_select_mode = False
        self._incognito_selected_peer = None
        if hasattr(self, "incognito_select_bar"):
            self.incognito_select_bar.hide()
        if hasattr(self, "peer_search") and self.peer_search.text():
            self.peer_search.clear()
        else:
            self._refresh_peer_list(immediate=True)

    def _confirm_incognito_selection(self):
        pid = getattr(self, "_incognito_selected_peer", None)
        self._cancel_incognito_selection()
        if not pid or getattr(self, "net", None) is None:
            return
        if getattr(self, "_incognito_session", None) is not None:
            QMessageBox.information(self, "Incognito", "Only one Incognito session is allowed at a time.")
            return
        sid, err = self.net.start_incognito_invite(pid)
        if not sid:
            msg = ("Only one Incognito session is allowed at a time."
                   if err == "busy"
                   else "This peer is offline or unreachable right now.")
            QMessageBox.information(self, "Incognito", msg)
            return
        self._incognito_session = {
            "session_id": sid,
            "target_id": self._incognito_target_id(sid),
            "peer_id": pid,
            "state": "pending_out",
        }
        self._refresh_peer_list(immediate=True)

    def _end_active_incognito_clicked(self):
        sess = getattr(self, "_incognito_session", None)
        if sess is None or getattr(self, "net", None) is None:
            return
        sid = sess["session_id"]
        pid = sess["peer_id"]
        if not self.net.end_incognito_session(sid, reason="ended"):
            self._cleanup_incognito_session_ui(sid, pid, "ended")

    def _cleanup_incognito_session_ui(self, session_id: str, peer_id: str, reason: str = "ended"):
        target_id = self._incognito_target_id(session_id)
        for tid, rec in list(getattr(self, "_file_transfers", {}).items()):
            if rec.get("target_id") != target_id:
                continue
            live = self.history.find_message(target_id, tid, newest_first=True)
            direction = "send" if (live and live.get("is_me")) else "receive"
            if getattr(self, "net", None) is not None:
                self.net.cancel_transfer(tid, [peer_id] if peer_id else [], direction)
            self._file_transfers.pop(tid, None)
        if getattr(self, "net", None) is not None and hasattr(self.net, "cancel_incognito_transfers"):
            self.net.cancel_incognito_transfers(session_id)

        cur = getattr(self, "_incognito_session", None)
        if cur is not None and cur.get("session_id") == session_id:
            self._incognito_session = None

        self.unread_peers.discard(target_id)
        self.__dict__.get("_chat_drafts", {}).pop(target_id, None)
        if hasattr(self, "_clear_staged_for_target"):
            self._clear_staged_for_target(target_id)
        self.history.delete(target_id)
        self.rendered_msg_count.pop(target_id, None)
        if self.active_peer_id == target_id:
            self._deactivate_chat()
        if getattr(self, "_incognito_select_mode", False):
            self._sync_incognito_select_bar()
        self._refresh_peer_list(immediate=True)

    def _handle_incognito_event(self, event: dict):
        if not isinstance(event, dict):
            return
        kind = event.get("event")
        sid = event.get("session_id") or ""
        pid = event.get("peer_id") or ""
        if not sid or not pid:
            return

        if kind == "invite":
            if self.__dict__.get("_incognito_invite_dialog_open"):
                self.net.reject_incognito_invite(sid, reason="busy")
                return
            self._incognito_invite_dialog_open = True
            try:
                notif_helper.show_toast(
                    title="Incognito invitation",
                    message="You received an incognito chat invitation.",
                    enabled=configreader.notification_enabled,
                )
                peer_name = self._peer_name(pid)
                choice = ChoiceDialog(
                    self.window(),
                    "Incognito chat invitation",
                    f"{peer_name} invited you to an Incognito chat.\n\n"
                    "Messages are kept only in memory (never saved to history) and are erased on both sides "
                    "when either peer goes offline or ends the session. Received files stay saved on disk.",
                    [("Accept", "accept", False), ("Decline", "decline", False)],
                ).exec()
                if choice == "accept":
                    self.net.accept_incognito_invite(sid)
                else:
                    self.net.reject_incognito_invite(sid, reason="declined")
            finally:
                self._incognito_invite_dialog_open = False
            return

        if kind == "started":
            target_id = self._incognito_target_id(sid)
            self._incognito_session = {
                "session_id": sid,
                "target_id": target_id,
                "peer_id": pid,
                "state": "active",
            }
            self._append_message(
                target_id, "System", "text",
                "Incognito session started. Messages are not saved to history and will be deleted "
                "when either peer goes offline or ends the session.",
                is_me=False, track_status=False,
            )
            self._refresh_peer_list(immediate=True)
            self._open_chat_with(target_id)
            return

        if kind == "rejected":
            cur = getattr(self, "_incognito_session", None)
            if cur is not None and cur.get("session_id") == sid:
                self._incognito_session = None
            self._refresh_peer_list(immediate=True)
            if getattr(self, "_incognito_select_mode", False):
                self._sync_incognito_select_bar()
            reason = event.get("reason") or "declined"
            peer_name = self._peer_name(pid)
            text = {
                "busy": f"{peer_name} is already in another Incognito session.",
                "timeout": f"{peer_name} did not respond to the Incognito invitation in time.",
                "unreachable": f"Could not reach {peer_name} to start the Incognito session.",
            }.get(reason, f"{peer_name} declined the Incognito invitation.")
            QMessageBox.information(self, "Incognito", text)
            return

        if kind == "message":
            cur = getattr(self, "_incognito_session", None)
            if not cur or cur.get("state") != "active" or cur.get("session_id") != sid or cur.get("peer_id") != pid:
                return
            target_id = cur["target_id"]
            sender_name = self._peer_name(pid)
            self._append_message(
                target_id, sender_name, "text", event.get("text", ""),
                is_me=False, force_sender_id=pid, msg_id=event.get("msg_id") or None,
                reply_to=self._localize_reply_to(event.get("reply_to")),
            )
            self._notify_new_message(target_id, "Incognito chat", "New incognito message")
            return

        if kind == "ended":
            self._cleanup_incognito_session_ui(sid, pid, event.get("reason") or "ended")
