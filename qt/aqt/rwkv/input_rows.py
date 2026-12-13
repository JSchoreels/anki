# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Request and decode backend rows for queue and search inputs."""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Sequence
from functools import lru_cache
from typing import cast

from anki import scheduler_pb2
from aqt.rwkv import common, constants, presets, settings
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import RwkvReviewInputBatchBuild, RwkvReviewInputBatchCacheKey
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import RwkvReviewIdentity, RwkvReviewInput

_rwkv_review_input_batch_module_cache: OrderedDict[
    RwkvReviewInputBatchCacheKey, RwkvReviewInputBatchBuild
] = OrderedDict()


def _rwkv_review_input_rows_backend_response(
    backend: object,
    *,
    card_ids: Sequence[int],
    include_suspended_review: bool,
    include_new_cards: bool,
) -> object | None:
    get_rows_raw = getattr(backend, "rwkv_review_input_rows_for_cards_raw", None)
    if callable(get_rows_raw) and hasattr(
        scheduler_pb2,
        "RwkvReviewInputRowsForCardsRequest",
    ):
        try:
            request = scheduler_pb2.RwkvReviewInputRowsForCardsRequest(
                card_ids=card_ids,
                include_suspended_review=include_suspended_review,
                include_new_cards=include_new_cards,
            )
            raw = get_rows_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
            response.ParseFromString(raw)
            return response
        except Exception:
            logger.debug(
                "failed to load RWKV review input rows from backend",
                exc_info=True,
            )
            return None

    get_rows = getattr(backend, "rwkv_review_input_rows_for_cards", None)
    if not callable(get_rows):
        return None

    try:
        return get_rows(
            card_ids=card_ids,
            include_suspended_review=include_suspended_review,
            include_disabled_decks=False,
            include_new_cards=include_new_cards,
        )
    except Exception:
        logger.debug(
            "failed to load RWKV review input rows from backend",
            exc_info=True,
        )
        return None


def _rwkv_review_input_rows_for_search_backend_response(
    backend: object,
    *,
    search: str,
    include_suspended_review: bool,
    include_new_cards: bool = False,
    include_comparison_data: bool = False,
    include_disabled_decks: bool = False,
) -> object | None:
    get_rows_raw = getattr(backend, "rwkv_review_input_rows_for_search_raw", None)
    if callable(get_rows_raw) and hasattr(
        scheduler_pb2,
        "RwkvReviewInputRowsForSearchRequest",
    ):
        try:
            request = scheduler_pb2.RwkvReviewInputRowsForSearchRequest(
                search=search,
                include_suspended_review=include_suspended_review,
                include_new_cards=include_new_cards,
                include_comparison_data=include_comparison_data,
                include_disabled_decks=include_disabled_decks,
            )
            raw = get_rows_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
            response.ParseFromString(raw)
            return response
        except Exception:
            logger.debug(
                "failed to load RWKV review input rows for search from backend",
                exc_info=True,
            )
            return None

    get_rows = getattr(backend, "rwkv_review_input_rows_for_search", None)
    if not callable(get_rows):
        return None

    try:
        kwargs: dict[str, object] = dict(
            search=search,
            include_suspended_review=include_suspended_review,
            include_disabled_decks=include_disabled_decks,
        )
        if include_new_cards:
            kwargs["include_new_cards"] = True
        if include_comparison_data:
            kwargs["include_comparison_data"] = True
        return get_rows(**kwargs)
    except Exception:
        logger.debug(
            "failed to load RWKV review input rows for search from backend",
            exc_info=True,
        )
        return None


