# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import weakref
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

import anki.lang
from anki.collection import Progress
from aqt import rwkv_scheduler
from aqt.progress import ProgressUpdate
from aqt.rwkv import (
    cache_files,
    cache_metadata,
    cache_read,
    calibration,
    common,
    deck_counts,
    models,
    review_history,
    runtime_state,
    scheduling_states,
    warmup,
)
from aqt.rwkv_scheduler import RwkvStatefulReviewerBackend, set_reviewer_backend
from aqt.utils import tr

from .reviewers import (
    _attach_progress_taskman,
    _rwkv_cache_reviewer,
    _rwkv_checkpoint_test_history,
    _rwkv_review_input,
    _rwkv_sse_harness_review_retrievability,
)
from .runtimes import (
    _CacheRuntime,
    _FailingReplayStashingRuntime,
    _SpillingResidentCacheRuntime,
    _StashingResidentCacheRuntime,
)


def _calibration_dialog(mw):
    anki.lang.set_lang("en")
    taskman, _ = _attach_progress_taskman(mw)

    def with_backend_progress(task, progress_update, on_done, **kwargs):
        taskman.poll = progress_update
        taskman.with_progress(task, on_done, **kwargs)

    taskman.with_backend_progress = with_backend_progress
    return taskman


@pytest.mark.parametrize("calibration_ready", [True, False])
def test_calibration_preparation_refreshes_both_predictions_without_state_build(
    monkeypatch, tmp_path, calibration_ready
) -> None:
    steps: list[str] = []
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    taskman = _calibration_dialog(reviewer.mw)
    backend_progress = Progress()
    preset = backend_progress.compute_params
    preset.current_preset = 2
    preset.total_presets = 3
    preset.current = 125
    preset.total = 500
    updates: list[ProgressUpdate] = []

    def poll() -> None:
        update = ProgressUpdate()
        taskman.poll(backend_progress, update)
        updates.append(update)

    def rebuild() -> None:
        steps.append("fsrs")
        poll()

    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    epoch_path = cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE
    epoch_path.write_text("stale")
    reviewer.mw.col._backend = SimpleNamespace(
        clear_review_retrievability_cache=lambda: steps.append("clear"),
        rebuild_fsrs_review_retrievability_cache=rebuild,
    )

    def recompute(_mw, *, progress):
        assert not epoch_path.exists()
        steps.append("rwkv")
        poll()
        progress("Replaying reviews", 40, 80)
        poll()
        return calibration_ready

    warm_up = MagicMock()
    tooltips: list[str] = []
    monkeypatch.setattr(warmup, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr(calibration, "recompute_rwkv_calibration_data", recompute)
    monkeypatch.setattr(
        "aqt.utils.tooltip", lambda text, **kwargs: tooltips.append(text)
    )

    rwkv_scheduler.prepare_rwkv_calibration_data_with_progress(reviewer.mw)

    assert steps == ["clear", "fsrs", "rwkv"]
    warm_up.assert_not_called()
    assert taskman.with_progress_kwargs["title"] == "Calibration Data"
    fsrs, loading, replay = updates
    assert fsrs.label == (
        tr.statistics_rwkv_fsrs_preset(current_count=2, total_count=3)
        + "\n"
        + tr.statistics_rwkv_fsrs_validation(percent=25)
    )
    assert (fsrs.value, fsrs.max) == (125, 500)
    assert loading.label == "Loading RWKV review history..."
    assert loading.max is None
    assert (replay.label, replay.value, replay.max) == ("Replaying reviews", 40, 80)
    assert tooltips == [
        "Calibration data prepared."
        if calibration_ready
        else "Calibration data could not be prepared."
    ]


def test_calibration_preparation_stops_when_fsrs_rebuild_fails(
    monkeypatch, tmp_path
) -> None:
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _calibration_dialog(reviewer.mw)
    reviewer.mw.col._backend = SimpleNamespace(
        clear_review_retrievability_cache=MagicMock(),
        rebuild_fsrs_review_retrievability_cache=MagicMock(
            side_effect=RuntimeError("FSRS failed")
        ),
    )
    recompute = MagicMock()
    tooltips: list[str] = []
    monkeypatch.setattr(calibration, "recompute_rwkv_calibration_data", recompute)
    monkeypatch.setattr(
        "aqt.utils.tooltip", lambda text, **kwargs: tooltips.append(text)
    )

    rwkv_scheduler.prepare_rwkv_calibration_data_with_progress(reviewer.mw)

    recompute.assert_not_called()
    assert tooltips == ["Calibration data preparation failed."]


def test_rwkv_state_cache_build_warns_when_only_session_state_is_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    warnings: list[str] = []
    tooltips: list[str] = []

    def warm_up(_mw: object, **kwargs: object) -> bool:
        on_error = kwargs.get("on_cache_persistence_error")
        assert callable(on_error)
        on_error(PermissionError("simulated locked cache file"))
        return True

    monkeypatch.setattr(warmup, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr(
        "aqt.utils.show_warning",
        lambda text, **_kwargs: warnings.append(text),
    )
    monkeypatch.setattr(
        "aqt.utils.tooltip",
        lambda text, **_kwargs: tooltips.append(text),
    )
    monkeypatch.setattr(
        deck_counts,
        "prewarm_reviewer_queue_score_cache",
        lambda *_args, **_kwargs: None,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw)

    assert tooltips == []
    assert len(warnings) == 1
    assert "ready for this session" in warnings[0]
    assert "simulated locked cache file" in warnings[0]
    assert str(tmp_path / "rwkv-state-cache") in warnings[0]
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False


def test_warmup_keeps_resident_identity_when_cache_write_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    review_id = (42 * 86_400 + 1000) * 1000
    rows = [(review_id, 1, 10, 100, 3, 1234, 1, 5, 2500)]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    expected_history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

    def fail_write(_path: Path, _data: bytes) -> None:
        raise OSError("simulated state-cache write failure")

    monkeypatch.setattr(cache_files, "_atomic_write", fail_write)
    persistence_errors: list[Exception] = []

    assert (
        rwkv_scheduler._warm_up_reviewer_backend(
            reviewer,
            on_cache_persistence_error=persistence_errors.append,
        )
        is True
    )
    assert len(persistence_errors) == 1
    assert str(persistence_errors[0]) == "simulated state-cache write failure"

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = rwkv_scheduler._reviewer_backend_warmup_states[warmup_key]
    assert resident_identity == rwkv_scheduler._resident_state_identity(
        expected_history
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0),
        resident_identity,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_read_rwkv_state_cache_metadata",
        lambda _reviewer: pytest.fail(
            "resident identity must not be recovered from stale disk metadata"
        ),
    )
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(
        reviewer
    ) == rwkv_scheduler._resident_state_identity(expected_history)


def test_rwkv_state_cache_build_backfills_missing_review_retrievability_cache(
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

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    reviewer.mw.col.rwkv_retrievability_rows.clear()
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        reviewer.mw,
        record_retrievability_cache=True,
    )

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (first_review, pytest.approx(0.45), "rwkv_state_cache_build"),
        (second_review, pytest.approx(0.45), "rwkv_state_cache_build"),
    ]


