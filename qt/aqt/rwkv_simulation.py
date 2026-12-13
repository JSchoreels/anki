# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Workload simulation inputs, review cost model, and deterministic grade sampling."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple, cast

from anki import scheduler_pb2
from anki.consts import CARD_TYPE_NEW
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import RwkvReviewInput, RwkvReviewPrediction, RwkvWorkloadOutput

_RWKV_SIMULATOR_BUCKET_COUNT = 20
_RWKV_SIMULATOR_PRIOR_WEIGHT = 4.0
_RWKV_SIMULATOR_DEFAULT_GRADE_SECONDS = (8.0, 8.0, 8.0, 8.0)
_RWKV_SIMULATOR_MAX_TAKEN_MILLIS = 600_000


@dataclass
class _RwkvSimulationCard:
    review_input: RwkvReviewInput
    due_day: int
    last_review_day: int
    interval_days: int
    reps: int
    lapses: int
    is_new: bool
    suspended: bool = False


@dataclass(frozen=True)
class _RwkvSimulationPoint:
    memorized: float
    weighted_memorized: float
    cost: float
    review_count: int


@dataclass(frozen=True)
class _RwkvSimulatorReviewModel:
    grade_seconds: tuple[float, float, float, float]
    bucket_probabilities: dict[int, tuple[float, float, float, float]]
    review_time_r_bucket_count: int = 0
    review_time_s_bucket_count: int = 0
    review_time_again_seconds: tuple[float, ...] = ()
    review_time_hard_seconds: tuple[float, ...] = ()
    review_time_good_seconds: tuple[float, ...] = ()
    review_time_easy_seconds: tuple[float, ...] = ()
    review_time_sample_counts: tuple[int, ...] = ()
    review_time_again_coeffs: tuple[float, ...] = ()
    review_time_hard_coeffs: tuple[float, ...] = ()
    review_time_good_coeffs: tuple[float, ...] = ()
    review_time_easy_coeffs: tuple[float, ...] = ()
    review_time_grade_weights: tuple[float, ...] = ()
    review_time_transition_probs: tuple[float, ...] = ()
    review_time_transition_counts: tuple[int, ...] = ()
    review_time_success_grade_probs: tuple[float, ...] = ()
    review_time_success_grade_counts: tuple[int, ...] = ()

    def probabilities_for(
        self, retrievability: float
    ) -> tuple[float, float, float, float]:
        bucket = _rwkv_simulator_bucket(retrievability)
        return self.bucket_probabilities.get(
            bucket,
            _fallback_rwkv_grade_probabilities(retrievability),
        )


@dataclass(frozen=True)
class _RwkvWorkloadScheduling:
    review_limit: int
    new_limit: int
    new_cards_ignore_review_limit: bool
    max_interval: int
    review_order: int
    suspend_after_lapses: int | None


class _RwkvSimulatorReviewTimeFields(NamedTuple):
    r_bucket_count: int
    s_bucket_count: int
    again_seconds: tuple[float, ...]
    hard_seconds: tuple[float, ...]
    good_seconds: tuple[float, ...]
    easy_seconds: tuple[float, ...]
    sample_counts: tuple[int, ...]
    again_coeffs: tuple[float, ...]
    hard_coeffs: tuple[float, ...]
    good_coeffs: tuple[float, ...]
    easy_coeffs: tuple[float, ...]
    grade_weights: tuple[float, ...]
    transition_probs: tuple[float, ...]
    transition_counts: tuple[int, ...]
    success_grade_probs: tuple[float, ...]
    success_grade_counts: tuple[int, ...]


def _apply_rwkv_workload_output(
    response: scheduler_pb2.SimulateFsrsWorkloadResponse,
    output: object,
) -> None:
    reviewless_memorized, reviewless_weighted, points = cast(
        RwkvWorkloadOutput,
        output,
    )
    response.reviewless_end_memorized = reviewless_memorized
    response.reviewless_end_weighted_memorized = reviewless_weighted
    for dr, memorized, weighted_memorized, cost, review_count in points:
        response.memorized[dr] = memorized
        response.weighted_memorized[dr] = weighted_memorized
        response.cost[dr] = cost
        response.review_count[dr] = review_count


