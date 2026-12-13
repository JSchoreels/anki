# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki import scheduler_pb2
from anki.decks import DeckId
from aqt import rwkv_scheduler
from aqt.rwkv import (
    cache_io,
    cache_metadata,
    cache_read,
    deck_counts,
    models,
    runtime_state,
    settings,
    state_cache,
    warmup,
)
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvReviewInput,
    RwkvReviewState,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
    record_reviewer_answer,
    set_reviewer_backend,
)

from .reviewers import (
    _attach_progress_taskman,
    _rwkv_cache_reviewer,
    _rwkv_checkpoint_test_history,
    _rwkv_resident_identity,
    _write_legacy_rwkv_preservation_marker,
)
from .runtimes import _CacheRuntime


def test_rwkv_model_cache_key_uses_model_content_not_install_path(
    monkeypatch,
    tmp_path,
) -> None:
    first_model_path = tmp_path / "first-install" / "rwkv_inference" / "weights.f32.bin"
    second_model_path = (
        tmp_path / "second-install" / "rwkv_inference" / "weights.f32.bin"
    )
    first_model_path.parent.mkdir(parents=True)
    second_model_path.parent.mkdir(parents=True)
    first_model_path.write_bytes(b"same model")
    second_model_path.write_bytes(b"same model")

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: first_model_path,
    )
    first_key = rwkv_scheduler._rwkv_model_cache_key()
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: second_model_path,
    )
    second_key = rwkv_scheduler._rwkv_model_cache_key()

    assert first_key == second_key
    assert first_key is not None
    assert first_key["sha256"] == hashlib.sha256(b"same model").hexdigest()
    assert "path" not in first_key
    assert "mtimeNs" not in first_key


def test_rwkv_model_cache_key_changes_when_model_content_changes(
    monkeypatch,
    tmp_path,
) -> None:
    model_path = tmp_path / "weights.f32.bin"

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: model_path,
    )

    model_path.write_bytes(b"model one")
    first_key = rwkv_scheduler._rwkv_model_cache_key()
    first_stat = model_path.stat()
    model_path.write_bytes(b"model two")
    # Windows may preserve timestamps across rapid same-size overwrites. Move
    # mtime forward explicitly so this tests cache invalidation instead of the
    # host filesystem's timestamp update behavior.
    os.utime(
        model_path,
        ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns + 1_000_000_000),
    )
    second_key = rwkv_scheduler._rwkv_model_cache_key()

    assert first_key is not None
    assert second_key is not None
    assert first_key["size"] == second_key["size"]
    assert first_key["sha256"] != second_key["sha256"]


