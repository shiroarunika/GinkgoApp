import gc
import sys

from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPropertyAnimation,
    QTimer, Qt,
)
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QGraphicsOpacityEffect, QWidget

from utils import unc_paths as unc_paths
from data import userdata
from data.fixed_groups import (
    EXPIRY_CHECK_INTERVAL,
    load_fixed_groups,
)
from networking import LANMessenger
from appearance import theme
from config import reader as configreader

from ui.chat import HistoryManager, ProfileManager
from ui.chat.group_store import GroupStore
from ui.chat.signals import ChatSignals
from ui.chat.mixins.cleanup import CleanupMixin
from ui.chat.mixins.polls import PollMixin
from ui.chat.mixins.reactions import ReactionMixin
from ui.chat.mixins.search import SearchMixin
from ui.chat.mixins import (
    BuildUIMixin,
    SidebarMixin,
    NetEventsMixin,
    ReplyMixin,
    FileTransferMixin,
    ComposerMixin,
    AttachmentMixin,
    VoiceNoteMixin,
    CallMixin,
    ChatViewMixin,
    ScrollingMixin,
    TypingMixin,
    IncognitoMixin,
)


def _log_warning(context: str, exc: Exception):
    userdata.log(f"[LAN_CHAT] {context} | {type(exc).__name__}: {exc}", "WARN")


