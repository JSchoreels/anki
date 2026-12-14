# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Read and restore state caches, including incremental history."""

from __future__ import annotations

import gzip
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from aqt.rwkv import (
    backend_access,
    cache_files,
    cache_io,
    cache_metadata,
    common,
    constants,
    models,
    replay,
    review_history,
)
from aqt.rwkv.cache_io import _RwkvStateCacheCheckpointWriter
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvFirstReviewElapsedSource,
    RwkvStoredStateCache,
    _ReviewerBackendWarmupInvalidated,
    _RwkvHistoryPrefixIdentity,
    _RwkvStateCacheCheckpointEntry,
)
from aqt.rwkv.reviewer_backend import RwkvStatefulReviewerBackend
from aqt.rwkv_cache_codec import (
    _decode_int_map,
    _decode_int_map_binary,
    _decode_rwkv_cache_snapshot,
    _int_value,
    _read_rwkv_state_cache_snapshot_file,
    _rwkv_history_hash_is_valid,
    _validate_rwkv_state_cache_snapshot_file,
)
from aqt.rwkv_types import (
    RwkvBackendCacheSnapshot,
    RwkvHistoricalReviewInputs,
    RwkvResidentStateIdentity,
    RwkvReviewerBackend,
    RwkvReviewInput,
    RwkvStateCacheProgressCallback,
    RwkvWarmUpProgress,
)


