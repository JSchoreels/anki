# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_answer_time, rwkv_scheduler
from aqt.rwkv import (
    backend_access as backend_access_module,
)
from aqt.rwkv import (
    cache_metadata,
    card_info,
    constants,
    runtime_state,
)
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvIntervalOverride,
    RwkvReviewCandidate,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvStatefulReviewerBackend,
    current_reviewer_retrievability,
    record_reviewer_answer,
    rwkv_card_info_rows,
    rwkv_review_identity,
    rwkv_review_input,
    set_reviewer_backend,
    update_reviewer_scheduling_states,
)
from aqt.rwkv_srs_benchmark import _workload_snapshot_for_review_inputs

from .reviewers import (
    NEXT_S90_UNAVAILABLE_ROWS,
    RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    RWKV_BUTTON_PROBABILITY_ROW,
    _normal_review_state,
    _rwkv_cache_reviewer,
    _rwkv_card,
    _rwkv_queue_reviewer,
    _rwkv_review_input,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _CacheRuntime, _SharedReviewRuntime


def test_card_info_queries_rwkv_without_cached_reviewer_prediction() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    scheduler = reviewer.mw.col.sched
    original_get_scheduling_states = scheduler.get_scheduling_states
    scheduling_state_calls: list[int] = []

    def get_scheduling_states(card_id: int) -> SchedulingStates:
        scheduling_state_calls.append(card_id)
        return original_get_scheduling_states(card_id)

    scheduler.get_scheduling_states = get_scheduling_states

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "RWKV"),
        (
            "RWKV Curve Next S90",
            "Again:3d Hard:4d Good:6d Easy:9d",
        ),
        NEXT_S90_UNAVAILABLE_ROWS[1],
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert runtime.query_inputs[0].current_normal_state_kind == "review"
    assert runtime.query_inputs[0].current_elapsed_days is None
    assert scheduling_state_calls == [1]
    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": pytest.approx(0.45)}
    ]


@pytest.mark.parametrize("state_changes", [False, True])
def test_card_info_waits_for_prediction_access_and_rechecks_state(
    monkeypatch: pytest.MonkeyPatch, state_changes: bool
) -> None:
    backend = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    attempted = threading.Event()
    retries: list[bool] = []
    results: list[list[tuple[str, str]]] = []
    original_access = rwkv_scheduler._try_reviewer_backend_prediction_access

    @contextmanager
    def observed_access(**kwargs: Any) -> Iterator[object]:
        if kwargs.get("wait_timeout_seconds") is not None:
            attempted.set()
        with original_access(**kwargs) as backend_access:
            yield backend_access

    monkeypatch.setattr(
        backend_access_module,
        "_try_reviewer_backend_prediction_access",
        observed_access,
    )
    monkeypatch.setattr(constants, "_RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS", 2.0)

    def query() -> None:
        results.append(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
                request_retry=lambda: retries.append(True),
                wait_for_backend=True,
            )
        )

    worker = threading.Thread(target=query)
    with rwkv_scheduler._reviewer_backend_execution_lock:
        worker.start()
        assert attempted.wait(2)
        if state_changes:
            monkeypatch.setattr(
                runtime_state,
                "_dynamic_desired_retention_generation",
                runtime_state._dynamic_desired_retention_generation + 1,
            )
    worker.join(timeout=2)

    assert not worker.is_alive()
    rows = dict(results[0])
    assert rows["RWKV computed R"] == ("Unavailable" if state_changes else "45%")
    assert bool(retries) is state_changes


def test_card_info_retries_when_prediction_access_stays_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_SharedReviewRuntime()))
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    retries: list[bool] = []
    results: list[list[tuple[str, str]]] = []
    monkeypatch.setattr(constants, "_RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS", 0.0)

    worker = threading.Thread(
        target=lambda: results.append(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
                request_retry=lambda: retries.append(True),
                wait_for_backend=True,
            )
        )
    )
    with rwkv_scheduler._reviewer_backend_execution_lock:
        worker.start()
        worker.join(timeout=2)

    assert not worker.is_alive()
    assert dict(results[0])["RWKV computed R"] == "Unavailable"
    assert retries == [True]


