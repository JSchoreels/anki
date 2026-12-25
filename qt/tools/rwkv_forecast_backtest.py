# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Compare simulated RWKV-Instant answers with recorded ones on a copied backup.

Each window starts from the model state that the recorded history had produced
by that date. It then replays the window's answer slots (same times and number
of answers), first with the recorded grades, then with grades drawn by each
answer policy. See docs/rwkv-forecast-backtest.MD.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from operator import mul
from pathlib import Path
from statistics import fmean
from types import SimpleNamespace
from typing import Any

from anki import _rsbridge, deck_config_pb2, scheduler_pb2
from anki._backend import RustBackend
from anki.collection import Collection
from aqt import rwkv_scheduler as scheduler
from aqt.rwkv_history import NativeReviewInputs
from aqt.rwkv_model import (
    RWKV_BIG_INSTANT_MODEL_SM99,
    RWKV_SMALL_INSTANT_MODEL_SM113,
    RWKV_TINY_INSTANT_MODEL_SM130,
)
from aqt.rwkv_precision import RWKV_STATE_PRECISION_DEFAULT
from aqt.rwkv_srs_benchmark import _packed_warm_up_reviews

Review = scheduler_pb2.RwkvHistoricalReviewInputsResponse.Review
State = scheduler.RwkvReviewState
Order = deck_config_pb2.DeckConfig.Config.ReviewCardOrder

RECORDED = "recorded"
# Simulated queries carry no show time, so session-input models are left out.
MODELS = (
    RWKV_BIG_INSTANT_MODEL_SM99,
    RWKV_SMALL_INSTANT_MODEL_SM113,
    RWKV_TINY_INSTANT_MODEL_SM130,
)
# "current" draws grades from the simulated recall, as the forecast does.
POLICIES = ("current", "day-start", "anchored", "history-rate", "user-dynamics")
RATE_POLICIES = ("history-rate", "user-dynamics")
TREND_DAMPING = 0.9
SELECTIONS = ("same-cards", "queue")
ORDERS = {
    "ascending": Order.REVIEW_CARD_ORDER_RETRIEVABILITY_ASCENDING,
    "descending": Order.REVIEW_CARD_ORDER_RETRIEVABILITY_DESCENDING,
    "relative": Order.REVIEW_CARD_ORDER_RELATIVE_OVERDUENESS,
}
ANCHOR_CARDS = 200
WARM_UP_CHUNK = 20_000


def logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def shifted(p: float, offset: float) -> float:
    return 1 / (1 + math.exp(-(logit(p) + offset)))


def offset_for_rate(recalls: Sequence[float], rate: float) -> float:
    """The log-odds offset that gives these recalls the requested mean."""
    if not recalls:
        return 0.0
    low, high = -10.0, 10.0
    for _ in range(40):
        middle = (low + high) / 2
        if fmean(shifted(p, middle) for p in recalls) < rate:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def solve(matrix: list[list[float]], columns: list[list[float]]) -> tuple:
    """Solve a positive definite system; returns solutions and the log determinant."""
    size = len(matrix)
    lower: list[list[float]] = []
    for i in range(size):
        row: list[float] = []
        for j in range(i):
            row.append((matrix[i][j] - sum(map(mul, row, lower[j]))) / lower[j][j])
        row.append(math.sqrt(matrix[i][i] - sum(value * value for value in row)))
        lower.append(row)
    solutions = []
    for column in columns:
        half: list[float] = []
        for i in range(size):
            half.append((column[i] - sum(map(mul, half, lower[i]))) / lower[i][i])
        result = [0.0] * size
        for i in reversed(range(size)):
            tail = sum(lower[k][i] * result[k] for k in range(i + 1, size))
            result[i] = (half[i] - tail) / lower[i][i]
        solutions.append(result)
    return solutions, 2 * sum(math.log(lower[i][i]) for i in range(size))


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(map(mul, a, b))


