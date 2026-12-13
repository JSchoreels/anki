# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    cache_read,
    constants,
    input_batches,
    prediction_batches,
    queue_publish,
    queue_scores,
    runtime_state,
    settings,
    statistics,
    warmup,
)
from aqt.rwkv_scheduler import (
    RwkvReviewCandidate,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    prepare_stats_retrievability_scores,
    set_reviewer_backend,
)

from .reviewers import (
    _rwkv_review_input,
    _RwkvQueueScoreRpc,
    _start_multi_batch_execution_lock_holder,
)


def test_prepare_stats_retrievability_scores_waits_for_pending_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def cache_snapshot(self) -> object:
            return object()

        def restore_cache_snapshot(self, snapshot: object) -> None:
            pass

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("stats graph scores should use batch prediction")

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                assert "ease between 1 and 4" in sql
                assert "type = 4" in sql
                return []
            assert "from cards" in sql
            assert "id in (1)" in sql
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, "")]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search == "rated:7"
            assert order is False
            return [1]

    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(Backend())
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_pending_generations[key] = 0
    monkeypatch.setattr(constants, "_RWKV_STATS_WARMUP_WAIT_TIMEOUT_SECS", 1.0)
    monkeypatch.setattr(constants, "_RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS", 0.001)

    def finish_warmup() -> None:
        time.sleep(0.01)
        rwkv_scheduler._reviewer_backend_warmup_pending_generations.pop(key, None)
        rwkv_scheduler._reviewer_backend_warmup_states[key] = None

    thread = threading.Thread(target=finish_warmup)
    thread.start()
    try:
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        thread.join()
        set_reviewer_backend(previous_backend)

    assert len(rpc.stats_calls) == 1
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.64)),
    ]


@pytest.mark.parametrize(
    ("search", "wait_for_warmup", "expected_waits"),
    [
        ("rated:7", True, 1),
        ("rated:7", False, 0),
        ("prop:rwkv:r<0.9", False, 1),
        ("prop:rwkv-curve:r<0.9", False, 1),
        ("is:rwkv:due", False, 1),
        ("is:rwkv-curve:due", False, 1),
    ],
)
def test_prepare_stats_waits_only_when_requested_or_search_needs_scores(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
    wait_for_warmup: bool,
    expected_waits: int,
) -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))
    previous_backend = set_reviewer_backend(object())
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        warmup,
        "_reviewer_backend_warmup_pending",
        lambda reviewer: True,
    )
    waits: list[float | None] = []

    def wait(reviewer: object, *, timeout_secs: float | None) -> bool:
        waits.append(timeout_secs)
        return False

    monkeypatch.setattr(warmup, "_wait_for_reviewer_backend_warmup", wait)

    try:
        status = prepare_stats_retrievability_scores(
            reviewer, search, wait_for_warmup=wait_for_warmup
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
    assert len(waits) == expected_waits
    assert len(rpc.stats_calls) == 1
    assert rpc.stats_calls[0]["search"] == search
    assert rpc.stats_calls[0]["scores"] == []


@pytest.mark.parametrize("warm_up_if_needed", [False, True])
@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        ("ready", rwkv_scheduler.RwkvStatsPreparationStatus.READY),
        ("error", rwkv_scheduler.RwkvStatsPreparationStatus.FAILED),
        ("state_advance", rwkv_scheduler.RwkvStatsPreparationStatus.FAILED),
    ],
)
def test_prepare_stats_retrievability_scores_shares_in_flight_status(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected_status: rwkv_scheduler.RwkvStatsPreparationStatus,
    warm_up_if_needed: bool,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.predict_calls = 0
            self.started = threading.Event()
            self.release = threading.Event()
            self.generation = 7

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            self.started.set()
            assert self.release.wait(timeout=2)
            if outcome == "error":
                raise RuntimeError("prediction failed")
            if outcome == "state_advance":
                self.generation += 1
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("stats graph scores should use batch prediction")

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

        def state_generation(self) -> int:
            return self.generation

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            assert "from cards" in sql
            assert "id in (1)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search == "rated:7"
            assert order is False
            return [1]

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(backend)
    errors: list[BaseException] = []
    statuses: list[rwkv_scheduler.RwkvStatsPreparationStatus] = []
    waiter_started = threading.Event()
    original_begin = rwkv_scheduler._begin_rwkv_stats_prepare

    def begin(
        key: rwkv_scheduler.RwkvStatsPrepareKey,
    ) -> tuple[Future[rwkv_scheduler.RwkvStatsPreparationStatus], bool]:
        result = original_begin(key)
        if not result[1]:
            waiter_started.set()
        return result

    monkeypatch.setattr(statistics, "_begin_rwkv_stats_prepare", begin)

    def prepare() -> None:
        try:
            statuses.append(
                prepare_stats_retrievability_scores(
                    reviewer, "rated:7", warm_up_if_needed=warm_up_if_needed
                )
            )
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=prepare)
    second = threading.Thread(target=prepare)
    try:
        first.start()
        assert backend.started.wait(timeout=2)
        second.start()
        assert waiter_started.wait(timeout=2)
        backend.release.set()
        first.join(timeout=2)
        second.join(timeout=2)
    finally:
        backend.release.set()
        set_reviewer_backend(previous_backend)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert statuses == [expected_status, expected_status]
    assert backend.predict_calls == 1
    if outcome == "state_advance":
        assert rpc.stats_calls == []
    else:
        assert len(rpc.stats_calls) == 1
        scores = rpc.stats_calls[0]["scores"]
        assert [
            (getattr(score, "card_id"), getattr(score, "retrievability"))
            for score in scores
        ] == ([(1, pytest.approx(0.64))] if outcome == "ready" else [])


