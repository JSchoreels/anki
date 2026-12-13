# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest

from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import input_batches, queue_context, warmup
from aqt.rwkv_scheduler import (
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvStatefulReviewerBackend,
    prepare_reviewer_queue_order,
    rwkv_review_identity,
    rwkv_review_input,
    set_reviewer_backend,
    update_reviewer_scheduling_states,
)

from .reviewers import (
    _expected_preset_hash,
    _rwkv_card,
    _rwkv_queue_reviewer,
    _rwkv_review_input,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _SharedReviewRuntime


def test_prepare_reviewer_queue_order_works_with_rwkv_curve_disabled() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(retrievability={1: 0.80, 2: 0.20}[card.id])

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_curve_enabled=False,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == [1, 2]
    assert rpc.preset_id_calls == [[1, 2]]
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [(1, pytest.approx(0.80)), (2, pytest.approx(0.20))]


def test_prepare_reviewer_queue_order_uses_backend_deck_review_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.68 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewBatchSize": 64,
                "reviewOrder": 7,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", lambda reviewer: True)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False}
    ]
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.68)),
    ]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]


@pytest.mark.parametrize(
    "new_gather_priority",
    [
        rwkv_scheduler._NEW_GATHER_PRIORITY_ASCENDING_RETRIEVABILITY,
        rwkv_scheduler._NEW_GATHER_PRIORITY_DESCENDING_RETRIEVABILITY,
    ],
)
def test_prepare_reviewer_queue_order_scores_new_gather_retrievability(
    monkeypatch: pytest.MonkeyPatch,
    new_gather_priority: int,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.74, 0.51]

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=0,
                        card_queue=0,
                        card_due=50,
                        interval_days=0,
                        ease_factor=0,
                        reps=0,
                        lapses=0,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="new",
                        target_retention=0.86,
                        batch_size=512,
                    ),
                    SimpleNamespace(
                        card_id=2,
                        note_id=20,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=51,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    ),
                ],
                loaded_cards=2,
                cards_with_supported_state=2,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=0,
        new_gather_priority=new_gather_priority,
    )
    monkeypatch.setattr(
        warmup, "_prepare_reviewer_backend_for_review", lambda reviewer: True
    )
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", lambda reviewer: True)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rwkv_scheduler.reviewer_queue_order_enabled(reviewer)
    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": True}
    ]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in cast(list[object], rpc.calls[0]["scores"])
    ] == [(1, pytest.approx(0.74)), (2, pytest.approx(0.51))]
    assert runtime.query_inputs[0].current_normal_state_kind == "new"


def test_prepare_reviewer_queue_order_reuses_backend_deck_review_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        current_elapsed_seconds=39 * 86_400,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewBatchSize": 64,
                "reviewOrder": 7,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", lambda reviewer: True)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
        backend.review_input_answered(
            replace(runtime.query_inputs[0], is_query=False, ease=3)
        )
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False},
    ]
    assert len(rpc.calls) == 3
    assert [
        getattr(cast(list[object], call["scores"])[0], "retrievability")
        for call in rpc.calls
    ] == [pytest.approx(0.45), pytest.approx(0.45), pytest.approx(0.55)]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1,
        1,
    ]