def test_rwkv_model_cache_key_memoizes_and_detects_replaced_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    model_path = tmp_path / "weights.f32.bin"
    model_path.write_bytes(b"model one")
    original_stat = model_path.stat()
    hash_file = rwkv_scheduler._sha256_file
    hashed_paths: list[Path] = []

    def count_hash(path: Path) -> str:
        hashed_paths.append(path)
        return hash_file(path)

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(cache_metadata, "_sha256_file", count_hash)

    first_key = rwkv_scheduler._rwkv_model_cache_key()
    assert rwkv_scheduler._rwkv_model_cache_key() == first_key
    assert hashed_paths == [model_path]

    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"model two")
    os.utime(
        replacement,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    replacement.replace(model_path)
    assert model_path.stat().st_mtime_ns == original_stat.st_mtime_ns

    second_key = rwkv_scheduler._rwkv_model_cache_key()

    assert hashed_paths == [model_path, model_path]
    assert first_key is not None
    assert second_key is not None
    assert first_key["size"] == second_key["size"]
    assert first_key["sha256"] != second_key["sha256"]


def test_rwkv_model_cache_key_single_flights_concurrent_hash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    model_path = tmp_path / "weights.f32.bin"
    model_path.write_bytes(b"shared model")
    hash_file = rwkv_scheduler._sha256_file
    hash_started = threading.Event()
    release_hash = threading.Event()
    second_lock_attempted = threading.Event()
    counter_lock = threading.Lock()
    hash_calls = 0

    class ObservedLock:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.counter_lock = threading.Lock()
            self.attempts = 0
            self.second_attempt_saw_locked: list[bool] = []

        def __enter__(self) -> None:
            with self.counter_lock:
                self.attempts += 1
                if self.attempts == 2:
                    self.second_attempt_saw_locked.append(self.lock.locked())
                    second_lock_attempted.set()
            self.lock.acquire()

        def __exit__(
            self,
            _exc_type: object,
            _exc: object,
            _traceback: object,
        ) -> None:
            self.lock.release()

    observed_lock = ObservedLock()

    def controlled_hash(path: Path) -> str:
        nonlocal hash_calls
        with counter_lock:
            hash_calls += 1
        hash_started.set()
        if not release_hash.wait(timeout=5):
            raise TimeoutError("timed out waiting to release model hash")
        return hash_file(path)

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(cache_metadata, "_sha256_file", controlled_hash)
    monkeypatch.setattr(runtime_state, "_rwkv_model_cache_lock", observed_lock)
    results: list[dict[str, object] | None] = []
    failures: list[BaseException] = []

    def compute_key() -> None:
        try:
            results.append(rwkv_scheduler._rwkv_model_cache_key())
        except BaseException as error:
            failures.append(error)

    first = threading.Thread(target=compute_key)
    second = threading.Thread(target=compute_key)
    first.start()
    try:
        assert hash_started.wait(timeout=5)
        second.start()
        assert second_lock_attempted.wait(timeout=5)
        assert observed_lock.second_attempt_saw_locked == [True]
    finally:
        release_hash.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert failures == []
    assert hash_calls == 1
    assert len(results) == 2
    assert results[0] == results[1]


def test_rwkv_state_cache_restores_legacy_embedded_model_key_after_reinstall(
    monkeypatch,
    tmp_path,
) -> None:
    model_bytes = b"same bundled model"
    first_model_path = tmp_path / "first-install" / "rwkv_inference" / "weights.f32.bin"
    second_model_path = (
        tmp_path / "second-install" / "rwkv_inference" / "weights.f32.bin"
    )
    first_model_path.parent.mkdir(parents=True)
    second_model_path.parent.mkdir(parents=True)
    first_model_path.write_bytes(model_bytes)
    second_model_path.write_bytes(model_bytes)
    rows = [
        ((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500),
        ((41 * 86_400 + 3_700) * 1000, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: first_model_path,
    )

    profile_folder = tmp_path / "profile"
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=profile_folder, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert runtime.reviewed == [(1, 2), (1, 3)]

    cache_dir = profile_folder / "rwkv-state-cache"
    metadata_path = cache_dir / "state-v1.meta.json"
    snapshot_path = cache_dir / "snapshot-v1.bin"
    legacy_model_key = {
        "path": str(first_model_path),
        "size": first_model_path.stat().st_size,
        "mtimeNs": first_model_path.stat().st_mtime_ns,
    }
    current_metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert current_metadata is not None
    legacy_metadata = {**current_metadata, "model": legacy_model_key}
    snapshot_metadata, snapshot, history = (
        rwkv_scheduler._decode_rwkv_state_cache_snapshot_file(
            snapshot_path.read_bytes()
        )
    )
    assert snapshot_metadata["model"] == current_metadata["model"]
    snapshot_path.write_bytes(
        rwkv_scheduler._encode_rwkv_state_cache_snapshot_file(
            metadata=legacy_metadata,
            snapshot=snapshot,
            history=history,
        )
    )
    metadata_path.write_text(
        json.dumps(legacy_metadata, separators=(",", ":"), sort_keys=True),
        encoding="utf8",
    )

    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: second_model_path,
    )
    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert restored_runtime.reviewed == []
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]

    compacted_metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert compacted_metadata is not None
    assert compacted_metadata["model"] == rwkv_scheduler._rwkv_model_cache_key()
    compacted_snapshot_metadata, _, _ = (
        rwkv_scheduler._decode_rwkv_state_cache_snapshot_file(
            snapshot_path.read_bytes()
        )
    )
    assert compacted_snapshot_metadata["model"] == compacted_metadata["model"]


def test_reviewer_rwkv_warmup_cache_replays_only_new_revlogs(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    snapshot_path = tmp_path / "rwkv-state-cache" / "snapshot-v1.bin"
    delta_path = tmp_path / "rwkv-state-cache" / "deltas-v1.log"
    snapshot_size = snapshot_path.stat().st_size
    delta_size = delta_path.stat().st_size

    rows.append((second_review, 1, 10, 100, 3, 2345, 2, 5, 2400))
    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert restored_runtime.reviewed == [(1, 3)]
    assert restored_runtime.answered_inputs[0].current_elapsed_seconds == 90_000
    assert snapshot_path.stat().st_size == snapshot_size
    assert delta_path.stat().st_size > delta_size

    delta_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(delta_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert delta_runtime.reviewed == [(1, 3)]
    assert delta_runtime.answered_inputs[0].current_elapsed_seconds == 90_000


@pytest.mark.parametrize("failed_checkpoint_day", [None, 8])
def test_reviewer_rwkv_warmup_recovers_from_checkpoint_after_past_sync(
    monkeypatch,
    tmp_path,
    failed_checkpoint_day: int | None,
) -> None:
    review_ids = {
        day: (day * 86_400 + 100) * 1000 for day in (0, 8, 12, 13, 14, 15, 16)
    }
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows.append((review_ids[13], 1, 10, 100, 1, 1234, 1, 14, 2400))
    rows.sort()
    fully_decoded_paths: list[str] = []
    read_snapshot = rwkv_scheduler._read_rwkv_state_cache_snapshot_file

    def track_full_snapshot_decode(
        path: Path,
    ) -> tuple[
        dict[str, object],
        RwkvBackendCacheSnapshot,
        rwkv_scheduler.RwkvHistoricalReviewInputs,
    ]:
        fully_decoded_paths.append(path.name)
        if (
            failed_checkpoint_day is not None
            and path.name == f"checkpoint-v1-{review_ids[failed_checkpoint_day]}.bin"
        ):
            raise ValueError("simulated unreadable RWKV checkpoint")
        return read_snapshot(path)

    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache_snapshot_file",
        track_full_snapshot_decode,
    )
    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    if failed_checkpoint_day is None:
        assert fully_decoded_paths == [f"checkpoint-v1-{review_ids[8]}.bin"]
        assert restored_runtime.reviewed == [
            (1, 4),
            (1, 1),
            (1, 2),
            (1, 3),
            (1, 4),
        ]
    else:
        assert fully_decoded_paths == [f"checkpoint-v1-{review_ids[8]}.bin"]
        assert restored_runtime.reviewed == [
            (1, 2),
            (1, 3),
            (1, 4),
            (1, 1),
            (1, 2),
            (1, 3),
            (1, 4),
        ]
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["lastReviewId"] == review_ids[16]
    assert metadata["reviewCount"] == 7
    checkpoints = metadata["checkpoints"]
    assert isinstance(checkpoints, list)
    assert [
        {
            "lastReviewId": checkpoint["lastReviewId"],
            "reviewCount": checkpoint["reviewCount"],
        }
        for checkpoint in checkpoints
    ] == [
        {"lastReviewId": review_ids[8], "reviewCount": 2},
    ]
    assert all(
        rwkv_scheduler._rwkv_history_hash_is_valid(checkpoint["historyHash"])
        for checkpoint in checkpoints
    )


def test_reviewer_rwkv_successive_recoveries_reselect_exponential_checkpoints(
    monkeypatch,
    tmp_path,
) -> None:
    review_ids = {
        day: (day * 86_400 + 100) * 1000 for day in (0, 8, 11, 12, 13, 14, 15, 16, 32)
    }
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows.append((review_ids[13], 1, 10, 100, 1, 1234, 1, 14, 2400))
    rows.sort()
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows.extend(
        [
            (review_ids[11], 1, 10, 100, 2, 1234, 1, 12, 2450),
            (review_ids[32], 1, 10, 100, 3, 1234, 1, 33, 2350),
        ]
    )
    rows.sort()
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    checkpoints = metadata["checkpoints"]
    assert isinstance(checkpoints, list)
    assert [
        (checkpoint["lastReviewId"], checkpoint["reviewCount"])
        for checkpoint in checkpoints
    ] == [
        (review_ids[16], 8),
    ]


def test_post_sync_refresh_replays_from_historical_checkpoint(
    monkeypatch,
    tmp_path,
) -> None:
    review_ids = {
        day: (day * 86_400 + 100) * 1000 for day in (0, 8, 12, 13, 14, 15, 16)
    }
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    runtime.reviewed.clear()

    rows.append((review_ids[13], 1, 10, 100, 1, 1234, 1, 14, 2400))
    rows.sort()
    taskman, _progress_updates = _attach_progress_taskman(reviewer.mw)
    completed: list[bool] = []
    count_view_refreshes: list[bool] = []
    reviewer.mw.state = "deckBrowser"
    reviewer.mw.onRefreshTimer = lambda: count_view_refreshes.append(
        rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw)
    )

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert completed == [True]
    # Deck counts deferred during the refresh are rendered once it is ready.
    assert count_view_refreshes == [False]
    assert runtime.reviewed == [
        (1, 4),
        (1, 1),
        (1, 2),
        (1, 3),
        (1, 4),
    ]
    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["label"] == "Updating RWKV state after sync..."
    assert taskman.with_progress_kwargs["uses_collection"] is True


@pytest.mark.parametrize("close_collection", [True, False])
def test_post_sync_refresh_skips_view_refresh_when_collection_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    close_collection: bool,
) -> None:
    from aqt import gui_hooks

    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[(100_000, 1, 10, 100, 3, 1234, 1, 1, 2500)],
    )
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    mw = reviewer.mw
    _attach_progress_taskman(mw)
    mw.state = "deckBrowser"
    completed: list[bool] = []
    refreshes: list[bool] = []
    notifications: list[object] = []

    def on_done() -> None:
        completed.append(True)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        if close_collection:
            mw.col = None

    mw.onRefreshTimer = lambda: refreshes.append(bool(completed))
    recorder = notifications.append
    gui_hooks.rwkv_state_did_prepare.append(recorder)
    try:
        rwkv_scheduler.refresh_rwkv_state_after_sync(mw, on_done)
        assert completed == [True]
        assert refreshes == ([] if close_collection else [True])
        assert notifications == ([] if close_collection else [mw])
    finally:
        gui_hooks.rwkv_state_did_prepare.remove(recorder)


