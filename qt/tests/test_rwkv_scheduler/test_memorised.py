# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import threading
import weakref
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    memorised,
    models,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv_scheduler import (
    RwkvReviewInput,
    RwkvStatefulReviewerBackend,
    set_reviewer_backend,
)

from .reviewers import (
    _rwkv_canonical_history,
    _rwkv_checkpoint_test_history,
    _rwkv_memorised_test_identity,
    _rwkv_resident_identity,
    _rwkv_review_input,
    _rwkv_reviewer,
)
from .runtimes import _CacheRuntime


def test_rwkv_memorised_history_builds_progressive_daily_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt import rwkv_srs_benchmark

    review_one = replace(
        _rwkv_review_input(card_id=1, note_id=101),
        is_query=False,
        ease=3,
        duration_millis=1000,
        day_offset=10,
        current_elapsed_days=-1,
        current_elapsed_seconds=-1,
    )
    review_two = replace(
        _rwkv_review_input(card_id=2, note_id=102),
        is_query=False,
        ease=3,
        duration_millis=1000,
        day_offset=11,
        current_elapsed_days=-1,
        current_elapsed_seconds=-1,
    )
    history = rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=[review_one, review_two],
        review_ids=[1000, 2000],
        previous_review_id_by_card={1: 1000, 2: 2000},
        previous_interval_days_by_card={1: 4, 2: 4},
        review_count_by_card={1: 1, 2: 1},
        last_review_id=2000,
        review_count=2,
    )

    class Runtime:
        warmups: list[list[RwkvReviewInput]] = []

        def __init__(self, **_kwargs: object) -> None:
            pass

        def warm_up_reviews_in_place(self, reviews: Sequence[RwkvReviewInput]) -> None:
            self.warmups.append(list(reviews))

        def predict_retrievability_many_from_warm_up(
            self, reviews: Sequence[RwkvReviewInput]
        ) -> list[float]:
            return [
                1.0 - 0.1 * (review.current_elapsed_days or 0) for review in reviews
            ]

    monkeypatch.setattr(rwkv_srs_benchmark, "_RustRwkvRuntime", Runtime)
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: history,
    )
    monkeypatch.setattr(
        common,
        "_timing_today",
        lambda _reviewer: SimpleNamespace(days_elapsed=11, next_day_at=1_000_000),
    )
    monkeypatch.setattr(
        models,
        "_current_embedded_rwkv_model_path",
        lambda: Path("model.bin"),
    )
    monkeypatch.setattr(
        settings,
        "_deck_config_for_deck_id",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda *_args, **_kwargs: "identity",
    )
    job = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=frozenset((1, 2)),
    )

    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), job)

    assert job.current == 3
    assert job.total == 3
    assert job.completed_through_day == 11
    assert job.retrievability_by_day == pytest.approx([1.0, 1.9])
    assert job.note_retrievability_by_day == pytest.approx([1.0, 1.9])
    assert job.card_count_by_day == [1, 2]
    assert job.result is not None
    assert job.result.identity == "identity"
    assert [(card.card_id, card.start_day) for card in job.result.cards] == [
        (1, 10),
        (2, 11),
    ]
    assert [
        int.from_bytes(job.result.cards[0].values[offset : offset + 2], "little")
        for offset in (0, 2)
    ] == [65_535, round(0.9 * 65_535)]


def test_rwkv_memorised_day_prefers_packed_runtime() -> None:
    import struct

    previous = replace(
        _rwkv_review_input(card_id=1, note_id=101),
        is_query=False,
        ease=3,
        duration_millis=1_000,
        day_offset=10,
    )

    class Runtime:
        def predict_memorised_retrievability_from_warm_up(
            self,
            inputs: Sequence[RwkvReviewInput],
            *,
            day: int,
        ) -> bytes:
            assert list(inputs) == [previous]
            assert day == 12
            return struct.pack("<f", 0.75)

        def predict_retrievability_many_from_warm_up(
            self,
            _inputs: object,
        ) -> list[float]:
            raise AssertionError("tuple resident path should not be used")

    predictions = rwkv_scheduler._predict_rwkv_memorised_day(
        Runtime(),
        [previous],
        day=12,
    )

    assert list(predictions) == pytest.approx([0.75])


