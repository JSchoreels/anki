# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Compute and apply review card rescheduling plans."""

from __future__ import annotations

import time
from collections.abc import Sequence
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, cast

from anki import collection_pb2, scheduler_pb2
from anki.consts import CARD_TYPE_REV, QUEUE_TYPE_REV
from aqt.qt import QWidget
from aqt.rwkv import (
    backend_access,
    common,
    constants,
    graph_inputs,
    input_batches,
    mutations,
    prediction_batches,
    presets,
    queue_context,
    runtime_state,
    scheduling_states,
    settings,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewInputBatchBuild,
    RwkvReviewRescheduleItem,
    RwkvReviewRescheduleResult,
    _ReviewerBackendPredictionAborted,
    _ReviewerBackendPredictionStateToken,
)
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import (
    RwkvReviewCandidate,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvStateCacheProgressCallback,
)


def reschedule_rwkv_review_cards_with_progress(
    mw: object,
    *,
    deck_id: int | None = None,
) -> None:
    """Reschedule RWKV-enabled review cards and persist current RWKV S90."""

    from aqt.operations import on_op_finished
    from aqt.utils import tooltip

    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        result = reschedule_rwkv_review_cards(mw, deck_id=deck_id)
        if result.changes is not None:
            on_op_finished(cast(Any, mw), cast(Any, result.changes), None)
        return

    from aqt.operations import CollectionSession

    operation = CollectionSession(cast(Any, mw))

    def start_reschedule() -> None:
        if not operation.is_current():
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
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            common._run_on_main(mw, update)

        def reschedule() -> RwkvReviewRescheduleResult:
            return reschedule_rwkv_review_cards(
                mw,
                deck_id=deck_id,
                progress=progress,
            )

        def done(future: Future[RwkvReviewRescheduleResult]) -> None:
            try:
                result = future.result()
            except Exception:
                logger.exception("RWKV review reschedule failed")
                tooltip("RWKV reschedule failed.", parent=parent)
                return

            elapsed_ms = (time.monotonic() - start) * 1000
            if result.changes is not None:
                on_op_finished(cast(Any, mw), cast(Any, result.changes), None)
            if result.built:
                tooltip(
                    f"RWKV rescheduled {result.updated} cards.",
                    parent=parent,
                )
                logger.debug(
                    "RWKV review reschedule finished: predicted=%s updated=%s "
                    "elapsed_ms=%.1f",
                    result.predicted,
                    result.updated,
                    elapsed_ms,
                )
            else:
                tooltip("RWKV reschedule could not be started.", parent=parent)

        operation.with_progress(
            reschedule,
            done,
            parent=parent,
            label="Preparing RWKV reschedule...",
            immediate=True,
            uses_collection=True,
            title="RWKV Reschedule",
        )

    common._run_on_main(mw, start_reschedule)


