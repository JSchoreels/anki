# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from statistics import fmean
from typing import Any

import pytest
from tools.rwkv_forecast_backtest import (
    RECORDED,
    Balance,
    Learner,
    Review,
    Rollout,
    Settings,
    UserDynamics,
    answer_row,
    offset_for_rate,
    recent_answers,
    recent_durations,
    shifted,
)

DECK = 7
DAY = 86_400_000


class SharedMood:
    """A stand-in model where every answer moves the recall of every card."""

    def __init__(self, recalls: dict[int, float]) -> None:
        self.recalls = recalls
        self.mood = 0.0

    def predict_retrievability_many_from_warm_up(
        self, queries: list[tuple]
    ) -> list[float]:
        return [shifted(self.recalls[query[0]], self.mood) for query in queries]


class MoodLearner(Learner):
    def apply(self, rows: Any) -> None:
        for row in rows:
            self.inference.mood += 0.5 if row.ease > 1 else -1.0
            self.last[row.card_id] = row


def answer(card: int, day: int, at: int = 0, ease: int = 3, **kwargs: Any) -> Any:
    return Review(
        review_id=day * DAY + at * 1000,
        card_id=card,
        deck_id=DECK,
        day_offset=day,
        ease=ease,
        **{"card_type": 2, **kwargs},
    )


def learner(recalls: dict[int, float], **kwargs: Any) -> MoodLearner:
    settings = Settings(
        targets={DECK: 0.9},
        active=set(recalls),
        order="ascending",
        min_intervening=0,
        min_seconds=0,
        refresh=1,
        **kwargs,
    )
    last = {card: answer(card, day=1) for card in recalls}
    return MoodLearner(SharedMood(recalls), settings, last)


def test_recorded_answers_keep_their_grades_and_report_what_is_still_due() -> None:
    state = learner({1: 0.8, 2: 0.8, 3: 0.89, 4: 0.99})
    day = Rollout(state, RECORDED, "same-cards", seed=0).run_day(
        [answer(1, day=5, ease=3), answer(2, day=5, at=60, ease=1)]
    )
    assert (day.reviews, day.passed) == (2, 1)
    # Cards 3 and 4 were not answered; the mood fell, but only 3 is due.
    assert day.due == 1


def test_queue_answers_the_lowest_recall_and_stops_when_nothing_is_due() -> None:
    state = learner({1: 0.95, 2: 0.2, 3: 0.6}, pass_rate=1.0)
    state.settings.targets[DECK] = 0.7
    slots = [answer(1, day=5, at=60 * index) for index in range(3)]
    rollout = Rollout(state, "current", "queue", seed=1)
    day = rollout.run_day(slots)
    assert next(iter(rollout.sequence)) == 2
    assert 1 not in rollout.sequence
    assert day.answers <= len(slots)


def test_day_start_policy_ignores_recall_moved_by_earlier_answers() -> None:
    state = learner({1: 0.8, 2: 0.8})
    rollout = Rollout(state, "day-start", "same-cards", seed=0)
    rollout.run_day([answer(1, day=5)])
    state.inference.mood = -5.0
    recall = state.recalls([2], 5 * DAY, 5)[2]
    assert recall < 0.1
    assert rollout._expected(2, recall, first_today=True) == pytest.approx(0.8)
    assert rollout._expected(2, recall, first_today=False) == recall


def test_anchored_policy_removes_the_shift_of_untouched_cards() -> None:
    recalls = {card: 0.8 for card in range(20)}
    state, reference = learner(recalls), learner(recalls)
    rollout = Rollout(state, "anchored", "same-cards", seed=0, reference=reference)
    state.inference.mood = -2.0
    rollout._anchor(5 * DAY, 5)
    recall = state.recalls([2], 5 * DAY, 5)[2]
    assert rollout._expected(2, recall, first_today=True) == pytest.approx(0.8)


def test_history_rate_policy_centres_the_day_on_the_recent_pass_rate() -> None:
    recalls = {1: 0.3, 2: 0.5, 3: 0.7}
    state = learner(recalls, pass_rate=0.88)
    rollout = Rollout(state, "history-rate", "same-cards", seed=0)
    rollout.run_day([answer(card, day=5) for card in recalls])
    assert fmean(shifted(p, rollout.offset) for p in recalls.values()) == (
        pytest.approx(0.88)
    )


def test_offset_for_rate_preserves_card_ranking() -> None:
    recalls = [0.2, 0.6, 0.9]
    moved = [shifted(p, offset_for_rate(recalls, 0.9)) for p in recalls]
    assert fmean(moved) == pytest.approx(0.9)
    assert moved == sorted(moved)


