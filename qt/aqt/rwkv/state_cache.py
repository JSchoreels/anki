# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Manage startup, loading, recovery and rebuilding of the state cache."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

from anki import collection_pb2
from aqt.qt import QMessageBox, QTimer, QWidget
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    cache_read,
    common,
    constants,
    deck_counts,
    models,
    queue_publish,
    queue_scores,
    review_queue,
    runtime_state,
    settings,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import _RwkvStateCacheBuildResult
from aqt.rwkv_model import RwkvRuntimeModels
from aqt.rwkv_types import RwkvStateCacheProgressCallback


@contextmanager
def review_queue_scores_for_session_preview(
    mw: object,
    deck_id: int,
    *,
    instant_order: bool,
    new_gather_priority: int | None = None,
) -> Iterator[bool]:
    """Install RWKV review scores for ``deck_id`` while a Session Preview runs.

    The Rust queue builder reads one in-memory score slot, normally filled by
    the reviewer or overview. Wait for resident state before scoring the deck
    and hold prediction access until the preview has consumed the scores.
    """

    if not instant_order:
        yield True
        return

    reviewer = SimpleNamespace(mw=mw)
    collection = common._collection(reviewer)
    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if not isinstance(deck_config, dict) or collection is None:
        raise RuntimeError("RWKV preview deck is unavailable")

    if new_gather_priority is not None:
        deck_config = {**deck_config, "newCardGatherPriority": new_gather_priority}

    if not _rwkv_resident_state_ready(mw):
        if warmup.rwkv_state_declined(mw) or getattr(
            mw, "_rwkv_state_cache_recovery_failed", False
        ):
            raise RuntimeError("RWKV state is unavailable")

        def notify(ready: bool) -> None:
            if common._collection(reviewer) is collection:
                setattr(mw, "_rwkv_preview_waiting_for_collection", None)
                getattr(mw, "rwkv_preview_state_finished").emit()

        def prepare() -> None:
            if common._collection(reviewer) is not collection:
                return
            if _rwkv_resident_state_ready(mw) or warmup.rwkv_state_declined(mw):
                notify(True)
            elif (
                getattr(mw, "_rwkv_preview_waiting_for_collection", None)
                is not collection
            ):
                setattr(mw, "_rwkv_preview_waiting_for_collection", collection)
                build_rwkv_state_cache_with_progress(
                    mw, recovery_reason="session preview", on_done=notify
                )

        # Return the HTTP worker immediately. Open previews subscribe on mount,
        # so completing a shared build can wake every dialog without polling.
        getattr(mw, "taskman").run_on_main(prepare)
        yield False
        return

    with backend_access._try_reviewer_backend_prediction_access(
        wait_for_access=True
    ) as backend:
        if backend is None or common._collection(reviewer) is not collection:
            raise RuntimeError("RWKV preview state is unavailable")
        try:
            work = review_queue._prepare_rwkv_queue_order_work_for_deck(
                reviewer,
                deck_id,
                deck_config,
                reason="session preview",
                exact_order=True,
                wait_for_backend=True,
            )
            if work is None:
                raise RuntimeError("RWKV preview inputs are unavailable")
            result = review_queue.score_reviewer_queue_order_async_work(
                work, wait_for_backend=True
            )
            if not review_queue.install_reviewer_queue_order_async_result(
                reviewer, result, wait_for_backend=True
            ):
                raise RuntimeError("RWKV preview scores are no longer current")
            yield True
        finally:
            current_deck_id = common._current_deck_id(reviewer)
            if (
                common._collection(reviewer) is collection
                and current_deck_id is not None
                and current_deck_id != deck_id
            ):
                try:
                    scores = queue_scores._rwkv_review_queue_score_map_for_deck(
                        reviewer, current_deck_id
                    )
                    if scores is not None:
                        queue_publish._set_rwkv_review_queue_scores(
                            reviewer,
                            current_deck_id,
                            sorted(scores.items()),
                            target_retentions_by_card_id=(
                                queue_scores._rwkv_review_queue_target_map_for_deck(
                                    reviewer, current_deck_id
                                )
                            ),
                            fresh_for_backend_state=False,
                        )
                except Exception:
                    logger.exception("RWKV session preview score restore failed")