def reschedule_rwkv_review_cards(
    mw: object,
    *,
    deck_id: int | None = None,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> RwkvReviewRescheduleResult:
    """Compute current RWKV intervals/S90s and apply them to review cards."""

    common._report_rwkv_state_cache_progress(
        progress,
        "Preparing RWKV state...",
    )
    if not warmup.warm_up_rwkv_state(mw, progress=progress):
        return RwkvReviewRescheduleResult(built=False, changes=None)

    reviewer = SimpleNamespace(mw=mw)
    with runtime_state._reviewer_backend_state_lock:
        backend = runtime_state._reviewer_backend
    state_token = backend_access._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    if state_token is None:
        return RwkvReviewRescheduleResult(built=False, changes=None)

    items: list[RwkvReviewRescheduleItem] | None = None
    if deck_id is not None:
        try:
            items = _rwkv_review_reschedule_items_for_deck(
                reviewer,
                deck_id,
                progress=progress,
                state_token=state_token,
            )
        except _ReviewerBackendPredictionAborted:
            return RwkvReviewRescheduleResult(built=False, changes=None)

    if items is None:
        if not backend_access._reviewer_backend_prediction_state_token_is_current(
            state_token
        ):
            return RwkvReviewRescheduleResult(built=False, changes=None)
        common._report_rwkv_state_cache_progress(
            progress,
            "Finding RWKV review cards...",
        )
        card_ids = _rwkv_review_reschedule_card_ids(mw, deck_id=deck_id)
        if not card_ids:
            return RwkvReviewRescheduleResult(built=True, changes=None)

        try:
            items = _rwkv_review_reschedule_items(
                reviewer,
                card_ids,
                progress=progress,
                state_token=state_token,
            )
        except _ReviewerBackendPredictionAborted:
            return RwkvReviewRescheduleResult(built=False, changes=None)
        if items is None:
            return RwkvReviewRescheduleResult(built=False, changes=None)
    if not items:
        return RwkvReviewRescheduleResult(
            built=backend_access._reviewer_backend_prediction_state_token_is_current(
                state_token
            ),
            changes=None,
        )

    common._report_rwkv_state_cache_progress(
        progress,
        "Saving RWKV reschedule...",
        len(items),
        len(items),
    )
    changes = _apply_rwkv_review_reschedule_if_current(
        mw,
        items,
        state_token=state_token,
    )
    if changes is None:
        logger.debug("RWKV review reschedule discarded after backend state change")
        return RwkvReviewRescheduleResult(built=False, changes=None)
    updated = getattr(changes, "count", 0)
    return RwkvReviewRescheduleResult(
        built=True,
        changes=getattr(changes, "changes", None),
        predicted=len(items),
        updated=updated if isinstance(updated, int) else 0,
    )


def _rwkv_review_reschedule_card_ids(
    mw: object,
    *,
    deck_id: int | None = None,
) -> list[int]:
    if deck_id is not None:
        return queue_context._review_card_ids_in_deck_tree(
            SimpleNamespace(mw=mw), deck_id
        )

    col = getattr(mw, "col", None)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return []

    try:
        rows = list_rows(
            """
select id
from cards
where type = ?
  and queue = ?
""",
            int(CARD_TYPE_REV),
            int(QUEUE_TYPE_REV),
        )
    except Exception:
        logger.debug("failed to load RWKV reschedule card ids")
        return []

    return [card_id for card_id in rows if isinstance(card_id, int)]


def _rwkv_review_reschedule_items_for_deck(
    reviewer: object,
    deck_id: int,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[RwkvReviewRescheduleItem] | None:
    if not prediction_batches._reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    ):
        return None

    common._report_rwkv_state_cache_progress(
        progress,
        "Finding RWKV review cards...",
    )
    input_build = input_batches._rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        include_new_cards=False,
    )
    if input_build is None:
        return None

    input_build = settings._rwkv_curve_enabled_input_build(reviewer, input_build)
    input_build = queue_context._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    total_inputs = sum(
        len(inputs) for inputs in input_build.inputs_by_batch_size.values()
    )
    if not total_inputs:
        logger.debug(
            "RWKV review reschedule deck inputs loaded: deck_id=%s searched=%s "
            "loaded=%s with_state=%s enabled=%s items=0",
            deck_id,
            input_build.searched_rows,
            input_build.parsed_cards,
            input_build.cards_with_state,
            input_build.eligible_cards,
        )
        return []

    items: list[RwkvReviewRescheduleItem] = []
    processed_inputs = 0
    start = time.monotonic()
    for inputs_by_card_id in input_build.inputs_by_batch_size.values():
        for batch in common._chunks(
            inputs_by_card_id,
            constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        ):
            if state_token is None:
                predictions = prediction_batches._rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                )
            else:
                predictions = prediction_batches._rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                    state_token=state_token,
                )
            if predictions is None:
                return None

            items.extend(
                _rwkv_review_reschedule_items_from_input_predictions(
                    batch,
                    predictions,
                )
            )
            processed_inputs += len(batch)
            common._report_rwkv_state_cache_progress(
                progress,
                "Predicting RWKV reschedule intervals...",
                processed_inputs,
                total_inputs,
            )

    logger.debug(
        "RWKV review reschedule deck inputs predicted: deck_id=%s searched=%s "
        "loaded=%s with_state=%s enabled=%s inputs=%s items=%s deck_configs=%s "
        "batch_size=%s load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "elapsed_ms=%.1f",
        deck_id,
        input_build.searched_rows,
        input_build.parsed_cards,
        input_build.cards_with_state,
        input_build.eligible_cards,
        total_inputs,
        len(items),
        input_build.deck_configs,
        constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return items


def _rwkv_review_reschedule_items(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[RwkvReviewRescheduleItem] | None:
    timing = common._timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return []

    if prediction_batches._reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    ):
        input_build = input_batches._rwkv_review_input_batches_for_ids(
            reviewer=reviewer,
            card_ids=card_ids,
            timing=timing,
            reason="RWKV reschedule",
            include_suspended_review=False,
            supported_state_filter=True,
            batch_size_override=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
            use_enabled_deck_filter=True,
        )
        if input_build is not None:
            input_build = settings._rwkv_curve_enabled_input_build(
                reviewer, input_build
            )
            input_build = (
                queue_context._resolve_dynamic_desired_retentions_for_input_build(
                    reviewer,
                    input_build,
                )
            )
            return _rwkv_review_reschedule_items_from_input_build(
                input_build,
                progress=progress,
                state_token=state_token,
            )

    items: list[RwkvReviewRescheduleItem] = []
    processed_cards = 0
    total_cards = len(card_ids)
    for chunk in common._chunks(list(card_ids), 5000):
        deck_configs: dict[int, dict[str, object] | None] = {}
        candidates: list[RwkvReviewCandidate] = []
        elapsed_days_by_card_id: dict[int, int] = {}
        preset_ids_by_card = presets._resolved_fsrs_preset_ids(reviewer, chunk)
        loaded_cards = graph_inputs._rwkv_cards_for_ids(
            reviewer,
            chunk,
            reason="RWKV reschedule",
        )

        for card in loaded_cards:
            states = graph_inputs._stats_graph_scheduling_states(card, timing)
            if states is None:
                continue
            current = states.current
            if (
                current.WhichOneof("kind") != "normal"
                or current.normal.WhichOneof("kind") != "review"
            ):
                continue

            deck_id = card.current_deck_id()
            if deck_id not in deck_configs:
                deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
                deck_configs[deck_id] = (
                    deck_config
                    if isinstance(deck_config, dict)
                    and settings._rwkv_review_config_enabled(deck_config)
                    else None
                )

            deck_config = deck_configs[deck_id]
            if deck_config is None:
                continue

            elapsed_days_by_card_id[card.id] = current.normal.review.elapsed_days
            candidates.append(
                RwkvReviewCandidate(
                    reviewer=graph_inputs._stats_graph_reviewer_context(
                        deck_config=deck_config,
                        states=states,
                        timing=timing,
                        resolved_preset_id=preset_ids_by_card.get(card.id),
                    ),
                    card=card,
                )
            )

        for batch in common._chunks(
            candidates, constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE
        ):
            predictions = prediction_batches._predict_review_batch(
                batch,
                state_token=state_token,
            )
            if (
                state_token is not None
                and not backend_access._reviewer_backend_prediction_state_token_is_current(
                    state_token
                )
            ):
                return None
            for candidate, prediction in zip(batch, predictions, strict=True):
                item = _rwkv_review_reschedule_item(
                    candidate,
                    prediction,
                    elapsed_days_by_card_id,
                )
                if item is not None:
                    items.append(item)

        processed_cards += len(chunk)
        common._report_rwkv_state_cache_progress(
            progress,
            "Predicting RWKV reschedule intervals...",
            processed_cards,
            total_cards,
        )

    logger.debug(
        "RWKV review reschedule items built: cards=%s items=%s batch_size=%s",
        len(card_ids),
        len(items),
        constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
    )
    return items


def _rwkv_review_reschedule_items_from_input_predictions(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    predictions: Sequence[RwkvReviewPrediction | None],
) -> list[RwkvReviewRescheduleItem]:
    if len(predictions) != len(inputs_by_card_id):
        raise ValueError("RWKV batch prediction count mismatch")

    items: list[RwkvReviewRescheduleItem] = []
    for (card_id, review_input), prediction in zip(
        inputs_by_card_id,
        predictions,
        strict=True,
    ):
        if prediction is None:
            continue

        try:
            scheduling_states._validate_prediction(prediction)
        except ValueError:
            logger.debug("invalid RWKV reschedule prediction", exc_info=True)
            continue

        elapsed_days = review_input.current_elapsed_days
        if not isinstance(elapsed_days, int) or isinstance(elapsed_days, bool):
            continue
        if prediction.current_interval is None or prediction.current_s90 is None:
            continue

        items.append(
            RwkvReviewRescheduleItem(
                card_id=card_id,
                interval_days=prediction.current_interval,
                elapsed_days=elapsed_days,
                s90=prediction.current_s90,
                target_retention=queue_context._rwkv_review_input_target_retention(
                    review_input
                ),
            )
        )

    return items


def _rwkv_review_reschedule_items_from_input_build(
    input_build: RwkvReviewInputBatchBuild,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[RwkvReviewRescheduleItem] | None:
    total_inputs = sum(
        len(inputs) for inputs in input_build.inputs_by_batch_size.values()
    )
    if not total_inputs:
        return []

    items: list[RwkvReviewRescheduleItem] = []
    processed_inputs = 0
    start = time.monotonic()
    for inputs_by_card_id in input_build.inputs_by_batch_size.values():
        for batch in common._chunks(
            inputs_by_card_id,
            constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        ):
            if state_token is None:
                predictions = prediction_batches._rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                )
            else:
                predictions = prediction_batches._rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                    state_token=state_token,
                )
            if predictions is None:
                return None if state_token is not None else []

            items.extend(
                _rwkv_review_reschedule_items_from_input_predictions(
                    batch,
                    predictions,
                )
            )
            processed_inputs += len(batch)
            common._report_rwkv_state_cache_progress(
                progress,
                "Predicting RWKV reschedule intervals...",
                processed_inputs,
                total_inputs,
            )

    logger.debug(
        "RWKV review reschedule inputs predicted: loaded=%s with_state=%s "
        "enabled=%s inputs=%s items=%s deck_configs=%s batch_size=%s "
        "load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f elapsed_ms=%.1f",
        input_build.parsed_cards,
        input_build.cards_with_state,
        input_build.eligible_cards,
        total_inputs,
        len(items),
        input_build.deck_configs,
        constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return items


def _rwkv_review_reschedule_item(
    candidate: RwkvReviewCandidate,
    prediction: RwkvReviewPrediction | None,
    elapsed_days_by_card_id: dict[int, int],
) -> RwkvReviewRescheduleItem | None:
    if prediction is None:
        return None

    try:
        scheduling_states._validate_prediction(prediction)
    except ValueError:
        logger.debug("invalid RWKV reschedule prediction", exc_info=True)
        return None

    card_id = common._card_id(candidate.card)
    if card_id is None:
        return None
    elapsed_days = elapsed_days_by_card_id.get(card_id)
    if elapsed_days is None:
        return None
    if prediction.current_interval is None or prediction.current_s90 is None:
        return None

    return RwkvReviewRescheduleItem(
        card_id=card_id,
        interval_days=prediction.current_interval,
        elapsed_days=elapsed_days,
        s90=prediction.current_s90,
    )


def _apply_rwkv_review_reschedule(
    mw: object,
    items: Sequence[RwkvReviewRescheduleItem],
    *,
    collection_backend: object | None = None,
) -> object:
    from anki.collection import OpChangesWithCount

    if collection_backend is None:
        col = getattr(mw, "col", None)
        collection_backend = getattr(col, "_backend", None)
    apply_raw = getattr(
        collection_backend,
        "apply_rwkv_review_reschedule_raw",
        None,
    )
    if not callable(apply_raw):
        raise ValueError("RWKV reschedule backend API is unavailable")

    request = scheduler_pb2.RwkvReviewRescheduleRequest()
    for item in items:
        request_item = request.items.add(
            card_id=item.card_id,
            interval_days=item.interval_days,
            elapsed_days=item.elapsed_days,
            s90=float(item.s90),
        )
        if _valid_probability(item.target_retention):
            request_item.target_retention = item.target_retention

    response = OpChangesWithCount()
    response.ParseFromString(apply_raw(request.SerializeToString()))
    return response


def _apply_rwkv_review_reschedule_if_current(
    mw: object,
    items: Sequence[RwkvReviewRescheduleItem],
    *,
    state_token: _ReviewerBackendPredictionStateToken,
) -> object | None:
    """Atomically validate prediction state before applying reschedule output."""

    if mw is not state_token.collection_owner or state_token.collection_backend is None:
        return None
    reconciliation = mutations.prepare_collection_mutation_reconciliation(
        SimpleNamespace(mw=mw),
        [item.card_id for item in items],
    )
    result: object | None = None
    with backend_access._try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
    ) as backend:
        if backend is None:
            return None
        with runtime_state._reviewer_backend_state_lock:
            if not backend_access._reviewer_backend_prediction_access_is_current(
                backend,
                expected_state_token=state_token,
            ):
                return None
            result = _apply_rwkv_review_reschedule(
                mw,
                items,
                collection_backend=state_token.collection_backend,
            )
    changes = getattr(result, "changes", None)
    if isinstance(changes, collection_pb2.OpChanges) and changes.study_queues:
        mutations.record_collection_mutation_reconciliation(reconciliation)
    return result
