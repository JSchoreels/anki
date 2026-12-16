# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Prepare deck browser counts and prewarm scores across decks."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from functools import partial
from types import SimpleNamespace

from anki.decks import DeckTreeNode
from aqt.rwkv import (
    backend_access,
    common,
    input_batches,
    models,
    queue_context,
    queue_publish,
    queue_scores,
    review_queue,
    runtime_state,
    settings,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewQueueOrderAsyncResult,
    RwkvReviewQueueOrderAsyncWork,
    RwkvScorePrewarmKey,
    _ReviewerBackendPredictionBusy,
)


def prewarm_reviewer_queue_score_cache(
    reviewer: object,
    *,
    reason: str = "reviewer",
    include_parent_scope: bool = True,
) -> None:
    """Opportunistically pre-score likely queue scopes into the RWKV memo."""

    deck_ids = _rwkv_score_prewarm_deck_ids(
        reviewer,
        include_parent_scope=include_parent_scope,
    )
    if not deck_ids:
        return

    key = _rwkv_score_prewarm_key(reviewer, deck_ids)
    if key is not None and not _begin_rwkv_score_prewarm(key):
        logger.debug(
            "RWKV score prewarm skipped: reason=%s deck_ids=%s already_in_flight=True",
            reason,
            deck_ids,
        )
        return

    start = time.monotonic()

    def finish() -> None:
        if key is not None:
            _finish_rwkv_score_prewarm(key)
        logger.debug(
            "RWKV score prewarm finished: reason=%s deck_ids=%s elapsed_ms=%.1f",
            reason,
            deck_ids,
            (time.monotonic() - start) * 1000,
        )

    taskman = getattr(getattr(reviewer, "mw", None), "taskman", None)
    run_in_background = getattr(taskman, "run_in_background", None)
    if callable(run_in_background):
        _prewarm_rwkv_review_scores_for_decks_async(
            reviewer,
            deck_ids,
            reason=reason,
            taskman=taskman,
            on_done=finish,
        )
        return

    try:
        _prewarm_rwkv_review_scores_for_decks(
            reviewer,
            deck_ids,
            reason=reason,
        )
    except Exception:
        if key is not None:
            _finish_rwkv_score_prewarm(key)
        raise
    finish()


def deck_browser_rwkv_count_scope_ids(
    mw: object,
    tree: DeckTreeNode,
) -> tuple[int, ...]:
    """Return disjoint RWKV-enabled deck scopes, prioritizing the current one."""

    reviewer = SimpleNamespace(mw=mw)
    current_deck_id = common._current_deck_id(reviewer)

    def contains_deck(node: DeckTreeNode, deck_id: int | None) -> bool:
        return deck_id is not None and (
            getattr(node, "deck_id", None) == deck_id
            or any(
                contains_deck(child, deck_id) for child in getattr(node, "children", ())
            )
        )

    scopes: list[tuple[int, bool]] = []

    def collect(node: DeckTreeNode) -> None:
        deck_id = getattr(node, "deck_id", None)
        if not isinstance(deck_id, int):
            return
        deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
        enabled = isinstance(
            deck_config, dict
        ) and settings._rwkv_review_instant_order_enabled(deck_config)
        if enabled:
            scopes.append((deck_id, contains_deck(node, current_deck_id)))
            return
        for child in getattr(node, "children", ()):
            collect(child)

    for child in getattr(tree, "children", ()):
        collect(child)
    scopes.sort(key=lambda scope: not scope[1])
    return tuple(deck_id for deck_id, _ in scopes)


def clear_deck_browser_rwkv_count_scores(mw: object) -> None:
    backend = getattr(getattr(mw, "col", None), "_backend", None)
    clear_scores = getattr(backend, "clear_rwkv_deck_count_scores", None)
    if callable(clear_scores):
        clear_scores()


_RWKV_DECK_BROWSER_STALE_RETRIES = 2


