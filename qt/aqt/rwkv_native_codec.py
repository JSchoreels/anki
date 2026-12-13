# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Pack RWKV native requests and decode prediction rows."""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence
from typing import cast

from aqt.rwkv_history_rows import NativeReviewInputs
from aqt.rwkv_types import (
    RwkvBackendCacheSnapshot,
    RwkvButtonProbabilities,
    RwkvIntervalOverride,
    RwkvReviewInput,
    RwkvReviewPredictionRequest,
)

# Version 3 rows end with the show time (presence bit 13) for models with
# session inputs (SM179); the native runtime still reads version 2.
_PACKED_PREDICTION_REQUEST_MAGIC = b"ARWKVPR3"
_PACKED_WARM_UP_REVIEW_MAGIC = b"ARWKVWU3"
_PACKED_PREDICTION_REQUEST_HEADER = struct.Struct("<8sI")
_PACKED_PREDICTION_REQUEST_ROW = struct.Struct("<IqqqqBBqqqqqffffBq")
_PACKED_SHOW_MILLIS_PRESENT = 1 << 13


def _review_input_row(
    review_input: RwkvReviewInput,
) -> tuple[
    int,
    int | None,
    int | None,
    int | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
]:
    identity = review_input.identity
    return (
        identity.card_id,
        identity.note_id,
        identity.deck_id,
        identity.preset_id,
        review_input.is_query,
        review_input.ease,
        review_input.duration_millis,
        review_input.card_type,
        review_input.day_offset,
        review_input.current_elapsed_days,
        review_input.current_elapsed_seconds,
        *review_input.target_retentions,
        review_input.enforce_grade_order,
    )


def _workload_input_row(
    review_input: RwkvReviewInput,
) -> tuple[
    int,
    int | None,
    int | None,
    int | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
]:
    return (
        *_review_input_row(review_input),
        review_input.interval_days,
        review_input.ease_factor,
        review_input.reps,
        review_input.lapses,
    )


def _workload_snapshot(
    snapshot: RwkvBackendCacheSnapshot,
) -> tuple[
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    bytes | None,
    bytes | None,
]:
    return (
        sorted(snapshot.card_states.items()),
        sorted(snapshot.note_states.items()),
        sorted(snapshot.deck_states.items()),
        sorted(snapshot.preset_states.items()),
        snapshot.global_state,
        snapshot.runtime_state,
    )


def _workload_snapshot_for_review_inputs(
    snapshot: RwkvBackendCacheSnapshot,
    review_inputs: Sequence[RwkvReviewInput],
) -> tuple[
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    bytes | None,
    bytes | None,
]:
    card_ids = {review_input.identity.card_id for review_input in review_inputs}
    note_ids = {
        note_id
        for review_input in review_inputs
        if (note_id := review_input.identity.note_id) is not None
    }
    deck_ids = {
        deck_id
        for review_input in review_inputs
        if (deck_id := review_input.identity.deck_id) is not None
    }
    preset_ids = {
        preset_id
        for review_input in review_inputs
        if (preset_id := review_input.identity.preset_id) is not None
    }
    return (
        _selected_state_items(snapshot.card_states, card_ids),
        _selected_state_items(snapshot.note_states, note_ids),
        _selected_state_items(snapshot.deck_states, deck_ids),
        _selected_state_items(snapshot.preset_states, preset_ids),
        snapshot.global_state,
        snapshot.runtime_state,
    )


def _selected_state_items(
    states: dict[int, bytes],
    selected_ids: set[int],
) -> list[tuple[int, bytes]]:
    return [
        (state_id, states[state_id])
        for state_id in sorted(selected_ids)
        if state_id in states
    ]


def _workload_bucket_probabilities(
    review_model: object,
) -> list[tuple[int, float, float, float, float]]:
    probabilities = getattr(review_model, "bucket_probabilities")
    return [
        (int(bucket), float(again), float(hard), float(good), float(easy))
        for bucket, (again, hard, good, easy) in sorted(probabilities.items())
    ]