@dataclass
class UserDynamics:
    """How a learner's daily pass rate moves around its usual level.

    On the log-odds scale, a day's rate is a level plus a slow trend plus a
    deviation that fades by `persistence` per day. Sampling noise from the
    day's number of reviews is separated from real deviations.
    """

    days: list[int]
    persistence: float
    spread: float
    level: float
    # Log-odds per day, already shrunk by its uncertainty.
    trend: float
    weights: list[float]

    @classmethod
    def fit(cls, results: dict[int, tuple[int, int]], start: int) -> UserDynamics:
        """Fit (passed, reviews) by day, for days before `start`."""
        counts = [results[day] for day in sorted(results)]
        rate = (sum(k for k, _ in counts) + 1) / (sum(n for _, n in counts) + 2)
        # Pass counts are linearized around each day's current estimate, so
        # refit until the estimates of unusually good or bad days settle.
        estimates = [logit(rate)] * len(counts)
        for _ in range(4):
            fitted, estimates = cls._fit_once(sorted(results), counts, estimates, start)
        return fitted

    @classmethod
    def _fit_once(
        cls,
        days: list[int],
        counts: list[tuple[int, int]],
        estimates: list[float],
        start: int,
    ) -> tuple[UserDynamics, list[float]]:
        rates = [1 / (1 + math.exp(-value)) for value in estimates]
        noise = [1 / (n * p * (1 - p)) for (_, n), p in zip(counts, rates)]
        values = [
            value + (k - n * p) * variance
            for (k, n), p, value, variance in zip(counts, rates, estimates, noise)
        ]
        ones = [1.0] * len(days)
        times = [float(day - start) for day in days]

        def covariance(persistence: float, spread: float) -> list[list[float]]:
            return [
                [
                    spread**2 * persistence ** abs(a - b) + (noise[i] if i == j else 0)
                    for j, b in enumerate(days)
                ]
                for i, a in enumerate(days)
            ]

        best: tuple | None = None
        for spread in (0.0, 0.1, 0.2, 0.35, 0.5, 0.8):
            for persistence in (0.3, 0.6, 0.8, 0.9, 0.95) if spread else (0.0,):
                (v, o, t), determinant = solve(
                    covariance(persistence, spread), [values, ones, times]
                )
                oo, ot, tt = dot(ones, o), dot(ones, t), dot(times, t)
                scale = oo * tt - ot * ot
                if len(days) < 3 or scale <= 0:
                    slope, variance = 0.0, 1.0
                    level = dot(ones, v) / oo
                    scale = oo
                else:
                    ov, tv = dot(ones, v), dot(times, v)
                    slope = (oo * tv - ot * ov) / scale
                    level = (tt * ov - ot * tv) / scale
                    variance = oo / scale
                left = [y - level - slope * at for y, at in zip(values, times)]
                fit = dot(left, v) - level * dot(left, o) - slope * dot(left, t)
                score = -determinant - math.log(scale) - fit
                if best is None or score > best[0]:
                    best = (score, persistence, spread, slope, variance)
        assert best is not None
        _, persistence, spread, slope, variance = best
        # Keep only the part of the trend that exceeds its own uncertainty.
        trend = slope * max(0.0, 1 - variance / slope**2) if slope else 0.0
        matrix = covariance(persistence, spread)
        moved = [y - trend * at for y, at in zip(values, times)]
        (m, o), _ = solve(matrix, [moved, ones])
        level = dot(ones, m) / dot(ones, o)
        weights = [a - level * b for a, b in zip(m, o)]
        fitted = cls(days, persistence, spread, level, trend, weights)
        return fitted, [
            min(max(value - variance * weight, -4.0), 6.0)
            for value, variance, weight in zip(values, noise, weights)
        ]

    def rate(self, day: int, start: int) -> float:
        """The expected pass rate `day`: deviations fade and the trend flattens."""
        ahead = day - start + 1
        deviation = self.spread**2 * sum(
            weight * self.persistence ** (day - past)
            for weight, past in zip(self.weights, self.days)
        )
        damped = TREND_DAMPING * (1 - TREND_DAMPING**ahead) / (1 - TREND_DAMPING)
        value = self.level + deviation + self.trend * damped
        return 1 / (1 + math.exp(-value))