def prepare_deck_browser_rwkv_counts_incrementally(
    mw: object,
    deck_ids: Sequence[int],
    *,
    should_continue: Callable[[], bool],
    on_update: Callable[[int, DeckTreeNode | None], None],
    on_done: Callable[[bool], None] | None = None,
    on_unavailable: Callable[[int, str], None] | None = None,
) -> None:
    """Score deck scopes, reporting if unresolved loading state may be cleared.

    ``on_update(deck_id, None)`` means RWKV does not apply to the scope, so the
    due-date count is correct. ``on_unavailable(deck_id, reason)`` means RWKV
    should apply but its count could not be computed.
    """

    reviewer = SimpleNamespace(mw=mw)
    taskman = getattr(mw, "taskman", None)
    run_in_background = getattr(taskman, "run_in_background", None)
    if not callable(run_in_background) or not deck_ids:
        if on_done is not None:
            on_done(True)
        return

    remaining_deck_ids = iter(deck_ids)
    start = time.monotonic()
    first_update_elapsed_ms: float | None = None
    updated_scopes = 0

    def finish() -> None:
        logger.debug(
            "RWKV deck browser incremental counts finished: scopes=%s updated=%s "
            "first_update_elapsed_ms=%s elapsed_ms=%.1f",
            len(deck_ids),
            updated_scopes,
            (
                f"{first_update_elapsed_ms:.1f}"
                if first_update_elapsed_ms is not None
                else None
            ),
            (time.monotonic() - start) * 1000,
        )
        if on_done is not None:
            on_done(True)

    def mark_unavailable(deck_id: int, reason: str) -> None:
        logger.info(
            "RWKV deck browser count unavailable: deck_id=%s reason=%s "
            "recovery_failed=%s declined=%s",
            deck_id,
            reason,
            getattr(mw, "_rwkv_state_cache_recovery_failed", False),
            warmup.rwkv_state_declined(mw),
        )
        if on_unavailable is not None:
            on_unavailable(deck_id, reason)

    def fail(stage: str, deck_id: int) -> None:
        if not should_continue():
            logger.debug("RWKV deck browser count %s cancelled", stage)
            finish()
            return
        logger.exception("RWKV deck browser count %s failed", stage)
        mark_unavailable(deck_id, "error")
        prepare_next_deck()

    def prepare_next_deck() -> None:
        if not should_continue():
            finish()
            return
        deck_id = next(remaining_deck_ids, None)
        if deck_id is None:
            finish()
            return
        prepare_deck(deck_id, _RWKV_DECK_BROWSER_STALE_RETRIES)

    def prepare_deck(deck_id: int, retries_left: int) -> None:
        if not should_continue():
            finish()
            return

        def retry_when_idle() -> None:
            getattr(mw, "progress").single_shot(
                250, partial(prepare_deck, deck_id, retries_left)
            )

        def prepare() -> RwkvReviewQueueOrderAsyncWork | None:
            if not should_continue():
                return None
            if warmup.rwkv_state_cache_loading(mw):
                raise _ReviewerBackendPredictionBusy
            work = _rwkv_score_prewarm_work_for_deck(
                reviewer,
                deck_id=deck_id,
                reason="deck browser counts",
                raise_on_busy=True,
            )
            if work is None and warmup.rwkv_state_cache_loading(mw):
                raise _ReviewerBackendPredictionBusy
            return work

        def prepared(future: Future[RwkvReviewQueueOrderAsyncWork | None]) -> None:
            try:
                work = future.result()
            except _ReviewerBackendPredictionBusy:
                retry_when_idle()
                return
            except Exception:
                fail("preparation", deck_id)
                return
            if work is None:
                if should_continue():
                    if _rwkv_score_prewarm_applies(reviewer, deck_id):
                        mark_unavailable(deck_id, "scores_not_prepared")
                    else:
                        on_update(deck_id, None)
                prepare_next_deck()
                return
            if not should_continue():
                prepare_next_deck()
                return

            def score() -> RwkvReviewQueueOrderAsyncResult:
                return review_queue.score_reviewer_queue_order_async_work(
                    work, raise_on_busy=True
                )

            def scored(future: Future[RwkvReviewQueueOrderAsyncResult]) -> None:
                try:
                    result = future.result()
                except _ReviewerBackendPredictionBusy:
                    retry_when_idle()
                    return
                except Exception:
                    fail("scoring", deck_id)
                    return
                if not should_continue():
                    finish()
                    return

                def install() -> DeckTreeNode | None:
                    if not review_queue._rwkv_review_queue_async_collection_is_current(
                        result
                    ):
                        return None
                    result_backend = getattr(result, "backend", None)
                    resident_state_key = getattr(
                        result,
                        "resident_state_key",
                        None,
                    )
                    resident_state_generation = getattr(
                        result,
                        "resident_state_generation",
                        None,
                    )
                    install_start = time.monotonic()
                    if (
                        result_backend is None
                        and runtime_state._reviewer_backend is None
                    ):
                        current_context = queue_context._rwkv_review_queue_context(
                            reviewer,
                            result.deck_id,
                        )

                        def stateless_result_is_current() -> bool:
                            return (
                                review_queue._rwkv_review_queue_async_collection_is_current(
                                    result
                                )
                                and result.state_generation
                                == backend_access._reviewer_backend_state_generation()
                                and backend_access._rwkv_review_queue_context_epochs_are_current(
                                    result.context
                                )
                                and queue_context._rwkv_review_queue_context(
                                    reviewer,
                                    result.deck_id,
                                )
                                == result.context
                            )

                        if (
                            result.state_generation
                            != backend_access._reviewer_backend_state_generation()
                            or current_context != result.context
                            or not backend_access._rwkv_review_queue_context_epochs_are_current(
                                result.context
                            )
                            or not review_queue._rwkv_review_queue_async_collection_is_current(
                                result
                            )
                        ):
                            return None
                        if not queue_publish._set_rwkv_deck_count_scores(
                            reviewer,
                            result.deck_id,
                            result.scores,
                            target_retentions_by_card_id=(
                                result.target_retentions_by_card_id
                            ),
                            collection_backend=getattr(
                                result,
                                "collection_backend",
                                None,
                            ),
                            collection=getattr(result, "collection", None),
                            collection_owner=getattr(
                                result,
                                "collection_owner",
                                None,
                            ),
                            is_current=stateless_result_is_current,
                        ):
                            return None
                    else:
                        with backend_access._try_reviewer_backend_prediction_access(
                            expected_backend=result_backend,
                            raise_on_busy=True,
                            expected_backend_assignment_generation=getattr(
                                result,
                                "backend_assignment_generation",
                                None,
                            ),
                            expected_state_generation=result.state_generation,
                            expected_resident_state_key=resident_state_key,
                            expected_resident_state_generation=(
                                resident_state_generation
                            ),
                        ) as backend:
                            if (
                                backend is None
                                or queue_context._rwkv_review_queue_context(
                                    reviewer,
                                    result.deck_id,
                                )
                                != result.context
                                or not review_queue._cache_reviewer_queue_order_async_result_predictions(
                                    result
                                )
                                or queue_context._rwkv_review_queue_context(
                                    reviewer,
                                    result.deck_id,
                                )
                                != result.context
                            ):
                                return None

                            def stateful_result_is_current() -> bool:
                                return (
                                    backend_access._reviewer_backend_prediction_access_is_current(
                                        backend,
                                        expected_backend_assignment_generation=getattr(
                                            result,
                                            "backend_assignment_generation",
                                            None,
                                        ),
                                        expected_state_generation=(
                                            result.state_generation
                                        ),
                                        expected_resident_state_key=(
                                            resident_state_key
                                        ),
                                        expected_resident_state_generation=(
                                            resident_state_generation
                                        ),
                                    )
                                    and backend_access._rwkv_review_queue_context_epochs_are_current(
                                        result.context
                                    )
                                    and review_queue._rwkv_review_queue_async_collection_is_current(
                                        result
                                    )
                                    and queue_context._rwkv_review_queue_context(
                                        reviewer,
                                        result.deck_id,
                                    )
                                    == result.context
                                )

                            if not stateful_result_is_current():
                                return None
                            if not queue_publish._set_rwkv_deck_count_scores(
                                reviewer,
                                result.deck_id,
                                result.scores,
                                target_retentions_by_card_id=(
                                    result.target_retentions_by_card_id
                                ),
                                collection_backend=getattr(
                                    result,
                                    "collection_backend",
                                    None,
                                ),
                                collection=getattr(result, "collection", None),
                                collection_owner=getattr(
                                    result,
                                    "collection_owner",
                                    None,
                                ),
                                is_current=stateful_result_is_current,
                            ):
                                return None
                    set_elapsed_ms = (time.monotonic() - install_start) * 1000
                    if not review_queue._rwkv_review_queue_async_collection_is_current(
                        result
                    ):
                        return None
                    result_collection_value = getattr(result, "collection", None)
                    result_collection = (
                        result_collection_value
                        if result_collection_value is not None
                        else getattr(mw, "col")
                    )
                    tree = getattr(result_collection, "sched").deck_due_tree()
                    logger.debug(
                        "RWKV deck browser count scope installed: deck_id=%s "
                        "scored=%s set_elapsed_ms=%.1f tree_elapsed_ms=%.1f",
                        result.deck_id,
                        len(result.scores),
                        set_elapsed_ms,
                        (time.monotonic() - install_start) * 1000 - set_elapsed_ms,
                    )
                    return tree

                def installed(future: Future[DeckTreeNode | None]) -> None:
                    nonlocal first_update_elapsed_ms, updated_scopes
                    try:
                        tree = future.result()
                    except _ReviewerBackendPredictionBusy:
                        retry_when_idle()
                        return
                    except Exception:
                        fail("installation", deck_id)
                        return
                    if not should_continue():
                        prepare_next_deck()
                        return
                    if tree is None:
                        if retries_left > 0:
                            prepare_deck(deck_id, retries_left - 1)
                            return
                        mark_unavailable(deck_id, "stale_after_retries")
                    else:
                        if not result.scores:
                            logger.info(
                                "RWKV deck browser scoring returned no scores: deck_id=%s",
                                deck_id,
                            )
                        updated_scopes += 1
                        if first_update_elapsed_ms is None:
                            first_update_elapsed_ms = (time.monotonic() - start) * 1000
                        on_update(result.deck_id, tree)
                    prepare_next_deck()

                run_in_background(install, installed, uses_collection=True)

            run_in_background(score, scored, uses_collection=False)

        run_in_background(prepare, prepared, uses_collection=True)

    prepare_next_deck()