def load_rwkv_state_cache(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Restore a usable RWKV state cache without starting a full rebuild."""

    models.configure_reviewer_backend_from_environment()
    if runtime_state._reviewer_backend is None:
        return False

    return warmup._prepare_reviewer_backend_from_cache(
        SimpleNamespace(mw=mw),
        progress=progress,
    )


def rwkv_state_cache_usable(
    mw: object,
    *,
    dynamic_preset_replay_enabled: bool | None = None,
) -> bool:
    """Return true when the current collection has a usable local RWKV cache."""

    context = SimpleNamespace(mw=mw)
    metadata = cache_metadata._read_rwkv_state_cache_metadata(context)
    if metadata is None:
        return False

    if metadata.get("version") == constants._RWKV_STATE_CACHE_VERSION:
        with runtime_state.lifecycle.lock:
            backend = runtime_state._reviewer_backend
        return (
            cache_read._read_rwkv_state_cache_binary(
                context,
                backend=backend,
                dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
            )
            is not None
        )
    return cache_metadata._rwkv_state_cache_metadata_usable(
        context,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
    )


def prepare_rwkv_state_cache_on_startup(mw: object) -> None:
    """Restore or prompt for RWKV state cache preparation after profile open."""

    begin_rwkv_state_cache_startup(mw)
    finish_rwkv_state_cache_startup(mw)


def rwkv_profile_models_did_change(
    mw: object, *, previous_profile: Mapping[str, object]
) -> None:
    """Offer to rebuild when saved profile settings select different models."""
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    target = models._rwkv_runtime_models_for_profile(mw)
    config_state = settings._rwkv_collection_config_state(SimpleNamespace(mw=mw))
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
        if backend is not None and not isinstance(backend, EmbeddedRwkvReviewerBackend):
            return
        if backend is None:
            active = models._rwkv_runtime_models_for_profile(
                mw, profile=previous_profile
            )
        else:
            active = RwkvRuntimeModels(backend.model_name, backend.instant_model_name)
        if active == target:
            return
        if not config_state.review_enabled:
            if backend is not None:
                backend_access.set_reviewer_backend(None)
            return

        pending = object()
        backend_access._set_rwkv_status_value(mw, "_rwkv_model_change_pending", pending)
        backend_access.set_reviewer_backend(None)

    collection = common._collection(SimpleNamespace(mw=mw))
    decision_made = False

    def is_current() -> bool:
        return (
            getattr(mw, "_rwkv_model_change_pending", None) is pending
            and common._collection(SimpleNamespace(mw=mw)) is collection
        )

    def on_choice(choice: int, *, resume: bool = False) -> None:
        nonlocal decision_made
        if not is_current():
            return
        if not resume:
            if decision_made:
                return
            decision_made = True
        if choice not in (0, 1):
            backend_access._set_rwkv_status_value(
                mw, "_rwkv_model_change_pending", None
            )
            mark_rwkv_state_declined(mw, source="model change prompt")
            if not getattr(mw, "_rwkv_state_cache_loading", False):
                _finish_rwkv_state_cache_operation(
                    mw, ready=False, prewarm_reason="model change declined"
                )
            return
        if getattr(mw, "_rwkv_state_cache_loading", False):
            callbacks: list[Callable[[bool], None]] = getattr(
                mw, "_rwkv_state_cache_completion_callbacks", []
            )
            callbacks.append(lambda _ready: on_choice(choice, resume=True))
            setattr(mw, "_rwkv_state_cache_completion_callbacks", callbacks)
            return

        backend_access._set_rwkv_status_value(mw, "_rwkv_model_change_pending", None)

        def refresh_review(ready: bool) -> None:
            if (
                ready
                and getattr(mw, "state", None) == "review"
                and common._collection(SimpleNamespace(mw=mw)) is collection
            ):
                getattr(mw, "reviewer").op_executed(
                    collection_pb2.OpChanges(study_queues=True), None, focused=True
                )

        build_rwkv_state_cache_with_progress(
            mw,
            force_rebuild=True,
            record_retrievability_cache=choice == 1,
            on_done=refresh_review,
        )

    def prompt() -> None:
        if not is_current():
            if getattr(mw, "_rwkv_model_change_pending", None) is pending:
                backend_access._set_rwkv_status_value(
                    mw, "_rwkv_model_change_pending", None
                )
            return
        from aqt.utils import ask_user_dialog

        app = getattr(mw, "app", None)
        active_modal = getattr(app, "activeModalWidget", lambda: None)()
        parent = cast(QWidget, active_modal or mw)
        dialog = ask_user_dialog(
            "The RWKV model has changed. Build its state from review history now?\n\n"
            "If you cancel, RWKV state will be unavailable until "
            "you build it, for example with Build Cache in Deck Options.",
            callback=on_choice,
            buttons=[
                "Build State Only",
                "Build State + Calibration Data",
                QMessageBox.StandardButton.Cancel,
            ],
            default_button=0,
            parent=parent,
            title="RWKV State Cache",
        )
        dialog.setEscapeButton(QMessageBox.StandardButton.Cancel)
        # Button callbacks can run after finished; defer the close fallback so
        # it does not override a selected build option.
        dialog.finished.connect(
            lambda _result: QTimer.singleShot(0, lambda: on_choice(2))
        )

    # The save operation must finish closing or updating Deck Options first.
    QTimer.singleShot(0, prompt)


def begin_rwkv_state_cache_startup(mw: object) -> None:
    """Invalidate resident state before startup sync can change the collection."""

    backend_access._invalidate_reviewer_backend_runtime_state_for_profile_open()
    backend_access._set_rwkv_status_value(mw, "_rwkv_state_write_error", None)
    backend_access._set_rwkv_status_value(mw, "_rwkv_model_change_pending", None)
    from aqt.rwkv_precision import state_precision_for_profile
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    profile = getattr(getattr(mw, "pm", None), "profile", None)
    if isinstance(runtime_state._reviewer_backend, EmbeddedRwkvReviewerBackend) and (
        runtime_state._reviewer_backend.state_precision
        != state_precision_for_profile(profile)
        or (
            runtime_state._reviewer_backend.model_name,
            getattr(runtime_state._reviewer_backend, "instant_model_name", None),
        )
        != tuple(models._rwkv_runtime_models_for_profile(mw))
    ):
        backend_access.set_reviewer_backend(None)
    backend_access._set_rwkv_state_cache_recovery_failed(mw, False)
    backend_access._set_rwkv_status_value(mw, "_rwkv_state_declined", False)
    _set_rwkv_state_cache_loading(mw, True)


def finish_rwkv_state_cache_startup(mw: object) -> None:
    """Restore or prompt after any automatic startup sync has completed."""

    config_state = settings._rwkv_collection_config_state(SimpleNamespace(mw=mw))
    if not config_state.review_enabled:
        _set_rwkv_state_cache_loading(mw, False)
        _notify_rwkv_state_cache_completion(mw, False)
        return

    load_rwkv_state_cache_with_progress(
        mw,
        prompt_if_unavailable=True,
    )


def maybe_prompt_for_rwkv_state_cache(mw: object) -> None:
    """Prompt once per session to build the local RWKV state cache if needed."""

    if runtime_state._rwkv_startup_prompt_shown:
        return
    config_state = settings._rwkv_collection_config_state(SimpleNamespace(mw=mw))
    if not config_state.review_enabled:
        return
    if rwkv_state_cache_usable(
        mw,
        dynamic_preset_replay_enabled=config_state.dynamic_preset_replay_enabled,
    ):
        return

    _show_rwkv_state_cache_prompt(mw)


def _rwkv_resident_state_ready(mw: object) -> bool:
    reviewer = SimpleNamespace(mw=mw)
    return backend_access._reviewer_backend_warmup_key(
        reviewer
    ) is not None and backend_access._reviewer_backend_warmed_up(reviewer)


def filtered_deck_rwkv_state_cold(mw: object) -> bool:
    """Cheap GUI preflight; leave history validation and cache restore to the worker."""

    if not models.configure_reviewer_backend_from_environment():
        return False
    if _rwkv_resident_state_ready(mw) or warmup.rwkv_state_cache_loading(mw):
        return False
    reviewer = SimpleNamespace(mw=mw)
    metadata = cache_metadata._read_rwkv_state_cache_metadata(reviewer)
    return metadata is None or not cache_metadata._rwkv_state_cache_metadata_compatible(
        reviewer, metadata
    )


def _show_rwkv_state_cache_prompt(mw: object) -> None:
    if runtime_state._rwkv_startup_prompt_shown:
        return
    if not models.configure_reviewer_backend_from_environment():
        return
    if _rwkv_resident_state_ready(mw):
        return

    runtime_state._rwkv_startup_prompt_shown = True
    parent = cast(QWidget | None, mw)

    def prompt() -> None:
        if _rwkv_resident_state_ready(mw):
            return

        from aqt.utils import ask_user_dialog

        def on_choice(choice: int) -> None:
            if choice not in (0, 1):
                if not _rwkv_resident_state_ready(mw):
                    mark_rwkv_state_declined(mw, source="startup prompt")
                return
            if _rwkv_resident_state_ready(mw):
                return
            if choice == 0:
                build_rwkv_state_cache_with_progress(
                    mw,
                    record_retrievability_cache=False,
                )
            elif choice == 1:
                build_rwkv_state_cache_with_progress(
                    mw,
                    record_retrievability_cache=True,
                )

        ask_user_dialog(
            "RWKV review is enabled, but the local RWKV state cache is not ready.\n\n"
            "Build the state cache only to start reviewing sooner. Build with "
            "calibration data if you also want historical RWKV predictions prepared "
            "for calibration/stat features.",
            callback=on_choice,
            buttons=[
                "Build State Only",
                "Build State + Calibration Data",
                QMessageBox.StandardButton.Cancel,
            ],
            default_button=1,
            parent=parent,
            title="RWKV State Cache",
        )

    taskman = getattr(mw, "taskman", None)
    run_on_main = getattr(taskman, "run_on_main", None)
    if callable(run_on_main):
        run_on_main(prompt)
    else:
        prompt()


def _set_rwkv_state_cache_loading(mw: object, loading: bool) -> None:
    backend_access._set_rwkv_status_value(mw, "_rwkv_state_cache_loading", loading)


def _set_rwkv_state_cache_recovery_scheduled(mw: object, scheduled: bool) -> None:
    backend_access._set_rwkv_status_value(
        mw, "_rwkv_state_cache_recovery_scheduled", scheduled
    )


def mark_rwkv_state_declined(mw: object, *, source: str) -> None:
    was_declined = warmup.rwkv_state_declined(mw)
    backend_access._set_rwkv_status_value(mw, "_rwkv_state_declined", True)
    if not was_declined:
        logger.info("RWKV state declined for this session: source=%s", source)


def _clear_rwkv_state_declined(mw: object) -> None:
    was_declined = warmup.rwkv_state_declined(mw)
    backend_access._set_rwkv_status_value(mw, "_rwkv_state_declined", False)
    if was_declined:
        logger.info("RWKV state decline cleared: explicit build requested")


def request_rwkv_state_cache_recovery(
    mw: object,
    *,
    reason: str,
    allow_during_review: bool = False,
) -> bool:
    """Schedule one visible canonical recovery when resident RWKV state is cold."""

    return _request_rwkv_state_cache_recovery(
        mw,
        reason=reason,
        allow_during_review=allow_during_review,
        refresh_when_ready=False,
    )


def _request_rwkv_state_cache_recovery(
    mw: object,
    *,
    reason: str,
    allow_during_review: bool,
    refresh_when_ready: bool,
) -> bool:
    """refresh_when_ready schedules the ready-state view refresh, for a request
    deferred while a temporary operation held the state."""

    if getattr(mw, "_rwkv_model_change_pending", None) is not None:
        return False
    reviewer = SimpleNamespace(mw=mw)
    collection = common._collection(reviewer)
    if not settings._rwkv_collection_config_state(reviewer).review_enabled:
        return False
    if not models.configure_reviewer_backend_from_environment():
        return False
    if _rwkv_resident_state_ready(mw) and not refresh_when_ready:
        return False
    if getattr(mw, "_rwkv_state_cache_recovery_failed", False):
        logger.debug(
            "RWKV state recovery request suppressed after failure: reason=%s",
            reason,
        )
        return False
    if warmup.rwkv_state_declined(mw):
        logger.debug(
            "RWKV state recovery request suppressed after decline: reason=%s",
            reason,
        )
        return False
    if backend_access._defer_rwkv_state_recovery_while_held(
        mw, reason=reason, allow_during_review=allow_during_review
    ):
        return False
    if getattr(mw, "_rwkv_state_cache_loading", False) or getattr(
        mw,
        "_rwkv_state_cache_recovery_scheduled",
        False,
    ):
        logger.debug(
            "RWKV state recovery request coalesced: reason=%s",
            reason,
        )
        return False

    _set_rwkv_state_cache_recovery_scheduled(mw, True)
    logger.info("RWKV state recovery scheduled: reason=%s", reason)

    def refresh_review(ready: bool) -> None:
        if (
            ready
            and getattr(mw, "state", None) == "review"
            and common._collection(reviewer) is collection
        ):
            getattr(mw, "reviewer").op_executed(
                collection_pb2.OpChanges(study_queues=True),
                None,
                focused=True,
            )

    def start_recovery() -> None:
        _set_rwkv_state_cache_recovery_scheduled(mw, False)
        if getattr(mw, "_rwkv_model_change_pending", None) is not None:
            logger.info(
                "RWKV state recovery cancelled: reason=%s model_change_pending=True",
                reason,
            )
            return
        allowed_states: tuple[str, ...] = ("deckBrowser", "overview")
        if allow_during_review:
            allowed_states += ("review",)
        if (
            common._collection(reviewer) is not collection
            or getattr(mw, "state", None) not in allowed_states
        ):
            logger.info(
                "RWKV state recovery cancelled outside its collection or view: reason=%s state=%s",
                reason,
                getattr(mw, "state", None),
            )
            return
        if not settings._rwkv_collection_config_state(reviewer).review_enabled:
            logger.info("RWKV state recovery skipped: reason=%s disabled=True", reason)
            _refresh_active_rwkv_count_view(mw)
            return
        if _rwkv_resident_state_ready(mw):
            logger.info(
                "RWKV state recovery skipped: reason=%s already_ready=True", reason
            )
            _refresh_active_rwkv_count_view(mw)
            from aqt import gui_hooks

            gui_hooks.rwkv_state_did_prepare(cast(Any, mw))
            if allow_during_review:
                refresh_review(True)
            return

        if warmup.rwkv_state_declined(mw):
            logger.info(
                "RWKV state recovery request suppressed after decline: reason=%s",
                reason,
            )
            return
        if backend_access._defer_rwkv_state_recovery_while_held(
            mw, reason=reason, allow_during_review=allow_during_review
        ):
            return
        try:
            build_rwkv_state_cache_with_progress(
                mw,
                recovery_reason=reason,
                on_done=refresh_review if allow_during_review else None,
            )
        except Exception:
            backend_access._set_rwkv_state_cache_recovery_failed(mw, True)
            logger.exception("failed to start RWKV state recovery: reason=%s", reason)

    progress_manager = getattr(mw, "progress", None)
    single_shot = getattr(progress_manager, "single_shot", None)
    if callable(single_shot):
        single_shot(0, start_recovery)
    else:
        common._run_on_main(mw, start_recovery)
    return True


def _refresh_active_rwkv_count_view(mw: object) -> bool:
    if getattr(mw, "state", None) not in ("deckBrowser", "overview"):
        return False
    refresh = getattr(mw, "onRefreshTimer", None)
    if not callable(refresh):
        return False
    logger.debug("refreshing active count view after RWKV state cache operation")
    refresh()
    return True


def _notify_rwkv_state_cache_completion(mw: object, ready: bool) -> bool:
    callbacks: list[Callable[[bool], None]] = getattr(
        mw, "_rwkv_state_cache_completion_callbacks", []
    )
    setattr(mw, "_rwkv_state_cache_completion_callbacks", [])
    for callback in callbacks:
        try:
            callback(ready)
        except Exception:
            logger.exception("RWKV state cache completion callback failed")
    if ready:
        from aqt import gui_hooks

        gui_hooks.rwkv_state_did_prepare(cast(Any, mw))
    return bool(callbacks)


def _finish_rwkv_state_cache_operation(
    mw: object,
    *,
    ready: bool,
    prewarm_reason: str,
) -> None:
    _set_rwkv_state_cache_recovery_scheduled(mw, False)
    _set_rwkv_state_cache_loading(mw, False)
    refreshed_counts = _refresh_active_rwkv_count_view(mw)
    notified = _notify_rwkv_state_cache_completion(mw, ready)
    # A waiting reviewer prepares its required queue before fetching another card.
    if notified or refreshed_counts or not ready:
        return
    deck_counts.prewarm_reviewer_queue_score_cache(
        SimpleNamespace(mw=mw),
        reason=prewarm_reason,
        include_parent_scope=False,
    )


def load_rwkv_state_cache_with_progress(
    mw: object,
    *,
    prompt_if_unavailable: bool = False,
) -> None:
    """Restore the local RWKV state cache with a lightweight progress dialog."""

    background = (
        prompt_if_unavailable
        and settings._rwkv_collection_config_state(
            SimpleNamespace(mw=mw)
        ).instant_enabled
    )

    def finish(loaded: bool) -> None:
        if prompt_if_unavailable and not loaded:
            _set_rwkv_state_cache_loading(mw, False)
            if background or getattr(mw, "_rwkv_state_cache_completion_callbacks", []):
                build_rwkv_state_cache_with_progress(mw, recovery_reason="startup")
                return
            _show_rwkv_state_cache_prompt(mw)
            return
        _finish_rwkv_state_cache_operation(
            mw,
            ready=loaded,
            prewarm_reason="startup cache load",
        )

    _set_rwkv_state_cache_loading(mw, True)
    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        try:
            loaded = load_rwkv_state_cache(mw)
        except Exception:
            finish(False)
            if prompt_if_unavailable:
                logger.exception("RWKV state cache startup load failed")
                return
            raise
        finish(loaded)
        return

    def start_load() -> None:
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        def progress(
            label: str,
            value: int | None,
            maximum: int | None,
        ) -> None:
            def update() -> None:
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            common._run_on_main(mw, update)

        def load() -> bool:
            return load_rwkv_state_cache(mw, progress=progress)

        def done(future: Future[bool]) -> None:
            try:
                loaded = future.result()
            except Exception:
                finish(False)
                logger.exception("RWKV state cache startup load failed")
                return

            elapsed_ms = (time.monotonic() - start) * 1000
            logger.info(
                "RWKV state cache startup load finished: ready=%s elapsed_ms=%.1f",
                loaded,
                elapsed_ms,
            )
            finish(loaded)

        try:
            if background and callable(
                run := getattr(taskman, "run_in_background", None)
            ):
                run(lambda: load_rwkv_state_cache(mw), done)
                return
            with_progress(
                load,
                done,
                parent=parent,
                label="Loading RWKV state cache...",
                immediate=True,
                uses_collection=True,
                title="RWKV State Cache",
            )
        except Exception:
            finish(False)
            if prompt_if_unavailable:
                logger.exception("failed to start RWKV state cache load")
                return
            raise

    common._run_on_main(mw, start_load)


def revalidate_rwkv_state_after_legacy_reset(mw: object) -> None:
    """Coalesce legacy resets into one silent check of the retained state."""

    reviewer = SimpleNamespace(mw=mw)
    collection = common._collection(reviewer)
    key = backend_access._reviewer_backend_warmup_key(reviewer)

    def can_revalidate() -> bool:
        if (
            key is None
            or common._collection(reviewer) is not collection
            or backend_access._reviewer_backend_warmup_key(reviewer) != key
            or not settings._rwkv_collection_config_state(reviewer).review_enabled
            or warmup.rwkv_state_cache_loading(mw)
        ):
            return False
        return runtime_state.lifecycle.candidate(key) is not None

    if not can_revalidate() or getattr(
        mw, "_rwkv_legacy_reset_revalidation_scheduled", False
    ):
        return

    progress = getattr(mw, "progress", None)
    single_shot = getattr(progress, "single_shot", None)
    run_in_background = getattr(getattr(mw, "taskman", None), "run_in_background", None)
    if not callable(single_shot) or not callable(run_in_background):
        return
    setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", True)

    def revalidate() -> bool:
        return can_revalidate() and warmup._warm_up_reviewer_backend(
            reviewer, revalidate_only=True
        )

    def done(future: Future[bool]) -> None:
        setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", False)
        try:
            ready = future.result()
        except Exception:
            logger.exception("RWKV legacy reset revalidation failed")
            return
        logger.info("RWKV legacy reset revalidation finished: ready=%s", ready)
        if not ready:
            # Another reset during the check re-armed a newer candidate.
            revalidate_rwkv_state_after_legacy_reset(mw)
            return
        if (
            common._collection(reviewer) is not collection
            or backend_access._reviewer_backend_warmup_key(reviewer) != key
            or not _rwkv_resident_state_ready(mw)
        ):
            return
        _refresh_active_rwkv_count_view(mw)
        from aqt import gui_hooks

        gui_hooks.rwkv_state_did_prepare(cast(Any, mw))
        if getattr(mw, "state", None) == "review":
            getattr(mw, "reviewer").op_executed(
                collection_pb2.OpChanges(study_queues=True), None, focused=True
            )

    def start_revalidation() -> None:
        if not can_revalidate():
            setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", False)
            return
        try:
            run_in_background(revalidate, done, uses_collection=True)
        except Exception:
            setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", False)
            logger.debug(
                "failed to start RWKV legacy reset revalidation", exc_info=True
            )

    single_shot(500, start_revalidation, requires_collection=False)


def refresh_rwkv_state_after_sync(
    mw: object,
    on_done: Callable[[], None],
) -> None:
    """Reconcile resident RWKV state with the merged review history."""

    col = getattr(mw, "col", None)
    if col is not None:
        col._rwkv_sync_changes_pending = False
    reviewer = SimpleNamespace(mw=mw)
    if not settings._rwkv_collection_config_state(reviewer).review_enabled:
        on_done()
        return
    if not models.configure_reviewer_backend_from_environment():
        on_done()
        return

    key = backend_access._reviewer_backend_warmup_key(reviewer)
    if key is None:
        on_done()
        return

    if warmup.rwkv_state_declined(mw) and not _rwkv_resident_state_ready(mw):
        logger.debug("RWKV post-sync state refresh skipped after decline")
        on_done()
        return

    warmup._invalidate_reviewer_backend_state(
        reviewer,
        reason="post-sync refresh",
    )
    _set_rwkv_state_cache_loading(mw, True)

    start = time.monotonic()

    def progress(
        label: str,
        value: int | None,
        maximum: int | None,
    ) -> None:
        def update() -> None:
            progress_manager = getattr(mw, "progress", None)
            update_progress = getattr(progress_manager, "update", None)
            if callable(update_progress):
                update_progress(label=label, value=value, max=maximum)

        common._run_on_main(mw, update)

    def refresh() -> bool:
        return warmup._warm_up_reviewer_backend(
            reviewer,
            progress=progress,
            discard_resident_state=True,
        )

    completion_lock = threading.Lock()
    completed = False

    def done(future: Future[bool]) -> None:
        nonlocal completed
        with completion_lock:
            if completed:
                return
            completed = True
        try:
            ready = future.result()
        except Exception:
            logger.exception("RWKV post-sync state refresh failed")
            ready = False

        _set_rwkv_state_cache_loading(mw, False)

        logger.info(
            "RWKV post-sync state refresh finished: ready=%s elapsed_ms=%.1f",
            ready,
            (time.monotonic() - start) * 1000,
        )
        on_done()
        if col is None or getattr(mw, "col", None) is not col:
            logger.debug(
                "RWKV post-sync refresh skipped view refresh: collection closed"
            )
            return
        # The view rendered when the sync finished deferred its RWKV counts
        # while the state was reloading.
        _refresh_active_rwkv_count_view(mw)
        _notify_rwkv_state_cache_completion(mw, ready)

    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if callable(with_progress):
        try:
            with_progress(
                refresh,
                done,
                parent=cast(QWidget | None, mw),
                label="Updating RWKV state after sync...",
                immediate=True,
                uses_collection=True,
                title="RWKV State Cache",
            )
        except Exception as exc:
            launch_future: Future[bool] = Future()
            launch_future.set_exception(exc)
            done(launch_future)
        return

    direct_future: Future[bool] = Future()
    try:
        direct_future.set_result(refresh())
    except Exception as exc:
        direct_future.set_exception(exc)
    done(direct_future)


def recover_reviewer_queue_state(
    reviewer: object,
    on_done: Callable[[bool], None],
) -> bool:
    """Recover cold RWKV state before an empty review queue ends the session."""

    mw = getattr(reviewer, "mw")
    if (
        runtime_state._reviewer_backend is None
        or not review_queue.reviewer_queue_order_enabled(reviewer)
        or _rwkv_resident_state_ready(mw)
        or getattr(mw, "_rwkv_state_cache_recovery_failed", False)
        or warmup.rwkv_state_declined(mw)
    ):
        if warmup.rwkv_state_declined(mw):
            logger.debug("RWKV empty review queue recovery suppressed after decline")
        return False
    try:
        build_rwkv_state_cache_with_progress(
            mw,
            recovery_reason="empty review queue",
            on_done=on_done,
        )
    except Exception:
        # The build's failure path has already notified the waiting reviewer.
        logger.exception("failed to start RWKV empty review queue recovery")
    return True


def _run_background_rwkv_recovery(
    mw: object,
    run: Callable[..., Any],
    done: Callable[[Future[_RwkvStateCacheBuildResult]], None],
    progress: RwkvStateCacheProgressCallback,
) -> None:
    """Read and publish on Anki's collection worker, replay the snapshot separately."""
    persistence_error: Exception | None = None
    collection = common._collection(SimpleNamespace(mw=mw))

    def remember_error(error: Exception) -> None:
        nonlocal persistence_error
        persistence_error = error

    def stages() -> Generator[Callable[[], None], None, bool]:
        if common._collection(SimpleNamespace(mw=mw)) is not collection:
            logger.info("RWKV state recovery stopped: reason=collection_changed")
            return False
        if not models.configure_reviewer_backend_from_environment():
            logger.info("RWKV state recovery stopped: reason=backend_unavailable")
            return False
        return (
            yield from warmup._reviewer_backend_warmup_steps(
                SimpleNamespace(mw=mw),
                record_retrievability_cache=False,
                progress=progress,
                on_cache_persistence_error=remember_error,
                background_replay=True,
            )
        )

    steps = stages()

    def advance(
        error: Exception | None = None,
    ) -> Callable[[], None] | _RwkvStateCacheBuildResult:
        try:
            return steps.throw(error) if error else next(steps)
        except StopIteration as finished:
            return _RwkvStateCacheBuildResult(bool(finished.value), persistence_error)

    def advanced(future: Future) -> None:
        try:
            result = future.result()
        except Exception:
            done(future)
            return
        if isinstance(result, _RwkvStateCacheBuildResult):
            done(future)
            return

        def replayed(replay_future: Future) -> None:
            try:
                replay_future.result()
            except Exception as exc:
                run(partial(advance, exc), advanced)
            else:
                run(advance, advanced)

        try:
            run(result, replayed, uses_collection=False)
        except Exception as exc:
            run(partial(advance, exc), advanced)

    run(advance, advanced)


def build_rwkv_state_cache_with_progress(
    mw: object,
    *,
    force_rebuild: bool = False,
    record_retrievability_cache: bool = False,
    recovery_reason: str | None = None,
    on_done: Callable[[bool], None] | None = None,
) -> None:
    """Build local RWKV state without rebuilding historical calibration data."""

    if recovery_reason is None:
        _clear_rwkv_state_declined(mw)

    from aqt.utils import show_warning, tooltip

    if on_done is not None:
        callbacks: list[Callable[[bool], None]] = getattr(
            mw, "_rwkv_state_cache_completion_callbacks", []
        )
        callbacks.append(on_done)
        setattr(mw, "_rwkv_state_cache_completion_callbacks", callbacks)

    if getattr(mw, "_rwkv_state_cache_loading", False):
        logger.info(
            "RWKV state cache operation coalesced: recovery_reason=%s",
            recovery_reason,
        )
        return

    backend_access._set_rwkv_state_cache_recovery_failed(mw, False)

    operation_reason = (
        "state cache recovery" if recovery_reason is not None else "state cache build"
    )
    logger.info(
        "RWKV %s starting: recovery_reason=%s force_rebuild=%s",
        operation_reason,
        recovery_reason,
        force_rebuild,
    )
    progress_label = (
        "Recovering RWKV state..."
        if recovery_reason is not None
        else "Building RWKV state cache..."
    )

    def build(
        progress: RwkvStateCacheProgressCallback | None = None,
    ) -> _RwkvStateCacheBuildResult:
        persistence_error: Exception | None = None

        def remember_persistence_error(error: Exception) -> None:
            nonlocal persistence_error
            persistence_error = error

        ready = warmup.warm_up_rwkv_state(
            mw,
            force_rebuild=force_rebuild,
            require_retrievability_cache=record_retrievability_cache,
            record_retrievability_cache=record_retrievability_cache,
            progress=progress,
            on_cache_persistence_error=remember_persistence_error,
        )
        return _RwkvStateCacheBuildResult(
            ready=ready,
            persistence_error=persistence_error,
        )

    def finish(
        result: _RwkvStateCacheBuildResult,
        *,
        parent: QWidget | None,
        elapsed_ms: float,
    ) -> None:
        persistence_error = (
            type(result.persistence_error).__name__
            if result.persistence_error
            else None
        )
        log_result = logger.info if result.ready else logger.warning
        log_result(
            "RWKV %s finished: recovery_reason=%s ready=%s persistence_error=%s elapsed_ms=%.1f",
            operation_reason,
            recovery_reason,
            result.ready,
            persistence_error,
            elapsed_ms,
        )
        backend_access._set_rwkv_status_value(
            mw, "_rwkv_state_write_error", persistence_error
        )
        if result.ready and result.persistence_error is not None:
            cache_dir = cache_metadata._rwkv_state_cache_dir(SimpleNamespace(mw=mw))
            error_text = (
                str(result.persistence_error) or type(result.persistence_error).__name__
            )
            show_warning(
                "RWKV state is ready for this session, but Anki could not save "
                "the local state cache. You may be asked to rebuild it again "
                "after restarting.\n\n"
                "Close Anki, check available disk space, and make sure antivirus "
                "or sync software is not locking the cache folder. If the problem "
                "continues, rename the cache folder before rebuilding.\n\n"
                f"Cache folder: {cache_dir or 'Unavailable'}\n"
                f"Error: {error_text}",
                parent=parent,
            )
            logger.warning(
                "RWKV state cache build only ready for current session: "
                "cache_dir=%s error=%s elapsed_ms=%.1f",
                cache_dir,
                result.persistence_error,
                elapsed_ms,
            )
        elif result.ready:
            tooltip(
                "RWKV review state recovered."
                if recovery_reason is not None
                else "RWKV state cache ready.",
                parent=parent,
            )
        else:
            tooltip(
                "RWKV state recovery failed."
                if recovery_reason is not None
                else "RWKV state cache could not be built.",
                parent=parent,
            )
        backend_access._set_rwkv_state_cache_recovery_failed(mw, not result.ready)
        _finish_rwkv_state_cache_operation(
            mw,
            ready=result.ready,
            prewarm_reason=operation_reason,
        )

    def failed(start: float) -> None:
        logger.exception(
            "RWKV %s failed: recovery_reason=%s ready=False elapsed_ms=%.1f",
            operation_reason,
            recovery_reason,
            (time.monotonic() - start) * 1000,
        )
        backend_access._set_rwkv_state_cache_recovery_failed(mw, True)
        _finish_rwkv_state_cache_operation(
            mw, ready=False, prewarm_reason=operation_reason
        )

    _set_rwkv_state_cache_loading(mw, True)
    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        start = time.monotonic()
        try:
            result = build()
        except Exception:
            failed(start)
            raise
        finish(
            result,
            parent=cast(QWidget | None, mw),
            elapsed_ms=(time.monotonic() - start) * 1000,
        )
        return

    from aqt.operations import CollectionSession

    operation = CollectionSession(cast(Any, mw))

    def start_build() -> None:
        if not operation.is_current():
            logger.info(
                "RWKV %s cancelled: recovery_reason=%s collection_changed=True",
                operation_reason,
                recovery_reason,
            )
            return
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        def progress(
            label: str,
            value: int | None,
            maximum: int | None,
        ) -> None:
            def update() -> None:
                if not operation.is_current():
                    return
                if signal := getattr(mw, "rwkv_state_progress", None):
                    signal.emit(label, value or 0, maximum or 0)
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            common._run_on_main(mw, update)

        def background_progress(
            label: str, value: int | None, maximum: int | None
        ) -> None:
            def update() -> None:
                if not operation.is_current():
                    return
                if signal := getattr(mw, "rwkv_state_progress", None):
                    signal.emit(label, value or 0, maximum or 0)

            common._run_on_main(mw, update)

        def build_with_progress() -> _RwkvStateCacheBuildResult:
            return build(progress)

        def done(future: Future[_RwkvStateCacheBuildResult]) -> None:
            try:
                result = future.result()
            except Exception:
                failed(start)
                tooltip(
                    "RWKV state recovery failed."
                    if recovery_reason is not None
                    else "RWKV state cache build failed.",
                    parent=parent,
                )
                return

            finish(
                result,
                parent=parent,
                elapsed_ms=(time.monotonic() - start) * 1000,
            )

        try:
            if recovery_reason is not None and callable(
                run := getattr(taskman, "run_in_background", None)
            ):
                _run_background_rwkv_recovery(mw, run, done, background_progress)
                return
            operation.with_progress(
                build_with_progress,
                done,
                parent=parent,
                label=progress_label,
                immediate=True,
                uses_collection=True,
                title="RWKV State Cache",
            )
        except Exception:
            failed(start)
            raise

    common._run_on_main(mw, start_build)
