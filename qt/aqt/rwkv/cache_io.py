# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Persist and prune scheduler snapshots, checkpoints and deltas."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

from aqt.rwkv import cache_files, cache_metadata, common, constants, runtime_state
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    _RwkvStateCacheCheckpointEntry,
    _RwkvStateCacheWriteContext,
)
from aqt.rwkv_cache_codec import (
    _encode_rwkv_state_cache_history_maps,
    _int_value,
    _rwkv_empty_deltas_log,
    _rwkv_history_hash_after_review,
    _rwkv_history_hash_is_valid,
)
from aqt.rwkv_types import (
    _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
    RwkvBackendCacheSnapshot,
    RwkvHistoricalReviewInputs,
    RwkvReviewerBackend,
    RwkvStateCacheProgressCallback,
)


class _RwkvCheckpointHistoryCursor:
    def __init__(
        self,
        history: RwkvHistoricalReviewInputs,
        *,
        base_history: RwkvHistoricalReviewInputs | None = None,
    ) -> None:
        if base_history is not None and base_history.replay_key != history.replay_key:
            raise ValueError("RWKV checkpoint histories use different replay semantics")
        if (
            base_history is not None
            and base_history.ignored_review_ids != history.ignored_review_ids
        ):
            raise ValueError("RWKV checkpoint histories ignore different reviews")
        self._history = history
        self._processed_reviews = 0
        self._has_base_history = base_history is not None
        self._base_review_count = base_history.review_count if base_history else 0
        self._previous_ids = (
            dict(base_history.previous_review_id_by_card) if base_history else {}
        )
        self._previous_intervals = (
            dict(base_history.previous_interval_days_by_card) if base_history else {}
        )
        self._review_counts = (
            dict(base_history.review_count_by_card) if base_history else {}
        )
        self._history_hash = (
            base_history.history_hash
            if base_history
            else _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
        )

    def advance(self, review_count: int) -> RwkvHistoricalReviewInputs:
        if not self._processed_reviews < review_count <= len(self._history.reviews):
            raise ValueError("invalid RWKV history checkpoint review count")

        if not self._has_base_history:
            if prepared := self._history.prepared_checkpoint_histories.get(
                review_count
            ):
                self._processed_reviews = review_count
                self._previous_ids = dict(prepared.previous_review_id_by_card)
                self._previous_intervals = dict(prepared.previous_interval_days_by_card)
                self._review_counts = dict(prepared.review_count_by_card)
                self._history_hash = prepared.history_hash
                return prepared
            if review_count == len(self._history.reviews):
                self._processed_reviews = review_count
                return replace(
                    self._history,
                    reviews=[],
                    review_ids=[],
                    prepared_checkpoint_histories={},
                )

        for index in range(self._processed_reviews, review_count):
            review_id = self._history.review_ids[index]
            review = self._history.reviews[index]
            card_id = review.identity.card_id
            self._previous_ids[card_id] = review_id
            if review.interval_days is not None:
                self._previous_intervals[card_id] = review.interval_days
            self._review_counts[card_id] = self._review_counts.get(card_id, 0) + 1
            self._history_hash = _rwkv_history_hash_after_review(
                self._history_hash,
                review_id,
                review,
            )

        self._processed_reviews = review_count
        return RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            # The checkpoint writer consumes these mappings synchronously before
            # the cursor advances again, so retaining copies is unnecessary.
            previous_review_id_by_card=self._previous_ids,
            previous_interval_days_by_card=self._previous_intervals,
            review_count_by_card=self._review_counts,
            last_review_id=self._history.review_ids[review_count - 1],
            review_count=self._base_review_count + review_count,
            deck_id=self._history.deck_id,
            history_hash=self._history_hash,
            replay_key=self._history.replay_key,
            ignored_review_ids=self._history.ignored_review_ids,
        )


