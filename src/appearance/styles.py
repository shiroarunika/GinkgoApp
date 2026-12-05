"""Shared QSS; all colors come from `theme.<group>.<key>`."""


def scrollbar(t) -> str:
    """The same thin vertical scrollbar in the chat, peer list, and settings."""
    return f"""
    QScrollBar:vertical {{
        border: 0px;
        background: transparent;
        width: 6px;
        margin: 0px 2px 0px 0px;
    }}
    QScrollBar::handle:vertical {{
        background-color: {t.scrollbar.handle};
        border-radius: 3px;
        margin: 3px 0px;
    }}
    QScrollBar::handle:vertical:hover {{
        background-color: {t.scrollbar.handle_hover};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
        width: 0px;
        border: none;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: none;
    }}
    """


def _button(group, radius: int, padding: str) -> str:
    """Button QSS from one color group (theme.bubble_button or theme.settings_button)."""
    return f"""
        QPushButton {{
            background-color: {group.background};
            color: {group.text};
            border: none;
            border-radius: {radius}px;
            padding: {padding};
        }}
        QPushButton:hover {{ background-color: {group.hover}; }}
        QPushButton:pressed {{ background-color: {group.pressed}; }}
    """


def dialog_button(t, kind: str = "normal", radius: int = 10, padding: str = "9px 16px") -> str:
    """Button inside a popup. kind: "normal", "primary" (Create/Save), or "danger"."""
    b = t.dialog_button
    if kind == "primary":
        bg, hover, pressed, text = b.primary_background, b.primary_hover, b.primary_background, b.primary_text
    else:
        bg, hover, pressed = b.background, b.hover, b.pressed
        text = b.danger_text if kind == "danger" else b.text
    return f"""
        QPushButton {{
            background-color: {bg}; color: {text}; border: none;
            border-radius: {radius}px; padding: {padding}; font-size: 13px;
        }}
        QPushButton:hover {{ background-color: {hover}; }}
        QPushButton:pressed {{ background-color: {pressed}; }}
        QPushButton:disabled {{ color: {b.disabled_text}; }}
    """


def dialog_input(t) -> str:
    """Input box (QLineEdit) inside a popup."""
    d = t.dialog
    return f"""
        QLineEdit {{
            background: {d.input_background}; color: {d.text}; border: 1px solid {d.input_border};
            border-radius: 10px; padding: 8px 12px; font-size: 14px;
        }}
        QLineEdit:focus {{ border: 1px solid {d.input_focus}; }}
    """


def component(t, name: str) -> str:
    if name == "main_window":
        return f"""
            QWidget {{
                background-color: {t.window.background};
                color: {t.text.primary};
            }}
        """
    if name == "topbar":
        return f"""
            QWidget {{
                background-color: {t.topbar.background};
                border-bottom: 1px solid {t.border.default};
            }}
            QPushButton {{
                background-color: {t.topbar.background};
                color: {t.text.primary};
                border: none;
                padding: 4px 10px;
            }}
            QPushButton:hover {{ background-color: {t.topbar.hover}; }}
            QPushButton:pressed {{ background-color: {t.topbar.pressed}; }}
        """
    if name == "sidebar_peer_list":
        return f"QWidget {{ background-color: {t.window.background}; }}"
    if name == "chat_display":
        return f"""
            QScrollArea {{ background-color: {t.window.background}; border: none; }}
            QWidget#chatContainer {{ background-color: {t.window.background}; }}
        """
    if name == "input_bar":
        return f"""
            QTextEdit {{
                background-color: {t.composer.input_background};
                color: {t.text.primary};
                border-radius: 8px;
                padding: 6px;
            }}
        """ + scrollbar(t) + _button(t.bubble_button, 6, "6px 14px")
    if name == "settings_page":
        return f"""
            QWidget {{
                background-color: {t.window.background};
                color: {t.text.primary};
            }}
            QLabel[role="section_title"] {{ color: {t.text.primary}; font-weight: 600; }}
            QLabel[role="hint"] {{ color: {t.text.secondary}; font-style: italic; }}
            QLineEdit {{
                background-color: {t.window.background};
                color: {t.text.primary};
                border: 1px solid {t.border.default};
                border-radius: 4px;
                padding: 3px 6px;
            }}
            QFrame[role="divider"] {{
                background-color: {t.border.default};
                max-height: 1px;
                min-height: 1px;
            }}
        """ + _button(t.settings_button, 4, "6px 14px") + _checkbox(t)
    return ""


def _checkbox(t) -> str:
    from ui.components.checkbox_style import checkbox_stylesheet
    return checkbox_stylesheet(t)


def qcolor_text(value: str):
    """(r, g, b, a) from '#rrggbb', '#rrggbbaa' or 'rgba(r, g, b, a)' (a: 0-255 or 0-1).
    For code that paints by itself (QPainter) and cannot use QSS."""
    v = value.strip()
    if v.lower().startswith("rgba(") and v.endswith(")"):
        parts = [p.strip() for p in v[5:-1].split(",")]
        r, g, b = (int(float(x)) for x in parts[:3])
        a = float(parts[3]) if len(parts) > 3 else 255.0
        return r, g, b, int(round(a * 255)) if a <= 1.0 and "." in parts[3] else int(a)
    v = v.lstrip("#")
    if len(v) in (6, 8):
        r, g, b = (int(v[i:i + 2], 16) for i in (0, 2, 4))
        a = int(v[6:8], 16) if len(v) == 8 else 255
        return r, g, b, a
    raise ValueError(f"unsupported color: {value!r}")
