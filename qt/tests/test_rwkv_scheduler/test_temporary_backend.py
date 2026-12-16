# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from anki import collection_pb2
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata, models, review_queue, settings, state_cache, warmup
from aqt.rwkv_scheduler import (
    RwkvStatefulReviewerBackend,
    rwkv_card_info_rows,
    set_reviewer_backend,
)

from .reviewers import (
    _attach_progress_taskman,
    _rwkv_cache_reviewer,
    _rwkv_card,
    _rwkv_resident_identity,
)
from .runtimes import _CacheRuntime


def _held_state_recovery_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    backend = SimpleNamespace()
    set_reviewer_backend(cast(Any, backend))
    harness = SimpleNamespace(
        backend=backend, timers=[], builds=[], refreshes=[], mw=None, key=None
    )
    harness.mw = SimpleNamespace(
        state="overview",
        col=SimpleNamespace(db=object()),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: harness.timers.append(callback)
        ),
        onRefreshTimer=lambda: harness.refreshes.append(True),
    )
    harness.reviewer = SimpleNamespace(mw=harness.mw)
    harness.key = rwkv_scheduler._reviewer_backend_warmup_key(harness.reviewer)
    rwkv_scheduler._reviewer_backend_warmup_states[harness.key] = (
        _rwkv_resident_identity()
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        models, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(
        state_cache,
        "build_rwkv_state_cache_with_progress",
        lambda _mw, **kwargs: harness.builds.append(kwargs["recovery_reason"]),
    )
    return harness


def _held_state_operation(
    harness: SimpleNamespace, *, restore_fails: bool = False
) -> Any:
    def restore(_snapshot: object) -> None:
        if restore_fails:
            raise RuntimeError("restore failed")

    return rwkv_scheduler._temporary_reviewer_backend_operation(
        harness.reviewer,
        cast(Any, harness.backend),
        cache_snapshot=lambda: "snapshot",
        restore_cache_snapshot=restore,
    )


@pytest.mark.parametrize("outcome", ["restored", "invalidated", "restore failed"])
def test_rwkv_state_recovery_is_deferred_while_temporary_operation_holds_state(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    harness = _held_state_recovery_harness(monkeypatch)
    mw = harness.mw

    def run_operation() -> None:
        with _held_state_operation(
            harness, restore_fails=outcome == "restore failed"
        ) as operation:
            assert operation is not None
            assert not rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
                mw, reason="overview"
            )
            assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
                mw, reason="deck or preset change", allow_during_review=True
            )
            assert harness.timers == []
            assert mw._rwkv_state_cache_recovery_deferred == (
                "deck or preset change",
                True,
            )
            if outcome == "invalidated":
                rwkv_scheduler._reviewer_backend_warmup_generations[harness.key] = 1

    if outcome == "restore failed":
        with pytest.raises(RuntimeError, match="restore failed"):
            run_operation()
    else:
        run_operation()

    assert rwkv_scheduler._reviewer_backend_temporary_operation_keys == set()
    assert mw._rwkv_state_cache_recovery_deferred is None
    assert len(harness.timers) == 1
    harness.timers.pop()()

    if outcome == "restored":
        assert harness.builds == []
        assert harness.refreshes == [True]
    else:
        assert harness.builds == ["deck or preset change"]


def test_scheduled_rwkv_state_recovery_is_deferred_when_operation_starts_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _held_state_recovery_harness(monkeypatch)
    rwkv_scheduler._reviewer_backend_warmup_states.pop(harness.key)
    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        harness.mw, reason="overview"
    )
    scheduled_start = harness.timers.pop()

    with _held_state_operation(harness) as operation:
        assert operation is not None
        scheduled_start()
        assert harness.builds == []
        assert harness.mw._rwkv_state_cache_recovery_deferred == ("overview", False)

    # Nothing was resident before the operation, so the re-run must recover.
    harness.timers.pop()()
    assert harness.builds == ["overview"]