class _RwkvStateCacheCheckpointWriter:
    def __init__(
        self,
        reviewer: object,
        history: RwkvHistoricalReviewInputs,
        review_counts: Sequence[int],
        *,
        full_review_counts: Sequence[int] = (),
        base_history: RwkvHistoricalReviewInputs | None = None,
        state_store_path: Path | None = None,
        state_store_generation: str | None = None,
        parent_segment_id: int | None = None,
    ) -> None:
        self._reviewer = reviewer
        self._remaining_review_counts = set(review_counts)
        self._full_review_counts = set(full_review_counts)
        if not self._full_review_counts <= self._remaining_review_counts:
            raise ValueError("full RWKV checkpoints must be snapshot endpoints")
        self._history_cursor = (
            _RwkvCheckpointHistoryCursor(
                history,
                base_history=base_history,
            )
            if self._remaining_review_counts
            else None
        )
        self._entries: dict[int, _RwkvStateCacheCheckpointEntry] = {}
        if not self._remaining_review_counts:
            self.context = None
        elif (
            state_store_path is None
            and state_store_generation is None
            and parent_segment_id is None
        ):
            self.context = _rwkv_state_cache_write_context(reviewer)
        else:
            self.context = _rwkv_state_cache_write_context(
                reviewer,
                state_store_path=state_store_path,
                state_store_generation=state_store_generation,
                parent_segment_id=parent_segment_id,
            )

    @property
    def entries(self) -> list[_RwkvStateCacheCheckpointEntry]:
        return [self._entries[review_id] for review_id in sorted(self._entries)]

    def __call__(
        self,
        review_count: int,
        snapshot: RwkvBackendCacheSnapshot,
    ) -> None:
        history = self._history_at(review_count)
        if self.context is None:
            return
        entry = _write_rwkv_state_cache_checkpoint(
            self._reviewer,
            self.context,
            history,
            snapshot,
        )
        self._store_entry(entry)

    def write_runtime_snapshot(
        self,
        review_count: int,
        append_snapshot: Callable[[Path], None],
    ) -> None:
        history = self._history_at(review_count)
        if self.context is None:
            return
        entry = _write_rwkv_state_cache_checkpoint_from_runtime(
            self._reviewer,
            self.context,
            history,
            append_snapshot,
        )
        self._store_entry(entry)

    def write_runtime_checkpoint(
        self,
        review_count: int,
        write_checkpoint: Callable[..., int],
    ) -> None:
        history = self._history_at(review_count)
        if self.context is None:
            return
        entry = _write_rwkv_state_cache_store_checkpoint(
            self.context,
            history,
            write_checkpoint,
            full=review_count in self._full_review_counts,
        )
        self._store_entry(entry)

    def _history_at(self, review_count: int) -> RwkvHistoricalReviewInputs:
        if review_count not in self._remaining_review_counts:
            raise ValueError("unexpected RWKV state checkpoint review count")
        self._remaining_review_counts.remove(review_count)
        if self._history_cursor is None:
            raise ValueError("RWKV state checkpoint history is unavailable")
        return self._history_cursor.advance(review_count)

    def _store_entry(
        self,
        entry: _RwkvStateCacheCheckpointEntry | None,
    ) -> None:
        if entry is not None:
            self._entries[entry["lastReviewId"]] = entry


def _rwkv_state_cache_write_context(
    reviewer: object,
    *,
    state_store_path: Path | None = None,
    state_store_generation: str | None = None,
    parent_segment_id: int | None = None,
) -> _RwkvStateCacheWriteContext | None:
    cache_dir = cache_metadata._rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    return _RwkvStateCacheWriteContext(
        cache_dir=cache_dir,
        metadata_base=cache_metadata._rwkv_state_cache_metadata_base(reviewer),
        state_store_path=state_store_path,
        state_store_generation=state_store_generation,
        state_store_head_segment_id=parent_segment_id,
    )