def test_card_info_does_not_reinstall_score_after_answer_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    original = rwkv_scheduler._queried_card_info_diagnostics

    def query_then_answer(
        query_reviewer: object,
        query_card: object,
        *,
        fallback_source: str,
        _candidate: RwkvReviewCandidate | None = None,
        request_retry=None,
        wait_for_backend: bool = False,
    ) -> rwkv_scheduler.RwkvReviewerDiagnostics | None:
        diagnostics = original(
            query_reviewer,
            query_card,
            fallback_source=fallback_source,
            _candidate=_candidate,
            request_retry=request_retry,
            wait_for_backend=wait_for_backend,
        )
        record_reviewer_answer(reviewer, card, ease=3)
        return diagnostics

    monkeypatch.setattr(
        card_info,
        "_queried_card_info_diagnostics",
        query_then_answer,
    )

    rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": pytest.approx(0.45)},
        {"card_id": 1, "retrievability": None},
    ]
    assert 1 not in rpc.active_scores


def test_card_info_reports_rwkv_retrievability_after_review() -> None:
    expected_snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )

    class Backend:
        def __init__(self) -> None:
            self.answers: list[RwkvReviewInput] = []
            self.queries: list[RwkvReviewInput] = []
            self.call_count = 0

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.45,
                button_probabilities=(0.55, 0.10, 0.20, 0.15),
            )

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            return expected_snapshot

        def predict_retrievability_after_reviews(
            self,
            *,
            answers: Sequence[RwkvReviewInput],
            inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
            snapshot: RwkvBackendCacheSnapshot,
        ) -> list[list[tuple[int, float]]]:
            self.call_count += 1
            assert snapshot is expected_snapshot
            score_batches: list[list[tuple[int, float]]] = []
            for answer in answers:
                self.answers.append(answer)
                self.queries.extend(
                    review_input for _, review_input in inputs_by_card_id
                )
                assert answer.ease is not None
                score_batches.append(
                    [
                        (
                            card_id,
                            0.6
                            + answer.ease * 0.05
                            + (0.01 if review_input.current_elapsed_seconds else 0),
                        )
                        for card_id, review_input in inputs_by_card_id
                    ]
                )
            return score_batches

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card.time_taken = lambda capped=True: (_ for _ in ()).throw(
        AssertionError("Card Info after-review predictions should not read answer time")
    )

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        RWKV_BUTTON_PROBABILITY_ROW,
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        (
            "RWKV : R After Review",
            "Again:65% Hard:70% Good:75% Easy:80%",
        ),
        (
            "RWKV : R After 10min",
            "Again:66% Hard:71% Good:76% Easy:81%",
        ),
    ]
    assert backend.call_count == 1
    assert [answer.ease for answer in backend.answers] == [1, 2, 3, 4]
    assert all(query.is_query for query in backend.queries)
    assert all(query.ease is None for query in backend.queries)
    assert [
        (query.current_elapsed_days, query.current_elapsed_seconds)
        for query in backend.queries
    ] == [(0, 0), (0, 600)] * 4


def test_card_info_uses_resident_after_review_prediction_without_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.future_answers: list[RwkvReviewInput] = []
            self.future_queries: list[RwkvReviewInput] = []

        def predict_retrievability_many_after_reviews_from_warm_up(
            self,
            *,
            answers: Sequence[RwkvReviewInput],
            query_inputs: Sequence[RwkvReviewInput],
        ) -> list[list[float]]:
            self.future_answers.extend(answers)
            self.future_queries.extend(query_inputs)
            return [
                [
                    0.6
                    + cast(int, answer.ease) * 0.05
                    + (0.01 if query.current_elapsed_seconds else 0)
                    for query in query_inputs
                ]
                for answer in answers
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    monkeypatch.setattr(
        backend,
        "cache_snapshot",
        lambda: pytest.fail("Card Info should not build a full RWKV snapshot"),
    )

    rows = dict(
        rwkv_card_info_rows(
            reviewer=reviewer,
            card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            fallback_source="FSRS",
        )
    )

    assert rows["RWKV : R After Review"] == ("Again:65% Hard:70% Good:75% Easy:80%")
    assert rows["RWKV : R After 10min"] == ("Again:66% Hard:71% Good:76% Easy:81%")
    assert [answer.ease for answer in runtime.future_answers] == [1, 2, 3, 4]
    assert [
        (query.current_elapsed_days, query.current_elapsed_seconds)
        for query in runtime.future_queries
    ] == [(0, 0), (0, 600)]


def test_card_info_reports_rwkv_and_fsrs_next_s90_for_filtered_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.review_inputs: list[RwkvReviewInput] = []

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            candidate = candidates[0]
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            assert identity is not None
            self.review_inputs.append(
                rwkv_review_input(
                    reviewer=candidate.reviewer,
                    card=candidate.card,
                    identity=identity,
                    ease=None,
                )
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.45,
                    s90_overrides=RwkvIntervalOverride(
                        again=2,
                        hard=5,
                        good=10,
                        easy=20,
                    ),
                )
            ]

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    states = reviewer.mw.col.sched.states
    states.current.filtered.rescheduling.original_state.review.elapsed_days = 7
    states.again.filtered.rescheduling.original_state.relearning.learning.memory_state.stability = 1.25
    states.hard.normal.learning.memory_state.stability = 2.5
    states.good.normal.review.memory_state.stability = 3.75
    states.easy.filtered.preview.scheduled_secs = 600
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None

    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 30,
    )

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "RWKV"),
        (
            "RWKV Curve Next S90",
            "Again:2d Hard:5d Good:10d Easy:20d",
        ),
        (
            "FSRS Next S90",
            "Again:1.25d Hard:2.5d Good:3.75d Easy:Unavailable",
        ),
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert len(backend.review_inputs) == 1
    assert backend.review_inputs[0].card_type == 4
    assert backend.review_inputs[0].current_state_kind == "filtered"
    assert backend.review_inputs[0].current_normal_state_kind is None
    assert backend.review_inputs[0].current_elapsed_days == 0
    assert backend.review_inputs[0].current_elapsed_seconds == 30


