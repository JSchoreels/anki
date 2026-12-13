# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    calibration,
    deck_counts,
    review_history,
    settings,
    state_cache,
    warmup,
)
from aqt.rwkv_scheduler import RwkvStatefulReviewerBackend, set_reviewer_backend

from .reviewers import (
    _attach_progress_taskman,
    _rwkv_cache_reviewer,
    _rwkv_resident_identity,
)
from .runtimes import _CacheRuntime


def test_backend_invalidation_preserves_declined(tmp_path: Path) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    reviewer.mw._rwkv_state_cache_recovery_failed = True
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")

    rwkv_scheduler._invalidate_reviewer_backend_state(reviewer, reason="deck change")

    assert rwkv_scheduler.rwkv_state_declined(reviewer.mw)
    assert reviewer.mw._rwkv_state_cache_recovery_failed is False


def test_state_cache_restore_still_runs_when_declined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mw = SimpleNamespace(_rwkv_state_declined=True)
    _attach_progress_taskman(mw)
    load = MagicMock(return_value=False)
    monkeypatch.setattr(state_cache, "load_rwkv_state_cache", load)

    rwkv_scheduler.load_rwkv_state_cache_with_progress(mw)

    load.assert_called_once()
    assert rwkv_scheduler.rwkv_state_declined(mw)


def test_rwkv_state_cache_build_coalesces_existing_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        warmup,
        "warm_up_rwkv_state",
        lambda _mw, **_kwargs: pytest.fail("duplicate build started"),
    )
    mw = SimpleNamespace(_rwkv_state_cache_loading=True)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(mw)

    assert rwkv_scheduler.rwkv_state_cache_loading(mw)


def test_rwkv_state_cache_build_skips_review_retrievability_cache_by_default(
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
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw)

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert reviewer.mw.col.rwkv_retrievability_rows == []


@pytest.mark.parametrize("state_ready", [True, False])
def test_manual_cache_build_preserves_historical_predictions(
    monkeypatch, tmp_path, state_ready
) -> None:
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    epoch_path = cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE
    epoch_path.write_text("existing calibration")
    prediction_backend = SimpleNamespace(
        clear_review_retrievability_cache=MagicMock(),
        rebuild_fsrs_review_retrievability_cache=MagicMock(),
    )
    reviewer.mw.col._backend = prediction_backend
    warm_up = MagicMock(return_value=state_ready)
    recompute = MagicMock()
    monkeypatch.setattr(warmup, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr(calibration, "recompute_rwkv_calibration_data", recompute)
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        deck_counts,
        "prewarm_reviewer_queue_score_cache",
        lambda *args, **kwargs: None,
    )

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw, force_rebuild=True)

    assert warm_up.call_args.kwargs["force_rebuild"] is True
    assert warm_up.call_args.kwargs["record_retrievability_cache"] is False
    prediction_backend.clear_review_retrievability_cache.assert_not_called()
    prediction_backend.rebuild_fsrs_review_retrievability_cache.assert_not_called()
    recompute.assert_not_called()
    assert epoch_path.read_text() == "existing calibration"
    assert not rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw)
    assert reviewer.mw._rwkv_state_cache_recovery_failed is not state_ready


def test_startup_loads_usable_rwkv_state_cache_with_progress(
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
    prewarm_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        deck_counts,
        "prewarm_reviewer_queue_score_cache",
        lambda _reviewer, **kwargs: prewarm_calls.append(kwargs),
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
    taskman, progress_updates = _attach_progress_taskman(reviewer.mw)
    history_builds = 0
    build_history = rwkv_scheduler._historical_rwkv_review_inputs

    def counted_history_build(*args: object, **kwargs: object) -> object:
        nonlocal history_builds
        history_builds += 1
        return build_history(*args, **kwargs)

    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        counted_history_build,
    )

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(reviewer.mw)

    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["label"] == "Loading RWKV state cache..."
    assert taskman.with_progress_kwargs["immediate"] is True
    assert taskman.with_progress_kwargs["uses_collection"] is True
    assert taskman.with_progress_kwargs["title"] == "RWKV State Cache"
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    assert restored_runtime.reviewed == []
    assert prewarm_calls == [
        {
            "reason": "startup cache load",
            "include_parent_scope": False,
        }
    ]
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False
    assert history_builds == 1
    assert any(
        update["label"] == "Loading new RWKV reviews..." for update in progress_updates
    )


