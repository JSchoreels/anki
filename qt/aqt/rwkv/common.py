# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Shared card, collection, timing, validation and progress helpers."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from types import SimpleNamespace
from typing import TypeVar

from anki.scheduler.v3 import SchedulingState, SchedulingStates
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import (
    RwkvReviewState,
    RwkvStateCacheProgressCallback,
    RwkvWarmUpProgress,
)

logger = logging.getLogger("aqt.rwkv_scheduler")


def debug_caller_chain(frames: Sequence[traceback.FrameSummary]) -> str:
    """Format frames as `parentdir/file.py:line:func`, most recent first.

    Meant for DEBUG logs that need to name who triggered expensive work
    (often an add-on under `addons21/<id>/`). Pass
    `traceback.extract_stack(limit=N)[:-1]` to skip the logging frame.
    """

    return " <- ".join(
        f"{os.path.basename(os.path.dirname(frame.filename))}/"
        f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}"
        for frame in reversed(frames)
    )


_T = TypeVar("_T")


def _release_rwkv_free_memory() -> None:
    from anki import _rsbridge

    release = getattr(_rsbridge, "rwkv_release_free_memory", None)
    if not callable(release):
        return

    def run() -> None:
        try:
            release()
        except Exception:
            logger.debug("failed to release RWKV free memory", exc_info=True)

    try:
        threading.Thread(target=run, name="rwkv-memory-release", daemon=True).start()
    except Exception:
        logger.debug("failed to start RWKV memory release", exc_info=True)


def _current_undo_counter(reviewer: object) -> int | None:
    col = _collection(reviewer)
    undo_status = getattr(col, "undo_status", None)
    if not callable(undo_status):
        return None

    try:
        status = undo_status()
    except Exception:
        logger.debug("failed to read undo status for RWKV rollback")
        return None

    return _valid_counter(getattr(status, "last_step", None))


