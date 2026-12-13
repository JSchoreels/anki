# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import SimpleNamespace

import pytest

from anki import scheduler_pb2
from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import input_batches, queue_context, queue_scores, statistics, warmup
from aqt.rwkv_scheduler import (
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    prepare_stats_retrievability_scores,
    set_reviewer_backend,
)

from .reviewers import _rwkv_queue_reviewer, _rwkv_review_input, _RwkvQueueScoreRpc


@pytest.mark.parametrize("enforce_grade_order", [True, False])
def test_backend_review_input_rows_preserve_grade_order(
    enforce_grade_order: bool,
) -> None:
    object_input = rwkv_scheduler._rwkv_review_input_from_backend_row(
        SimpleNamespace(card_id=1, enforce_grade_order=enforce_grade_order)
    )
    proto_input = rwkv_scheduler._rwkv_review_input_from_backend_proto_row(
        scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row(
            card_id=1,
            enforce_grade_order=enforce_grade_order,
        )
    )

    assert object_input is not None
    assert object_input.enforce_grade_order is enforce_grade_order
    assert proto_input.enforce_grade_order is enforce_grade_order


def test_backend_review_input_rows_default_to_enforced_grade_order() -> None:
    object_input = rwkv_scheduler._rwkv_review_input_from_backend_row(
        SimpleNamespace(card_id=1)
    )
    proto_input = rwkv_scheduler._rwkv_review_input_from_backend_proto_row(
        scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row(card_id=1)
    )

    assert object_input is not None
    assert object_input.enforce_grade_order is True
    assert proto_input.enforce_grade_order is True


def test_backend_row_failure_logs_exception_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Backend:
        def rwkv_review_input_rows_for_cards_raw(self, message: bytes) -> bytes:
            raise RuntimeError("backend row failure")

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        response = rwkv_scheduler._rwkv_review_input_rows_backend_response(
            Backend(),
            card_ids=[1],
            include_suspended_review=False,
            include_new_cards=False,
        )

    assert response is None
    record = next(
        record
        for record in caplog.records
        if record.message == "failed to load RWKV review input rows from backend"
    )
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError


def test_rwkv_resolved_preset_cache_invalidates_selected_cards() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1, 2]) == {
        1: "1000",
        2: "1000",
    }
    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1, 2]) == {
        1: "1000",
        2: "1000",
    }

    rwkv_scheduler._invalidate_resolved_preset_id_cache(reviewer, card_ids=[1])

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1, 2]) == {
        1: "1000",
        2: "1000",
    }
    assert rpc.preset_id_calls == [[1, 2], [1]]


