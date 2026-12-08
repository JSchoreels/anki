# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import contextvars
import json
import logging
import stat
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from aqt import rwkv_trace
from aqt.taskman import TaskManager


@pytest.fixture
def trace_file(tmp_path: Path) -> Iterator[Path]:
    backend_logger = logging.getLogger("anki._backend")
    old_level = backend_logger.level
    old_handlers = list(backend_logger.handlers)
    rwkv_trace.setup(tmp_path)
    yield tmp_path / "rwkv-trace.jsonl"
    logger = logging.getLogger("aqt.rwkv_trace")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    for handler in list(backend_logger.handlers):
        if handler not in old_handlers:
            backend_logger.removeHandler(handler)
    backend_logger.setLevel(old_level)
    rwkv_trace._logger = None
    rwkv_trace._backend_handler = None


def read_events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_event_writes_documented_fields_as_one_json_line(trace_file: Path) -> None:
    rwkv_trace.begin_cycle("answer", card_id=7)
    rwkv_trace.event("answer_built", build_ms=1.25)

    start, built = read_events(trace_file)

    assert start["ev"] == "cycle_start"
    assert start["kind"] == "answer"
    assert start["card_id"] == 7
    assert built["ev"] == "answer_built"
    assert built["build_ms"] == 1.25
    assert built["cycle"] == start["cycle"]
    assert built["thread"] == threading.current_thread().name
    assert isinstance(built["mono_ms"], float)
    assert "T" in built["ts"]


def test_trace_file_is_private_and_not_propagated(trace_file: Path) -> None:
    rwkv_trace.event("x")

    # Windows has no POSIX permission bits.
    if sys.platform != "win32":
        assert stat.S_IMODE(trace_file.stat().st_mode) == 0o600
    assert logging.getLogger("aqt.rwkv_trace").propagate is False


def test_span_records_elapsed_and_caller_fields(trace_file: Path) -> None:
    with rwkv_trace.span("work", card_id=3) as fields:
        fields["rows"] = 5

    (record,) = read_events(trace_file)

    assert record["ev"] == "work"
    assert record["card_id"] == 3
    assert record["rows"] == 5
    assert record["elapsed_ms"] >= 0
    assert "error" not in record


def test_span_records_error_and_reraises(trace_file: Path) -> None:
    with pytest.raises(ValueError):
        with rwkv_trace.span("work"):
            raise ValueError("boom")

    (record,) = read_events(trace_file)

    assert record["error"] == "ValueError"
    assert "elapsed_ms" in record


def test_annotate_targets_the_innermost_span(trace_file: Path) -> None:
    with rwkv_trace.span("outer"):
        with rwkv_trace.span("inner"):
            rwkv_trace.annotate(a=1)
            rwkv_trace.annotate_add("n", 2)
            rwkv_trace.annotate_add("n", 3)
        rwkv_trace.annotate(b=2)
    rwkv_trace.annotate(ignored=True)

    inner, outer = read_events(trace_file)

    assert (inner["a"], inner["n"]) == (1, 5)
    assert outer["b"] == 2
    assert "a" not in outer


def test_cycle_falls_back_to_latest_on_other_thread(trace_file: Path) -> None:
    cycle = rwkv_trace.begin_cycle("answer")
    seen: list[int | None] = []

    thread = threading.Thread(target=lambda: seen.append(rwkv_trace.current_cycle()))
    thread.start()
    thread.join()

    assert seen == [cycle]


def make_taskman() -> TaskManager:
    taskman = TaskManager(MagicMock())
    # No event loop in tests: run the main-thread hop inline.
    taskman.run_on_main = lambda closure: closure()  # type: ignore[method-assign]
    return taskman


def test_cycle_reaches_background_task_and_on_done(trace_file: Path) -> None:
    taskman = make_taskman()
    cycle = rwkv_trace.begin_cycle("answer")
    seen: dict[str, int | None] = {}
    done = threading.Event()

    def task() -> None:
        seen["task"] = rwkv_trace._cycle.get()

    def on_done(future: Future) -> None:
        seen["on_done"] = rwkv_trace._cycle.get()
        done.set()

    try:
        # A later cycle on the main context must not leak into the hop.
        taskman.run_in_background(task, on_done)
        rwkv_trace.begin_cycle("other")
        assert done.wait(5)
    finally:
        taskman._collection_executor.shutdown()
        taskman._no_collection_executor.shutdown()

    assert seen == {"task": cycle, "on_done": cycle}


def test_context_variable_set_before_submit_is_seen_in_task() -> None:
    taskman = make_taskman()
    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_var")
    var.set("main")
    try:
        result = taskman.run_in_background(lambda: var.get()).result(5)
    finally:
        taskman._collection_executor.shutdown()
        taskman._no_collection_executor.shutdown()

    assert result == "main"


def test_blocked_main_thread_record_becomes_event(trace_file: Path) -> None:
    stack = "\n".join(
        [
            "Stack (most recent call last):",
            '  File "/x/aqt/main.py", line 10, in start',
            "    self.go()",
            '  File "/x/aqt/reviewer.py", line 20, in nextCard',
            "    pass",
            '  File "/x/anki/scheduler/v3.py", line 30, in get_queued_cards',
            "    pass",
            '  File "/x/anki/_backend_generated.py", line 40, in get_queued_cards',
            "    pass",
            '  File "/x/anki/_backend.py", line 50, in _run_command',
            "    pass",
        ]
    )
    record = logging.LogRecord(
        "anki._backend",
        logging.DEBUG,
        "_backend.py",
        168,
        "blocked main thread for 345ms",
        (),
        None,
    )
    record.stack_info = stack

    logging.getLogger("anki._backend").handle(record)

    (event,) = read_events(trace_file)
    assert event["ev"] == "main_thread_blocked"
    assert event["blocked_ms"] == 345
    assert event["backend_method"] == "get_queued_cards"
    assert event["callers"] == [
        "main.py:start",
        "reviewer.py:nextCard",
        "v3.py:get_queued_cards",
    ]


def test_backend_logger_is_lowered_to_debug(trace_file: Path) -> None:
    assert logging.getLogger("anki._backend").level == logging.DEBUG


def test_failing_handler_never_raises(trace_file: Path) -> None:
    broken = MagicMock()
    broken.info.side_effect = OSError("disk full")
    rwkv_trace._logger = broken

    rwkv_trace.event("x")
    with rwkv_trace.span("y"):
        pass
    rwkv_trace.begin_cycle("answer")

    assert broken.info.called


def test_calls_are_noops_before_setup() -> None:
    rwkv_trace._logger = None

    rwkv_trace.event("x")
    with rwkv_trace.span("y") as fields:
        fields["a"] = 1
