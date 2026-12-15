# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build live review inputs and apply predictions to scheduling states."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, cast

from anki import scheduler_pb2
from anki.consts import QUEUE_TYPE_DAY_LEARN_RELEARN, QUEUE_TYPE_LRN, QUEUE_TYPE_REV
from anki.scheduler.v3 import SchedulingState, SchedulingStates
from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    common,
    constants,
    presets,
    queue_context,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    _RwkvAnswerPresetOverride,
    _RwkvPendingAnswerState,
    _RwkvSyntheticAnswerState,
)
from aqt.rwkv_cache_codec import _int_value
from aqt.rwkv_history_rows import _historical_review_day_offset
from aqt.rwkv_recall import (
    _has_interval_overrides,
    _valid_probability,
    _validated_interval,
    _validated_unrounded_interval,
    _whole_days,
)
from aqt.rwkv_types import (
    RwkvIntervalOverride,
    RwkvReviewerPrediction,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewState,
)


def update_reviewer_scheduling_states(
    states: SchedulingStates,
    reviewer: object,
    card: object,
) -> SchedulingStates:
    """Apply desktop RWKV predictions before answer buttons are rendered."""

    with rwkv_trace.span(
        "scheduling_states",
        card_id=common._card_id(card),
        gen=backend_access._reviewer_backend_state_generation(),
        uncached_requests=0,
    ):
        return _update_reviewer_scheduling_states(states, reviewer, card)


def _update_reviewer_scheduling_states(
    states: SchedulingStates,
    reviewer: object,
    card: object,
) -> SchedulingStates:

    # A card may be presented again after answering or undoing it. A redraw of
    # the same presentation, however, can retain its already-rendered states.
    if _current_reviewer_prediction(reviewer, card) is None and hasattr(
        reviewer, constants._REVIEWER_PREDICTION_ATTR
    ):
        delattr(reviewer, constants._REVIEWER_PREDICTION_ATTR)

    backend = runtime_state._reviewer_backend
    if backend is None:
        return states

    try:
        curve_enabled = settings.rwkv_review_enabled(reviewer, card)
        review_active = settings.rwkv_review_active(reviewer, card)
        if review_active and not backend_access._reviewer_backend_ready_for_review(
            reviewer
        ):
            logger.debug(
                "RWKV scheduling prediction skipped: resident state unavailable"
            )
            return states

        with backend_access._try_reviewer_backend_prediction_access(
            expected_backend=backend,
        ) as current_backend:
            if current_backend is None:
                logger.debug("RWKV scheduling prediction skipped: backend busy")
                return states
            if review_active and not backend_access._reviewer_backend_warmed_up(
                reviewer
            ):
                logger.debug(
                    "RWKV scheduling prediction skipped: state changed before access"
                )
                return states
            state_generation = backend_access._reviewer_backend_state_generation(
                current_backend
            )
            if curve_enabled:
                predict_curve = getattr(
                    current_backend,
                    "predict_review_curve",
                    None,
                )
                predict_curve_uncached = getattr(
                    current_backend,
                    "predict_review_uncached",
                    None,
                )
                prediction = (
                    predict_curve(reviewer=reviewer, card=card)
                    if callable(predict_curve)
                    else (
                        predict_curve_uncached(reviewer=reviewer, card=card)
                        if callable(predict_curve_uncached)
                        else current_backend.predict_review(
                            reviewer=reviewer,
                            card=card,
                        )
                    )
                )
            else:
                predict_retrievability = getattr(
                    current_backend,
                    "predict_review_retrievability",
                    None,
                )
                prediction = (
                    predict_retrievability(reviewer=reviewer, card=card)
                    if callable(predict_retrievability)
                    else current_backend.predict_review(reviewer=reviewer, card=card)
                )
            if prediction is None:
                return states

            with runtime_state.lifecycle.lock:
                if (
                    runtime_state._reviewer_backend is not current_backend
                    or backend_access._reviewer_backend_state_generation(
                        current_backend
                    )
                    != state_generation
                    or review_active
                    and not backend_access._reviewer_backend_warmed_up(reviewer)
                ):
                    logger.debug(
                        "RWKV scheduling prediction discarded: backend state changed"
                    )
                    return states
                _validate_prediction(prediction)
                has_interval_overrides = _has_interval_overrides(
                    prediction.interval_overrides
                )
                updated_states = states
                if curve_enabled and has_interval_overrides:
                    updated_states = rwkv_curve_scheduling_states(
                        reviewer,
                        card,
                        states,
                        prediction.interval_overrides,
                        prediction.s90_overrides,
                    )
                _store_reviewer_prediction(
                    reviewer,
                    card,
                    prediction,
                    review_enabled=review_active,
                    interval_override_used=curve_enabled and has_interval_overrides,
                )
                return updated_states
    except Exception:
        logger.exception("RWKV scheduling prediction failed")

    return states