def _restore_reviewer_backend_cache(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend,
    is_current: Callable[[], bool],
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    force_history_validation: bool = False,
) -> RwkvResidentStateIdentity | None:
    restore_snapshot = getattr(backend, "restore_cache_snapshot", None)
    warm_up = getattr(backend, "warm_up", None)
    if not callable(restore_snapshot) or not callable(warm_up):
        return None

    backend_access._drop_reviewer_backend_revalidation_candidates(backend)
    stored = _read_rwkv_state_cache(
        reviewer,
        backend=backend,
        force_history_validation=force_history_validation,
    )
    if stored is None:
        return None
    stored_history = stored.history
    if require_retrievability_cache and not _rwkv_review_retrievability_cache_complete(
        reviewer,
        last_review_id=stored_history.last_review_id,
        review_count=stored_history.review_count,
    ):
        logger.debug(
            "RWKV state cache restore skipped: retrievability cache incomplete"
        )
        return None

    stored_snapshot = stored.snapshot
    stored_metadata = stored.metadata
    pending_history = stored.pending_history
    reusable_checkpoint_entries = stored.reusable_checkpoint_entries
    recovered_from_checkpoint = stored.recovered_from_checkpoint
    folded_delta_log = stored.folded_delta_log
    desired_checkpoint_review_counts = stored.desired_checkpoint_review_counts
    state_store_path = stored.state_store_path
    state_store_generation = stored.state_store_generation
    state_store_segment_id = stored.state_store_segment_id
    ignored_review_ids_changed = stored.ignored_review_ids_changed
    state_store_restored = stored.state_store_restored
    del stored
    try:
        backend_access._require_reviewer_backend_warmup_current(is_current)
        if (
            state_store_path is not None
            and state_store_generation is not None
            and state_store_segment_id is not None
        ):
            restore_state_store = getattr(
                backend, "restore_state_cache_checkpoint", None
            )
            if not callable(restore_state_store):
                return None
            if not state_store_restored:
                restore_state_store(
                    state_store_path,
                    state_store_generation,
                    state_store_segment_id,
                )
        elif stored_snapshot is not None:
            restore_snapshot(stored_snapshot)
        else:
            return None
        del stored_snapshot
        if stored_history.reviews:
            backend_access._require_reviewer_backend_warmup_current(is_current)
            common._report_rwkv_state_cache_progress(
                progress,
                "Loading RWKV cache deltas...",
            )
            _replay_rwkv_cache_reviews(
                backend,
                warm_up,
                stored_history.reviews,
                progress=progress,
                label="Loading RWKV cache deltas",
                is_current=is_current,
            )
            backend_access._require_reviewer_backend_warmup_current(is_current)

        common._report_rwkv_state_cache_progress(
            progress,
            "Loading new RWKV reviews...",
        )
        history = pending_history
        if history is None:
            history = review_history._historical_rwkv_review_inputs(
                reviewer,
                after_review_id=stored_history.last_review_id,
                progress=progress,
                previous_review_id_by_card=stored_history.previous_review_id_by_card,
                previous_interval_days_by_card=(
                    stored_history.previous_interval_days_by_card
                ),
                review_count_by_card=stored_history.review_count_by_card,
                previous_history_hash=stored_history.history_hash,
                previous_replay_key=stored_history.replay_key,
            )
        backend_access._require_reviewer_backend_warmup_current(is_current)
        if history.reviews:
            checkpoint_review_counts = []
            if recovered_from_checkpoint:
                checkpoint_review_counts = [
                    suffix_review_count
                    for target_review_count in desired_checkpoint_review_counts
                    if 0
                    < (
                        suffix_review_count := target_review_count
                        - stored_history.review_count
                    )
                    <= len(history.reviews)
                ]
            # Only recovery adopts the final segment as the effective state. An
            # ordinary restore keeps the manifest's segment and appends these
            # reviews to the delta log, so a segment written here would be
            # unreachable.
            snapshot_review_counts = [
                *checkpoint_review_counts,
                *(
                    [len(history.reviews)]
                    if recovered_from_checkpoint and state_store_path is not None
                    else []
                ),
            ]
            checkpoint_writer = _RwkvStateCacheCheckpointWriter(
                reviewer,
                history,
                snapshot_review_counts,
                full_review_counts=checkpoint_review_counts,
                base_history=stored_history,
                state_store_path=state_store_path,
                state_store_generation=state_store_generation,
                parent_segment_id=state_store_segment_id,
            )
            backend_access._require_reviewer_backend_warmup_current(is_current)
            replay._warm_up_rwkv_reviews(
                reviewer,
                backend,
                warm_up,
                history.reviews,
                review_ids=history.review_ids,
                progress=progress,
                label="Updating RWKV state cache",
                record_retrievability_cache=record_retrievability_cache,
                snapshot_after_reviews=snapshot_review_counts,
                snapshot_recorder=checkpoint_writer,
                is_current=is_current,
            )
            backend_access._require_reviewer_backend_warmup_current(is_current)
            common._report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            if recovered_from_checkpoint:
                desired_checkpoint_review_count_set = set(
                    desired_checkpoint_review_counts
                )
                backend_access._require_reviewer_backend_warmup_current(is_current)
                preserve_calibration_epoch = (
                    folded_delta_log
                    and cache_metadata._rwkv_calibration_epoch_current(reviewer)
                )
                cache_io._save_reviewer_backend_cache(
                    reviewer,
                    history,
                    backend=backend,
                    checkpoint_entries=[
                        *[
                            entry
                            for entry in reusable_checkpoint_entries
                            if entry["reviewCount"]
                            in desired_checkpoint_review_count_set
                        ],
                        *checkpoint_writer.entries,
                    ],
                    write_context=checkpoint_writer.context,
                )
                if preserve_calibration_epoch:
                    cache_metadata._carry_forward_rwkv_calibration_epoch(reviewer)
            elif cache_metadata._rwkv_state_cache_uses_current_model_key(
                stored_metadata
            ):
                backend_access._require_reviewer_backend_warmup_current(is_current)
                cache_io._append_rwkv_state_cache_deltas(
                    reviewer,
                    history,
                    snapshot_review_id=_int_value(
                        stored_metadata.get("snapshotReviewId")
                    )
                    or stored_history.last_review_id,
                )
                cache_io._remove_unreachable_rwkv_state_cache_segments(
                    state_store_path,
                    state_store_generation,
                    state_store_segment_id,
                    progress=progress,
                )
            else:
                backend_access._require_reviewer_backend_warmup_current(is_current)
                cache_io._save_reviewer_backend_cache(
                    reviewer,
                    history,
                    backend=backend,
                )
        elif recovered_from_checkpoint or ignored_review_ids_changed:
            common._report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            backend_access._require_reviewer_backend_warmup_current(is_current)
            existing_store_context = (
                cache_io._rwkv_state_cache_write_context(
                    reviewer,
                    state_store_path=state_store_path,
                    state_store_generation=state_store_generation,
                    parent_segment_id=state_store_segment_id,
                )
                if state_store_path is not None
                else None
            )
            if (
                ignored_review_ids_changed
                and stored_history.reviews
                and existing_store_context is not None
            ):
                write_state_cache_checkpoint = getattr(
                    backend,
                    "write_state_cache_checkpoint",
                    None,
                )
                if not callable(write_state_cache_checkpoint):
                    raise TypeError("RWKV state-store writer is unavailable")

                # The store helper passes the runtime writer's positional
                # arguments; the backend writer takes the history instead.
                def write_checkpoint(
                    path: Path,
                    store_generation: str,
                    parent_segment_id: int | None,
                    *runtime_args: object,
                ) -> int:
                    full, durable = runtime_args[-2:]
                    return cast(
                        int,
                        write_state_cache_checkpoint(
                            path,
                            store_generation,
                            parent_segment_id,
                            stored_history,
                            full=full,
                            durable=durable,
                        ),
                    )

                cache_io._write_rwkv_state_cache_store_checkpoint(
                    existing_store_context,
                    stored_history,
                    write_checkpoint,
                    full=False,
                )
            cache_io._save_reviewer_backend_cache(
                reviewer,
                stored_history,
                backend=backend,
                checkpoint_entries=[
                    entry
                    for entry in (
                        reusable_checkpoint_entries
                        if recovered_from_checkpoint
                        else cache_metadata._rwkv_state_cache_checkpoint_entries(
                            stored_metadata
                        )
                    )
                    if entry["reviewCount"] in set(desired_checkpoint_review_counts)
                ],
                write_context=existing_store_context,
            )
        elif not cache_metadata._rwkv_state_cache_uses_current_model_key(
            stored_metadata
        ):
            common._report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            backend_access._require_reviewer_backend_warmup_current(is_current)
            cache_io._save_reviewer_backend_cache(
                reviewer,
                stored_history,
                backend=backend,
            )
        else:
            backend_access._require_reviewer_backend_warmup_current(is_current)
            cache_io._remove_unreachable_rwkv_state_cache_segments(
                state_store_path,
                state_store_generation,
                state_store_segment_id,
                progress=progress,
            )
        backend_access._require_reviewer_backend_warmup_current(is_current)
        cache_metadata._refresh_rwkv_state_cache_collection_mod(reviewer, history)
        logger.debug(
            "loaded RWKV state cache: cached_delta_reviews=%s "
            "incremental_reviews=%s last_review_id=%s",
            len(stored_history.reviews),
            len(history.reviews),
            history.last_review_id,
        )
        return replay._resident_state_identity(history)
    except _ReviewerBackendWarmupInvalidated:
        raise
    except Exception:
        logger.exception("failed to restore RWKV state cache")
        return None