def test_release_rwkv_free_memory_skips_older_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anki import _rsbridge

    monkeypatch.delattr(_rsbridge, "rwkv_release_free_memory", raising=False)
    monkeypatch.setattr(
        rwkv_scheduler.threading,
        "Thread",
        lambda **_kwargs: pytest.fail("older bridge should not start a thread"),
    )

    rwkv_scheduler._release_rwkv_free_memory()


def test_release_rwkv_free_memory_does_not_wait_for_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anki import _rsbridge

    started = threading.Event()
    finish = threading.Event()
    done = threading.Event()
    daemon: list[bool] = []

    def release() -> None:
        daemon.append(threading.current_thread().daemon)
        started.set()
        try:
            assert finish.wait(5)
        finally:
            done.set()

    monkeypatch.setattr(_rsbridge, "rwkv_release_free_memory", release, raising=False)
    try:
        rwkv_scheduler._release_rwkv_free_memory()
        assert started.wait(5)
        assert not done.is_set()
        assert daemon == [True]
    finally:
        finish.set()
        assert done.wait(5)


@pytest.mark.parametrize("outcome", ["success", "cancelled", "failed"])
def test_memorised_job_releases_free_memory_after_runtime_is_freed(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    from anki import _rsbridge

    class Runtime:
        pass

    job = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(), display_card_ids=frozenset((1,))
    )
    runtime_refs: list[weakref.ReferenceType[Runtime]] = []
    releases: list[tuple[bool, bool]] = []
    released = threading.Event()

    def compute(_mw: object, _job: object) -> None:
        runtime = Runtime()
        runtime_refs.append(weakref.ref(runtime))
        if outcome == "cancelled":
            raise InterruptedError
        if outcome == "failed":
            raise ValueError("failed replay")

    def release() -> None:
        releases.append((job.done, runtime_refs[0]() is None))
        released.set()

    monkeypatch.setattr(memorised, "_compute_rwkv_memorised_history", compute)
    monkeypatch.setattr(_rsbridge, "rwkv_release_free_memory", release, raising=False)

    rwkv_scheduler._run_rwkv_memorised_history_job(SimpleNamespace(), job)

    assert released.wait(5)
    assert releases == [(True, True)]


def test_rwkv_memorised_start_reuses_identical_active_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = "identity-one"
    started_threads: list[object] = []

    class Thread:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def start(self) -> None:
            started_threads.append(self)

    monkeypatch.setattr(runtime_state, "_rwkv_memorised_history_job", None)
    monkeypatch.setattr(
        memorised,
        "rwkv_memorised_history_identity",
        lambda _mw: identity,
    )
    monkeypatch.setattr(rwkv_scheduler.threading, "Thread", Thread)

    mw = SimpleNamespace()
    rwkv_scheduler.start_rwkv_memorised_history(mw, [2, 1])
    first_job = runtime_state._rwkv_memorised_history_job
    assert first_job is not None
    assert len(started_threads) == 1

    rwkv_scheduler.start_rwkv_memorised_history(mw, [1, 2])
    assert runtime_state._rwkv_memorised_history_job is first_job
    assert len(started_threads) == 1
    assert not first_job.cancel_event.is_set()

    identity = "identity-two"
    rwkv_scheduler.start_rwkv_memorised_history(mw, [1, 2])
    second_job = runtime_state._rwkv_memorised_history_job
    assert second_job is not None
    assert second_job is not first_job
    assert len(started_threads) == 2
    assert first_job.cancel_event.is_set()
    assert second_job.request_identity == "identity-two"


def test_rwkv_memorised_identity_uses_resident_history_without_db_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DB:
        def all(self, _sql: str) -> list[tuple[int, int]]:
            pytest.fail("resident Memorised identity must not query revlog")

    monkeypatch.setattr(
        backend_access,
        "_rwkv_ready_state_cache_history_identity",
        lambda _reviewer: _rwkv_resident_identity(
            last_review_id=5000,
            review_count=3,
            history_hash=rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
            replay_key="replay-key",
        ),
    )
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: pytest.fail(
            "ready cache identity should avoid a history scan"
        ),
    )
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: json.dumps(
            {
                "lastReviewId": values["last_review_id"],
                "reviewCount": values["review_count"],
                "historyHash": values["history_hash"],
                "replayKey": values["replay_key"],
            }
        ),
    )
    identity = json.loads(
        rwkv_scheduler.rwkv_memorised_history_identity(
            SimpleNamespace(col=SimpleNamespace(db=DB()))
        )
    )

    assert identity == {
        "lastReviewId": 5000,
        "reviewCount": 3,
        "historyHash": rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
        "replayKey": "replay-key",
    }