def rwkv_review_identity(
    reviewer: object,
    card: object,
) -> RwkvReviewIdentity | None:
    card_id = common._int_attr(card, "id")
    if card_id is None:
        return None
    deck_id = common._deck_id(card)

    return RwkvReviewIdentity(
        card_id=card_id,
        note_id=common._int_attr(card, "nid"),
        deck_id=deck_id,
        preset_id=presets._preset_id(reviewer, card_id, deck_id),
    )


def _reviewer_show_millis(
    reviewer: object, card: object, *, answered_ease: int | None = None
) -> int | None:
    """Keep the original presentation's clock through the answer callback."""
    if answered_ease is not None:
        pending = getattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
        if (
            isinstance(pending, _RwkvPendingAnswerState)
            and pending.card_id == common._card_id(card)
            and pending.ease == answered_ease
        ):
            return pending.question_shown_millis
    if getattr(reviewer, "card", None) is not card:
        return None
    started = getattr(card, "timer_started", None)
    if (
        isinstance(started, (int, float))
        and not isinstance(started, bool)
        and math.isfinite(started)
        and started > 0
    ):
        return int(started * 1000)
    return None


def rwkv_review_input(
    *,
    reviewer: object,
    card: object,
    identity: RwkvReviewIdentity,
    ease: int | None,
    _use_pending_answer: bool = True,
) -> RwkvReviewInput:
    override = getattr(reviewer, constants._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR, None)
    if (
        ease is None
        or not isinstance(override, _RwkvAnswerPresetOverride)
        or override.card_id != identity.card_id
        or override.ease != ease
    ):
        override = None

    pending = getattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
    if (
        _use_pending_answer
        and ease is not None
        and isinstance(pending, _RwkvPendingAnswerState)
        and pending.card_id == identity.card_id
        and pending.ease == ease
    ):
        if override is not None:
            return replace(
                pending.review_input,
                identity=replace(
                    pending.review_input.identity, preset_id=override.preset_id
                ),
            )
        return pending.review_input

    if override is not None:
        identity = replace(identity, preset_id=override.preset_id)

    show_millis = _reviewer_show_millis(reviewer, card) if ease is None else None
    current_state = common._current_scheduling_state(reviewer)
    state_kind, normal_state_kind = common._scheduling_state_kinds(current_state)
    elapsed_days, elapsed_seconds = common._scheduling_state_elapsed(current_state)
    deck_config = settings._rwkv_review_active_deck_config(reviewer, card)
    if (
        normal_state_kind == "new"
        and elapsed_seconds is None
        and isinstance(deck_config, dict)
        and settings._rwkv_review_first_review_elapsed_from_card_creation(deck_config)
    ):
        elapsed_seconds = (
            max(0, show_millis // 1000 - identity.card_id // 1000)
            if show_millis is not None
            else common._elapsed_seconds_since_card_created(reviewer, card)
        )
        elapsed_days = (
            elapsed_seconds // 86_400 if elapsed_seconds is not None else None
        )

    base_review_state = common._rwkv_review_state_for_scheduling_state(
        state_kind=state_kind,
        normal_state_kind=normal_state_kind,
        card_type=common._int_attr(card, "type"),
    )
    review_state = base_review_state
    if isinstance(deck_config, dict):
        review_state = _rwkv_review_state_for_live_context(
            reviewer,
            card,
            base_review_state=base_review_state,
        )

    if review_state in (
        int(RwkvReviewState.LEARNING),
        int(RwkvReviewState.REVIEW),
        int(RwkvReviewState.RELEARNING),
        int(RwkvReviewState.FILTERED),
    ):
        elapsed_days, elapsed_seconds = _elapsed_since_card_last_review(
            reviewer,
            card,
            show_millis=show_millis,
        )

    if review_state != base_review_state:
        state_kind, normal_state_kind = _rwkv_review_state_kinds(review_state)
    card_queue = common._int_attr(card, "queue")
    if ease is not None or review_state != base_review_state:
        card_queue = _rwkv_review_queue_for_state(review_state, card_queue)

    return RwkvReviewInput(
        identity=identity,
        is_query=ease is None,
        ease=ease,
        duration_millis=common._duration_millis(card, ease),
        show_millis=show_millis,
        card_type=review_state,
        card_queue=card_queue,
        card_due=common._int_attr(card, "due"),
        interval_days=common._int_attr(card, "ivl"),
        ease_factor=common._int_attr(card, "factor"),
        reps=common._int_attr(card, "reps"),
        lapses=common._int_attr(card, "lapses"),
        day_offset=common._day_offset(reviewer),
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
        target_retentions=_rwkv_target_retentions(
            reviewer=reviewer,
            card=card,
            states=common._scheduling_states(reviewer),
            apply_grade_rules=(
                ease is None
                and isinstance(deck_config, dict)
                and settings._rwkv_review_config_enabled(deck_config)
            ),
        ),
        enforce_grade_order=(
            not isinstance(deck_config, dict)
            or settings._rwkv_review_enforce_grade_order_config(deck_config)
        ),
    )


def _rwkv_review_state_for_live_context(
    reviewer: object,
    card: object,
    *,
    base_review_state: int | None,
    answered_at_millis: int | None = None,
) -> int | None:
    if base_review_state != int(RwkvReviewState.REVIEW):
        return base_review_state

    card_id = common._card_id(card)
    previous = (
        _latest_eligible_review_for_card(reviewer, card_id)
        if card_id is not None
        else None
    )
    if previous is None:
        return base_review_state
    previous_id, previous_ease, previous_kind = previous
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(days_elapsed, int) or not isinstance(next_day_at, int):
        return base_review_state

    if answered_at_millis is None or answered_at_millis <= 0:
        now = getattr(timing, "now", None)
        answered_at_millis = (
            now * 1000 if isinstance(now, int) else int(time.time() * 1000)
        )
    if _historical_review_day_offset(
        previous_id,
        days_elapsed=days_elapsed,
        next_day_at=next_day_at,
    ) != _historical_review_day_offset(
        answered_at_millis,
        days_elapsed=days_elapsed,
        next_day_at=next_day_at,
    ):
        return base_review_state

    if previous_kind == 1:
        return int(
            RwkvReviewState.RELEARNING
            if previous_ease == 1
            else RwkvReviewState.FILTERED
        )
    if previous_kind == 2:
        return int(
            RwkvReviewState.RELEARNING
            if previous_ease in (1, 2)
            else RwkvReviewState.FILTERED
        )
    if previous_kind == 0:
        return int(RwkvReviewState.FILTERED)
    if previous_kind == 3:
        synthetic_states = getattr(
            reviewer,
            constants._REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
            None,
        )
        synthetic = (
            synthetic_states.get(card_id)
            if isinstance(synthetic_states, dict)
            else None
        )
        if (
            isinstance(synthetic, _RwkvSyntheticAnswerState)
            and synthetic.review_state == int(RwkvReviewState.FILTERED)
            and abs(synthetic.answered_at_millis - previous_id) <= 1_000
        ):
            return int(RwkvReviewState.FILTERED)
    return base_review_state


def _latest_eligible_review_for_card(
    reviewer: object,
    card_id: int,
) -> tuple[int, int, int] | None:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    first = getattr(db, "first", None)
    if not callable(first):
        return None

    try:
        row = first(
            f"""
select id, ease, type
from revlog
where cid = ?1
  and {review_history._rwkv_historical_answer_sql_condition()}
  and id > {review_history._last_forget_sql("?2")}
  and id > coalesce((select {review_history._rwkv_history_reset_after_sql()} from cards c where c.id = ?1), 0)
order by id desc
limit 1
""",
            card_id,
            card_id,
        )
    except Exception:
        logger.debug("failed to load latest eligible RWKV review for card %s", card_id)
        return None
    if not isinstance(row, Sequence) or len(row) != 3:
        return None
    review_id, ease, review_kind = row
    if not all(isinstance(value, int) for value in row):
        return None
    return review_id, ease, review_kind


def _rwkv_review_state_kinds(review_state: int | None) -> tuple[str | None, str | None]:
    if review_state == int(RwkvReviewState.LEARN_START):
        return "normal", "new"
    if review_state == int(RwkvReviewState.LEARNING):
        return "normal", "learning"
    if review_state == int(RwkvReviewState.REVIEW):
        return "normal", "review"
    if review_state == int(RwkvReviewState.RELEARNING):
        return "normal", "relearning"
    if review_state == int(RwkvReviewState.FILTERED):
        return "filtered", None
    return None, None


def _rwkv_review_queue_for_state(
    review_state: int | None,
    fallback: int | None,
) -> int | None:
    if review_state in (
        int(RwkvReviewState.LEARN_START),
        int(RwkvReviewState.LEARNING),
    ):
        return int(QUEUE_TYPE_LRN)
    if review_state == int(RwkvReviewState.RELEARNING):
        return int(QUEUE_TYPE_DAY_LEARN_RELEARN)
    if review_state in (
        int(RwkvReviewState.REVIEW),
        int(RwkvReviewState.FILTERED),
    ):
        return int(QUEUE_TYPE_REV)
    return fallback


def _rwkv_raw_review_kind(review_state: int | None) -> int | None:
    if review_state in (
        int(RwkvReviewState.LEARN_START),
        int(RwkvReviewState.LEARNING),
    ):
        return 0
    if review_state == int(RwkvReviewState.REVIEW):
        return 1
    if review_state == int(RwkvReviewState.RELEARNING):
        return 2
    if review_state == int(RwkvReviewState.FILTERED):
        return 3
    return None


def _rwkv_answer_input(
    reviewer: object,
    card: object,
    ease: int,
) -> RwkvReviewInput | None:
    return _review_input_for_card(reviewer, card, ease=ease)


def _review_input_for_card(
    reviewer: object,
    card: object,
    *,
    ease: int | None = None,
) -> RwkvReviewInput | None:
    """Resolve the live card once for a prediction or an answer."""
    identity = rwkv_review_identity(reviewer, card)
    if identity is None:
        return None
    return rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=ease,
    )