def test_post_sync_refresh_replays_reviews_older_than_eight_days(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    review_ids = {day: (day * 86_400 + 100) * 1000 for day in (0, 7, 8, 12, 14, 15, 16)}
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        "aqt.utils.show_warning",
        lambda message, **_kwargs: warnings.append(message),
    )

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    runtime.reviewed.clear()

    rows.append((review_ids[7], 1, 10, 100, 1, 1234, 1, 8, 2400))
    rows.sort()
    # A collection marker alone cannot prove that post-sync history is the
    # same, even if it happens to match the pre-sync marker.
    monkeypatch.setattr(
        cache_metadata, "_rwkv_state_cache_collection_unchanged", lambda *_args: True
    )
    _taskman, _progress_updates = _attach_progress_taskman(reviewer.mw)
    completed: list[bool] = []

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert completed == [True]
    assert runtime.reviewed == [(1, 2), (1, 1), (1, 3), (1, 4), (1, 2), (1, 3), (1, 4)]
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert "ignoredReviewIds" not in metadata
    assert warnings == []
    assert (
        rwkv_scheduler._read_rwkv_state_cache_binary(
            reviewer,
            backend=backend,
        )
        is not None
    )


def test_old_cache_with_excluded_reviews_is_rebuilt_on_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    review_ids = {day: (day * 86_400 + 100) * 1000 for day in (0, 7, 8, 16)}
    rows = [
        (review_ids[0], 1, 10, 100, 2, 1234, 1, 1, 2500),
        (review_ids[8], 1, 10, 100, 3, 1234, 1, 9, 2500),
        (review_ids[16], 1, 10, 100, 4, 1234, 1, 17, 2500),
    ]
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)

    # Recreate the previous version's cache: its state omits a synchronized
    # review even though that review now exists in the collection.
    rows.insert(1, (review_ids[7], 1, 10, 100, 1, 1234, 1, 8, 2400))
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    metadata["ignoredReviewIds"] = [review_ids[7]]
    cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
    assert cache_dir is not None
    (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).write_text(
        json.dumps(metadata), encoding="utf8"
    )
    rwkv_scheduler._invalidate_reviewer_backend_state(reviewer, reason="test restart")
    runtime.reviewed.clear()

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    assert runtime.reviewed == [(1, 2), (1, 1), (1, 3), (1, 4)]
    rebuilt = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert rebuilt is not None
    assert "ignoredReviewIds" not in rebuilt


