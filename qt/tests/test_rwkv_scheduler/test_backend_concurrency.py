# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import backend_access, cache_read, runtime_state
from aqt.rwkv_scheduler import (
    RwkvStatefulReviewerBackend,
    record_reviewer_answer,
    set_reviewer_backend,
)

from .reviewers import (
    _rwkv_card,
    _rwkv_resident_identity,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _CacheRuntime


def test_cache_restore_does_not_publish_after_collection_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None

    def restore(
        _reviewer: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_unavailable_cache_restore_is_not_retried_for_same_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        return None

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 1

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 0

    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer,
        reason="unrelated collection mutation",
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 2


def test_failed_cache_restore_is_not_retried_for_same_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        raise RuntimeError("cache read failed")

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 1

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 0


def test_cold_answer_does_not_retry_unavailable_cache_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = SimpleNamespace()
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        return None

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 1

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 1


def test_deleted_reviewer_card_defers_cache_restore_for_current_generation() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()

    rwkv_scheduler.defer_reviewer_backend_cache_restore(
        reviewer,
        reason="reviewer card deleted",
    )

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 0
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False


def test_cache_publish_and_invalidation_are_atomic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None

    publish_write_started = threading.Event()
    allow_publish_write = threading.Event()

    class BlockingWarmupStates(
        dict[
            tuple[int, int],
            rwkv_scheduler.RwkvResidentStateIdentity | None,
        ]
    ):
        def __setitem__(
            self,
            key: tuple[int, int],
            value: rwkv_scheduler.RwkvResidentStateIdentity | None,
        ) -> None:
            publish_write_started.set()
            assert allow_publish_write.wait(timeout=5)
            super().__setitem__(key, value)

    states = BlockingWarmupStates()
    monkeypatch.setattr(
        runtime_state,
        "_reviewer_backend_warmup_states",
        states,
    )
    publish_result: Future[bool] = Future()
    invalidation_result: Future[None] = Future()

    def publish() -> None:
        try:
            publish_result.set_result(
                rwkv_scheduler._publish_reviewer_backend_state(
                    warmup_key,
                    _rwkv_resident_identity(),
                    expected_generation=0,
                )
            )
        except BaseException as exc:
            publish_result.set_exception(exc)

    def invalidate() -> None:
        try:
            rwkv_scheduler._invalidate_reviewer_backend_state(
                reviewer,
                reason="concurrent mutation",
            )
            invalidation_result.set_result(None)
        except BaseException as exc:
            invalidation_result.set_exception(exc)

    publish_thread = threading.Thread(target=publish)
    invalidate_thread = threading.Thread(target=invalidate)
    publish_thread.start()
    assert publish_write_started.wait(timeout=5)
    invalidate_thread.start()
    try:
        assert not invalidation_result.done()
    finally:
        allow_publish_write.set()
    publish_thread.join(timeout=5)
    invalidate_thread.join(timeout=5)

    assert not publish_thread.is_alive()
    assert not invalidate_thread.is_alive()
    assert publish_result.result(timeout=5) is True
    assert invalidation_result.result(timeout=5) is None
    assert warmup_key not in states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1


def test_concurrent_cold_cache_prepare_starts_one_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    restore_started = threading.Event()
    release_restore = threading.Event()
    start = threading.Barrier(3)
    restore_calls = 0
    restore_calls_lock = threading.Lock()

    def restore(
        _reviewer: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        nonlocal restore_calls
        with restore_calls_lock:
            restore_calls += 1
        restore_started.set()
        assert release_restore.wait(timeout=5)
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )
    results = [Future[bool](), Future[bool]()]

    def prepare(result: Future[bool]) -> None:
        try:
            start.wait(timeout=5)
            result.set_result(
                rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
            )
        except BaseException as exc:
            result.set_exception(exc)

    threads = [threading.Thread(target=prepare, args=(result,)) for result in results]
    for thread in threads:
        thread.start()
    start.wait(timeout=5)
    assert restore_started.wait(timeout=5)
    release_restore.set()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert restore_calls == 1
    assert any(result.result(timeout=5) for result in results)


def test_cache_prepare_clears_pending_before_releasing_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    pending_cleared = threading.Event()
    release_finish = threading.Event()
    original_finish = rwkv_scheduler._finish_reviewer_backend_warmup

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        lambda *_args, **_kwargs: identity,
    )

    def finish(warmup_key: tuple[int, int], generation: int) -> None:
        original_finish(warmup_key, generation)
        pending_cleared.set()
        assert release_finish.wait(timeout=5)

    monkeypatch.setattr(
        backend_access,
        "_finish_reviewer_backend_warmup",
        finish,
    )

    prepare_result: Future[bool] = Future()

    def prepare() -> None:
        prepare_result.set_result(
            rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
        )

    prepare_thread = threading.Thread(target=prepare)
    prepare_thread.start()
    assert pending_cleared.wait(timeout=5)
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations

    answer_completed = threading.Event()

    def answer() -> None:
        record_reviewer_answer(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            ease=3,
        )
        answer_completed.set()

    answer_thread = threading.Thread(target=answer)
    answer_thread.start()
    try:
        assert not answer_completed.wait(timeout=0.1)
        assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
    finally:
        release_finish.set()
        prepare_thread.join(timeout=5)
        answer_thread.join(timeout=5)

    assert prepare_result.result(timeout=5) is True
    assert answer_completed.is_set()
    assert runtime.reviewed == [(1, 3)]


def test_force_rebuild_invalidates_an_in_flight_warmup() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    identity = _rwkv_resident_identity()
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = identity
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] = 4
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 4

    assert (
        rwkv_scheduler._warm_up_reviewer_backend(
            reviewer,
            force_rebuild=True,
        )
        is False
    )

    with rwkv_scheduler._reviewer_backend_state_lock:
        assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
        assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 5
        assert (
            rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] == 4
        )
    assert (
        rwkv_scheduler._publish_reviewer_backend_state(
            warmup_key,
            identity,
            expected_generation=4,
        )
        is False
    )