def _rwkv_target_retentions(
    *,
    reviewer: object,
    card: object,
    states: SchedulingStates | None,
    apply_grade_rules: bool,
) -> tuple[float | None, float | None, float | None, float | None]:
    desired_retention = _rwkv_base_target_retention(reviewer, card)
    retentions: tuple[float, ...] = (desired_retention,) * 4
    if states is not None and getattr(
        states, "dynamic_desired_retention_enabled", False
    ):
        dynamic_retentions = tuple(
            value
            for value in getattr(states, "dynamic_desired_retentions", [])
            if _valid_probability(value)
        )
        if len(dynamic_retentions) == 4:
            retentions = dynamic_retentions

    if apply_grade_rules:
        grade_retentions = _rwkv_grade_retentions(desired_retention)
        retentions = tuple(
            grade_retentions.get(grade, retention)
            for grade, retention in zip(
                constants._RWKV_RATING_FIELDS, retentions, strict=True
            )
        )
    return cast(tuple[float, float, float, float], retentions)


def _rwkv_base_target_retention(reviewer: object, card: object) -> float:
    desired_retention = _reviewer_desired_retention_override(reviewer)
    if desired_retention is None:
        desired_retention = _desired_retention_for_card(reviewer, card)
    if desired_retention is None:
        desired_retention = constants._RWKV_DEFAULT_TARGET_RETENTION
    return desired_retention