def _rwkv_state_cache_checkpoint_entry(
    history: RwkvHistoricalReviewInputs,
    *,
    segment_id: int | None = None,
) -> _RwkvStateCacheCheckpointEntry:
    entry: _RwkvStateCacheCheckpointEntry = {
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
    }
    if segment_id is not None:
        entry["segmentId"] = segment_id
    return entry


def _write_rwkv_state_cache_store_checkpoint(
    context: _RwkvStateCacheWriteContext,
    history: RwkvHistoricalReviewInputs,
    write_checkpoint: Callable[..., int],
    *,
    full: bool,
) -> _RwkvStateCacheCheckpointEntry:
    _prepare_rwkv_state_cache_store_context(context)
    if context.state_store_path is None or context.state_store_generation is None:
        raise ValueError("RWKV state-cache store context is unavailable")
    started_at = time.monotonic()
    size_before = (
        context.state_store_path.stat().st_size
        if context.state_store_path.exists()
        else 0
    )
    parent_segment_id = None if full else context.state_store_head_segment_id
    segment_id = write_checkpoint(
        context.state_store_path,
        context.state_store_generation,
        parent_segment_id,
        history.last_review_id,
        history.review_count,
        history.history_hash,
        history.replay_key,
        *_encode_rwkv_state_cache_history_maps(history),
        full,
        not context.state_store_temporary,
    )
    context.state_store_head_segment_id = segment_id
    size_after = context.state_store_path.stat().st_size
    logger.debug(
        "saved RWKV delta state checkpoint: reviews=%s last_review_id=%s "
        "segment=%s parent=%s bytes_delta=%s elapsed_ms=%.1f",
        history.review_count,
        history.last_review_id,
        segment_id,
        parent_segment_id,
        max(0, size_after - size_before),
        (time.monotonic() - started_at) * 1000,
    )
    return _rwkv_state_cache_checkpoint_entry(history, segment_id=segment_id)


def _prepare_rwkv_state_cache_store_context(
    context: _RwkvStateCacheWriteContext,
) -> None:
    if context.state_store_path is not None:
        if not context.state_store_generation:
            raise ValueError("missing RWKV state-cache store generation")
        return
    store_path = context.cache_dir / constants._RWKV_STATE_CACHE_STORE_TEMP_FILE
    cache_files._remove_rwkv_state_cache_store_files(store_path)
    context.state_store_path = store_path
    context.state_store_generation = os.urandom(16).hex()
    context.state_store_temporary = True


def _write_rwkv_state_cache_checkpoint(
    reviewer: object,
    context: _RwkvStateCacheWriteContext,
    history: RwkvHistoricalReviewInputs,
    snapshot: RwkvBackendCacheSnapshot,
) -> _RwkvStateCacheCheckpointEntry | None:
    try:
        metadata = cache_metadata._rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
            base_metadata=context.metadata_base,
        )
        checkpoint_path = cache_metadata._rwkv_state_cache_checkpoint_path(
            context.cache_dir,
            history.last_review_id,
        )
        cache_files._atomic_write_rwkv_state_cache_snapshot(
            checkpoint_path,
            metadata=metadata,
            snapshot=snapshot,
            history=history,
        )
        return _rwkv_state_cache_checkpoint_entry(history)
    except Exception:
        logger.exception(
            "failed to save RWKV state checkpoint: last_review_id=%s",
            history.last_review_id,
        )
        return None


def _write_rwkv_state_cache_checkpoint_from_runtime(
    reviewer: object,
    context: _RwkvStateCacheWriteContext,
    history: RwkvHistoricalReviewInputs,
    append_snapshot: Callable[[Path], None],
) -> _RwkvStateCacheCheckpointEntry | None:
    try:
        metadata = cache_metadata._rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
            base_metadata=context.metadata_base,
        )
        checkpoint_path = cache_metadata._rwkv_state_cache_checkpoint_path(
            context.cache_dir,
            history.last_review_id,
        )
        cache_files._atomic_write_rwkv_state_cache_snapshot_from_runtime(
            checkpoint_path,
            metadata=metadata,
            append_snapshot=append_snapshot,
            history=history,
        )
        return _rwkv_state_cache_checkpoint_entry(history)
    except Exception:
        logger.exception(
            "failed to save RWKV state checkpoint from resident runtime: "
            "last_review_id=%s",
            history.last_review_id,
        )
        return None


