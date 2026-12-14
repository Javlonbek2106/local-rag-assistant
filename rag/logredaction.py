"""What the HTTP transport library writes is cut down before any handler sees it (M4.5.1.3, docs/local-ai-runtime.md).

httpcore's DEBUG trace writes every response header, the reason phrase and exception texts as they came (h11 quotes raw
bytes of the server in its errors), so a server that was sent a credential can put it into the log. Looking for secrets
in those texts would miss another spelling of one; instead only the name of each event (and the class of an exception)
is kept. This is done where a record is made (the record factory), so it holds for every logger of the library, also one
added later, and for every handler, whatever the log levels. No level is changed: DEBUG still shows what happened, not
what was sent. Nothing here ever falls back to the original text: whatever goes wrong, the details are withheld."""

import logging
import re
import threading

LIBRARY = "httpcore"
WITHHELD = "(details withheld: they can repeat what a server sent)"
EVENT = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*\.(?:started|complete|failed)")
FAILURE = re.compile(r"exception=([A-Za-z_][A-Za-z0-9_]{0,60})\(")
_PROBE = "log-guard-probe-value"
_lock = threading.Lock()


def _event(message):
    """The event of a trace message ("receive_response_headers.complete"), with the class of an exception it failed
    with; nothing else of it."""
    name, _, rest = message.partition(" ")
    if not EVENT.fullmatch(name):
        return ""
    failure = FAILURE.match(rest) if name.endswith(".failed") else None
    return f"{name} exception={failure[1]}" if failure else name


class _Guard:
    def __init__(self, inner):
        self._inner = inner  # whatever factory was there keeps doing its work

    def __call__(self, *args, **kwargs):
        record = self._inner(*args, **kwargs)
        if record.name == LIBRARY or record.name.startswith(LIBRARY + "."):
            try:
                kept = _event(record.msg)
            except Exception:  # noqa: BLE001 - never the original instead
                kept = ""
            record.msg = f"{kept} {WITHHELD}".lstrip()
            record.args, record.exc_info, record.exc_text, record.stack_info = (), None, None, None
        return record


def _holds():
    """Whether a record of the library made right now comes out cut down."""
    record = logging.getLogRecordFactory()(
        f"{LIBRARY}.guard", logging.DEBUG, __file__, 0, f"guard.started value={_PROBE}", (), None
    )
    return _PROBE not in record.getMessage()


def ensure():
    """Put the guard in place, again if something replaced the record factory without keeping it. True when it holds;
    the Qdrant transport sends nothing when it does not."""
    with _lock:
        try:
            if not _holds():
                logging.setLogRecordFactory(_Guard(logging.getLogRecordFactory()))
            return _holds()
        except Exception:  # noqa: BLE001
            return False


ensure()