def _existing_rwkv_review_retrievability_cache_complete(reviewer: object) -> bool:
    metadata = cache_metadata._read_rwkv_state_cache_metadata(reviewer)
    if metadata is None or not cache_metadata._rwkv_state_cache_metadata_usable(
        reviewer, metadata
    ):
        return False

    last_review_id = _int_value(metadata.get("lastReviewId"))
    review_count = _int_value(metadata.get("reviewCount"))
    if last_review_id is None or review_count is None:
        return False

    return _rwkv_review_retrievability_cache_complete(
        reviewer,
        last_review_id=last_review_id,
        review_count=review_count,
    )


def _rwkv_review_retrievability_cache_complete(
    reviewer: object,
    *,
    last_review_id: int,
    review_count: int,
) -> bool:
    if review_count <= 0:
        return True

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    if not callable(scalar):
        return False

    try:
        cached = scalar(
            f"""
select count(distinct r.id)
from revlog r
join {constants._RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} cache
  on cache.revlog_id = r.id
where {review_history._rwkv_historical_answer_sql_condition("r")}
  and r.id <= ?
  and cache.prediction between 0 and 1
""",
            last_review_id,
        )
    except Exception:
        logger.debug("failed to check RWKV review retrievability cache completeness")
        return False

    return isinstance(cached, int) and cached >= review_count


def _read_rwkv_state_cache(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None = None,
    force_history_validation: bool = False,
) -> RwkvStoredStateCache | None:
    stored = _read_rwkv_state_cache_binary(
        reviewer,
        backend=backend,
        force_history_validation=force_history_validation,
    )
    if stored is not None:
        return stored

    return _read_rwkv_state_cache_legacy_json(reviewer)