class Balance:
    """Keep a day's outcomes near their expected total.

    This is the forecast's central scenario (`AnswerStratum` with a target
    deviation of zero), without its shared day-to-day noise.
    """

    def __init__(self, expected_answers: int, prior_variance: float) -> None:
        self.remaining = expected_answers
        self.prior_variance = prior_variance
        self.observed = 0
        self.variance = 0.0
        self.residual = 0.0

    def probability(self, p: float) -> float:
        per_answer = (16 * self.prior_variance + self.variance) / (16 + self.observed)
        tilt = -self.residual / max(1.0, max(1, self.remaining) * per_answer)
        return shifted(p, min(max(tilt, -6.0), 6.0))

    def observe(self, p: float, passed: bool) -> None:
        self.remaining -= 1
        self.observed += 1
        self.variance += p * (1 - p)
        self.residual += passed - p


@dataclass
class Settings:
    targets: dict[int, float]
    active: set[int]
    order: str
    min_intervening: int
    min_seconds: int
    refresh: int
    # Recent share of reviews passed, and Hard/Good/Easy shares of passes.
    pass_rate: float = 0.9
    shares: tuple[float, float, float] = (0.0, 1.0, 0.0)
    # Recent answer durations by (first answer of the day, grade).
    durations: dict[tuple[bool, int], list[int]] = field(default_factory=dict)
    dynamics: UserDynamics | None = None
    start: int = 0


@dataclass
class DayResult:
    reviews: int = 0
    passed: int = 0
    predicted: float = 0.0
    answers: int = 0
    due: int = 0
    mean_recall: float = 0.0


