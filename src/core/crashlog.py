"""Crash and failure logging for the whole application.

Everything is written through data.userdata.log() to <DATA_DIR>/logs/ginkgo.log.

    install()                 call as early as possible (before heavy imports): hooks for uncaught
                              exceptions in the main thread, in worker threads, and in __del__/callbacks,
                              plus faulthandler for hard crashes (native crash -> logs/faulthandler.log)
    install_qt_logging()      call after PySide6 is importable: Qt warnings/errors go to the log, and every
                              QMessageBox.warning/critical (and safe_message_box) is logged too
    mark_session_start()      call once the single-instance lock is held: logs the session header and
                              warns if the previous session did not exit cleanly
    mark_clean_exit(code)     call when the app is closing normally
    export_log(path)          write one combined, readable log file (used by Settings > Export Log)

Rules for log text: English only; never include message text, passwords or keys.
"""
import atexit
import faulthandler
import os
import platform
import sys
import threading
import time

from data import userdata as userdata

from .version import APP_VERSION

FAULT_LOG = os.path.join(userdata.LOG_DIR, "faulthandler.log")
_RUNNING_MARKER = os.path.join(userdata.LOG_DIR, ".session_running")
_FAULT_MAX_BYTES = 256 * 1024
_installed = False
_fault_file = None
_clean_exit = False


# ----------------------------------------------------------------------
# Hooks for uncaught exceptions
def _excepthook(exc_type, exc, tb):
    if issubclass(exc_type, KeyboardInterrupt):
        return
    userdata.log_exception("Uncaught exception in the main thread", exc)
    _chain(_original_hooks.get("sys"), exc_type, exc, tb)


def _thread_excepthook(args):
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else "unknown"
    userdata.log_exception(f"Uncaught exception in thread {name!r}", args.exc_value)
    _chain(_original_hooks.get("thread"), args)


def _redact_paths(text: str) -> str:
    """Replace the OS user's home directory path so exported/written logs do not leak the OS username."""
    if not text:
        return text
    home = os.path.expanduser("~")
    if home and len(home) > 3 and home != "~":
        import re as _re
        variants = {home, home.replace("\\", "/"), home.replace("/", "\\")}
        pat = _re.compile("|".join(_re.escape(v) for v in variants), _re.IGNORECASE)
        text = pat.sub("<USER_HOME>", text)
    return text


def _unraisablehook(unraisable):
    where = type(unraisable.object).__name__ if unraisable.object is not None else "unknown object"
    exc = unraisable.exc_value
    if exc is None:
        userdata.log(f"Unraisable exception in {where}: {unraisable.err_msg or 'no details'}", "ERROR")
    else:
        userdata.log_exception(f"Unraisable exception in {where} ({unraisable.err_msg or 'no details'})", exc)
    _chain(_original_hooks.get("unraisable"), unraisable)


_original_hooks = {}


def _chain(original, *args):
    """Call the previous hook (it prints to the console when there is one). Never raises."""
    if original is None:
        return
    try:
        original(*args)
    except Exception:
        pass