def _remove_legacy_rwkv_state_cache_files(cache_dir: Path) -> None:
    for filename in constants._RWKV_STATE_CACHE_LEGACY_DATA_FILES:
        try:
            (cache_dir / filename).unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "failed to remove legacy RWKV state cache: path=%s",
                cache_dir / filename,
                exc_info=True,
            )


def _remove_legacy_rwkv_state_cache_checkpoint_files(cache_dir: Path) -> None:
    for checkpoint_path in cache_dir.glob(
        f"{constants._RWKV_STATE_CACHE_CHECKPOINT_PREFIX}*{constants._RWKV_STATE_CACHE_CHECKPOINT_SUFFIX}"
    ):
        try:
            checkpoint_path.unlink()
        except OSError:
            logger.warning(
                "failed to remove legacy RWKV state checkpoint: path=%s",
                checkpoint_path,
                exc_info=True,
            )


def _save_reviewer_backend_cache(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    backend: RwkvReviewerBackend | None = None,
    checkpoint_entries: Sequence[_RwkvStateCacheCheckpointEntry] = (),
    write_context: _RwkvStateCacheWriteContext | None = None,
) -> Exception | None:
    if history.deck_id is not None:
        _log_scoped_rwkv_state_cache_write_skip("save", history)
        return None

    if backend is None:
        with runtime_state._reviewer_backend_state_lock:
            backend = runtime_state._reviewer_backend
    cache_snapshot = getattr(backend, "cache_snapshot", None)
    append_snapshot = getattr(backend, "append_cache_snapshot_binary", None)
    supports_streaming = getattr(backend, "supports_streaming_cache_snapshot", None)
    stream_snapshot = (
        callable(append_snapshot)
        and callable(supports_streaming)
        and supports_streaming()
    )
    if not stream_snapshot and not callable(cache_snapshot):
        return None

    context = write_context or _rwkv_state_cache_write_context(reviewer)
    if context is None:
        return None
    cache_dir = context.cache_dir

    try:
        supports_delta_state_store_fn = getattr(
            backend,
            "supports_delta_state_store",
            None,
        )
        supports_delta_state_store = (
            callable(supports_delta_state_store_fn) and supports_delta_state_store_fn()
        )
        if context.state_store_head_segment_id is not None or (
            supports_delta_state_store
            and callable(getattr(backend, "write_state_cache_checkpoint", None))
        ):
            _save_reviewer_backend_state_store(
                reviewer,
                history,
                backend=backend,
                checkpoint_entries=checkpoint_entries,
                context=context,
            )
            return None

        entries_by_review_id = {
            entry["lastReviewId"]: entry
            for entry in checkpoint_entries
            if 0 < entry["lastReviewId"] < history.last_review_id
        }
        retained_checkpoint_entries = [
            entries_by_review_id[review_id]
            for review_id in sorted(entries_by_review_id)
        ]
        metadata = cache_metadata._rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
            checkpoint_entries=retained_checkpoint_entries,
            base_metadata=context.metadata_base,
        )
        snapshot_path = cache_dir / constants._RWKV_STATE_CACHE_SNAPSHOT_FILE
        if stream_snapshot:
            cache_files._atomic_write_rwkv_state_cache_snapshot_from_runtime(
                snapshot_path,
                metadata=metadata,
                append_snapshot=cast(Callable[[Path], None], append_snapshot),
                history=history,
            )
        else:
            snapshot = cast(Callable[[], RwkvBackendCacheSnapshot], cache_snapshot)()
            cache_files._atomic_write_rwkv_state_cache_snapshot(
                snapshot_path,
                metadata=metadata,
                snapshot=snapshot,
                history=history,
            )
        retained_checkpoint_paths = {
            cache_metadata._rwkv_state_cache_checkpoint_path(
                cache_dir,
                entry["lastReviewId"],
            )
            for entry in retained_checkpoint_entries
        }
        for checkpoint_path in cache_dir.glob(
            f"{constants._RWKV_STATE_CACHE_CHECKPOINT_PREFIX}*"
            f"{constants._RWKV_STATE_CACHE_CHECKPOINT_SUFFIX}"
        ):
            if checkpoint_path not in retained_checkpoint_paths:
                checkpoint_path.unlink()
        cache_files._atomic_write(
            cache_dir / constants._RWKV_STATE_CACHE_DELTAS_FILE,
            _rwkv_empty_deltas_log(),
        )
        cache_files._atomic_write(
            cache_dir / constants._RWKV_STATE_CACHE_META_FILE,
            json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf8"),
        )
        _remove_legacy_rwkv_state_cache_files(cache_dir)
        logger.debug(
            "saved RWKV state cache snapshot: reviews=%s last_review_id=%s "
            "checkpoints=%s bytes=%s",
            history.review_count,
            history.last_review_id,
            len(retained_checkpoint_entries),
            snapshot_path.stat().st_size,
        )
    except Exception as error:
        logger.exception("failed to save RWKV state cache")
        return error
    return None