def _read_rwkv_state_cache_binary(  # noqa: PLR0911
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None = None,
    dynamic_preset_replay_enabled: bool | None = None,
    force_history_validation: bool = False,
) -> RwkvStoredStateCache | None:
    location = _rwkv_state_cache_binary_location(reviewer)
    if location is None:
        return None
    cache_dir, metadata = location
    if not cache_metadata._rwkv_state_cache_metadata_compatible(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
    ):
        return None
    # Only a cold start may trust the marker. After invalidation (including
    # undo or sync), a failed resident check must not fall through to a
    # timestamp shortcut that can restore the same rejected history.
    if (
        not force_history_validation
        and cache_metadata._rwkv_state_cache_collection_unchanged(
            reviewer,
            metadata,
        )
    ):
        stored = _read_unchanged_rwkv_state_cache_binary(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
        )
        if stored is not None:
            logger.debug("validated RWKV state cache from unchanged collection marker")
            return stored
    existing_ignored_review_ids = cache_metadata._rwkv_state_cache_ignored_review_ids(
        metadata
    )
    stored = _read_rwkv_state_cache_from_rust_fingerprint(
        reviewer,
        backend=backend,
        cache_dir=cache_dir,
        metadata=metadata,
        ignored_review_ids=existing_ignored_review_ids,
    )
    if stored is not None:
        return stored
    try:
        current_history = review_history._historical_rwkv_review_inputs(reviewer)
    except Exception:
        logger.exception("failed to validate current RWKV replay history")
        return None
    ignored_review_ids_changed = (
        current_history.ignored_review_ids != existing_ignored_review_ids
    )
    desired_checkpoint_review_counts = tuple(
        replay._rwkv_recovery_checkpoint_review_counts(current_history.review_ids)
    )
    if not cache_metadata._rwkv_state_cache_metadata_compatible(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        replay_key=current_history.replay_key,
    ):
        return None
    if metadata.get("storage") == constants._RWKV_STATE_CACHE_STORE_KIND:
        stored = _read_rwkv_state_cache_store(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
            current_history=current_history,
            desired_checkpoint_review_counts=desired_checkpoint_review_counts,
            dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        )
        return (
            replace(
                stored,
                ignored_review_ids_changed=ignored_review_ids_changed,
            )
            if stored is not None
            else None
        )

    snapshot_path = cache_dir / constants._RWKV_STATE_CACHE_SNAPSHOT_FILE
    if not snapshot_path.exists():
        return None

    try:
        snapshot_metadata = _validate_rwkv_state_cache_snapshot_file(snapshot_path)
    except Exception:
        logger.exception("failed to validate binary RWKV state cache")
        return None
    if not cache_metadata._rwkv_state_cache_metadata_matches_manifest(
        snapshot_metadata,
        metadata,
    ):
        return None

    checkpoint_entries = cache_metadata._rwkv_state_cache_checkpoint_entries(metadata)
    prefix_review_ids = [
        _int_value(snapshot_metadata.get("lastReviewId")) or 0,
        *[entry["lastReviewId"] for entry in checkpoint_entries],
    ]
    metadata_last_review_id = _int_value(metadata.get("lastReviewId"))
    if metadata_last_review_id is not None:
        prefix_review_ids.append(metadata_last_review_id)
    current_prefix_identities = cache_metadata._rwkv_history_prefix_identities(
        current_history,
        prefix_review_ids,
    )

    snapshot: RwkvBackendCacheSnapshot | None = None
    snapshot_history: RwkvHistoricalReviewInputs | None = None
    snapshot_decode_failed = False
    if cache_metadata._rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        current_history=current_history,
        current_prefix_identities=current_prefix_identities,
    ):
        try:
            decoded_metadata, snapshot, snapshot_history = (
                _read_rwkv_state_cache_snapshot_file(snapshot_path)
            )
            if not cache_metadata._rwkv_state_cache_metadata_matches_manifest(
                decoded_metadata,
                metadata,
            ):
                raise ValueError("RWKV snapshot metadata changed while reading")
        except Exception:
            snapshot = None
            snapshot_history = None
            snapshot_decode_failed = True
            logger.warning(
                "failed to decode effective RWKV state snapshot; "
                "trying an earlier checkpoint",
                exc_info=True,
            )
        else:
            try:
                snapshot_history = replace(
                    snapshot_history,
                    ignored_review_ids=current_history.ignored_review_ids,
                )
                delta_reviews = cache_files._read_rwkv_delta_records(
                    cache_dir / constants._RWKV_STATE_CACHE_DELTAS_FILE,
                    after_review_id=snapshot_history.last_review_id,
                    until_review_id=_int_value(metadata.get("lastReviewId")) or 0,
                )
                history = cache_metadata._rwkv_history_after_delta_reviews(
                    snapshot_history,
                    delta_reviews,
                )
                if (
                    history.last_review_id
                    == (_int_value(metadata.get("lastReviewId")) or 0)
                    and history.review_count
                    == (_int_value(metadata.get("reviewCount")) or 0)
                    and history.history_hash == metadata.get("historyHash")
                ):
                    return RwkvStoredStateCache(
                        metadata=metadata,
                        snapshot=snapshot,
                        history=history,
                        pending_history=replay._rwkv_validated_history_suffix(
                            current_history,
                            history,
                        ),
                        desired_checkpoint_review_counts=(
                            desired_checkpoint_review_counts
                        ),
                        ignored_review_ids_changed=ignored_review_ids_changed,
                    )
            except Exception:
                logger.warning(
                    "failed to restore effective RWKV delta state; "
                    "trying an earlier checkpoint",
                    exc_info=True,
                )

    base_snapshot_usable = cache_metadata._rwkv_state_cache_metadata_usable(
        reviewer,
        snapshot_metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        current_history=current_history,
        current_prefix_identities=current_prefix_identities,
    )
    if snapshot_decode_failed:
        base_snapshot_usable = False
    if base_snapshot_usable and snapshot is None and snapshot_history is None:
        try:
            decoded_metadata, snapshot, snapshot_history = (
                _read_rwkv_state_cache_snapshot_file(snapshot_path)
            )
            if not cache_metadata._rwkv_state_cache_metadata_matches_manifest(
                decoded_metadata,
                metadata,
            ):
                raise ValueError("RWKV snapshot metadata changed while reading")
            snapshot_history = replace(
                snapshot_history,
                ignored_review_ids=current_history.ignored_review_ids,
            )
        except Exception:
            logger.warning(
                "failed to read base RWKV state snapshot; trying an earlier checkpoint",
                exc_info=True,
            )
            snapshot = None
            snapshot_history = None
            base_snapshot_usable = False

    reusable_checkpoint_entries: list[_RwkvStateCacheCheckpointEntry] = []
    for entry in checkpoint_entries:
        identity = current_prefix_identities.get(entry["lastReviewId"])
        if identity != _RwkvHistoryPrefixIdentity(
            last_review_id=entry["lastReviewId"],
            review_count=entry["reviewCount"],
            history_hash=entry["historyHash"],
        ):
            continue
        checkpoint_path = cache_metadata._rwkv_state_cache_checkpoint_path(
            cache_dir,
            entry["lastReviewId"],
        )
        try:
            checkpoint_metadata = _validate_rwkv_state_cache_snapshot_file(
                checkpoint_path
            )
        except FileNotFoundError:
            continue
        except Exception:
            logger.warning(
                "failed to validate RWKV state checkpoint: path=%s",
                checkpoint_path,
                exc_info=True,
            )
            continue
        if cache_metadata._rwkv_state_cache_checkpoint_metadata_matches_manifest(
            checkpoint_metadata,
            metadata,
            entry,
        ):
            reusable_checkpoint_entries.append(entry)

    selected_snapshot = snapshot if base_snapshot_usable else None
    selected_history = snapshot_history if base_snapshot_usable else None
    if not base_snapshot_usable:
        while reusable_checkpoint_entries:
            selected_entry = reusable_checkpoint_entries[-1]
            checkpoint_path = cache_metadata._rwkv_state_cache_checkpoint_path(
                cache_dir,
                selected_entry["lastReviewId"],
            )
            try:
                (
                    checkpoint_metadata,
                    checkpoint_snapshot,
                    checkpoint_history,
                ) = _read_rwkv_state_cache_snapshot_file(checkpoint_path)
            except Exception:
                logger.warning(
                    "failed to read RWKV state checkpoint: path=%s",
                    checkpoint_path,
                    exc_info=True,
                )
                reusable_checkpoint_entries.pop()
                continue
            checkpoint_history = replace(
                checkpoint_history,
                ignored_review_ids=current_history.ignored_review_ids,
            )
            if (
                not cache_metadata._rwkv_state_cache_checkpoint_metadata_matches_manifest(
                    checkpoint_metadata,
                    metadata,
                    selected_entry,
                )
                or not cache_metadata._rwkv_state_cache_history_prefix_matches(
                    reviewer,
                    checkpoint_history,
                    current_history=current_history,
                    current_prefix_identities=current_prefix_identities,
                )
            ):
                reusable_checkpoint_entries.pop()
                continue
            selected_snapshot = checkpoint_snapshot
            selected_history = checkpoint_history
            break

    if selected_snapshot is None or selected_history is None:
        return None

    logger.info(
        "recovering RWKV state from historical checkpoint: last_review_id=%s "
        "review_count=%s available_checkpoints=%s",
        selected_history.last_review_id,
        selected_history.review_count,
        len(reusable_checkpoint_entries) + int(base_snapshot_usable),
    )
    return RwkvStoredStateCache(
        metadata=metadata,
        snapshot=selected_snapshot,
        history=selected_history,
        pending_history=replay._rwkv_validated_history_suffix(
            current_history,
            selected_history,
        ),
        reusable_checkpoint_entries=tuple(reusable_checkpoint_entries),
        recovered_from_checkpoint=True,
        desired_checkpoint_review_counts=desired_checkpoint_review_counts,
        ignored_review_ids_changed=ignored_review_ids_changed,
    )