def _rwkv_score_prewarm_applies(reviewer: object, deck_id: int) -> bool:
    """Whether RWKV counts are expected for this scope (backend and preset)."""

    if runtime_state._reviewer_backend is None:
        models.configure_reviewer_backend_from_environment()
    backend = runtime_state._reviewer_backend
    if backend is None:
        reason = "backend_unavailable"
    elif not callable(getattr(backend, "cached_review_input_predictions", None)):
        reason = "backend_unsupported"
    else:
        deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
        if not isinstance(deck_config, dict):
            reason = "preset_unavailable"
        elif not settings._rwkv_review_instant_order_enabled(deck_config):
            reason = "instant_disabled"
        else:
            return True
    logger.info(
        "RWKV deck browser scoring skipped: deck_id=%s reason=%s", deck_id, reason
    )
    return False


def _begin_rwkv_score_prewarm(key: RwkvScorePrewarmKey) -> bool:
    with runtime_state._rwkv_score_prewarm_lock:
        if key in runtime_state._rwkv_score_prewarm_in_flight:
            return False
        runtime_state._rwkv_score_prewarm_in_flight.add(key)
        return True


def _finish_rwkv_score_prewarm(key: RwkvScorePrewarmKey) -> None:
    with runtime_state._rwkv_score_prewarm_lock:
        runtime_state._rwkv_score_prewarm_in_flight.discard(key)