def test_concurrent_stats_search_retries_after_backend_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.predict_calls = 0
            self.started = threading.Event()
            self.release = threading.Event()

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            if self.predict_calls == 1:
                self.started.set()
                assert self.release.wait(timeout=2)
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def state_generation(self) -> int:
            return 7

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            assert "from cards" in sql
            assert "id in (1)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search in {"deck:current", "(deck:current) (-is:suspended)"}
            assert order is False
            return [1]

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    first_statuses: list[rwkv_scheduler.RwkvStatsPreparationStatus] = []

    def prepare_first_search() -> None:
        first_statuses.append(
            prepare_stats_retrievability_scores(reviewer, "deck:current")
        )

    first = threading.Thread(target=prepare_first_search)
    try:
        first.start()
        assert backend.started.wait(timeout=2)

        scoring_contended_status = prepare_stats_retrievability_scores(
            reviewer,
            "(deck:current) (-is:suspended)",
        )
        backend.release.set()
        first.join(timeout=2)

        original_publish = rwkv_scheduler._set_rwkv_stats_graph_scores_if_current
        publish_attempts = 0

        def publish(*args: Any, **kwargs: Any) -> int | None:
            nonlocal publish_attempts
            publish_attempts += 1
            if publish_attempts == 1:
                return None
            return original_publish(*args, **kwargs)

        monkeypatch.setattr(
            queue_publish,
            "_set_rwkv_stats_graph_scores_if_current",
            publish,
        )
        publish_contended_status = prepare_stats_retrievability_scores(
            reviewer,
            "(deck:current) (-is:suspended)",
        )
        retry_status = prepare_stats_retrievability_scores(
            reviewer,
            "(deck:current) (-is:suspended)",
        )
    finally:
        backend.release.set()
        first.join(timeout=2)
        set_reviewer_backend(previous_backend)

    assert not first.is_alive()
    assert first_statuses == [rwkv_scheduler.RwkvStatsPreparationStatus.READY]
    assert scoring_contended_status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
    assert publish_contended_status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
    assert retry_status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert backend.predict_calls == 3
    assert [call["search"] for call in rpc.stats_calls] == [
        "deck:current",
        "(deck:current) (-is:suspended)",
    ]


