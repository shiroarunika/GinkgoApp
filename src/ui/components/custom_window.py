"""Reusable frameless QMainWindow with Ginkgo custom title bar and Win32 resize/DWM support."""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QCursor, QIcon, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton, QVBoxLayout, QWidget

from appearance import qfont, resource_path, theme
from config import reader as configreader
from utils import icons as icons

TITLEBAR_HEIGHT = 34
RESIZE_MARGIN = 5

if sys.platform == "win32":
    import ctypes as _ctypes
    from ctypes import wintypes as _wintypes

    class _WIN32_MSG(_ctypes.Structure):
        _fields_ = [
            ("hWnd", _wintypes.HWND),
            ("message", _wintypes.UINT),
            ("wParam", _wintypes.WPARAM),
            ("lParam", _wintypes.LPARAM),
            ("time", _wintypes.DWORD),
            ("pt", _wintypes.POINT),
        ]

    class _WIN32_NCCALCSIZE_PARAMS(_ctypes.Structure):
        _fields_ = [("rgrc", _wintypes.RECT * 3), ("lppos", _ctypes.c_void_p)]

    _WIN32_APIS = None

    def _get_win32_apis():
        global _WIN32_APIS
        if _WIN32_APIS is None:
            user32 = _ctypes.WinDLL("user32", use_last_error=True)
            user32.GetWindowLongW.argtypes = [_wintypes.HWND, _ctypes.c_int]
            user32.GetWindowLongW.restype = _wintypes.LONG
            user32.SetWindowLongW.argtypes = [_wintypes.HWND, _ctypes.c_int, _ctypes.c_long]
            user32.SetWindowLongW.restype = _wintypes.LONG
            user32.SetWindowPos.argtypes = [
                _wintypes.HWND, _wintypes.HWND,
                _ctypes.c_int, _ctypes.c_int, _ctypes.c_int, _ctypes.c_int,
                _wintypes.UINT,
            ]
            user32.SetWindowPos.restype = _wintypes.BOOL
            user32.IsZoomed.argtypes = [_wintypes.HWND]
            user32.IsZoomed.restype = _wintypes.BOOL
            user32.GetWindowRect.argtypes = [_wintypes.HWND, _ctypes.POINTER(_wintypes.RECT)]
            user32.GetWindowRect.restype = _wintypes.BOOL
            user32.GetSystemMetrics.argtypes = [_ctypes.c_int]
            user32.GetSystemMetrics.restype = _ctypes.c_int

            dwmapi = None
            try:
                dwmapi = _ctypes.WinDLL("dwmapi", use_last_error=True)
                dwmapi.DwmSetWindowAttribute.argtypes = [
                    _wintypes.HWND, _wintypes.DWORD, _ctypes.c_void_p, _wintypes.DWORD,
                ]
                dwmapi.DwmSetWindowAttribute.restype = _ctypes.c_long
            except Exception:
                dwmapi = None
            _WIN32_APIS = (user32, dwmapi)
        return _WIN32_APIS


