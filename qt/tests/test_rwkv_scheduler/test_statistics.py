# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from anki.consts import CARD_TYPE_LRN, CARD_TYPE_RELEARNING, QUEUE_TYPE_LRN
from aqt import rwkv_scheduler
from aqt.rwkv import graph_inputs, statistics, warmup
from aqt.rwkv_scheduler import (
    RwkvReviewIdentity,
    RwkvReviewPredictionRequest,
    RwkvStatefulReviewerBackend,
    prepare_stats_retrievability_scores,
    set_reviewer_backend,
)

from .reviewers import _RwkvQueueScoreRpc
from .runtimes import _SharedReviewRuntime


def test_learning_state_only_needs_seconds_but_relearning_requires_day_boundary(
    monkeypatch,
):
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: 10_000.0)
    row = (
        1,
        10,
        100,
        0,
        CARD_TYPE_LRN,
        QUEUE_TYPE_LRN,
        7,
        0,
        9,
        2500,
        3,
        1,
        '{"lrt": 9970}',
    )
    card = graph_inputs._stats_graph_card_from_row(row)
    without_day_boundary = SimpleNamespace(days_elapsed=42)
    states = graph_inputs._stats_graph_scheduling_states(card, without_day_boundary)
    assert states.current.normal.learning.elapsed_secs == 30

    relearning = graph_inputs._stats_graph_card_from_row(
        (*row[:4], CARD_TYPE_RELEARNING, *row[5:])
    )
    states = graph_inputs._stats_graph_scheduling_states(
        relearning, without_day_boundary
    )
    assert states.current.WhichOneof("kind") is None
    states = graph_inputs._stats_graph_scheduling_states(
        relearning, SimpleNamespace(next_day_at=9970 + 2 * 86_400)
    )
    assert states.current.normal.relearning.learning.elapsed_secs == 30
    review = states.current.normal.relearning.review
    assert (
        review.scheduled_days,
        review.elapsed_days,
        review.ease_factor,
        review.lapses,
    ) == (9, 2, 2.5, 1)


def test_stats_score_transport_includes_due_metadata() -> None:
    class Backend:
        def __init__(self) -> None:
            self.scores: list[object] = []
            self.instant_due: bool | None = None

        def set_rwkv_stats_graph_scores(
            self,
            *,
            search: str,
            scores: list[object],
            instant_due: bool,
        ) -> None:
            assert search == "is:rwkv:due"
            self.scores = scores
            self.instant_due = instant_due

    backend = Backend()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )
    rwkv_scheduler._set_rwkv_stats_graph_scores(
        reviewer,
        "is:rwkv:due",
        [(1, 0.7), (2, 0.9)],
        target_retentions_by_card_id={1: 0.8},
        intervening_reviews_by_card_id={1: 3},
        curve_due_card_ids={2},
        curve_retrievabilities_by_card_id={1: 0.6},
        instant_due=True,
    )
    assert backend.instant_due is True

    first, second = backend.scores
    assert getattr(first, "target_retention") == pytest.approx(0.8)
    assert getattr(first, "intervening_reviews") == 3
    assert getattr(first, "curve_retrievability") == pytest.approx(0.6)
    assert not first.HasField("curve_due")
    assert second.HasField("curve_due")
    assert getattr(second, "curve_due") is True


def test_stats_graph_scores_build_direct_review_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.64 for _ in requests]

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewFirstReviewElapsedFromCardCreation": True,
                "desiredRetention": 0.86,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=SimpleNamespace(),
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(
        graph_inputs,
        "_stats_graph_scheduling_states",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("stats scoring should build RWKV inputs directly")
        ),
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer, card_ids=[1]
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.64))]
    assert len(runtime.query_inputs) == 1
    review_input = runtime.query_inputs[0]
    assert review_input.identity == RwkvReviewIdentity(
        card_id=1,
        note_id=10,
        deck_id=100,
        preset_id=1000,
    )
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "review"
    assert review_input.current_elapsed_days == 39
    assert review_input.target_retentions == (0.86, 0.86, 0.86, 0.86)


def test_stats_graph_scores_build_direct_new_card_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    card_id = (now - 90_000) * 1000

    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.83 for _ in requests]

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewFirstReviewElapsedFromCardCreation": True,
                "desiredRetention": 0.86,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=now,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            return [(card_id, 10, 100, 0, 0, 0, 50, 0, 0, 0, 0, 0, "")]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=SimpleNamespace(),
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[card_id],
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(card_id, pytest.approx(0.83))]
    assert len(runtime.query_inputs) == 1
    review_input = runtime.query_inputs[0]
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_stats_graph_scores_backend_card_rows_can_include_new_cards() -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.83 for _ in requests]

    class Rpc:
        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            assert card_ids == [1]
            assert include_suspended_review is True
            assert include_disabled_decks is False
            assert include_new_cards is True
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
                        current_elapsed_days=1,
                        current_elapsed_seconds=90_000,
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

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=Rpc(),
                db=object(),
                sched=Scheduler(),
            )
        )
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[1],
            include_new_cards=True,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.83))]
    assert len(runtime.query_inputs) == 1
    assert runtime.query_inputs[0].current_normal_state_kind == "new"


