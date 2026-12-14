# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
from collections.abc import Sequence
from types import SimpleNamespace

import pytest

from anki import scheduler_pb2
from aqt import rwkv_scheduler
from aqt.rwkv import input_batches
from aqt.rwkv import prediction_batches as prediction_batches_module
from aqt.rwkv_scheduler import (
    RwkvIntervalOverride,
    RwkvReviewCandidate,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    set_reviewer_backend,
)

from .reviewers import _rwkv_review_input, _RwkvQueueScoreRpc


def test_rwkv_reschedule_items_use_current_interval_and_s90() -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("reschedule should batch predictions")

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            return [
                RwkvReviewPrediction(
                    retrievability=0.50,
                    current_interval=11 + candidate.card.id,
                    current_s90=21 + candidate.card.id,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=999,
                        easy=4,
                    ),
                    s90_overrides=RwkvIntervalOverride(
                        again=5,
                        hard=6,
                        good=999,
                        easy=8,
                    ),
                )
                for candidate in candidates
            ]

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            if deck_id == 100:
                return {
                    "id": 1000,
                    "rwkvReviewEnabled": True,
                    "rwkvReviewBatchSize": 64,
                }
            if deck_id == 200:
                return {
                    "id": 2000,
                    "rwkvReviewEnabled": False,
                    "rwkvReviewInstantOrderEnabled": True,
                }
            raise AssertionError(f"unexpected deck {deck_id}")

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            assert "id in (1,2,3)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [
                (1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data),
                (2, 20, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data),
                (3, 30, 200, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data),
            ]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(Backend())
    try:
        items = rwkv_scheduler._rwkv_review_reschedule_items(reviewer, [1, 2, 3])
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.preset_id_calls == [[1, 2, 3]]
    assert [
        (item.card_id, item.interval_days, item.elapsed_days, item.s90)
        for item in items
    ] == [
        (1, 12, 39, 22),
        (2, 13, 39, 23),
    ]


def _reschedule_inputs(count: int) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
    inputs = [
        (card_id, _rwkv_review_input(card_id=card_id, note_id=card_id + 1000))
        for card_id in range(1, count + 1)
    ]
    return rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={8192: inputs},
        loaded_rows=len(inputs),
        parsed_cards=len(inputs),
        cards_with_state=len(inputs),
        disabled_config_cards=0,
        eligible_cards=len(inputs),
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )


def test_rwkv_reschedule_uses_fixed_batch_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_build = _reschedule_inputs(129)
    prediction_batches: list[tuple[int, int]] = []

    def predict(
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        *,
        batch_size: int,
        wait_timeout_seconds: float | None = None,
    ) -> list[RwkvReviewPrediction]:
        prediction_batches.append((len(inputs_by_card_id), batch_size))
        return [
            RwkvReviewPrediction(
                retrievability=0.5,
                current_interval=10,
                current_s90=20,
            )
            for _ in inputs_by_card_id
        ]

    monkeypatch.setattr(
        prediction_batches_module,
        "_rwkv_review_predictions_for_inputs",
        predict,
    )

    progress = []
    items = rwkv_scheduler._rwkv_review_reschedule_items_from_input_build(
        input_build,
        progress=lambda label, value, total: progress.append((value, total)),
    )

    assert len(items) == 129
    assert prediction_batches == [(128, 128), (1, 128)]
    assert progress == [(128, 129), (129, 129)]


@pytest.mark.parametrize("with_token", [False, True])
def test_unavailable_predictions_discard_partial_reschedule_and_allow_deck_fallback(
    monkeypatch: pytest.MonkeyPatch, with_token: bool
) -> None:
    build = _reschedule_inputs(129)
    decks = SimpleNamespace(
        config_dict_for_deck_id=lambda did: {"rwkvReviewEnabled": True}
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=decks)))
    token = SimpleNamespace(backend=object()) if with_token else None
    monkeypatch.setattr(
        prediction_batches_module,
        "_reviewer_backend_accepts_review_inputs",
        lambda backend: True,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_deck_review_queue",
        lambda **kwargs: build,
    )

    def predict(batch, *, batch_size, state_token=None):
        assert state_token is token
        if batch[0][0] == 129:
            return None
        return [
            RwkvReviewPrediction(
                retrievability=0.5, current_interval=10, current_s90=20
            )
        ] * len(batch)

    monkeypatch.setattr(
        prediction_batches_module, "_rwkv_review_predictions_for_inputs", predict
    )
    progress = []
    assert (
        rwkv_scheduler._rwkv_review_reschedule_items_for_deck(
            reviewer,
            100,
            state_token=token,
            progress=lambda label, value, total: progress.append((value, total)),
        )
        is None
    )
    assert progress == [(None, None), (128, 129)]

    items = rwkv_scheduler._rwkv_review_reschedule_items_from_input_build(
        build, state_token=token
    )
    assert items == (None if with_token else [])