def test_rwkv_memorised_identity_falls_back_to_canonical_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DB:
        def all(self, _sql: str) -> list[tuple[int, int]]:
            pytest.fail("fallback must use the canonical history builder directly")

    history = rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card={},
        previous_interval_days_by_card={},
        review_count_by_card={},
        last_review_id=2000,
        review_count=2,
        history_hash="a" * 64,
        replay_key="canonical-replay",
    )
    monkeypatch.setattr(
        backend_access,
        "_rwkv_ready_state_cache_history_identity",
        lambda _reviewer: None,
    )
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: history,
    )
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: json.dumps(values),
    )

    identity = json.loads(
        rwkv_scheduler.rwkv_memorised_history_identity(
            SimpleNamespace(col=SimpleNamespace(db=DB()))
        )
    )

    assert identity["last_review_id"] == 2000
    assert identity["review_count"] == 2
    assert identity["history_hash"] == "a" * 64
    assert identity["replay_key"] == "canonical-replay"


def test_rwkv_memorised_canonical_identity_is_cached_when_runtime_identity_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    history = _rwkv_canonical_history()
    scans = 0

    def canonical_history(
        _reviewer: object,
    ) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
        nonlocal scans
        scans += 1
        return history

    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        canonical_history,
    )
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: cast(str, values["history_hash"]),
    )

    assert rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw) == "d" * 64
    assert rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw) == "d" * 64

    assert scans == 1
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        rwkv_scheduler._resident_state_identity(history),
    )


def test_rwkv_memorised_canonical_scan_crossing_mutation_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    history = _rwkv_canonical_history()
    scans = 0
    scan_started = threading.Event()
    resume_scan = threading.Event()

    def canonical_history(
        _reviewer: object,
    ) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
        nonlocal scans
        scans += 1
        if scans == 1:
            scan_started.set()
            assert resume_scan.wait(timeout=5)
        return history

    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        canonical_history,
    )
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: cast(str, values["history_hash"]),
    )

    identities: list[str] = []
    scan_thread = threading.Thread(
        target=lambda: identities.append(
            rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw)
        )
    )
    scan_thread.start()
    assert scan_started.wait(timeout=5)
    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer,
        reason="test mutation during canonical scan",
    )
    resume_scan.set()
    scan_thread.join(timeout=5)

    assert not scan_thread.is_alive()
    assert identities == ["d" * 64]
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache

    assert rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw) == "d" * 64
    assert scans == 2
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key][0] == 1


def test_rwkv_memorised_canonical_identity_is_invalidated_by_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    history = _rwkv_canonical_history()
    scans = 0

    def canonical_history(
        _reviewer: object,
    ) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
        nonlocal scans
        scans += 1
        return history

    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        canonical_history,
    )
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: cast(str, values["history_hash"]),
    )

    rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw)
    assert warmup_key in rwkv_scheduler._rwkv_memorised_history_identity_cache

    rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)

    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw)
    assert scans == 2


def test_rwkv_memorised_identity_includes_canonical_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_collection_cache_key",
        lambda _reviewer: {"collection": "test"},
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        lambda _reviewer: False,
    )
    monkeypatch.setattr(common, "_day_offset", lambda _reviewer: 42)

    presets = [{"id": 1}]
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(decks=SimpleNamespace(all_config=lambda: presets))
        )
    )
    identity = json.loads(
        rwkv_scheduler._rwkv_memorised_history_identity(
            reviewer,
            last_review_id=2000,
            review_count=2,
            history_hash="b" * 64,
            replay_key="canonical-replay",
        )
    )

    assert identity["version"] == 4
    assert identity["historyHash"] == "b" * 64
    assert identity["replayKey"] == "canonical-replay"

    presets.append({"id": 2})
    assert (
        json.loads(
            rwkv_scheduler._rwkv_memorised_history_identity(
                reviewer,
                last_review_id=2000,
                review_count=2,
                history_hash="b" * 64,
                replay_key="canonical-replay",
            )
        )
        == identity
    )