def _rwkv_score_prewarm_key(
    reviewer: object,
    deck_ids: Sequence[int],
) -> RwkvScorePrewarmKey | None:
    warmup_key = backend_access._reviewer_backend_warmup_key(reviewer)
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    if warmup_key is None or not isinstance(days_elapsed, int):
        return None

    backend_id, collection_id = warmup_key
    return (
        backend_id,
        collection_id,
        days_elapsed,
        backend_access._reviewer_backend_state_generation(),
        tuple(deck_ids),
    )


def _rwkv_score_prewarm_deck_ids(
    reviewer: object,
    *,
    include_parent_scope: bool = True,
) -> list[int]:
    current_deck_id = common._current_deck_id(reviewer)
    if current_deck_id is None:
        return []

    deck_ids = [current_deck_id]
    if not include_parent_scope:
        return deck_ids

    parent_deck_id = _immediate_parent_deck_id(reviewer, current_deck_id)
    if parent_deck_id is not None and parent_deck_id != current_deck_id:
        deck_ids.append(parent_deck_id)
    return deck_ids


def _immediate_parent_deck_id(reviewer: object, deck_id: int) -> int | None:
    decks = getattr(common._collection(reviewer), "decks", None)
    get_deck = getattr(decks, "get", None)
    id_for_name = getattr(decks, "id_for_name", None)
    if not callable(get_deck) or not callable(id_for_name):
        return None

    try:
        deck = get_deck(deck_id)
    except Exception:
        logger.debug("failed to read deck for RWKV score prewarm")
        return None

    if not isinstance(deck, dict):
        return None
    name = deck.get("name")
    if not isinstance(name, str) or "::" not in name:
        return None

    parent_name = name.rsplit("::", 1)[0]
    try:
        parent_deck_id = id_for_name(parent_name, create=False)
    except TypeError:
        try:
            parent_deck_id = id_for_name(parent_name)
        except Exception:
            logger.debug("failed to resolve parent deck for RWKV score prewarm")
            return None
    except Exception:
        logger.debug("failed to resolve parent deck for RWKV score prewarm")
        return None

    return (
        parent_deck_id
        if isinstance(parent_deck_id, int) and not isinstance(parent_deck_id, bool)
        else None
    )