def test_rwkv_restore_writes_store_checkpoint_when_ignored_reviews_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stored_history = _rwkv_checkpoint_test_history(2)
    store_path = tmp_path / "rwkv-state-cache" / "state.sqlite3"
    store_path.parent.mkdir()
    store_path.write_bytes(b"store")

    class Runtime:
        resident_warm_up_state = True

        def __init__(self) -> None:
            self.checkpoint_writes: list[tuple[object, ...]] = []
            self.replayed: list[int] = []

        def review(self, **_kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up expected")

        def restore_warm_up_state_checkpoint(self, *_args: object) -> None:
            pass

        def write_warm_up_state_checkpoint(self, *args: object) -> int:
            self.checkpoint_writes.append(args)
            return 3

        def warm_up_reviews(
            self, reviews: Sequence[RwkvReviewInput], **_kwargs: object
        ) -> None:
            self.replayed.append(len(reviews))

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(cast(Any, runtime))
    stored = rwkv_scheduler.RwkvStoredStateCache(
        metadata={"snapshotReviewId": 0},
        snapshot=None,
        history=stored_history,
        pending_history=replace(stored_history, reviews=[], review_ids=[]),
        state_store_path=store_path,
        state_store_generation="generation",
        state_store_segment_id=2,
        ignored_review_ids_changed=True,
    )
    saved: list[int | None] = []
    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: stored,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_metadata_base",
        lambda _reviewer: {},
    )
    monkeypatch.setattr(
        cache_io,
        "_save_reviewer_backend_cache",
        lambda _reviewer, _history, **kwargs: saved.append(
            kwargs["write_context"].state_store_head_segment_id
        ),
    )
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, _history: None,
    )

    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(Any, backend),
        is_current=lambda: True,
    )

    # The backend writer takes the history, not the runtime writer's encoding.
    assert identity is not None
    assert runtime.replayed == [2]
    assert len(runtime.checkpoint_writes) == 1
    assert runtime.checkpoint_writes[0][2] == 2
    assert runtime.checkpoint_writes[0][3:7] == (
        stored_history.last_review_id,
        stored_history.review_count,
        stored_history.history_hash,
        stored_history.replay_key,
    )
    assert runtime.checkpoint_writes[0][-2:] == (False, True)
    assert saved == [3]