def test_future_prediction_snapshot_only_includes_referenced_states() -> None:
    first = _rwkv_review_input(card_id=1, note_id=10)
    second = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        identity=RwkvReviewIdentity(
            card_id=2,
            note_id=20,
            deck_id=200,
            preset_id=2000,
        ),
    )
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card-1", 2: b"card-2", 3: b"unused-card"},
        note_states={10: b"note-10", 20: b"note-20", 30: b"unused-note"},
        deck_states={100: b"deck-100", 200: b"deck-200", 300: b"unused-deck"},
        preset_states={
            1000: b"preset-1000",
            2000: b"preset-2000",
            3000: b"unused-preset",
        },
        global_state=b"global",
        runtime_state=b"runtime",
    )

    assert _workload_snapshot_for_review_inputs(snapshot, (first, second)) == (
        [(1, b"card-1"), (2, b"card-2")],
        [(10, b"note-10"), (20, b"note-20")],
        [(100, b"deck-100"), (200, b"deck-200")],
        [(1000, b"preset-1000"), (2000, b"preset-2000")],
        b"global",
        b"runtime",
    )


def test_bulk_card_load_qualifies_cards_data_column() -> None:
    queries: list[str] = []

    class DB:
        def all(self, sql: str) -> list[tuple[object, ...]]:
            queries.append(sql)
            return []

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(db=DB())),
    )

    assert (
        rwkv_scheduler._rwkv_card_rows_for_ids(
            reviewer,
            [1],
            reason="test",
        )
        == []
    )
    assert len(queries) == 1
    assert "cards.data" in queries[0]


def test_card_info_refreshes_after_global_rwkv_state_changes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    rpc.active_scores[1] = 0.67
    reviewer = _rwkv_reviewer(rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    first_rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=2, note_id=20, duration_millis=1234),
        ease=1,
    )
    second_rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    assert dict(first_rows)["RWKV computed R"] == "45%"
    assert dict(second_rows)["RWKV computed R"] == "55%"
    assert runtime.queries == [
        (1, None, None),
        (1, 1, ("deck", 100, 1)),
    ]
    assert rpc.active_score_calls == []
    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": pytest.approx(0.45)},
        {"card_id": 1, "retrievability": pytest.approx(0.55)},
    ]


def test_card_info_uses_shared_card_row_context_for_rwkv_query() -> None:
    class Backend:
        def __init__(self) -> None:
            self.review_inputs: list[RwkvReviewInput] = []

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            candidate = candidates[0]
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            assert identity is not None
            self.review_inputs.append(
                rwkv_review_input(
                    reviewer=candidate.reviewer,
                    card=candidate.card,
                    identity=identity,
                    ease=None,
                )
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.61,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=4,
                        easy=8,
                    ),
                )
            ]

    backend = Backend()
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=reviewer.cards[2],
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "61%"),
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert backend.review_inputs[0].current_normal_state_kind == "review"
    assert backend.review_inputs[0].current_elapsed_days == 1
    assert backend.review_inputs[0].card_due == 45
    assert rpc.card_info_calls == [
        {"card_id": 2, "retrievability": pytest.approx(0.61)}
    ]