@dataclass
class Learner:
    """The model state plus each studied card's latest answer."""

    inference: Any
    settings: Settings
    last: dict[int, Any] = field(default_factory=dict)

    def apply(self, rows: Sequence[Any]) -> None:
        if not rows:
            return
        self.inference.warm_up_reviews_packed(
            _packed_warm_up_reviews(NativeReviewInputs(rows)), False
        )
        for row in rows:
            if row.deck_id in self.settings.targets:
                self.last[row.card_id] = row

    def recalls(self, cards: Iterable[int], now: int, day: int) -> dict[int, float]:
        cards = list(cards)
        if not cards:
            return {}
        values = self.inference.predict_retrievability_many_from_warm_up(
            [self._query(self.last[card], now, day) for card in cards]
        )
        if not all(0 <= value <= 1 for value in values):
            raise ValueError("invalid RWKV probability")
        return dict(zip(cards, values, strict=True))

    def _query(self, row: Any, now: int, day: int) -> tuple:
        return (
            row.card_id,
            row.note_id,
            row.deck_id,
            row.preset_id,
            True,
            None,
            None,
            int(State.REVIEW),
            day,
            day - row.day_offset,
            max(0, now // 1000 - row.review_id // 1000),
            *([self.settings.targets[row.deck_id]] * 4),
            True,
        )

    def pool(self) -> list[int]:
        return [card for card in self.last if card in self.settings.active]

    def target(self, card: int) -> float:
        return self.settings.targets[self.last[card].deck_id]


def answer_row(slot: Any, previous: Any, ease: int, duration_millis: int) -> Any:
    """Answer `previous`'s card in this slot, at the slot's time."""
    elapsed = slot.day_offset - previous.day_offset
    if elapsed:
        state = State.REVIEW
    elif previous.card_type in (State.LEARN_START, State.LEARNING):
        state = State.LEARNING
    elif previous.ease == 1 or (
        previous.card_type == State.RELEARNING and previous.ease == 2
    ):
        state = State.RELEARNING
    else:
        state = State.FILTERED
    return Review(
        review_id=slot.review_id,
        card_id=previous.card_id,
        note_id=previous.note_id,
        deck_id=previous.deck_id,
        preset_id=previous.preset_id,
        ease=ease,
        duration_millis=duration_millis,
        card_type=int(state),
        day_offset=slot.day_offset,
        elapsed_days=elapsed,
        elapsed_seconds=max(0, slot.review_id // 1000 - previous.review_id // 1000),
        show_millis=slot.show_millis,
    )


class Rollout:
    """Replay a window's answer slots with one policy, card choice and seed."""

    def __init__(
        self,
        learner: Learner,
        policy: str,
        selection: str,
        seed: int,
        reference: Learner | None = None,
    ) -> None:
        self.learner = learner
        self.settings = learner.settings
        self.policy = policy
        self.selection = selection
        self.seed = seed
        self.reference = reference
        self.answered: dict[int, int] = {}
        self.sequence: dict[int, int] = {}
        self.count = 0
        self.scores: dict[int, float] = {}
        self.day_start: dict[int, float] = {}
        self.offset = 0.0

    def run_day(self, slots: Sequence[Any]) -> DayResult:
        result = DayResult()
        day = slots[0].day_offset
        started = self._show(slots[0])
        known = set(self.learner.last)
        budget = sum(slot.card_id in known for slot in slots)
        self.scores = self.learner.recalls(self.learner.pool(), started, day)
        self.day_start = dict(self.scores)
        self._start_policy(slots, budget, day, started)
        rate = self._target_rate(day)
        balance = Balance(budget, rate * (1 - rate))
        stale = 0
        for slot in slots:
            now = self._show(slot)
            if slot.card_id not in self.learner.last:
                # New cards are introduced as recorded. Their first grade is
                # the learner's prior knowledge, not simulated forgetting.
                self._commit(slot)
                continue
            if stale >= self.settings.refresh:
                self._refresh(now, day)
                stale = 0
            if self.selection == "queue":
                card = self._next_card(now, day)
                if card is None and stale:
                    self._refresh(now, day)
                    stale = 0
                    card = self._next_card(now, day)
                if card is None:
                    continue
            else:
                card = slot.card_id
            previous = self.learner.last[card]
            recall = self.learner.recalls([card], now, day)[card]
            first_today = previous.day_offset != day
            if self.policy == RECORDED:
                row = slot
            else:
                expected = self._expected(card, recall, first_today)
                ease = self._draw(card, balance.probability(expected))
                balance.observe(expected, ease > 1)
                duration = self._duration(slot, card, ease, first_today)
                row = answer_row(slot, previous, ease, duration)
            self._commit(row)
            if card in self.scores:
                self.scores.update(self.learner.recalls([card], slot.review_id, day))
            stale += 1
            result.answers += 1
            if first_today:
                result.reviews += 1
                result.passed += row.ease > 1
                result.predicted += recall
        final = self.learner.recalls(self.learner.pool(), slots[-1].review_id, day)
        result.due = sum(
            recall <= self.learner.target(card)
            and self.learner.last[card].day_offset != day
            for card, recall in final.items()
        )
        result.mean_recall = fmean(final.values()) if final else 0.0
        return result

    def _show(self, slot: Any) -> int:
        return slot.review_id - slot.duration_millis

    def _commit(self, row: Any) -> None:
        self.learner.apply([row])
        self.count += 1
        self.answered[row.card_id] = self.answered.get(row.card_id, 0) + 1
        self.sequence[row.card_id] = self.count

    def _refresh(self, now: int, day: int) -> None:
        if self.selection == "queue":
            self.scores = self.learner.recalls(self.learner.pool(), now, day)
        if self.policy == "anchored":
            self._anchor(now, day)

    def _start_policy(
        self, slots: Sequence[Any], budget: int, day: int, now: int
    ) -> None:
        if self.policy == "anchored":
            self._anchor(now, day)
        elif self.policy in RATE_POLICIES:
            if self.selection == "queue":
                due = [
                    card
                    for card, recall in self.scores.items()
                    if recall <= self.learner.target(card)
                ]
                picks = sorted(due, key=self._priority)[:budget]
            else:
                picks = list(dict.fromkeys(slot.card_id for slot in slots))
            recalls = [self.scores[card] for card in picks if card in self.scores]
            self.offset = offset_for_rate(recalls, self._target_rate(day))

    def _target_rate(self, day: int) -> float:
        if self.policy == "user-dynamics" and self.settings.dynamics:
            return self.settings.dynamics.rate(day, self.settings.start)
        return self.settings.pass_rate

    def _anchor(self, now: int, day: int) -> None:
        """Measure how far simulated answers moved cards they never touched."""
        if self.reference is None:
            raise ValueError("the anchored policy needs a reference state")
        untouched = [
            card
            for card in self.reference.last
            if card in self.settings.active and card not in self.answered
        ]
        if len(untouched) < 10:
            return
        sample = random.Random(self.seed).sample(
            sorted(untouched), min(ANCHOR_CARDS, len(untouched))
        )
        simulated = self.learner.recalls(sample, now, day)
        reference = self.reference.recalls(sample, now, day)
        self.offset = fmean(
            logit(reference[card]) - logit(simulated[card]) for card in sample
        )

    def _expected(self, card: int, recall: float, first_today: bool) -> float:
        # The day's own answers must not move the recall these start from.
        if first_today and self.policy in ("day-start", *RATE_POLICIES):
            recall = self.day_start.get(card, recall)
        if self.policy in ("anchored", *RATE_POLICIES):
            return shifted(recall, self.offset)
        return recall

    def _draw(self, card: int, probability: float) -> int:
        # Every policy sees the same luck for a card's nth simulated answer.
        rng = random.Random(f"{self.seed}:{card}:{self.answered.get(card, 0)}")
        if rng.random() >= probability:
            return 1
        return rng.choices((2, 3, 4), self.settings.shares)[0]

    def _duration(self, slot: Any, card: int, ease: int, first_today: bool) -> int:
        """A recent duration for this grade.

        The model reads durations too: a simulated failure as quick as the pass
        it replaces would lower recall across the deck.
        """
        durations = self.settings.durations.get((first_today, ease))
        if not durations:
            return slot.duration_millis
        nth = self.answered.get(card, 0)
        return random.Random(f"{self.seed}:duration:{card}:{nth}").choice(durations)

    def _priority(self, card: int) -> tuple[float, int]:
        recall = self.scores[card]
        if self.settings.order == "descending":
            recall = -recall
        elif self.settings.order == "relative":
            recall /= self.learner.target(card)
        return recall, card

    def _next_card(self, now: int, day: int) -> int | None:
        def eligible(card: int) -> bool:
            last = self.learner.last[card]
            if self.scores[card] > self.learner.target(card):
                return False
            if now // 1000 - last.review_id // 1000 < self.settings.min_seconds:
                return False
            return last.day_offset != day or (
                self.count - self.sequence.get(card, 0) >= self.settings.min_intervening
            )

        return min(filter(eligible, self.scores), key=self._priority, default=None)


def summarize(days: Sequence[DayResult]) -> dict[str, Any]:
    reviews = sum(day.reviews for day in days)
    return {
        "answers": sum(day.answers for day in days),
        "reviews": reviews,
        "pass_rate": sum(day.passed for day in days) / reviews if reviews else None,
        "predicted": sum(day.predicted for day in days) / reviews if reviews else None,
        "due": [day.due for day in days],
        "mean_recall": [round(day.mean_recall, 4) for day in days],
    }


def average(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Average the seeds of one policy, keeping each seed's headline figures."""

    def mean(key: str) -> float | None:
        values = [run[key] for run in runs if run[key] is not None]
        return fmean(values) if values else None

    def daily(key: str) -> list[float]:
        return [fmean(values) for values in zip(*(run[key] for run in runs))]

    return {
        **{key: mean(key) for key in ("answers", "reviews", "pass_rate", "predicted")},
        **{key: daily(key) for key in ("due", "mean_recall")},
        "pass_rate_by_seed": [run["pass_rate"] for run in runs],
        "mean_due_by_seed": [fmean(run["due"]) for run in runs],
    }


def interday_reviews(
    rows: Sequence[Any], decks: Iterable[int], start: int, days: int
) -> list[Any]:
    decks = set(decks)
    return [
        row
        for row in rows
        if row.deck_id in decks
        and start - days <= row.day_offset < start
        and row.card_type == State.REVIEW
        and row.elapsed_days > 0
    ]


def daily_results(rows: Iterable[Any]) -> dict[int, tuple[int, int]]:
    """(passed, reviews) by day."""
    results: dict[int, tuple[int, int]] = {}
    for row in rows:
        passed, reviews = results.get(row.day_offset, (0, 0))
        results[row.day_offset] = (passed + (row.ease > 1), reviews + 1)
    return results


def recent_answers(
    rows: Sequence[Any], decks: Iterable[int], start: int, days: int
) -> tuple[float, tuple[float, float, float]]:
    """The pass rate and Hard/Good/Easy shares of the `days` before `start`."""
    grades = [0, 0, 0, 0]
    for row in interday_reviews(rows, decks, start, days):
        grades[row.ease - 1] += 1
    passes = sum(grades[1:])
    if not passes:
        raise ValueError("no earlier reviews to estimate the pass rate from")
    hard, good, easy = (count / passes for count in grades[1:])
    return passes / sum(grades), (hard, good, easy)


def recent_durations(
    rows: Sequence[Any], decks: Iterable[int], start: int, days: int
) -> dict[tuple[bool, int], list[int]]:
    """Durations in the `days` before `start`, by (first of the day, grade)."""
    decks = set(decks)
    durations: dict[tuple[bool, int], list[int]] = {}
    for row in rows:
        if (
            row.deck_id in decks
            and start - days <= row.day_offset < start
            and row.card_type in (State.REVIEW, State.RELEARNING, State.FILTERED)
            and row.duration_millis > 0
        ):
            key = (row.elapsed_days > 0, row.ease)
            durations.setdefault(key, []).append(row.duration_millis)
    return durations


def describe(settings: Settings, by_day: Sequence[Sequence[Any]]) -> dict | None:
    fitted = settings.dynamics
    if fitted is None:
        return None
    return {
        "fitted_days": len(fitted.days),
        "persistence": fitted.persistence,
        "spread": fitted.spread,
        "trend_per_day": fitted.trend,
        "expected_rate": [
            round(fitted.rate(day[0].day_offset, settings.start), 4) for day in by_day
        ],
    }


def run_window(
    learner: Learner,
    make_reference: Callable[[], Any],
    slots: Sequence[Any],
    args: argparse.Namespace,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    """Run every policy from the current state, then restore that state."""
    snapshot = learner.inference.warm_up_snapshot()
    last = learner.last.copy()
    by_day = [list(group) for _, group in groupby(slots, lambda row: row.day_offset)]
    reference = None
    if "anchored" in args.policies:
        inference = make_reference()
        inference.restore_warm_up_snapshot(snapshot)
        inference.restore_cache_state(snapshot[-1])
        reference = Learner(inference, learner.settings, last)

    def run(policy: str, selection: str, seed: int) -> dict[str, Any]:
        progress(f"{selection} {policy} seed {seed}")
        rollout = Rollout(learner, policy, selection, seed, reference)
        try:
            return summarize([rollout.run_day(day) for day in by_day])
        finally:
            learner.inference.restore_warm_up_snapshot(snapshot)
            learner.inference.restore_cache_state(snapshot[-1])
            learner.last = last.copy()

    return {
        "study_days": len(by_day),
        "cards": len(learner.pool()),
        "earlier_pass_rate": learner.settings.pass_rate,
        "dynamics": describe(learner.settings, by_day),
        RECORDED: run(RECORDED, "same-cards", 0),
        **{
            selection: {
                policy: average([run(policy, selection, seed) for seed in args.seeds])
                for policy in args.policies
            }
            for selection in args.selections
        },
    }


def load_settings(col: Collection, args: argparse.Namespace) -> Settings:
    deck_id = col.decks.id_for_name(args.deck)
    if deck_id is None:
        raise ValueError(f"unknown deck {args.deck!r}")
    targets: dict[int, float] = {}
    for child in col.decks.deck_and_child_ids(deck_id):
        deck = col._backend.get_deck(child)
        if deck.HasField("filtered"):
            continue
        config = col._backend.get_deck_config(deck.normal.config_id).config
        targets[child] = (
            deck.normal.desired_retention
            if deck.normal.HasField("desired_retention")
            else config.desired_retention
        )
    study = col._backend.get_deck_config(
        col._backend.get_deck(deck_id).normal.config_id
    ).config
    order = args.order or next(
        (name for name, value in ORDERS.items() if value == study.review_order), None
    )
    if order is None and "queue" in args.selections:
        raise ValueError("this preset's review order is not simulated; pass --order")
    decks = ",".join(map(str, targets))
    return Settings(
        targets=targets,
        active=set(
            col.db.list(
                "select id from cards where queue != -1 and "
                f"(case odid when 0 then did else odid end) in ({decks})"
            )
        ),
        order=order or "ascending",
        min_intervening=study.rwkv_review_min_intervening_reviews,
        min_seconds=study.rwkv_review_min_elapsed_secs,
        refresh=args.refresh,
    )


def backtest(col: Collection, args: argparse.Namespace) -> dict[str, Any]:
    settings = load_settings(col, args)
    history = scheduler._historical_rwkv_review_inputs(
        SimpleNamespace(mw=SimpleNamespace(col=col)), native_replay=True
    )
    if not isinstance(history.reviews, NativeReviewInputs) or not history.reviews:
        raise ValueError("backtest requires canonical native review history")
    rows = list(history.reviews.rows)
    active = settings.active
    model = scheduler._embedded_rwkv_model_file(args.model)
    if model is None:
        raise ValueError(f"missing bundled model {args.model!r}")

    def new_inference() -> Any:
        return getattr(_rsbridge, "RwkvInference")(
            str(model), 0.9, 36500, RWKV_STATE_PRECISION_DEFAULT, args.model
        )

    learner = Learner(new_inference(), settings)
    end = rows[-1].day_offset - args.skip_last_days + 1
    starts = [end - args.days * (index + 1) for index in reversed(range(args.windows))]
    total = args.windows * (
        1 + len(args.selections) * len(args.policies) * len(args.seeds)
    )
    done = 0
    began = time.monotonic()

    def progress(label: str) -> None:
        nonlocal done
        done += 1
        elapsed = time.monotonic() - began
        print(f"[{done}/{total}] {elapsed:.0f}s {label}", file=sys.stderr, flush=True)

    windows = []
    applied = 0
    for start in starts:
        split = next(i for i, row in enumerate(rows) if row.day_offset >= start)
        while applied < split:
            chunk = min(applied + WARM_UP_CHUNK, split)
            learner.apply(rows[applied:chunk])
            applied = chunk
        slots = [
            row
            for row in rows[split:]
            if row.day_offset < start + args.days and row.deck_id in settings.targets
        ]
        if not slots:
            raise ValueError("a window has no recorded answers in this deck")
        # A card suspended since was still studied during this window.
        settings.active = active | {row.card_id for row in slots}
        settings.pass_rate, settings.shares = recent_answers(
            rows[:split], settings.targets, start, args.rate_days
        )
        settings.durations = recent_durations(
            rows[:split], settings.targets, start, args.duration_days
        )
        settings.start = start
        settings.dynamics = UserDynamics.fit(
            daily_results(
                interday_reviews(
                    rows[:split], settings.targets, start, args.dynamics_days
                )
            ),
            start,
        )
        window = run_window(learner, new_inference, slots, args, progress)
        windows.append({"days_before_end": end - start, **window})
    return {
        "backup_sha256": hashlib.sha256(args.backup_copy.read_bytes()).hexdigest(),
        "model": args.model,
        "state_precision": RWKV_STATE_PRECISION_DEFAULT,
        "days": args.days,
        "seeds": args.seeds,
        "refresh": args.refresh,
        "rate_days": args.rate_days,
        "dynamics_days": args.dynamics_days,
        "duration_days": args.duration_days,
        "order": settings.order,
        "targets": sorted(set(settings.targets.values())),
        "min_intervening": settings.min_intervening,
        "min_seconds": settings.min_seconds,
        "windows": windows,
    }


def report(result: dict[str, Any]) -> str:
    """A table per card choice: errors against the recorded answers."""
    windows = result["windows"]
    lines = []
    for index, window in enumerate(windows, 1):
        recorded = window[RECORDED]
        lines.append(
            f"Window {index}: {window['study_days']} study days, "
            f"{window['cards']} cards, {recorded['reviews']} reviews, "
            f"passed {recorded['pass_rate']:.1%} (model {recorded['predicted']:.1%}), "
            f"still due {fmean(recorded['due']):.0f} on average"
        )
    for selection in SELECTIONS:
        if selection not in windows[0]:
            continue
        lines += [
            "",
            f"{selection}: simulated minus recorded, mean of {len(windows)} window(s)",
            f"{'policy':<14}{'pass rate':>12}{'mean due':>12}{'daily due gap':>15}",
        ]
        for policy, first in windows[0][selection].items():
            pairs = [
                (window[selection][policy], window[RECORDED]) for window in windows
            ]
            passed = fmean(
                simulated["pass_rate"] - recorded["pass_rate"]
                for simulated, recorded in pairs
                if simulated["pass_rate"] is not None
            )
            # One day's count swings with its last few answers; average the days.
            due = fmean(
                fmean(run["due"]) - fmean(actual["due"]) for run, actual in pairs
            )
            gap = fmean(
                abs(a - b)
                for run, actual in pairs
                for a, b in zip(run["due"], actual["due"])
            )
            lines.append(
                f"{policy:<14}{100 * passed:>+10.1f}pp{due:>+12.0f}{gap:>15.0f}"
            )
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-copy", type=Path, required=True)
    parser.add_argument("--deck", required=True, help="full name of the study deck")
    parser.add_argument("--output", type=Path, help="also save the result as JSON")
    parser.add_argument("--days", type=int, default=14, help="length of each window")
    parser.add_argument("--windows", type=int, default=3, help="consecutive windows")
    parser.add_argument("--skip-last-days", type=int, default=0)
    parser.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3])
    parser.add_argument(
        "--refresh", type=int, default=10, help="answers between full rescores"
    )
    parser.add_argument(
        "--rate-days", type=int, default=30, help="earlier days that set the pass rate"
    )
    parser.add_argument(
        "--dynamics-days", type=int, default=90, help="earlier days fitted for dynamics"
    )
    parser.add_argument(
        "--duration-days", type=int, default=90, help="earlier days for durations"
    )
    parser.add_argument("--policies", nargs="+", choices=POLICIES, default=POLICIES)
    parser.add_argument(
        "--selections", nargs="+", choices=SELECTIONS, default=SELECTIONS
    )
    parser.add_argument("--order", choices=ORDERS, help="default: the preset's order")
    parser.add_argument(
        "--model", choices=MODELS, default=RWKV_SMALL_INSTANT_MODEL_SM113
    )
    args = parser.parse_args()
    counts = (
        args.days,
        args.windows,
        args.refresh,
        args.rate_days,
        args.dynamics_days,
        args.duration_days,
    )
    if min(counts) < 1 or args.skip_last_days < 0:
        parser.error("counts must be positive and --skip-last-days nonnegative")
    if args.backup_copy.suffix != ".colpkg":
        parser.error("supply a copied .colpkg backup")
    return args


def main() -> None:
    args = parse_args()
    with tempfile.TemporaryDirectory(prefix="rwkv-forecast-backtest-") as directory:
        root = Path(directory)
        collection = root / "collection.anki2"
        RustBackend(langs=["en"]).import_collection_package(
            col_path=str(collection),
            backup_path=str(args.backup_copy.resolve(strict=True)),
            media_folder=str(root / "collection.media"),
            media_db=str(root / "collection.media.db2"),
        )
        col = Collection(str(collection))
        try:
            result = backtest(col, args)
        finally:
            col.close()
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(report(result))


if __name__ == "__main__":
    main()