class _CustomTitleBar(QFrame):

    def __init__(self, window: QMainWindow, title: str):
        super().__init__(window)
        self._win = window
        self.setObjectName("customTitleBar")
        self.setFixedHeight(TITLEBAR_HEIGHT)
        self.setStyleSheet(
            f"QFrame#customTitleBar {{ background-color: {theme.topbar.background};"
            f" border-bottom: 1px solid {theme.border.default}; }}"
            f"QLabel {{ background: transparent; color: {theme.text.primary}; }}"
        )

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.setSpacing(8)

        logo_path = resource_path("assets/icons/icon_logo.png")
        if os.path.exists(logo_path):
            logo_lbl = QLabel()
            logo_lbl.setPixmap(QPixmap(logo_path).scaled(
                18, 18, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            ))
            lay.addWidget(logo_lbl)

        self.title_lbl = QLabel(title)
        self.title_lbl.setFont(qfont("SemiBold", 9))
        lay.addWidget(self.title_lbl)
        lay.addStretch(1)

        ctrl_style = (
            f"QPushButton {{ background: transparent; color: {theme.text.primary}; border: none; font-size: 11pt; }}"
            f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.topbar.pressed}; }}"
        )
        close_style = (
            f"QPushButton {{ background: transparent; color: {theme.text.primary}; border: none; font-size: 11pt; }}"
            "QPushButton:hover { background-color: #e81123; color: #ffffff; }"
            "QPushButton:pressed { background-color: #c50f1f; color: #ffffff; }"
        )

        self._ic_restore = icons.icon("restore", 12, tint=theme.text.primary)
        self._ic_max = self._ic_restore
        self._ic_close = icons.icon("close", 11, tint=theme.text.primary)

        self.btn_min = QPushButton("─")
        self.btn_max = QPushButton("" if self._ic_max else "□")
        self.btn_close = QPushButton("" if self._ic_close else "✕")
        if self._ic_max:
            self.btn_max.setIcon(self._ic_max)
            self.btn_max.setIconSize(QSize(12, 12))
        if self._ic_close:
            self.btn_close.setIcon(self._ic_close)
            self.btn_close.setIconSize(QSize(11, 11))
        self.btn_min.setToolTip("Minimize")
        self.btn_max.setToolTip("Maximize")
        self.btn_close.setToolTip("Close")
        for btn, st in ((self.btn_min, ctrl_style), (self.btn_max, ctrl_style), (self.btn_close, close_style)):
            btn.setFixedSize(44, TITLEBAR_HEIGHT)
            btn.setStyleSheet(st)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            lay.addWidget(btn)

        self.btn_min.clicked.connect(self._win.showMinimized)
        self.btn_max.clicked.connect(self._toggle_max)
        self.btn_close.clicked.connect(self._win.close)

    def _toggle_max(self):
        if self._win.isMaximized():
            self._win.showNormal()
        else:
            self._win.showMaximized()
        self.sync_max_icon()

    def sync_max_icon(self):
        is_max = self._win.isMaximized()
        self.btn_max.setToolTip("Restore" if is_max else "Maximize")
        if is_max:
            if self._ic_restore:
                self.btn_max.setText("")
                self.btn_max.setIcon(self._ic_restore)
                self.btn_max.setIconSize(QSize(12, 12))
            else:
                self.btn_max.setIcon(QIcon())
                self.btn_max.setText("❐")
        else:
            if self._ic_max:
                self.btn_max.setText("")
                self.btn_max.setIcon(self._ic_max)
                self.btn_max.setIconSize(QSize(12, 12))
            else:
                self.btn_max.setIcon(QIcon())
                self.btn_max.setText("□")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            wh = self._win.windowHandle()
            if wh is not None and wh.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._toggle_max()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class CustomTitleBarWindow(QMainWindow):
    """Frameless window matching MainWindow's custom title bar, Win11 rounding, and capture protection."""

    def __init__(self, title: str, width: int = 920, height: int = 660,
                 min_size: tuple[int, int] = (720, 520), parent=None):
        super().__init__(parent)
        self._win32_frame_installed = False
        self.setWindowTitle(title)
        self.resize(width, height)
        self.setMinimumSize(*min_size)

        ico_path = resource_path("assets/icons/icon.ico")
        if os.path.exists(ico_path):
            self.setWindowIcon(QIcon(ico_path))

        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.setStyleSheet(f"QMainWindow {{ background-color: {theme.window.background}; }}")

        wrapper = QWidget(self)
        wrapper.setObjectName("customWinWrapper")
        wrapper.setStyleSheet(f"QWidget#customWinWrapper {{ background-color: {theme.window.background}; }}")
        outer = QVBoxLayout(wrapper)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.title_bar = _CustomTitleBar(self, title)
        outer.addWidget(self.title_bar)

        self._body_container = QWidget(wrapper)
        self._body_container.setStyleSheet("background: transparent;")
        self._body_layout = QVBoxLayout(self._body_container)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(0)
        outer.addWidget(self._body_container, stretch=1)
        self.setCentralWidget(wrapper)

    def set_body_widget(self, widget: QWidget):
        self._body_layout.addWidget(widget)

    def apply_screen_capture_protection(self, enabled=None):
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            from core import process_hardening
            flag = configreader.get_block_screen_capture() if enabled is None else bool(enabled)
            process_hardening.apply_screen_capture_protection(hwnd, flag)
        except Exception:
            pass

    def _apply_win11_rounded_corners(self):
        if sys.platform != "win32":
            return
        try:
            _user32, dwmapi = _get_win32_apis()
            if dwmapi is None:
                return
            hwnd = int(self.winId())
            if not hwnd:
                return
            pref = _ctypes.c_int(1 if self.isMaximized() else 2)
            dwmapi.DwmSetWindowAttribute(hwnd, 33, _ctypes.byref(pref), _ctypes.sizeof(pref))
        except Exception:
            pass

    def _install_win32_frame_styles(self):
        if sys.platform != "win32" or self._win32_frame_installed:
            return
        try:
            user32, _ = _get_win32_apis()
            hwnd = int(self.winId())
            if not hwnd:
                return
            style = user32.GetWindowLongW(hwnd, -16)
            desired = style | 0x00040000 | 0x00C00000 | 0x00010000 | 0x00020000 | 0x00080000
            if desired != style:
                user32.SetWindowLongW(hwnd, -16, desired)
                user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0004 | 0x0020)
            self._win32_frame_installed = True
            self.apply_screen_capture_protection()
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self._install_win32_frame_styles()
        self._apply_win11_rounded_corners()
        self.apply_screen_capture_protection()
        self.title_bar.sync_max_icon()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self.title_bar.sync_max_icon()
            self._apply_win11_rounded_corners()

    def nativeEvent(self, eventType, message):
        if sys.platform == "win32":
            try:
                user32, _ = _get_win32_apis()
                msg = _WIN32_MSG.from_address(int(message))
                if msg.message == 0x0083 and msg.wParam:
                    if user32.IsZoomed(msg.hWnd):
                        pad = user32.GetSystemMetrics(92)
                        params = _WIN32_NCCALCSIZE_PARAMS.from_address(msg.lParam)
                        params.rgrc[0].left += pad
                        params.rgrc[0].top += pad
                        params.rgrc[0].right -= pad
                        params.rgrc[0].bottom -= pad
                    return True, 0
                if msg.message == 0x0084:
                    if user32.IsZoomed(msg.hWnd):
                        return False, 0
                    rect = _wintypes.RECT()
                    if user32.GetWindowRect(msg.hWnd, _ctypes.byref(rect)):
                        x = _ctypes.c_short(msg.lParam & 0xFFFF).value
                        y = _ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                        m = max(RESIZE_MARGIN, int(round(RESIZE_MARGIN * self.devicePixelRatioF())))
                        left = x < rect.left + m
                        right = x >= rect.right - m
                        top = y < rect.top + m
                        bottom = y >= rect.bottom - m
                        if top and left: return True, 13
                        if top and right: return True, 14
                        if bottom and left: return True, 16
                        if bottom and right: return True, 17
                        if left: return True, 10
                        if right: return True, 11
                        if top: return True, 12
                        if bottom: return True, 15
            except Exception:
                pass
        return super().nativeEvent(eventType, message)