def _rwkv_grade_retentions(desired_retention: float) -> dict[str, float]:
    resolver = queue_context._dynamic_desired_retention_api_function(
        "review_grade_retentions"
    )
    if resolver is None:
        return {}
    resolved = resolver(current_desired_retention=desired_retention)
    if not isinstance(resolved, Mapping):
        return {}
    return {
        grade: float(value)
        for grade in constants._RWKV_RATING_FIELDS
        if _valid_probability(value := resolved.get(grade))
    }


def current_reviewer_curve_grade_retentions(
    reviewer: object, card: object
) -> dict[str, float] | None:
    """Return grade targets used for the current Curve prediction, if applied."""
    prediction = _current_reviewer_prediction(reviewer, card)
    if (
        prediction is None
        or not prediction.interval_override_used
        or not settings.rwkv_review_enabled(reviewer, card)
    ):
        return None
    return _rwkv_grade_retentions(_rwkv_base_target_retention(reviewer, card))


def _reviewer_desired_retention_override(reviewer: object) -> float | None:
    value = getattr(reviewer, "_desired_retention_override", None)
    return value if _valid_probability(value) else None


def _desired_retention_for_card(reviewer: object, card: object) -> float | None:
    card_id = common._card_id(card)
    if card_id is not None:
        mw = getattr(reviewer, "mw", None)
        col = getattr(mw, "col", None)
        fsrs_preset_for_card = getattr(col, "fsrs_preset_for_card", None)
        if callable(fsrs_preset_for_card):
            try:
                value = getattr(
                    fsrs_preset_for_card(card_id), "desired_retention", None
                )
            except Exception:
                logger.debug("failed to read FSRS preset desired retention for RWKV")
            else:
                if _valid_probability(value):
                    return cast(float, value)

    deck_config = settings._deck_config_for_deck_id(reviewer, common._deck_id(card))
    if isinstance(deck_config, dict):
        value = deck_config.get(
            "desiredRetention", deck_config.get("desired_retention")
        )
        if _valid_probability(value):
            return cast(float, value)

    return None