def _prediction_request_row(
    request: RwkvReviewPredictionRequest,
) -> tuple[
    int,
    int | None,
    int | None,
    int | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
    bytes | None,
    bytes | None,
    bytes | None,
    bytes | None,
    bytes | None,
]:
    return (
        *_review_input_row(request.review_input),
        _state_bytes(request.card_state),
        _state_bytes(request.note_state),
        _state_bytes(request.deck_state),
        _state_bytes(request.preset_state),
        _state_bytes(request.global_state),
    )


def _packed_prediction_requests(
    requests: Sequence[RwkvReviewPredictionRequest],
) -> tuple[
    bytes,
    tuple[
        list[bytes | None],
        list[bytes | None],
        list[bytes | None],
        list[bytes | None],
        list[bytes | None],
    ],
]:
    payload = bytearray(
        _PACKED_PREDICTION_REQUEST_HEADER.pack(
            _PACKED_PREDICTION_REQUEST_MAGIC,
            len(requests),
        )
    )
    card_states: list[bytes | None] = []
    note_states: list[bytes | None] = []
    deck_states: list[bytes | None] = []
    preset_states: list[bytes | None] = []
    global_states: list[bytes | None] = []

    for request in requests:
        payload.extend(_packed_review_input_row(request.review_input))

        card_states.append(_state_bytes(request.card_state))
        note_states.append(_state_bytes(request.note_state))
        deck_states.append(_state_bytes(request.deck_state))
        preset_states.append(_state_bytes(request.preset_state))
        global_states.append(_state_bytes(request.global_state))

    return (
        bytes(payload),
        (card_states, note_states, deck_states, preset_states, global_states),
    )


def _packed_review_input_row(
    review_input: RwkvReviewInput,
    *,
    query_day: int | None = None,
) -> bytes:
    identity = review_input.identity
    presence = 0

    def optional_i64(value: int | None, bit: int) -> int:
        nonlocal presence
        if value is None:
            return 0
        presence |= 1 << bit
        return int(value)

    def optional_f32(value: float | None, bit: int) -> float:
        nonlocal presence
        if value is None:
            return 0.0
        presence |= 1 << bit
        return float(value)

    note_id = optional_i64(identity.note_id, 0)
    deck_id = optional_i64(identity.deck_id, 1)
    preset_id = optional_i64(identity.preset_id, 2)
    if query_day is None:
        is_query = review_input.is_query
        ease_value = review_input.ease
        duration_millis_value = review_input.duration_millis
        day_offset_value = review_input.day_offset
        current_elapsed_days_value = review_input.current_elapsed_days
        current_elapsed_seconds_value = review_input.current_elapsed_seconds
        show_millis_value = review_input.show_millis
    else:
        if review_input.day_offset is None:
            raise ValueError("RWKV Memorised query input has no review day")
        elapsed_days = max(0, query_day - review_input.day_offset)
        is_query = True
        ease_value = None
        duration_millis_value = None
        day_offset_value = query_day
        current_elapsed_days_value = elapsed_days
        current_elapsed_seconds_value = elapsed_days * 86_400
        # A hypothetical query on a scheduler day has no show time of its own.
        show_millis_value = None

    ease = optional_i64(ease_value, 3)
    duration_millis = optional_i64(duration_millis_value, 4)
    card_type = optional_i64(review_input.card_type, 5)
    day_offset = optional_i64(day_offset_value, 6)
    current_elapsed_days = optional_i64(current_elapsed_days_value, 7)
    current_elapsed_seconds = optional_i64(current_elapsed_seconds_value, 8)
    target_retention_again = optional_f32(review_input.target_retentions[0], 9)
    target_retention_hard = optional_f32(review_input.target_retentions[1], 10)
    target_retention_good = optional_f32(review_input.target_retentions[2], 11)
    target_retention_easy = optional_f32(review_input.target_retentions[3], 12)
    show_millis = optional_i64(show_millis_value, 13)

    return _PACKED_PREDICTION_REQUEST_ROW.pack(
        presence,
        identity.card_id,
        note_id,
        deck_id,
        preset_id,
        1 if is_query else 0,
        ease,
        duration_millis,
        card_type,
        day_offset,
        current_elapsed_days,
        current_elapsed_seconds,
        target_retention_again,
        target_retention_hard,
        target_retention_good,
        target_retention_easy,
        1 if review_input.enforce_grade_order else 0,
        show_millis,
    )