def test_prepare_stats_retrievability_scores_ignores_review_order() -> None:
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
            return RwkvReviewPrediction(
                retrievability={1: 0.75, 3: 0.25, 4: 0.55, 5: 0.71}[card.id]
            )

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            if deck_id == 100:
                return {"id": 1000, "rwkvReviewEnabled": True}
            if deck_id == 200:
                return {"id": 2000, "rwkvReviewEnabled": False}
            if deck_id == 300:
                return {
                    "id": 3000,
                    "other": {"jschoreels.fsrs": {"rwkv_review_enabled": True}},
                }
            if deck_id == 400:
                return {
                    "id": 4000,
                    "other": {"jschoreels.rwkv": {"rwkv_review_enabled": True}},
                }
            raise AssertionError(f"unexpected deck {deck_id}")

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            raise AssertionError("stats graph scores should bulk-load card rows")

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                assert "ease between 1 and 4" in sql
                assert "type = 4" in sql
                return []
            assert "from cards" in sql
            assert "id in (1,2,3,4,5)" in sql
            assert "type = 2 and queue in (2, -1)" in sql
            assert "type = 1 and queue in (1, 3)" in sql
            assert "type = 3 and queue in (1, 3)" in sql
            return [
                (1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (2, 20, 200, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (3, 30, 300, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (4, 40, 400, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (5, 50, 100, 0, 2, -1, 50, 0, 4, 2500, 5, 1, ""),
            ]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search == "rated:7"
            assert order is False
            return [1, 2, 3, 4, 5]

        def get_card(self, card_id: int) -> SimpleNamespace:
            raise AssertionError("stats graph scores should bulk-load card rows")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == [1, 3, 4, 5]
    assert rpc.preset_id_calls == [[1, 3, 4, 5]]
    assert rpc.calls == []
    assert len(rpc.stats_calls) == 1
    assert rpc.stats_calls[0]["search"] == "rated:7"
    scores = rpc.stats_calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.75)),
        (3, pytest.approx(0.25)),
        (4, pytest.approx(0.55)),
        (5, pytest.approx(0.71)),
    ]


@pytest.mark.parametrize(
    ("search", "instant_due", "curve_due"),
    [
        ("deck:current is:rwkv:due", True, False),
        ("deck:current -is:rwkv:due", True, False),
        ("deck:current IS:RWKV-CURVE:DUE", False, True),
        ("tag:prefix-is:rwkv:due", False, False),
    ],
)
def test_rwkv_due_search_detection(
    search: str,
    instant_due: bool,
    curve_due: bool,
) -> None:
    assert rwkv_scheduler._search_uses_rwkv_instant_due(search) is instant_due
    assert rwkv_scheduler._search_uses_rwkv_curve_due(search) is curve_due


@pytest.mark.parametrize(
    ("search", "expected"),
    [
        ("is:due", True),
        ("deck:current -is:due", True),
        ("(IS:DUE OR is:new)", True),
        ('"is:due"', True),
        ("is:fsrs:due", False),
        ("is:rwkv:due", False),
        ("is:rwkv-curve:due", False),
        ("tag:x-is:due", False),
        ("front:is:due", False),
        ("is:dues", False),
    ],
)
def test_smart_due_search_detection(search: str, expected: bool) -> None:
    assert rwkv_scheduler._search_uses_smart_due(search) is expected


@pytest.mark.parametrize(
    ("search", "instant_presets", "expected"),
    [
        ("deck:current is:due", True, True),
        # Without RWKV-Instant presets, `is:due` is the stored due date.
        ("deck:current is:due", False, False),
        ("deck:current is:fsrs:due", True, False),
        ("is:rwkv:due", False, True),
        ("is:rwkv-curve:due", False, True),
        ("prop:rwkv:r<0.9", False, True),
        ("prop:r<0.9", True, False),
    ],
)
def test_browser_search_needs_rwkv_scores(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
    instant_presets: bool,
    expected: bool,
) -> None:
    config_reads: list[object] = []

    def instant_due_enabled(reviewer: object) -> bool:
        config_reads.append(reviewer)
        return instant_presets

    monkeypatch.setattr(statistics, "rwkv_instant_due_enabled", instant_due_enabled)

    assert rwkv_scheduler.search_needs_rwkv_scores(object(), search) is expected
    if not rwkv_scheduler._search_uses_smart_due(search):
        assert config_reads == []


def test_rwkv_instant_due_enabled_reads_deck_presets() -> None:
    def collection(configs: list[dict[str, object]]) -> SimpleNamespace:
        return SimpleNamespace(
            mw=SimpleNamespace(
                col=SimpleNamespace(
                    decks=SimpleNamespace(all_config=lambda: configs),
                    get_config=lambda _key: None,
                )
            )
        )

    instant = {"rwkvReviewEnabled": False, "rwkvReviewInstantOrderEnabled": True}
    curve_only = {"rwkvReviewEnabled": True, "rwkvReviewInstantOrderEnabled": False}

    assert rwkv_scheduler.rwkv_instant_due_enabled(collection([instant])) is True
    assert rwkv_scheduler.rwkv_instant_due_enabled(collection([curve_only])) is False
    assert rwkv_scheduler.rwkv_instant_due_enabled(collection([])) is False


@pytest.mark.parametrize(
    "search",
    ["deck:current is:rwkv:due", "deck:current is:due"],
)
def test_prepare_stats_due_search_transports_dynamic_desired_retention(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.review_inputs: list[RwkvReviewInput] = []

        def state_generation(self) -> int:
            return 0

        def cached_review_input_predictions(
            self,
            inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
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
            requests: Sequence[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.review_inputs.extend(request.review_input for request in requests)
            return [RwkvReviewPrediction(retrievability=0.60) for _request in requests]

    base_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        target_retentions=(0.90, 0.90, 0.90, 0.90),
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, base_input)]},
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
    rpc = _RwkvQueueScoreRpc()
    col = SimpleNamespace(
        _backend=rpc,
        db=object(),
        sched=SimpleNamespace(
            _timing_today=lambda: SimpleNamespace(
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )
        ),
        get_card=lambda card_id: SimpleNamespace(id=card_id),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))

    def dynamic_desired_retention(
        *,
        collection: object,
        cards: Sequence[object],
        current_desired_retentions: Mapping[int, float | None],
    ) -> dict[int, SimpleNamespace]:
        assert collection is col
        assert [getattr(card, "id") for card in cards] == [1]
        assert current_desired_retentions == {1: pytest.approx(0.90)}
        return {1: SimpleNamespace(desired_retention=0.40)}

    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda _reviewer: True,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_search",
        lambda **_kwargs: input_build,
    )
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_info_for_cards_resolver",
        lambda: dynamic_desired_retention,
    )
    monkeypatch.setattr(
        queue_scores,
        "_fresh_rwkv_review_queue_score_map",
        lambda _reviewer: {},
    )
    # A preset uses RWKV-Instant, so plain `is:due` needs eligibility inputs.
    monkeypatch.setattr(statistics, "rwkv_instant_due_enabled", lambda _r: True)

    backend = Backend()
    previous_backend = set_reviewer_backend(backend)
    try:
        status = prepare_stats_retrievability_scores(reviewer, search)
    finally:
        set_reviewer_backend(previous_backend)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert rpc.stats_calls[0]["instant_due"] is True
    assert len(backend.review_inputs) == 1
    assert backend.review_inputs[0].target_retentions == pytest.approx(
        (0.40, 0.40, 0.40, 0.40)
    )
    assert len(rpc.stats_calls) == 1
    scores = rpc.stats_calls[0]["scores"]
    assert isinstance(scores, list)
    assert len(scores) == 1
    score = scores[0]
    assert getattr(score, "retrievability") == pytest.approx(0.60)
    assert score.HasField("target_retention")
    assert getattr(score, "target_retention") == pytest.approx(0.40)
