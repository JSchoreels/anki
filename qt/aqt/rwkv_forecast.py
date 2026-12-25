# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build workload forecast inputs, fit timing and calibration, and summarize paths."""

from __future__ import annotations

import math
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple, cast

from anki import deck_config_pb2, scheduler_pb2
from anki.consts import CARD_TYPE_LRN, CARD_TYPE_NEW
from aqt.rwkv_forecast_timing import review_timing_patterns
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_simulation import (
    _RWKV_SIMULATOR_BUCKET_COUNT,
    _RWKV_SIMULATOR_DEFAULT_GRADE_SECONDS,
    _RWKV_SIMULATOR_MAX_TAKEN_MILLIS,
    _rwkv_simulator_review_time_coeffs,
    _RwkvSimulatorReviewModel,
)
from aqt.rwkv_types import RwkvForecastCardInput, RwkvReviewInput

RWKV_FORECAST_SCHEDULER_RWKV = 0
RWKV_FORECAST_SCHEDULER_FSRS = 1
RWKV_FORECAST_SCHEDULER_SM2 = 2
_RWKV_FORECAST_SCHEDULER_NAMES = {
    RWKV_FORECAST_SCHEDULER_RWKV: "rwkv",
    RWKV_FORECAST_SCHEDULER_FSRS: "fsrs",
    RWKV_FORECAST_SCHEDULER_SM2: "sm2",
}
_RWKV_FORECAST_BAND_KEYS = ("mean", "p1", "p5", "p50", "p95", "p99")
_RWKV_FORECAST_METRICS = (
    "due",
    "done",
    "new",
    "lapses",
    "seconds",
    "recall",
    "memorized",
)
# Instant path counts that run stratified answer outcomes: z = (i - c) / c
# for path i and c = (paths - 1) / 2, so the outer paths stay at -1 and +1.
_RWKV_FORECAST_STRATIFIED_PATHS = frozenset((3, 5, 7))
# Sampled historical days: minimum answers (with a fallback of two when fewer
# than the minimum number of days qualify) and shrinkage strengths.
_RWKV_FORECAST_POOL_MIN_ANSWERS = 10
_RWKV_FORECAST_POOL_MIN_DAYS = 7
# Session timing and answer durations drift with the user's habits, so the
# sampled days and the review-time regression use the most recent days only,
# unless too few qualifying days fall in that window.
_RWKV_FORECAST_TIMING_DAYS = 90
_RWKV_FORECAST_SHARE_PRIOR = 20
_RWKV_FORECAST_DURATION_PRIOR = 30


class _RwkvForecastReplaySource(NamedTuple):
    """Canonical history rows to replay, and what identifies them in the cache.

    Converting the rows to review inputs is deferred until the calibration cache
    misses, because it is the second most expensive step after the replay.
    """

    # None when the history cannot be identified confidently: never cached.
    history_key: tuple[object, ...] | None
    profile: tuple[object, ...]
    state_key: tuple[int, int]
    state_generation: int
    # Predictions for answers from this scheduler day on can be targets.
    window_start: int
    today: int
    rows: Sequence[Any]
    # Where to keep the predictions between launches.
    cache_dir: Path | None = None


class _RwkvInstantForecastHistory(NamedTuple):
    patterns: list[tuple[int, list[tuple[int, int]]]]
    review_model: _RwkvSimulatorReviewModel
    success_shares_by_day: dict[int, tuple[float, float, float]]
    recent_card_ids: list[int]
    latest_answers_today: dict[int, tuple[int, int]]
    calibration_targets: dict[int, tuple[int, int]]
    calibration_replay: _RwkvForecastReplaySource | None
    # First scheduler day of the sampled timing days (the review-time window).
    timing_window_start: int | None = None


