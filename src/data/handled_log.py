import sys
import time
from contextlib import suppress


_last_report = {}


def log_handled(context: str, level: str = "WARN", *, console_only=False, throttle=False):
    with suppress(Exception):
        exc_type, exc, tb = sys.exc_info()
        if exc_type is None:
            return
        if throttle or level == "DEBUG" or console_only:
            now = time.monotonic()
            last = _last_report.get(context)
            if last is not None and now - last < 30:
                return
            _last_report[context] = now

        message = f"{context} | {exc_type.__name__}"
        if isinstance(exc, OSError) and exc.errno is not None:
            message += f" (errno {exc.errno})"
        if level == "ERROR":
            while tb is not None:
                code = tb.tb_frame.f_code
                message += f"\n    {code.co_name} at line {tb.tb_lineno}"
                tb = tb.tb_next

        if not console_only:
            logger = getattr(sys.modules.get("data.userdata"), "log", None)
            if logger is not None:
                logger(message, level)
                return
        if sys.__stderr__ is not None:
            print(f"[{level}] {message}", file=sys.__stderr__)