def _save_reviewer_backend_state_store(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    backend: RwkvReviewerBackend,
    checkpoint_entries: Sequence[_RwkvStateCacheCheckpointEntry],
    context: _RwkvStateCacheWriteContext,
) -> None:
    write_checkpoint = getattr(backend, "write_state_cache_checkpoint", None)
    if context.state_store_head_segment_id is None:
        if not callable(write_checkpoint):
            raise TypeError("RWKV state-cache store writer is unavailable")
        _prepare_rwkv_state_cache_store_context(context)
        if context.state_store_path is None or context.state_store_generation is None:
            raise ValueError("RWKV state-cache store context is unavailable")
        context.state_store_head_segment_id = write_checkpoint(
            context.state_store_path,
            context.state_store_generation,
            None,
            history,
            full=True,
            durable=not context.state_store_temporary,
        )

    _finish_rwkv_state_cache_checkpoint_writes(backend)
    snapshot_segment_id = context.state_store_head_segment_id
    if snapshot_segment_id is None or context.state_store_generation is None:
        raise ValueError("missing RWKV state-cache head segment")
    entries_by_review_id = {
        entry["lastReviewId"]: entry
        for entry in checkpoint_entries
        if 0 < entry["lastReviewId"] < history.last_review_id
        and _int_value(entry.get("segmentId")) is not None
    }
    retained_checkpoint_entries = [
        entries_by_review_id[review_id] for review_id in sorted(entries_by_review_id)
    ]
    metadata = cache_metadata._rwkv_state_cache_metadata(
        reviewer,
        history,
        snapshot_review_id=history.last_review_id,
        checkpoint_entries=retained_checkpoint_entries,
        base_metadata=context.metadata_base,
        state_store_generation=context.state_store_generation,
        snapshot_segment_id=snapshot_segment_id,
    )
    store_path = context.state_store_path
    if store_path is None:
        raise ValueError("missing RWKV state-cache store path")
    live_store_path = context.cache_dir / constants._RWKV_STATE_CACHE_STORE_FILE
    if context.state_store_temporary:
        cache_files._remove_rwkv_state_cache_store_sidecar_files(live_store_path)
        cache_files._replace_rwkv_state_cache_file(store_path, live_store_path)
        context.state_store_path = live_store_path
        context.state_store_temporary = False
    elif store_path != live_store_path:
        raise ValueError("unexpected RWKV state-cache store path")
    cache_files._atomic_write(
        context.cache_dir / constants._RWKV_STATE_CACHE_DELTAS_FILE,
        _rwkv_empty_deltas_log(),
    )
    cache_files._atomic_write(
        context.cache_dir / constants._RWKV_STATE_CACHE_META_FILE,
        json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf8"),
    )
    (context.cache_dir / constants._RWKV_STATE_CACHE_SNAPSHOT_FILE).unlink(
        missing_ok=True
    )
    _remove_legacy_rwkv_state_cache_files(context.cache_dir)
    _remove_legacy_rwkv_state_cache_checkpoint_files(context.cache_dir)
    try:
        _prune_rwkv_state_cache_store(
            live_store_path,
            context.state_store_generation,
            snapshot_segment_id,
        )
    except Exception:
        logger.warning(
            "failed to prune obsolete RWKV state-cache branches",
            exc_info=True,
        )
    logger.debug(
        "saved RWKV delta state store: reviews=%s last_review_id=%s "
        "checkpoints=%s segments_head=%s bytes=%s",
        history.review_count,
        history.last_review_id,
        len(retained_checkpoint_entries),
        snapshot_segment_id,
        live_store_path.stat().st_size,
    )