def test_rwkv_reschedule_card_ids_use_requested_deck_tree() -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "did in (100,101)" in sql
            assert "queue = ?" in sql
            assert args == (2,)
            return [1, 2]

    class Decks:
        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100, 101]

    mw = SimpleNamespace(col=SimpleNamespace(db=DB(), decks=Decks()))

    assert rwkv_scheduler._rwkv_review_reschedule_card_ids(mw, deck_id=100) == [
        1,
        2,
    ]


def test_rwkv_reschedule_items_use_backend_deck_review_rows() -> None:
    class Backend:
        def __init__(self) -> None:
            self.requests: list[RwkvReviewPredictionRequest] = []

        def cached_review_input_predictions(
            self,
            inputs_by_index: list[tuple[int, RwkvReviewInput]],
        ) -> tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewPredictionRequest]],
            int,
        ]:
            return (
                [None] * len(inputs_by_index),
                [
                    (
                        index,
                        RwkvReviewPredictionRequest(review_input=review_input),
                    )
                    for index, review_input in inputs_by_index
                ],
                0,
            )

        def predict_review_requests(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.requests.extend(requests)
            return [
                RwkvReviewPrediction(
                    retrievability=0.50,
                    current_interval=10 + request.review_input.identity.card_id,
                    current_s90=20 + request.review_input.identity.card_id,
                )
                for request in requests
            ]

    class Rpc:
        def __init__(self) -> None:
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
                        preset_id="1000",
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
                        batch_size=64,
                    ),
                    SimpleNamespace(
                        card_id=2,
                        note_id=20,
                        deck_id=101,
                        preset_id="1000",
                        card_type=2,
                        card_queue=2,
                        card_due=52,
                        interval_days=6,
                        ease_factor=2400,
                        reps=7,
                        lapses=0,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=36,
                        target_retention=0.86,
                        batch_size=64,
                    ),
                ],
                loaded_cards=2,
                cards_with_supported_state=2,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=3,
            )

    rpc = Rpc()

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {
                "id": deck_id * 10,
                "rwkvReviewEnabled": deck_id == 100,
                "rwkvReviewInstantOrderEnabled": deck_id == 101,
            }

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc, decks=Decks()))
    )
    backend = Backend()
    previous_backend = set_reviewer_backend(backend)
    try:
        items = rwkv_scheduler._rwkv_review_reschedule_items_for_deck(
            reviewer,
            100,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False}
    ]
    assert [request.review_input.identity.card_id for request in backend.requests] == [
        1,
    ]
    assert [
        (
            item.card_id,
            item.interval_days,
            item.elapsed_days,
            item.s90,
            item.target_retention,
        )
        for item in items or []
    ] == [
        (1, 11, 39, 21, pytest.approx(0.86)),
    ]


def test_apply_rwkv_review_reschedule_includes_target_retention() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.requests: list[scheduler_pb2.RwkvReviewRescheduleRequest] = []

        def apply_rwkv_review_reschedule_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewRescheduleRequest()
            request.ParseFromString(message)
            self.requests.append(request)
            return b""

    rpc = Rpc()
    mw = SimpleNamespace(col=SimpleNamespace(_backend=rpc))

    rwkv_scheduler._apply_rwkv_review_reschedule(
        mw,
        [
            rwkv_scheduler.RwkvReviewRescheduleItem(
                card_id=1,
                interval_days=12,
                elapsed_days=4,
                s90=9.5,
                target_retention=0.50,
            )
        ],
    )

    item = rpc.requests[0].items[0]
    assert item.card_id == 1
    assert item.target_retention == pytest.approx(0.50)