def test_published_state_is_not_ready_until_execution_pending_finishes() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    identity = _rwkv_resident_identity()
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = identity
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] = 3
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 3

    assert rwkv_scheduler._reviewer_backend_warmed_up(reviewer) is False
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is None

    rwkv_scheduler._finish_reviewer_backend_warmup(warmup_key, 3)

    assert rwkv_scheduler._reviewer_backend_warmed_up(reviewer) is True
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is identity


def test_profile_open_reset_preserves_in_flight_warmup_tombstone() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    runtime_state._rwkv_startup_prompt_shown = True
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] = 7
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 7

    rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()

    with rwkv_scheduler._reviewer_backend_state_lock:
        assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 8
        assert (
            warmup_key
            not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
        )
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 8
    rwkv_scheduler._finish_reviewer_backend_warmup(warmup_key, 7)
    with rwkv_scheduler._reviewer_backend_state_lock:
        assert (
            rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] == 8
        )
    assert runtime_state._rwkv_startup_prompt_shown is False


def test_cache_prepare_uses_the_backend_captured_at_begin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    replacement_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(original_backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    captured_backends: list[object] = []

    def restore(
        _reviewer: object,
        *,
        backend: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        captured_backends.append(backend)
        set_reviewer_backend(replacement_backend)
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert captured_backends == [original_backend]
    assert runtime_state._reviewer_backend is replacement_backend
    assert rwkv_scheduler._reviewer_backend_warmup_states == {}


def test_profile_warmups_serialize_backend_runtime_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    old_reviewer = _rwkv_reviewer()
    new_reviewer = _rwkv_reviewer()
    old_reviewer.mw.col.db = SimpleNamespace()
    new_reviewer.mw.col.db = SimpleNamespace()
    old_restore_started = threading.Event()
    release_old_restore = threading.Event()
    new_prepare_started = threading.Event()
    restore_order: list[str] = []
    runtime_profile: list[str] = []

    def restore(
        reviewer: object,
        *,
        backend: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        assert backend is runtime_state._reviewer_backend
        profile = "old" if reviewer is old_reviewer else "new"
        if profile == "old":
            old_restore_started.set()
            assert release_old_restore.wait(timeout=5)
        restore_order.append(profile)
        runtime_profile[:] = [profile]
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )
    old_result: Future[bool] = Future()
    new_result: Future[bool] = Future()

    def prepare(reviewer: object, result: Future[bool]) -> None:
        try:
            if reviewer is new_reviewer:
                new_prepare_started.set()
            result.set_result(
                rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
            )
        except BaseException as exc:
            result.set_exception(exc)

    old_thread = threading.Thread(
        target=prepare,
        args=(old_reviewer, old_result),
    )
    new_thread = threading.Thread(
        target=prepare,
        args=(new_reviewer, new_result),
    )
    old_thread.start()
    assert old_restore_started.wait(timeout=5)
    rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()
    new_thread.start()
    restore_order_before_release: list[str] = []
    try:
        assert new_prepare_started.wait(timeout=5)
        assert not new_result.done()
        restore_order_before_release = list(restore_order)
    finally:
        release_old_restore.set()
    old_thread.join(timeout=5)
    new_thread.join(timeout=5)

    assert restore_order_before_release == []
    assert not old_thread.is_alive()
    assert not new_thread.is_alive()
    assert old_result.result(timeout=5) is False
    assert new_result.result(timeout=5) is True
    assert restore_order == ["old", "new"]
    assert runtime_profile == ["new"]


def test_queued_cache_prepare_claims_generation_after_profile_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    prepare_started = threading.Event()
    restore_calls: list[object] = []

    def restore(*args: object, **kwargs: object) -> object:
        restore_calls.append((args, kwargs))
        return _rwkv_resident_identity()

    monkeypatch.setattr(cache_read, "_restore_reviewer_backend_cache", restore)
    result: Future[bool] = Future()

    def prepare() -> None:
        try:
            prepare_started.set()
            result.set_result(
                rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
            )
        except BaseException as exc:
            result.set_exception(exc)

    rwkv_scheduler._reviewer_backend_execution_lock.acquire()
    thread = threading.Thread(target=prepare)
    queued = False
    try:
        thread.start()
        queued = prepare_started.wait(timeout=5)
        assert not result.done()
        assert not rwkv_scheduler._reviewer_backend_warmup_pending(reviewer)
        rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()
    finally:
        rwkv_scheduler._reviewer_backend_execution_lock.release()
    thread.join(timeout=5)

    assert queued
    assert not thread.is_alive()
    assert result.result(timeout=5) is True
    assert len(restore_calls) == 1