def _prewarm_rwkv_review_scores_for_decks(
    reviewer: object,
    deck_ids: Sequence[int],
    *,
    reason: str,
) -> None:
    if runtime_state._reviewer_backend is None:
        models.configure_reviewer_backend_from_environment()
    if runtime_state._reviewer_backend is None:
        return

    if not warmup._prepare_reviewer_backend_for_stats(reviewer):
        logger.debug(
            "RWKV score prewarm skipped: reason=%s deck_ids=%s warmed_up=False",
            reason,
            list(deck_ids),
        )
        return

    total_candidates = 0
    total_scored = 0
    start = time.monotonic()
    for deck_id in deck_ids:
        deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
        if not (
            isinstance(deck_config, dict)
            and settings._rwkv_review_instant_order_enabled(deck_config)
        ):
            continue

        deck_scores = queue_scores._rwkv_review_queue_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            batch_size=settings._rwkv_review_batch_size(deck_config),
            include_new_cards=settings._new_gather_uses_retrievability(deck_config),
        )
        if deck_scores is not None:
            scores, input_build = deck_scores
            total_candidates += input_build.searched_rows
            total_scored += len(scores)
            continue

        card_ids = queue_context._review_card_ids_in_deck_tree(reviewer, deck_id)
        if not card_ids:
            continue

        scores = queue_scores._rwkv_review_queue_scores(
            reviewer=reviewer,
            card_ids=card_ids,
            batch_size=settings._rwkv_review_batch_size(deck_config),
        )
        total_candidates += len(card_ids)
        total_scored += len(scores)

    logger.debug(
        "RWKV score prewarm scored: reason=%s deck_ids=%s candidates=%s scored=%s "
        "elapsed_ms=%.1f",
        reason,
        list(deck_ids),
        total_candidates,
        total_scored,
        (time.monotonic() - start) * 1000,
    )