def rwkv_curve_scheduling_states(
    reviewer: object,
    card: object,
    states: SchedulingStates,
    overrides: RwkvIntervalOverride,
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride(),
) -> SchedulingStates:
    """Build answer states from RWKV-Curve's unrounded intervals."""

    backend = getattr(common._collection(reviewer), "_backend", None)
    build = getattr(backend, "scheduling_states_with_intervals", None)
    card_id = common._card_id(card)
    if not callable(build) or card_id is None:
        whole_days = RwkvIntervalOverride(
            **{
                rating: _whole_days(getattr(overrides, rating))
                for rating in constants._RWKV_RATING_FIELDS
            }
        )
        return apply_review_interval_overrides(states, whole_days, s90_overrides)

    request = scheduler_pb2.SchedulingStatesWithIntervalsRequest(card_id=card_id)
    for rating in constants._RWKV_RATING_FIELDS:
        interval = getattr(overrides, rating)
        if interval is not None:
            setattr(request, rating, _validated_unrounded_interval(interval))
    rebuilt = apply_review_s90_overrides(build(request), overrides, s90_overrides)
    # Only the choices may change. The new snapshot lacks the reviewer's
    # custom data and can have a later elapsed time on relearning cards.
    rebuilt.current.CopyFrom(states.current)
    return rebuilt


def apply_review_s90_overrides(
    states: SchedulingStates,
    overrides: RwkvIntervalOverride,
    s90_overrides: RwkvIntervalOverride,
) -> SchedulingStates:
    updated_states = SchedulingStates()
    updated_states.CopyFrom(states)
    for rating in constants._RWKV_RATING_FIELDS:
        if getattr(overrides, rating) is None:
            continue
        s90 = getattr(s90_overrides, rating)
        if s90 is not None:
            _set_review_s90_if_present(
                getattr(updated_states, rating),
                _validated_unrounded_interval(s90),
            )
    return updated_states