def test_rwkv_history_after_validated_prefix_reads_only_new_cards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    # (review_id, card_id, note_id, deck_id, ease, time, type, ivl, factor)
    prefix_rows = [
        (1_000, 1, 10, 100, 3, 1234, 0, 1, 2500),
        (2_000, 2, 20, 100, 3, 1234, 0, 1, 2500),
        (3_000, 3, 30, 100, 3, 1234, 0, 1, 2500),
        (4_000, 1, 10, 100, 3, 1234, 1, 3, 2500),
        (5_000, 2, 20, 100, 1, 1234, 1, 1, 2400),
        (6_000, 3, 30, 100, 3, 1234, 1, 4, 2500),
    ]
    appended_rows = [
        (7_000, 1, 10, 100, 1, 1234, 2, 1, 2300),
        (8_000, 4, 40, 100, 3, 1234, 0, 1, 2500),
        (9_000, 1, 10, 100, 3, 1234, 1, 2, 2300),
    ]
    ignored = frozenset({5_000})
    prefix = rwkv_scheduler._historical_rwkv_review_inputs(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=list(prefix_rows)),
        ignored_review_ids=ignored,
    )
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[*prefix_rows, *appended_rows],
    )
    full = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        ignored_review_ids=ignored,
    )
    queries: list[str] = []
    all_rows = reviewer.mw.col.db.all

    def recording_all(sql: str, *args: object) -> list[tuple[int, ...]]:
        queries.append(sql)
        return all_rows(sql, *args)

    reviewer.mw.col.db.all = recording_all

    suffix = rwkv_scheduler._historical_rwkv_review_inputs_after_prefix(
        reviewer,
        prefix,
    )

    assert suffix.review_ids == [7_000, 8_000, 9_000]
    assert suffix.reviews == full.reviews[-3:]
    assert (
        suffix.last_review_id,
        suffix.review_count,
        suffix.history_hash,
        suffix.ignored_review_ids,
        suffix.previous_review_id_by_card,
        suffix.review_count_by_card,
    ) == (
        full.last_review_id,
        full.review_count,
        full.history_hash,
        (5_000,),
        full.previous_review_id_by_card,
        full.review_count_by_card,
    )
    history_queries = [sql for sql in queries if "from revlog r" in sql]
    assert history_queries
    assert all("r.cid in (1,4)" in sql for sql in history_queries[1:])