def test_rwkv_state_cache_build_backfills_missing_review_cache_when_already_warm(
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

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    reviewer.mw.col.rwkv_retrievability_rows.clear()
    runtime.reviewed.clear()
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        reviewer.mw,
        record_retrievability_cache=True,
    )

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (first_review, pytest.approx(0.45), "rwkv_state_cache_build"),
        (second_review, pytest.approx(0.45), "rwkv_state_cache_build"),
    ]


@pytest.mark.parametrize("configured", [False, True])
def test_ensure_rwkv_calibration_data_releases_duplicate_history_and_restores_state(
    monkeypatch,
    tmp_path,
    configured,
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

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend if configured else None)
    if not configured:

        def configure():
            if runtime_state._reviewer_backend is None:
                set_reviewer_backend(backend)
            return True

        monkeypatch.setattr(
            models, "configure_reviewer_backend_from_environment", configure
        )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    if configured:
        assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    before = backend.cache_snapshot()
    assert reviewer.mw.col.rwkv_retrievability_rows == []
    assert rwkv_scheduler.rwkv_calibration_data_available(reviewer.mw) is False

    runtime.reviewed.clear()
    histories = []
    original = rwkv_scheduler._historical_rwkv_review_inputs

    def track_history(*args, **kwargs):
        history = original(*args, **kwargs)
        histories.append(weakref.ref(history))
        assert sum(ref() is not None for ref in histories) == 1
        return history

    monkeypatch.setattr(review_history, "_historical_rwkv_review_inputs", track_history)
    assert rwkv_scheduler.ensure_rwkv_calibration_data(reviewer.mw) is True
    assert len(histories) == (1 if configured else 2)
    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert backend.cache_snapshot() == before
    monkeypatch.setattr(
        cache_metadata, "_rwkv_calibration_epoch_current", lambda _reviewer: True
    )
    # The availability API also requires the warmed resident-state metadata.
    assert rwkv_scheduler.rwkv_calibration_data_available(reviewer.mw) is configured
    assert {row[4] for row in reviewer.mw.col.rwkv_retrievability_rows} == {
        rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT,
        rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD,
    }

    if configured:
        runtime.reviewed.clear()
        assert rwkv_scheduler.ensure_rwkv_calibration_data(reviewer.mw) is True
        assert runtime.reviewed == []


