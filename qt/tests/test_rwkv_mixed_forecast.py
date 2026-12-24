# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from anki import deck_config_pb2, decks_pb2
from aqt import rwkv_scheduler
from aqt.rwkv_srs_benchmark import _RustRwkvRuntime


def _runtime(model: str, instant: str | None = None) -> _RustRwkvRuntime:
    weights = Path(__file__).parents[1] / "aqt" / "rwkv_inference"
    return _RustRwkvRuntime(
        model_path=weights / model / "weights.f32.bin",
        instant_model_path=weights / instant / "weights.f32.bin" if instant else None,
        model=model,
        instant_model=instant,
        state_precision="compact_lowrank",
        target_retention=0.9,
        max_interval_days=36500,
    )


def _card(deck: int, due: int) -> rwkv_scheduler.RwkvForecastCardInput:
    query = rwkv_scheduler.RwkvReviewInput(
        identity=rwkv_scheduler.RwkvReviewIdentity(
            card_id=100 + deck, note_id=101, deck_id=deck, preset_id=deck
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=2,
        card_queue=2,
        card_due=100 + due,
        interval_days=5,
        ease_factor=2500,
        reps=3,
        lapses=0,
        day_offset=100,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=5,
        current_elapsed_seconds=432_000,
    )
    return rwkv_scheduler.RwkvForecastCardInput(
        review_input=query,
        due_day=due,
        group=deck,
        desired_retention=0.01,
        scheduler=rwkv_scheduler.RWKV_FORECAST_SCHEDULER_RWKV,
    )


def _forecast(runtime: _RustRwkvRuntime, target: float, fsrs: bool) -> Any:
    # The Instant child and Curve parent share one daily review slot.
    decks = [
        decks_pb2.Deck(id=i, name=name, normal=decks_pb2.Deck.Normal(config_id=i))
        for i, name in [(1, "Study::Instant"), (2, "Study")]
    ]
    presets = [
        deck_config_pb2.DeckConfig(
            id=i,
            config=deck_config_pb2.DeckConfig.Config(
                rwkv_review_instant_order_enabled=i == 1,
                rwkv_review_minimum_reviews_per_day=int(i == 1),
                rwkv_review_enabled=True,
                reviews_per_day=1,
                maximum_review_interval=36500,
                fsrs_minimum_interval_secs=86400,
                initial_ease=2.5,
            ),
        )
        for i in (1, 2)
    ]
    curve = _card(2, 1)
    curve = replace(
        curve, review_input=replace(curve.review_input, target_retentions=(target,) * 4)
    )
    return runtime.forecast_instant_workload(
        cards=[_card(1, 30), curve],
        decks=[deck.SerializeToString() for deck in decks],
        deck_configs=[preset.SerializeToString() for preset in presets],
        study_deck_id=1,
        instant_decks={1},
        timing_patterns=[[(10_000, 2000), (15_000, 2000)]],
        timing_pattern_success_shares=[(0.0, 1.0, 0.0)],
        intervening_reviews={},
        latest_answers_today={},
        days=3,
        paths=1,
        seed=0,
        today=100,
        new_cards_ignore_review_limit=False,
        fsrs_enabled=fsrs,
        fsrs_learning_queues_disabled=True,
        fsrs_short_term_with_steps_enabled=True,
        learn_ahead_secs=0,
        day_start_secs=0,
        now_millis=0,
        same_day_allowed=False,
        min_intervening_reviews=0,
        min_elapsed_secs=0,
        refresh_interval=1,
        candidate_refresh_enabled=True,
        candidate_refresh_limit=64,
        precompute_next_card=True,
        review_order=7,
        review_model=SimpleNamespace(grade_seconds=(1.0,) * 4, bucket_probabilities={}),
    )


@pytest.mark.parametrize("instant", [None, "sm204tio"])
@pytest.mark.parametrize("fsrs", [False, True])
def test_mixed_forecast_shares_limits_and_uses_curve_dates(
    instant: str | None, fsrs: bool
) -> None:
    runtime = _runtime("sm209tth", instant)
    queries = [_card(i, 0).review_input for i in (1, 2)]
    runtime.warm_up_reviews(
        [replace(q, is_query=False, ease=3, duration_millis=5000) for q in queries],
        return_snapshot=False,
    )
    before = [runtime.warm_up_state(q) for q in queries]
    later = _forecast(runtime, 0.01, fsrs)
    sooner = _forecast(runtime, 0.99999, fsrs)
    # The minimum pulls the future Instant card today. The Curve card
    # takes tomorrow's slot and only returns on day 2 at high retention.
    assert [(group, done) for group, _, done, _ in later[2]] == [
        (1, [1, 0, 1]),
        (2, [0, 1, 0]),
    ]
    assert [(group, done) for group, _, done, _ in sooner[2]] == [
        (1, [1, 0, 0]),
        (2, [0, 1, 1]),
    ]
    assert _forecast(runtime, 0.01, fsrs) == later
    assert [runtime.warm_up_state(q) for q in queries] == before


@pytest.mark.parametrize("instant", [True, False])
def test_review_limit_override_caps_separate_deck_trees_together(
    instant: bool,
) -> None:
    runtime = _runtime("sm209tth")
    cards = []
    for deck in (1, 2):
        base = _card(deck, 0)
        for index in range(12):
            identity = replace(
                base.review_input.identity,
                card_id=1000 * deck + index,
                note_id=1000 * deck + index,
            )
            cards.append(
                replace(
                    base,
                    desired_retention=0.99999,
                    review_input=replace(base.review_input, identity=identity),
                )
            )
    runtime.warm_up_reviews(
        [
            replace(card.review_input, is_query=False, ease=3, duration_millis=5000)
            for card in cards
        ],
        return_snapshot=False,
    )
    # Each deck allows two reviews, and one was already done in the first.
    decks = [
        decks_pb2.Deck(
            id=i,
            name=name,
            normal=decks_pb2.Deck.Normal(config_id=1, review_limit=2),
            common=decks_pb2.Deck.Common(
                last_day_studied=100, review_studied=int(i == 1)
            ),
        ).SerializeToString()
        for i, name in [(1, "A"), (2, "B")]
    ]
    preset = deck_config_pb2.DeckConfig(
        id=1,
        config=deck_config_pb2.DeckConfig.Config(
            rwkv_review_instant_order_enabled=instant,
            rwkv_review_enabled=not instant,
            reviews_per_day=200,
            maximum_review_interval=36500,
            initial_ease=2.5,
        ),
    ).SerializeToString()
    review_model = SimpleNamespace(grade_seconds=(1.0,) * 4, bucket_probabilities={})

    def done(review_limit: tuple[int, int | None] | None) -> list[float]:
        common: dict[str, Any] = dict(
            cards=cards,
            days=2,
            paths=1,
            seed=0,
            new_cards_ignore_review_limit=False,
            review_order=0,
            review_model=review_model,
            review_limit=review_limit,
            include_memorized=True,
        )
        output: Any
        if instant:
            output = runtime.forecast_instant_workload(
                **common,
                decks=decks,
                deck_configs=[preset],
                study_deck_id=1,
                instant_decks={1, 2},
                timing_patterns=[[(10_000, 2000), (15_000, 2000)]],
                timing_pattern_success_shares=[(0.0, 1.0, 0.0)],
                intervening_reviews={},
                latest_answers_today={},
                today=100,
                fsrs_enabled=False,
                fsrs_learning_queues_disabled=False,
                fsrs_short_term_with_steps_enabled=True,
                learn_ahead_secs=0,
                day_start_secs=0,
                now_millis=0,
                same_day_allowed=False,
                min_intervening_reviews=100,
                min_elapsed_secs=0,
                refresh_interval=1,
                candidate_refresh_enabled=False,
                candidate_refresh_limit=64,
                precompute_next_card=True,
            )
        else:
            output = runtime.forecast_workload(
                **common,
                groups=[],
                deck_limits=(decks, [preset], 100),
                default_review_limit=9999,
                default_new_limit=0,
                max_interval=36500,
                suspend_after_lapses=None,
                state_update_interval=1,
            )
        for day in output[1]:
            assert 0 < day[7][0] <= len(cards)
        return [day[2][0] for day in output[1]]

    assert done(None) == [3, 4]
    assert done((7, None)) == [6, 7]


def test_mixed_forecast_requires_a_trained_curve_model() -> None:
    with pytest.raises(Exception, match="need the RWKV-Curve model"):
        _forecast(_runtime("sm204tio"), 0.9, False)