def test_rwkv_memorised_identity_uses_only_resident_state_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = SimpleNamespace()
    warmup_key = (1, 2)
    monkeypatch.setattr(
        backend_access,
        "_reviewer_backend_warmup_key",
        lambda _reviewer: warmup_key,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_read_rwkv_state_cache_metadata",
        lambda _reviewer: pytest.fail(
            "Memorised must not infer resident identity from disk"
        ),
    )
    monkeypatch.setattr(
        models,
        "_rwkv_replay_semantics_key",
        lambda _reviewer, **_kwargs: pytest.fail(
            "resident identity must not recompute replay semantics"
        ),
    )
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is None

    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity

    assert (
        rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer)
        is resident_identity
    )


def test_rwkv_memorised_unknown_resident_identity_is_not_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = SimpleNamespace()
    warmup_key = (1, 2)
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    monkeypatch.setattr(
        backend_access,
        "_reviewer_backend_warmup_key",
        lambda _reviewer: warmup_key,
    )

    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is None
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None


def test_rwkv_memorised_cancel_checkpoint_resumes_without_repredicting_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt import rwkv_srs_benchmark

    reviews = [
        replace(
            _rwkv_review_input(card_id=1, note_id=101),
            is_query=False,
            ease=3,
            duration_millis=1000,
            day_offset=10,
        ),
        replace(
            _rwkv_review_input(card_id=2, note_id=102),
            is_query=False,
            ease=3,
            duration_millis=1000,
            day_offset=11,
        ),
    ]
    history = rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=[1000, 2000],
        previous_review_id_by_card={1: 1000, 2: 2000},
        previous_interval_days_by_card={1: 4, 2: 4},
        review_count_by_card={1: 1, 2: 1},
        last_review_id=2000,
        review_count=2,
    )
    jobs: list[rwkv_scheduler.RwkvMemorisedHistoryJob] = []

    class Runtime:
        instances: list[Runtime] = []

        def __init__(self, **_kwargs: object) -> None:
            self.warmup_sizes: list[int] = []
            self.prediction_sizes: list[int] = []
            self.instances.append(self)

        def warm_up_reviews_in_place(self, inputs: Sequence[RwkvReviewInput]) -> None:
            self.warmup_sizes.append(len(inputs))

        def predict_retrievability_many_from_warm_up(
            self, inputs: Sequence[RwkvReviewInput]
        ) -> list[float]:
            self.prediction_sizes.append(len(inputs))
            if len(self.instances) == 1:
                jobs[0].cancel_event.set()
            return [0.8] * len(inputs)

    monkeypatch.setattr(rwkv_srs_benchmark, "_RustRwkvRuntime", Runtime)
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: history,
    )
    monkeypatch.setattr(
        common,
        "_timing_today",
        lambda _reviewer: SimpleNamespace(days_elapsed=11, next_day_at=1_000_000),
    )
    monkeypatch.setattr(
        models,
        "_current_embedded_rwkv_model_path",
        lambda: Path("model.bin"),
    )
    monkeypatch.setattr(settings, "_deck_config_for_deck_id", lambda *_args: None)
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda *_args, **_kwargs: "identity",
    )

    cancelled = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=frozenset((1, 2)),
    )
    jobs.append(cancelled)
    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), cancelled)

    checkpoint = cancelled.result
    assert checkpoint is not None
    assert not checkpoint.complete
    assert checkpoint.completed_through_day == 10
    assert cancelled.phase == "cancelled"

    resumed = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=frozenset((1, 2)),
        checkpoint=checkpoint,
    )
    jobs.append(resumed)
    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), resumed)

    assert resumed.result is not None
    assert resumed.result.complete
    assert resumed.result.completed_through_day == 11
    assert Runtime.instances[1].warmup_sizes == [1, 1]
    assert Runtime.instances[1].prediction_sizes == [2]