def forecast_history_from_reviews(
    reviews: Sequence[scheduler_pb2.RwkvHistoricalReviewInputsResponse.Review],
    *,
    deck_ids: set[int],
    recent_count: int,
    today: int,
    next_day_at: int,
    replay_source: Callable[[], _RwkvForecastReplaySource] | None,
) -> _RwkvInstantForecastHistory:
    """Fit review timing and grade shares, fingerprinting only usable calibration histories."""
    rows = [
        row for row in reviews if 1 <= row.ease <= 4 and int(row.deck_id) in deck_ids
    ]
    patterns = review_timing_patterns(
        (
            (int(row.review_id), int(row.day_offset), int(row.duration_millis))
            for row in rows
        ),
        today=today,
        next_day_at=next_day_at,
    )
    # Prefer days with enough answers to describe a real session; very short
    # days are only used when too few days qualify.
    pool = [
        (day, events)
        for day, events in patterns
        if len(events) >= _RWKV_FORECAST_POOL_MIN_ANSWERS
    ]
    if len(pool) < _RWKV_FORECAST_POOL_MIN_DAYS:
        pool = [(day, events) for day, events in patterns if len(events) >= 2]
    recent_pool = [
        (day, events)
        for day, events in pool
        if day >= today - _RWKV_FORECAST_TIMING_DAYS
    ]
    if len(recent_pool) >= _RWKV_FORECAST_POOL_MIN_DAYS:
        pool = recent_pool
    patterns = pool
    if not patterns:
        raise ValueError("The Instant forecast needs past review timings")
    # Short days would otherwise have their few durations cycled over hundreds
    # of simulated answers, so pull them toward the pooled mean duration.
    pool_answers = sum(len(events) for _, events in patterns)
    pool_mean_duration = (
        sum(duration for _, events in patterns for _, duration in events) / pool_answers
    )
    patterns = [
        (
            day,
            events
            if len(events) >= _RWKV_FORECAST_DURATION_PRIOR
            else [
                (
                    second,
                    max(
                        1,
                        round(
                            (
                                len(events) * duration
                                + _RWKV_FORECAST_DURATION_PRIOR * pool_mean_duration
                            )
                            / (len(events) + _RWKV_FORECAST_DURATION_PRIOR)
                        ),
                    ),
                )
                for second, duration in events
            ],
        )
        for day, events in patterns
    ]
    counts = [0, 0, 0, 0]
    totals = [0, 0, 0, 0]
    for row in rows:
        if today - 365 <= row.day_offset < today:
            index = int(row.ease) - 1
            counts[index] += 1
            totals[index] += max(0, int(row.duration_millis))
    success_count = sum(counts[1:])
    if not success_count:
        raise ValueError("The Instant forecast needs past successful review answers")
    shares = cast(
        tuple[float, float, float, float],
        (0.0, *(count / success_count for count in counts[1:])),
    )
    review_model = _RwkvSimulatorReviewModel(
        grade_seconds=cast(
            tuple[float, float, float, float],
            tuple(
                totals[index] / counts[index] / 1000
                if counts[index]
                else _RWKV_SIMULATOR_DEFAULT_GRADE_SECONDS[index]
                for index in range(4)
            ),
        ),
        bucket_probabilities={
            bucket: shares for bucket in range(_RWKV_SIMULATOR_BUCKET_COUNT)
        },
    )
    counts_by_day: dict[int, list[int]] = {}
    for row in rows:
        if 2 <= row.ease <= 4:
            counts_by_day.setdefault(int(row.day_offset), [0, 0, 0])[
                int(row.ease) - 2
            ] += 1
    # Shrink each sampled day's Hard/Good/Easy shares toward the pooled shares
    # so a day with few successes does not dominate the simulated answers.
    pooled_counts = [0, 0, 0]
    for day, _events in patterns:
        for index, count in enumerate(counts_by_day.get(day, [0, 0, 0])):
            pooled_counts[index] += count
    pooled_total = sum(pooled_counts)
    success_shares_by_day = {}
    for day, _events in patterns:
        day_counts = counts_by_day.get(day, [0, 0, 0])
        total = sum(day_counts)
        success_shares_by_day[day] = cast(
            tuple[float, float, float],
            (
                tuple(
                    (count + _RWKV_FORECAST_SHARE_PRIOR * pooled / pooled_total)
                    / (total + _RWKV_FORECAST_SHARE_PRIOR)
                    for count, pooled in zip(day_counts, pooled_counts)
                )
                if total and pooled_total
                else shares[1:]
            ),
        )
    recent = (
        [int(row.card_id) for row in reversed(rows[-recent_count:])]
        if recent_count
        else []
    )
    latest_today = {
        int(row.card_id): (int(row.review_kind), int(row.ease))
        for row in rows
        if row.day_offset == today
    }
    calibration_targets = (
        {
            int(row.review_id): (int(row.day_offset), int(row.ease > 1))
            for row in rows
            if today - 365 <= row.day_offset < today and row.review_kind == 1
        }
        if replay_source is not None
        else {}
    )
    calibration_counts_by_day: dict[int, int] = {}
    for day, _ in calibration_targets.values():
        calibration_counts_by_day[day] = calibration_counts_by_day.get(day, 0) + 1
    calibratable = sum(count >= 2 for count in calibration_counts_by_day.values()) >= 2
    calibration_replay = (
        replay_source() if replay_source is not None and calibratable else None
    )
    return _RwkvInstantForecastHistory(
        patterns,
        review_model,
        success_shares_by_day,
        recent,
        latest_today,
        calibration_targets,
        calibration_replay,
        min(day for day, _ in patterns),
    )


