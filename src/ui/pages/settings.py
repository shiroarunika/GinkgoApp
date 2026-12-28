from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPropertyAnimation,
    QRectF, QSequentialAnimationGroup, QSize, Qt, QTimer,
)
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from data.handled_log import log_handled as _log_handled

from appearance import qfont, theme
from config import reader as configreader
from ui.pages.settings_tabs import (
    AddonTabMixin, AppearanceTabMixin, GeneralTabMixin, NetworkTabMixin,
    NotificationAudioTabMixin, PrivacySecurityTabMixin,
)
from ui.pages.settings_widgets import (
    SOUND_ROLE_CUSTOM, _begin_section, _centered_page_box, _centered_scroll_page,
    _divider, _hint_label, _section_title, _switch_divider, _switch_group,
    make_scroll_pane, page_title, restart_application,
)
from utils import icons as icons

__all__ = [
    "SOUND_ROLE_CUSTOM",
    "SettingUI",
    "_begin_section",
    "_centered_page_box",
    "_centered_scroll_page",
    "_divider",
    "_hint_label",
    "_section_title",
    "_switch_group",
    "restart_application",
]


class _NavButton(QPushButton):

    def __init__(self, label: str, pm_normal, pm_active, parent=None):
        super().__init__(parent)
        self._label = label
        self._pm_normal = pm_normal
        self._pm_active = pm_active
        self._hovered = False
        self._pressed = False
        self.setCheckable(True)
        self.setFixedHeight(40)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(qfont("SemiBold", 10))
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paint_content(self, p: QPainter, active: bool):
        pm = self._pm_active if active else self._pm_normal
        fg = QColor(theme.dialog_button.primary_text if active else theme.text.primary)
        h = self.height()
        x = 16
        if pm is not None and not pm.isNull():
            iw = round(pm.width() / (pm.devicePixelRatio() or 1.0))
            ih = round(pm.height() / (pm.devicePixelRatio() or 1.0))
            p.drawPixmap(x, (h - ih) // 2, pm)
            x += iw + 10
        p.setFont(self.font())
        p.setPen(fg)
        p.drawText(QRectF(x, 0, max(0, self.width() - x - 12), h),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self._label)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        if not self.isChecked() and (self._pressed or self._hovered):
            bg = QColor(theme.popup.item_press if self._pressed else theme.popup.item_hover)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(self.rect()), 20, 20)
        self.paint_content(p, active=False)


class _MaskedNavPill(QWidget):

    def __init__(self, buttons: list, parent=None):
        super().__init__(parent)
        self._buttons = buttons
        self.setObjectName("settingsNavPill")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 20, 20)
        p.setClipPath(clip)
        p.fillRect(self.rect(), QColor(theme.dialog_button.primary_background))
        pill_geo = self.geometry()
        for btn in self._buttons:
            if not btn.isVisible() or not btn.geometry().intersects(pill_geo):
                continue
            p.save()
            p.translate(btn.x() - self.x(), btn.y() - self.y())
            btn.paint_content(p, active=True)
            p.restore()