@pytest.mark.parametrize("change", ["generation", "replay", "history", "ignored"])
def test_rwkv_calibration_rejects_history_changed_after_preparation(
    monkeypatch,
    tmp_path,
    change,
) -> None:
    first = (40 * 86_400 + 100) * 1000
    second = (41 * 86_400 + 3700) * 1000
    rows = [
        (first, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw)
    before = backend.cache_snapshot()
    runtime.reviewed.clear()
    original = rwkv_scheduler._historical_rwkv_review_inputs

    def change_after_preparation(*args, **kwargs):
        history = original(*args, **kwargs)
        if change == "generation":
            key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
            with rwkv_scheduler._reviewer_backend_state_lock:
                rwkv_scheduler._reviewer_backend_warmup_generations[key] += 1
        elif change == "replay":
            monkeypatch.setattr(
                models,
                "_rwkv_replay_semantics_key",
                lambda *args, **kwargs: "changed",
            )
        else:
            identity = rwkv_scheduler._RwkvHistoryPrefixIdentity(
                history.last_review_id,
                history.review_count + (change == "history"),
                history.history_hash,
            )
            fingerprint = rwkv_scheduler._RwkvHistoricalReviewFingerprint(
                identity,
                (first,) if change == "ignored" else (),
                history.review_count,
                True,
            )
            monkeypatch.setattr(
                review_history,
                "_rwkv_historical_review_fingerprint",
                lambda *args, **kwargs: fingerprint,
            )
        return history

    monkeypatch.setattr(
        review_history, "_historical_rwkv_review_inputs", change_after_preparation
    )
    assert rwkv_scheduler.ensure_rwkv_calibration_data(reviewer.mw) is False
    assert runtime.reviewed == []
    assert reviewer.mw.col.rwkv_retrievability_rows == []
    assert backend.cache_snapshot() == before


@pytest.mark.parametrize("spill_to_file", [False, True])
def test_rwkv_calibration_recompute_stashes_resident_state_in_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    spill_to_file: bool,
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

    runtime = (
        _SpillingResidentCacheRuntime()
        if spill_to_file
        else _StashingResidentCacheRuntime()
    )
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    before = backend.cache_snapshot()
    snapshot_count = runtime.snapshot_count
    replay_count = len(runtime.return_snapshot_flags)
    releases: list[bool] = []
    monkeypatch.setattr(
        common,
        "_release_rwkv_free_memory",
        lambda: releases.append(runtime.stashed is None),
    )

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is True

    assert releases == [True]
    assert len(runtime.return_snapshot_flags) == replay_count + 1
    assert runtime.stash_count == 1
    assert runtime.stashed is None
    assert runtime.snapshot_count == snapshot_count
    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == before
    if spill_to_file:
        assert isinstance(runtime, _SpillingResidentCacheRuntime)
        cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
        assert cache_dir is not None
        assert runtime.spill_path == cache_dir / "stash-spill.bin"
        assert runtime.spill_path is not None
        assert not runtime.spill_path.exists()


@pytest.mark.parametrize("spill_to_file", [False, True])
def test_rwkv_calibration_recompute_restores_stashed_state_when_replay_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    spill_to_file: bool,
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

    runtime = (
        _SpillingResidentCacheRuntime()
        if spill_to_file
        else _FailingReplayStashingRuntime()
    )
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    before = backend.cache_snapshot()
    runtime.fail_replays = True
    releases: list[bool] = []
    monkeypatch.setattr(
        common,
        "_release_rwkv_free_memory",
        lambda: releases.append(runtime.stashed is None),
    )

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is False

    assert releases == [True]
    assert runtime.stash_count == 1
    assert runtime.stashed is None
    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == before
    if spill_to_file:
        assert isinstance(runtime, _SpillingResidentCacheRuntime)
        assert runtime.spill_path is not None
        assert not runtime.spill_path.exists()


def test_rwkv_calibration_recovers_after_stash_restore_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [(first_review, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    runtime.fail_restores = True

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is False

    assert runtime.stashed is None
    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert runtime.spill_path is not None
    assert not runtime.spill_path.exists()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations

    rows.append((second_review, 2, 20, 100, 3, 2345, 2, 5, 2400))
    runtime.fail_restores = False
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    before = backend.cache_snapshot()
    assert before.card_states == {1: b"card-1-2", 2: b"card-2-3"}
    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw)
    assert runtime.stash_count == 2
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    assert not runtime.spill_path.exists()


def test_rwkv_calibration_recompute_uses_fsrs_validation_folds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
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
    monkeypatch.setattr(
        calibration,
        "_active_fsrs_validation_fold_indices",
        lambda _reviewer, *, last_review_id: {first_review: 3},
    )

    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is True
    cache_rows = {
        review_id: (sample_role, fold_index)
        for review_id, _prediction, _source, _updated_at, sample_role, fold_index in (
            reviewer.mw.col.rwkv_retrievability_rows
        )
    }
    assert cache_rows == {
        first_review: (
            rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD,
            3,
        ),
        second_review: (
            rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT,
            -1,
        ),
    }


def test_rwkv_calibration_recompute_prunes_superseded_rows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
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

    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    deleted_review, legacy_review, answered_review = 7, 8, 9
    reviewer.mw.col.rwkv_retrievability_rows[:] = [
        (deleted_review, 0.4, "rwkv_calibration_recompute", 0, "test_fold", 1),
        (legacy_review, 0.5, "rwkv_calibration_train", 0, "final_fit", -1),
        (answered_review, 0.6, "rwkv_review", 0, "post_optimization", -1),
    ]

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is True

    remaining = {
        review_id: source
        for review_id, _prediction, source, _updated_at, _role, _fold in (
            reviewer.mw.col.rwkv_retrievability_rows
        )
    }
    assert remaining == {
        answered_review: "rwkv_review",
        first_review: "rwkv_calibration_recompute",
        second_review: "rwkv_calibration_recompute",
    }


def test_rwkv_calibration_epoch_follows_state_cache_lineage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_metadata_usable",
        lambda *_args, **_kwargs: True,
    )
    cache_dir = tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR
    cache_dir.mkdir()
    metadata: dict[str, object] = {
        "collection": {"created": 1},
        "model": {"model": "test"},
        "replayKey": "replay",
        "presetReplaySemantics": 3,
        "dynamicPresetReplay": False,
        "storeGeneration": "generation-1",
        "snapshotSegmentId": 2,
        "snapshotHistoryHash": "a" * 64,
        "lastReviewId": 5,
    }

    def write_metadata(**changes: object) -> None:
        (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).write_text(
            json.dumps({**metadata, **changes})
        )

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)))
    )
    write_metadata()
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, cast(Any, None))
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is True

    # New answers extend the delta log without changing the lineage.
    write_metadata(lastReviewId=9)
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is True
    # A recovery writes a new segment and a rebuild a new store.
    write_metadata(snapshotSegmentId=3)
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is False
    write_metadata(storeGeneration="generation-2")
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is False
    # Ignored reviews make the state differ from the full replayed history.
    write_metadata(ignoredReviewIds=[4])
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is False
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, cast(Any, None))
    assert not (cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE).exists()


