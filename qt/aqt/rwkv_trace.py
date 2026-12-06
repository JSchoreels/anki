# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Compact, always-on JSON-lines trace of the RWKV scheduler's state and cache work.

Written at INFO level to ``rwkv-trace.jsonl`` in the add-on logs folder, outside
execution.log. Every function here is a no-op until ``setup()`` succeeds and never
raises into application code.
"""

from __future__ import annotations

import contextvars
import itertools
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from io import TextIOWrapper
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from aqt.log import _open_private

_LOGGER_NAME = "aqt.rwkv_trace"
_BACKEND_LOGGER_NAME = "anki._backend"
_RETENTION_DAYS = 14

_cycle: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "rwkv_trace_cycle", default=None
)
_active_span: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "rwkv_trace_span", default=None
)
_latest_cycle: int | None = None
_cycle_ids = itertools.count(1)
_logger: logging.Logger | None = None
_backend_handler: logging.Handler | None = None

_IGNORED_FRAME_FILES = (
    "_backend.py",
    "_backend_generated.py",
    "run.py",
    "__init__.py",
    "webview.py",
)


class _TraceFileHandler(TimedRotatingFileHandler):
    def _open(self) -> TextIOWrapper:
        return _open_private(self)


class _BlockedMainThreadHandler(logging.Handler):
    """Turns anki._backend "blocked main thread" debug records into trace events."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if not message.startswith("blocked main thread for "):
                return
            digits = "".join(ch for ch in message.split(" for ", 1)[1] if ch.isdigit())
            frames = _parse_frames(record.stack_info or "")
            backend_method = None
            callers: list[str] = []
            for filename, function in frames:
                if filename == "_backend_generated.py":
                    backend_method = function
                if filename not in _IGNORED_FRAME_FILES:
                    callers.append(f"{filename}:{function}")
            event(
                "main_thread_blocked",
                blocked_ms=int(digits) if digits else None,
                backend_method=backend_method,
                callers=callers[-5:],
            )
        except Exception:
            pass


def _parse_frames(stack_info: str) -> list[tuple[str, str]]:
    'Parse `File "/x/y.py", line N, in func` lines of a stack, oldest first.'
    frames: list[tuple[str, str]] = []
    for line in stack_info.splitlines():
        line = line.strip()
        if not line.startswith('File "'):
            continue
        try:
            path = line.split('"', 2)[1]
            function = line.rsplit(", in ", 1)[1]
        except IndexError:
            continue
        frames.append((path.replace("\\", "/").rsplit("/", 1)[-1], function))
    return frames


def setup(logs_path: Path) -> None:
    "Start tracing to <logs_path>/rwkv-trace.jsonl; leaves tracing off on failure."
    global _logger, _backend_handler
    try:
        logger = logging.getLogger(_LOGGER_NAME)
        logger.propagate = False
        logger.setLevel(logging.INFO)
        for old in list(logger.handlers):
            logger.removeHandler(old)
            old.close()
        handler = _TraceFileHandler(
            logs_path / "rwkv-trace.jsonl",
            when="midnight",
            backupCount=_RETENTION_DAYS,
            delay=True,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)

        backend_logger = logging.getLogger(_BACKEND_LOGGER_NAME)
        if _backend_handler is not None:
            backend_logger.removeHandler(_backend_handler)
        _backend_handler = _BlockedMainThreadHandler(level=logging.DEBUG)
        backend_logger.addHandler(_backend_handler)
        # The backend only emits the blocked-main-thread record at DEBUG.
        backend_logger.setLevel(logging.DEBUG)
        _logger = logger
    except Exception:
        _logger = None


def begin_cycle(kind: str, **fields: Any) -> int:
    "Start a new review cycle in the current context and log its start."
    global _latest_cycle
    cycle = next(_cycle_ids)
    try:
        _cycle.set(cycle)
        _latest_cycle = cycle
        event("cycle_start", kind=kind, **fields)
    except Exception:
        pass
    return cycle


def current_cycle() -> int | None:
    value = _cycle.get()
    return value if value is not None else _latest_cycle


def event(name: str, **fields: Any) -> None:
    logger = _logger
    if logger is None:
        return
    try:
        record = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "mono_ms": round(time.perf_counter() * 1000, 1),
            "thread": threading.current_thread().name,
            "cycle": current_cycle(),
            "ev": name,
            **fields,
        }
        logger.info(json.dumps(record, separators=(",", ":"), default=str))
    except Exception:
        pass


@contextmanager
def span(name: str, **fields: Any) -> Iterator[dict[str, Any]]:
    "Yield a dict the caller may extend; log it with elapsed_ms on exit."
    data: dict[str, Any] = dict(fields)
    start = time.perf_counter()
    token = None
    try:
        token = _active_span.set(data)
    except Exception:
        pass
    try:
        yield data
    except BaseException as exc:
        data["error"] = type(exc).__name__
        raise
    finally:
        if token is not None:
            try:
                _active_span.reset(token)
            except Exception:
                pass
        data["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 2)
        event(name, **data)


def annotate(**fields: Any) -> None:
    "Add fields to the innermost span active in this context, if any."
    try:
        data = _active_span.get()
        if data is not None:
            data.update(fields)
    except Exception:
        pass


def annotate_add(name: str, amount: int | float) -> None:
    "Add to a numeric field of the innermost active span."
    try:
        data = _active_span.get()
        if data is not None:
            data[name] = data.get(name, 0) + amount
    except Exception:
        pass


def ms_since(start: float) -> float:
    "Milliseconds since a time.perf_counter() reading, rounded for the trace."
    return round((time.perf_counter() - start) * 1000, 2)
