# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Prepare and reconcile calibration samples against review history."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, cast

from anki import scheduler_pb2
from anki.collection import Progress
from aqt.progress import ProgressUpdate
from aqt.qt import QWidget
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    cache_read,
    common,
    constants,
    models,
    review_history,
    runtime_state,
    settings,
    temporary_backend,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvFirstReviewElapsedSource,
    _ReviewerBackendWarmupInvalidated,
    _RwkvHistoryPrefixIdentity,
)
from aqt.rwkv.replay import _RwkvReviewRetrievabilityCacheWriter
from aqt.rwkv.reviewer_backend import RwkvStatefulReviewerBackend
from aqt.rwkv_cache_codec import _int_value
from aqt.rwkv_types import (
    RwkvHistoricalReviewInputs,
    RwkvReviewerBackend,
    RwkvStateCacheProgressCallback,
    RwkvWarmUpProgress,
)
from aqt.utils import tr


def _rwkv_temporary_replay_snapshot_callables(
    backend: object,
    cache_snapshot: Callable[[], Any],
    restore_cache_snapshot: Callable[[Any], object],
    *,
    reviewer: object | None = None,
) -> tuple[Callable[[], Any], Callable[[Any], object]]:
    """Prefer moving resident state aside in the runtime over serializing it.

    A replay that resets the state only needs the original back afterwards, so
    the runtime can keep it instead of copying every state through Python.
    """
    supports_stash = getattr(backend, "supports_cache_snapshot_stash", None)
    stash = getattr(backend, "stash_cache_snapshot", None)
    restore_stashed = getattr(backend, "restore_stashed_cache_snapshot", None)
    if (
        callable(supports_stash)
        and supports_stash()
        and callable(stash)
        and callable(restore_stashed)
    ):
        if isinstance(backend, RwkvStatefulReviewerBackend) and reviewer is not None:
            return (
                lambda: stash(cache_dir=cache_metadata._rwkv_state_cache_dir(reviewer)),
                restore_stashed,
            )
        return stash, restore_stashed
    return cache_snapshot, restore_cache_snapshot