def test_deck_browser_counts_wait_for_startup_cache_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[tuple[int, object | None]] = []
    completed: list[bool] = []
    refreshes: list[str] = []
    timers: list[Callable[[], None]] = []
    prewarm_calls: list[int] = []

    class Taskman:
        progress_task: Callable[[], bool] | None = None
        progress_done: Callable[[Future[bool]], None] | None = None

        def run_on_main(self, callback: Callable[[], None]) -> None:
            callback()

        def with_progress(
            self,
            task: Callable[[], bool],
            on_done: Callable[[Future[bool]], None],
            **_kwargs: object,
        ) -> None:
            self.progress_task = task
            self.progress_done = on_done

        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as exc:
                future.set_exception(exc)
            on_done(future)

    taskman = Taskman()
    mw = SimpleNamespace(
        taskman=taskman,
        state="deckBrowser",
        progress=SimpleNamespace(
            single_shot=lambda delay, callback: timers.append(callback)
        ),
        onRefreshTimer=lambda: refreshes.append("refresh"),
    )
    monkeypatch.setattr(
        state_cache,
        "load_rwkv_state_cache",
        lambda _mw, *, progress=None: True,
    )
    monkeypatch.setattr(
        deck_counts,
        "_rwkv_score_prewarm_work_for_deck",
        lambda _reviewer, *, deck_id, **kwargs: prewarm_calls.append(deck_id),
    )

    rwkv_scheduler.load_rwkv_state_cache_with_progress(mw)

    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is True
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10],
        should_continue=lambda: True,
        on_update=lambda deck_id, tree: updates.append((deck_id, tree)),
        on_done=completed.append,
    )
    assert updates == []
    assert completed == []
    assert len(timers) == 1
    assert prewarm_calls == []

    assert taskman.progress_task is not None
    assert taskman.progress_done is not None
    future: Future[bool] = Future()
    future.set_result(taskman.progress_task())
    taskman.progress_done(future)

    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False
    assert refreshes == ["refresh"]
    timers.pop()()
    assert prewarm_calls == [10]
    assert completed == [True]


def test_startup_load_skips_full_cache_preflight(monkeypatch) -> None:
    config_reads = 0
    load_calls: list[tuple[object, bool]] = []

    class Decks:
        def all_config(self) -> list[dict[str, object]]:
            nonlocal config_reads
            config_reads += 1
            return [
                {
                    "rwkvReviewEnabled": True,
                    "rwkvReviewDynamicPresetReplay": True,
                }
            ]

    monkeypatch.setattr(
        state_cache,
        "rwkv_state_cache_usable",
        lambda *_args, **_kwargs: pytest.fail(
            "startup load must not run a separate full validation"
        ),
    )

    def load(
        mw: object,
        *,
        prompt_if_unavailable: bool = False,
    ) -> None:
        load_calls.append((mw, prompt_if_unavailable))

    monkeypatch.setattr(
        state_cache,
        "load_rwkv_state_cache_with_progress",
        load,
    )
    mw = SimpleNamespace(col=SimpleNamespace(decks=Decks()))

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(mw)

    assert config_reads == 1
    assert load_calls == [(mw, True)]


def test_startup_cache_load_can_wait_until_after_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    mw = SimpleNamespace()

    monkeypatch.setattr(
        backend_access,
        "_invalidate_reviewer_backend_runtime_state_for_profile_open",
        lambda: events.append("invalidate"),
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_collection_config_state",
        lambda _reviewer: rwkv_scheduler._RwkvCollectionConfigState(True, False),
    )
    monkeypatch.setattr(
        state_cache,
        "load_rwkv_state_cache_with_progress",
        lambda _mw, *, prompt_if_unavailable=False: events.append(
            f"load:{prompt_if_unavailable}"
        ),
    )

    rwkv_scheduler.begin_rwkv_state_cache_startup(mw)
    assert events == ["invalidate"]
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is True

    events.append("sync")
    rwkv_scheduler.finish_rwkv_state_cache_startup(mw)

    assert events == ["invalidate", "sync", "load:True"]


def test_disabled_rwkv_clears_deferred_startup_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    completions: list[bool] = []
    mw = SimpleNamespace(_rwkv_state_cache_completion_callbacks=[completions.append])
    monkeypatch.setattr(
        settings,
        "_rwkv_collection_config_state",
        lambda _reviewer: rwkv_scheduler._RwkvCollectionConfigState(False, False),
    )

    rwkv_scheduler.begin_rwkv_state_cache_startup(mw)
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is True

    rwkv_scheduler.finish_rwkv_state_cache_startup(mw)
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False
    assert completions == [False]