@pytest.fixture
def memorised_replay(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    from aqt import rwkv_srs_benchmark

    history = _rwkv_checkpoint_test_history(4)
    history = replace(
        history,
        reviews=[
            replace(review, day_offset=10 + index)
            for index, review in enumerate(history.reviews)
        ],
    )
    state = SimpleNamespace(
        runtime_refs=[],
        warmups=[],
        prediction_sizes=[],
        on_prediction=lambda: None,
        waiting=threading.Event(),
        threads=[],
    )

    class Runtime:
        def __init__(self, **_kwargs: object) -> None:
            self.reviewed: dict[int, int] = {}
            self.warmup_sizes: list[int] = []
            state.runtime_refs.append(weakref.ref(self))
            state.warmups.append(self.warmup_sizes)

        def warm_up_reviews_in_place(self, inputs: Sequence[RwkvReviewInput]) -> None:
            self.warmup_sizes.append(len(inputs))
            for review in inputs:
                card_id = review.identity.card_id
                self.reviewed[card_id] = self.reviewed.get(card_id, 0) + (
                    review.ease or 0
                )

        def predict_retrievability_many_from_warm_up(
            self, inputs: Sequence[RwkvReviewInput]
        ) -> list[float]:
            state.prediction_sizes.append(len(inputs))
            state.on_prediction()
            return [
                0.5
                + 0.01 * self.reviewed[review.identity.card_id]
                - 0.02 * (review.current_elapsed_days or 0)
                for review in inputs
            ]

    monkeypatch.setattr(rwkv_srs_benchmark, "_RustRwkvRuntime", Runtime)
    monkeypatch.setattr(
        review_history, "_historical_rwkv_review_inputs", lambda _reviewer: history
    )
    monkeypatch.setattr(
        common,
        "_timing_today",
        lambda _reviewer: SimpleNamespace(days_elapsed=13, next_day_at=1_000_000),
    )
    monkeypatch.setattr(
        models, "_current_embedded_rwkv_model_path", lambda: Path("model.bin")
    )
    monkeypatch.setattr(settings, "_deck_config_for_deck_id", lambda *_args: None)
    monkeypatch.setattr(
        memorised,
        "_rwkv_memorised_history_identity",
        lambda *_args, **_kwargs: "identity",
    )
    monkeypatch.setattr(common, "_release_rwkv_free_memory", lambda: None)

    condition = rwkv_scheduler._rwkv_heavy_replay_condition
    original_wait = condition.wait

    def wait(timeout: float | None = None) -> bool:
        state.waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(condition, "wait", wait)
    original_thread = threading.Thread

    def thread(**kwargs: Any) -> threading.Thread:
        worker = original_thread(**kwargs)
        state.threads.append(worker)
        return worker

    monkeypatch.setattr(rwkv_scheduler.threading, "Thread", thread)
    baseline = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(), display_card_ids=frozenset((1, 2))
    )
    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), baseline)
    assert baseline.result is not None
    state.expected = baseline.result
    state.expected_retrievability = baseline.retrievability_by_day
    state.expected_note_retrievability = baseline.note_retrievability_by_day
    state.runtime_refs.clear()
    state.warmups.clear()
    state.prediction_sizes.clear()
    try:
        yield state
    finally:
        rwkv_scheduler.cancel_rwkv_memorised_history()
        for worker in state.threads:
            worker.join(5)
            assert not worker.is_alive()


def test_rwkv_memorised_job_waits_for_active_heavy_replay(
    memorised_replay: SimpleNamespace,
) -> None:
    state = memorised_replay
    try:
        with rwkv_scheduler._rwkv_exclusive_replay():
            rwkv_scheduler.start_rwkv_memorised_history(SimpleNamespace(), [1, 2])
            assert state.waiting.wait(5)
            progress = rwkv_scheduler.rwkv_memorised_history_progress()
            assert progress["phase"] == "waiting"
            assert progress["done"] is False
            assert rwkv_scheduler.rwkv_memorised_history_checkpoint() is None
            assert state.runtime_refs == []
    finally:
        state.threads[0].join(5)
    assert not state.threads[0].is_alive()
    assert rwkv_scheduler.rwkv_memorised_history_result() == state.expected
    assert rwkv_scheduler.rwkv_memorised_history_progress()["phase"] == "complete"