def test_stale_post_sync_failure_does_not_clobber_newer_ready_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.state = "pre-sync"
            self.restored: list[str] = []

        def cache_snapshot(self) -> str:
            return self.state

        def restore_cache_snapshot(self, snapshot: str) -> None:
            self.restored.append(snapshot)
            self.state = snapshot

    class DeferredTaskman:
        def __init__(self) -> None:
            self.future: Future[bool] | None = None
            self.on_done: Callable[[Future[bool]], None] | None = None

        def with_progress(
            self,
            task: Callable[[], bool],
            on_done: Callable[[Future[bool]], None],
            **_kwargs: object,
        ) -> None:
            self.future = Future()
            self.future.set_result(task())
            self.on_done = on_done

        def finish(self) -> None:
            assert self.future is not None
            assert self.on_done is not None
            self.on_done(self.future)

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = None
    monkeypatch.setattr(
        warmup,
        "_warm_up_reviewer_backend",
        lambda reviewer, **_kwargs: False,
    )
    taskman = DeferredTaskman()
    reviewer.mw.taskman = taskman
    completed: list[bool] = []

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is True
    assert completed == []

    backend.state = "newer-ready"
    generation = rwkv_scheduler._reviewer_backend_warmup_generations[key]
    newer_identity = replace(_rwkv_resident_identity(), last_review_id=123)
    assert rwkv_scheduler._publish_reviewer_backend_state(
        key,
        newer_identity,
        expected_generation=generation,
    )

    taskman.finish()

    assert backend.restored == []
    assert backend.state == "newer-ready"
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == newer_identity
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False
    assert completed == [True]


def test_post_sync_refresh_cleans_up_when_with_progress_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = None
    restored: list[RwkvBackendCacheSnapshot] = []
    original_restore = backend.restore_cache_snapshot

    def restore(snapshot: RwkvBackendCacheSnapshot) -> None:
        restored.append(snapshot)
        original_restore(snapshot)

    monkeypatch.setattr(backend, "restore_cache_snapshot", restore)

    class Taskman:
        def with_progress(
            self,
            task: Callable[[], bool],
            on_done: Callable[[Future[bool]], None],
            **_kwargs: object,
        ) -> None:
            future: Future[bool] = Future()
            future.set_exception(RuntimeError("failed to launch progress task"))
            on_done(future)
            raise RuntimeError("failed after callback")

    reviewer.mw.taskman = Taskman()
    completed: list[bool] = []

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert restored == []
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False
    assert completed == [True]