def _packed_warm_up_reviews(reviews: Sequence[RwkvReviewInput]) -> bytes:
    payload = bytearray(
        _PACKED_PREDICTION_REQUEST_HEADER.pack(
            _PACKED_WARM_UP_REVIEW_MAGIC,
            len(reviews),
        )
    )
    if isinstance(reviews, NativeReviewInputs):
        # Canonical answers carry every optional integer (bits 0–8), including
        # the -1 elapsed sentinel for a first review, no retention targets,
        # and the show time Rust computed from the revlog (bit 13).
        pack = _PACKED_PREDICTION_REQUEST_ROW.pack
        presence = 0x1FF | _PACKED_SHOW_MILLIS_PRESENT
        for row in reviews.rows:
            payload.extend(
                pack(
                    presence,
                    row.card_id,
                    row.note_id,
                    row.deck_id,
                    row.preset_id,
                    False,
                    row.ease,
                    row.duration_millis,
                    row.card_type,
                    row.day_offset,
                    row.elapsed_days,
                    row.elapsed_seconds,
                    0.0,
                    0.0,
                    0.0,
                    0.0,
                    True,
                    row.show_millis,
                )
            )
    else:
        for review_input in reviews:
            payload.extend(_packed_review_input_row(review_input))
    return bytes(payload)


def _packed_memorised_query_inputs(
    review_inputs: Sequence[RwkvReviewInput],
    *,
    day: int,
) -> bytes:
    payload = bytearray(
        _PACKED_PREDICTION_REQUEST_HEADER.pack(
            _PACKED_WARM_UP_REVIEW_MAGIC,
            len(review_inputs),
        )
    )
    for review_input in review_inputs:
        payload.extend(_packed_review_input_row(review_input, query_day=day))
    return bytes(payload)


def _rust_prediction_row(request: RwkvReviewPredictionRequest) -> tuple:
    review_input = request.review_input
    return (
        review_input.identity.card_id,
        review_input.identity.note_id,
        review_input.identity.deck_id,
        review_input.identity.preset_id,
        review_input.is_query,
        review_input.ease,
        review_input.duration_millis,
        review_input.card_type,
        review_input.day_offset,
        review_input.current_elapsed_days,
        review_input.current_elapsed_seconds,
        *review_input.target_retentions,
        review_input.enforce_grade_order,
        _state_bytes(request.card_state),
        _state_bytes(request.note_state),
        _state_bytes(request.deck_state),
        _state_bytes(request.preset_state),
        _state_bytes(request.global_state),
    )


def _state_bytes(state: object | None) -> bytes | None:
    if state is None:
        return None
    if isinstance(state, bytes):
        return state
    raise TypeError("RWKV Rust state must be bytes")


def _whole_interval(value: float | None) -> int | None:
    return None if value is None else max(1, math.ceil(value))


def _unrounded_interval_override_from_tuple(values: object) -> RwkvIntervalOverride:
    if not isinstance(values, tuple) or len(values) != 4:
        return RwkvIntervalOverride()

    return RwkvIntervalOverride(
        again=_optional_unrounded_interval(values[0]),
        hard=_optional_unrounded_interval(values[1]),
        good=_optional_unrounded_interval(values[2]),
        easy=_optional_unrounded_interval(values[3]),
    )


def _optional_unrounded_interval(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _button_probabilities_from_tuple(
    values: object,
) -> RwkvButtonProbabilities | None:
    if not isinstance(values, tuple) or len(values) != 4:
        return None

    probabilities = []
    for value in values:
        if not isinstance(value, int | float) or isinstance(value, bool):
            return None
        probabilities.append(float(value))

    return cast(RwkvButtonProbabilities, tuple(probabilities))


def _optional_interval(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