def _apply_rwkv_review_time_model(
    response: scheduler_pb2.SimulateFsrsWorkloadResponse,
    model: _RwkvSimulatorReviewModel,
) -> None:
    response.review_time_r_bucket_count = model.review_time_r_bucket_count
    response.review_time_s_bucket_count = model.review_time_s_bucket_count
    _replace_repeated(
        response.review_time_again_seconds, model.review_time_again_seconds
    )
    _replace_repeated(response.review_time_hard_seconds, model.review_time_hard_seconds)
    _replace_repeated(response.review_time_good_seconds, model.review_time_good_seconds)
    _replace_repeated(response.review_time_easy_seconds, model.review_time_easy_seconds)
    _replace_repeated(
        response.review_time_sample_counts, model.review_time_sample_counts
    )
    _replace_repeated(response.review_time_again_coeffs, model.review_time_again_coeffs)
    _replace_repeated(response.review_time_hard_coeffs, model.review_time_hard_coeffs)
    _replace_repeated(response.review_time_good_coeffs, model.review_time_good_coeffs)
    _replace_repeated(response.review_time_easy_coeffs, model.review_time_easy_coeffs)
    _replace_repeated(
        response.review_time_grade_weights, model.review_time_grade_weights
    )
    _replace_repeated(
        response.review_time_transition_probs, model.review_time_transition_probs
    )
    _replace_repeated(
        response.review_time_transition_counts, model.review_time_transition_counts
    )
    _replace_repeated(
        response.review_time_success_grade_probs,
        model.review_time_success_grade_probs,
    )
    _replace_repeated(
        response.review_time_success_grade_counts,
        model.review_time_success_grade_counts,
    )


def _replace_repeated(field: object, values: Sequence[object]) -> None:
    repeated = cast(Any, field)
    del repeated[:]
    repeated.extend(values)


def _scale_rwkv_workload_response(
    response: scheduler_pb2.SimulateFsrsWorkloadResponse,
    scale: float,
    *,
    review_count_cap: int | None = None,
) -> None:
    if scale != 1.0:
        response.reviewless_end_memorized *= scale
        response.reviewless_end_weighted_memorized *= scale
        for mapping in (
            response.memorized,
            response.weighted_memorized,
            response.cost,
        ):
            for key, value in list(mapping.items()):
                mapping[key] = value * scale
    for key, value in list(response.review_count.items()):
        review_count = max(0, int(round(value * scale)))
        if review_count_cap is not None:
            review_count = min(review_count, review_count_cap)
        response.review_count[key] = min(
            2**32 - 1,
            review_count,
        )


def _rwkv_simulation_card(
    review_input: RwkvReviewInput,
    prediction: RwkvReviewPrediction | None,
    *,
    target_retention: float,
) -> _RwkvSimulationCard:
    elapsed_days = _rwkv_input_elapsed_days(review_input)
    interval_days = review_input.interval_days or 1
    due_day = 0
    if prediction is not None and prediction.retrievability is not None:
        if prediction.retrievability > target_retention and prediction.current_interval:
            due_day = max(1, prediction.current_interval - elapsed_days)
    return _RwkvSimulationCard(
        review_input=review_input,
        due_day=due_day,
        last_review_day=-elapsed_days,
        interval_days=interval_days,
        reps=review_input.reps or 0,
        lapses=review_input.lapses or 0,
        is_new=review_input.card_type == CARD_TYPE_NEW,
    )