def test_rwkv_calibration_availability_rejects_rebuilt_state_with_old_predictions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    metadata: dict[str, object] = {
        "storeGeneration": "original",
        "snapshotSegmentId": 2,
        "model": {"model": "test"},
        "lastReviewId": 3000,
        "reviewCount": 3,
    }
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    monkeypatch.setattr(
        cache_metadata, "_read_rwkv_state_cache_metadata", lambda _reviewer: metadata
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_metadata_usable",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        cache_read,
        "_rwkv_review_retrievability_cache_complete",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        calibration,
        "_rwkv_calibration_test_folds_match_fsrs",
        lambda *_args, **_kwargs: True,
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            col=SimpleNamespace(db=SimpleNamespace(scalar=lambda *_args: 1)),
        )
    )
    (tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR).mkdir()
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, cast(Any, None))

    assert rwkv_scheduler._rwkv_calibration_data_available(reviewer) is True
    metadata["storeGeneration"] = "rebuilt"
    assert rwkv_scheduler._rwkv_calibration_data_available(reviewer) is False


def test_rwkv_calibration_realign_relabels_existing_predictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        (1, 0.5, "final_fit", -1),
        (2, 0.25, "final_fit", -1),
        (3, 0.75, "test_fold", 1),
    ]
    written: list[tuple[object, ...]] = []
    pruned: list[list[tuple[object, ...]]] = []

    class Backend:
        def set_rwkv_review_retrievability_cache_rows(
            self, *, source: str, rows: Sequence[Any]
        ) -> None:
            written.extend(
                (source, row.revlog_id, row.prediction, row.sample_role, row.fold_index)
                for row in rows
            )

        def prune_rwkv_review_retrievability_cache_rows(
            self,
            *,
            source: str,
            keep: Sequence[Any],
            superseded_sources: Sequence[str],
        ) -> int:
            pruned.append(
                sorted((key.revlog_id, key.sample_role, key.fold_index) for key in keep)
            )
            return 0

    collection = SimpleNamespace(
        _backend=Backend(),
        db=SimpleNamespace(all=lambda _sql, *_args: list(rows)),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    answer = SimpleNamespace(ease=3)
    history = SimpleNamespace(review_ids=[1, 2, 3], reviews=[answer, answer, answer])
    monkeypatch.setattr(
        cache_metadata, "_rwkv_calibration_epoch_current", lambda _reviewer: True
    )
    monkeypatch.setattr(
        calibration,
        "_rwkv_calibration_data_available",
        lambda _reviewer, *, history: True,
    )
    monkeypatch.setattr(
        calibration,
        "_rwkv_calibration_fold_role_maps",
        lambda _reviewer, _history: (
            {1: "test_fold", 2: "final_fit", 3: "test_fold"},
            {1: 0, 3: 1},
        ),
    )

    assert rwkv_scheduler._realign_rwkv_calibration_data(reviewer, cast(Any, history))
    # Only review 1 changed role; its prediction is reused, not replayed.
    assert written == [("rwkv_calibration_recompute", 1, 0.5, "test_fold", 0)]
    assert pruned == [[(1, "test_fold", 0), (2, "final_fit", -1), (3, "test_fold", 1)]]

    written.clear()
    pruned.clear()
    history.review_ids.append(4)
    history.reviews.append(answer)
    # An answer without a prediction needs the full recompute instead.
    assert not rwkv_scheduler._realign_rwkv_calibration_data(
        reviewer, cast(Any, history)
    )
    assert written == []
    assert pruned == []


def test_rwkv_answered_review_retrievability_queries_pre_answer_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        duration_millis=4000,
    )
    monkeypatch.setattr(
        scheduling_states,
        "rwkv_review_identity",
        lambda _reviewer, _card: review_input.identity,
    )
    monkeypatch.setattr(
        scheduling_states, "rwkv_review_input", lambda **_kwargs: review_input
    )

    assert backend.answered_review_retrievability(
        reviewer=object(), card=object(), ease=3
    ) == pytest.approx(0.45)
    # Querying never applies the answer to the recurrent state.
    assert runtime.reviewed == []


