"""List of ALL theme colors, grouped by FUNCTION (not by the old widget names).

One entry = (key, dark, white, legacy, description)
  - key     : name in config.conf, section [dark.<group>] / [white.<group>]
  - legacy  : (section, key) in the old config.conf; used to read/migrate an old config
              (None = new color, no old equivalent)
In code it is used as  theme.<group>.<key>  e.g. theme.settings_button.hover, theme.composer.send_background.
Adding a new color = add one line here + use it in code; an old config.conf keeps working
(values missing from the config use the defaults from here).
"""

SCHEMA = {
    "window": ("Window background and main area", [
        ("background", "#0c0c0c", "#dadada", ("win", "win_bg"), "window background, chat area, settings page"),
    ]),
    "text": ("Text colors", [
        ("primary",   "#ffffff", "#111111", ("global", "text1_fg"),      "main text"),
        ("secondary", "#c4c4c4", "#333333", ("global", "text2_fg"),      "supporting text (status, hints, subtitles)"),
        ("muted",     "#a8a8a8", "#3a3a3a", ("global", "timebubble_cl"), "message time, placeholder, disabled text"),
        ("on_accent", "#ffffff", "#ffffff", None,                        "text on colored buttons (Accept, Reject, Urgent)"),
    ]),
    "border": ("Borders and dividers", [
        ("default",        "#1b1b1b", "#272727", ("global", "line_cl"),  "border of panels, inputs, menus"),
        ("divider",        "#303030", "#1f1f1f", ("global", "line2_cl"), "thin divider between sections"),
        ("splitter_hover", "#404040", "#b6b6b6", ("topframe", "topframe_pointed_bg"), "sidebar/chat splitter when hovered"),
    ]),
    "accent": ("Accent colors", [
        ("link", "#6fb3ff", "#0a3d91", ("main_chat", "link_color"), "links, progress bar, Accept button"),
    ]),
    "status": ("Connection and message status", [
        ("online",    "#4CAF50", "#4CAF50", ("main_chat", "online_color"),  "online peer dot"),
        ("offline",   "#a3a3a3", "#666666", ("main_chat", "offline_color"), "offline peer dot"),
        ("unread",    "#ff4444", "#ff4444", ("main_chat", "error_color"),   "unread message marker, delete button"),
        ("delivered", "#3bb33f", "#4CAF50", ("main_chat", "success_color"), "delivered message checkmark"),
        ("failed",    "#db3737", "#ff4444", ("main_chat", "error_color"),   "failed message, dangerous action"),
        ("pending",   "#c4c4c4", "#333333", ("global", "text2_fg"),         "message being sent"),
    ]),
    "alert": ("Alert buttons", [
        ("urgent_background", "#971313", "#be3131", ("main_chat", "alert_urgent_bg"),    "Urgent Ping button"),
        ("urgent_hover",      "#831a1a", "#d13c3c", ("main_chat", "alert_urgent_hover"), "Urgent Ping when hovered"),
        ("reject_background", "#aa0000", "#aa0000", ("main_chat", "btn_reject_bg"),      "Reject button / reject file"),
    ]),
    "bubble_button": ("Buttons in the chat area (Open, Save as, Reply, Load older messages)", [
        ("background", "#202020", "#ffffff", ("main_windowed", "btn_main_window_bg"),      "normal button"),
        ("hover",      "#0c0c0c", "#cfcfcf", ("main_windowed", "btn_main_window_pointed"), "when hovered"),
        ("pressed",    "#292929", "#ffffff", ("main_windowed", "btn_main_window_clicked"), "when pressed"),
        ("text",       "#ffffff", "#111111", None,                                         "button text"),
    ]),
    "reply_bar": ("The \"Replying to ...\" bar above the message box", [
        ("background", "#000000", "#dadada", None, "bar background (match window.background so it blends in)"),
        ("text",       "#c4c4c4", "#333333", None, "reply preview text"),
    ]),
    "settings_button": ("Settings page buttons", [
        ("background", "#202020", "#ffffff", ("main_windowed", "btn_main_window_bg"),      "normal button"),
        ("hover",      "#0f0f0f", "#cfcfcf", ("main_windowed", "btn_main_window_pointed"), "when hovered"),
        ("pressed",    "#292929", "#ffffff", ("main_windowed", "btn_main_window_clicked"), "when pressed"),
        ("text",       "#ffffff", "#111111", None,                                         "button text"),
    ]),
    "popup": ("Pop-up menus and overlays", [
        ("background", "#212121", "#fdfdfd", ("topframe", "topframe_expanded_bg"), "side menu, right-click menu, overlay panel"),
        ("item_hover", "#404040", "#b6b6b6", ("topframe", "topframe_pointed_bg"),  "hovered menu item"),
        ("item_press", "#292929", "#d3d3d3", ("topframe", "topframe_clicked_bg"),  "pressed menu item / hovered close button"),
    ]),
    "dialog": ("In-window popups (Broadcast, New Group, Blocked Peers, rename/photo change, confirmation)", [
        ("background",       "#212121", "#fdfdfd", None, "popup card"),
        ("border",           "#303030", "#cfcfcf", None, "card border"),
        ("overlay",          "rgba(0, 0, 0, 120)", "rgba(0, 0, 0, 90)", None, "dark dimming layer behind the popup"),
        ("text",             "#ffffff", "#111111", None, "title and main text"),
        ("subtle",           "#a8a8a8", "#555555", None, "supporting text (captions, selected count)"),
        ("input_background", "#000000", "#f0f0f0", None, "input boxes and lists"),
        ("input_border",     "#3a3a3a", "#b6b6b6", None, "input box border"),
        ("input_focus",      "#214bbd", "#0a3d91", None, "input box border when focused; checkmark"),
    ]),
    "dialog_button": ("Buttons inside popups", [
        ("background",         "#363636", "#e9e9e9", None, "normal button (Cancel, Close, OK)"),
        ("hover",              "#404040", "#cfcfcf", None, "when hovered"),
        ("pressed",            "#292929", "#b6b6b6", None, "when pressed"),
        ("text",               "#ffffff", "#111111", None, "normal button text"),
        ("primary_background", "#1c4077", "#0a3d91", None, "primary button (Create, Save)"),
        ("primary_hover",      "#123974", "#1a4f9f", None, "primary button when hovered"),
        ("primary_text",       "#ffffff", "#ffffff", None, "primary button text"),
        ("danger_text",        "#db3737", "#c62828", None, "danger button text (Delete)"),
        ("disabled_text",      "#777777", "#999999", None, "disabled button text"),
    ]),
    "topbar": ("Window top bar (MENU button)", [
        ("background", "#202020", "#ffffff", ("global", "topframe_bg"),            "top bar background"),
        ("hover",      "#404040", "#b6b6b6", ("topframe", "topframe_pointed_bg"),  "top bar button when hovered"),
        ("pressed",    "#292929", "#d3d3d3", ("topframe", "topframe_clicked_bg"),  "top bar button when pressed"),
    ]),
    "header": ("Chat header", [
        ("background", "#1a1a1a", "#ffffff", ("global", "topframe_bg"), "bar with the chat partner's name above the conversation"),
    ]),
    "sidebar": ("Peer list (sidebar)", [
        ("row_background",    "#0c0c0c", "#dadada", ("win", "win_bg"),                          "peer / group / broadcast row"),
        ("row_hover",         "#141414", "#ffffff", ("main_windowed", "btn_main_window_clicked"), "row when hovered"),
        ("search_background", "#0c0c0c", "#dadada", ("win", "win_bg"),                          "contact search box"),
        ("search_border",     "#2c2c2c", "#272727", ("global", "line_cl"),                      "search box border"),
        ("remove_hover",      "#292929", "#d3d3d3", ("topframe", "topframe_clicked_bg"),        "group/broadcast remove button (✕) when hovered"),
    ]),
    "sidebar_button": ("Sidebar buttons (New Group, Broadcast, Refresh)", [
        ("background", "#202020", "#ffffff", ("main_windowed", "btn_main_window_bg"),      ""),
        ("hover",      "#272727", "#cfcfcf", ("main_windowed", "btn_main_window_pointed"), ""),
    ]),
    "composer": ("Message composer", [
        ("bar_background",   "#202020", "#ffffff", ("main_chat", "bar_background"), "rounded typing bar"),
        ("input_background", "#202020", "#e9e9e9", ("main_chat", "chat_textbox"),   "text box"),
        ("button_background", "#363636", "#ffffff", ("global", "topframe_bg"),      "round file + emoji buttons"),
        ("button_hover",      "#404040", "#b6b6b6", ("topframe", "topframe_pointed_bg"), "file + emoji buttons when hovered"),
        ("send_background",   "#1c4077", "#ffffff", ("global", "topframe_bg"),      "send button"),
        ("send_hover",        "#123974", "#b6b6b6", ("topframe", "topframe_pointed_bg"), "send button when hovered"),
    ]),
    "scrollbar": ("Scrollbar (chat, sidebar, settings)", [
        ("handle",       "#242424", "#ffffff", ("main_windowed", "btn_main_window_bg"),      "scroll handle"),
        ("handle_hover", "#404040", "#cfcfcf", ("main_windowed", "btn_main_window_pointed"), "scroll handle when hovered"),
    ]),
    "bubble": ("Chat bubbles", [
        ("mine",             "#142949", "#b6b6b6", ("topframe", "topframe_pointed_bg"), "own message bubble"),
        ("theirs",           "#1f1f1f", "#e9e9e9", ("textbox", "textbox_bg"),           "other person's message bubble"),
        ("text",             "#ffffff", "#111111", ("textbox", "textbox_text"),         "text inside bubble"),
        ("quote_background", "rgba(255, 255, 255, 18)", "rgba(0, 0, 0, 25)", ("main_chat", "quote_bg"), "reply quote box"),
        ("quote_bar",        "#a8a8a8", "#3a3a3a", ("global", "timebubble_cl"),         "quote left bar"),
    ]),
    "highlight": ("Temporary highlight", [
        ("quoted_message", "#404040", "#b6b6b6", ("topframe", "topframe_pointed_bg"), "target message when a quote is clicked"),
    ]),
}

THEMES = ("dark", "white")

# New groups whose value is taken from the old group when the key is not in the user's config
# (configs before v0.1.20 had a single [<theme>.button] group for all buttons).
ALIAS_GROUPS = {"bubble_button": "button", "settings_button": "button"}


def default(theme_name: str, group: str, key: str) -> str:
    for k, dark, white, _legacy, _doc in SCHEMA[group][1]:
        if k == key:
            return white if theme_name == "white" else dark
    raise KeyError((group, key))