def _finish_rwkv_state_cache_checkpoint_writes(backend: object) -> None:
    finish = getattr(backend, "finish_state_cache_checkpoints", None)
    if callable(finish):
        finish()


def _finish_rwkv_state_cache_checkpoint_writes_safely(backend: object) -> None:
    try:
        _finish_rwkv_state_cache_checkpoint_writes(backend)
    except Exception:
        logger.warning(
            "failed to close RWKV state-cache checkpoint writer",
            exc_info=True,
        )


def _prune_rwkv_state_cache_store(
    path: Path,
    store_generation: str,
    head_segment_id: int,
) -> int:
    """Delete segments outside the head's parent chain; return how many."""
    reachable_segment_ids = cache_files._rwkv_state_cache_store_segment_chain(
        path,
        store_generation,
        head_segment_id,
    )
    placeholders = ",".join("?" for _ in reachable_segment_ids)
    with cache_files._rwkv_state_cache_connection(path) as connection:
        (unreachable_segments,) = connection.execute(
            f"select count(*) from segments where id not in ({placeholders})",
            reachable_segment_ids,
        ).fetchone()
        (unreachable_chunks,) = connection.execute(
            "select count(*) from segment_state_chunks "
            f"where segment_id not in ({placeholders})",
            reachable_segment_ids,
        ).fetchone()
        if not unreachable_segments and not unreachable_chunks:
            return 0
        connection.execute(
            f"delete from segment_state_chunks where segment_id not in ({placeholders})",
            reachable_segment_ids,
        )
        connection.execute(
            f"delete from segments where id not in ({placeholders})",
            reachable_segment_ids,
        )
    return int(unreachable_segments)