def _rwkv_review_input_rows_for_deck_review_queue_backend_response(
    backend: object,
    *,
    deck_id: int,
    include_new_cards: bool,
) -> object | None:
    get_rows_raw = getattr(
        backend,
        "rwkv_review_input_rows_for_deck_review_queue_raw",
        None,
    )
    if callable(get_rows_raw) and hasattr(
        scheduler_pb2,
        "RwkvReviewInputRowsForDeckReviewQueueRequest",
    ):
        try:
            request = scheduler_pb2.RwkvReviewInputRowsForDeckReviewQueueRequest(
                deck_id=deck_id,
                include_disabled_decks=True,
                include_new_cards=include_new_cards,
            )
            raw = get_rows_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
            response.ParseFromString(raw)
            return response
        except Exception:
            logger.debug(
                "failed to load RWKV review input rows for deck review queue from backend",
                exc_info=True,
            )
            return None

    get_rows = getattr(backend, "rwkv_review_input_rows_for_deck_review_queue", None)
    if not callable(get_rows):
        return None

    try:
        return get_rows(
            deck_id=deck_id,
            include_disabled_decks=True,
            include_new_cards=include_new_cards,
        )
    except Exception:
        logger.debug(
            "failed to load RWKV review input rows for deck review queue from backend",
            exc_info=True,
        )
        return None


def _rwkv_review_input_from_backend_row(row: object) -> RwkvReviewInput | None:
    card_id = _rwkv_backend_int(row, "card_id")
    if card_id is None:
        return None
    note_id = _rwkv_backend_int(row, "note_id")
    deck_id = _rwkv_backend_int(row, "deck_id")
    preset_id = _rwkv_backend_preset_id(row)
    target_retention = _rwkv_backend_probability(
        row,
        "target_retention",
        constants._RWKV_DEFAULT_TARGET_RETENTION,
    )
    state_kind = _rwkv_backend_non_empty_str(row, "current_state_kind")
    normal_state_kind = _rwkv_backend_non_empty_str(
        row,
        "current_normal_state_kind",
    )

    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=card_id,
            note_id=note_id,
            deck_id=deck_id,
            preset_id=preset_id,
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=common._rwkv_review_state_for_scheduling_state(
            state_kind=state_kind,
            normal_state_kind=normal_state_kind,
            card_type=_rwkv_backend_int(row, "card_type"),
        ),
        card_queue=_rwkv_backend_int(row, "card_queue"),
        card_due=_rwkv_backend_int(row, "card_due"),
        interval_days=_rwkv_backend_int(row, "interval_days"),
        ease_factor=_rwkv_backend_int(row, "ease_factor"),
        reps=_rwkv_backend_int(row, "reps"),
        lapses=_rwkv_backend_int(row, "lapses"),
        remaining_steps=_rwkv_backend_optional_int(row, "remaining_steps"),
        review_step_due_secs=_rwkv_backend_optional_int(row, "review_step_due_secs"),
        in_filtered_deck=_rwkv_backend_bool(row, "in_filtered_deck", False),
        day_offset=_rwkv_backend_int(row, "day_offset"),
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=_rwkv_backend_optional_int(row, "current_elapsed_days"),
        current_elapsed_seconds=_rwkv_backend_optional_int(
            row,
            "current_elapsed_seconds",
        ),
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=_rwkv_backend_bool(
            row,
            "enforce_grade_order",
            True,
        ),
    )


def _rwkv_backend_proto_target_retention(
    row: scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row,
) -> float:
    return (
        row.target_retention
        if _valid_probability(row.target_retention)
        else constants._RWKV_DEFAULT_TARGET_RETENTION
    )


def _rwkv_queue_input_from_proto_row(
    row: scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row,
    dynamic_target_retention: float | None,
) -> RwkvReviewInput:
    if row.HasField("current_elapsed_since_secs"):
        # The queue recalculates elapsed time from this timestamp after
        # preparation. Keep every other field in the cache key.
        static_row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row()
        static_row.CopyFrom(row)
        static_row.ClearField("current_elapsed_seconds")
        row = static_row
    return _cached_rwkv_queue_input(row.SerializeToString(), dynamic_target_retention)


@lru_cache(maxsize=constants._RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT)
def _cached_rwkv_queue_input(
    row_bytes: bytes, dynamic_target_retention: float | None
) -> RwkvReviewInput:
    row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row.FromString(row_bytes)
    return _rwkv_review_input_from_backend_proto_row(row, dynamic_target_retention)