def install():
    """Install the exception hooks and faulthandler. Safe to call more than once."""
    global _installed, _fault_file
    if _installed:
        return
    _installed = True
    _original_hooks["sys"] = sys.excepthook
    _original_hooks["thread"] = threading.excepthook
    _original_hooks["unraisable"] = sys.unraisablehook
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    sys.unraisablehook = _unraisablehook
    try:
        os.makedirs(userdata.LOG_DIR, exist_ok=True)
        try:
            if os.path.getsize(FAULT_LOG) > _FAULT_MAX_BYTES:
                os.replace(FAULT_LOG, FAULT_LOG + ".1")
        except OSError:
            pass
        _fault_file = open(FAULT_LOG, "a", encoding="utf-8")
        _fault_file.write(f"\n--- session started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        _fault_file.flush()
        faulthandler.enable(file=_fault_file, all_threads=True)
    except Exception as e:     # noqa: BLE001 - logging must never stop the app from starting
        userdata.log(f"Could not enable faulthandler: {type(e).__name__}: {e}", "WARN")
    atexit.register(_at_exit)


def _at_exit():
    if not _clean_exit:
        userdata.log("Interpreter is exiting (mark_clean_exit was not called).", "WARN")


# ----------------------------------------------------------------------
# Qt: warnings, errors, message boxes
def install_qt_logging():
    """Route Qt's own warnings/errors and every warning/error dialog into the log."""
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
        from PySide6.QtWidgets import QMessageBox
    except Exception as e:     # noqa: BLE001
        userdata.log(f"Qt logging is not available: {type(e).__name__}: {e}", "WARN")
        return

    def handler(msg_type, context, message):
        if msg_type in (QtMsgType.QtDebugMsg, QtMsgType.QtInfoMsg):
            return
        where = ""
        try:
            if context is not None and context.file:
                where = f" ({os.path.basename(context.file)}:{context.line})"
        except Exception:
            pass
        level = "WARN" if msg_type == QtMsgType.QtWarningMsg else "ERROR"
        userdata.log(f"Qt: {message}{where}", level)

    qInstallMessageHandler(handler)

    def wrap(name, level):
        original = getattr(QMessageBox, name)

        def wrapper(parent, title, text, *args, **kwargs):
            userdata.log(f"Dialog shown to the user - {title}: {_one_line(text)}", level)
            return original(parent, title, text, *args, **kwargs)

        setattr(QMessageBox, name, staticmethod(wrapper))

    try:
        wrap("critical", "ERROR")
        wrap("warning", "WARN")
    except Exception as e:     # noqa: BLE001
        userdata.log(f"Could not hook QMessageBox for logging: {type(e).__name__}: {e}", "WARN")


def _one_line(text, limit: int = 400) -> str:
    text = _redact_paths(" | ".join(part.strip() for part in str(text).splitlines() if part.strip()))
    return text if len(text) <= limit else text[:limit - 3] + "..."


def log_dialog(title: str, text: str, is_error: bool = False):
    """For dialogs that are not built with QMessageBox.warning/critical (e.g. safe_message_box)."""
    userdata.log(f"Dialog shown to the user - {title}: {_one_line(text)}", "ERROR" if is_error else "WARN")


# ----------------------------------------------------------------------
# Session markers
def session_info() -> str:
    """Multi-line description of the environment, written at the start of every session."""
    lines = [
        f"Ginkgo App {APP_VERSION} starting",
        f"Python {platform.python_version()} ({platform.architecture()[0]}), "
        f"frozen={bool(getattr(sys, 'frozen', False) or '__compiled__' in globals())}",
        f"OS: {platform.platform()}",
    ]
    try:
        import PySide6
        from PySide6.QtCore import qVersion
        lines.append(f"PySide6 {PySide6.__version__}, Qt {qVersion()}")
    except Exception:
        lines.append("PySide6: not importable yet")
    lines.append(f"Data folder: {_redact_paths(userdata.DATA_DIR)}")
    lines.append(f"Save folder: {_redact_paths(userdata.DOWNLOAD_DIR)}")
    return "\n".join(lines)


def mark_session_start():
    """Log the session header. If the previous session left its marker behind, it crashed, was
    killed, or lost power: say so, because that is exactly when someone will read this log."""
    try:
        if os.path.exists(_RUNNING_MARKER):
            userdata.log("The previous session did not exit cleanly (crash, forced kill, or power loss). "
                         "See the entries above and logs/faulthandler.log.", "WARN")
        with open(_RUNNING_MARKER, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError as e:
        userdata.log(f"Could not write the session marker: {type(e).__name__}: {e}", "WARN")
    userdata.log(session_info(), "INFO")


def mark_clean_exit(code=0):
    global _clean_exit
    _clean_exit = True
    userdata.log(f"Application closing normally (exit code {code}).", "INFO")
    try:
        os.remove(_RUNNING_MARKER)
    except OSError:
        pass


# ----------------------------------------------------------------------
# Export
_EXPORT_NOTE = (
    "This file was exported from Ginkgo App. It lists errors, warnings and key events.\n"
    "It can contain IP addresses, peer IDs, peer names and file names. It never contains message\n"
    "text, passwords or encryption keys. Check it before sharing it publicly.\n"
)


def log_files() -> list:
    """Existing log files, oldest first: (title, path)."""
    base = userdata.LOG_FILE
    candidates = [(f"ginkgo.log.{i}", f"{base}.{i}") for i in range(userdata.LOG_BACKUPS, 0, -1)]
    candidates += [("ginkgo.log", base), ("notif_helper.log (old versions)", os.path.join(userdata.LOG_DIR, "notif_helper.log")),
                   ("faulthandler.log (hard crashes)", FAULT_LOG)]
    return [(title, path) for title, path in candidates if os.path.isfile(path) and os.path.getsize(path) > 0]


def build_export_text() -> str:
    parts = [f"=== Ginkgo App log export ===\nExported: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
             f"{session_info().replace('starting', 'export')}\n\n{_EXPORT_NOTE}"]
    files = log_files()
    if not files:
        parts.append("\n(no log entries have been written yet)\n")
    for title, path in files:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError as e:
            content = f"(could not be read: {type(e).__name__}: {e})\n"
        parts.append(f"\n===== {title} =====\n{_redact_paths(content).rstrip()}\n")
    return "".join(parts)


def export_log(dest_path: str) -> str:
    """Write the combined log to `dest_path` (atomically). Returns the path. Raises OSError."""
    text = build_export_text()
    userdata.atomic_write_text(dest_path, text)
    userdata.log(f"Log exported ({len(text)} characters, {len(log_files())} source file(s)).", "INFO")
    return dest_path