def _rwkv_simulation_review_sort_key(
    card: _RwkvSimulationCard,
    prediction: RwkvReviewPrediction | None,
    review_order: int,
    target_retention: float,
) -> tuple[float, int]:
    card_id = card.review_input.identity.card_id
    retrievability = _valid_retrievability_or_default(
        prediction.retrievability if prediction is not None else None,
        target_retention,
    )
    priority: float
    if review_order == 3:
        priority = float(card.interval_days)
    elif review_order == 4:
        priority = -card.interval_days
    elif review_order == 5:
        priority = card.review_input.ease_factor or 0
    elif review_order == 6:
        priority = -(card.review_input.ease_factor or 0)
    elif review_order == 7:
        priority = retrievability
    elif review_order == 11:
        priority = -retrievability
    elif review_order == 12:
        priority = _rwkv_relative_overdueness(retrievability, target_retention)
    elif review_order == 8:
        priority = _rwkv_simulation_unit_hash(card_id, 0, 0)
    elif review_order == 9:
        priority = card_id
    elif review_order == 10:
        priority = -card_id
    else:
        priority = card.due_day
    return float(priority), card_id


def _rwkv_relative_overdueness(
    retrievability: float,
    target_retention: float | None,
) -> float:
    effective_target = (
        float(target_retention) if _valid_probability(target_retention) else 1.0
    )
    return retrievability / max(0.0001, effective_target)


def _rwkv_memorized_from_predictions(
    predictions: Sequence[RwkvReviewPrediction | None],
) -> tuple[float, float]:
    memorized = 0.0
    weighted = 0.0
    for prediction in predictions:
        if prediction is None or prediction.retrievability is None:
            continue
        retrievability = prediction.retrievability
        if not _valid_probability(retrievability):
            continue
        memorized += retrievability
        weighted += retrievability * _rwkv_s90_weight(prediction.current_s90)
    return memorized, weighted


def _rwkv_simulation_query_input_for_card(
    card: _RwkvSimulationCard,
    *,
    target_retention: float,
    day: int,
) -> RwkvReviewInput:
    elapsed_days = max(0, day - card.last_review_day)
    return _rwkv_simulation_input(
        card.review_input,
        target_retention=target_retention,
        day=day,
        elapsed_days=elapsed_days,
        interval_days=card.interval_days,
        reps=card.reps,
        lapses=card.lapses,
        is_query=True,
        ease=None,
        duration_millis=None,
    )


def _rwkv_simulation_query_input(
    review_input: RwkvReviewInput,
    target_retention: float,
    day: int,
) -> RwkvReviewInput:
    elapsed_days = _rwkv_input_elapsed_days(review_input) + day
    return _rwkv_simulation_input(
        review_input,
        target_retention=target_retention,
        day=day,
        elapsed_days=elapsed_days,
        interval_days=review_input.interval_days or 1,
        reps=review_input.reps or 0,
        lapses=review_input.lapses or 0,
        is_query=True,
        ease=None,
        duration_millis=None,
    )


def _rwkv_simulation_answer_input(
    card: _RwkvSimulationCard,
    *,
    target_retention: float,
    day: int,
    ease: int,
    duration_millis: int,
) -> RwkvReviewInput:
    elapsed_days = max(0, day - card.last_review_day)
    return _rwkv_simulation_input(
        card.review_input,
        target_retention=target_retention,
        day=day,
        elapsed_days=elapsed_days,
        interval_days=card.interval_days,
        reps=card.reps,
        lapses=card.lapses,
        is_query=False,
        ease=ease,
        duration_millis=duration_millis,
    )


def _rwkv_simulation_input(
    review_input: RwkvReviewInput,
    *,
    target_retention: float,
    day: int,
    elapsed_days: int,
    interval_days: int,
    reps: int,
    lapses: int,
    is_query: bool,
    ease: int | None,
    duration_millis: int | None,
) -> RwkvReviewInput:
    day_offset = (
        review_input.day_offset + day
        if isinstance(review_input.day_offset, int)
        else None
    )
    return replace(
        review_input,
        is_query=is_query,
        ease=ease,
        duration_millis=duration_millis,
        day_offset=day_offset,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=None,
        interval_days=interval_days,
        reps=reps,
        lapses=lapses,
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
    )