def _read_rwkv_state_cache_from_rust_fingerprint(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
    ignored_review_ids: tuple[int, ...],
) -> RwkvStoredStateCache | None:
    try:
        replay_key = models._rwkv_replay_semantics_key(
            reviewer,
            first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
        )
    except Exception:
        logger.debug(
            "failed to build replay key for Rust RWKV history validation",
            exc_info=True,
        )
        return None

    history_hash = metadata.get("historyHash")
    if replay_key != metadata.get("replayKey") or not _rwkv_history_hash_is_valid(
        history_hash
    ):
        return None
    expected_identity = _RwkvHistoryPrefixIdentity(
        last_review_id=_int_value(metadata.get("lastReviewId")) or 0,
        review_count=_int_value(metadata.get("reviewCount")) or 0,
        history_hash=cast(str, history_hash),
    )
    speculative_restore = _SpeculativeRwkvStateStoreRestore.start(
        backend,
        cache_dir=cache_dir,
        metadata=metadata,
    )
    try:
        fingerprint = review_history._rwkv_historical_review_fingerprint(
            reviewer,
            ignored_review_ids=ignored_review_ids,
            expected_identity=expected_identity,
        )
    except BaseException:
        if speculative_restore is not None and speculative_restore.finish():
            speculative_restore.discard()
        raise
    restored_target = (
        speculative_restore.finish() if speculative_restore is not None else None
    )
    stored = None
    if fingerprint is not None and (
        fingerprint.history_is_valid or fingerprint.history_prefix_is_valid
    ):
        stored = _read_unchanged_rwkv_state_cache_binary(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
        )
    if (
        stored is not None
        and fingerprint is not None
        and not fingerprint.history_is_valid
    ):
        # Reviews were appended after the cached history (typically downloaded
        # by a sync), so only they need loading.
        try:
            stored = replace(
                stored,
                pending_history=_historical_rwkv_review_inputs_after_prefix(
                    reviewer,
                    stored.history,
                ),
            )
        except Exception:
            logger.warning(
                "failed to load RWKV reviews appended after the cached history",
                exc_info=True,
            )
            stored = None
    if stored is not None and restored_target is not None:
        if restored_target == (
            stored.state_store_path,
            stored.state_store_generation,
            stored.state_store_segment_id,
        ):
            stored = replace(stored, state_store_restored=True)
            restored_target = None
    if speculative_restore is not None and restored_target is not None:
        speculative_restore.discard()
    if stored is not None:
        logger.debug(
            "validated RWKV state cache from Rust history fingerprint: reviews=%s",
            fingerprint.queried_review_count if fingerprint is not None else None,
        )
    return stored


def _historical_rwkv_review_inputs_after_prefix(
    reviewer: object,
    prefix: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs:
    """Load the reviews after a prefix the Rust fingerprint has validated."""

    return review_history._historical_rwkv_review_inputs(
        reviewer,
        after_review_id=prefix.last_review_id,
        previous_review_id_by_card=prefix.previous_review_id_by_card,
        previous_interval_days_by_card=prefix.previous_interval_days_by_card,
        review_count_by_card=prefix.review_count_by_card,
        previous_history_hash=prefix.history_hash,
        previous_replay_key=prefix.replay_key,
        ignored_review_ids=frozenset(prefix.ignored_review_ids),
    )


class _SpeculativeRwkvStateStoreRestore:
    """Restore the manifest's state-store segment while its history is checked.

    Validating the history and reading the segment are independent and each
    take a few hundred milliseconds on large collections, so they overlap. Only
    a backend without resident state is used, so a rejected restore can be
    undone by resetting it.
    """

    def __init__(
        self,
        backend: RwkvReviewerBackend,
        target: tuple[Path, str, int],
    ) -> None:
        self._backend = backend
        self._target = target
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="rwkv-state-store-restore",
            daemon=True,
        )

    @classmethod
    def start(
        cls,
        backend: RwkvReviewerBackend | None,
        *,
        cache_dir: Path,
        metadata: Mapping[str, object],
    ) -> _SpeculativeRwkvStateStoreRestore | None:
        supports_store = getattr(backend, "supports_delta_state_store", None)
        has_resident_state = getattr(backend, "has_resident_state", None)
        store_generation = metadata.get("storeGeneration")
        segment_id = _int_value(metadata.get("snapshotSegmentId"))
        if (
            backend is None
            or metadata.get("storage") != constants._RWKV_STATE_CACHE_STORE_KIND
            or not callable(supports_store)
            or not supports_store()
            or not callable(has_resident_state)
            or has_resident_state()
            or not callable(getattr(backend, "reset_cache_snapshot", None))
            or not isinstance(store_generation, str)
            or not store_generation
            or segment_id is None
            or segment_id <= 0
        ):
            return None
        restore = cls(
            backend,
            (
                cache_dir / constants._RWKV_STATE_CACHE_STORE_FILE,
                store_generation,
                segment_id,
            ),
        )
        backend_access._drop_reviewer_backend_revalidation_candidates(backend)
        restore._thread.start()
        return restore

    def _run(self) -> None:
        try:
            cast(Any, self._backend).restore_state_cache_checkpoint(*self._target)
        except BaseException as exc:
            self._error = exc

    def finish(self) -> tuple[Path, str, int] | None:
        """Wait for the restore; return its target if it succeeded."""

        self._thread.join()
        if self._error is not None:
            logger.debug(
                "speculative RWKV state-store restore failed",
                exc_info=self._error,
            )
            self.discard()
            return None
        return self._target

    def discard(self) -> None:
        cast(Any, self._backend).reset_cache_snapshot()


