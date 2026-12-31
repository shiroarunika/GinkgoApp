"""Thread-safe in-memory security and activity event bus for Security Monitoring."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Callable

from data import userdata as userdata

MAX_EVENTS = 1000

CATEGORIES = ("VAULT", "CRYPTO", "SECURITY", "NET", "NETWORK", "TRANSFER", "CHAT", "PROCESS", "RAM", "AUTH", "AUDIT", "UI", "SYSTEM")
LEVELS = ("INFO", "WARN", "ERROR", "ALERT")


@dataclass(frozen=True)
class SecurityEvent:
    seq: int
    timestamp: float
    category: str
    level: str
    action: str
    detail: str

    def formatted_time(self) -> str:
        t = time.localtime(self.timestamp)
        ms = int(self.timestamp * 1000) % 1000
        return time.strftime("%H:%M:%S", t) + f".{ms:03d}"


_lock = threading.Lock()
_events: deque[SecurityEvent] = deque(maxlen=MAX_EVENTS)
_seq = 0
_listeners: list[Callable[[SecurityEvent], None]] = []


def emit(category: str, action: str, detail: str = "", level: str = "INFO") -> SecurityEvent:
    global _seq
    cat = (category or "SYSTEM").strip().upper()
    lvl = (level or "INFO").strip().upper()
    if lvl not in LEVELS:
        lvl = "INFO"
    safe_detail = userdata.redact_log_text(str(detail or ""))
    with _lock:
        _seq += 1
        ev = SecurityEvent(
            seq=_seq,
            timestamp=time.time(),
            category=cat,
            level=lvl,
            action=str(action or ""),
            detail=safe_detail,
        )
        _events.append(ev)
        listeners = list(_listeners)
    for cb in listeners:
        try:
            cb(ev)
        except Exception:
            pass
    return ev


def snapshot(limit: int = MAX_EVENTS) -> list[SecurityEvent]:
    with _lock:
        items = list(_events)
    if limit > 0 and len(items) > limit:
        return items[-limit:]
    return items


def clear() -> None:
    with _lock:
        _events.clear()


def subscribe(callback: Callable[[SecurityEvent], None]) -> None:
    with _lock:
        if callback not in _listeners:
            _listeners.append(callback)


def unsubscribe(callback: Callable[[SecurityEvent], None]) -> None:
    with _lock:
        try:
            _listeners.remove(callback)
        except ValueError:
            pass