def test_rwkv_state_cache_build_uses_modal_progress(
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
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    prewarm_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        deck_counts,
        "prewarm_reviewer_queue_score_cache",
        lambda _reviewer, **kwargs: prewarm_calls.append(kwargs),
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    taskman, progress_updates = _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw)

    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["immediate"] is True
    assert taskman.with_progress_kwargs["uses_collection"] is True
    assert taskman.with_progress_kwargs["title"] == "RWKV State Cache"
    assert prewarm_calls == [
        {
            "reason": "state cache build",
            "include_parent_scope": False,
        }
    ]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert any(
        update["value"] == 0
        and update["max"] == 2
        and str(update["label"]).startswith("Preparing RWKV review inputs: 0/2 reviews")
        for update in progress_updates
    )
    assert any(
        update["value"] == 2
        and update["max"] == 2
        and str(update["label"]).startswith("Preparing RWKV review inputs: 2/2 reviews")
        for update in progress_updates
    )
    assert any(
        update["value"] == 2
        and update["max"] == 2
        and str(update["label"]).startswith(
            "Building RWKV state cache: 2/2 reviews | elapsed: "
        )
        and str(update["label"]).endswith(" | remaining: 0s")
        for update in progress_updates
    )


@pytest.mark.parametrize("native_history", [True, False])
def test_reset_history_ignores_legacy_preservation_markers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from anki.collection import Collection

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        cards = []
        for name in ("Reset", "Keep"):
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = name
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
            for ease in (4, 3):
                card = col.get_card(card.id)
                card.start_timer()
                col.sched.answerCard(card, ease)
            cards.append(card.id)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        before = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        reset_card, kept_card = cards
        cutoff = before.previous_review_id_by_card[reset_card]
        col.sched.schedule_cards_as_new(
            [reset_card], restore_position=False, reset_counts=True
        )
        _write_legacy_rwkv_preservation_marker(tmp_path, {reset_card: cutoff})
        reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))

        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

        assert history.review_count_by_card == {kept_card: 2}
        assert [review.identity.card_id for review in history.reviews] == [
            kept_card,
            kept_card,
        ]
        col.undo()
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 4
        col.redo()
        assert rwkv_scheduler._historical_rwkv_review_inputs(
            reviewer
        ).review_count_by_card == {kept_card: 2}
    finally:
        col.close()


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("delete_cache", [False, True])
@pytest.mark.parametrize("force_rebuild", [False, True])
def test_reset_rebuild_and_relearn_keeps_rwkv_state_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    delete_cache: bool,
    force_rebuild: bool,
) -> None:
    import shutil

    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs
    from aqt.main import AnkiQt

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        card_ids = []
        for name in ("Reset A", "Reset B", "Keep"):
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = name
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
            card_ids.append(card.id)
            for ease in (4, 3):
                card = col.get_card(card.id)
                card.start_timer()
                col.sched.answerCard(card, ease)
        reset_cards = card_ids[:2]
        kept_card = card_ids[2]
        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
        )
        reviewer = SimpleNamespace(mw=mw, _v3=SimpleNamespace())
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            models, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        monkeypatch.setattr(
            deck_counts,
            "prewarm_reviewer_queue_score_cache",
            lambda *_args, **_kwargs: None,
        )
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        _attach_progress_taskman(mw)
        mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 6

        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                reset_cards, restore_position=False, reset_counts=True
            ),
            card_ids=reset_cards,
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 2
        while timers:
            timers.pop(0)()
        repositioned = col.sched.reposition_new_cards(
            reset_cards,
            starting_from=1,
            step_size=1,
            randomize=False,
            shift_existing=False,
        )
        rwkv_scheduler.study_queues_did_change(mw, None, repositioned.changes)
        if delete_cache:
            # Close the collection's attached retrievability database before
            # deleting the cache, as when removing it while Anki is shut down.
            col.close()
            shutil.rmtree(tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR)
            col = Collection(str(tmp_path / "collection.anki2"))
            mw.col = col
            if not native_history:
                monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)

        rwkv_scheduler.build_rwkv_state_cache_with_progress(
            mw, force_rebuild=force_rebuild
        )
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert set(backend.cache_snapshot().card_states) == {kept_card}
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 2
        assert timers == []

        for card_id in reset_cards:
            card = col.get_card(card_id)
            card.start_timer()
            states = col.sched.get_scheduling_states(card_id)
            reviewer._v3.states = states
            answer = col.sched.build_answer(
                card=card, states=states, rating=scheduler_pb2.CardAnswer.AGAIN
            )
            rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, 1)
            changes = col.sched.answer_card(answer)
            record_reviewer_answer(reviewer, card, 1)
            AnkiQt.on_operation_did_execute(mw, changes, reviewer)
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert card_id in backend.cache_snapshot().card_states
            assert timers == []

        restored_runtime = _CacheRuntime()
        set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert [
            review.identity.card_id for review in restored_runtime.answered_inputs
        ] == reset_cards
        assert [review.card_type for review in restored_runtime.answered_inputs] == [
            RwkvReviewState.LEARN_START,
            RwkvReviewState.LEARN_START,
        ]
        assert set(
            rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count_by_card
        ) == set(card_ids)
    finally:
        col.close()