def test_stats_graph_scores_use_backend_review_input_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.71 for _ in requests]

    class Rpc:
        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            assert card_ids == [1]
            assert include_suspended_review is True
            assert include_disabled_decks is False
            assert include_new_cards is False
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
            )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            raise AssertionError("backend row path should not query cards directly")

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=Rpc(),
                db=DB(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(
        graph_inputs,
        "_stats_graph_scheduling_states",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("backend rows should build RWKV inputs directly")
        ),
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[1],
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.71))]
    assert len(runtime.query_inputs) == 1
    review_input = runtime.query_inputs[0]
    assert review_input.identity == RwkvReviewIdentity(
        card_id=1,
        note_id=10,
        deck_id=100,
        preset_id=rwkv_scheduler._stable_preset_id("addon-preset"),
    )
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "review"
    assert review_input.current_elapsed_days == 39
    assert review_input.current_elapsed_seconds is None
    assert review_input.target_retentions == (0.86, 0.86, 0.86, 0.86)


def test_prepare_stats_uses_backend_search_review_input_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.69 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.search_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_search(
            self,
            *,
            search: str,
            include_suspended_review: bool,
            include_disabled_decks: bool,
        ) -> SimpleNamespace:
            self.search_row_calls.append(
                {
                    "search": search,
                    "include_suspended_review": include_suspended_review,
                    "include_disabled_decks": include_disabled_decks,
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

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Collection:
        def __init__(self, rpc: Rpc) -> None:
            self._backend = rpc
            self.db = object()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            raise AssertionError("stats graph should use backend search rows")

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.search_row_calls == [
        {
            "search": "rated:7",
            "include_suspended_review": True,
            "include_disabled_decks": False,
        }
    ]
    assert len(rpc.stats_calls) == 1
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.69)),
    ]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]


def test_prepare_stats_reuses_fresh_review_queue_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.69 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def rwkv_review_input_rows_for_search(
            self,
            *,
            search: str,
            include_suspended_review: bool,
            include_disabled_decks: bool,
        ) -> SimpleNamespace:
            assert search == "rated:7"
            assert include_suspended_review is True
            assert include_disabled_decks is False
            rows = []
            for card_id in (1, 2):
                rows.append(
                    SimpleNamespace(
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
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                )
            return SimpleNamespace(
                rows=rows,
                loaded_cards=2,
                cards_with_supported_state=2,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Collection:
        def __init__(self, rpc: Rpc) -> None:
            self._backend = rpc
            self.db = object()
            self.sched = Scheduler()

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        rwkv_scheduler._set_rwkv_review_queue_scores(reviewer, 100, [(1, 0.42)])
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        2
    ]
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.42)),
        (2, pytest.approx(0.69)),
    ]


def test_prepare_stats_ignores_stale_review_queue_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.69 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def rwkv_review_input_rows_for_search(
            self,
            *,
            search: str,
            include_suspended_review: bool,
            include_disabled_decks: bool,
        ) -> SimpleNamespace:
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
                searched_cards=1,
            )

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Collection:
        def __init__(self, rpc: Rpc) -> None:
            self._backend = rpc
            self.db = object()
            self.sched = Scheduler()

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        rwkv_scheduler._set_rwkv_review_queue_scores(
            reviewer,
            100,
            [(1, 0.42)],
            fresh_for_backend_state=False,
        )
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.69)),
    ]


def test_stats_graph_scores_filters_disabled_decks_in_sql() -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.73 for _ in requests]

    class Decks:
        def all_names_and_ids(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=100), SimpleNamespace(id=200)]

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {
                "id": deck_id * 10,
                "rwkvReviewEnabled": deck_id == 100,
                "desiredRetention": 0.86,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Rpc:
        def __init__(self) -> None:
            self.preset_id_calls: list[list[int]] = []

        def get_fsrs_preset_ids_for_cards(
            self,
            card_ids: list[int],
        ) -> SimpleNamespace:
            self.preset_id_calls.append(card_ids)
            return SimpleNamespace(
                items=[
                    SimpleNamespace(card_id=card_id, preset_id="1000")
                    for card_id in card_ids
                ]
            )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            assert "id in (1,2)" in sql
            assert "case when odid != 0 then odid else did end" in sql
            assert "in (100)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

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
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[1, 2],
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.73))]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]
    assert rpc.preset_id_calls == [[1]]


def test_prewarm_stats_page_scores_matches_graphs_request(monkeypatch) -> None:
    calls: list[tuple[object, str, dict[str, object]]] = []

    def fake_prepare(reviewer: object, search: str, **kwargs: object) -> str:
        calls.append((reviewer, search, kwargs))
        return "ready"

    monkeypatch.setattr(statistics, "prepare_stats_retrievability_scores", fake_prepare)
    mw = SimpleNamespace(reviewer=None)

    assert rwkv_scheduler.prewarm_stats_page_scores(mw) == "ready"

    ((reviewer, search, kwargs),) = calls
    assert reviewer.mw is mw
    assert search == "deck:current"
    assert kwargs == {"wait_for_warmup": False}