class _MultiBatchStateTokenBackend:
    def __init__(self) -> None:
        self.generation = 0
        self.prediction_calls: list[list[int]] = []

    def warm_up(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("test warm-up is pre-seeded")

    def state_generation(self) -> int:
        return self.generation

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
        self.prediction_calls.append(
            [request.review_input.identity.card_id for request in requests]
        )
        return [
            RwkvReviewPrediction(
                retrievability=0.60,
                current_interval=10,
                current_s90=20,
            )
            for _ in requests
        ]


def _mutate_multi_batch_prediction_state(
    mutation: str,
    *,
    reviewer: object,
    backend_a: _MultiBatchStateTokenBackend,
    backend_b: _MultiBatchStateTokenBackend,
) -> None:
    if mutation == "backend_swap":
        set_reviewer_backend(backend_b)
    elif mutation == "same_backend_reset":
        set_reviewer_backend(backend_a)
    elif mutation == "backend_aba":
        set_reviewer_backend(backend_b)
        set_reviewer_backend(backend_a)
    elif mutation == "runtime_generation":
        backend_a.generation += 1
    elif mutation == "dynamic_epoch":
        with rwkv_scheduler._reviewer_backend_state_lock:
            runtime_state._dynamic_desired_retention_generation += 1
    elif mutation == "study_epoch":
        with rwkv_scheduler._reviewer_backend_state_lock:
            runtime_state._rwkv_study_queue_generation += 1
    else:
        assert mutation == "resident_invalidation"
        rwkv_scheduler._invalidate_reviewer_backend_state(
            reviewer,
            reason="multi-batch test",
        )


@pytest.mark.parametrize(
    "mutation",
    (
        "backend_swap",
        "same_backend_reset",
        "backend_aba",
        "runtime_generation",
        "dynamic_epoch",
        "study_epoch",
        "resident_invalidation",
        "collection_swap",
        "collection_backend_swap",
        "contention",
    ),
)
def test_stats_multi_batch_discards_scores_after_prediction_state_change(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    backend_a = _MultiBatchStateTokenBackend()
    backend_b = _MultiBatchStateTokenBackend()
    rpc = _RwkvQueueScoreRpc()
    replacement_rpc = _RwkvQueueScoreRpc()
    col = SimpleNamespace(
        _backend=rpc,
        db=object(),
        sched=SimpleNamespace(
            _timing_today=lambda: SimpleNamespace(
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )
        ),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(1, _rwkv_review_input(card_id=1, note_id=101))],
            128: [(2, _rwkv_review_input(card_id=2, note_id=102))],
        },
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_search",
        lambda **kwargs: input_build,
    )

    original_predict = rwkv_scheduler._rwkv_review_scores_for_inputs
    predict_calls = 0
    lock_release = threading.Event()
    lock_thread: threading.Thread | None = None

    def predict(
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        *,
        batch_size: int,
        state_token: (
            rwkv_scheduler._ReviewerBackendPredictionStateToken | None
        ) = None,
        wait_budget: rwkv_scheduler._BackendWaitBudget | None = None,
    ) -> list[tuple[int, float]] | None:
        nonlocal lock_thread, predict_calls
        second_contended_batch = mutation == "contention" and predict_calls == 1
        try:
            result = original_predict(
                inputs_by_card_id,
                batch_size=batch_size,
                state_token=state_token,
                wait_budget=wait_budget,
            )
        finally:
            if second_contended_batch:
                lock_release.set()
                assert lock_thread is not None
                lock_thread.join(timeout=5)
                assert not lock_thread.is_alive()
        predict_calls += 1
        if predict_calls == 1:
            if mutation == "contention":
                lock_thread = _start_multi_batch_execution_lock_holder(lock_release)
            elif mutation == "collection_swap":
                reviewer.mw.col = SimpleNamespace(
                    _backend=replacement_rpc,
                    db=object(),
                    sched=col.sched,
                )
            elif mutation == "collection_backend_swap":
                col._backend = replacement_rpc
            else:
                _mutate_multi_batch_prediction_state(
                    mutation,
                    reviewer=reviewer,
                    backend_a=backend_a,
                    backend_b=backend_b,
                )
        return result

    monkeypatch.setattr(
        prediction_batches,
        "_rwkv_review_scores_for_inputs",
        predict,
    )

    previous_backend = set_reviewer_backend(backend_a)
    resident_key = (id(backend_a), id(col))
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        status = prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        lock_release.set()
        if lock_thread is not None:
            lock_thread.join(timeout=5)
            assert not lock_thread.is_alive()
        set_reviewer_backend(previous_backend)

    expected_status = (
        rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
        if mutation == "contention"
        else rwkv_scheduler.RwkvStatsPreparationStatus.FAILED
    )
    assert status == expected_status
    assert rpc.stats_calls == []
    assert replacement_rpc.stats_calls == []
    assert backend_a.prediction_calls == [[1]]
    assert backend_b.prediction_calls == []