def _prewarm_rwkv_review_scores_for_decks_async(
    reviewer: object,
    deck_ids: Sequence[int],
    *,
    reason: str,
    taskman: object,
    on_done: Callable[[], None],
) -> None:
    """Prewarm one deck scope at a time without holding collection access while scoring."""

    run_in_background = getattr(taskman, "run_in_background")
    remaining_deck_ids = iter(deck_ids)
    total_candidates = 0
    total_scored = 0
    start = time.monotonic()

    def fail(stage: str) -> None:
        logger.exception(
            "RWKV score prewarm %s failed: reason=%s deck_ids=%s",
            stage,
            reason,
            list(deck_ids),
        )
        on_done()

    def prepare_next_deck() -> None:
        nonlocal total_candidates, total_scored
        deck_id = next(remaining_deck_ids, None)
        if deck_id is None:
            logger.debug(
                "RWKV score prewarm scored: reason=%s deck_ids=%s "
                "candidates=%s scored=%s elapsed_ms=%.1f",
                reason,
                list(deck_ids),
                total_candidates,
                total_scored,
                (time.monotonic() - start) * 1000,
            )
            on_done()
            return

        def prepare() -> RwkvReviewQueueOrderAsyncWork | None:
            return _rwkv_score_prewarm_work_for_deck(
                reviewer,
                deck_id=deck_id,
                reason=reason,
            )

        def prepared(future: Future[RwkvReviewQueueOrderAsyncWork | None]) -> None:
            nonlocal total_candidates
            try:
                work = future.result()
            except Exception:
                fail("preparation")
                return
            if work is None:
                prepare_next_deck()
                return

            total_candidates += work.input_build.searched_rows

            def score() -> RwkvReviewQueueOrderAsyncResult:
                return review_queue.score_reviewer_queue_order_async_work(work)

            def scored(future: Future[RwkvReviewQueueOrderAsyncResult]) -> None:
                nonlocal total_scored
                try:
                    result = future.result()
                except Exception:
                    fail("scoring")
                    return

                def cache_predictions() -> bool:
                    return review_queue.cache_reviewer_queue_order_async_result_predictions(
                        reviewer,
                        result,
                    )

                def predictions_cached(future: Future[bool]) -> None:
                    nonlocal total_scored
                    try:
                        future.result()
                    except Exception:
                        fail("prediction caching")
                        return
                    total_scored += len(result.scores)
                    prepare_next_deck()

                run_in_background(
                    cache_predictions,
                    predictions_cached,
                    uses_collection=True,
                )

            run_in_background(score, scored, uses_collection=False)

        run_in_background(prepare, prepared, uses_collection=True)

    prepare_next_deck()


def _rwkv_score_prewarm_work_for_deck(
    reviewer: object,
    *,
    deck_id: int,
    reason: str,
    raise_on_busy: bool = False,
) -> RwkvReviewQueueOrderAsyncWork | None:
    """Snapshot optional prewarm work; backend failures intentionally skip fallback."""

    if runtime_state._reviewer_backend is None:
        models.configure_reviewer_backend_from_environment()
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
        backend_assignment_generation = (
            runtime_state._reviewer_backend_assignment_generation
        )
    if backend is None or not callable(
        getattr(backend, "cached_review_input_predictions", None)
    ):
        return None
    if not warmup._prepare_reviewer_backend_for_stats(reviewer):
        logger.info(
            "RWKV score prewarm skipped: reason=%s deck_id=%s warmed_up=False",
            reason,
            deck_id,
        )
        return None
    with runtime_state.lifecycle.lock:
        if (
            runtime_state._reviewer_backend is not backend
            or runtime_state._reviewer_backend_assignment_generation
            != backend_assignment_generation
        ):
            return None
        state_generation = backend_access._reviewer_backend_state_generation(backend)

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and settings._rwkv_review_instant_order_enabled(deck_config)
    ):
        return None

    start = time.monotonic()
    batch_size = settings._rwkv_review_batch_size(deck_config)
    input_build = input_batches._rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=batch_size,
        include_new_cards=settings._new_gather_uses_retrievability(deck_config),
    )
    if input_build is None:
        logger.info(
            "RWKV score prewarm skipped after backend input failure: "
            "reason=%s deck_id=%s",
            reason,
            deck_id,
        )
        return None

    context = queue_context._rwkv_review_queue_context(reviewer, deck_id)
    if context is None:
        return None

    return queue_scores._rwkv_review_queue_async_work_from_input_build(
        reviewer=reviewer,
        deck_id=deck_id,
        reason=f"score prewarm ({reason})",
        batch_size=batch_size,
        state_generation=state_generation,
        backend_assignment_generation=backend_assignment_generation,
        context=context,
        input_build=input_build,
        warmup_elapsed_ms=0.0,
        build_start=start,
        fresh_for_backend_state=False,
        expected_backend=backend,
        raise_on_busy=raise_on_busy,
    )