def test_rwkv_answer_calibration_prediction_records_only_in_current_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[tuple[str, int, float]] = []

    class Backend:
        def set_rwkv_review_retrievability_cache_rows(
            self, *, source: str, rows: Sequence[Any]
        ) -> None:
            written.extend((source, row.revlog_id, row.prediction) for row in rows)

    collection = SimpleNamespace(
        _backend=Backend(),
        db=SimpleNamespace(scalar=lambda _sql, card_id: 70 + card_id),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    card = SimpleNamespace(id=7)
    predictor = SimpleNamespace(
        answered_review_retrievability=lambda **_kwargs: 0.5,
    )
    epoch_current = [False]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_calibration_epoch_current",
        lambda _reviewer: epoch_current[0],
    )

    assert (
        rwkv_scheduler._rwkv_answer_calibration_prediction(reviewer, predictor, card, 3)
        is None
    )
    epoch_current[0] = True
    prediction = rwkv_scheduler._rwkv_answer_calibration_prediction(
        reviewer, predictor, card, 3
    )
    assert prediction == 0.5
    rwkv_scheduler._record_rwkv_answer_calibration_prediction(reviewer, card, 0.5)
    # The answer's own revlog row, under the recompute source.
    assert written == [("rwkv_calibration_recompute", 77, 0.5)]