def test_warmup_rebuilds_legacy_preservation_cache_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[
            (1000, 1, 10, 100, 3, 100, 0, 1, 2500),
            (2000, 1, 10, 100, 3, 100, 1, 1, 2500),
        ],
    )
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    metadata_path = (
        tmp_path
        / rwkv_scheduler._RWKV_STATE_CACHE_DIR
        / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE
    )
    metadata = json.loads(metadata_path.read_text(encoding="utf8"))
    metadata["presetReplaySemantics"] = 4
    metadata_path.write_text(json.dumps(metadata), encoding="utf8")

    rebuilt_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(rebuilt_runtime))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    assert len(rebuilt_runtime.answered_inputs) == 2

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    assert restored_runtime.answered_inputs == []


def test_rwkv_state_cache_recovery_is_coalesced_until_scheduled_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timers: list[Callable[[], None]] = []
    builds: list[str | None] = []
    mw = SimpleNamespace(
        state="deckBrowser",
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        models,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(
        state_cache,
        "_rwkv_resident_state_ready",
        lambda _mw: False,
    )
    monkeypatch.setattr(
        state_cache,
        "build_rwkv_state_cache_with_progress",
        lambda _mw, **kwargs: builds.append(kwargs.get("recovery_reason")),
    )

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="reviewer exit",
    )
    assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="overview",
    )
    assert rwkv_scheduler.rwkv_state_cache_loading(mw)
    assert len(timers) == 1

    timers.pop()()

    assert builds == ["reviewer exit"]
    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)


@pytest.mark.parametrize("allow_during_review", [False, True])
def test_rwkv_state_cache_recovery_refreshes_review_only_when_requested(
    monkeypatch: pytest.MonkeyPatch, allow_during_review: bool
) -> None:
    timers: list[Callable[[], None]] = []
    builds: list[str] = []
    refreshed: list[bool] = []
    mw = SimpleNamespace(
        state="review",
        col=object(),
        reviewer=SimpleNamespace(
            op_executed=lambda changes, _handler, *, focused: refreshed.append(
                changes.study_queues and focused
            )
        ),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        models,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(state_cache, "_rwkv_resident_state_ready", lambda _mw: False)

    def build(_mw, *, recovery_reason, on_done) -> None:
        builds.append(recovery_reason)
        on_done(True)

    monkeypatch.setattr(state_cache, "build_rwkv_state_cache_with_progress", build)

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="preset change",
        allow_during_review=allow_during_review,
    )
    timers.pop()()

    assert builds == (["preset change"] if allow_during_review else [])
    assert refreshed == ([True] if allow_during_review else [])