def _valid_counter(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _valid_card_id(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def _rwkv_review_state_for_scheduling_state(
    *,
    state_kind: str | None,
    normal_state_kind: str | None,
    card_type: int | None,
) -> int | None:
    if state_kind == "filtered":
        return int(RwkvReviewState.FILTERED)

    normal_states = {
        "new": RwkvReviewState.LEARN_START,
        "learning": RwkvReviewState.LEARNING,
        "review": RwkvReviewState.REVIEW,
        "relearning": RwkvReviewState.RELEARNING,
    }
    if (state := normal_states.get(normal_state_kind)) is not None:
        return int(state)

    # Anki's persistent card types happen to match dataset states 0 through 3.
    return card_type


def _valid_button_probabilities(value: object) -> bool:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        return False
    if len(value) != 4:
        return False

    total = 0.0
    for probability in value:
        if not _valid_probability(probability):
            return False
        total += float(probability)

    return math.isclose(total, 1.0, abs_tol=0.01)


def _card_id(card: object) -> int | None:
    return _int_attr(card, "id")


def _deck_id(card: object) -> int | None:
    current_deck_id = getattr(card, "current_deck_id", None)
    if callable(current_deck_id):
        try:
            value = current_deck_id()
            if isinstance(value, int):
                return value
        except Exception:
            logger.debug("failed to read current deck id for RWKV review input")

    return _int_attr(card, "did")


def _report_rwkv_review_replay_progress(
    progress_callback: RwkvStateCacheProgressCallback | None,
    *,
    label: str,
    replay_progress: RwkvWarmUpProgress,
    elapsed_seconds: float,
) -> None:
    total = replay_progress.total_reviews
    processed = min(replay_progress.processed_reviews, total)
    _report_rwkv_state_cache_progress(
        progress=progress_callback,
        label=_rwkv_replay_progress_label(
            label,
            replay_progress,
            elapsed_seconds=elapsed_seconds,
        ),
        value=processed,
        maximum=total,
    )


def _rwkv_replay_progress_label(
    label: str,
    replay_progress: RwkvWarmUpProgress,
    *,
    elapsed_seconds: float,
) -> str:
    total = max(replay_progress.total_reviews, 0)
    processed = min(max(replay_progress.processed_reviews, 0), total)
    parts = [
        f"{label}: {processed:,}/{total:,} reviews",
        f"elapsed: {_format_rwkv_progress_time(elapsed_seconds)}",
    ]
    if processed > 0:
        remaining = (
            0
            if processed >= total
            else elapsed_seconds * (total - processed) / processed
        )
        parts.append(f"remaining: {_format_rwkv_progress_time(remaining)}")
    return " | ".join(parts)


def _format_rwkv_progress_time(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def _report_rwkv_state_cache_progress(
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    value: int | None = None,
    maximum: int | None = None,
) -> None:
    if progress is not None:
        progress(label, value, maximum)


def _run_on_main(mw: object, callback: Callable[[], None]) -> None:
    in_main_thread = getattr(mw, "inMainThread", None)
    if callable(in_main_thread) and in_main_thread():
        callback()
        return

    taskman = getattr(mw, "taskman", None)
    run_on_main = getattr(taskman, "run_on_main", None)
    if callable(run_on_main):
        run_on_main(callback)
    else:
        callback()


def _current_deck_id(reviewer: object) -> int | None:
    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    decks = getattr(col, "decks", None)
    get_current_id = getattr(decks, "get_current_id", None)
    if not callable(get_current_id):
        return None

    try:
        deck_id = get_current_id()
    except Exception:
        logger.debug("failed to read current deck for RWKV queue ordering")
        return None

    return deck_id if isinstance(deck_id, int) else None


def _collection(reviewer: object) -> object | None:
    mw = getattr(reviewer, "mw", None)
    return getattr(mw, "col", None)


def _reviewer_scoped_to_collection(
    reviewer: object,
    collection: object | None,
) -> object:
    """Keep request construction pinned to the collection captured by async work."""

    if collection is None or _collection(reviewer) is collection:
        return reviewer

    original_mw = getattr(reviewer, "mw", None)
    scoped_reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=collection,
            reviewer=getattr(original_mw, "reviewer", None),
        )
    )
    answered_ids = getattr(reviewer, "_answeredIds", None)
    if isinstance(answered_ids, list):
        scoped_reviewer._answeredIds = answered_ids
    return scoped_reviewer


def _rwkv_collection_identity_is_current(
    *,
    collection_owner: object | None,
    collection: object | None,
    collection_backend: object | None,
) -> bool:
    if collection_owner is None:
        return True
    if getattr(collection_owner, "col", None) is not collection:
        return False
    if collection is None:
        return collection_backend is None
    return getattr(collection, "_backend", None) is collection_backend


def _stats_graph_elapsed_days_for_review_time(
    last_review_time: int | None,
    timing: object,
) -> int | None:
    next_day_at = getattr(timing, "next_day_at", None)
    if isinstance(last_review_time, int) and isinstance(next_day_at, int):
        return max(0, next_day_at - last_review_time) // 86_400

    return None


def _elapsed_seconds_since_review_time(last_review_time: object) -> int | None:
    if not isinstance(last_review_time, int) or isinstance(last_review_time, bool):
        return None

    now = int(time.time())
    return max(0, now - last_review_time)


def _card_for_id(reviewer: object, card_id: int) -> object | None:
    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        return None

    try:
        return get_card(card_id)
    except Exception:
        logger.debug("failed to load card for RWKV queue ordering: card_id=%s", card_id)
        return None


def _duration_millis(card: object, ease: int | None) -> int | None:
    if ease is None:
        return None

    time_taken = getattr(card, "time_taken", None)
    if not callable(time_taken):
        return None

    try:
        value = time_taken(capped=False)
    except TypeError:
        value = time_taken(False)
    except Exception:
        logger.debug("failed to read answer duration for RWKV review input")
        return None

    return value if isinstance(value, int) else None


def _day_offset(reviewer: object) -> int | None:
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    return days_elapsed if isinstance(days_elapsed, int) else None


def _elapsed_seconds_since_card_created(
    reviewer: object,
    card: object,
) -> int | None:
    card_id = _int_attr(card, "id")
    if card_id is None:
        return None

    timing = _timing_today(reviewer)
    return _elapsed_seconds_since_card_created_for_timing(timing, card_id)


def _elapsed_seconds_since_card_created_for_timing(
    timing: object,
    card_id: int,
) -> int | None:
    now = getattr(timing, "now", None)
    now_secs = now if isinstance(now, int) else int(time.time())
    return max(0, now_secs - card_id // 1000)


def _timing_today(reviewer: object) -> object | None:
    col = _collection(reviewer)
    sched = getattr(col, "sched", None)
    timing_today = getattr(sched, "_timing_today", None)
    if not callable(timing_today):
        return None

    try:
        return timing_today()
    except Exception:
        logger.debug("failed to read scheduler timing for RWKV review input")
        return None


def _current_scheduling_state(reviewer: object) -> SchedulingState | None:
    states = _scheduling_states(reviewer)
    current = getattr(states, "current", None)
    return current if isinstance(current, SchedulingState) else None


def _scheduling_states(reviewer: object) -> SchedulingStates | None:
    v3 = getattr(reviewer, "_v3", None)
    states = getattr(v3, "states", None)
    return states if isinstance(states, SchedulingStates) else None


def _scheduling_state_kinds(
    state: SchedulingState | None,
) -> tuple[str | None, str | None]:
    if state is None:
        return None, None

    state_kind = state.WhichOneof("kind")
    normal_state_kind = (
        state.normal.WhichOneof("kind") if state_kind == "normal" else None
    )
    return state_kind, normal_state_kind


def _scheduling_state_elapsed(
    state: SchedulingState | None,
) -> tuple[int | None, int | None]:
    if state is None or state.WhichOneof("kind") != "normal":
        return None, None

    normal_kind = state.normal.WhichOneof("kind")
    if normal_kind == "review":
        return state.normal.review.elapsed_days, None
    if normal_kind == "learning":
        return None, state.normal.learning.elapsed_secs
    if normal_kind == "relearning":
        return (
            state.normal.relearning.review.elapsed_days,
            state.normal.relearning.learning.elapsed_secs,
        )

    return None, None


def _int_attr(instance: object, attr: str) -> int | None:
    value = getattr(instance, attr, None)
    return value if isinstance(value, int) else None


def _chunks(items: Sequence[_T], size: int) -> Iterator[Sequence[_T]]:
    if size < 1:
        raise ValueError("chunk size must be positive")

    for offset in range(0, len(items), size):
        yield items[offset : offset + size]