def test_rwkv_state_cache_recovery_does_not_run_in_another_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timers: list[Callable[[], None]] = []
    mw = SimpleNamespace(
        state="overview",
        col=object(),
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
        models, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(state_cache, "_rwkv_resident_state_ready", lambda _mw: False)
    monkeypatch.setattr(
        state_cache,
        "build_rwkv_state_cache_with_progress",
        lambda *_args, **_kwargs: pytest.fail("recovered a different collection"),
    )

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(mw, reason="preset change")
    mw.col = object()
    timers.pop()()

    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)


def test_preset_switch_recovers_rwkv_card_info_during_review_without_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    overrides: dict[str, object] = {"rwkvReviewEnabled": False}
    rows = [
        ((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 0, 3, 2500),
        ((41 * 86_400 + 3700) * 1000, 1, 10, 100, 3, 2345, 1, 5, 2400),
    ]
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path, rows=rows, deck_config_overrides=overrides
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    overrides.update(id=2000, rwkvReviewEnabled=True)
    reviewer.mw.col.fsrs_preset_for_card = lambda _card_id: SimpleNamespace(id="2000")
    reviewer.mw.state = "review"
    refreshed: list[bool] = []
    reviewer.op_executed = lambda changes, _handler, *, focused: refreshed.append(
        changes.study_queues and focused
    )
    reviewer.mw.reviewer = reviewer
    _attach_progress_taskman(reviewer.mw)
    rwkv_scheduler.study_queues_did_change(
        reviewer.mw, None, collection_pb2.OpChanges(deck_config=True, study_queues=True)
    )
    assert (
        dict(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
            )
        )["RWKV computed R"]
        == "Unavailable"
    )

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        reviewer.mw, reason="preset change", allow_during_review=True
    )

    assert (
        dict(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
            )
        )["Retrievability source"]
        == "RWKV"
    )
    assert refreshed == [True]
    assert runtime.answered_inputs[-1].identity.preset_id == 2000


def test_rwkv_state_cache_recovery_uses_explicit_progress_label(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="aqt.rwkv_scheduler")
    monkeypatch.setattr(
        warmup,
        "warm_up_rwkv_state",
        lambda _mw, **_kwargs: True,
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    mw = SimpleNamespace(col=object())
    taskman, _progress_updates = _attach_progress_taskman(mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        mw,
        recovery_reason="reviewer exit",
    )

    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["label"] == "Recovering RWKV state..."
    assert "recovery_reason=reviewer exit ready=True" in caplog.text
    assert "elapsed_ms=" in caplog.text


def test_recovery_exception_logs_the_trigger_and_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("replay interrupted")

    monkeypatch.setattr(warmup, "warm_up_rwkv_state", fail)
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    mw = SimpleNamespace(col=object())
    _attach_progress_taskman(mw)
    ready = []
    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        mw, recovery_reason="overview", on_done=ready.append
    )
    assert ready == [False]
    assert "recovery_reason=overview ready=False" in caplog.text
    assert "replay interrupted" in caplog.text


def test_failed_rwkv_state_recovery_is_not_immediately_requeued(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        warmup,
        "warm_up_rwkv_state",
        lambda _mw, **_kwargs: False,
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    mw = SimpleNamespace(col=object())
    _attach_progress_taskman(mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        mw,
        recovery_reason="reviewer exit",
    )
    assert "recovery_reason=reviewer exit ready=False" in caplog.text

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

    assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="overview",
    )