def _rwkv_review_input_from_backend_proto_row(
    row: scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row,
    dynamic_target_retention: float | None = None,
) -> RwkvReviewInput:
    preset_id = presets._stable_preset_id(row.preset_id) if row.preset_id else None
    target_retention = _rwkv_backend_proto_target_retention(row)
    if dynamic_target_retention is not None and not math.isclose(
        target_retention, dynamic_target_retention, rel_tol=0.0, abs_tol=1e-6
    ):
        target_retention = dynamic_target_retention
    state_kind = row.current_state_kind or None
    normal_state_kind = row.current_normal_state_kind or None
    memory = row.fsrs_memory_state if row.HasField("fsrs_memory_state") else None
    stability = (
        memory.stability_internal
        if memory is not None and memory.HasField("stability_internal")
        else memory.stability
        if memory is not None
        else 0.0
    )
    fsrs_memory_state = (
        (
            float(stability),
            float(memory.difficulty),
            float(memory.stability_fast)
            if memory.HasField("stability_fast")
            else float(stability),
        )
        if memory is not None
        else None
    )

    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=row.card_id,
            note_id=row.note_id,
            deck_id=row.deck_id,
            preset_id=preset_id,
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=common._rwkv_review_state_for_scheduling_state(
            state_kind=state_kind,
            normal_state_kind=normal_state_kind,
            card_type=row.card_type,
        ),
        card_queue=row.card_queue,
        card_due=row.card_due,
        interval_days=row.interval_days,
        ease_factor=row.ease_factor,
        reps=row.reps,
        lapses=row.lapses,
        remaining_steps=row.remaining_steps
        if row.HasField("remaining_steps")
        else None,
        review_step_due_secs=row.review_step_due_secs
        if row.HasField("review_step_due_secs")
        else None,
        in_filtered_deck=row.in_filtered_deck,
        day_offset=row.day_offset,
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=(
            row.current_elapsed_days if row.HasField("current_elapsed_days") else None
        ),
        current_elapsed_seconds=(
            row.current_elapsed_seconds
            if row.HasField("current_elapsed_seconds")
            else None
        ),
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=_rwkv_backend_bool(
            row,
            "enforce_grade_order",
            True,
        ),
        fsrs_memory_state=fsrs_memory_state,
        fsrs_parameters=tuple(row.fsrs_parameters),
        fsrs_historical_retention=(
            row.fsrs_historical_retention
            if row.HasField("fsrs_historical_retention")
            else None
        ),
    )


def _rwkv_backend_preset_id(row: object) -> int | None:
    preset_id = _rwkv_backend_non_empty_str(row, "preset_id")
    return presets._stable_preset_id(preset_id) if preset_id is not None else None


def _rwkv_backend_row_batch_size(row: object) -> int:
    batch_size = _rwkv_backend_int(row, "batch_size")
    return (
        batch_size
        if batch_size is not None and settings._valid_rwkv_review_batch_size(batch_size)
        else constants._DEFAULT_RWKV_REVIEW_BATCH_SIZE
    )


def _rwkv_backend_probability(row: object, name: str, default: float) -> float:
    value = getattr(row, name, None)
    return cast(float, value) if _valid_probability(value) else default


def _rwkv_backend_bool(row: object, name: str, default: bool) -> bool:
    has_field = getattr(row, "HasField", None)
    if callable(has_field):
        try:
            if not has_field(name):
                return default
        except ValueError:
            pass
    value = getattr(row, name, None)
    return value if isinstance(value, bool) else default


def _rwkv_backend_uint(row: object, name: str) -> int:
    value = _rwkv_backend_int(row, name)
    return value if value is not None and value >= 0 else 0


def _rwkv_backend_int(row: object, name: str) -> int | None:
    value = getattr(row, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rwkv_backend_optional_int(row: object, name: str) -> int | None:
    has_field = getattr(row, "HasField", None)
    if callable(has_field):
        try:
            if not has_field(name):
                return None
        except ValueError:
            pass
    return _rwkv_backend_int(row, name)


def _rwkv_backend_non_empty_str(row: object, name: str) -> str | None:
    value = getattr(row, name, None)
    return value if isinstance(value, str) and value else None
