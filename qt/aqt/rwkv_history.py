# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Adapt native full-history preparation to the desktop replay interface.

Rust owns filtering, routing, elapsed times, and history identity. The row
adapter in rwkv_history_rows also serves the native request encoder.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence, Set
from dataclasses import replace
from typing import TypedDict

from anki import scheduler_pb2
from anki.errors import Interrupted
from aqt.rwkv import common, presets, settings
from aqt.rwkv.contracts import RwkvFirstReviewElapsedSource
from aqt.rwkv_history_rows import (
    _RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS,
    NativeReviewInputs,
    review_input_from_row,
)
from aqt.rwkv_types import (
    RwkvHistoricalReviewInputs,
    RwkvReviewInput,
    RwkvStateCacheProgressCallback,
    RwkvWarmUpProgress,
)


class _HistorySelection(TypedDict):
    ignored_review_ids: Sequence[int]
    dynamic_preset_replay: bool
    stable_preset_ids: dict[str, int]
    first_review_uses_creation_by_config_id: dict[int, bool]


def history_selection(
    reviewer: object, ignored_review_ids: Sequence[int]
) -> _HistorySelection:
    """Shared by the flattened fingerprint RPC and nested history requests."""
    return _HistorySelection(
        ignored_review_ids=ignored_review_ids,
        dynamic_preset_replay=settings._rwkv_dynamic_preset_replay_enabled_for_collection(
            reviewer
        ),
        stable_preset_ids=presets._rwkv_history_stable_preset_ids(reviewer),
        first_review_uses_creation_by_config_id=presets._rwkv_first_review_uses_creation_by_config_id(
            reviewer
        ),
    )


def history_fingerprint_request(
    reviewer: object, ignored_review_ids: Set[int]
) -> scheduler_pb2.RwkvHistoricalReviewFingerprintRequest:
    """The canonical history selection the full replay uses."""
    return scheduler_pb2.RwkvHistoricalReviewFingerprintRequest(
        **history_selection(reviewer, sorted(ignored_review_ids))
    )


def _report_rwkv_review_input_prepare_progress(
    progress: RwkvStateCacheProgressCallback | None,
    *,
    processed: int,
    total: int,
    started_at: float,
) -> None:
    if progress is None:
        return

    replay_progress = RwkvWarmUpProgress(
        processed_reviews=processed,
        total_reviews=total,
    )
    common._report_rwkv_state_cache_progress(
        progress,
        common._rwkv_replay_progress_label(
            "Preparing RWKV review inputs",
            replay_progress,
            elapsed_seconds=time.monotonic() - started_at,
        ),
        min(processed, total),
        total,
    )


def full_review_inputs(
    reviewer: object,
    build: Callable[
        [scheduler_pb2.RwkvHistoricalReviewInputsRequest],
        scheduler_pb2.RwkvHistoricalReviewInputsResponse,
    ],
    *,
    replay_key: str,
    first_review_elapsed_source: RwkvFirstReviewElapsedSource,
    ignored_review_ids: Set[int],
    prepare_recovery_checkpoint: bool,
    progress: RwkvStateCacheProgressCallback | None,
    native_replay: bool = False,
    build_raw: Callable[[bytes], bytes] | None = None,
) -> RwkvHistoricalReviewInputs | None:
    started = time.monotonic()
    _report_rwkv_review_input_prepare_progress(
        progress, processed=0, total=0, started_at=started
    )
    elapsed_source = RwkvFirstReviewElapsedSource
    request = scheduler_pb2.RwkvHistoricalReviewInputsRequest(
        history=history_fingerprint_request(reviewer, ignored_review_ids),
        # An absent override selects each deck's policy; False explicitly
        # selects missing elapsed time for every first review.
        first_review_uses_creation=(
            None
            if first_review_elapsed_source == elapsed_source.DECK_CONFIG
            else first_review_elapsed_source == elapsed_source.CARD_CREATION
        ),
        recovery_checkpoint_max_age_millis=(
            _RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS
            if prepare_recovery_checkpoint
            else None
        ),
    )
    encoded = None
    try:
        if native_replay and build_raw is not None:
            encoded = build_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvHistoricalReviewInputsResponse.FromString(
                encoded
            )
        else:
            response = build(request)
    except Interrupted:
        raise
    except Exception:
        # Preparation is read-only, so retrying through the established Python
        # builder is safe when native preset resolution cannot handle the input.
        common.logger.warning(
            "Rust RWKV full history preparation failed; using Python replay builder",
            exc_info=True,
        )
        return None
    native_elapsed_ms = (time.monotonic() - started) * 1000
    reviews: Sequence[RwkvReviewInput] = (
        NativeReviewInputs(response.reviews, encoded=encoded)
        if native_replay
        else [review_input_from_row(row) for row in response.reviews]
    )
    review_ids = [row.review_id for row in response.reviews]

    def history(
        metadata: scheduler_pb2.RwkvHistoricalReviewMetadata,
    ) -> RwkvHistoricalReviewInputs:
        return RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            previous_review_id_by_card=dict(metadata.previous_review_id_by_card),
            previous_interval_days_by_card=dict(
                metadata.previous_interval_days_by_card
            ),
            review_count_by_card=dict(metadata.review_count_by_card),
            last_review_id=metadata.identity.last_review_id,
            review_count=metadata.identity.review_count,
            history_hash=metadata.identity.history_hash,
            replay_key=replay_key,
            ignored_review_ids=tuple(response.active_ignored_review_ids),
        )

    result = replace(history(response.metadata), reviews=reviews, review_ids=review_ids)
    if response.HasField("recovery_checkpoint"):
        # A checkpoint stores prefix metadata; its review rows are already in
        # result.reviews and must not be copied into a second replay history.
        checkpoint = history(response.recovery_checkpoint)
        result.prepared_checkpoint_histories[checkpoint.review_count] = checkpoint
    _report_rwkv_review_input_prepare_progress(
        progress, processed=len(reviews), total=len(reviews), started_at=started
    )
    common.logger.debug(
        "RWKV full historical review inputs built in Rust: reviews=%s "
        "native_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(reviews),
        native_elapsed_ms,
        (time.monotonic() - started) * 1000,
    )
    return result
