import os

from data.handled_log import log_handled as _log_handled

from appearance import theme
from data import _search_native


def _searchable_text(msg: dict) -> str:
    if not isinstance(msg, dict):
        return ""
    msg_type = msg.get("type", "text")
    parts = []
    if msg_type == "text":
        parts.append(str(msg.get("content") or ""))
    elif msg_type == "image":
        if msg.get("caption"):
            parts.append(str(msg["caption"]))
        content = str(msg.get("content") or "")
        if content:
            parts.append(os.path.basename(content))
    elif msg_type in ("file", "folder"):
        name = msg.get("file_name") or os.path.basename(str(msg.get("content") or ""))
        if name:
            parts.append(str(name))
    elif msg_type == "poll":
        poll = msg.get("poll") or {}
        if poll.get("question"):
            parts.append(str(poll["question"]))
        for opt in poll.get("options") or ():
            if isinstance(opt, dict):
                parts.append(str(opt.get("text") or ""))
            else:
                parts.append(str(opt))
    else:
        if msg.get("content"):
            parts.append(str(msg["content"]))
    return " ".join(p for p in parts if p).lower()


def matches_message(msg: dict, query: str, fuzzy: bool = False) -> bool:
    q = (query or "").strip()
    if not q:
        return False
    text = _searchable_text(msg)
    if not text:
        return False
    return _search_native.match_text(text, q, bool(fuzzy))


class SearchMixin:

    def _toggle_chat_search(self):
        bar = getattr(self, "chat_search_bar", None)
        if bar is None or not getattr(self, "active_peer_id", None):
            return
        if bar.isVisible():
            self._close_chat_search(focus_input=True)
        else:
            self._open_chat_search()

    def _open_chat_search(self):
        bar = getattr(self, "chat_search_bar", None)
        if bar is None or not getattr(self, "active_peer_id", None):
            return
        bar.open_bar()

    def _close_chat_search(self, focus_input: bool = False):
        self._clear_search_highlight()
        self._search_matches = []
        self._search_index = -1
        bar = getattr(self, "chat_search_bar", None)
        if bar is not None and bar.isVisible():
            bar.close_bar()
        if focus_input and hasattr(self, "text_input"):
            self.text_input.setFocus()

    def _on_chat_search_closed(self):
        self._clear_search_highlight()
        self._search_matches = []
        self._search_index = -1
        if hasattr(self, "text_input"):
            self.text_input.setFocus()

    def _on_chat_search_query(self, query: str, fuzzy: bool):
        target_id = getattr(self, "active_peer_id", None)
        bar = getattr(self, "chat_search_bar", None)
        if not target_id or bar is None:
            return
        q = (query or "").strip()
        if not q:
            self._clear_search_highlight()
            self._search_matches = []
            self._search_index = -1
            bar.set_match_state(0, 0, has_query=False)
            return

        if hasattr(self.history, "search_messages"):
            hit_msgs = self.history.search_messages(target_id, q, fuzzy=fuzzy)
            matches = [(-1, m) for m in hit_msgs]
        else:
            messages = self.history.messages(target_id)
            texts = [_searchable_text(m) for m in messages]
            match_idxs = _search_native.search_texts(texts, q, bool(fuzzy))
            matches = [(idx, messages[idx]) for idx in match_idxs]
        self._search_matches = matches
        if not matches:
            self._clear_search_highlight()
            self._search_index = -1
            bar.set_match_state(0, 0, has_query=True)
            return

        self._search_index = 0
        self._jump_to_search_match(0)

    def _search_step_older(self):
        matches = getattr(self, "_search_matches", None) or []
        if not matches:
            return
        self._search_index = (getattr(self, "_search_index", -1) + 1) % len(matches)
        self._jump_to_search_match(self._search_index)

    def _search_step_newer(self):
        matches = getattr(self, "_search_matches", None) or []
        if not matches:
            return
        self._search_index = (getattr(self, "_search_index", 0) - 1) % len(matches)
        self._jump_to_search_match(self._search_index)

    def _find_bubble_for_msg(self, msg: dict):
        msg_id = msg.get("msg_id")
        if msg_id:
            w = self.bubble_by_msg_id.get(msg_id)
            if w is not None:
                return w
        for i in range(self.BUBBLE_START_INDEX, self.chat_layout.count()):
            item = self.chat_layout.itemAt(i)
            w = item.widget() if item is not None else None
            if w is not None and getattr(w, "msg", None) == msg:
                return w
        return None

    def _clear_search_highlight(self):
        prev = getattr(self, "_search_highlighted_bubble", None)
        self._search_highlighted_bubble = None
        if prev is None:
            return
        try:
            orig = prev.property("_search_orig_ss")
            if orig is not None:
                prev.setStyleSheet(orig)
                prev.setProperty("_search_orig_ss", None)
        except RuntimeError:
            _log_handled("[SEARCH] _clear_search_highlight | Could not clear search highlight")

    def _highlight_search_bubble(self, widget):
        self._clear_search_highlight()
        try:
            orig = widget.property("_search_orig_ss")
            if orig is None:
                orig = widget.styleSheet()
                widget.setProperty("_search_orig_ss", orig)
            widget.setStyleSheet(orig + f" background-color: {theme.highlight.quoted_message};")
            self._search_highlighted_bubble = widget
        except RuntimeError:
            self._search_highlighted_bubble = None

    def _jump_to_search_match(self, match_pos: int, total_messages: int = None):
        matches = getattr(self, "_search_matches", None) or []
        bar = getattr(self, "chat_search_bar", None)
        target_id = getattr(self, "active_peer_id", None)
        if not target_id or not matches or not (0 <= match_pos < len(matches)):
            return

        if bar is not None:
            bar.set_match_state(match_pos + 1, len(matches), has_query=True)

        idx, msg = matches[match_pos]
        widget = self._find_bubble_for_msg(msg)
        if widget is None:
            mid = msg.get("msg_id") if isinstance(msg, dict) else None
            if mid and hasattr(self.history, "load_window_around_message") and hasattr(self, "_render_jump_window"):
                found, is_jump_window, win_msgs = self.history.load_window_around_message(
                    target_id, mid, before=15, after=15,
                )
                if found and is_jump_window and win_msgs:
                    widget = self._render_jump_window(target_id, win_msgs, mid)
                elif found:
                    messages = self.history.cached_messages(target_id)
                    loaded_idx = next((i for i, m in enumerate(messages) if m.get("msg_id") == mid), None)
                    if loaded_idx is not None:
                        idx = loaded_idx
                        total_messages = len(messages)
            if widget is None:
                if total_messages is None:
                    total_messages = self.history.cached_message_count(target_id)
                if idx >= 0:
                    needed = (total_messages - idx) + 5
                    self.is_loading_older = False
                    self._load_older_messages(to_count=needed)
                    widget = self._find_bubble_for_msg(msg)
                    if widget is not None:
                        self.scroll_manager.begin(("anchor", widget, 80))

        if widget is None:
            return

        if not self.scroll_manager.is_settling:
            self.chat_scroll.ensureWidgetVisible(widget, ymargin=60)
        self._highlight_search_bubble(widget)