def test_prepare_reviewer_queue_order_refreshes_answered_cached_backend_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(elapsed_days: int) -> SimpleNamespace:
        return SimpleNamespace(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=2,
            card_queue=2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42,
            current_state_kind="normal",
            current_normal_state_kind="review",
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_days * 86_400,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []
            self.card_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[row(39)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.card_row_calls.append(
                {
                    "card_ids": list(card_ids),
                    "include_suspended_review": include_suspended_review,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[row(0)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_min_intervening_reviews=2,
    )
    reviewer._answeredIds = []
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", lambda reviewer: True)
    dynamic_resolution_sizes: list[int] = []

    def resolve_dynamic_targets(
        reviewer: object,
        input_build: rwkv_scheduler.RwkvReviewInputBatchBuild,
    ) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        if input_build.dynamic_desired_retentions_resolved:
            return input_build
        dynamic_resolution_sizes.append(
            sum(len(inputs) for inputs in input_build.inputs_by_batch_size.values())
        )
        return replace(input_build, dynamic_desired_retentions_resolved=True)

    monkeypatch.setattr(
        queue_context,
        "_resolve_dynamic_desired_retentions_for_input_build",
        resolve_dynamic_targets,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
        reviewer._answeredIds.append(1)
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False},
    ]
    assert rpc.card_row_calls == [
        {
            "card_ids": [1],
            "include_suspended_review": False,
            "include_disabled_decks": False,
            "include_new_cards": False,
        }
    ]
    assert [
        review_input.current_elapsed_days for review_input in runtime.query_inputs
    ] == [
        39,
        0,
    ]
    assert dynamic_resolution_sizes == [1, 1]
    scores = cast(list[object], rpc.calls[-1]["scores"])
    assert scores[0].intervening_reviews == 0


def test_cached_queue_inputs_advance_elapsed_times_and_refresh_answered_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_000_000
    day = 0
    elapsed_since: dict[int, int | None] = {
        1: now - 100,
        2: now - 50,
        3: now - 86_395,
        4: None,
        5: now + 20,
    }
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))

    def row(card_id: int) -> SimpleNamespace:
        since = elapsed_since[card_id]
        elapsed = max(0, now - since) if since is not None else None
        is_new = card_id == 3
        return SimpleNamespace(
            card_id=card_id,
            note_id=card_id * 10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=0 if is_new else 2,
            card_queue=0 if is_new else 2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42 + day,
            current_state_kind="normal" if since is not None else "",
            current_normal_state_kind=("new" if is_new else "review")
            if since is not None
            else "",
            current_elapsed_days=(elapsed // 86_400 if is_new else 1 + day)
            if elapsed is not None
            else None,
            current_elapsed_seconds=elapsed,
            current_elapsed_since_secs=since,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_calls = 0
            self.card_calls: list[list[int]] = []
            self.fail_card_refresh = False

        def rwkv_review_input_rows_for_deck_review_queue(
            self, **_kwargs: object
        ) -> SimpleNamespace:
            self.deck_calls += 1
            return SimpleNamespace(rows=[row(card_id) for card_id in elapsed_since])

        def rwkv_review_input_rows_for_cards(self, **kwargs: object) -> SimpleNamespace:
            card_ids = list(cast(Sequence[int], kwargs["card_ids"]))
            self.card_calls.append(card_ids)
            if self.fail_card_refresh:
                raise RuntimeError("card refresh failed")
            return SimpleNamespace(rows=[row(card_id) for card_id in card_ids])

    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7, card_count=5)
    reviewer._answeredIds = []
    reviewer.mw.col.db.list = lambda *_args: [2]
    reviewer.mw.col.sched._timing_today = lambda: SimpleNamespace(
        days_elapsed=42 + day, next_day_at=(43 + day) * 86_400
    )

    def inputs() -> dict[int, RwkvReviewInput]:
        result = rwkv_scheduler._rwkv_review_input_batches_for_deck_review_queue(
            reviewer=reviewer,
            deck_id=100,
            batch_size_override=512,
            include_new_cards=True,
        )
        assert result is not None
        return dict(rwkv_scheduler._rwkv_review_input_build_inputs(result))

    initial = inputs()
    assert initial[1].current_elapsed_seconds == 100
    assert initial[3].current_elapsed_days == 0
    assert initial[4].current_elapsed_seconds is None

    now += 10
    aged = inputs()
    assert aged[1].current_elapsed_seconds == 110
    assert aged[1] == replace(initial[1], current_elapsed_seconds=110)
    assert aged[2].current_elapsed_seconds == 60
    assert aged[3].current_elapsed_seconds == 86_405
    assert aged[3].current_elapsed_days == 1
    assert aged[3] == replace(
        initial[3], current_elapsed_seconds=86_405, current_elapsed_days=1
    )
    assert aged[4].current_elapsed_seconds is None
    assert aged[5].current_elapsed_seconds == 0

    elapsed_since[2] = now
    reviewer._answeredIds.append(2)
    now += 7
    after_answer = inputs()
    assert after_answer[1].current_elapsed_seconds == 117
    assert after_answer[2].current_elapsed_seconds == 7
    assert after_answer[3].current_elapsed_seconds == 86_412

    now += 4
    later = inputs()
    assert later[2].current_elapsed_seconds == 11
    assert later[5].current_elapsed_seconds == 1
    assert rpc.deck_calls == 1
    assert rpc.card_calls == [[2]]

    day += 1
    now += 10
    after_rollover = inputs()
    assert after_rollover[1].current_elapsed_days == 2
    assert after_rollover[1].current_elapsed_seconds == 131
    assert rpc.deck_calls == 2

    elapsed_since[2] = now
    reviewer._answeredIds.append(2)
    rpc.fail_card_refresh = True
    after_failure = inputs()
    assert after_failure[2].current_elapsed_seconds == 0
    assert rpc.deck_calls == 3
    assert rpc.card_calls == [[2], [2]]


def test_cached_queue_inputs_add_newly_eligible_answered_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(card_id: int, elapsed_days: int) -> SimpleNamespace:
        return SimpleNamespace(
            card_id=card_id,
            note_id=card_id * 10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=2,
            card_queue=2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42,
            current_state_kind="normal",
            current_normal_state_kind="review",
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_days * 86_400,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.card_row_calls: list[list[int]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                rows=[row(1, 39)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.card_row_calls.append(list(card_ids))
            return SimpleNamespace(
                rows=[row(2, 0)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    backend = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_min_intervening_reviews=2,
    )
    reviewer._answeredIds = []
    monkeypatch.setattr(
        warmup,
        "_warm_up_reviewer_backend",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        reviewer._answeredIds.append(2)
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.card_row_calls == [[2]]
    assert set(rpc.active_scores) == {1, 2}


def test_cached_queue_input_refresh_retries_after_backend_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer._answeredIds = [2]
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    cached = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, _rwkv_review_input(card_id=1, note_id=10))]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = cached
    refreshed = replace(
        cached,
        inputs_by_batch_size={512: [(2, _rwkv_review_input(card_id=2, note_id=20))]},
    )
    responses = iter([None, refreshed])
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_from_backend_for_ids",
        lambda **kwargs: next(responses),
    )

    first = rwkv_scheduler._cached_rwkv_review_input_batch_build(reviewer, cache_key)
    second = rwkv_scheduler._cached_rwkv_review_input_batch_build(reviewer, cache_key)

    assert first is None
    assert second is not None
    assert second.session_answered_ids == (2,)
    assert {
        card_id
        for inputs in second.inputs_by_batch_size.values()
        for card_id, _ in inputs
    } == {1, 2}


def test_cached_queue_input_refresh_excludes_cards_from_other_decks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer._answeredIds = [2]
    reviewer.mw.col.db = SimpleNamespace(
        list=lambda sql: [] if "from cards" in sql else pytest.fail(sql)
    )
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    cached = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, _rwkv_review_input(card_id=1, note_id=10))]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = cached
    outside_input = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        identity=RwkvReviewIdentity(
            card_id=2,
            note_id=20,
            deck_id=200,
            preset_id=2000,
        ),
    )
    refreshed = replace(
        cached,
        inputs_by_batch_size={512: [(2, outside_input)]},
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_from_backend_for_ids",
        lambda **kwargs: refreshed,
    )

    result = rwkv_scheduler._cached_rwkv_review_input_batch_build(
        reviewer,
        cache_key,
    )

    assert result is not None
    assert {
        card_id
        for inputs in result.inputs_by_batch_size.values()
        for card_id, _ in inputs
    } == {1}
    assert result.session_answered_ids == (2,)


def test_current_deck_count_scoring_uses_active_reviewer_answered_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(elapsed_days: int) -> SimpleNamespace:
        return SimpleNamespace(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=2,
            card_queue=2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42,
            current_state_kind="normal",
            current_normal_state_kind="review",
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_days * 86_400,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.card_row_calls: list[list[int]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                rows=[row(39)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.card_row_calls.append(list(card_ids))
            return SimpleNamespace(
                rows=[row(0)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer._answeredIds = [1]
    reviewer.mw.reviewer = reviewer
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", lambda reviewer: True)
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_review",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        rwkv_scheduler.prepare_current_deck_review_queue_scores(
            reviewer.mw,
            reason="overview counts",
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.card_row_calls == [[1]]
    scores = cast(list[object], rpc.calls[-1]["scores"])
    assert scores[0].intervening_reviews == 0
    assert runtime.query_inputs[-1].current_elapsed_days == 0


def test_prepare_reviewer_queue_order_candidate_refresh_scores_stale_window() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(retrievability=card.id / 1000)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_candidate_refresh_enabled=True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        stale_scores = [(1, 0.99)] + [
            (card_id, card_id / 100) for card_id in range(2, 66)
        ]
        rwkv_scheduler._set_rwkv_review_queue_scores(
            reviewer,
            100,
            stale_scores,
            fresh_for_backend_state=False,
        )
        rpc.calls.clear()

        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == list(range(2, 66))
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    score_pairs = [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ]
    assert score_pairs[0] == (1, pytest.approx(0.99))
    assert score_pairs[1] == (2, pytest.approx(0.002))
    assert score_pairs[-1] == (65, pytest.approx(0.065))


def test_rwkv_candidate_refresh_relative_overdueness_uses_dynamic_dr() -> None:
    assert rwkv_scheduler._rwkv_review_candidate_refresh_card_ids(
        {"reviewOrder": 12},
        {1: 0.90, 2: 0.79},
        {1: 0.95, 2: 0.80},
        limit=1,
    ) == [1]


def test_ascending_refresh_keeps_leaders_and_checks_beyond_the_stale_window() -> None:
    # Equal scores follow the scheduler's card-ID tie break.
    scores = dict.fromkeys(range(30, 0, -1), 0.8)
    config = {"reviewOrder": 7, "rwkvReviewRefreshInterval": 3}
    reviewer = SimpleNamespace(_answeredIds=[25, 24, 23], card=SimpleNamespace(id=30))
    assert rwkv_scheduler._rwkv_reviewer_refresh_card_ids(
        reviewer, config, scores, None, limit=8
    ) == [1, 2, 3, 4, 5, 6, 9, 10, 30]
    # The final block overlaps its predecessor when fewer than eight blocks fit.
    assert rwkv_scheduler._rwkv_review_candidate_refresh_card_ids(
        config, dict.fromkeys(range(1, 12), 0.8), None, limit=8, refresh_round=2
    ) == [1, 2, 3, 4, 5, 6, 10, 11]
    assert rwkv_scheduler._rwkv_review_candidate_refresh_card_ids(
        config, scores, None, limit=8, refresh_round=8
    ) == list(range(1, 9))


@pytest.mark.parametrize("candidate_refresh", [False, True])
def test_busy_queue_refresh_preserves_installed_scores(candidate_refresh: bool) -> None:
    backend = SimpleNamespace(predict_review=MagicMock())
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_candidate_refresh_enabled=candidate_refresh,
    )
    scores = [(card_id, 0.7) for card_id in range(1, 66)]
    targets = {card_id: 0.8 for card_id, _ in scores}
    previous = set_reviewer_backend(backend)
    acquired = threading.Event()
    release = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            acquired.set()
            release.wait(timeout=5)

    worker = threading.Thread(target=hold_execution_lock)
    try:
        assert rwkv_scheduler._set_rwkv_review_queue_scores(
            reviewer, 100, scores, target_retentions_by_card_id=targets
        )
        rpc.calls.clear()
        worker.start()
        assert acquired.wait(timeout=5)

        settled = rwkv_scheduler.prepare_current_deck_review_queue_scores(reviewer.mw)

        assert rpc.calls == []
        assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(
            reviewer, 100
        ) == dict(scores)
        assert (
            rwkv_scheduler._rwkv_review_queue_target_map_for_deck(reviewer, 100)
            == targets
        )
        assert settled is False
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(timeout=5)
        set_reviewer_backend(previous)


def test_prepare_reviewer_queue_order_skips_when_instant_order_disabled() -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("RWKV-Instant scoring should be disabled")

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_instant_order_enabled=False,
    )
    previous_backend = set_reviewer_backend(Backend())
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    assert rpc.calls[0]["scores"] == []


@pytest.mark.parametrize(
    ("study_deck", "post_answer_r"),
    [(100, 0.95), (101, 0.95), (100, 0.55), (100, None)],
)
def test_refresh_answered_card_queue_score_replaces_or_removes_stale_score(
    study_deck: int,
    post_answer_r: float | None,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.retrievability_by_card_id: dict[int, float | None] = {1: 0.20, 2: 0.40}

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=self.retrievability_by_card_id[card.id]
            )

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        reviewer.cards[1].did = 101
        prepare_reviewer_queue_order(reviewer)
        reviewer.mw.col.decks.get_current_id = lambda: study_deck
        backend.retrievability_by_card_id[1] = post_answer_r
        rwkv_scheduler.refresh_answered_card_queue_score(reviewer, reviewer.cards[1])
    finally:
        set_reviewer_backend(previous_backend)

    assert len(rpc.calls) == 1
    assert len(rpc.patch_calls) == 1
    patch = rpc.patch_calls[0]
    assert patch.deck_id == 100
    assert patch.card_id == 1
    expected_scores = {2: 0.40}
    if post_answer_r is not None:
        expected_scores[1] = post_answer_r
    assert rpc.active_scores == pytest.approx(expected_scores)


def test_prepare_reviewer_queue_order_batches_with_deck_option() -> None:
    class Backend:
        def __init__(self) -> None:
            self.batch_card_ids: list[list[int]] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("single-card prediction should not be used")

        def predict_reviews(self, candidates) -> list[RwkvReviewPrediction]:
            self.batch_card_ids.append(
                [getattr(getattr(candidate, "card"), "id") for candidate in candidates]
            )
            return [
                RwkvReviewPrediction(retrievability=0.50) for candidate in candidates
            ]

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_config_in_other=True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.batch_card_ids == [list(range(1, 65)), [65]]
    assert rpc.preset_id_calls == [list(range(1, 66))]
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert len(scores) == 65


def test_prepare_reviewer_queue_order_uses_per_card_scheduling_states() -> None:
    class Backend:
        def __init__(self) -> None:
            self.elapsed_by_card_id: dict[int, int | None] = {}

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            identity = rwkv_review_identity(reviewer, card)
            assert identity is not None
            review_input = rwkv_review_input(
                reviewer=reviewer,
                card=card,
                identity=identity,
                ease=None,
            )
            self.elapsed_by_card_id[card.id] = review_input.current_elapsed_days
            return RwkvReviewPrediction(retrievability=0.50)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.elapsed_by_card_id == {1: 4, 2: 1}


def test_prepare_reviewer_queue_order_uses_unknown_elapsed_without_history() -> None:
    class Backend:
        def __init__(self) -> None:
            self.inputs_by_card_id: dict[int, RwkvReviewInput] = {}

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            identity = rwkv_review_identity(reviewer, card)
            assert identity is not None
            self.inputs_by_card_id[card.id] = rwkv_review_input(
                reviewer=reviewer,
                card=card,
                identity=identity,
                ease=None,
            )
            return RwkvReviewPrediction(retrievability=0.50)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        latest_review_elapsed_days_by_card={},
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert {
        card_id: review_input.current_elapsed_days
        for card_id, review_input in backend.inputs_by_card_id.items()
    } == {1: None, 2: None}
    assert {
        card_id: review_input.current_state_kind
        for card_id, review_input in backend.inputs_by_card_id.items()
    } == {1: None, 2: None}


def test_prepare_reviewer_queue_order_supports_due_day_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _SharedReviewRuntime()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=0)
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", lambda reviewer: True)
    previous_backend = set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rwkv_scheduler.reviewer_queue_order_enabled(reviewer)
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in cast(list[object], rpc.calls[0]["scores"])
    ] == [(1, pytest.approx(0.45)), (2, pytest.approx(0.45))]


def test_reviewer_rwkv_uses_resolved_fsrs_preset_for_card() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(resolved_preset_id="addon:test:medical")
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)

    assert runtime.query_inputs[0].identity.preset_id == _expected_preset_hash(
        "addon:test:medical"
    )