def test_rwkv_calibration_fold_roles_fall_back_to_chronological_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(10)
    monkeypatch.setattr(
        calibration,
        "_active_fsrs_validation_fold_indices",
        lambda _reviewer, *, last_review_id: None,
    )

    sample_roles, fold_indices = rwkv_scheduler._rwkv_calibration_fold_role_maps(
        object(),
        history,
    )

    assert [sample_roles[review_id] for review_id in history.review_ids] == [
        *[rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT] * 7,
        *[rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD] * 3,
    ]
    assert [fold_indices[review_id] for review_id in history.review_ids] == [
        *[-1] * 7,
        *[0] * 3,
    ]


@pytest.mark.parametrize("fold_index, aligned", [(0, False), (3, True)])
def test_rwkv_calibration_alignment_checks_fold_indices(
    fold_index: int, aligned: bool
) -> None:
    backend = SimpleNamespace(
        active_fsrs_validation_folds=lambda through: {through: 3},
        active_rwkv_test_folds=lambda through: {through: fold_index},
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )

    assert (
        rwkv_scheduler._rwkv_calibration_test_folds_match_fsrs(
            reviewer, last_review_id=1_000
        )
        is aligned
    )


def test_rwkv_state_cache_build_satisfies_sse_explicit_revlog_contract(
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

    assert (
        rwkv_scheduler.warm_up_rwkv_state(
            reviewer.mw,
            force_rebuild=True,
            require_retrievability_cache=True,
        )
        is True
    )

    assert _rwkv_sse_harness_review_retrievability(
        reviewer.mw.col,
        [first_review, second_review],
    ) == {
        "column": "search_stats_rwkv_review_retrievability",
        "data": [
            (first_review, pytest.approx(0.45)),
            (second_review, pytest.approx(0.45)),
        ],
    }
    assert _rwkv_sse_harness_review_retrievability(
        reviewer.mw.col,
        [first_review, second_review + 1],
    ) == {"column": None, "data": []}


def test_srs_benchmark_state_cache_build_satisfies_sse_explicit_revlog_contract(
    monkeypatch,
    tmp_path,
) -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def item(self) -> float:
            return 0.72

    class Process:
        def __init__(self) -> None:
            self.query_rows: list[dict[str, object]] = []
            self.answer_rows: list[dict[str, object]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            self.query_rows.append(row)
            return Probability()

        def process_row(self, row: dict[str, object]) -> object:
            self.answer_rows.append(row)
            return object()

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

    process = Process()
    set_reviewer_backend(SrsBenchmarkRwkvReviewerBackend(process=process))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert (
        rwkv_scheduler.warm_up_rwkv_state(
            reviewer.mw,
            force_rebuild=True,
            require_retrievability_cache=True,
        )
        is True
    )

    assert [row["rating"] for row in process.query_rows] == [1, 1]
    assert [row["rating"] for row in process.answer_rows] == [2, 3]
    assert process.query_rows[0]["elapsed_seconds"] > 0
    assert process.answer_rows[0]["elapsed_days"] == -1
    assert process.answer_rows[0]["elapsed_seconds"] == -1
    assert _rwkv_sse_harness_review_retrievability(
        reviewer.mw.col,
        [first_review, second_review],
    ) == {
        "column": "search_stats_rwkv_review_retrievability",
        "data": [
            (first_review, pytest.approx(0.72)),
            (second_review, pytest.approx(0.72)),
        ],
    }


def test_rwkv_state_cache_force_rebuild_replays_full_history(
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

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    assert runtime.reviewed == [(1, 2), (1, 3)]

    runtime.reviewed.clear()
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    assert runtime.reviewed == []

    assert (
        rwkv_scheduler.warm_up_rwkv_state(
            reviewer.mw,
            force_rebuild=True,
        )
        is True
    )

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert runtime.restored_cache_states[-1] == b"runtime-cache"
    assert reviewer.mw.col.rwkv_retrievability_rows == []