class SettingUI(
    GeneralTabMixin,
    AppearanceTabMixin,
    PrivacySecurityTabMixin,
    NotificationAudioTabMixin,
    NetworkTabMixin,
    AddonTabMixin,
    QWidget,
):
    TAB_GENERAL = 0
    TAB_APPEARANCE = 1
    TAB_PRIVACY = 2
    TAB_NOTIFICATION = 3
    TAB_AUDIO = 4
    TAB_NETWORK = 5
    TAB_SECURITY = 6
    TAB_DATA = 7
    TAB_ADDON = 8
    _SWITCH_TABS = (
        TAB_GENERAL, TAB_APPEARANCE, TAB_PRIVACY, TAB_NOTIFICATION, TAB_NETWORK, TAB_SECURITY, TAB_ADDON,
    )

    def __init__(self, get_net=None, get_avatar=None, on_peer_changed=None,
                 on_before_export=None, on_retention_changed=None, parent=None):
        super().__init__(parent)
        self._get_net = get_net
        self._get_avatar = get_avatar
        self._on_peer_changed = on_peer_changed
        self._on_before_export = on_before_export
        self._on_retention_changed = on_retention_changed
        self._selected_net = None
        self._nav_buttons = []
        self._nav_icons = []
        self._built_tabs = set()
        self._tab_builders = []
        self._net_jobs = set()
        self._closing = False
        self._net_cache = []
        self._net_cached_at = 0.0
        self._net_scanning = False
        self._active_tab_anim = None
        self._anim_target = None
        self._open_anim = None
        self._open_anim_targets = []
        self._open_anim_pending = False
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._build_ui()

    def _net(self):
        return self._get_net() if callable(self._get_net) else None

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        top_wrap = QWidget()
        self._top_wrap = top_wrap
        top_wrap.setStyleSheet("background: transparent;")
        top_lay = QHBoxLayout(top_wrap)
        top_lay.setContentsMargins(16, 12, 20, 12)
        top_lay.setSpacing(10)

        self.btn_back = QPushButton()
        _back = icons.icon("exit_setting", 22, tint=theme.text.primary)
        if _back is not None:
            self.btn_back.setIcon(_back)
            self.btn_back.setIconSize(QSize(22, 22))
        else:
            self.btn_back.setText("←")
        self.btn_back.setFixedSize(34, 34)
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {theme.text.primary}; font-size: 16pt; font-weight: bold;
                border-radius: 17px;
            }}
            QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}
        """)
        top_lay.addWidget(self.btn_back)

        header = QLabel("Settings")
        header.setFont(qfont("Bold", 14))
        top_lay.addWidget(header)
        top_lay.addStretch(1)
        outer.addWidget(top_wrap)
        self._top_divider = _switch_divider()
        outer.addWidget(self._top_divider)

        split = QHBoxLayout()
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(0)

        sidebar = QWidget()
        self._sidebar = sidebar
        sidebar.setFixedWidth(266)
        sidebar.setObjectName("settingsSidebar")
        sidebar.setStyleSheet("QWidget#settingsSidebar { background: transparent; }")
        self._nav_pill = _MaskedNavPill(self._nav_buttons, sidebar)
        self._nav_pill_anim = QPropertyAnimation(self._nav_pill, b"geometry", self)
        self._nav_pill_anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        side_lay = QVBoxLayout(sidebar)
        side_lay.setContentsMargins(12, 16, 12, 16)
        side_lay.setSpacing(4)

        self.detail_stack = QStackedWidget()

        categories = [
            ("General", "general", self._build_general_page),
            ("Appearance", "theme", self._build_appearance_page),
            ("Privacy", "privacy", self._build_privacy_page_lazy),
            ("Notification", "notification", self._build_notification_page),
            ("Audio", "audio", self._build_audio_page),
            ("Network", "network", self._build_network_page),
            ("Security", "security", self._build_security_page),
            ("Data management", "Data", self._build_data_page_lazy),
            ("Add-on", "addon", self._build_addon_page),
        ]
        self._tab_builders = [builder for _label, _icon_name, builder in categories]
        for idx, (label, icon_name, _builder) in enumerate(categories):
            pm_normal = icons.pixmap(icon_name, 18, tint=theme.text.primary)
            pm_active = icons.pixmap(icon_name, 18, tint=theme.dialog_button.primary_text)
            btn = _NavButton(label, pm_normal, pm_active, sidebar)
            btn.clicked.connect(lambda _checked=False, i=idx: self._select_category(i))
            side_lay.addWidget(btn)
            self._nav_buttons.append(btn)
            self.detail_stack.addWidget(QWidget())

        side_lay.addStretch(1)
        self._nav_pill.raise_()
        split.addWidget(sidebar)

        v_div = QFrame()
        self._v_div = v_div
        v_div.setFrameShape(QFrame.Shape.NoFrame)
        v_div.setFixedWidth(1)
        v_div.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
        split.addWidget(v_div)
        split.addWidget(self.detail_stack, stretch=1)

        outer.addLayout(split, stretch=1)
        self._select_category(0)

    def _build_data_page_lazy(self) -> QWidget:
        from ui.pages.data import DataUI
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Data management"))
        self.data_panel = DataUI(
            on_before_export=self._on_before_export,
            on_retention_changed=self._on_retention_changed,
            embedded=True,
        )
        root.addWidget(self.data_panel)
        root.addStretch(1)
        return scroll

    def _ensure_tab_built(self, index: int):
        if index in self._built_tabs or not (0 <= index < len(self._tab_builders)):
            return
        real_widget = self._tab_builders[index]()
        old = self.detail_stack.widget(index)
        self.detail_stack.insertWidget(index, real_widget)
        if old is not None:
            self.detail_stack.removeWidget(old)
            old.deleteLater()
        self._built_tabs.add(index)

    def _stop_tab_transition(self):
        anim, self._active_tab_anim = self._active_tab_anim, None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError:
                _log_handled("[SETTINGS] _stop_tab_transition | Could not stop tab animation")
        target, self._anim_target = self._anim_target, None
        if target is not None:
            try:
                target.move(0, 0)
                target.setGraphicsEffect(None)
            except RuntimeError:
                _log_handled("[SETTINGS] _stop_tab_transition | Could not reset tab")

    def _animate_tab_transition(self, widget: QWidget):
        if configreader.remove_animations:
            return
        stack_size = self.detail_stack.size()
        h = max(stack_size.height(), 240)
        offset = max(16, int(round(h * 0.05)))
        start_pos = QPoint(0, offset)
        end_pos = QPoint(0, 0)

        if stack_size.width() > 0 and stack_size.height() > 0:
            widget.resize(stack_size)
        widget.move(start_pos)

        effect = QGraphicsOpacityEffect(widget)
        effect.setOpacity(0.0)
        widget.setGraphicsEffect(effect)

        group = QParallelAnimationGroup(self)

        pos_anim = QPropertyAnimation(widget, b"pos", group)
        pos_anim.setDuration(240)
        pos_anim.setStartValue(start_pos)
        pos_anim.setEndValue(end_pos)
        pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        fade_seq = QSequentialAnimationGroup(group)
        fade_seq.addPause(30)
        fade_anim = QPropertyAnimation(effect, b"opacity", fade_seq)
        fade_anim.setDuration(260)
        fade_anim.setStartValue(0.0)
        fade_anim.setEndValue(1.0)
        fade_anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        fade_seq.addAnimation(fade_anim)

        group.addAnimation(pos_anim)
        group.addAnimation(fade_seq)

        self._active_tab_anim = group
        self._anim_target = widget

        def _cleanup():
            if self._active_tab_anim is not group:
                return
            self._active_tab_anim = None
            target = self._anim_target
            self._anim_target = None
            if target is not None:
                try:
                    target.move(0, 0)
                    target.setGraphicsEffect(None)
                except RuntimeError:
                    _log_handled("[SETTINGS] _animate_tab_transition | Could not reset tab")
            group.deleteLater()

        group.finished.connect(_cleanup)
        group.start()

    _PAGE_FADE_MS = 90
    _NAV_PILL_SPEED_PX_PER_SEC = 1200.0

    def _sync_nav_pill(self, index: int, animate: bool = True):
        if not (0 <= index < len(self._nav_buttons)):
            return
        if self._sidebar.layout() is not None:
            self._sidebar.layout().activate()
        target = self._nav_buttons[index].geometry()
        if target.width() <= 0 or target.height() <= 0:
            return
        self._nav_pill.raise_()
        if (
            not animate
            or configreader.remove_animations
            or not self.isVisible()
            or not self._nav_pill.isVisible()
            or self._nav_pill.width() <= 0
        ):
            self._nav_pill_anim.stop()
            self._nav_pill.setGeometry(target)
            self._nav_pill.show()
            return
        cur = self._nav_pill.geometry()
        dist = abs(target.y() - cur.y())
        if dist < 1:
            self._nav_pill_anim.stop()
            self._nav_pill.setGeometry(target)
            return
        duration_ms = max(40, int(round(dist * 1000.0 / self._NAV_PILL_SPEED_PX_PER_SEC)))
        self._nav_pill_anim.stop()
        self._nav_pill_anim.setDuration(duration_ms)
        self._nav_pill_anim.setStartValue(cur)
        self._nav_pill_anim.setEndValue(target)
        self._nav_pill_anim.start()

    def _page_slide_specs(self):
        return (
            (self._sidebar, 28, 200, 0),
            (self._v_div, 28, 200, 0),
            (self._top_wrap, 20, 100, 60),
            (self._top_divider, 20, 100, 60),
            (self.detail_stack, 20, 100, 60),
        )

    def _stop_open_animation(self):
        self._open_anim_pending = False
        anim, self._open_anim = self._open_anim, None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError:
                _log_handled("[SETTINGS] _stop_open_animation | Could not stop opening animation")
        targets, self._open_anim_targets = self._open_anim_targets, []
        for widget, end_pos in targets:
            try:
                widget.move(end_pos)
            except RuntimeError:
                _log_handled("[SETTINGS] _stop_open_animation | Could not restore widget position")
        try:
            if self.graphicsEffect() is not None:
                self.setGraphicsEffect(None)
        except RuntimeError:
            _log_handled("[SETTINGS] _stop_open_animation | Could not clear page effect")

    def _play_open_animation(self):
        if not self._open_anim_pending or self._closing or not self.isVisible() or configreader.remove_animations:
            self._stop_open_animation()
            return
        self._open_anim_pending = False
        if self.layout() is not None:
            self.layout().activate()
        self._sync_nav_pill(self.detail_stack.currentIndex(), animate=False)

        effect = self.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(self)
            effect.setOpacity(0.0)
            self.setGraphicsEffect(effect)

        group = QParallelAnimationGroup(self)

        fade_anim = QPropertyAnimation(effect, b"opacity", group)
        fade_anim.setDuration(self._PAGE_FADE_MS)
        fade_anim.setStartValue(0.0)
        fade_anim.setEndValue(1.0)
        fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(fade_anim)

        targets = []
        for widget, dx, duration, _close_delay in self._page_slide_specs():
            if widget is None:
                continue
            end_pos = widget.pos()
            start_pos = QPoint(end_pos.x() - dx, end_pos.y())
            widget.move(start_pos)
            targets.append((widget, end_pos))

            anim = QPropertyAnimation(widget, b"pos", group)
            anim.setDuration(duration)
            anim.setStartValue(start_pos)
            anim.setEndValue(end_pos)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(anim)

        self._open_anim = group
        self._open_anim_targets = targets

        def _cleanup():
            if self._open_anim is not group:
                return
            self._open_anim = None
            saved, self._open_anim_targets = self._open_anim_targets, []
            for w, pos in saved:
                try:
                    w.move(pos)
                except RuntimeError:
                    _log_handled("[SETTINGS] _play_open_animation | Could not restore widget position")
            try:
                self.setGraphicsEffect(None)
            except RuntimeError:
                _log_handled("[SETTINGS] _play_open_animation | Could not clear page effect")
            group.deleteLater()

        group.finished.connect(_cleanup)
        group.start()

    def play_close_animation(self, on_finished=None):
        self._stop_open_animation()
        self._stop_tab_transition()
        if self._closing or not self.isVisible() or configreader.remove_animations:
            if callable(on_finished):
                on_finished()
            return
        if self.layout() is not None:
            self.layout().activate()

        effect = QGraphicsOpacityEffect(self)
        effect.setOpacity(1.0)
        self.setGraphicsEffect(effect)

        group = QParallelAnimationGroup(self)

        fade_seq = QSequentialAnimationGroup(group)
        fade_seq.addPause(80)
        fade_anim = QPropertyAnimation(effect, b"opacity", fade_seq)
        fade_anim.setDuration(self._PAGE_FADE_MS)
        fade_anim.setStartValue(1.0)
        fade_anim.setEndValue(0.0)
        fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        fade_seq.addAnimation(fade_anim)
        group.addAnimation(fade_seq)

        targets = []
        for widget, dx, duration, delay in self._page_slide_specs():
            if widget is None:
                continue
            rest_pos = widget.pos()
            out_pos = QPoint(rest_pos.x() - dx, rest_pos.y())
            targets.append((widget, rest_pos))

            anim = QPropertyAnimation(widget, b"pos", group)
            anim.setDuration(duration)
            anim.setStartValue(rest_pos)
            anim.setEndValue(out_pos)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            if delay > 0:
                seq = QSequentialAnimationGroup(group)
                seq.addPause(delay)
                seq.addAnimation(anim)
                group.addAnimation(seq)
            else:
                group.addAnimation(anim)

        self._open_anim = group
        self._open_anim_targets = targets

        def _cleanup():
            if self._open_anim is not group:
                return
            self._open_anim = None
            saved, self._open_anim_targets = self._open_anim_targets, []
            for w, pos in saved:
                try:
                    w.move(pos)
                except RuntimeError:
                    _log_handled("[SETTINGS] play_close_animation | Could not restore widget position")
            try:
                self.setGraphicsEffect(None)
            except RuntimeError:
                _log_handled("[SETTINGS] play_close_animation | Could not clear page effect")
            group.deleteLater()
            if callable(on_finished):
                on_finished()

        group.finished.connect(_cleanup)
        group.start()

    def _select_category(self, index: int):
        prev_index = self.detail_stack.currentIndex()
        self._stop_open_animation()
        self._stop_tab_transition()
        self._ensure_tab_built(index)
        self.detail_stack.setCurrentIndex(index)
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == index)
        if index == self.TAB_APPEARANCE and hasattr(self, "_appearance_stack"):
            self._appearance_stack.setCurrentIndex(0)
        if index == self.TAB_NETWORK and hasattr(self, "_net_stack"):
            self._net_stack.setCurrentIndex(0)
        self._refresh_tab(index)
        animate_switch = self.isVisible() and prev_index >= 0 and prev_index != index
        self._sync_nav_pill(index, animate=animate_switch)
        if animate_switch:
            target = self.detail_stack.widget(index)
            if target is not None:
                self._animate_tab_transition(target)

    def resizeEvent(self, event):
        if self._open_anim is not None or self._open_anim_pending:
            self._stop_open_animation()
        if self._active_tab_anim is not None:
            self._stop_tab_transition()
        super().resizeEvent(event)
        self._sync_nav_pill(self.detail_stack.currentIndex(), animate=False)

    def hideEvent(self, event):
        self._stop_open_animation()
        self._stop_tab_transition()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_tab(self.detail_stack.currentIndex())
        if not event.spontaneous() and not self._closing:
            self._stop_open_animation()
            if configreader.remove_animations:
                self._sync_nav_pill(self.detail_stack.currentIndex(), animate=False)
                return
            effect = QGraphicsOpacityEffect(self)
            effect.setOpacity(0.0)
            self.setGraphicsEffect(effect)
            self._open_anim_pending = True
            QTimer.singleShot(0, self._play_open_animation)

    def _refresh_tab(self, index: int):
        if index not in self._built_tabs:
            return
        refreshers = {
            self.TAB_GENERAL: self._refresh_general_tab,
            self.TAB_APPEARANCE: self._refresh_appearance_tab,
            self.TAB_PRIVACY: self._refresh_privacy_tab,
            self.TAB_NOTIFICATION: self._refresh_notification_tab,
            self.TAB_AUDIO: self._refresh_audio_tab,
            self.TAB_NETWORK: self._refresh_network_tab,
            self.TAB_SECURITY: self._refresh_security_tab,
            self.TAB_DATA: lambda: self.data_panel._refresh_storage() if hasattr(self, "data_panel") else None,
            self.TAB_ADDON: self._refresh_addon_tab,
        }
        fn = refreshers.get(index)
        if fn is not None:
            fn()

    def _refresh_switches(self):
        for idx in sorted(self._built_tabs):
            if idx in self._SWITCH_TABS:
                self._refresh_tab(idx)

    def _save_flag(self, section: str, key: str, enabled: bool):
        cfg = configreader.config
        with configreader._config_lock:
            had_sec = cfg.has_section(section)
            previous = cfg.get(section, key, fallback=None)
        try:
            with configreader._config_lock:
                if not cfg.has_section(section):
                    cfg.add_section(section)
                cfg.set(section, key, "true" if enabled else "false")
            configreader.save_config()
        except Exception as e:
            with configreader._config_lock:
                if previous is not None:
                    cfg.set(section, key, previous)
                elif had_sec and cfg.has_section(section):
                    cfg.remove_option(section, key)
                elif not had_sec and cfg.has_section(section) and not cfg.options(section):
                    cfg.remove_section(section)
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the settings:\n{e}")

    def _run_config_setter(self, section: str, key: str, setter):
        cfg = configreader.config
        with configreader._config_lock:
            had_sec = cfg.has_section(section)
            prev = cfg.get(section, key, fallback=None)
        try:
            return setter()
        except Exception:
            with configreader._config_lock:
                if prev is not None:
                    if not cfg.has_section(section):
                        cfg.add_section(section)
                    cfg.set(section, key, prev)
                elif had_sec and cfg.has_section(section):
                    cfg.remove_option(section, key)
                elif not had_sec and cfg.has_section(section) and not cfg.options(section):
                    cfg.remove_section(section)
            raise

    def stop_background_jobs(self, timeout_ms: int = 5000):
        self._closing = True
        self._stop_open_animation()
        self._stop_tab_transition()
        for job in list(self._net_jobs):
            try:
                if job.isRunning():
                    job.wait(timeout_ms)
            except RuntimeError:
                _log_handled("[SETTINGS] stop_background_jobs | Could not wait for settings job")
        self._net_jobs.clear()
        data_panel = getattr(self, "data_panel", None)
        if data_panel is not None and hasattr(data_panel, "stop_jobs"):
            data_panel.stop_jobs(timeout_ms)
        peers_panel = getattr(self, "peer_identities", None)
        if peers_panel is not None and hasattr(peers_panel, "stop_workers"):
            peers_panel.stop_workers(timeout_ms)

    def closeEvent(self, event):
        self.stop_background_jobs()
        super().closeEvent(event)