def test_startup_load_launch_failure_prompts_for_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[object] = []

    class Taskman:
        def run_on_main(self, callback: Callable[[], None]) -> None:
            callback()

        def with_progress(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated launch failure")

    mw = SimpleNamespace(taskman=Taskman())
    monkeypatch.setattr(
        state_cache,
        "_show_rwkv_state_cache_prompt",
        prompts.append,
    )

    rwkv_scheduler.load_rwkv_state_cache_with_progress(
        mw,
        prompt_if_unavailable=True,
    )

    assert prompts == [mw]
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False


def test_startup_cache_miss_prompts_before_refreshing_active_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    mw = SimpleNamespace(
        state="overview",
        onRefreshTimer=lambda: events.append("refresh"),
    )
    _attach_progress_taskman(mw)
    monkeypatch.setattr(
        state_cache,
        "load_rwkv_state_cache",
        lambda _mw, *, progress=None: False,
    )
    monkeypatch.setattr(
        state_cache,
        "_show_rwkv_state_cache_prompt",
        lambda _mw: events.append("prompt"),
    )

    rwkv_scheduler.load_rwkv_state_cache_with_progress(
        mw,
        prompt_if_unavailable=True,
    )

    assert events == ["prompt"]
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False


def test_stale_startup_prompt_choice_does_not_rebuild_ready_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    prompt_callbacks: list[Callable[[int], None]] = []
    build_calls: list[dict[str, object]] = []

    def ask_user_dialog(_text: str, **kwargs: object) -> None:
        callback = kwargs["callback"]
        assert callable(callback)
        prompt_callbacks.append(callback)

    monkeypatch.setattr("aqt.utils.ask_user_dialog", ask_user_dialog)
    monkeypatch.setattr(
        state_cache,
        "build_rwkv_state_cache_with_progress",
        lambda _mw, **kwargs: build_calls.append(kwargs),
    )

    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler._show_rwkv_state_cache_prompt(reviewer.mw)

    assert len(prompt_callbacks) == 1
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()

    prompt_callbacks[0](1)

    assert build_calls == []


@pytest.mark.parametrize(
    "choice,resident_ready", [(0, False), (1, False), (2, False), (2, True)]
)
def test_startup_prompt_records_declined_only_for_cold_cancel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    choice: int,
    resident_ready: bool,
) -> None:
    prompt = MagicMock()
    build = MagicMock()
    monkeypatch.setattr("aqt.utils.ask_user_dialog", prompt)
    monkeypatch.setattr(state_cache, "build_rwkv_state_cache_with_progress", build)
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    assert not rwkv_scheduler.rwkv_state_declined(reviewer.mw)
    assert not rwkv_scheduler.rwkv_state_declined(None)
    rwkv_scheduler._show_rwkv_state_cache_prompt(reviewer.mw)
    callback = prompt.call_args.kwargs["callback"]
    if resident_ready:
        key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
        assert key is not None
        rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()

    with caplog.at_level("INFO", logger="aqt.rwkv_scheduler"):
        callback(choice)
        if choice == 2:
            callback(choice)

    declined = choice == 2 and not resident_ready
    assert rwkv_scheduler.rwkv_state_declined(reviewer.mw) is declined
    assert caplog.messages == (
        ["RWKV state declined for this session: source=startup prompt"]
        if declined
        else []
    )
    if choice in (0, 1):
        build.assert_called_once_with(
            reviewer.mw, record_retrievability_cache=choice == 1
        )
    else:
        build.assert_not_called()


def test_startup_resets_declined_silently(caplog: pytest.LogCaptureFixture) -> None:
    mw = SimpleNamespace(_rwkv_state_declined=True)

    with caplog.at_level("INFO", logger="aqt.rwkv_scheduler"):
        rwkv_scheduler.begin_rwkv_state_cache_startup(mw)

    assert not rwkv_scheduler.rwkv_state_declined(mw)
    assert "RWKV state decline cleared: explicit build requested" not in caplog.messages


def test_startup_prompt_can_build_rwkv_state_cache_only(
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
    prompt_calls: list[dict[str, object]] = []

    def ask_user_dialog(text: str, **kwargs: object) -> None:
        assert "state cache" in text
        prompt_calls.append(kwargs)
        callback = kwargs["callback"]
        assert callable(callback)
        callback(0)

    monkeypatch.setattr("aqt.utils.ask_user_dialog", ask_user_dialog)

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    taskman, _progress_updates = _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(reviewer.mw)

    assert len(prompt_calls) == 1
    assert prompt_calls[0]["default_button"] == 1
    assert prompt_calls[0]["title"] == "RWKV State Cache"
    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert reviewer.mw.col.rwkv_retrievability_rows == []
    assert taskman.with_progress_kwargs is not None


def test_startup_prompt_can_build_rwkv_state_cache_with_calibration_data(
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

    def ask_user_dialog(text: str, **kwargs: object) -> None:
        assert "state cache" in text
        callback = kwargs["callback"]
        assert callable(callback)
        callback(1)

    monkeypatch.setattr("aqt.utils.ask_user_dialog", ask_user_dialog)

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(reviewer.mw)

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (first_review, pytest.approx(0.45), "rwkv_state_cache_build"),
        (second_review, pytest.approx(0.45), "rwkv_state_cache_build"),
    ]