def review_model_from_rows(
    rows: Sequence[tuple[object, object, object]],
) -> _RwkvSimulatorReviewModel:
    bucket_counts: dict[int, list[float]] = {}
    grade_seconds_sum = [0.0, 0.0, 0.0, 0.0]
    grade_seconds_count = [0, 0, 0, 0]
    timed_samples: list[tuple[float, int, float]] = []
    for retrievability_value, ease_value, taken_millis in rows:
        if (
            not isinstance(retrievability_value, (int, float))
            or isinstance(retrievability_value, bool)
            or not isinstance(ease_value, int)
            or isinstance(ease_value, bool)
            or ease_value not in (1, 2, 3, 4)
        ):
            continue
        retrievability = float(retrievability_value)
        ease = ease_value
        if not _valid_probability(retrievability):
            continue
        bucket = _rwkv_simulator_bucket(retrievability)
        bucket_counts.setdefault(bucket, [0.0, 0.0, 0.0, 0.0])[ease - 1] += 1.0
        if (
            isinstance(taken_millis, int)
            and not isinstance(taken_millis, bool)
            and 0 < taken_millis < _RWKV_SIMULATOR_MAX_TAKEN_MILLIS
        ):
            seconds = taken_millis / 1000.0
            grade_seconds_sum[ease - 1] += seconds
            grade_seconds_count[ease - 1] += 1
            timed_samples.append((retrievability, ease, seconds))

    bucket_probabilities: dict[int, tuple[float, float, float, float]] = {}
    for bucket, counts in bucket_counts.items():
        center = (bucket + 0.5) / _RWKV_SIMULATOR_BUCKET_COUNT
        fallback = _fallback_rwkv_grade_probabilities(center)
        smoothed = [
            count + fallback[index] * _RWKV_SIMULATOR_PRIOR_WEIGHT
            for index, count in enumerate(counts)
        ]
        total = sum(smoothed)
        if total > 0:
            bucket_probabilities[bucket] = cast(
                tuple[float, float, float, float],
                tuple(value / total for value in smoothed),
            )

    grade_seconds = tuple(
        grade_seconds_sum[index] / grade_seconds_count[index]
        if grade_seconds_count[index]
        else _RWKV_SIMULATOR_DEFAULT_GRADE_SECONDS[index]
        for index in range(4)
    )
    review_time = _rwkv_simulator_review_time_fields(
        timed_samples,
        bucket_counts,
        cast(tuple[float, float, float, float], grade_seconds),
    )
    return _RwkvSimulatorReviewModel(
        grade_seconds=cast(tuple[float, float, float, float], grade_seconds),
        bucket_probabilities=bucket_probabilities,
        review_time_r_bucket_count=review_time.r_bucket_count,
        review_time_s_bucket_count=review_time.s_bucket_count,
        review_time_again_seconds=review_time.again_seconds,
        review_time_hard_seconds=review_time.hard_seconds,
        review_time_good_seconds=review_time.good_seconds,
        review_time_easy_seconds=review_time.easy_seconds,
        review_time_sample_counts=review_time.sample_counts,
        review_time_again_coeffs=review_time.again_coeffs,
        review_time_hard_coeffs=review_time.hard_coeffs,
        review_time_good_coeffs=review_time.good_coeffs,
        review_time_easy_coeffs=review_time.easy_coeffs,
        review_time_grade_weights=review_time.grade_weights,
        review_time_transition_probs=review_time.transition_probs,
        review_time_transition_counts=review_time.transition_counts,
        review_time_success_grade_probs=review_time.success_grade_probs,
        review_time_success_grade_counts=review_time.success_grade_counts,
    )