@pytest.mark.parametrize("preempt_after_days", [(1,), (2,), (1, 2)])
def test_rwkv_memorised_job_preemption_resumes_exact_card_values(
    memorised_replay: SimpleNamespace, preempt_after_days: tuple[int, ...]
) -> None:
    state = memorised_replay
    replay = ExitStack()

    def preempt() -> None:
        if len(state.prediction_sizes) in preempt_after_days:
            replay.enter_context(rwkv_scheduler._rwkv_exclusive_replay())

    state.on_prediction = preempt
    rwkv_scheduler.start_rwkv_memorised_history(SimpleNamespace(), [1, 2])
    try:
        for days in preempt_after_days:
            assert state.waiting.wait(5)
            progress = rwkv_scheduler.rwkv_memorised_history_progress()
            checkpoint = rwkv_scheduler.rwkv_memorised_history_checkpoint()
            assert checkpoint is not None
            assert not checkpoint.complete
            assert checkpoint.completed_through_day == 9 + days
            assert progress["phase"] == "waiting"
            assert progress["done"] is False
            assert progress["completedThroughDay"] == 9 + days
            assert progress["cardCountByDay"] == [1] + [2] * (days - 1)
            assert progress["retrievabilityByDay"] == pytest.approx(
                state.expected_retrievability[:days], abs=2 / 65_535
            )
            assert progress["noteRetrievabilityByDay"] == pytest.approx(
                state.expected_note_retrievability[:days], abs=2 / 65_535
            )
            assert all(ref() is None for ref in state.runtime_refs)
            assert rwkv_scheduler.rwkv_memorised_history_result() is None
            for card in checkpoint.cards:
                expected = next(
                    c for c in state.expected.cards if c.card_id == card.card_id
                )
                assert card.values == expected.values[: len(card.values)]
            with rwkv_scheduler._rwkv_heavy_replay_condition:
                state.waiting.clear()
                replay.close()
    finally:
        replay.close()
        state.threads[0].join(5)
    assert not state.threads[0].is_alive()
    assert rwkv_scheduler.rwkv_memorised_history_result() == state.expected
    assert state.prediction_sizes == [1, 2, 2, 2]
    assert len(state.runtime_refs) == 1 + len(preempt_after_days)
    for index, days in enumerate(preempt_after_days, start=1):
        assert state.warmups[index][0] == days


@pytest.mark.parametrize("completed_days", [0, 2])
def test_rwkv_memorised_job_cancelled_while_waiting(
    memorised_replay: SimpleNamespace, completed_days: int
) -> None:
    state = memorised_replay
    with ExitStack() as replay:
        if completed_days == 0:
            replay.enter_context(rwkv_scheduler._rwkv_exclusive_replay())
        else:

            def preempt() -> None:
                if len(state.prediction_sizes) == completed_days:
                    replay.enter_context(rwkv_scheduler._rwkv_exclusive_replay())

            state.on_prediction = preempt
        rwkv_scheduler.start_rwkv_memorised_history(SimpleNamespace(), [1, 2])
        try:
            assert state.waiting.wait(5)
            rwkv_scheduler.cancel_rwkv_memorised_history()
            state.threads[0].join(5)
            assert not state.threads[0].is_alive()
            assert rwkv_scheduler._rwkv_heavy_replay_active()
            progress = rwkv_scheduler.rwkv_memorised_history_progress()
            assert progress["phase"] == "cancelled"
            assert progress["done"] is True
            result = rwkv_scheduler.rwkv_memorised_history_result()
            assert result == rwkv_scheduler.rwkv_memorised_history_checkpoint()
            if completed_days:
                assert result is not None
                assert not result.complete
                assert result.completed_through_day == 9 + completed_days
            else:
                assert result is None
            assert all(ref() is None for ref in state.runtime_refs)
        finally:
            rwkv_scheduler.cancel_rwkv_memorised_history()
    state.threads[0].join(5)


def test_rwkv_exclusive_replay_memorised_priority_unwinds_on_exception() -> None:
    assert not rwkv_scheduler._rwkv_heavy_replay_active()
    with rwkv_scheduler._rwkv_exclusive_replay():
        with pytest.raises(ValueError, match="failed replay"):
            with rwkv_scheduler._rwkv_exclusive_replay():
                assert runtime_state._rwkv_active_heavy_replays == 2
                raise ValueError("failed replay")
        assert runtime_state._rwkv_active_heavy_replays == 1
    assert not rwkv_scheduler._rwkv_heavy_replay_active()