def test_card_info_restores_local_state_cache_before_query(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    assert restored_runtime.reviewed == []


def test_card_info_skips_rwkv_query_until_background_warmup_finishes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "Unavailable"),
        ("Retrievability source", "FSRS (RWKV unavailable)"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert runtime.queries == []


def test_card_info_configures_embedded_backend_for_rwkv_enabled_card(
    monkeypatch, tmp_path
) -> None:
    created: list[dict[str, object]] = []
    model_path = tmp_path / "rwkv.pth"
    model_path.write_bytes(b"model")

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.66,
                interval_overrides=RwkvIntervalOverride(
                    again=1,
                    hard=2,
                    good=4,
                    easy=8,
                ),
            )

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    assert rwkv_card_info_rows(
        reviewer=_rwkv_reviewer(),
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "66%"),
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert created == [
        {
            "model_path": model_path,
            "device": "cpu",
            "dtype": "float",
            "state_precision": "compact_lowrank",
            # Small without RWKV-Instant uses its two-head model.
            "model": "sm118",
        }
    ]


def test_reviewer_rwkv_prediction_is_a_query_until_review_recorded() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = SimpleNamespace()
    card = SimpleNamespace(id=1)

    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)

    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.45)
    assert runtime.reviewed == []


@pytest.mark.parametrize("answer_time_head", [False, True])
@pytest.mark.parametrize("curve_preset", [False, True])
def test_card_info_without_curve_model_omits_curve_rows(
    curve_preset: bool,
    monkeypatch: pytest.MonkeyPatch,
    answer_time_head: bool,
) -> None:
    """An Instant-Only model alone (the longer Small Instant-Only model
    (SM113)): RWKV-Instant's recall, buttons and after-review rows, and the
    answer-time rows only when the runtime has an answer-time head (an
    instant-only model alone answers with its own head since the time heads
    for the family (SM117)). No RWKV-Curve S90 rows, even for a preset that
    turned on RWKV-Curve before the runtime is reopened; FSRS rows come from
    the card's own stats."""

    expected_snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )

    class InstantOnlyBackend:
        model_name = "sm242io"
        instant_model_name = None

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            # The native instant-only runtime has no curve outputs.
            return RwkvReviewPrediction(
                retrievability=0.45,
                button_probabilities=(0.55, 0.10, 0.20, 0.15),
            )

        def has_answer_time_head(self) -> bool:
            return answer_time_head

        def predict_answer_time(self, *_args: object) -> object:
            if not answer_time_head:
                raise AssertionError("no answer time without a head")
            return rwkv_answer_time.RwkvAnswerTimePrediction(
                median_seconds=(9.0, 7.0, 5.0, 3.0),
                fast_probabilities=(0.1, 0.2, 0.3, 0.4),
                mixed_median_seconds=6.0,
            )

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            return expected_snapshot

        def predict_retrievability_after_reviews(
            self,
            *,
            answers: Sequence[RwkvReviewInput],
            inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
            snapshot: RwkvBackendCacheSnapshot,
        ) -> list[list[tuple[int, float]]]:
            return [
                [
                    (
                        card_id,
                        0.6
                        + (answer.ease or 0) * 0.05
                        + (0.01 if review_input.current_elapsed_seconds else 0),
                    )
                    for card_id, review_input in inputs_by_card_id
                ]
                for answer in answers
            ]

    monkeypatch.setattr(
        card_info,
        "_rwkv_answer_time_history_features",
        lambda _reviewer, _card_id: [0.0] * 26,
    )
    backend = InstantOnlyBackend()
    set_reviewer_backend(backend)
    assert not rwkv_scheduler.rwkv_workload_simulation_available()
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=curve_preset,
        rwkv_review_instant_order_enabled=True,
    )
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    answer_time_rows = (
        [
            (
                "RWKV : Answer Time by Button",
                "Again:9.0s Hard:7.0s Good:5.0s Easy:3.0s",
            ),
            ("RWKV : Expected Answer Time", "6.0s (under 3.9s if Good: 30%)"),
        ]
        if answer_time_head
        else []
    )
    assert rows == [
        ("RWKV computed R", "45%"),
        RWKV_BUTTON_PROBABILITY_ROW,
        ("Retrievability source", "RWKV"),
        *answer_time_rows,
        ("RWKV : R After Review", "Again:65% Hard:70% Good:75% Easy:80%"),
        ("RWKV : R After 10min", "Again:66% Hard:71% Good:76% Easy:81%"),
    ]
    labels = {label for label, _ in rows}
    assert not labels & {"RWKV Curve Next S90", "FSRS Next S90"}
    assert any("answer time" in label.lower() for label in labels) == answer_time_head


def test_instant_only_prediction_keeps_fsrs_scheduling_states() -> None:
    """RWKV-Instant with an FSRS fallback on SM98 alone: no interval
    overrides, so the answer buttons keep FSRS's states."""

    class InstantOnlyBackend:
        model_name = "sm98"
        instant_model_name = None

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.45)

    set_reviewer_backend(InstantOnlyBackend())
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=False,
        rwkv_review_instant_order_enabled=True,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated == states