def _rwkv_simulator_review_time_fields(
    timed_samples: Sequence[tuple[float, int, float]],
    bucket_counts: dict[int, list[float]],
    grade_seconds: tuple[float, float, float, float],
) -> _RwkvSimulatorReviewTimeFields:
    samples_by_grade: list[list[tuple[float, float]]] = [[], [], [], []]
    sample_counts = [0 for _ in range(_RWKV_SIMULATOR_BUCKET_COUNT)]
    success_grade_counts = [
        [0.0, 0.0, 0.0] for _ in range(_RWKV_SIMULATOR_BUCKET_COUNT)
    ]

    for retrievability, ease, seconds in timed_samples:
        if ease not in (1, 2, 3, 4):
            continue
        bucket = _rwkv_simulator_ui_bucket(retrievability)
        sample_counts[bucket] += 1
        samples_by_grade[ease - 1].append((retrievability, seconds))
        if ease > 1:
            success_grade_counts[bucket][ease - 2] += 1.0

    coeffs = tuple(
        _rwkv_simulator_review_time_coeffs(
            samples_by_grade[index], grade_seconds[index]
        )
        for index in range(4)
    )
    per_grade_seconds = tuple(
        tuple(
            _rwkv_simulator_review_time_for_bucket(
                bucket, grade_coeffs, grade_seconds[index]
            )
            for bucket in range(_RWKV_SIMULATOR_BUCKET_COUNT)
        )
        for index, grade_coeffs in enumerate(coeffs)
    )
    grade_weights = _rwkv_simulator_grade_weights(bucket_counts)
    success_probs = tuple(
        probability
        for bucket in range(_RWKV_SIMULATOR_BUCKET_COUNT)
        for probability in _rwkv_simulator_success_grade_probabilities(
            bucket,
            success_grade_counts[bucket],
        )
    )
    transition_probs = tuple(
        probability for _ in range(4) for probability in grade_weights
    )

    return _RwkvSimulatorReviewTimeFields(
        r_bucket_count=_RWKV_SIMULATOR_BUCKET_COUNT,
        s_bucket_count=1,
        again_seconds=per_grade_seconds[0],
        hard_seconds=per_grade_seconds[1],
        good_seconds=per_grade_seconds[2],
        easy_seconds=per_grade_seconds[3],
        sample_counts=tuple(sample_counts),
        again_coeffs=coeffs[0],
        hard_coeffs=coeffs[1],
        good_coeffs=coeffs[2],
        easy_coeffs=coeffs[3],
        grade_weights=grade_weights,
        transition_probs=transition_probs,
        transition_counts=tuple(0 for _ in range(16)),
        success_grade_probs=success_probs,
        success_grade_counts=tuple(int(sum(counts)) for counts in success_grade_counts),
    )


def _rwkv_simulator_review_time_coeffs(
    samples: Sequence[tuple[float, float]],
    fallback_seconds: float,
) -> tuple[float, float, float, float, float]:
    if len(samples) < 2:
        return (fallback_seconds, 0.0, 0.0, 0.0, 0.0)

    xs = [1.0 - max(0.0, min(1.0, retrievability)) for retrievability, _ in samples]
    ys = [seconds for _, seconds in samples]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator <= 1e-9:
        return (mean_y, 0.0, 0.0, 0.0, 0.0)

    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    slope /= denominator
    intercept = mean_y - slope * mean_x
    if math.isfinite(intercept) and math.isfinite(slope):
        return (intercept, slope, 0.0, 0.0, 0.0)
    return (fallback_seconds, 0.0, 0.0, 0.0, 0.0)


def _rwkv_simulator_review_time_for_bucket(
    bucket: int,
    coeffs: tuple[float, float, float, float, float],
    fallback_seconds: float,
) -> float:
    retrievability = max(0.0, min(1.0, 1.0 - (bucket + 0.5) * 0.05))
    predicted = coeffs[0] + coeffs[1] * (1.0 - retrievability)
    return (
        predicted if math.isfinite(predicted) and predicted > 0.0 else fallback_seconds
    )


def _rwkv_simulator_grade_weights(
    bucket_counts: dict[int, list[float]],
) -> tuple[float, float, float, float]:
    counts = [0.0, 0.0, 0.0, 0.0]
    for bucket in bucket_counts.values():
        for index, count in enumerate(bucket):
            counts[index] += count
    total = sum(counts)
    if total <= 0:
        return (0.25, 0.25, 0.25, 0.25)
    return cast(
        tuple[float, float, float, float], tuple(count / total for count in counts)
    )