def test_balance_favours_passes_after_unexpected_failures() -> None:
    balance = Balance(expected_answers=10, prior_variance=0.1)
    assert balance.probability(0.9) == pytest.approx(0.9)
    balance.observe(0.9, passed=False)
    assert balance.probability(0.9) > 0.9


@pytest.mark.parametrize(
    ("previous", "day", "state"),
    [
        (answer(1, day=4), 5, 2),
        (answer(1, day=5, ease=1), 5, 3),
        (answer(1, day=5, ease=3), 5, 4),
        (answer(1, day=5, card_type=0), 5, 1),
    ],
    ids=["next-day", "after-again", "early-repeat", "still-learning"],
)
def test_simulated_answers_use_the_state_rwkv_was_trained_on(
    previous: Any, day: int, state: int
) -> None:
    row = answer_row(answer(9, day=day, at=600), previous, 3, 5000)
    assert (row.card_id, row.card_type) == (1, state)
    assert row.elapsed_days == day - previous.day_offset


def test_recent_answers_count_only_earlier_interday_reviews_in_the_deck() -> None:
    rows = [
        answer(1, day=100, ease=1, elapsed_days=3),
        answer(1, day=101, ease=3, elapsed_days=1),
        answer(2, day=101, ease=4, elapsed_days=5),
        answer(2, day=101, ease=1, elapsed_days=0),
        answer(3, day=79, ease=1, elapsed_days=5),
        answer(4, day=110, ease=1, elapsed_days=5),
    ]
    assert recent_answers(rows, [DECK], start=110, days=30) == (
        pytest.approx(2 / 3),
        (0.0, 0.5, 0.5),
    )
    with pytest.raises(ValueError, match="no earlier reviews"):
        recent_answers(rows, [DECK + 1], start=110, days=30)


def days_with_rates(
    rates: list[float], reviews: int = 60
) -> dict[int, tuple[int, int]]:
    return {day: (round(rate * reviews), reviews) for day, rate in enumerate(rates)}


def test_user_dynamics_expect_a_steady_learner_to_stay_steady() -> None:
    fitted = UserDynamics.fit(days_with_rates([0.9] * 60), start=60)
    assert fitted.trend == 0
    assert fitted.rate(60, 60) == pytest.approx(0.9, abs=0.01)
    assert fitted.rate(90, 60) == pytest.approx(0.9, abs=0.01)


def test_user_dynamics_recover_gradually_after_a_bad_spell() -> None:
    fitted = UserDynamics.fit(days_with_rates([0.9] * 85 + [0.6] * 5), start=90)
    soon, later = fitted.rate(90, 90), fitted.rate(110, 90)
    assert 0.55 < soon < 0.75
    assert soon + 0.05 < later < 0.9


def test_user_dynamics_continue_a_lasting_decline_but_flatten_it() -> None:
    rates = [0.92 - 0.003 * day for day in range(80)]
    fitted = UserDynamics.fit(days_with_rates(rates), start=80)
    first, week, month = (fitted.rate(80 + ahead, 80) for ahead in (0, 7, 30))
    assert first > week > month
    # Extending the line for 30 days would reach about 0.59.
    assert month > 0.61


def test_simulated_answers_take_a_duration_recorded_for_their_grade() -> None:
    durations = {(True, 1): [20_000], (True, 3): [4000], (False, 1): [9000]}
    slot = answer(1, day=5, duration_millis=1500)
    for recall, expected in ((0.0, 20_000), (1.0, 4000)):
        state = learner({1: recall}, durations=durations, shares=(0.0, 1.0, 0.0))
        Rollout(state, "current", "same-cards", seed=0).run_day([slot])
        assert state.last[1].duration_millis == expected


def test_recorded_answers_and_grades_without_history_keep_their_duration() -> None:
    slot = answer(1, day=5, ease=1, duration_millis=1500)
    state = learner({1: 0.0}, durations={(True, 1): [20_000]})
    Rollout(state, RECORDED, "same-cards", seed=0).run_day([slot])
    assert state.last[1].duration_millis == 1500
    state = learner({1: 0.0})
    Rollout(state, "current", "same-cards", seed=0).run_day([slot])
    assert state.last[1].duration_millis == 1500


def test_recent_durations_separate_first_answers_from_same_day_repeats() -> None:
    rows = [
        answer(1, day=100, ease=1, elapsed_days=3, duration_millis=8000),
        answer(1, day=100, ease=3, card_type=3, duration_millis=2000),
        answer(2, day=100, ease=3, card_type=0, duration_millis=7000),
        answer(3, day=110, ease=1, elapsed_days=5, duration_millis=6000),
    ]
    assert recent_durations(rows, [DECK], start=110, days=30) == {
        (True, 1): [8000],
        (False, 3): [2000],
    }
