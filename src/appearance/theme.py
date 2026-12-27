import os
import shutil
from types import SimpleNamespace

from config import reader as configreader
from data import userdata as userdata

from . import loader


def _shade(color: str, factor: float) -> str:
    c = (color or "").strip()
    if len(c) == 7 and c.startswith("#"):
        try:
            r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
            if factor >= 1.0:
                t = min(1.0, factor - 1.0)
                r = round(r + (255 - r) * t)
                g = round(g + (255 - g) * t)
                b = round(b + (255 - b) * t)
            else:
                r = max(0, round(r * factor))
                g = max(0, round(g * factor))
                b = max(0, round(b * factor))
            return f"#{r:02x}{g:02x}{b:02x}"
        except ValueError:
            pass
    return color


class Theme:
    def __init__(self):
        doc = loader.ensure_theme_file(configreader.config)
        self.name = getattr(configreader, "current_theme", "dark")
        p = loader.read_palette(self.name, doc)
        s = SimpleNamespace(**p["surface"])
        tx = SimpleNamespace(**p["text"])
        ct = SimpleNamespace(**p["control"])
        ac = SimpleNamespace(**p["accent"])
        bb = SimpleNamespace(**p["bubble"])
        st = SimpleNamespace(**p["status"])

        self.surface = s
        self.control = ct
        self.status = st
        self.text = SimpleNamespace(
            primary=tx.primary,
            secondary=tx.secondary,
            muted=tx.muted,
            disabled=tx.disabled,
            on_accent=ac.on_accent,
        )
        self.accent = SimpleNamespace(
            primary=ac.primary,
            primary_hover=ac.primary_hover,
            primary_pressed=ac.primary_pressed,
            highlight=ac.highlight,
            on_accent=ac.on_accent,
            link=ac.highlight,
        )
        self.bubble = SimpleNamespace(
            mine=bb.mine,
            theirs=bb.theirs,
            text=tx.primary,
            quote_background=bb.quote_background,
            quote_bar=ac.highlight,
            quoted_highlight=bb.quoted_highlight,
        )

        btn = SimpleNamespace(
            background=ct.background,
            hover=ct.hover,
            pressed=ct.pressed,
            text=tx.primary,
        )
        topbar_hover = (
            ac.primary_pressed
            if s.header.lower() == ct.hover.lower()
            else ct.hover
        )
        topbar_pressed = (
            ct.background
            if s.header.lower() == ct.hover.lower()
            else ct.pressed
        )
        sidebar_hover = s.card if s.panel.lower() != s.card.lower() else ct.hover

        self.window = SimpleNamespace(background=s.base)
        self.border = SimpleNamespace(
            default=ct.border,
            divider=ct.border,
            splitter_hover=ac.primary,
        )
        self.alert = SimpleNamespace(
            reject_background=st.danger,
            reject_hover=_shade(st.danger, 1.12),
            reject_pressed=_shade(st.danger, 0.84),
        )
        self.bubble_button = btn
        self.settings_button = btn
        self.sidebar_button = btn
        self.reply_bar = SimpleNamespace(background=s.panel, text=tx.secondary)
        self.popup = SimpleNamespace(
            background=s.card,
            item_hover=ct.hover,
            item_press=ct.pressed,
        )
        self.dialog = SimpleNamespace(
            background=s.card,
            border=ct.border,
            overlay=s.overlay,
            text=tx.primary,
            subtle=tx.muted,
            input_background=s.panel,
            input_border=ct.border,
            input_focus=ac.primary,
        )
        self.dialog_button = SimpleNamespace(
            background=ct.background,
            hover=ct.hover,
            pressed=ct.pressed,
            text=tx.primary,
            primary_background=ac.primary,
            primary_hover=ac.primary_hover,
            primary_pressed=ac.primary_pressed,
            primary_text=ac.on_accent,
            danger_text=st.failed,
            disabled_text=tx.disabled,
        )
        self.topbar = SimpleNamespace(
            background=s.header,
            hover=topbar_hover,
            pressed=topbar_pressed,
        )
        self.header = SimpleNamespace(background=s.header)
        self.sidebar = SimpleNamespace(
            row_background=s.panel,
            row_hover=sidebar_hover,
            row_pressed=ct.background,
            row_active=ct.active_row,
            search_background=s.card,
            search_border=ct.border,
            remove_hover=ct.hover,
        )
        self.composer = SimpleNamespace(
            bar_background=s.card,
            input_background=s.card,
            button_background=ct.background,
            button_hover=ct.hover,
            button_pressed=ct.pressed,
            send_background=ac.primary,
            send_hover=ac.primary_hover,
            send_pressed=ac.primary_pressed,
            urgent_send_background=st.urgent,
            urgent_send_hover=_shade(st.urgent, 1.15),
            urgent_send_pressed=_shade(st.urgent, 0.84),
        )
        self.scrollbar = SimpleNamespace(
            handle=ct.scroll_handle,
            handle_hover=ct.scroll_hover,
        )
        self.highlight = SimpleNamespace(quoted_message=bb.quoted_highlight)

    def bubble_colors(self, is_me: bool):
        return (self.bubble.mine if is_me else self.bubble.theirs), self.bubble.text

    def stylesheet_for(self, component: str) -> str:
        from . import styles
        return styles.component(self, component)


theme = Theme()