def _rwkv_simulator_success_grade_probabilities(
    bucket: int,
    counts: Sequence[float],
) -> tuple[float, float, float]:
    retrievability = max(0.0, min(1.0, 1.0 - (bucket + 0.5) * 0.05))
    fallback = _fallback_rwkv_grade_probabilities(retrievability)
    fallback_success = fallback[1:]
    fallback_total = sum(fallback_success)
    prior = (
        tuple(value / fallback_total for value in fallback_success)
        if fallback_total > 0
        else (1 / 3, 1 / 3, 1 / 3)
    )
    smoothed = [
        counts[index] + prior[index] * _RWKV_SIMULATOR_PRIOR_WEIGHT
        for index in range(3)
    ]
    total = sum(smoothed)
    if total <= 0:
        return cast(tuple[float, float, float], prior)
    return cast(tuple[float, float, float], tuple(value / total for value in smoothed))


def _fallback_rwkv_grade_probabilities(
    retrievability: float,
) -> tuple[float, float, float, float]:
    r = min(max(retrievability, 0.0), 1.0) if math.isfinite(retrievability) else 0.9
    again = min(max(1.0 - r, 0.02), 0.85)
    success = 1.0 - again
    hard_share = min(max((0.95 - r) / 0.45, 0.10), 0.45)
    easy_share = min(max((r - 0.75) / 0.25, 0.05), 0.35)
    if hard_share + easy_share > 0.90:
        scale = 0.90 / (hard_share + easy_share)
        hard_share *= scale
        easy_share *= scale
    hard = success * hard_share
    easy = success * easy_share
    good = max(0.0, success - hard - easy)
    total = again + hard + good + easy
    return again / total, hard / total, good / total, easy / total


def _rwkv_simulation_grade(
    probabilities: tuple[float, float, float, float],
    card_id: int,
    day: int,
    reps: int,
) -> int:
    threshold = _rwkv_simulation_unit_hash(card_id, day, reps)
    cumulative = 0.0
    for index, probability in enumerate(probabilities, start=1):
        cumulative += probability
        if threshold <= cumulative:
            return index
    return 4


def _rwkv_simulation_unit_hash(card_id: int, day: int, reps: int) -> float:
    value = (card_id & 0xFFFFFFFFFFFFFFFF) ^ ((day + 1) * 0x9E3779B185EBCA87)
    value ^= (reps + 1) * 0x165667B19E3779F9
    value &= 0xFFFFFFFFFFFFFFFF
    value ^= value >> 33
    value = (value * 0xFF51AFD7ED558CCD) & 0xFFFFFFFFFFFFFFFF
    value ^= value >> 33
    value = (value * 0xC4CEB9FE1A85EC53) & 0xFFFFFFFFFFFFFFFF
    value ^= value >> 33
    return value / 0xFFFFFFFFFFFFFFFF


def _rwkv_simulator_bucket(retrievability: float) -> int:
    if not math.isfinite(retrievability):
        return _RWKV_SIMULATOR_BUCKET_COUNT - 1
    return min(
        _RWKV_SIMULATOR_BUCKET_COUNT - 1,
        max(0, int(retrievability * _RWKV_SIMULATOR_BUCKET_COUNT)),
    )


def _rwkv_simulator_ui_bucket(retrievability: float) -> int:
    if not math.isfinite(retrievability):
        return _RWKV_SIMULATOR_BUCKET_COUNT - 1
    clamped = max(0.0, min(1.0, retrievability))
    base_index = int(min(clamped * 100.0, 99.9999) / 5.0)
    return _RWKV_SIMULATOR_BUCKET_COUNT - 1 - base_index


def _rwkv_input_elapsed_days(review_input: RwkvReviewInput) -> int:
    elapsed_days = review_input.current_elapsed_days
    if isinstance(elapsed_days, int) and not isinstance(elapsed_days, bool):
        return max(0, elapsed_days)
    return 0


def _valid_retrievability_or_default(value: object, default: float) -> float:
    return cast(float, value) if _valid_probability(value) else default


def _rwkv_s90_weight(current_s90: float | None) -> float:
    if current_s90 is None or current_s90 <= 0:
        return 1.0
    return 1.0 - math.exp((-8.0 / 365.0) * current_s90)