class LanChatUI(BuildUIMixin, SidebarMixin, NetEventsMixin, ReplyMixin, FileTransferMixin, ComposerMixin, AttachmentMixin, VoiceNoteMixin, CallMixin, ChatViewMixin, ScrollingMixin, TypingMixin, CleanupMixin, PollMixin, ReactionMixin, SearchMixin, IncognitoMixin, QWidget):

    BUBBLE_START_INDEX = 2

    def __init__(self, username: str, parent=None, *, on_stage=None, defer_network: bool = False):
        super().__init__(parent)
        report = on_stage if callable(on_stage) else (lambda *_a: None)
        self.username = username
        self.setStyleSheet(theme.stylesheet_for("main_window"))

        report("data")
        self.peer_rows = {}
        fixed_groups = load_fixed_groups()
        self.history = HistoryManager(on_error=lambda msg: self.signals.data_warning.emit(msg))
        self.history.purge_groups(keep_ids=set(fixed_groups.keys()))
        self.active_peer_id = None
        self._shutdown_done = False
        self._network_started = False
        self._ui_anim = None
        self._ui_anim_targets = []
        self._ui_anim_faded = []
        self._ui_anim_pending = False
        self._header_anim = None
        self._header_anim_rest = None
        self.net = None
        self._group_store = GroupStore(fixed_groups)
        self._groups_lock = self._group_store.lock
        self.active_groups = self._group_store.groups
        self._slow_mode_last = {}
        self.active_broadcasts = {}
        self._incognito_select_mode = False
        self._incognito_selected_peer = None
        self._incognito_session = None
        self.unread_peers = set()
        self.last_notified = {}
        self.chat_images = []
        self.status_labels = {}
        self.profile = ProfileManager(
            my_id_getter=lambda: self.net.my_id,
            username_getter=lambda: self.username,
            on_username_changed=self._apply_new_username,
            on_picture_changed=self._on_profile_picture_changed,
            on_missing_photo=lambda pid: self.net.retry_missing_pp_once(pid) if getattr(self, "net", None) is not None and hasattr(self.net, "retry_missing_pp_once") else False,
            peer_name_getter=self._safe_peer_name,
        )
        self.bubble_by_msg_id = {}
        self._file_transfers = {}
        self._recv_file_paths = {}

        self.reply_target = None
        self._chat_drafts = {}

        self.BATCH_SIZE = 20
        self.rendered_msg_count = {}
        self.is_loading_older = False

        self._typing_in = {}
        self._typing_bubble = None
        self._typing_target = None
        self._typing_last_sent = 0.0
        self.signals = ChatSignals()
        self._connect_signals()

        report("ui")
        self._build_ui()
        unc_paths.refresh_async()
        self.text_input.textChanged.connect(self._on_input_text_changed)
        self.text_input.user_typed.connect(self._close_emoji_panel_on_typing)
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self._close_active_chat)
        self._find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self._find_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._find_shortcut.activated.connect(self._open_chat_search)
        self._init_resize_timer()
        self._init_checking_timer()
        self._init_cleanup()
        self.apply_strict_ram_mode(configreader.get_strict_ram_usage(), quiet=True)
        self.setAcceptDrops(True)

        if not defer_network:
            report("network")
            self.start_network()

    def _safe_peer_name(self, peer_id: str) -> str:
        net = getattr(self, "net", None)
        if net is None:
            return ""
        return net.get_peers().get(peer_id, {}).get("username", "")

    def wipe_sensitive_ram(self) -> int:
        self._ram_wiped_while_hidden = True
        try:
            if hasattr(self, "_close_chat_search"):
                self._close_chat_search(focus_input=False)
            if hasattr(self, "_clear_bubbles"):
                self._clear_bubbles()
        except Exception as exc:
            _log_warning("wipe_sensitive_ram | Failed to clear chat widgets", exc)
        history = getattr(self, "history", None)
        wiped = 0
        if history is not None and hasattr(history, "wipe_ram_cache"):
            try:
                wiped = int(history.wipe_ram_cache(include_active=True))
            except Exception as exc:
                _log_warning("wipe_sensitive_ram | Failed to wipe chat RAM cache", exc)
        try:
            from core import vault_media as vault_media
            vault_media.wipe_ram_caches()
        except Exception as exc:
            _log_warning("wipe_sensitive_ram | Failed to wipe vault media caches", exc)
        try:
            from ui.chat import thumbnails as thumbnails
            thumbnails.clear_ram_cache()
        except Exception as exc:
            _log_warning("wipe_sensitive_ram | Failed to clear thumbnail RAM cache", exc)
        profile = getattr(self, "profile", None)
        if profile is not None and hasattr(profile, "clear_cache"):
            try:
                profile.clear_cache()
            except Exception as exc:
                _log_warning("wipe_sensitive_ram | Failed to clear profile pixmap cache", exc)
        try:
            from core import security_events
            security_events.emit("RAM", "wipe_sensitive_ram", f"Wiped {wiped} peer history cache(s) + RAM media caches")
        except Exception:
            pass
        gc.collect()
        return wiped

    def apply_strict_ram_mode(self, enabled: bool, *, quiet: bool = False) -> None:
        strict = bool(enabled)
        try:
            from ui.chat import thumbnails as thumbnails
            thumbnails.set_memory_limit(24 if strict else 300)
        except Exception as exc:
            _log_warning("apply_strict_ram_mode | Thumbnail limit update failed", exc)
        profile = getattr(self, "profile", None)
        if profile is not None:
            profile.MAX_CACHE_ITEMS = 32 if strict else 256
            cache = getattr(profile, "_cache", None)
            if cache is not None:
                while len(cache) > profile.MAX_CACHE_ITEMS:
                    cache.popitem(last=False)
        history = getattr(self, "history", None)
        if history is not None:
            store = getattr(history, "_store", None)
            if store is not None:
                store._max_ram_bytes = (8 * 1024 * 1024) if strict else (32 * 1024 * 1024)
                store._ttl_seconds = 60 if strict else 300
            if strict and hasattr(history, "evict_idle"):
                try:
                    history.evict_idle(ttl_seconds=0, max_ram_bytes=8 * 1024 * 1024)
                except Exception:
                    pass
        if not quiet:
            from core import security_events
            security_events.emit("RAM", "strict_ram_mode", "Enabled (24 thumbs / 8 MiB history)" if strict else "Disabled (default cache)")
        gc.collect()

    def rebind_network_adapter(self) -> None:
        net = getattr(self, "net", None)
        if net is not None and hasattr(net, "rebind_adapter"):
            try:
                net.rebind_adapter()
            except Exception as exc:
                _log_warning("rebind_network_adapter | Adapter rebind failed", exc)

    def restore_after_ram_wipe(self) -> None:
        if not getattr(self, "_ram_wiped_while_hidden", False):
            return
        self._ram_wiped_while_hidden = False
        target_id = getattr(self, "active_peer_id", None)
        if not target_id:
            return
        try:
            if hasattr(self, "_load_history"):
                self._load_history(target_id)
            if hasattr(self, "_render_chat_history"):
                self._render_chat_history(target_id, keep_loaded=True)
        except Exception as exc:
            _log_warning("restore_after_ram_wipe | Failed to reload active chat", exc)

    def start_network(self):
        if self._network_started:
            return
        self._network_started = True

        self.net = LANMessenger(
            username=self.username,
            on_peer_found=self._on_peer_found_threadsafe,
            on_peer_left=self._on_peer_left_threadsafe,
            on_message=self._on_message_threadsafe,
            on_file_received=self._on_file_received_threadsafe,
        )
        self.net.on_group_invite = self._on_group_invite_threadsafe
        self.net.on_call_event = self.signals.call_event.emit
        self.net.on_incognito_event = self.signals.incognito_event.emit
        self.net.on_group_message = self._on_group_message_threadsafe
        self.net.on_group_file = self._on_group_file_threadsafe
        self.net.on_group_leave = self._on_group_leave_threadsafe
        self.net.on_group_kick = self._on_group_kick_threadsafe
        self.net.on_group_poll = self.signals.group_poll_received.emit
        self.net.on_reaction = self.signals.reaction_received.emit
        self.net.on_group_invite_request = self._on_group_invite_request_threadsafe
        self.net.on_group_presence = self._on_group_presence_threadsafe
        self.net.on_group_members = self._on_group_members_threadsafe
        self.net.on_network_lost = self._on_network_lost_threadsafe
        self.net.on_pp_received = self._on_pp_received_threadsafe
        self.net.on_typing = lambda peer_id, active: self.signals.typing_changed.emit(peer_id, active)
        self.net.on_message_status = self._on_message_status_threadsafe
        if hasattr(self.net, "on_peer_status_changed"):
            self.net.on_peer_status_changed = self._on_peer_status_changed_threadsafe
        if hasattr(self.net, "on_file_offer"):
            self.net.on_file_offer = self._on_file_offer_threadsafe
        self.net.on_file_progress = self._on_file_progress_threadsafe
        self.net.on_file_request = self._on_file_request_threadsafe
        self.net.on_security_event = self._on_security_event_threadsafe
        self.net.group_lookup = self._group_store.lookup
        self.net.group_snapshot = self._group_store.snapshot
        self.net.file_history_lookup = self._lookup_transfer_history_status

        self._purge_idle_peers_at_start()
        self._group_store.init_absent_for_self(self.net.my_id)
        self._purge_expired_fixed_groups()
        self._fixed_expiry_timer = QTimer(self)
        self._fixed_expiry_timer.setInterval(EXPIRY_CHECK_INTERVAL * 1000)
        self._fixed_expiry_timer.timeout.connect(self._purge_expired_fixed_groups)
        self._fixed_expiry_timer.start()
        self._refresh_peer_list()
        self._data_warning_shown = False
        self.profile.ensure_my_default_avatar()
        startup_errors = self.net.start()
        if startup_errors:
            error_text = "\n".join(startup_errors)
            self.signals.startup_warning.emit(error_text)

        self._load_my_profile_ui()
        self._refresh_peer_list()
        self._start_cleanup_timers()

    def _save_fixed_groups(self):
        self._group_store.save_fixed()

    def _purge_expired_fixed_groups(self):
        expired = self._group_store.expired_ids(self.net.my_id)
        if not expired:
            return
        for gid in expired:
            self._group_store.pop(gid)
            self.unread_peers.discard(gid)
            self._chat_drafts.pop(gid, None)
            self._slow_mode_last.pop(gid, None)
            self._clear_staged_for_target(gid)
            self.history.delete(gid)
            if self.active_peer_id == gid:
                self._deactivate_chat()
        self._save_fixed_groups()
        self._refresh_peer_list()

    def _purge_group_history(self):
        for gid in self._group_store.temporary_ids():
            self.history.delete(gid)

    def on_peer_security_changed(self, peer_id: str):
        self._refresh_peer_list(immediate=True)
        self._update_private_header_status(peer_id)

    def _ui_fade_widgets(self):
        handle = (
            self.splitter.handle(1)
            if getattr(self, "splitter", None) is not None and self.splitter.count() > 1
            else None
        )
        return (
            getattr(self, "sidebar", None),
            handle,
            getattr(self, "input_bar", None),
            getattr(self, "chat_header", None),
        )

    def _visible_bubbles(self) -> list:
        layout = getattr(self, "chat_layout", None)
        scroll = getattr(self, "chat_scroll", None)
        if layout is None or scroll is None:
            return []
        vp = scroll.viewport()
        top_y = scroll.verticalScrollBar().value()
        bot_y = top_y + max(vp.height(), 1)
        out = []
        for i in range(self.BUBBLE_START_INDEX, layout.count()):
            item = layout.itemAt(i)
            w = item.widget() if item is not None else None
            if w is None or not w.isVisible():
                continue
            msg = getattr(w, "msg", None)
            if not isinstance(msg, dict):
                continue
            y0 = w.y()
            y1 = y0 + w.height()
            if y1 < top_y or y0 > bot_y:
                continue
            out.append((w, bool(msg.get("is_me", False))))
        return out

    def _visible_date_chips(self) -> list:
        layout = getattr(self, "chat_layout", None)
        scroll = getattr(self, "chat_scroll", None)
        if layout is None or scroll is None:
            return []
        vp = scroll.viewport()
        top_y = scroll.verticalScrollBar().value()
        bot_y = top_y + max(vp.height(), 1)
        out = []
        for i in range(self.BUBBLE_START_INDEX, layout.count()):
            item = layout.itemAt(i)
            w = item.widget() if item is not None else None
            if w is None or not w.isVisible() or w.objectName() != "dateChip":
                continue
            y0 = w.y()
            y1 = y0 + w.height()
            if y1 < top_y or y0 > bot_y:
                continue
            out.append(w)
        return out

    def _clear_widget_fade(self, w: QWidget):
        if w is None:
            return
        try:
            if hasattr(w, "restore_shadow"):
                w.restore_shadow()
            elif w.graphicsEffect() is not None:
                w.setGraphicsEffect(None)
        except RuntimeError as exc:
            _log_warning("_clear_widget_fade | Failed to clear widget fade", exc)

    def _stop_ui_animation(self):
        self._ui_anim_pending = False
        anim, self._ui_anim = self._ui_anim, None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError as exc:
                _log_warning("_stop_ui_animation | Failed to stop animation", exc)
        targets, self._ui_anim_targets = self._ui_anim_targets, []
        for widget, pos in targets:
            try:
                widget.move(pos)
            except RuntimeError as exc:
                _log_warning("_stop_ui_animation | Failed to restore widget position", exc)
        faded, self._ui_anim_faded = self._ui_anim_faded, []
        for w in (*faded, *self._ui_fade_widgets()):
            self._clear_widget_fade(w)

    def _stop_header_animation(self):
        anim, self._header_anim = self._header_anim, None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError as exc:
                _log_warning("_stop_header_animation | Failed to stop animation", exc)
        rest, self._header_anim_rest = self._header_anim_rest, None
        header = getattr(self, "chat_header", None)
        if header is not None:
            if rest is not None:
                try:
                    header.move(rest)
                except RuntimeError as exc:
                    _log_warning("_stop_header_animation | Failed to restore header position", exc)
            try:
                if header.graphicsEffect() is not None:
                    header.setGraphicsEffect(None)
            except RuntimeError as exc:
                _log_warning("_stop_header_animation | Failed to clear header effect", exc)

    def _animate_chat_header(self, mode: str, on_finished=None):
        self._stop_header_animation()
        header = getattr(self, "chat_header", None)
        if header is None or not self.isVisible() or configreader.remove_animations:
            if callable(on_finished):
                on_finished()
            return
        parent = header.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().activate()
        rest_pos = header.pos()
        up_pos = QPoint(rest_pos.x(), rest_pos.y() - 24)
        self._header_anim_rest = rest_pos

        group = QParallelAnimationGroup(self)
        eff = QGraphicsOpacityEffect(header)
        if mode == "close":
            eff.setOpacity(1.0)
            header.setGraphicsEffect(eff)
            pos_start, pos_end = rest_pos, up_pos
            op_start, op_end = 1.0, 0.0
        else:
            eff.setOpacity(0.0)
            header.setGraphicsEffect(eff)
            header.move(up_pos)
            pos_start, pos_end = up_pos, rest_pos
            op_start, op_end = 0.0, 1.0

        pos_anim = QPropertyAnimation(header, b"pos", group)
        pos_anim.setDuration(100)
        pos_anim.setStartValue(pos_start)
        pos_anim.setEndValue(pos_end)
        pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(pos_anim)

        fade_anim = QPropertyAnimation(eff, b"opacity", group)
        fade_anim.setDuration(100)
        fade_anim.setStartValue(op_start)
        fade_anim.setEndValue(op_end)
        fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(fade_anim)

        self._header_anim = group

        def _cleanup():
            if self._header_anim is not group:
                return
            self._header_anim = None
            saved, self._header_anim_rest = self._header_anim_rest, None
            if saved is not None:
                try:
                    header.move(saved)
                except RuntimeError as exc:
                    _log_warning("_animate_chat_header | Failed to restore header position", exc)
            try:
                header.setGraphicsEffect(None)
            except RuntimeError as exc:
                _log_warning("_animate_chat_header | Failed to clear header effect", exc)
            group.deleteLater()
            if callable(on_finished):
                on_finished()

        group.finished.connect(_cleanup)
        group.start()

    def _play_open_animation(self):
        if not self._ui_anim_pending or self._shutdown_done or not self.isVisible() or configreader.remove_animations:
            self._stop_ui_animation()
            return
        self._ui_anim_pending = False
        if self.layout() is not None:
            self.layout().activate()
        if getattr(self, "chat_area", None) is not None and self.chat_area.layout() is not None:
            self.chat_area.layout().activate()

        group = QParallelAnimationGroup(self)
        targets = []
        faded = []
        sidebar, splitter_handle, input_bar, header = self._ui_fade_widgets()
        specs = [
            (sidebar, QPoint(-28, 0), 200),
            (splitter_handle, QPoint(-28, 0), 200),
            (input_bar, QPoint(0, 24), 100),
        ]
        if header is not None and header.isVisible():
            specs.append((header, QPoint(0, -24), 100))
        for bubble, is_me in self._visible_bubbles():
            specs.append((bubble, QPoint(20 if is_me else -20, 0), 50))

        for widget, delta, duration in specs:
            if widget is None:
                continue
            end_pos = widget.pos()
            start_pos = end_pos + delta
            widget.move(start_pos)
            targets.append((widget, end_pos))

            anim = QPropertyAnimation(widget, b"pos", group)
            anim.setDuration(duration)
            anim.setStartValue(start_pos)
            anim.setEndValue(end_pos)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(anim)

            eff = widget.graphicsEffect()
            if not isinstance(eff, QGraphicsOpacityEffect):
                eff = QGraphicsOpacityEffect(widget)
                eff.setOpacity(0.0)
                widget.setGraphicsEffect(eff)
            faded.append(widget)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(duration)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        for chip in self._visible_date_chips():
            eff = chip.graphicsEffect()
            if not isinstance(eff, QGraphicsOpacityEffect):
                eff = QGraphicsOpacityEffect(chip)
                eff.setOpacity(0.0)
                chip.setGraphicsEffect(eff)
            faded.append(chip)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(100)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        btn_jump = getattr(self, "btn_jump_present", None)
        if btn_jump is not None and btn_jump.isVisible():
            eff = btn_jump.graphicsEffect()
            if not isinstance(eff, QGraphicsOpacityEffect):
                eff = QGraphicsOpacityEffect(btn_jump)
                eff.setOpacity(0.0)
                btn_jump.setGraphicsEffect(eff)
            faded.append(btn_jump)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(100)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        if not targets and not faded:
            group.deleteLater()
            return

        self._ui_anim = group
        self._ui_anim_targets = targets
        self._ui_anim_faded = faded

        def _cleanup():
            if self._ui_anim is not group:
                return
            self._ui_anim = None
            saved, self._ui_anim_targets = self._ui_anim_targets, []
            saved_faded, self._ui_anim_faded = self._ui_anim_faded, []
            for w, pos in saved:
                try:
                    w.move(pos)
                except RuntimeError as exc:
                    _log_warning("_play_open_animation | Failed to restore widget position", exc)
            for w in saved_faded:
                self._clear_widget_fade(w)
            group.deleteLater()

        group.finished.connect(_cleanup)
        group.start()

    def play_close_animation(self, on_finished=None):
        self._stop_ui_animation()
        self._stop_header_animation()
        if self._shutdown_done or not self.isVisible() or configreader.remove_animations:
            if callable(on_finished):
                on_finished()
            return
        if self.layout() is not None:
            self.layout().activate()
        if getattr(self, "chat_area", None) is not None and self.chat_area.layout() is not None:
            self.chat_area.layout().activate()

        group = QParallelAnimationGroup(self)
        targets = []
        faded = []
        sidebar, splitter_handle, input_bar, header = self._ui_fade_widgets()
        specs = [
            (sidebar, QPoint(-28, 0), 200),
            (splitter_handle, QPoint(-28, 0), 200),
            (input_bar, QPoint(0, 24), 100),
        ]
        if header is not None and header.isVisible():
            specs.append((header, QPoint(0, -24), 100))
        for bubble, is_me in self._visible_bubbles():
            specs.append((bubble, QPoint(20 if is_me else -20, 0), 50))

        for widget, delta, duration in specs:
            if widget is None:
                continue
            rest_pos = widget.pos()
            out_pos = rest_pos + delta
            targets.append((widget, rest_pos))

            anim = QPropertyAnimation(widget, b"pos", group)
            anim.setDuration(duration)
            anim.setStartValue(rest_pos)
            anim.setEndValue(out_pos)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(anim)

            eff = QGraphicsOpacityEffect(widget)
            eff.setOpacity(1.0)
            widget.setGraphicsEffect(eff)
            faded.append(widget)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(duration)
            fade.setStartValue(1.0)
            fade.setEndValue(0.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        for chip in self._visible_date_chips():
            eff = QGraphicsOpacityEffect(chip)
            eff.setOpacity(1.0)
            chip.setGraphicsEffect(eff)
            faded.append(chip)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(100)
            fade.setStartValue(1.0)
            fade.setEndValue(0.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        btn_jump = getattr(self, "btn_jump_present", None)
        if btn_jump is not None and btn_jump.isVisible():
            eff = QGraphicsOpacityEffect(btn_jump)
            eff.setOpacity(1.0)
            btn_jump.setGraphicsEffect(eff)
            faded.append(btn_jump)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(100)
            fade.setStartValue(1.0)
            fade.setEndValue(0.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        if not targets and not faded:
            group.deleteLater()
            if callable(on_finished):
                on_finished()
            return

        self._ui_anim = group
        self._ui_anim_targets = targets
        self._ui_anim_faded = faded

        def _cleanup():
            if self._ui_anim is not group:
                return
            self._ui_anim = None
            saved, self._ui_anim_targets = self._ui_anim_targets, []
            saved_faded, self._ui_anim_faded = self._ui_anim_faded, []
            for w, pos in saved:
                try:
                    w.move(pos)
                except RuntimeError as exc:
                    _log_warning("play_close_animation | Failed to restore widget position", exc)
            for w in saved_faded:
                self._clear_widget_fade(w)
            group.deleteLater()
            if callable(on_finished):
                on_finished()

        group.finished.connect(_cleanup)
        group.start()

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous() and not self._shutdown_done:
            self._stop_ui_animation()
            if configreader.remove_animations:
                return
            sidebar, splitter_handle, input_bar, header = self._ui_fade_widgets()
            pre_faded = []
            for w in (sidebar, splitter_handle, input_bar):
                if w is not None:
                    eff = QGraphicsOpacityEffect(w)
                    eff.setOpacity(0.0)
                    w.setGraphicsEffect(eff)
                    pre_faded.append(w)
            if header is not None and header.isVisible():
                eff = QGraphicsOpacityEffect(header)
                eff.setOpacity(0.0)
                header.setGraphicsEffect(eff)
                pre_faded.append(header)
            for bubble, _is_me in self._visible_bubbles():
                eff = QGraphicsOpacityEffect(bubble)
                eff.setOpacity(0.0)
                bubble.setGraphicsEffect(eff)
                pre_faded.append(bubble)
            for chip in self._visible_date_chips():
                eff = QGraphicsOpacityEffect(chip)
                eff.setOpacity(0.0)
                chip.setGraphicsEffect(eff)
                pre_faded.append(chip)
            btn_jump = getattr(self, "btn_jump_present", None)
            if btn_jump is not None and btn_jump.isVisible():
                eff = QGraphicsOpacityEffect(btn_jump)
                eff.setOpacity(0.0)
                btn_jump.setGraphicsEffect(eff)
                pre_faded.append(btn_jump)
            self._ui_anim_faded = pre_faded
            self._ui_anim_pending = True
            QTimer.singleShot(0, self._play_open_animation)

    def hideEvent(self, event):
        self._stop_ui_animation()
        self._stop_header_animation()
        super().hideEvent(event)

    def resizeEvent(self, event):
        if self._ui_anim is not None or self._ui_anim_pending:
            self._stop_ui_animation()
        if self._header_anim is not None:
            self._stop_header_animation()
        super().resizeEvent(event)
        if self.active_peer_id:
            self._resize_render_timer.start(150)

    def _init_resize_timer(self):
        self._resize_render_timer = QTimer(self)
        self._resize_render_timer.setSingleShot(True)
        self._resize_render_timer.timeout.connect(self._render_active_chat_after_resize)

    def _init_checking_timer(self):
        self._header_checking = False
        self._checking_timer = QTimer(self)
        self._checking_timer.setInterval(400)
        self._checking_timer.timeout.connect(self._poll_header_checking)

    def _render_active_chat_after_resize(self):
        if not self.active_peer_id:
            return
        _voice = sys.modules.get("ui.chat.voice")
        player = getattr(_voice, "_current_player", None) if _voice is not None else None
        if player is not None and getattr(player, "playing", False):
            self._resize_render_timer.start(500)
            return
        self._render_chat_history(self.active_peer_id, keep_loaded=True)

    def shutdown(self):
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        self._stop_ui_animation()
        self._stop_header_animation()
        for tname in ("_resize_render_timer", "_checking_timer", "_fixed_expiry_timer",
                      "_retention_timer", "_cache_evict_timer", "_idle_timer", "_typing_idle_timer"):
            timer = getattr(self, tname, None)
            if timer is not None:
                try:
                    timer.stop()
                except Exception as exc:
                    _log_warning(f"shutdown | Failed to stop timer {tname}", exc)
        for t in list(getattr(self, "_typing_in", {}).values()):
            try:
                t.stop()
            except Exception as exc:
                _log_warning("shutdown | Failed to stop typing timer", exc)
        if hasattr(self, "_call_stop_ringtone"):
            try:
                self._call_stop_ringtone()
            except Exception as exc:
                _log_warning("shutdown | Failed to stop ringtone", exc)
        call_window = getattr(self, "_call_window", None)
        if call_window is not None:
            try:
                call_window._finished = True
                call_window.close()
            except Exception as exc:
                _log_warning("shutdown | Failed to close call window", exc)
            self._call_window = None
        call_audio = getattr(self, "_call_audio", None)
        if call_audio is not None:
            try:
                call_audio.stop()
            except Exception as exc:
                _log_warning("shutdown | Failed to stop call audio", exc)
            self._call_audio = None
        voice_rec = getattr(self, "_voice_recorder", None)
        if voice_rec is not None:
            try:
                voice_rec.cancel()
            except Exception as exc:
                _log_warning("shutdown | Failed to cancel voice recording", exc)
        if hasattr(self, "_clear_all_staged"):
            try:
                self._clear_all_staged()
            except Exception as exc:
                _log_warning("shutdown | Failed to clear staged attachments", exc)
        try:
            self._save_fixed_groups()
        except Exception as exc:
            userdata.log_exception("[LAN_CHAT] shutdown | Failed to save fixed groups", exc)
        if getattr(self, "net", None) is not None:
            try:
                self.net.stop()
            except Exception as exc:
                userdata.log_exception("[LAN_CHAT] shutdown | Failed to stop network", exc)
        if hasattr(self, "history"):
            try:
                self._purge_group_history()
            except Exception as exc:
                userdata.log_exception("[LAN_CHAT] shutdown | Failed to purge group history", exc)
            try:
                self.history.stop()
            except Exception as exc:
                userdata.log_exception("[LAN_CHAT] shutdown | Failed to stop history writer", exc)

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