@pytest.mark.parametrize(
    "reason", ["deck or preset change", "overview", "reviewer exit"]
)
@pytest.mark.parametrize("declined_after_scheduling", [False, True])
def test_rwkv_state_recovery_is_suppressed_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reason: str,
    declined_after_scheduling: bool,
) -> None:
    timers: list[Callable[[], None]] = []
    during_review = reason == "deck or preset change"
    mw = SimpleNamespace(state="review" if during_review else "overview", col=object())
    _attach_progress_taskman(mw)
    mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
    monkeypatch.setattr(
        settings,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        models, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(state_cache, "_rwkv_resident_state_ready", lambda _mw: False)
    build = MagicMock()
    monkeypatch.setattr(state_cache, "build_rwkv_state_cache_with_progress", build)
    if not declined_after_scheduling:
        rwkv_scheduler.mark_rwkv_state_declined(mw, source="startup prompt")

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        scheduled = rwkv_scheduler.request_rwkv_state_cache_recovery(
            mw, reason=reason, allow_during_review=during_review
        )
        assert scheduled is declined_after_scheduling
        if declined_after_scheduling:
            assert len(timers) == 1
            rwkv_scheduler.mark_rwkv_state_declined(mw, source="startup prompt")
            timers.pop()()

    assert timers == []
    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)
    build.assert_not_called()
    assert (
        f"RWKV state recovery request suppressed after decline: reason={reason}"
        in caplog.messages
    )


def test_empty_queue_recovery_is_suppressed_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")
    monkeypatch.setattr(review_queue, "reviewer_queue_order_enabled", lambda _: True)
    build = MagicMock()
    on_done = MagicMock()
    monkeypatch.setattr(state_cache, "build_rwkv_state_cache_with_progress", build)

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        assert not rwkv_scheduler.recover_reviewer_queue_state(reviewer, on_done)

    build.assert_not_called()
    on_done.assert_not_called()
    assert (
        "RWKV empty review queue recovery suppressed after decline" in caplog.messages
    )


@pytest.mark.parametrize("resident_ready", [False, True])
def test_post_sync_refresh_skips_cold_state_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    resident_ready: bool,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")
    monkeypatch.setattr(
        state_cache, "_rwkv_resident_state_ready", lambda _mw: resident_ready
    )
    invalidate = MagicMock()
    warm_up = MagicMock(return_value=False)
    on_done = MagicMock()
    monkeypatch.setattr(warmup, "_invalidate_reviewer_backend_state", invalidate)
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", warm_up)

    rwkv_scheduler.refresh_rwkv_state_after_sync(reviewer.mw, on_done)

    on_done.assert_called_once_with()
    assert invalidate.call_count == int(resident_ready)
    assert warm_up.call_count == int(resident_ready)
    assert rwkv_scheduler.rwkv_state_declined(reviewer.mw)


def test_review_scores_use_cache_only_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")
    warm_up = MagicMock()
    prepare = MagicMock(return_value=False)
    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", warm_up)
    monkeypatch.setattr(warmup, "_prepare_reviewer_backend_for_review", prepare)

    rwkv_scheduler._prepare_rwkv_review_scores_for_deck(
        reviewer=reviewer,
        deck_id=100,
        deck_config={},
        reason="overview",
        allow_historical_rebuild=True,
    )

    prepare.assert_called_once_with(reviewer)
    warm_up.assert_not_called()


@pytest.mark.parametrize("recovery_reason", [None, "overview"])
@pytest.mark.parametrize("loading", [False, True])
def test_state_cache_build_clears_declined_only_for_explicit_build(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recovery_reason: str | None,
    loading: bool,
) -> None:
    mw = SimpleNamespace(
        col=object(), _rwkv_state_declined=True, _rwkv_state_cache_loading=loading
    )
    _attach_progress_taskman(mw)
    warm_up = MagicMock(return_value=False)
    monkeypatch.setattr(warmup, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)

    with caplog.at_level("INFO", logger="aqt.rwkv_scheduler"):
        rwkv_scheduler.build_rwkv_state_cache_with_progress(
            mw, recovery_reason=recovery_reason
        )

    assert rwkv_scheduler.rwkv_state_declined(mw) is (recovery_reason is not None)
    assert caplog.messages.count(
        "RWKV state decline cleared: explicit build requested"
    ) == (1 if recovery_reason is None else 0)
    assert warm_up.call_count == (0 if loading else 1)
