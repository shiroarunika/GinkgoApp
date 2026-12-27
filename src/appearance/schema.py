PALETTE_VERSION = 3

SCHEMA = {
    "surface": ("Surfaces & backgrounds", [
        ("base",    "#080C16", "#E6ECF2", None, "lowest background (window, chat area, settings)"),
        ("panel",   "#0D121F", "#F2F5F8", None, "sidebar list, reply bar, input fields"),
        ("card",    "#121827", "#ffffff", None, "popups, dialogs, composer bar, search box"),
        ("header",  "#161D2E", "#ffffff", None, "top bar, chat header, menu panel"),
        ("overlay", "rgba(0, 0, 0, 0)", "rgba(15, 23, 42, 0)", None, "dimming layer behind blurred dialogs"),
    ]),
    "text": ("Text hierarchy", [
        ("primary",   "#ffffff", "#0B132B", None, "main text and headings"),
        ("secondary", "#dbdbdb", "#2B3B54", None, "supporting text, subtitles, reply preview"),
        ("muted",     "#8A96A8", "#5C6F87", None, "timestamps, placeholders, hints"),
        ("disabled",  "#566173", "#94A3B8", None, "disabled buttons and controls"),
    ]),
    "control": ("Buttons, borders & scrollbar", [
        ("background",    "#1B2336", "#DFE7EF", None, "secondary buttons (settings, dialogs, bubble, sidebar, composer)"),
        ("hover",         "#222D42", "#CFDCE8", None, "hovered buttons, menu items, and sidebar rows"),
        ("pressed",       "#101524", "#BDCEE0", None, "pressed buttons and rows"),
        ("border",        "#1F293D", "#C7D4E2", None, "borders and section dividers"),
        ("active_row",    "#202B40", "#D4E4F2", None, "selected/active chat row in sidebar"),
        ("scroll_handle", "#222D42", "#B2C3D4", None, "scrollbar handle"),
        ("scroll_hover",  "#2E3C54", "#8FA7BE", None, "scrollbar handle when hovered"),
    ]),
    "accent": ("Primary actions & highlights", [
        ("primary",         "#3E9296", "#3A506B", None, "primary buttons, send button, focused input border"),
        ("primary_hover",   "#5BC0BE", "#2D4058", None, "primary / send button when hovered"),
        ("primary_pressed", "#2F757A", "#1C2541", None, "primary / send button when pressed"),
        ("highlight",       "#5BC0BE", "#2B8A89", None, "links, quote bar, highlight accents"),
        ("on_accent",       "#ffffff", "#ffffff", None, "text on primary and status buttons"),
    ]),
    "bubble": ("Chat bubbles", [
        ("mine",             "#243547", "#B9DDE0", None, "own message bubble"),
        ("theirs",           "#121827", "#ffffff", None, "peer message bubble"),
        ("quote_background", "rgba(91, 192, 190, 26)", "rgba(58, 80, 107, 18)", None, "reply quote box"),
        ("quoted_highlight", "#1F2E40", "#A4D0D4", None, "temporary highlight when jumping to a quoted message"),
    ]),
    "status": ("Status & alert colors", [
        ("online",    "#4ADE80", "#2e9e44", None, "online peer dot"),
        ("offline",   "#74869B", "#74869B", None, "offline peer dot"),
        ("unread",    "#ef4444", "#e03131", None, "unread marker and delete icon"),
        ("delivered", "#5BC0BE", "#2B8A89", None, "delivered message checkmark"),
        ("failed",    "#f05252", "#d93025", None, "failed message and destructive text"),
        ("pending",   "#dbdbdb", "#5C6F87", None, "message being sent"),
        ("danger",    "#b4232a", "#c92a2a", None, "reject / destructive button background"),
        ("urgent",    "#d97706", "#ea580c", None, "urgent send button background"),
    ]),
}

THEMES = ("dark", "white")
ALIAS_GROUPS = {}
V1_DEFAULTS = {}


def default(theme_name: str, group: str, key: str) -> str:
    for k, dark, white, _legacy, _doc in SCHEMA[group][1]:
        if k == key:
            return white if theme_name == "white" else dark
    raise KeyError((group, key))