def apply_review_interval_overrides(
    states: SchedulingStates,
    overrides: RwkvIntervalOverride,
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride(),
) -> SchedulingStates:
    """Apply RWKV day intervals to review answers without mutating input states."""

    updated_states = SchedulingStates()
    updated_states.CopyFrom(states)

    for rating, interval in (
        ("again", overrides.again),
        ("hard", overrides.hard),
        ("good", overrides.good),
        ("easy", overrides.easy),
    ):
        if interval is None:
            continue
        whole_days = _whole_days(interval)
        assert whole_days is not None
        _set_review_interval_if_present(
            getattr(updated_states, rating),
            whole_days,
        )
        s90 = getattr(s90_overrides, rating)
        if s90 is not None:
            _set_review_s90_if_present(
                getattr(updated_states, rating),
                _validated_unrounded_interval(s90),
            )

    return updated_states


def _validate_prediction(prediction: RwkvReviewPrediction) -> None:
    if prediction.retrievability is not None and not _valid_probability(
        prediction.retrievability
    ):
        raise ValueError("retrievability must be between 0 and 1")
    if prediction.curve_retrievability is not None and not _valid_probability(
        prediction.curve_retrievability
    ):
        raise ValueError("curve retrievability must be between 0 and 1")
    if (
        prediction.button_probabilities is not None
        and not common._valid_button_probabilities(prediction.button_probabilities)
    ):
        raise ValueError("button probabilities must be four values between 0 and 1")
    if prediction.current_interval is not None:
        _validated_interval(prediction.current_interval)
    if prediction.current_s90 is not None:
        _validated_unrounded_interval(prediction.current_s90)
    for rating in constants._RWKV_RATING_FIELDS:
        interval = getattr(prediction.interval_overrides, rating)
        if interval is not None:
            _validated_unrounded_interval(interval)
        s90 = getattr(prediction.s90_overrides, rating)
        if s90 is not None:
            _validated_unrounded_interval(s90)


def _store_reviewer_prediction(
    reviewer: object,
    card: object,
    prediction: RwkvReviewPrediction,
    *,
    review_enabled: bool,
    interval_override_used: bool,
) -> None:
    card_id = common._card_id(card)
    if card_id is None:
        return

    setattr(
        reviewer,
        constants._REVIEWER_PREDICTION_ATTR,
        RwkvReviewerPrediction(
            card_id=card_id,
            retrievability=prediction.retrievability,
            review_enabled=review_enabled,
            interval_override_used=interval_override_used,
            s90_overrides=prediction.s90_overrides,
            button_probabilities=prediction.button_probabilities,
            review_card_generation=getattr(reviewer, "_review_card_generation", None),
        ),
    )


def _current_reviewer_prediction(
    reviewer: object,
    card: object,
) -> RwkvReviewerPrediction | None:
    prediction = getattr(reviewer, constants._REVIEWER_PREDICTION_ATTR, None)
    if not isinstance(prediction, RwkvReviewerPrediction):
        return None
    if prediction.card_id != common._card_id(card):
        return None
    if prediction.review_card_generation != getattr(
        reviewer, "_review_card_generation", None
    ):
        return None

    return prediction


def _rwkv_pending_answer_review_input(
    *,
    answer: object,
    reviewer: object,
    card: object,
    ease: int,
    review_state: int,
    answered_at_millis: int,
) -> RwkvReviewInput | None:
    identity = rwkv_review_identity(reviewer, card)
    if identity is None:
        return None

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=ease,
        _use_pending_answer=False,
    )
    day_offset, elapsed_days, elapsed_seconds = _rwkv_answer_elapsed(
        reviewer=reviewer,
        card=card,
        review_state=review_state,
        answered_at_millis=answered_at_millis,
    )
    state_kind, normal_state_kind = _rwkv_review_state_kinds(review_state)
    # State updates must match the logged duration (including its cap) so the
    # next session gap starts at the answer time, even after a history rebuild.
    duration_millis = _rwkv_answer_duration_millis(answer, card, ease)
    return replace(
        review_input,
        duration_millis=duration_millis,
        show_millis=(
            answered_at_millis - duration_millis
            if duration_millis is not None
            else None
        ),
        card_type=review_state,
        card_queue=_rwkv_review_queue_for_state(
            review_state,
            common._int_attr(card, "queue"),
        ),
        day_offset=day_offset,
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
    )