class _RwkvForecastCalibration(NamedTuple):
    scale: float
    days: int
    observed_sigma: float
    modeled_sigma: float
    # Root-mean-square systematic error of the daily residual rate (standard
    # error of the mean residual plus the measured mean residual).
    bias_sd: float = 0.0
    # Modeled answer variance per answer, in units of answers.
    review_variance: float = 0.0


def _rwkv_forecast_bias_sd(days: Mapping[int, tuple[float, float]]) -> float:
    """Root-mean-square systematic recall error from (residual, count) by day.

    Days are clustered by week when at least four weeks have data, so that
    correlated errors within a week are not mistaken for independent noise.
    """
    clusters: dict[int, list[float]] = {}
    weeks = {day // 7 for day in days}
    for day, (residual, count) in days.items():
        key = day // 7 if len(weeks) >= 4 else day
        values = clusters.setdefault(key, [0.0, 0.0])
        values[0] += residual
        values[1] += count
    total_count = sum(count for _, count in clusters.values())
    if len(clusters) < 2 or total_count <= 0:
        return 0.0
    mean = sum(residual for residual, _ in clusters.values()) / total_count
    spread = sum(
        (residual - mean * count) ** 2 for residual, count in clusters.values()
    )
    groups = len(clusters)
    variance = groups / (groups - 1) * spread / total_count**2
    return math.sqrt(variance + mean**2)


def _rwkv_forecast_history_calibration(
    targets: Mapping[int, tuple[int, int]],
    review_ids: Sequence[int],
    predictions: Iterable[tuple[int, float]],
) -> _RwkvForecastCalibration | None:
    """Compare daily residual variance with the answer randomness already modeled."""
    by_day: dict[int, list[float]] = {}
    for index, prediction in predictions:
        if not 0 <= index < len(review_ids) or not 0.0 <= prediction <= 1.0:
            continue
        target = targets.get(review_ids[index])
        if target is not None:
            day, actual = target
            values = by_day.setdefault(day, [0.0, 0.0, 0.0])
            values[0] += actual - prediction
            values[1] += 1
            values[2] += prediction * (1.0 - prediction)
    kept = {day: values for day, values in by_day.items() if values[1] >= 2}
    daily = [
        (total / count, variance / count**2) for total, count, variance in kept.values()
    ]
    if len(daily) < 2:
        return None
    mean = sum(residual for residual, _ in daily) / len(daily)
    observed_variance = sum((residual - mean) ** 2 for residual, _ in daily) / (
        len(daily) - 1
    )
    modeled_variance = sum(variance for _, variance in daily) / len(daily)
    if modeled_variance <= 1e-12:
        return None
    # A small model-based prior avoids an extreme correction from a few days.
    prior_days = 20
    degrees = len(daily) - 1
    scale = math.sqrt(
        (degrees * observed_variance + prior_days * modeled_variance)
        / ((degrees + prior_days) * modeled_variance)
    )
    answers = sum(values[1] for values in kept.values())
    return _RwkvForecastCalibration(
        scale,
        len(daily),
        math.sqrt(observed_variance),
        math.sqrt(modeled_variance),
        _rwkv_forecast_bias_sd(
            {day: (values[0], values[1]) for day, values in kept.items()}
        ),
        sum(values[2] for values in kept.values()) / answers,
    )


class _RwkvForecastReplayPredictions(NamedTuple):
    # The replayed history: its row count, and a digest of those rows.
    row_count: int
    rows_digest: bytes
    window_start: int
    # The scheduler day of the replay: answers before it are complete.
    today: int
    review_ids: array
    predictions: array
    elapsed_ms: float


class _RwkvForecastReviewTimeModel(NamedTuple):
    reference_seconds: float
    grades: tuple[tuple[float, float, float, float, float] | None, ...]
    samples: int


def _rwkv_forecast_review_time_model(
    history: _RwkvInstantForecastHistory,
    replayed: _RwkvForecastReplayPredictions | None,
) -> _RwkvForecastReviewTimeModel | None:
    """Fit the simulator's per-grade R regressions without reading the live DB."""
    source = history.calibration_replay
    if source is None or replayed is None or not history.patterns:
        return None
    # The regression level comes from the same days as the sampled durations
    # it rescales. A grade with too few samples there keeps its sampled
    # duration, as when the replay is unavailable.
    window_start = history.timing_window_start
    targets = {
        int(row.review_id): (int(row.ease), int(row.duration_millis))
        for row in source.rows
        if int(row.review_id) in history.calibration_targets
        and (window_start is None or int(row.day_offset) >= window_start)
        and 1 <= row.ease <= 4
        and 0 < row.duration_millis < _RWKV_SIMULATOR_MAX_TAKEN_MILLIS
    }
    samples: list[list[tuple[float, float]]] = [[], [], [], []]
    for review_id, recall in zip(
        replayed.review_ids, replayed.predictions, strict=True
    ):
        target = targets.get(review_id)
        if target is not None and 0.0 <= recall <= 1.0:
            grade, millis = target
            samples[grade - 1].append((recall, millis / 1000.0))
    # Days are sampled equally, regardless of how many answers they contain.
    reference = (
        sum(
            sum(duration for _, duration in events) / len(events)
            for _, events in history.patterns
        )
        / len(history.patterns)
        / 1000.0
    )
    if not math.isfinite(reference) or reference <= 0:
        return None
    grades: list[tuple[float, float, float, float, float] | None] = []
    for grade_samples in samples:
        if len(grade_samples) < 5:
            grades.append(None)
            continue
        mean = sum(seconds for _, seconds in grade_samples) / len(grade_samples)
        intercept, slope, *_ = _rwkv_simulator_review_time_coeffs(grade_samples, mean)
        recalls = [recall for recall, _ in grade_samples]
        grades.append((intercept, slope, min(recalls), max(recalls), mean))
    if not any(grade is not None for grade in grades):
        return None
    return _RwkvForecastReviewTimeModel(
        reference,
        tuple(grades),
        sum(
            len(group)
            for group, grade in zip(samples, grades, strict=True)
            if grade is not None
        ),
    )


class _RwkvInstantForecastScope(NamedTuple):
    decks: list[bytes]
    deck_configs: list[bytes]
    study_deck_id: int
    instant_decks: set[int]
    study_config: deck_config_pb2.DeckConfig.Config


def _rwkv_instant_forecast_scope(
    col: object,
    cards: Sequence[RwkvForecastCardInput],
    study_deck_id: int | None = None,
) -> _RwkvInstantForecastScope:
    """Read deck and preset snapshots through Anki's collection APIs."""
    manager = getattr(col, "decks")
    backend = getattr(col, "_backend")
    names = {
        str(entry.name): int(entry.id)
        for entry in manager.all_names_and_ids(include_filtered=False)
    }
    by_id = {deck_id: name for name, deck_id in names.items()}
    card_decks = {card.group for card in cards}
    if not card_decks <= by_id.keys():
        raise ValueError("The Instant forecast cannot simulate filtered decks")
    selected = int(manager.selected()) if study_deck_id is None else study_deck_id
    selected_name = by_id.get(selected)
    selected_scope = bool(selected_name) and all(
        by_id[deck_id] == selected_name
        or by_id[deck_id].startswith(f"{selected_name}::")
        for deck_id in card_decks
    )
    if study_deck_id is not None and not selected_scope:
        raise ValueError("Forecast cards are outside the selected study deck")
    required_names: set[str] = set()
    root_for_deck: dict[int, int] = {}
    include_parents = bool(
        _rwkv_forecast_col_config(col, "applyAllParentLimits", False)
    )
    for deck_id in card_decks:
        name = by_id[deck_id]
        pieces = name.split("::")
        ancestors = ["::".join(pieces[:index]) for index in range(1, len(pieces) + 1)]
        if selected_scope and not include_parents:
            ancestors = ancestors[ancestors.index(selected_name) :]
        required_names.update(ancestor for ancestor in ancestors if ancestor in names)
        # Ancestors can cap study without supplying the study preset.
        root_for_deck[deck_id] = selected if selected_scope else names[ancestors[0]]
    required_ids = {names[name] for name in required_names}
    study_deck_id = (
        selected
        if selected in required_ids
        else root_for_deck[min(card_decks, key=lambda did: by_id[did])]
    )
    deck_protos = [backend.get_deck(names[name]) for name in sorted(required_names)]
    config_ids = {int(deck.normal.config_id) for deck in deck_protos}
    configs = {
        config_id: backend.get_deck_config(config_id) for config_id in config_ids
    }
    deck_by_id = {int(deck.id): deck for deck in deck_protos}
    study_config = configs[int(deck_by_id[study_deck_id].normal.config_id)].config
    instant_decks = {
        deck_id
        for deck_id, root in root_for_deck.items()
        if (
            configs[
                int(deck_by_id[root].normal.config_id)
            ].config.rwkv_review_instant_order_enabled
            and (
                configs[
                    int(deck_by_id[deck_id].normal.config_id)
                ].config.rwkv_review_instant_order_enabled
                or configs[
                    int(deck_by_id[deck_id].normal.config_id)
                ].config.rwkv_review_enabled
            )
        )
        or (
            not selected_scope
            and configs[
                int(deck_by_id[deck_id].normal.config_id)
            ].config.rwkv_review_instant_order_enabled
        )
    }
    return _RwkvInstantForecastScope(
        [deck.SerializeToString() for deck in deck_protos],
        [config.SerializeToString() for config in configs.values()],
        study_deck_id,
        instant_decks,
        study_config,
    )


def _rwkv_instant_forecast_rebase_cards(
    cards: Sequence[RwkvForecastCardInput],
    elapsed_since: Mapping[int, int],
    *,
    now: int,
    today: int,
    next_day_at: int,
) -> list[RwkvForecastCardInput]:
    """Refresh elapsed times after potentially slow history preparation."""
    rebased = []
    for card in cards:
        review = card.review_input
        since = elapsed_since.get(review.identity.card_id)
        if since is not None:
            seconds = max(0, now - since)
            if review.card_type == CARD_TYPE_NEW:
                days = seconds // 86_400
            elif review.card_type == CARD_TYPE_LRN:
                days = None
            else:
                days = max(0, (next_day_at - since) // 86_400)
            review = replace(
                review, current_elapsed_seconds=seconds, current_elapsed_days=days
            )
        due_day = card.due_day
        if review.card_queue in (2, 3) and review.card_due is not None:
            due_day = int(review.card_due) - today
        rebased.append(
            replace(
                card, review_input=replace(review, day_offset=today), due_day=due_day
            )
        )
    return rebased


def _rwkv_forecast_retention_valid(value: object) -> bool:
    return _valid_probability(value) and 0 < float(cast(float, value)) < 1


def _rwkv_forecast_col_config(col: object | None, key: str, default: object) -> object:
    getter = getattr(col, "get_config", None)
    if not callable(getter):
        return default
    try:
        return getter(key, default)
    except Exception:
        return default


def _rwkv_forecast_group(
    decks: object,
    deck_id: int,
    config: dict[str, object],
    today: int | None,
) -> tuple[int, int, int, int, int]:
    def per_day(section: str, default: int) -> int:
        value = config.get(section)
        limit = value.get("perDay") if isinstance(value, dict) else None
        return max(0, int(limit)) if isinstance(limit, (int, float)) else default

    deck: object = None
    getter = getattr(decks, "get", None)
    if callable(getter):
        try:
            deck = getter(deck_id, default=False)
        except Exception:
            deck = None

    def done_today(key: str) -> int:
        value = deck.get(key) if isinstance(deck, dict) else None
        if (
            isinstance(value, (list, tuple))
            and len(value) == 2
            and today is not None
            and value[0] == today
        ):
            return max(0, int(value[1]))
        return 0

    return (
        deck_id,
        per_day("rev", 9999),
        per_day("new", 20),
        done_today("revToday"),
        done_today("newToday"),
    )


def _rwkv_forecast_due_day(review_input: RwkvReviewInput) -> int | None:
    """Days until due from today; None lets the curve derive it."""

    if review_input.card_type == CARD_TYPE_NEW:
        return 0
    queue = review_input.card_queue
    if queue in (1, 4):
        # Intraday (re)learning cards are due today.
        return 0
    if queue in (2, 3) and review_input.card_due is not None:
        if review_input.day_offset is None:
            return None
        return max(0, int(review_input.card_due) - int(review_input.day_offset))
    return None


def _rwkv_forecast_result(
    output: object,
    cards: Sequence[RwkvForecastCardInput],
    *,
    days: int,
    seed: int,
) -> dict[str, object]:
    rows = cast(tuple[Any, ...], output)
    path_count, day_rows, group_rows, estimated = cast(
        tuple[int, list[tuple[Any, ...]], list[tuple[Any, ...]], int], rows[:4]
    )
    schedulers: dict[str, int] = {}
    for card in cards:
        name = _RWKV_FORECAST_SCHEDULER_NAMES[card.scheduler]
        schedulers[name] = schedulers.get(name, 0) + 1
    result: dict[str, object] = {
        "version": 1,
        "days": int(days),
        "paths": int(path_count),
        "seed": int(seed),
        "cards": len(cards),
        "cards_by_scheduler": schedulers,
        "estimated_fsrs_states": int(estimated),
        "daily": [
            {
                "day": int(row[0]),
                **{
                    metric: dict(zip(_RWKV_FORECAST_BAND_KEYS, map(float, band)))
                    if band is not None
                    else None
                    for metric, band in zip(_RWKV_FORECAST_METRICS, row[1:])
                },
            }
            for row in day_rows
        ],
        "groups": [
            {
                "deck_id": int(group),
                "due_mean": [float(value) for value in due],
                "done_mean": [float(value) for value in done],
                "new_mean": [float(value) for value in new],
            }
            for group, due, done, new in group_rows
        ],
    }
    if len(rows) == 5:
        scenario_paths = cast(Sequence[Sequence[Sequence[float | None]]], rows[4])
        result["scenario_daily"] = [
            {
                "day": day,
                **{
                    metric: [path[day][index] for path in scenario_paths]
                    for index, metric in enumerate(_RWKV_FORECAST_METRICS)
                },
            }
            for day in range(days)
        ]
    return result


@dataclass
class _RwkvForecastPartial:
    metadata: dict[str, object]
    # Day -> path -> the values of _RWKV_FORECAST_METRICS.
    rows: dict[int, dict[int, tuple[float | None, ...]]] = field(default_factory=dict)
    completed: int = 0


def _rwkv_partial_forecast_result(partial: _RwkvForecastPartial) -> dict[str, object]:
    """Summarize the days reported so far without inventing missing scenarios."""
    is_scenario = (
        "scenario_sigma" in partial.metadata
        or partial.metadata.get("scenario_kind") == "stratified"
    )
    # Scenario paths run from low to high; the central one is reported first.
    path_count = int(cast(int, partial.metadata.get("paths", 3)))
    central = (path_count - 1) // 2
    daily: list[dict[str, object]] = []
    scenario_daily: list[dict[str, object]] = []

    def band(samples: list[float | None]) -> dict[str, float] | None:
        values = sorted(value for value in samples if value is not None)
        if not values:
            return None

        def quantile(q: float) -> float:
            position = (len(values) - 1) * q
            lower = math.floor(position)
            upper = math.ceil(position)
            return values[lower] + (values[upper] - values[lower]) * (position - lower)

        return {
            "mean": sum(values) / len(values),
            "p1": quantile(0.01),
            "p5": quantile(0.05),
            "p50": quantile(0.5),
            "p95": quantile(0.95),
            "p99": quantile(0.99),
        }

    for day, samples in sorted(partial.rows.items()):
        if not samples or (is_scenario and central not in samples):
            continue
        daily.append(
            {
                "day": day,
                **{
                    metric: band([row[index] for row in samples.values()])
                    for index, metric in enumerate(_RWKV_FORECAST_METRICS)
                },
            }
        )
        if is_scenario:
            scenario_daily.append(
                {
                    "day": day,
                    **{
                        metric: [
                            samples[path][index] if path in samples else None
                            for path in range(path_count)
                        ]
                        for index, metric in enumerate(_RWKV_FORECAST_METRICS)
                    },
                }
            )
    result: dict[str, object] = {**partial.metadata, "partial": True, "daily": daily}
    if is_scenario:
        result["scenario_daily"] = scenario_daily
    return result