class _StatsMemoHarness:
    """One collection and backend whose stats scoring calls are counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.backend = _MultiBatchStateTokenBackend()
        self.rpc = _RwkvQueueScoreRpc()
        self.collection_mod = 1000
        self.input_loads = 0
        self.col = SimpleNamespace(
            _backend=self.rpc,
            db=SimpleNamespace(scalar=self._scalar),
            sched=SimpleNamespace(
                _timing_today=lambda: SimpleNamespace(
                    days_elapsed=42,
                    next_day_at=43 * 86_400,
                )
            ),
        )
        self.reviewer = SimpleNamespace(mw=SimpleNamespace(col=self.col))
        self.input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={
                64: [
                    (1, _rwkv_review_input(card_id=1, note_id=101)),
                    (2, _rwkv_review_input(card_id=2, note_id=102)),
                ],
            },
            loaded_rows=2,
            parsed_cards=2,
            cards_with_state=2,
            disabled_config_cards=0,
            eligible_cards=2,
            deck_configs=1,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
            dynamic_desired_retentions_resolved=True,
            elapsed_since_secs_by_card_id={1: 60, 2: 120},
        )
        monkeypatch.setattr(
            backend_access,
            "_reviewer_backend_cacheable",
            lambda _backend=None: True,
        )
        monkeypatch.setattr(
            input_batches,
            "_rwkv_review_input_batches_for_search",
            self._load_inputs,
        )
        monkeypatch.setattr(
            queue_scores,
            "_fresh_rwkv_review_queue_score_map",
            lambda _reviewer: {},
        )
        monkeypatch.setattr(statistics, "rwkv_instant_due_enabled", lambda _r: False)
        self.on_load: Callable[[], None] | None = None

    def _scalar(self, sql: str) -> int:
        assert sql == "select mod from col"
        return self.collection_mod

    def _load_inputs(
        self, **_kwargs: object
    ) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        self.input_loads += 1
        if self.on_load is not None:
            self.on_load()
        return self.input_build

    @contextmanager
    def active(self) -> Iterator[None]:
        previous_backend = set_reviewer_backend(self.backend)
        resident_key = (id(self.backend), id(self.col))
        rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
        try:
            yield
        finally:
            set_reviewer_backend(previous_backend)

    def score(
        self, search: str = "deck:current"
    ) -> tuple[
        rwkv_scheduler.RwkvStatsPreparationStatus,
        rwkv_scheduler.RwkvStatsSearchScoreResult | None,
    ]:
        return rwkv_scheduler.stats_retrievability_score_result(self.reviewer, search)

    def published_searches(self) -> list[object]:
        return [call["search"] for call in self.rpc.stats_calls]


def test_stats_score_result_reuses_recent_ready_result_without_republishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    with harness.active():
        first_status, first = harness.score()
        second_status, second = harness.score()
        third_status = prepare_stats_retrievability_scores(
            harness.reviewer, "deck:current"
        )

    ready = rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert (first_status, second_status, third_status) == (ready, ready, ready)
    assert harness.input_loads == 1
    assert harness.backend.prediction_calls == [[1, 2]]
    assert first is not None and second is not None
    assert (
        second.scores
        == first.scores
        == [
            (1, pytest.approx(0.60)),
            (2, pytest.approx(0.60)),
        ]
    )
    # The reused result keeps the counters but drops the per-card inputs.
    assert second.input_build.parsed_cards == 2
    assert second.input_build.inputs_by_batch_size == {}
    assert second.input_build.elapsed_since_secs_by_card_id == {}
    assert harness.published_searches() == ["deck:current"]


def test_stats_reuses_prewarm_that_completed_after_warmup_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    ready = rwkv_scheduler.RwkvStatsPreparationStatus.READY

    def finish_prewarm(_reviewer: object) -> bool:
        # The request saw a pending restore, but it completed before the
        # request could clear scores or decide whether to tell the UI to retry.
        monkeypatch.setattr(
            warmup, "_prepare_reviewer_backend_for_stats", lambda _: True
        )
        assert rwkv_scheduler.prewarm_stats_page_scores(harness.reviewer.mw) == ready
        return False

    with harness.active():
        monkeypatch.setattr(
            warmup, "_prepare_reviewer_backend_for_stats", finish_prewarm
        )
        status = prepare_stats_retrievability_scores(
            harness.reviewer, "deck:current", wait_for_warmup=False
        )

    assert status == ready
    assert harness.backend.prediction_calls == [[1, 2]]
    assert [len(call["scores"]) for call in harness.rpc.stats_calls] == [2]


def test_stats_uses_only_resident_state_when_cache_restore_is_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    restore = MagicMock()
    monkeypatch.setattr(cache_read, "_restore_reviewer_backend_cache", restore)
    with harness.active():
        rwkv_scheduler.defer_reviewer_backend_cache_restore(
            harness.reviewer, reason="reviewer card deleted"
        )
        status, result = harness.score()
        rwkv_scheduler._invalidate_reviewer_backend_state(
            harness.reviewer, reason="state discarded", preserve_cold_fallback=True
        )
        cold_status, cold_result = harness.score()

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert result is not None
    assert cold_status == rwkv_scheduler.RwkvStatsPreparationStatus.UNAVAILABLE
    assert cold_result is None
    assert harness.backend.prediction_calls == [[1, 2]]
    restore.assert_not_called()


def test_stats_reuses_result_completed_just_before_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    begin = rwkv_scheduler._begin_rwkv_stats_prepare

    def complete_before_claim(key: rwkv_scheduler.RwkvStatsPrepareKey) -> Any:
        monkeypatch.setattr(statistics, "_begin_rwkv_stats_prepare", begin)
        assert (
            rwkv_scheduler.prewarm_stats_page_scores(harness.reviewer.mw)
            == rwkv_scheduler.RwkvStatsPreparationStatus.READY
        )
        return begin(key)

    monkeypatch.setattr(statistics, "_begin_rwkv_stats_prepare", complete_before_claim)
    with harness.active():
        status, result = harness.score()

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert result is not None
    assert harness.backend.prediction_calls == [[1, 2]]
    assert harness.input_loads == 1


def test_stats_busy_republication_defers_without_reloading_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    monkeypatch.setattr(constants, "_RWKV_STATS_BACKEND_WAIT_SECS", 0.0)
    release = threading.Event()
    with harness.active():
        harness.score()
        # A different publisher has replaced the snapshot in Rust.
        rwkv_scheduler._set_rwkv_stats_graph_scores(
            harness.reviewer, "deck:current", []
        )
        holder = _start_multi_batch_execution_lock_holder(release)
        try:
            status, result = harness.score()
        finally:
            release.set()
            holder.join(timeout=5)
        retry_status, retry = harness.score()
        harness.score()

    assert (status, result) == (rwkv_scheduler.RwkvStatsPreparationStatus.PENDING, None)
    assert retry_status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert retry is not None
    assert harness.input_loads == 1
    assert harness.backend.prediction_calls == [[1, 2]]
    assert [len(call["scores"]) for call in harness.rpc.stats_calls] == [2, 0, 2]


@pytest.mark.parametrize("publication_wait", (0.05, 0.25))
def test_stats_only_charges_lock_waits_to_shared_budget(
    monkeypatch: pytest.MonkeyPatch,
    publication_wait: float,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    now = 100.0
    delays = iter((0.25, 0.125, publication_wait))
    timeouts: list[float] = []
    predict = harness.backend.predict_review_requests

    def acquire(blocking: bool = True, timeout: float = -1) -> bool:
        nonlocal now
        if not blocking:
            return False
        timeouts.append(timeout)
        delay = next(delays)
        now += min(timeout, delay)
        return delay <= timeout

    def slow_load() -> None:
        nonlocal now
        now += 0.6

    def slow_predict(
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> list[RwkvReviewPrediction]:
        nonlocal now
        now += 0.6
        return predict(requests)

    harness.on_load = slow_load
    monkeypatch.setattr(harness.backend, "predict_review_requests", slow_predict)
    # Score the first card with a curve prediction and the second normally.
    monkeypatch.setattr(
        settings,
        "_rwkv_curve_enabled_input_build",
        lambda _, build: replace(
            build, inputs_by_batch_size={64: build.inputs_by_batch_size[64][:1]}
        ),
    )
    monkeypatch.setattr(rwkv_scheduler.time, "monotonic", lambda: now)
    monkeypatch.setattr(constants, "_RWKV_STATS_BACKEND_WAIT_SECS", 0.5)
    monkeypatch.setattr(
        runtime_state,
        "_reviewer_backend_execution_lock",
        SimpleNamespace(acquire=acquire, release=lambda: None),
    )
    with harness.active():
        status, _result = rwkv_scheduler.stats_retrievability_score_result(
            harness.reviewer, "deck:current", prepare_curve_retrievability=True
        )

    assert timeouts == [0.5, 0.25, 0.125]
    assert harness.backend.prediction_calls == [[1], [2]]
    if publication_wait <= 0.125:
        assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
        assert harness.published_searches() == ["deck:current"]
    else:
        assert status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
        assert harness.published_searches() == []


@pytest.mark.parametrize(
    "change",
    ("collection_mod", "study_queue_generation", "backend_reassigned"),
)
def test_stats_score_result_rescores_after_collection_or_state_change(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    with harness.active():
        first_status, _first = harness.score()
        if change == "collection_mod":
            harness.collection_mod += 1
        elif change == "study_queue_generation":
            with rwkv_scheduler._reviewer_backend_state_lock:
                runtime_state._rwkv_study_queue_generation += 1
        else:
            set_reviewer_backend(harness.backend)
            rwkv_scheduler._reviewer_backend_warmup_states[
                (id(harness.backend), id(harness.col))
            ] = None
        second_status, second = harness.score()

    ready = rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert (first_status, second_status) == (ready, ready)
    assert harness.input_loads == 2
    assert second is not None
    assert second.input_build.inputs_by_batch_size != {}


def test_stats_score_result_rescores_other_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    with harness.active():
        harness.score("deck:current")
        status, result = harness.score("cid:1,2")

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert result is not None
    assert harness.input_loads == 2
    assert harness.published_searches() == ["deck:current", "cid:1,2"]


def test_stats_score_result_rescores_after_reuse_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    # A zero window makes every remembered result expired on its next read.
    monkeypatch.setattr(constants, "_RWKV_STATS_RESULT_MEMO_TTL_SECS", 0.0)
    with harness.active():
        harness.score()
        status, result = harness.score()

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert result is not None
    assert harness.input_loads == 2


def test_stats_score_result_joining_in_flight_preparation_gets_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    owner_scoring = threading.Event()
    release_owner = threading.Event()
    joiner_waiting = threading.Event()

    def block_owner() -> None:
        owner_scoring.set()
        assert release_owner.wait(timeout=5)

    harness.on_load = block_owner
    original_begin = rwkv_scheduler._begin_rwkv_stats_prepare

    def begin(
        key: rwkv_scheduler.RwkvStatsPrepareKey,
    ) -> tuple[Future[rwkv_scheduler.RwkvStatsPreparationStatus], bool]:
        future, owns = original_begin(key)
        if not owns:
            joiner_waiting.set()
        return future, owns

    monkeypatch.setattr(statistics, "_begin_rwkv_stats_prepare", begin)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def run(name: str) -> None:
        try:
            results[name] = harness.score()
        except BaseException as exc:
            errors.append(exc)

    with harness.active():
        owner = threading.Thread(target=run, args=("owner",))
        joiner = threading.Thread(target=run, args=("joiner",))
        try:
            owner.start()
            assert owner_scoring.wait(timeout=5)
            joiner.start()
            assert joiner_waiting.wait(timeout=5)
        finally:
            release_owner.set()
            owner.join(timeout=5)
            joiner.join(timeout=5)

    assert errors == []
    assert not owner.is_alive() and not joiner.is_alive()
    ready = rwkv_scheduler.RwkvStatsPreparationStatus.READY
    owner_status, owner_result = cast(Any, results["owner"])
    joiner_status, joiner_result = cast(Any, results["joiner"])
    assert (owner_status, joiner_status) == (ready, ready)
    assert harness.input_loads == 1
    assert joiner_result is not None
    assert joiner_result.scores == owner_result.scores
    assert harness.published_searches() == ["deck:current"]


@pytest.mark.parametrize("holder_releases_in_time", (True, False))
def test_stats_publication_waits_briefly_for_busy_backend(
    monkeypatch: pytest.MonkeyPatch,
    holder_releases_in_time: bool,
) -> None:
    harness = _StatsMemoHarness(monkeypatch)
    wait_secs = 0.3
    monkeypatch.setattr(constants, "_RWKV_STATS_BACKEND_WAIT_SECS", wait_secs)
    release_holder = threading.Event()
    holder: threading.Thread | None = None
    original_scores_for_search = rwkv_scheduler._rwkv_stats_graph_scores_for_search

    def scores_then_busy_backend(
        **kwargs: Any,
    ) -> rwkv_scheduler.RwkvStatsSearchScoreResult | None:
        nonlocal holder
        result = original_scores_for_search(**kwargs)
        # A queue refresh claims the backend between scoring and publication.
        holder = _start_multi_batch_execution_lock_holder(release_holder)
        if holder_releases_in_time:
            threading.Timer(wait_secs / 6, release_holder.set).start()
        return result

    monkeypatch.setattr(
        statistics,
        "_rwkv_stats_graph_scores_for_search",
        scores_then_busy_backend,
    )
    with harness.active():
        try:
            start = time.monotonic()
            status, result = harness.score()
            elapsed = time.monotonic() - start
        finally:
            release_holder.set()
            if holder is not None:
                holder.join(timeout=5)

    if holder_releases_in_time:
        assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
        assert result is not None
        assert harness.published_searches() == ["deck:current"]
    else:
        assert status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
        assert result is None
        assert elapsed >= wait_secs
        assert harness.published_searches() == []


def test_stats_single_flight_key_changes_after_same_backend_reset() -> None:
    backend = cast(Any, SimpleNamespace(state_generation=lambda: 0))
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=object(),
                sched=SimpleNamespace(
                    _timing_today=lambda: SimpleNamespace(
                        days_elapsed=42,
                        next_day_at=43 * 86_400,
                    )
                ),
            )
        )
    )

    set_reviewer_backend(backend)
    first_token = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    assert first_token is not None
    first_key = rwkv_scheduler._rwkv_stats_prepare_key(
        reviewer,
        "rated:7",
        state_token=first_token,
    )

    set_reviewer_backend(backend)
    second_token = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    assert second_token is not None
    second_key = rwkv_scheduler._rwkv_stats_prepare_key(
        reviewer,
        "rated:7",
        state_token=second_token,
    )

    assert first_key is not None
    assert second_key is not None
    assert first_key != second_key
    assert not rwkv_scheduler._reviewer_backend_prediction_state_token_is_current(
        first_token
    )


def test_tokenized_candidate_prediction_aborts_on_contention() -> None:
    prediction_calls = 0

    def predict_reviews(
        candidates: Sequence[RwkvReviewCandidate],
    ) -> list[RwkvReviewPrediction]:
        nonlocal prediction_calls
        prediction_calls += 1
        return [RwkvReviewPrediction(retrievability=0.5) for _ in candidates]

    backend = cast(
        Any,
        SimpleNamespace(
            predict_reviews=predict_reviews,
            state_generation=lambda: 0,
        ),
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=_RwkvQueueScoreRpc(),
                db=object(),
            )
        )
    )
    set_reviewer_backend(backend)
    state_token = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    assert state_token is not None

    release = threading.Event()
    thread = _start_multi_batch_execution_lock_holder(release)
    try:
        with pytest.raises(rwkv_scheduler._ReviewerBackendPredictionAborted):
            rwkv_scheduler._predict_review_batch(
                [
                    RwkvReviewCandidate(
                        reviewer=reviewer,
                        card=SimpleNamespace(id=1),
                    )
                ],
                state_token=state_token,
            )
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert prediction_calls == 0


@pytest.mark.parametrize(
    "mutation",
    (
        "backend_swap",
        "same_backend_reset",
        "backend_aba",
        "runtime_generation",
        "dynamic_epoch",
        "study_epoch",
        "resident_invalidation",
        "collection_swap",
        "collection_backend_swap",
        "contention",
    ),
)
def test_reschedule_multi_batch_discards_items_after_prediction_state_change(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    class Rpc:
        def __init__(self) -> None:
            self.apply_calls: list[bytes] = []

        def apply_rwkv_review_reschedule_raw(self, message: bytes) -> bytes:
            self.apply_calls.append(message)
            return b""

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    backend_a = _MultiBatchStateTokenBackend()
    backend_b = _MultiBatchStateTokenBackend()
    rpc = Rpc()
    replacement_rpc = Rpc()
    col = SimpleNamespace(
        _backend=rpc,
        db=object(),
        decks=Decks(),
    )
    mw = SimpleNamespace(col=col)
    reviewer = SimpleNamespace(mw=mw)
    inputs = [
        (
            card_id,
            _rwkv_review_input(card_id=card_id, note_id=card_id + 1000),
        )
        for card_id in range(1, 130)
    ]
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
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
        dynamic_desired_retentions_resolved=True,
    )
    monkeypatch.setattr(
        warmup,
        "warm_up_rwkv_state",
        lambda mw, *, progress=None: True,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_deck_review_queue",
        lambda **kwargs: input_build,
    )

    original_predict = rwkv_scheduler._rwkv_review_predictions_for_inputs
    predict_calls = 0
    lock_release = threading.Event()
    lock_thread: threading.Thread | None = None

    def predict(
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        *,
        batch_size: int,
        state_token: (
            rwkv_scheduler._ReviewerBackendPredictionStateToken | None
        ) = None,
    ) -> list[RwkvReviewPrediction | None] | None:
        nonlocal lock_thread, predict_calls
        second_contended_batch = mutation == "contention" and predict_calls == 1
        try:
            result = original_predict(
                inputs_by_card_id,
                batch_size=batch_size,
                state_token=state_token,
            )
        finally:
            if second_contended_batch:
                lock_release.set()
                assert lock_thread is not None
                lock_thread.join(timeout=5)
                assert not lock_thread.is_alive()
        predict_calls += 1
        if predict_calls == 1:
            if mutation == "contention":
                lock_thread = _start_multi_batch_execution_lock_holder(lock_release)
            elif mutation == "collection_swap":
                mw.col = SimpleNamespace(
                    _backend=replacement_rpc,
                    db=object(),
                    decks=Decks(),
                )
            elif mutation == "collection_backend_swap":
                col._backend = replacement_rpc
            else:
                _mutate_multi_batch_prediction_state(
                    mutation,
                    reviewer=reviewer,
                    backend_a=backend_a,
                    backend_b=backend_b,
                )
        return result

    monkeypatch.setattr(
        prediction_batches,
        "_rwkv_review_predictions_for_inputs",
        predict,
    )

    previous_backend = set_reviewer_backend(backend_a)
    resident_key = (id(backend_a), id(col))
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        result = rwkv_scheduler.reschedule_rwkv_review_cards(mw, deck_id=100)
    finally:
        lock_release.set()
        if lock_thread is not None:
            lock_thread.join(timeout=5)
            assert not lock_thread.is_alive()
        set_reviewer_backend(previous_backend)

    assert result.built is False
    assert result.changes is None
    assert rpc.apply_calls == []
    assert replacement_rpc.apply_calls == []
    assert backend_a.prediction_calls == [list(range(1, 129))]
    assert backend_b.prediction_calls == []