def _read_rwkv_state_cache_store(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
    current_history: RwkvHistoricalReviewInputs,
    desired_checkpoint_review_counts: tuple[int, ...],
    dynamic_preset_replay_enabled: bool | None,
) -> RwkvStoredStateCache | None:
    if not callable(getattr(backend, "restore_state_cache_checkpoint", None)):
        return None
    store_generation = metadata.get("storeGeneration")
    snapshot_segment_id = _int_value(metadata.get("snapshotSegmentId"))
    if (
        not isinstance(store_generation, str)
        or not store_generation
        or snapshot_segment_id is None
        or snapshot_segment_id <= 0
    ):
        return None
    store_path = cache_dir / constants._RWKV_STATE_CACHE_STORE_FILE
    try:
        snapshot_history = _read_rwkv_state_cache_store_segment_history(
            store_path,
            store_generation,
            snapshot_segment_id,
        )
        state_store_segment_chain = set(
            cache_files._rwkv_state_cache_store_segment_chain(
                store_path,
                store_generation,
                snapshot_segment_id,
            )
        )
    except Exception:
        logger.exception("failed to validate RWKV delta state store")
        return None
    snapshot_history = replace(
        snapshot_history,
        ignored_review_ids=current_history.ignored_review_ids,
    )
    if snapshot_history.replay_key != current_history.replay_key:
        return None
    manifest_matches_snapshot = snapshot_history.last_review_id == (
        _int_value(metadata.get("snapshotReviewId")) or 0
    ) and snapshot_history.history_hash == metadata.get("snapshotHistoryHash")

    checkpoint_entries = cache_metadata._rwkv_state_cache_checkpoint_entries(metadata)
    prefix_review_ids = [
        snapshot_history.last_review_id,
        *[entry["lastReviewId"] for entry in checkpoint_entries],
    ]
    metadata_last_review_id = _int_value(metadata.get("lastReviewId"))
    if metadata_last_review_id is not None:
        prefix_review_ids.append(metadata_last_review_id)
    current_prefix_identities = cache_metadata._rwkv_history_prefix_identities(
        current_history,
        prefix_review_ids,
    )

    folded_delta_log = False
    if manifest_matches_snapshot and cache_metadata._rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        current_history=current_history,
        current_prefix_identities=current_prefix_identities,
    ):
        try:
            delta_reviews = cache_files._read_rwkv_delta_records(
                cache_dir / constants._RWKV_STATE_CACHE_DELTAS_FILE,
                after_review_id=snapshot_history.last_review_id,
                until_review_id=_int_value(metadata.get("lastReviewId")) or 0,
            )
            history = cache_metadata._rwkv_history_after_delta_reviews(
                snapshot_history,
                delta_reviews,
            )
            effective_history_valid = (
                history.last_review_id
                == (_int_value(metadata.get("lastReviewId")) or 0)
                and history.review_count
                == (_int_value(metadata.get("reviewCount")) or 0)
                and history.history_hash == metadata.get("historyHash")
            )
            # Only a validated log folds: recovery then replays the same
            # history, so calibration predictions stay valid.
            if (
                effective_history_valid
                and len(delta_reviews)
                >= constants._RWKV_STATE_CACHE_DELTA_FOLD_REVIEW_COUNT
            ):
                folded_delta_log = True
                logger.info(
                    "folding RWKV delta log through checkpoint recovery: "
                    "delta_reviews=%s",
                    len(delta_reviews),
                )
            elif effective_history_valid:
                return RwkvStoredStateCache(
                    metadata=metadata,
                    snapshot=None,
                    history=history,
                    pending_history=replay._rwkv_validated_history_suffix(
                        current_history,
                        history,
                    ),
                    desired_checkpoint_review_counts=(desired_checkpoint_review_counts),
                    state_store_path=store_path,
                    state_store_generation=store_generation,
                    state_store_segment_id=snapshot_segment_id,
                )
        except Exception:
            logger.warning(
                "failed to restore effective RWKV state-store deltas; "
                "trying an earlier segment",
                exc_info=True,
            )

    valid_checkpoints: list[
        tuple[_RwkvStateCacheCheckpointEntry, RwkvHistoricalReviewInputs, int]
    ] = []
    for entry in checkpoint_entries:
        segment_id = _int_value(entry.get("segmentId"))
        identity = current_prefix_identities.get(entry["lastReviewId"])
        if (
            segment_id is None
            or segment_id <= 0
            or segment_id not in state_store_segment_chain
            or identity
            != _RwkvHistoryPrefixIdentity(
                last_review_id=entry["lastReviewId"],
                review_count=entry["reviewCount"],
                history_hash=entry["historyHash"],
            )
        ):
            continue
        try:
            checkpoint_history = _read_rwkv_state_cache_store_segment_history(
                store_path,
                store_generation,
                segment_id,
            )
            checkpoint_history = replace(
                checkpoint_history,
                ignored_review_ids=current_history.ignored_review_ids,
            )
        except Exception:
            logger.warning(
                "failed to validate RWKV state-store checkpoint: segment=%s",
                segment_id,
                exc_info=True,
            )
            continue
        if (
            checkpoint_history.last_review_id == entry["lastReviewId"]
            and checkpoint_history.review_count == entry["reviewCount"]
            and checkpoint_history.history_hash == entry["historyHash"]
            and checkpoint_history.replay_key == current_history.replay_key
        ):
            valid_checkpoints.append((entry, checkpoint_history, segment_id))

    candidates = list(valid_checkpoints)
    snapshot_identity = current_prefix_identities.get(snapshot_history.last_review_id)
    if snapshot_identity == _RwkvHistoryPrefixIdentity(
        last_review_id=snapshot_history.last_review_id,
        review_count=snapshot_history.review_count,
        history_hash=snapshot_history.history_hash,
    ):
        candidates.append(
            (
                cache_io._rwkv_state_cache_checkpoint_entry(
                    snapshot_history,
                    segment_id=snapshot_segment_id,
                ),
                snapshot_history,
                snapshot_segment_id,
            )
        )
    if not candidates:
        return None
    _selected_entry, selected_history, selected_segment_id = max(
        candidates,
        key=lambda candidate: candidate[1].review_count,
    )
    reusable_checkpoint_entries = tuple(
        entry
        for entry, checkpoint_history, _segment_id in valid_checkpoints
        if checkpoint_history.review_count <= selected_history.review_count
    )
    logger.info(
        "recovering RWKV state from delta-store checkpoint: last_review_id=%s "
        "review_count=%s available_checkpoints=%s",
        selected_history.last_review_id,
        selected_history.review_count,
        len(reusable_checkpoint_entries),
    )
    return RwkvStoredStateCache(
        metadata=metadata,
        snapshot=None,
        history=selected_history,
        pending_history=replay._rwkv_validated_history_suffix(
            current_history,
            selected_history,
        ),
        reusable_checkpoint_entries=reusable_checkpoint_entries,
        recovered_from_checkpoint=True,
        folded_delta_log=(
            folded_delta_log and selected_segment_id == snapshot_segment_id
        ),
        desired_checkpoint_review_counts=desired_checkpoint_review_counts,
        state_store_path=store_path,
        state_store_generation=store_generation,
        state_store_segment_id=selected_segment_id,
    )