def _remove_unreachable_rwkv_state_cache_segments(
    path: Path | None,
    store_generation: str | None,
    head_segment_id: int | None,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> None:
    """Remove store segments the manifest cannot reach and reclaim their space.

    Earlier versions wrote a delta segment on every incremental restore without
    adopting it, so existing stores can hold many unreachable segments. This is
    best-effort: the restored state never depends on those segments.
    """
    if path is None or store_generation is None or head_segment_id is None:
        return
    try:
        removed_segments = _prune_rwkv_state_cache_store(
            path,
            store_generation,
            head_segment_id,
        )
        if not removed_segments:
            return
        free_bytes = _rwkv_state_cache_store_free_bytes(path)
        logger.info(
            "removed unreachable RWKV state-cache segments: segments=%s free_bytes=%s",
            removed_segments,
            free_bytes,
        )
        if free_bytes >= constants._RWKV_STATE_CACHE_COMPACT_MIN_FREE_BYTES:
            common._report_rwkv_state_cache_progress(
                progress,
                "Compacting RWKV state cache...",
            )
            started_at = time.monotonic()
            size_before = path.stat().st_size
            _compact_rwkv_state_cache_store(path)
            logger.info(
                "compacted RWKV state-cache store: bytes_before=%s bytes_after=%s "
                "elapsed_ms=%.1f",
                size_before,
                path.stat().st_size,
                (time.monotonic() - started_at) * 1000,
            )
    except Exception:
        logger.warning(
            "failed to remove unreachable RWKV state-cache segments",
            exc_info=True,
        )


def _rwkv_state_cache_store_free_bytes(path: Path) -> int:
    with cache_files._rwkv_state_cache_connection(path) as connection:
        (page_size,) = connection.execute("pragma page_size").fetchone()
        (free_pages,) = connection.execute("pragma freelist_count").fetchone()
    return int(page_size) * int(free_pages)


def _compact_rwkv_state_cache_store(path: Path) -> None:
    compacted_path = path.with_name(constants._RWKV_STATE_CACHE_STORE_COMPACT_FILE)
    cache_files._remove_rwkv_state_cache_store_files(compacted_path)
    try:
        connection = sqlite3.connect(path)
        try:
            connection.execute("vacuum into ?", (str(compacted_path),))
        finally:
            connection.close()
        # VACUUM INTO does not sync its output before the replacement.
        with compacted_path.open("r+b") as file:
            os.fsync(file.fileno())
        cache_files._replace_rwkv_state_cache_file(compacted_path, path)
    finally:
        cache_files._remove_rwkv_state_cache_store_files(compacted_path)


def _append_rwkv_state_cache_deltas(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    snapshot_review_id: int,
) -> None:
    if history.deck_id is not None:
        _log_scoped_rwkv_state_cache_write_skip("append deltas", history)
        return

    cache_dir = cache_metadata._rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        existing_metadata = cache_metadata._read_rwkv_state_cache_metadata(reviewer)
        snapshot_history_hash = (
            existing_metadata.get("snapshotHistoryHash")
            if isinstance(existing_metadata, dict)
            else None
        )
        if not _rwkv_history_hash_is_valid(snapshot_history_hash):
            raise ValueError("missing RWKV snapshot history identity")
        delta_path = cache_dir / constants._RWKV_STATE_CACHE_DELTAS_FILE
        cache_files._append_rwkv_delta_records(
            delta_path, history.review_ids, history.reviews
        )
        metadata = cache_metadata._rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=snapshot_review_id,
            snapshot_history_hash=cast(str, snapshot_history_hash),
            checkpoint_entries=cache_metadata._rwkv_state_cache_checkpoint_entries(
                existing_metadata,
            ),
            state_store_generation=(
                cast(str, existing_metadata.get("storeGeneration"))
                if existing_metadata.get("storage")
                == constants._RWKV_STATE_CACHE_STORE_KIND
                and isinstance(existing_metadata.get("storeGeneration"), str)
                else None
            ),
            snapshot_segment_id=(
                _int_value(existing_metadata.get("snapshotSegmentId"))
                if existing_metadata.get("storage")
                == constants._RWKV_STATE_CACHE_STORE_KIND
                else None
            ),
        )
        cache_files._atomic_write(
            cache_dir / constants._RWKV_STATE_CACHE_META_FILE,
            json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf8"),
        )
        logger.debug(
            "appended RWKV state cache deltas: reviews=%s last_review_id=%s",
            len(history.reviews),
            history.last_review_id,
        )
    except Exception:
        logger.exception("failed to append RWKV state cache deltas")


def _log_scoped_rwkv_state_cache_write_skip(
    action: str,
    history: RwkvHistoricalReviewInputs,
) -> None:
    logger.warning(
        "refusing to %s scoped RWKV state cache history: deck_id=%s reviews=%s "
        "last_review_id=%s review_count=%s",
        action,
        history.deck_id,
        len(history.reviews),
        history.last_review_id,
        history.review_count,
    )