def recompute_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Rewrite historical RWKV calibration rows without replacing active state."""

    return _recompute_rwkv_calibration_data(mw, progress=progress)


def _recompute_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    history: RwkvHistoricalReviewInputs | None = None,
    history_context: tuple[RwkvReviewerBackend, tuple[int, int], int] | None = None,
) -> bool:
    models.configure_reviewer_backend_from_environment()
    backend = runtime_state._reviewer_backend
    if backend is None:
        return False

    cache_snapshot = getattr(backend, "cache_snapshot", None)
    restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
    reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
    warm_up = getattr(backend, "warm_up", None)
    if not (
        callable(cache_snapshot)
        and callable(restore_cache_snapshot)
        and callable(reset_cache_snapshot)
        and callable(warm_up)
    ):
        logger.debug(
            "RWKV calibration data recompute skipped: backend does not support snapshots"
        )
        return False

    reviewer = SimpleNamespace(mw=mw)
    cache_snapshot, restore_cache_snapshot = _rwkv_temporary_replay_snapshot_callables(
        backend,
        cache_snapshot,
        restore_cache_snapshot,
        reviewer=reviewer,
    )
    start = time.monotonic()
    writer = None
    temporary = None
    _original_snapshot = None
    sample_role_by_review_id: Mapping[int, str] = {}
    fold_index_by_review_id: Mapping[int, int] = {}
    try:
        with temporary_backend._temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot,
        ) as temporary:
            if temporary is None:
                logger.debug(
                    "RWKV calibration data recompute skipped: backend state busy"
                )
                return False
            operation, _original_snapshot = temporary

            operation.require_current()
            if history is not None:
                if history_context != (backend, operation.key, operation.generation):
                    raise _ReviewerBackendWarmupInvalidated
                if history.replay_key != models._rwkv_replay_semantics_key(
                    reviewer,
                    first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
                ):
                    raise _ReviewerBackendWarmupInvalidated

            def current_progress(
                label: str,
                value: int | None = None,
                maximum: int | None = None,
            ) -> None:
                operation.require_current()
                common._report_rwkv_state_cache_progress(
                    progress,
                    label,
                    value,
                    maximum,
                )

            current_progress(
                "Loading RWKV review history...",
            )
            if history is None:
                history = review_history._historical_rwkv_review_inputs(
                    reviewer,
                    progress=current_progress,
                )
            else:
                fingerprint = review_history._rwkv_historical_review_fingerprint(
                    reviewer,
                    ignored_review_ids=history.ignored_review_ids,
                    expected_identity=_RwkvHistoryPrefixIdentity(
                        history.last_review_id,
                        history.review_count,
                        history.history_hash,
                    ),
                )
                if fingerprint is not None and (
                    not fingerprint.history_is_valid
                    or fingerprint.identity
                    != _RwkvHistoryPrefixIdentity(
                        history.last_review_id,
                        history.review_count,
                        history.history_hash,
                    )
                    or fingerprint.active_ignored_review_ids
                    != history.ignored_review_ids
                ):
                    raise _ReviewerBackendWarmupInvalidated
            operation.require_current()
            logger.debug(
                "RWKV calibration recompute inputs prepared: reviews=%s "
                "model=%s state_precision=%s",
                len(history.reviews),
                models._rwkv_model(),
                settings._rwkv_state_precision(),
            )
            with backend_access._rwkv_exclusive_replay():
                reset_cache_snapshot()
                if progress:
                    current_progress(tr.statistics_rwkv_aligning())
                sample_role_by_review_id, fold_index_by_review_id = (
                    _rwkv_calibration_fold_role_maps(reviewer, history)
                )
                writer = _RwkvReviewRetrievabilityCacheWriter(
                    reviewer,
                    source=constants._RWKV_CALIBRATION_RECOMPUTE_SOURCE,
                    sample_role_by_review_id=sample_role_by_review_id,
                    fold_index_by_review_id=fold_index_by_review_id,
                )
                started_at = time.monotonic()

                def replay_progress(replay_progress: RwkvWarmUpProgress) -> None:
                    operation.require_current()
                    common._report_rwkv_review_replay_progress(
                        progress,
                        label="Recomputing RWKV calibration data",
                        replay_progress=replay_progress,
                        elapsed_seconds=time.monotonic() - started_at,
                    )

                try:
                    cast(Callable[..., object], warm_up)(
                        history.reviews,
                        review_ids=history.review_ids,
                        prediction_recorder=writer.record,
                        progress=replay_progress,
                    )
                    operation.require_current()
                    if progress:
                        current_progress(tr.statistics_rwkv_saving())
                finally:
                    writer.flush()
            _prune_superseded_rwkv_calibration_rows(
                reviewer,
                history,
                sample_role_by_review_id,
                fold_index_by_review_id,
            )
            cache_metadata._write_rwkv_calibration_epoch(reviewer, history)
            logger.debug(
                "RWKV calibration data recomputed: reviews=%s elapsed_ms=%.1f",
                len(history.reviews),
                (time.monotonic() - start) * 1000,
            )
            return True
    except _ReviewerBackendWarmupInvalidated:
        logger.debug("RWKV calibration data recompute invalidated")
        return False
    except Exception:
        logger.exception("RWKV calibration data recompute failed")
        return False
    finally:
        # Rust trims the replay state after its background drop. The Python
        # history and per-review role maps can also be large on long histories.
        del history, writer, sample_role_by_review_id, fold_index_by_review_id
        del temporary, _original_snapshot
        common._release_rwkv_free_memory()


def _prune_superseded_rwkv_calibration_rows(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    sample_role_by_review_id: Mapping[int, str],
    fold_index_by_review_id: Mapping[int, int],
) -> None:
    """Delete calibration rows that the completed recompute replaced.

    Earlier runs leave rows under roles and folds the current FSRS alignment no
    longer assigns, plus legacy `rwkv_calibration_train` rows. Answer-time and
    state-cache rows are other sources and stay untouched.
    """

    backend = getattr(common._collection(reviewer), "_backend", None)
    prune = getattr(backend, "prune_rwkv_review_retrievability_cache_rows", None)
    if not callable(prune):
        return
    keep = [
        scheduler_pb2.PruneRwkvReviewRetrievabilityCacheRowsRequest.Key(
            revlog_id=review_id,
            sample_role=sample_role_by_review_id.get(
                review_id, constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
            ),
            fold_index=fold_index_by_review_id.get(review_id, -1),
        )
        for review_id in history.review_ids
    ]
    try:
        deleted = prune(
            source=constants._RWKV_CALIBRATION_RECOMPUTE_SOURCE,
            keep=keep,
            superseded_sources=["rwkv_calibration_train"],
        )
    except Exception:
        # The new rows are complete; stale ones only cost space until next run.
        logger.exception("failed to prune superseded RWKV calibration rows")
        return
    logger.debug("pruned superseded RWKV calibration rows: deleted=%s", deleted)


def _rwkv_answer_calibration_prediction(
    reviewer: object,
    backend: object,
    card: object,
    ease: int,
) -> float | None:
    """Pre-answer prediction for an answer about to update the current epoch."""

    predict = getattr(backend, "answered_review_retrievability", None)
    if not callable(predict):
        return None
    try:
        if not cache_metadata._rwkv_calibration_epoch_current(reviewer):
            return None
        return cast(float | None, predict(reviewer=reviewer, card=card, ease=ease))
    except Exception:
        logger.debug("RWKV answer calibration prediction failed", exc_info=True)
        return None


def _record_rwkv_answer_calibration_prediction(
    reviewer: object,
    card: object,
    prediction: float,
) -> None:
    # A missing row only makes the next calibration refresh replay history, so
    # recording must never fail the state update that already happened.
    card_id = common._card_id(card)
    scalar = getattr(getattr(common._collection(reviewer), "db", None), "scalar", None)
    if card_id is None or not callable(scalar):
        return
    try:
        review_id = scalar("select max(id) from revlog where cid = ?", card_id)
        if not isinstance(review_id, int) or isinstance(review_id, bool):
            return
        writer = _RwkvReviewRetrievabilityCacheWriter(
            reviewer,
            source=constants._RWKV_CALIBRATION_RECOMPUTE_SOURCE,
        )
        writer.record(review_id, prediction)
        writer.flush()
    except Exception:
        logger.exception("failed to record RWKV answer calibration prediction")


def _realign_rwkv_calibration_data(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
) -> bool:
    """Assign the active FSRS folds to existing calibration predictions.

    A prediction does not depend on its role, so when every historical answer
    already has one from the current epoch, only the roles need rewriting.
    """

    try:
        all_rows = getattr(
            getattr(common._collection(reviewer), "db", None), "all", None
        )
        if not callable(all_rows) or not cache_metadata._rwkv_calibration_epoch_current(
            reviewer
        ):
            return False
        rows = all_rows(
            f"""