def _read_unchanged_rwkv_state_cache_binary(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
) -> RwkvStoredStateCache | None:
    """Read the effective cache state after collection identity validation.

    The caller has matched either the collection marker or the canonical
    history fingerprint. The persisted files are still checked against the
    manifest before their state is accepted.
    """

    try:
        if metadata.get("storage") == constants._RWKV_STATE_CACHE_STORE_KIND:
            return _read_unchanged_rwkv_state_cache_store(
                backend=backend,
                cache_dir=cache_dir,
                metadata=metadata,
            )

        snapshot_path = cache_dir / constants._RWKV_STATE_CACHE_SNAPSHOT_FILE
        snapshot_metadata = _validate_rwkv_state_cache_snapshot_file(snapshot_path)
        if not cache_metadata._rwkv_state_cache_metadata_matches_manifest(
            snapshot_metadata,
            metadata,
        ):
            return None
        decoded_metadata, snapshot, snapshot_history = (
            _read_rwkv_state_cache_snapshot_file(snapshot_path)
        )
        if not cache_metadata._rwkv_state_cache_metadata_matches_manifest(
            decoded_metadata,
            metadata,
        ):
            return None
        snapshot_history = replace(
            snapshot_history,
            ignored_review_ids=cache_metadata._rwkv_state_cache_ignored_review_ids(
                metadata
            ),
        )
        history = _rwkv_effective_cached_history(
            cache_dir,
            metadata,
            snapshot_history,
        )
        if history is None:
            return None
        return RwkvStoredStateCache(
            metadata=metadata,
            snapshot=snapshot,
            history=history,
            pending_history=_rwkv_empty_history_suffix(history),
        )
    except Exception:
        logger.warning(
            "failed to read RWKV cache through validated-history fast path; "
            "falling back to canonical validation",
            exc_info=True,
        )
        return None


def _read_unchanged_rwkv_state_cache_store(
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
) -> RwkvStoredStateCache | None:
    if not callable(getattr(backend, "restore_state_cache_checkpoint", None)):
        return None
    store_generation = metadata.get("storeGeneration")
    snapshot_segment_id = _int_value(metadata.get("snapshotSegmentId"))
    if (
        not isinstance(store_generation, str)
        or not store_generation
        or snapshot_segment_id is None
        or snapshot_segment_id <= 0
    ):
        return None

    store_path = cache_dir / constants._RWKV_STATE_CACHE_STORE_FILE
    snapshot_history = _read_rwkv_state_cache_store_segment_history(
        store_path,
        store_generation,
        snapshot_segment_id,
    )
    cache_files._rwkv_state_cache_store_segment_chain(
        store_path,
        store_generation,
        snapshot_segment_id,
    )
    snapshot_history = replace(
        snapshot_history,
        ignored_review_ids=cache_metadata._rwkv_state_cache_ignored_review_ids(
            metadata
        ),
    )
    history = _rwkv_effective_cached_history(
        cache_dir,
        metadata,
        snapshot_history,
    )
    if history is None:
        return None
    return RwkvStoredStateCache(
        metadata=metadata,
        snapshot=None,
        history=history,
        pending_history=_rwkv_empty_history_suffix(history),
        state_store_path=store_path,
        state_store_generation=store_generation,
        state_store_segment_id=snapshot_segment_id,
    )