def _rwkv_answer_elapsed(
    *,
    reviewer: object,
    card: object,
    review_state: int,
    answered_at_millis: int,
) -> tuple[int | None, int | None, int | None]:
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    have_scheduler_days = isinstance(days_elapsed, int) and isinstance(next_day_at, int)
    day_offset = (
        _historical_review_day_offset(
            answered_at_millis,
            days_elapsed=days_elapsed,
            next_day_at=next_day_at,
        )
        if have_scheduler_days
        else common._day_offset(reviewer)
    )

    card_id = common._card_id(card)
    previous = (
        _latest_eligible_review_for_card(reviewer, card_id)
        if card_id is not None and review_state != int(RwkvReviewState.LEARN_START)
        else None
    )
    if previous is not None:
        previous_review_id = previous[0]
        elapsed_seconds = max(
            0,
            (answered_at_millis - previous_review_id) // 1000,
        )
        elapsed_days = (
            max(
                0,
                day_offset
                - _historical_review_day_offset(
                    previous_review_id,
                    days_elapsed=days_elapsed,
                    next_day_at=next_day_at,
                ),
            )
            if have_scheduler_days and day_offset is not None
            else None
        )
        return day_offset, elapsed_days, elapsed_seconds

    return day_offset, -1, -1


def _rwkv_answer_duration_millis(
    answer: object,
    card: object,
    ease: int,
) -> int | None:
    duration_millis = _int_value(getattr(answer, "milliseconds_taken", None))
    if duration_millis is None:
        return common._duration_millis(card, ease)

    duration_millis = max(0, duration_millis)
    time_limit = getattr(card, "time_limit", None)
    if not callable(time_limit):
        return duration_millis

    try:
        limit_millis = _int_value(time_limit())
    except Exception:
        logger.debug("failed to read answer time limit for RWKV review input")
        return duration_millis

    return (
        min(duration_millis, max(0, limit_millis))
        if limit_millis is not None
        else duration_millis
    )


def _rwkv_factor_zero_rescheduled_learning_kind(
    current_state: SchedulingState | None,
    answer: object,
) -> str | None:
    next_state = getattr(answer, "new_state", None)
    if not isinstance(current_state, SchedulingState) or not isinstance(
        next_state, SchedulingState
    ):
        return None
    for state in (current_state, next_state):
        if (
            state.WhichOneof("kind") != "filtered"
            or state.filtered.WhichOneof("kind") != "rescheduling"
        ):
            return None
    original_kind = current_state.filtered.rescheduling.original_state.WhichOneof(
        "kind"
    )
    next_original = next_state.filtered.rescheduling.original_state
    if (
        original_kind in ("new", "learning")
        and next_original.WhichOneof("kind") == "learning"
        and not next_original.learning.HasField("memory_state")
    ):
        return original_kind
    return None


def set_answer_rwkv_metadata(
    answer: object,
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    pending = getattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
    if isinstance(pending, _RwkvPendingAnswerState):
        delattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR)

    deck_config = settings._rwkv_review_active_deck_config(reviewer, card)
    if deck_config is not None:
        current_state = common._current_scheduling_state(reviewer)
        state_kind, normal_state_kind = common._scheduling_state_kinds(current_state)
        base_review_state = common._rwkv_review_state_for_scheduling_state(
            state_kind=state_kind,
            normal_state_kind=normal_state_kind,
            card_type=common._int_attr(card, "type"),
        )
        if state_kind == "filtered" and (
            original_kind := _rwkv_factor_zero_rescheduled_learning_kind(
                current_state, answer
            )
        ):
            # A factor-0 Filtered row is cramming and would disappear from replay.
            base_review_state = common._rwkv_review_state_for_scheduling_state(
                state_kind="normal",
                normal_state_kind=original_kind,
                card_type=common._int_attr(card, "type"),
            )
        answered_at_millis = common._int_attr(answer, "answered_at_millis")
        if answered_at_millis is None or answered_at_millis <= 0:
            timing = common._timing_today(reviewer)
            now = getattr(timing, "now", None)
            answered_at_millis = (
                now * 1000 if isinstance(now, int) else int(time.time() * 1000)
            )
        review_state = _rwkv_review_state_for_live_context(
            reviewer,
            card,
            base_review_state=base_review_state,
            answered_at_millis=answered_at_millis,
        )
        card_id = common._card_id(card)
        review_kind = _rwkv_raw_review_kind(review_state)
        if (
            review_kind is not None
            and card_id is not None
            and isinstance(review_state, int)
        ):
            review_input = _rwkv_pending_answer_review_input(
                answer=answer,
                reviewer=reviewer,
                card=card,
                ease=ease,
                review_state=review_state,
                answered_at_millis=answered_at_millis,
            )
            setattr(answer, "rwkv_review_kind", review_kind)
            if review_input is not None:
                setattr(
                    reviewer,
                    constants._REVIEWER_PENDING_ANSWER_STATE_ATTR,
                    _RwkvPendingAnswerState(
                        card_id,
                        ease,
                        review_state,
                        base_review_state,
                        answered_at_millis,
                        review_input,
                        question_shown_millis=_reviewer_show_millis(reviewer, card),
                    ),
                )

    prediction = _current_reviewer_prediction(reviewer, card)
    if prediction is None or not prediction.review_enabled:
        return

    if _valid_probability(prediction.retrievability):
        setattr(answer, "rwkv_retrievability", float(prediction.retrievability))

    if not prediction.interval_override_used:
        return

    s90 = _s90_for_ease(prediction.s90_overrides, ease)
    if s90 is None:
        return
    if not math.isfinite(s90) or s90 <= 0:
        logger.debug("invalid RWKV S90 ignored for answer: %s", s90)
        return

    setattr(answer, "rwkv_s90", float(s90))