select revlog_id, prediction, sample_role, fold_index
from {constants._RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
where source = ?
  and prediction between 0 and 1
""",
            constants._RWKV_CALIBRATION_RECOMPUTE_SOURCE,
        )
        predictions = {row[0]: row[1] for row in rows}
        existing_keys = {(row[0], row[2], row[3]) for row in rows}
        answered = [
            review_id
            for review_id, review_input in zip(
                history.review_ids,
                history.reviews,
                strict=True,
            )
            if review_input.ease is not None
        ]
        if any(review_id not in predictions for review_id in answered):
            return False

        sample_role_by_review_id, fold_index_by_review_id = (
            _rwkv_calibration_fold_role_maps(reviewer, history)
        )
        writer = _RwkvReviewRetrievabilityCacheWriter(
            reviewer,
            source=constants._RWKV_CALIBRATION_RECOMPUTE_SOURCE,
            sample_role_by_review_id=sample_role_by_review_id,
            fold_index_by_review_id=fold_index_by_review_id,
        )
        for review_id in answered:
            key = (
                review_id,
                sample_role_by_review_id.get(
                    review_id, constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
                ),
                fold_index_by_review_id.get(review_id, -1),
            )
            if key not in existing_keys:
                writer.record(review_id, predictions[review_id])
        writer.flush()
        _prune_superseded_rwkv_calibration_rows(
            reviewer,
            history,
            sample_role_by_review_id,
            fold_index_by_review_id,
        )
    except Exception:
        logger.exception("RWKV calibration relabel failed")
        return False
    # Also confirms the state lineage still matches the current history.
    return _rwkv_calibration_data_available(reviewer, history=history)


def rwkv_calibration_data_available(mw: object) -> bool:
    """Return whether current, role-aware historical RWKV predictions exist."""

    return _rwkv_calibration_data_available(SimpleNamespace(mw=mw))


def _rwkv_calibration_data_available(
    reviewer: object,
    *,
    history: RwkvHistoricalReviewInputs | None = None,
) -> bool:
    metadata = cache_metadata._read_rwkv_state_cache_metadata(reviewer)
    if metadata is None or not cache_metadata._rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
        current_history=history,
    ):
        return False
    if not cache_metadata._rwkv_calibration_epoch_current(reviewer):
        return False

    last_review_id = _int_value(metadata.get("lastReviewId"))
    review_count = _int_value(metadata.get("reviewCount"))
    if last_review_id is None or review_count is None:
        return False
    if not cache_read._rwkv_review_retrievability_cache_complete(
        reviewer,
        last_review_id=last_review_id,
        review_count=review_count,
    ):
        return False
    if review_count < 2:
        return True

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    if not callable(scalar):
        return False
    try:
        available = scalar(
            f"""
select 1
from {constants._RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
where revlog_id <= ?
  and prediction between 0 and 1
  and sample_role = ?
limit 1
""",
            last_review_id,
            constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD,
        )
    except Exception:
        logger.debug("failed to check RWKV calibration-data availability")
        return False
    return available == 1 and _rwkv_calibration_test_folds_match_fsrs(
        reviewer,
        last_review_id=last_review_id,
    )


def ensure_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Generate role-aware historical RWKV predictions when they are missing.

    This synchronous API is intended for add-ons running in a background task.
    Existing complete data is a fast no-op, and changed FSRS folds only relabel
    predictions that already exist. Otherwise the active reviewer state is
    snapshotted and restored by `recompute_rwkv_calibration_data()`.
    """

    reviewer = SimpleNamespace(mw=mw)
    history_context = None
    with runtime_state.lifecycle.lock:
        context = backend_access._reviewer_backend_warmup_context(reviewer)
        if context is not None:
            backend, key = context
            history_context = (
                backend,
                key,
                runtime_state.lifecycle.observe_generation(key),
            )
    try:
        history = review_history._historical_rwkv_review_inputs(
            reviewer, progress=progress
        )
    except Exception:
        logger.debug("RWKV calibration history unavailable", exc_info=True)
        return recompute_rwkv_calibration_data(mw, progress=progress)
    if _rwkv_calibration_data_available(reviewer, history=history):
        return True
    if _realign_rwkv_calibration_data(reviewer, history):
        return True
    if history_context is None:
        # A cold backend must be configured by recompute. Drop this history
        # before loading under the newly configured backend's generation.
        del history
        return recompute_rwkv_calibration_data(mw, progress=progress)
    try:
        return _recompute_rwkv_calibration_data(
            mw,
            progress=progress,
            history=history,
            history_context=history_context,
        )
    finally:
        del history
        common._release_rwkv_free_memory()


_FSRS_LABEL = "Rebuilding FSRS calibration predictions..."


class CalibrationProgress:
    """Sample the worker's latest stage from the progress dialog's Qt timer."""

    def __init__(self) -> None:
        self._latest: tuple[str, int | None, int | None] | None = None

    def report(
        self, label: str, value: int | None = None, maximum: int | None = None
    ) -> None:
        # History loading initially reports 0/0 while Rust counts the reviews.
        if maximum == 0:
            return
        # Publish one snapshot so a timer tick never mixes two stages.
        self._latest = (label, value, maximum)

    def update(self, progress: Progress, update: ProgressUpdate) -> None:
        latest = self._latest
        if latest is None:
            return
        update.label, update.value, update.max = latest
        # Rust retains its last progress after the rebuild. Only consume it
        # while FSRS owns the dialog, never during RWKV replay.
        if update.label != _FSRS_LABEL or not progress.HasField("compute_params"):
            return
        preset = progress.compute_params
        if not preset.total_presets:
            return
        update.label = tr.statistics_rwkv_fsrs_preset(
            current_count=preset.current_preset, total_count=preset.total_presets
        )
        if preset.total:
            update.value = preset.current
            update.max = preset.total
            update.label += "\n" + tr.statistics_rwkv_fsrs_validation(
                percent=100 * preset.current // preset.total
            )


def prepare_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Refresh both calibration datasets without rebuilding active RWKV state."""

    reviewer = SimpleNamespace(mw=mw)
    col = common._collection(reviewer)
    if col is None:
        return False
    backend = getattr(col, "_backend")
    common._report_rwkv_state_cache_progress(
        progress, "Clearing historical prediction caches..."
    )
    backend.clear_review_retrievability_cache()
    cache_dir = cache_metadata._rwkv_state_cache_dir(reviewer)
    if cache_dir is not None:
        (cache_dir / constants._RWKV_CALIBRATION_EPOCH_FILE).unlink(missing_ok=True)
    common._report_rwkv_state_cache_progress(progress, _FSRS_LABEL)
    backend.rebuild_fsrs_review_retrievability_cache()
    common._report_rwkv_state_cache_progress(progress, "Loading RWKV review history...")
    return recompute_rwkv_calibration_data(mw, progress=progress)


def prepare_rwkv_calibration_data_with_progress(mw: object) -> None:
    """Prepare FSRS and RWKV historical predictions with a progress dialog."""

    from aqt.utils import tooltip

    taskman = getattr(mw, "taskman", None)
    with_backend_progress = getattr(taskman, "with_backend_progress", None)
    if not callable(with_backend_progress):
        prepare_rwkv_calibration_data(mw)
        return

    from aqt.operations import CollectionSession

    operation = CollectionSession(cast(Any, mw))

    def start_preparation() -> None:
        if not operation.is_current():
            return
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        progress = CalibrationProgress()

        def prepare() -> bool:
            return prepare_rwkv_calibration_data(mw, progress=progress.report)

        def done(future: Future[bool]) -> None:
            try:
                prepared = future.result()
            except Exception:
                logger.exception("Calibration data preparation failed")
                tooltip("Calibration data preparation failed.", parent=parent)
                return

            elapsed_ms = (time.monotonic() - start) * 1000
            if prepared:
                tooltip("Calibration data prepared.", parent=parent)
                logger.debug(
                    "Calibration data preparation finished: elapsed_ms=%.1f",
                    elapsed_ms,
                )
            else:
                tooltip(
                    "Calibration data could not be prepared.",
                    parent=parent,
                )

        operation.submit(
            lambda run, finished: with_backend_progress(
                run,
                progress.update,
                on_done=finished,
                parent=parent,
                start_label=tr.statistics_rwkv_preparing(),
                title="Calibration Data",
            ),
            prepare,
            done,
        )

    common._run_on_main(mw, start_preparation)


def _rwkv_calibration_fold_role_maps(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
) -> tuple[dict[int, str], dict[int, int]]:
    review_ids = [
        review_id
        for review_id, review_input in zip(
            history.review_ids,
            history.reviews,
            strict=True,
        )
        if review_input.ease is not None
    ]
    if len(review_ids) < 2:
        return {}, {}

    fsrs_validation_folds = _active_fsrs_validation_fold_indices(
        reviewer,
        last_review_id=history.last_review_id,
    )
    if fsrs_validation_folds:
        sample_role_by_review_id = {
            review_id: (
                constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD
                if review_id in fsrs_validation_folds
                else constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
            )
            for review_id in review_ids
        }
        fold_index_by_review_id = {
            review_id: fsrs_validation_folds.get(review_id, -1)
            for review_id in review_ids
        }
        aligned_reviews = sum(
            review_id in fsrs_validation_folds for review_id in review_ids
        )
        logger.debug(
            "aligned RWKV calibration samples with FSRS validation folds: "
            "reviews=%s validation_reviews=%s",
            len(review_ids),
            aligned_reviews,
        )
        return sample_role_by_review_id, fold_index_by_review_id

    train_end = max(
        1, int(len(review_ids) * constants._RWKV_CALIBRATION_TRAIN_FRACTION)
    )
    train_end = min(train_end, len(review_ids) - 1)
    sample_role_by_review_id = {
        review_id: constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
        for review_id in review_ids[:train_end]
    }
    fold_index_by_review_id = {review_id: -1 for review_id in review_ids[:train_end]}
    sample_role_by_review_id.update(
        {
            review_id: constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD
            for review_id in review_ids[train_end:]
        }
    )
    fold_index_by_review_id.update(
        {review_id: 0 for review_id in review_ids[train_end:]}
    )
    return sample_role_by_review_id, fold_index_by_review_id


def _active_fsrs_validation_fold_indices(
    reviewer: object,
    *,
    last_review_id: int,
) -> dict[int, int] | None:
    """Return the FSRS validation rows currently visible to calibration graphs."""

    backend = getattr(common._collection(reviewer), "_backend", None)
    if backend is None:
        return None
    try:
        return dict(backend.active_fsrs_validation_folds(last_review_id))
    except Exception:
        logger.debug(
            "FSRS validation folds unavailable for RWKV calibration alignment",
            exc_info=True,
        )
        return None


def _rwkv_calibration_test_folds_match_fsrs(
    reviewer: object,
    *,
    last_review_id: int,
) -> bool:
    fsrs_validation_folds = _active_fsrs_validation_fold_indices(
        reviewer,
        last_review_id=last_review_id,
    )
    if not fsrs_validation_folds:
        return True

    backend = getattr(common._collection(reviewer), "_backend", None)
    if backend is None:
        return False
    try:
        active_test_folds = backend.active_rwkv_test_folds(last_review_id)
    except Exception:
        logger.debug(
            "failed to verify RWKV calibration alignment with FSRS folds",
            exc_info=True,
        )
        return False

    return bool(active_test_folds) and all(
        fsrs_validation_folds.get(review_id) == fold_index
        for review_id, fold_index in active_test_folds.items()
    )