def _rwkv_effective_cached_history(
    cache_dir: Path,
    metadata: Mapping[str, object],
    snapshot_history: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs | None:
    if (
        snapshot_history.last_review_id
        != (_int_value(metadata.get("snapshotReviewId")) or 0)
        or snapshot_history.history_hash != metadata.get("snapshotHistoryHash")
        or snapshot_history.replay_key != metadata.get("replayKey")
    ):
        return None
    history = cache_metadata._rwkv_history_after_delta_reviews(
        snapshot_history,
        cache_files._read_rwkv_delta_records(
            cache_dir / constants._RWKV_STATE_CACHE_DELTAS_FILE,
            after_review_id=snapshot_history.last_review_id,
            until_review_id=_int_value(metadata.get("lastReviewId")) or 0,
        ),
    )
    if (
        history.last_review_id != (_int_value(metadata.get("lastReviewId")) or 0)
        or history.review_count != (_int_value(metadata.get("reviewCount")) or 0)
        or history.history_hash != metadata.get("historyHash")
    ):
        return None
    return history


def _rwkv_empty_history_suffix(
    history: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs:
    return replace(history, reviews=[], review_ids=[])


def _read_rwkv_state_cache_store_segment_history(
    path: Path,
    store_generation: str,
    segment_id: int,
) -> RwkvHistoricalReviewInputs:
    if not path.is_file():
        raise FileNotFoundError(path)
    with cache_files._rwkv_state_cache_connection(path) as connection:
        schema_version = connection.execute("pragma user_version").fetchone()
        if schema_version != (constants._RWKV_STATE_CACHE_STORE_SCHEMA_VERSION,):
            raise ValueError("unsupported RWKV state-cache store schema")
        generation_row = connection.execute(
            "select value from store_metadata where key = 'generation'"
        ).fetchone()
        if generation_row != (store_generation,):
            raise ValueError("RWKV state-cache store generation mismatch")
        row = connection.execute(
            """
select
  last_review_id,
  review_count,
  history_hash,
  replay_key,
  previous_review_ids,
  previous_intervals,
  review_counts
from segments
where id = ?
""",
            (segment_id,),
        ).fetchone()
    if row is None:
        raise ValueError("missing RWKV state-cache segment")
    (
        last_review_id,
        review_count,
        history_hash,
        replay_key,
        previous_review_ids,
        previous_intervals,
        review_counts,
    ) = row
    if (
        not isinstance(last_review_id, int)
        or not isinstance(review_count, int)
        or not _rwkv_history_hash_is_valid(history_hash)
        or not isinstance(replay_key, str)
        or not replay_key
        or not all(
            isinstance(value, bytes)
            for value in (
                previous_review_ids,
                previous_intervals,
                review_counts,
            )
        )
    ):
        raise ValueError("invalid RWKV state-cache segment metadata")
    return RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card=_decode_int_map_binary(previous_review_ids),
        previous_interval_days_by_card=_decode_int_map_binary(previous_intervals),
        review_count_by_card=_decode_int_map_binary(review_counts),
        last_review_id=last_review_id,
        review_count=review_count,
        history_hash=cast(str, history_hash),
        replay_key=replay_key,
    )


def _rwkv_state_cache_binary_location(
    reviewer: object,
) -> tuple[Path, dict[str, object]] | None:
    cache_dir = cache_metadata._rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None

    metadata = cache_metadata._read_rwkv_state_cache_metadata(reviewer)
    if (
        metadata is None
        or metadata.get("version") != constants._RWKV_STATE_CACHE_VERSION
    ):
        return None
    return cache_dir, metadata


def _read_rwkv_state_cache_legacy_json(
    reviewer: object,
) -> RwkvStoredStateCache | None:
    payload = _read_rwkv_state_cache_payload(reviewer)
    if payload is None:
        return None

    metadata = payload.get("metadata")
    if not isinstance(
        metadata, dict
    ) or not cache_metadata._rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
    ):
        return None

    try:
        return RwkvStoredStateCache(
            metadata={
                **metadata,
                "snapshotReviewId": metadata.get("lastReviewId"),
            },
            snapshot=_decode_rwkv_cache_snapshot(payload),
            history=RwkvHistoricalReviewInputs(
                reviews=[],
                review_ids=[],
                previous_review_id_by_card=_decode_int_map(
                    payload.get("previousReviewIdByCard")
                ),
                previous_interval_days_by_card=_decode_int_map(
                    payload.get("previousIntervalDaysByCard")
                ),
                review_count_by_card=_decode_int_map(payload.get("reviewCountByCard")),
                last_review_id=_int_value(metadata.get("lastReviewId")) or 0,
                review_count=_int_value(metadata.get("reviewCount")) or 0,
            ),
        )
    except Exception:
        logger.exception("failed to read legacy RWKV state cache")
        return None


def _read_rwkv_state_cache_payload(reviewer: object) -> dict[str, object] | None:
    cache_dir = cache_metadata._rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None

    path = cache_dir / constants._RWKV_STATE_CACHE_DATA_FILE
    try:
        return json.loads(gzip.decompress(path.read_bytes()).decode("utf8"))
    except FileNotFoundError:
        return None
    except Exception:
        logger.exception("failed to read RWKV state cache")
        return None


def _replay_rwkv_cache_reviews(
    backend: object,
    warm_up: object,
    reviews: Sequence[RwkvReviewInput],
    *,
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    is_current: Callable[[], bool],
) -> None:
    if isinstance(backend, RwkvStatefulReviewerBackend):
        started_at = time.monotonic()

        def progress_reporter(replay_progress: RwkvWarmUpProgress) -> None:
            backend_access._require_reviewer_backend_warmup_current(is_current)
            common._report_rwkv_review_replay_progress(
                progress,
                label=label,
                replay_progress=replay_progress,
                elapsed_seconds=time.monotonic() - started_at,
            )

        backend.warm_up(
            reviews,
            progress=progress_reporter,
        )
        return

    if callable(warm_up):
        backend_access._require_reviewer_backend_warmup_current(is_current)
        warm_up(reviews)