def test_rwkv_memorised_completed_cache_reuses_days_before_new_review() -> None:
    reviews = [
        replace(_rwkv_review_input(card_id=1, note_id=101), day_offset=10),
        replace(_rwkv_review_input(card_id=2, note_id=102), day_offset=11),
    ]
    cached_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000],
        reviews=reviews[:1],
    )
    current_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000, 2000],
        reviews=reviews,
    )
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=cached_identity,
        first_day=10,
        last_day=11,
        cards=(
            rwkv_scheduler.RwkvMemorisedCardSeries(
                card_id=1,
                note_id=101,
                start_day=10,
                values=(50_000).to_bytes(2, "little") + (40_000).to_bytes(2, "little"),
            ),
        ),
        completed_through_day=11,
        total=2,
        complete=True,
    )
    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=current_identity,
        first_day=10,
        last_day=11,
        total=3,
        reviews=reviews,
        review_ids=[1000, 2000],
    )

    assert checkpoint is not None
    assert checkpoint.identity == current_identity
    assert checkpoint.completed_through_day == 10
    assert checkpoint.last_day == 11
    assert checkpoint.total == 3
    assert not checkpoint.complete
    assert checkpoint.cards == (
        replace(completed.cards[0], values=(50_000).to_bytes(2, "little")),
    )


def test_rwkv_memorised_completed_cache_rejects_changed_prefix_content() -> None:
    cached_review = replace(
        _rwkv_review_input(card_id=1, note_id=101),
        is_query=False,
        ease=3,
        day_offset=10,
    )
    changed_review = replace(cached_review, ease=1)
    appended_review = replace(
        _rwkv_review_input(card_id=2, note_id=102),
        is_query=False,
        ease=3,
        day_offset=11,
    )
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=_rwkv_memorised_test_identity(
            day_offset=11,
            review_ids=[1000],
            reviews=[cached_review],
        ),
        first_day=10,
        last_day=11,
        cards=(
            rwkv_scheduler.RwkvMemorisedCardSeries(
                card_id=1,
                note_id=101,
                start_day=10,
                values=(50_000).to_bytes(2, "little") + (40_000).to_bytes(2, "little"),
            ),
        ),
        completed_through_day=11,
        total=2,
        complete=True,
    )
    reviews = [changed_review, appended_review]
    current_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000, 2000],
        reviews=reviews,
    )

    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=current_identity,
        first_day=10,
        last_day=11,
        total=3,
        reviews=reviews,
        review_ids=[1000, 2000],
    )

    assert checkpoint is None


def test_rwkv_memorised_completed_cache_appends_new_scheduler_day() -> None:
    reviews = [replace(_rwkv_review_input(card_id=1, note_id=101), day_offset=10)]
    cached_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000],
        reviews=reviews,
    )
    current_identity = _rwkv_memorised_test_identity(
        day_offset=12,
        review_ids=[1000],
        reviews=reviews,
    )
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=cached_identity,
        first_day=10,
        last_day=11,
        cards=(
            rwkv_scheduler.RwkvMemorisedCardSeries(
                card_id=1,
                note_id=101,
                start_day=10,
                values=(50_000).to_bytes(2, "little") + (40_000).to_bytes(2, "little"),
            ),
        ),
        completed_through_day=11,
        total=2,
        complete=True,
    )
    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=current_identity,
        first_day=10,
        last_day=12,
        total=3,
        reviews=reviews,
        review_ids=[1000],
    )

    assert checkpoint is not None
    assert checkpoint.completed_through_day == 11
    assert checkpoint.last_day == 12
    assert checkpoint.cards == completed.cards


def test_rwkv_memorised_completed_cache_rejects_model_change() -> None:
    reviews = [replace(_rwkv_review_input(card_id=1, note_id=101), day_offset=10)]
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=_rwkv_memorised_test_identity(
            day_offset=11,
            review_ids=[1000],
            reviews=reviews,
            model="old",
        ),
        first_day=10,
        last_day=11,
        cards=(),
        completed_through_day=11,
        complete=True,
    )

    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=_rwkv_memorised_test_identity(
            day_offset=12,
            review_ids=[1000],
            reviews=reviews,
            model="new",
        ),
        first_day=10,
        last_day=12,
        total=3,
        reviews=reviews,
        review_ids=[1000],
    )

    assert checkpoint is None