def set_answer_rwkv_s90(
    answer: object,
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    set_answer_rwkv_metadata(answer, reviewer, card, ease)


def _s90_for_ease(overrides: RwkvIntervalOverride, ease: int) -> float | None:
    if 1 <= ease <= len(constants._RWKV_RATING_FIELDS):
        return cast(
            float | None, getattr(overrides, constants._RWKV_RATING_FIELDS[ease - 1])
        )
    return None


def _elapsed_since_card_last_review(
    reviewer: object,
    card: object,
    *,
    show_millis: int | None = None,
) -> tuple[int | None, int | None]:
    last_review_time = getattr(card, "last_review_time", None)
    reset_after = getattr(card, "rwkv_history_reset_after", None)
    if (
        isinstance(last_review_time, int)
        and not isinstance(last_review_time, bool)
        and isinstance(reset_after, int)
        and not isinstance(reset_after, bool)
        and last_review_time * 1000 <= reset_after
    ):
        last_review_time = None
    if not isinstance(last_review_time, int) or isinstance(last_review_time, bool):
        card_id = common._card_id(card)
        previous = (
            _latest_eligible_review_for_card(reviewer, card_id)
            if card_id is not None
            else None
        )
        last_review_time = previous[0] // 1000 if previous is not None else None

    return (
        common._stats_graph_elapsed_days_for_review_time(
            last_review_time,
            common._timing_today(reviewer),
        ),
        max(0, show_millis // 1000 - last_review_time)
        if show_millis is not None and last_review_time is not None
        else common._elapsed_seconds_since_review_time(last_review_time),
    )


def _set_review_interval_if_present(
    state: SchedulingState,
    interval: int,
) -> None:
    if state.WhichOneof("kind") != "normal":
        return
    normal_kind = state.normal.WhichOneof("kind")
    if normal_kind == "review":
        state.normal.review.scheduled_days = interval
        state.normal.review.fuzz_delta_days = 0
    elif normal_kind == "relearning":
        state.normal.relearning.review.scheduled_days = interval
        state.normal.relearning.review.fuzz_delta_days = 0


def _set_review_s90_if_present(
    state: SchedulingState,
    s90: float,
) -> None:
    review = _review_state_for_interval_override(state)
    if review is None:
        return

    memory_state = review.memory_state
    if memory_state.difficulty <= 0:
        memory_state.difficulty = 5.0
    memory_state.stability = float(s90)


def _review_state_for_interval_override(state: SchedulingState) -> Any | None:
    if state.WhichOneof("kind") != "normal":
        return None
    normal_kind = state.normal.WhichOneof("kind")
    if normal_kind == "review":
        return state.normal.review
    if normal_kind == "relearning":
        return state.normal.relearning.review
    return None
