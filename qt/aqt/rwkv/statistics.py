# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Prepare retrievability scores and memoize results for statistics."""

from __future__ import annotations

import time
from collections.abc import Sequence
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

from anki.consts import CARD_TYPE_REV, QUEUE_TYPE_REV
from anki.decks import FilteredDeckConfig
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    constants,
    graph_inputs,
    input_batches,
    models,
    prediction_batches,
    presets,
    queue_context,
    queue_publish,
    queue_scores,
    runtime_state,
    settings,
    warmup,
)
from aqt.rwkv.backend_access import _BackendWaitBudget
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    FilteredDeckRwkvNeed,
    RwkvStatsGraphCard,
    RwkvStatsPreparationStatus,
    RwkvStatsPrepareKey,
    RwkvStatsResultMemoKey,
    RwkvStatsSearchScoreResult,
    _ReviewerBackendPredictionAborted,
    _ReviewerBackendPredictionBusy,
    _ReviewerBackendPredictionStateToken,
    _RwkvStatsMemoEntry,
)
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import RwkvReviewCandidate, RwkvReviewInput


def _search_uses_rwkv_instant_due(search: str) -> bool:
    return constants._RWKV_INSTANT_DUE_SEARCH_PATTERN.search(search) is not None


def _search_uses_rwkv_curve_due(search: str) -> bool:
    return constants._RWKV_CURVE_DUE_SEARCH_PATTERN.search(search) is not None


def _search_uses_rwkv_curve_retrievability(search: str) -> bool:
    return constants._RWKV_CURVE_R_SEARCH_PATTERN.search(search) is not None


def _search_uses_smart_due(search: str) -> bool:
    return constants._SMART_DUE_SEARCH_PATTERN.search(search) is not None


def rwkv_instant_due_enabled(reviewer: object) -> bool:
    """Return whether some preset uses RWKV-Instant, so `is:due` needs scores."""

    return settings._rwkv_collection_config_state(reviewer).instant_enabled


def _search_needs_smart_due_scores(reviewer: object, search: str) -> bool:
    # Read deck configs only for searches that use `is:due`.
    return _search_uses_smart_due(search) and rwkv_instant_due_enabled(reviewer)


def search_uses_rwkv_retrievability(search: str) -> bool:
    """Return whether a search uses an RWKV retrievability property."""

    return bool(
        constants._RWKV_INSTANT_R_SEARCH_PATTERN.search(search)
        or constants._RWKV_CURVE_R_SEARCH_PATTERN.search(search)
    )


def search_needs_rwkv_scores(mw: object, search: str) -> bool:
    """Return whether a Browser search needs RWKV scores prepared for it."""

    if (
        search_uses_rwkv_retrievability(search)
        or _search_uses_rwkv_instant_due(search)
        or _search_uses_rwkv_curve_due(search)
    ):
        return True
    reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    return _search_needs_smart_due_scores(reviewer, search)


# Initial search of the Statistics page (ts/routes/graphs/+page.svelte).
STATS_PAGE_INITIAL_SEARCH = "deck:current"


def prepare_browser_retrievability_scores(
    mw: object,
    search: str,
) -> RwkvStatsPreparationStatus:
    """Prepare fresh, search-scoped scores before a Browser query runs."""

    reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    return prepare_stats_retrievability_scores(reviewer, search)


def prewarm_stats_page_scores(mw: object) -> RwkvStatsPreparationStatus:
    """Prepare the scores the Statistics page's first graphs request will ask for."""

    start = time.monotonic()
    reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    status = prepare_stats_retrievability_scores(
        reviewer,
        STATS_PAGE_INITIAL_SEARCH,
        wait_for_warmup=False,
    )
    logger.debug(
        "RWKV stats page prewarm finished: status=%s elapsed_ms=%.1f",
        status,
        (time.monotonic() - start) * 1000,
    )
    return status


def prepare_stats_retrievability_scores(
    reviewer: object,
    search: str,
    *,
    warm_up_if_needed: bool = False,
    allow_full_replay: bool = True,
    wait_for_warmup: bool = True,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    snapshot_key: str | None = None,
) -> RwkvStatsPreparationStatus:
    """Prepare transient RWKV scores, waiting for backend access for filtered decks.

    Scores are published under `snapshot_key`, or under `search` by default.
    """

    status, _result = _prepare_stats_retrievability_score_result(
        reviewer,
        search,
        warm_up_if_needed=warm_up_if_needed,
        allow_full_replay=allow_full_replay,
        wait_for_warmup=wait_for_warmup,
        prepare_instant_due=prepare_instant_due,
        prepare_curve_due=prepare_curve_due,
        prepare_curve_retrievability=prepare_curve_retrievability,
        snapshot_key=snapshot_key,
    )
    return status


def stats_retrievability_score_result(
    reviewer: object,
    search: str,
    *,
    warm_up_if_needed: bool = False,
    allow_full_replay: bool = True,
    wait_for_warmup: bool = True,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    snapshot_key: str | None = None,
) -> tuple[RwkvStatsPreparationStatus, RwkvStatsSearchScoreResult | None]:
    """Prepare and publish scores like `prepare_stats_retrievability_scores`,
    and also return them, so callers must not score the search again.

    The result is None unless the status is READY and the scores came from
    search scoring; the card-id fallback path publishes scores but returns
    None. A result reused from a recent identical preparation carries the
    input counters but not the per-card inputs. Treat it as read-only: it may
    be shared with other callers.
    """

    return _prepare_stats_retrievability_score_result(
        reviewer,
        search,
        warm_up_if_needed=warm_up_if_needed,
        allow_full_replay=allow_full_replay,
        wait_for_warmup=wait_for_warmup,
        prepare_instant_due=prepare_instant_due,
        prepare_curve_due=prepare_curve_due,
        prepare_curve_retrievability=prepare_curve_retrievability,
        snapshot_key=snapshot_key,
    )


def _stats_status_after_warmup_miss(
    reviewer: object, publish_key: str
) -> RwkvStatsPreparationStatus:
    # A prewarm can finish after the initial readiness check. Decide whether
    # to clear and retry under the lock used by warmup completion and publication.
    with runtime_state._reviewer_backend_state_lock:
        if warmup._reviewer_backend_warmup_pending(reviewer):
            status = RwkvStatsPreparationStatus.PENDING
        elif (
            backend_access._reviewer_backend_warmup_key(reviewer)
            in runtime_state._reviewer_backend_warmup_states
        ):
            # Deleting a reviewer card defers cache restore, but the reviewer
            # and Statistics can still use the state already in memory.
            return RwkvStatsPreparationStatus.READY
        else:
            status = RwkvStatsPreparationStatus.UNAVAILABLE
        queue_publish._set_rwkv_stats_graph_scores(reviewer, publish_key, [])
        return status


def _prepare_stats_retrievability_score_result(  # noqa: PLR0911
    reviewer: object,
    search: str,
    *,
    warm_up_if_needed: bool,
    allow_full_replay: bool,
    wait_for_warmup: bool,
    prepare_instant_due: bool,
    prepare_curve_due: bool,
    prepare_curve_retrievability: bool,
    snapshot_key: str | None,
) -> tuple[RwkvStatsPreparationStatus, RwkvStatsSearchScoreResult | None]:
    prepare_instant_due = (
        prepare_instant_due
        or _search_uses_rwkv_instant_due(search)
        or _search_needs_smart_due_scores(reviewer, search)
    )
    publish_key = search if snapshot_key is None else snapshot_key
    prepare_curve_due = prepare_curve_due or _search_uses_rwkv_curve_due(search)
    prepare_curve_retrievability = (
        prepare_curve_retrievability or _search_uses_rwkv_curve_retrievability(search)
    )

    if runtime_state._reviewer_backend is None:
        configure_start = time.monotonic()
        models.configure_reviewer_backend_from_environment()
        logger.debug(
            "RWKV stats backend configure finished: search=%r backend=%s elapsed_ms=%.1f",
            search,
            type(runtime_state._reviewer_backend).__name__
            if runtime_state._reviewer_backend is not None
            else None,
            (time.monotonic() - configure_start) * 1000,
        )
    if runtime_state._reviewer_backend is None:
        queue_publish._set_rwkv_stats_graph_scores(reviewer, publish_key, [])
        return RwkvStatsPreparationStatus.UNAVAILABLE, None

    start = time.monotonic()
    prepare_key: RwkvStatsPrepareKey | None = None
    prepare_future: Future[RwkvStatsPreparationStatus] | None = None
    prepare_generation: int | None = None
    state_token: _ReviewerBackendPredictionStateToken | None = None
    owns_prepare = False
    prepare_status = RwkvStatsPreparationStatus.FAILED
    memo_key: RwkvStatsResultMemoKey | None = None
    prediction_access = ExitStack()
    phase = "warmup"

    def stopped(
        reason: str,
        status: RwkvStatsPreparationStatus = RwkvStatsPreparationStatus.FAILED,
    ) -> RwkvStatsPreparationStatus:
        if warm_up_if_needed and status in {
            RwkvStatsPreparationStatus.PENDING,
            RwkvStatsPreparationStatus.FAILED,
        }:
            logger.warning(
                "RWKV filtered-deck scoring stopped: reason=%s phase=%s status=%s "
                "search=%r backend=%s warmup_pending=%s expected_generation=%s "
                "current_generation=%s elapsed_ms=%.1f",
                reason,
                phase,
                status.value,
                search,
                type(runtime_state._reviewer_backend).__name__,
                warmup._reviewer_backend_warmup_pending(reviewer),
                state_token.state_generation if state_token is not None else None,
                backend_access._reviewer_backend_state_generation(),
                (time.monotonic() - start) * 1000,
            )
        return status

    try:
        logger.debug("RWKV stats preparation started: search=%r", search)
        warmup_start = time.monotonic()
        prepare_backend = (
            (
                warmup._prepare_reviewer_backend_for_filtered_deck
                if allow_full_replay
                else partial(
                    warmup._prepare_reviewer_backend_for_filtered_deck,
                    allow_full_replay=False,
                )
            )
            if warm_up_if_needed
            else warmup._prepare_reviewer_backend_for_stats
        )
        warmed_up = prepare_backend(reviewer)
        # Ordinary graphs can render while RWKV warms up. Searches whose card
        # membership depends on RWKV scores must still wait for those scores.
        needs_scores = (
            warm_up_if_needed
            or prepare_instant_due
            or prepare_curve_due
            or prepare_curve_retrievability
            or search_uses_rwkv_retrievability(search)
        )
        if (
            not warmed_up
            and (wait_for_warmup or needs_scores)
            and warmup._reviewer_backend_warmup_pending(reviewer)
        ):
            phase = "warmup_wait"
            warmed_up = warmup._wait_for_reviewer_backend_warmup(
                reviewer,
                timeout_secs=(
                    None
                    if warm_up_if_needed
                    else constants._RWKV_STATS_WARMUP_WAIT_TIMEOUT_SECS
                ),
            )
            if warmed_up:
                warmed_up = prepare_backend(reviewer)
        warmup_elapsed_ms = (time.monotonic() - warmup_start) * 1000
        logger.debug(
            "RWKV stats warm-up finished: search=%r warmed_up=%s elapsed_ms=%.1f",
            search,
            warmed_up,
            warmup_elapsed_ms,
        )
        warmup_status = (
            RwkvStatsPreparationStatus.READY
            if warmed_up
            else _stats_status_after_warmup_miss(reviewer, publish_key)
        )
        if warmup_status != RwkvStatsPreparationStatus.READY:
            logger.debug(
                "RWKV stats retrievability scoring skipped: status=%s search=%r",
                warmup_status.value,
                search,
            )
            if (
                warm_up_if_needed
                and not allow_full_replay
                and warmup_status == RwkvStatsPreparationStatus.UNAVAILABLE
            ):
                return stopped("state_cold", RwkvStatsPreparationStatus.COLD), None
            if warm_up_if_needed and runtime_state._reviewer_backend is not None:
                return stopped("warmup_not_ready"), None
            return stopped("warmup_not_ready", warmup_status), None
        phase = "state_capture"
        state_token = backend_access._capture_reviewer_backend_prediction_state_token(
            reviewer
        )
        if state_token is None:
            logger.debug(
                "RWKV stats retrievability scoring skipped: "
                "backend state unavailable search=%r",
                search,
            )
            return stopped("state_unavailable"), None
        prepare_key = _rwkv_stats_prepare_key(
            reviewer,
            search if snapshot_key is None else f"{snapshot_key}\n{search}",
            state_token=state_token,
            prepare_instant_due=prepare_instant_due,
            prepare_curve_due=prepare_curve_due,
            prepare_curve_retrievability=prepare_curve_retrievability,
            wait_for_backend=warm_up_if_needed,
        )
        prepare_generation = state_token.state_generation
        memo_key = (
            _rwkv_stats_result_memo_key(reviewer, prepare_key, publish_key)
            if prepare_key is not None
            else None
        )
        # Register before looking in the memo. An owner that finishes just
        # before this claim will already have left its result there.
        if prepare_key is not None:
            prepare_future, owns_prepare = _begin_rwkv_stats_prepare(prepare_key)
            if not owns_prepare:
                phase = "shared_preparation"
                shared = _await_in_flight_rwkv_stats_prepare(
                    prepare_future,
                    memo_key,
                    search=search,
                )
                if not backend_access._reviewer_backend_prediction_state_token_is_current(
                    state_token
                ):
                    return stopped("state_changed"), None
                return shared
        if warm_up_if_needed:
            phase = "backend_access"
            # Claim access after coalescing: an existing owner may need this
            # lock to finish. Keep it through scoring and publication so a
            # competing reader cannot turn a filtered rebuild into PENDING.
            logger.debug(
                "RWKV filtered-deck scoring waiting for backend: search=%r", search
            )
            backend = prediction_access.enter_context(
                backend_access._try_reviewer_backend_prediction_access(
                    expected_state_token=state_token,
                    wait_for_access=True,
                )
            )
            if backend is None:
                backend_access._raise_reviewer_backend_prediction_unavailable(
                    state_token
                )
        # Filtered-deck builds already hold the execution lock. For Statistics,
        # only time waiting for that lock counts against the shared budget.
        wait_budget = (
            None
            if warm_up_if_needed
            else _BackendWaitBudget(constants._RWKV_STATS_BACKEND_WAIT_SECS)
        )
        phase = "search_scoring"
        search_score_start = time.monotonic()
        recent = _recent_rwkv_stats_result(memo_key) if memo_key is not None else None
        if recent is not None:
            search_score_result = recent.result
        else:
            search_score_result = _rwkv_stats_graph_scores_for_search(
                reviewer=reviewer,
                search=search,
                state_token=state_token,
                prepare_instant_due=prepare_instant_due,
                prepare_curve_due=prepare_curve_due,
                prepare_curve_retrievability=prepare_curve_retrievability,
                wait_budget=wait_budget,
            )
        search_score_elapsed_ms = (time.monotonic() - search_score_start) * 1000
        if search_score_result is not None:
            scores = search_score_result.scores
            input_build = search_score_result.input_build
            phase = "publication"
            set_start = time.monotonic()
            generation = queue_publish._set_rwkv_stats_graph_scores_if_current(
                reviewer,
                publish_key,
                scores,
                state_token=state_token,
                instant_due=prepare_instant_due,
                target_retentions_by_card_id=(
                    search_score_result.target_retentions_by_card_id
                ),
                intervening_reviews_by_card_id=(
                    search_score_result.intervening_reviews_by_card_id
                ),
                curve_due_card_ids=search_score_result.curve_due_card_ids,
                curve_scores=search_score_result.curve_scores,
                reuse_generation=recent.generation if recent is not None else 0,
                wait_budget=wait_budget,
            )
            if generation is None:
                backend_access._raise_reviewer_backend_prediction_unavailable(
                    state_token
                )
            set_elapsed_ms = (time.monotonic() - set_start) * 1000
            logger.debug(
                "prepared RWKV stats retrievability scores from backend search: "
                "search=%r memo_hit=%s loaded=%s scored=%s warmup_elapsed_ms=%.1f "
                "score_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
                search,
                recent is not None,
                input_build.parsed_cards,
                len(scores),
                warmup_elapsed_ms,
                search_score_elapsed_ms,
                set_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            if memo_key is not None:
                # Before the finally block resolves the in-flight future.
                _remember_rwkv_stats_result(
                    memo_key, search_score_result, generation, recent
                )
            prepare_status = RwkvStatsPreparationStatus.READY
            return prepare_status, search_score_result
        if not backend_access._reviewer_backend_prediction_state_token_is_current(
            state_token
        ):
            logger.debug(
                "discarded RWKV stats search fallback after state change: search=%r",
                search,
            )
            return stopped("state_changed"), None
        phase = "candidate_search"
        card_ids_start = time.monotonic()
        card_ids = graph_inputs._stats_graph_card_ids(reviewer, search)
        card_ids_elapsed_ms = (time.monotonic() - card_ids_start) * 1000
        logger.debug(
            "RWKV stats card search finished: search=%r candidates=%s elapsed_ms=%.1f",
            search,
            len(card_ids),
            card_ids_elapsed_ms,
        )
        phase = "fallback_scoring"
        score_start = time.monotonic()
        scores = _rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=card_ids,
            include_new_cards=settings._search_text_explicitly_includes_new_cards(
                search
            ),
            state_token=state_token,
        )
        score_elapsed_ms = (time.monotonic() - score_start) * 1000
        phase = "publication"
        set_start = time.monotonic()
        generation = queue_publish._set_rwkv_stats_graph_scores_if_current(
            reviewer,
            publish_key,
            scores,
            state_token=state_token,
            instant_due=prepare_instant_due,
            wait_budget=wait_budget,
        )
        if generation is None:
            backend_access._raise_reviewer_backend_prediction_unavailable(state_token)
        set_elapsed_ms = (time.monotonic() - set_start) * 1000
        logger.debug(
            "prepared RWKV stats retrievability scores: search=%r candidates=%s scored=%s "
            "warmup_elapsed_ms=%.1f card_ids_elapsed_ms=%.1f score_elapsed_ms=%.1f "
            "set_elapsed_ms=%.1f elapsed_ms=%.1f",
            search,
            len(card_ids),
            len(scores),
            warmup_elapsed_ms,
            card_ids_elapsed_ms,
            score_elapsed_ms,
            set_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
        prepare_status = RwkvStatsPreparationStatus.READY
        return prepare_status, None
    except _ReviewerBackendPredictionBusy:
        prepare_status = RwkvStatsPreparationStatus.PENDING
        logger.debug("RWKV stats retrievability scoring deferred: backend busy")
        return stopped("backend_busy", prepare_status), None
    except _ReviewerBackendPredictionAborted:
        logger.debug("RWKV stats retrievability scoring aborted: backend stale")
        return stopped("state_changed"), None
    except Exception:
        logger.exception(
            "RWKV stats retrievability scoring failed: phase=%s search=%r",
            phase,
            search,
        )
        if state_token is None:
            if _rwkv_stats_prepare_generation_is_current(prepare_generation):
                queue_publish._set_rwkv_stats_graph_scores(reviewer, publish_key, [])
        else:
            queue_publish._set_rwkv_stats_graph_scores_if_current(
                reviewer,
                publish_key,
                [],
                state_token=state_token,
            )
        return stopped("exception"), None
    finally:
        try:
            prediction_access.close()
        finally:
            if owns_prepare and prepare_key is not None and prepare_future is not None:
                _finish_rwkv_stats_prepare(
                    prepare_key,
                    prepare_future,
                    prepare_status,
                )


def filtered_deck_rwkv_need(
    config: FilteredDeckConfig,
    *,
    instant_due_enabled: bool = False,
) -> FilteredDeckRwkvNeed:
    """Classify RWKV use in the active filters, with membership taking priority.

    With `instant_due_enabled` (some preset uses RWKV-Instant), `is:due` needs
    RWKV scores too.
    """

    terms = [term for term in config.search_terms[:2] if term.limit > 0]
    if any(
        search_uses_rwkv_retrievability(term.search)
        or _search_uses_rwkv_instant_due(term.search)
        or _search_uses_rwkv_curve_due(term.search)
        or (instant_due_enabled and _search_uses_smart_due(term.search))
        for term in terms
    ):
        return FilteredDeckRwkvNeed.SEARCH
    if any(
        term.order in constants._FILTERED_DECK_RETRIEVABILITY_ORDERS for term in terms
    ):
        return FilteredDeckRwkvNeed.ORDER
    return FilteredDeckRwkvNeed.NONE


def prepare_filtered_deck_retrievability_scores(
    reviewer: object,
    config: FilteredDeckConfig,
    *,
    allow_full_replay: bool = True,
) -> RwkvStatsPreparationStatus | None:
    """Prepare RWKV scores needed by a filtered deck's filters and ordering."""

    terms = [term for term in config.search_terms[:2] if term.limit > 0]
    smart_due = any(
        _search_uses_smart_due(term.search) for term in terms
    ) and rwkv_instant_due_enabled(reviewer)
    prepare_instant_due = smart_due or any(
        _search_uses_rwkv_instant_due(term.search) for term in terms
    )
    prepare_curve_due = any(_search_uses_rwkv_curve_due(term.search) for term in terms)
    prepare_curve_retrievability = any(
        _search_uses_rwkv_curve_retrievability(term.search) for term in terms
    )
    if (
        filtered_deck_rwkv_need(config, instant_due_enabled=smart_due)
        is FilteredDeckRwkvNeed.NONE
    ):
        return None

    col = common._collection(reviewer)
    build_search_string = getattr(col, "build_search_string", None)
    if not callable(build_search_string):
        return RwkvStatsPreparationStatus.UNAVAILABLE

    from anki.errors import SearchError

    try:
        search = build_search_string(
            *(term.search for term in terms),
            joiner="OR",
        )
        # The filtered-deck build never includes suspended cards.
        search = build_search_string(search, "-is:suspended")
    except SearchError:
        # A typo in a filter is not an RWKV failure: let Anki report the
        # invalid search as it does for any filtered deck.
        logger.info(
            "RWKV filtered-deck scoring stopped: reason=invalid_search searches=%r",
            [term.search for term in terms],
        )
        raise
    except Exception:
        logger.warning(
            "RWKV filtered-deck scoring stopped: reason=candidate_search_failed "
            "phase=candidate_search status=failed searches=%r",
            [term.search for term in terms],
            exc_info=True,
        )
        return RwkvStatsPreparationStatus.FAILED

    return prepare_stats_retrievability_scores(
        reviewer,
        search,
        warm_up_if_needed=True,
        allow_full_replay=allow_full_replay,
        prepare_instant_due=prepare_instant_due,
        prepare_curve_due=prepare_curve_due,
        prepare_curve_retrievability=prepare_curve_retrievability,
        snapshot_key=constants.RWKV_FILTERED_BUILD_SNAPSHOT_KEY,
    )


def _rwkv_stats_prepare_key(
    reviewer: object,
    search: str,
    *,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    wait_for_backend: bool = False,
) -> RwkvStatsPrepareKey | None:
    warmup_key = backend_access._reviewer_backend_warmup_key(reviewer)
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    if warmup_key is None or not isinstance(days_elapsed, int):
        return None

    backend_id, collection_id = warmup_key
    if state_token is not None:
        if backend_id != id(state_token.backend):
            return None
        if common._collection(reviewer) is not state_token.collection:
            return None
        if (
            state_token.resident_state_key is not None
            and warmup_key != state_token.resident_state_key
        ):
            return None
    return (
        backend_id,
        collection_id,
        (
            id(state_token.collection_backend)
            if state_token is not None
            else id(getattr(common._collection(reviewer), "_backend", None))
        ),
        days_elapsed,
        (
            state_token.backend_assignment_generation
            if state_token is not None
            else runtime_state._reviewer_backend_assignment_generation
        ),
        (
            state_token.state_generation
            if state_token is not None
            else backend_access._reviewer_backend_state_generation()
        ),
        (
            state_token.resident_state_generation
            if state_token is not None
            and state_token.resident_state_generation is not None
            else -1
        ),
        state_token.resident_state_ready if state_token is not None else False,
        (
            state_token.dynamic_desired_retention_generation
            if state_token is not None
            else runtime_state._dynamic_desired_retention_generation
        ),
        (
            state_token.study_queue_generation
            if state_token is not None
            else runtime_state._rwkv_study_queue_generation
        ),
        search,
        prepare_instant_due,
        prepare_curve_due,
        prepare_curve_retrievability,
        wait_for_backend,
    )


def _begin_rwkv_stats_prepare(
    key: RwkvStatsPrepareKey,
) -> tuple[Future[RwkvStatsPreparationStatus], bool]:
    with runtime_state._rwkv_stats_prepare_lock:
        future = runtime_state._rwkv_stats_prepare_in_flight.get(key)
        if future is not None:
            return future, False

        future = Future()
        runtime_state._rwkv_stats_prepare_in_flight[key] = future
        return future, True


def _finish_rwkv_stats_prepare(
    key: RwkvStatsPrepareKey,
    future: Future[RwkvStatsPreparationStatus],
    status: RwkvStatsPreparationStatus,
) -> None:
    if not future.done():
        future.set_result(status)
    with runtime_state._rwkv_stats_prepare_lock:
        if runtime_state._rwkv_stats_prepare_in_flight.get(key) is future:
            del runtime_state._rwkv_stats_prepare_in_flight[key]


def _rwkv_stats_result_memo_key(
    reviewer: object,
    prepare_key: RwkvStatsPrepareKey,
    publish_key: str,
) -> RwkvStatsResultMemoKey | None:
    collection_mod = cache_metadata._rwkv_collection_modified(reviewer)
    if collection_mod is None:
        return None
    return (prepare_key, publish_key, collection_mod)


def _purge_expired_rwkv_stats_results_locked(now: float) -> None:
    expired = [
        key
        for key, entry in runtime_state._rwkv_stats_result_memo.items()
        if now - entry.stored_at >= constants._RWKV_STATS_RESULT_MEMO_TTL_SECS
    ]
    for key in expired:
        del runtime_state._rwkv_stats_result_memo[key]


def _remember_rwkv_stats_result(
    key: RwkvStatsResultMemoKey,
    result: RwkvStatsSearchScoreResult,
    generation: int,
    recent: _RwkvStatsMemoEntry | None,
) -> None:
    if recent is not None:
        # A reinstallation after eviction must not extend the expiry time or
        # resurrect an invalidated memo entry.
        if generation != recent.generation:
            with runtime_state._rwkv_stats_result_memo_lock:
                if runtime_state._rwkv_stats_result_memo.get(key) is recent:
                    runtime_state._rwkv_stats_result_memo[key] = replace(
                        recent, generation=generation
                    )
        return
    # Keep the counters only: the per-card inputs are large and no reader of
    # a reused result needs them.
    slim_result = replace(
        result,
        input_build=replace(
            result.input_build,
            inputs_by_batch_size={},
            elapsed_since_secs_by_card_id={},
        ),
    )
    now = time.monotonic()
    with runtime_state._rwkv_stats_result_memo_lock:
        _purge_expired_rwkv_stats_results_locked(now)
        runtime_state._rwkv_stats_result_memo[key] = _RwkvStatsMemoEntry(
            slim_result, generation, now
        )
        runtime_state._rwkv_stats_result_memo.move_to_end(key)
        while (
            len(runtime_state._rwkv_stats_result_memo)
            > constants._RWKV_STATS_RESULT_MEMO_LIMIT
        ):
            runtime_state._rwkv_stats_result_memo.popitem(last=False)


def _recent_rwkv_stats_result(
    key: RwkvStatsResultMemoKey,
) -> _RwkvStatsMemoEntry | None:
    """Return a remembered READY result and its Rust snapshot generation."""

    now = time.monotonic()
    with runtime_state._rwkv_stats_result_memo_lock:
        _purge_expired_rwkv_stats_results_locked(now)
        entry = runtime_state._rwkv_stats_result_memo.get(key)
        if entry is None:
            return None
        runtime_state._rwkv_stats_result_memo.move_to_end(key)
    return entry


def _await_in_flight_rwkv_stats_prepare(
    future: Future[RwkvStatsPreparationStatus],
    memo_key: RwkvStatsResultMemoKey | None,
    *,
    search: str,
) -> tuple[RwkvStatsPreparationStatus, RwkvStatsSearchScoreResult | None]:
    wait_start = time.monotonic()
    logger.debug(
        "RWKV stats preparation waiting for in-flight result: search=%r",
        search,
    )
    status = future.result()
    logger.debug(
        "RWKV stats preparation reused in-flight result: search=%r "
        "status=%s elapsed_ms=%.1f",
        search,
        status.value,
        (time.monotonic() - wait_start) * 1000,
    )
    if status != RwkvStatsPreparationStatus.READY or memo_key is None:
        return status, None
    # The owner remembers a READY result before it resolves the future.
    recent = _recent_rwkv_stats_result(memo_key)
    return status, recent.result if recent is not None else None


def _rwkv_stats_prepare_generation_is_current(
    expected_generation: int | None,
) -> bool:
    return (
        expected_generation is None
        or expected_generation == backend_access._reviewer_backend_state_generation()
    )


def _rwkv_stats_graph_prebuilt_input_scores(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    include_new_cards: bool,
    timing: object,
    start: float,
    use_input_scoring: bool,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> tuple[list[tuple[int, float]] | None, bool]:
    if not use_input_scoring:
        return None, False

    input_build = input_batches._rwkv_review_input_batches_for_ids(
        reviewer=reviewer,
        card_ids=card_ids,
        timing=timing,
        reason="stats graph",
        include_suspended_review=True,
        supported_state_filter=True,
        include_new_cards=include_new_cards,
    )
    if input_build is None:
        return None, True

    input_scores_accum: list[tuple[int, float]] = []
    queue_score_cache = queue_scores._fresh_rwkv_review_queue_score_map(reviewer)
    queue_score_hits = 0
    score_start = time.monotonic()
    for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        cached_scores, inputs_by_card_id = queue_scores._split_rwkv_queue_score_hits(
            inputs_by_card_id,
            queue_score_cache,
        )
        queue_score_hits += len(cached_scores)
        input_scores_accum.extend(cached_scores)
        if not inputs_by_card_id:
            continue

        input_scores = prediction_batches._rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=batch_size,
            state_token=state_token,
        )
        if input_scores is None:
            return None, False
        input_scores_accum.extend(input_scores)

    score_elapsed_ms = (time.monotonic() - score_start) * 1000
    logger.debug(
        "RWKV stats graph inputs scored: card_ids=%s loaded=%s "
        "unsupported_state=%s with_state=%s disabled_config=%s "
        "enabled=%s scored=%s queue_score_hits=%s deck_configs=%s batches=%s "
        "preset_elapsed_ms=%.1f load_elapsed_ms=%.1f "
        "candidate_elapsed_ms=%.1f score_elapsed_ms=%.1f "
        "elapsed_ms=%.1f",
        len(card_ids),
        input_build.parsed_cards,
        input_build.parsed_cards - input_build.cards_with_state,
        input_build.cards_with_state,
        input_build.disabled_config_cards,
        input_build.eligible_cards,
        len(input_scores_accum),
        queue_score_hits,
        input_build.deck_configs,
        {
            batch_size: len(inputs_by_card_id)
            for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items()
        },
        input_build.preset_elapsed_ms,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        score_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return input_scores_accum, True


def _rwkv_stats_graph_scores(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    include_new_cards: bool = False,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[tuple[int, float]]:
    start = time.monotonic()
    timing = common._timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return []

    use_input_scoring = prediction_batches._reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    )
    input_scores, use_input_scoring = _rwkv_stats_graph_prebuilt_input_scores(
        reviewer=reviewer,
        card_ids=card_ids,
        include_new_cards=include_new_cards,
        timing=timing,
        start=start,
        use_input_scoring=use_input_scoring,
        state_token=state_token,
    )
    if input_scores is not None:
        return input_scores

    deck_configs: dict[int, dict[str, object] | None] = {}
    candidates_by_batch_size: dict[int, list[RwkvReviewCandidate]] = {}
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    preset_elapsed_ms = 0.0
    load_start = time.monotonic()
    loaded_cards = graph_inputs._stats_graph_cards_for_ids(reviewer, card_ids)
    load_elapsed_ms = (time.monotonic() - load_start) * 1000
    candidate_start = time.monotonic()
    unsupported_state_cards = 0
    disabled_config_cards = 0
    cards_with_state = 0
    eligible_cards: list[
        tuple[
            RwkvStatsGraphCard,
            dict[str, object],
            tuple[object, str | None, int | None, int | None],
            int,
        ]
    ] = []
    for card in loaded_cards:
        state_fields = graph_inputs._rwkv_state_fields_for_stats_graph_card(
            card,
            timing,
            include_suspended_review=True,
        )
        if state_fields[0] is graph_inputs._UNSUPPORTED_RWKV_STATE:
            unsupported_state_cards += 1
            continue
        cards_with_state += 1

        deck_id = card.current_deck_id()
        if deck_id not in deck_configs:
            deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
            deck_configs[deck_id] = (
                deck_config
                if isinstance(deck_config, dict)
                and settings._rwkv_review_config_active(deck_config)
                else None
            )

        deck_config = deck_configs[deck_id]
        if deck_config is None:
            disabled_config_cards += 1
            continue

        if settings._rwkv_review_first_review_elapsed_from_card_creation(deck_config):
            state_fields = graph_inputs._rwkv_state_fields_for_stats_graph_card(
                card,
                timing,
                include_suspended_review=True,
                first_review_elapsed_from_card_creation=True,
            )
        batch_size = settings._rwkv_review_batch_size(deck_config)
        eligible_cards.append((card, deck_config, state_fields, batch_size))

    preset_start = time.monotonic()
    preset_ids_by_card = presets._resolved_fsrs_preset_ids(
        reviewer,
        [card.id for card, _, _, _ in eligible_cards],
    )
    preset_elapsed_ms = (time.monotonic() - preset_start) * 1000
    for card, deck_config, state_fields, batch_size in eligible_cards:
        if use_input_scoring:
            review_input = graph_inputs._rwkv_review_input_for_stats_graph_card(
                card=card,
                deck_config=deck_config,
                timing=timing,
                resolved_preset_id=preset_ids_by_card.get(card.id),
                include_suspended_review=True,
                state_fields=state_fields,
            )
            if review_input is not None:
                inputs_by_batch_size.setdefault(batch_size, []).append(
                    (card.id, review_input)
                )
            continue

        states = graph_inputs._stats_graph_scheduling_states(
            card,
            timing,
            include_suspended_review=True,
        )
        if states is None:
            unsupported_state_cards += 1
            continue

        context = graph_inputs._stats_graph_reviewer_context(
            deck_config=deck_config,
            states=states,
            timing=timing,
            resolved_preset_id=preset_ids_by_card.get(card.id),
        )
        candidates_by_batch_size.setdefault(batch_size, []).append(
            RwkvReviewCandidate(reviewer=context, card=card)
        )

    scores: list[tuple[int, float]] = []
    score_start = time.monotonic()
    if use_input_scoring:
        for batch_size, inputs_by_card_id in inputs_by_batch_size.items():
            input_scores = prediction_batches._rwkv_review_scores_for_inputs(
                inputs_by_card_id,
                batch_size=batch_size,
                state_token=state_token,
            )
            if input_scores is None:
                use_input_scoring = False
                break
            scores.extend(input_scores)

    if not use_input_scoring:
        for batch_size, candidates in candidates_by_batch_size.items():
            scores.extend(
                prediction_batches._rwkv_review_scores_for_candidates(
                    candidates,
                    batch_size=batch_size,
                    state_token=state_token,
                )
            )
    score_elapsed_ms = (time.monotonic() - score_start) * 1000
    candidate_elapsed_ms = (time.monotonic() - candidate_start) * 1000
    logger.debug(
        "RWKV stats graph candidates scored: card_ids=%s loaded=%s "
        "unsupported_state=%s with_state=%s disabled_config=%s enabled=%s "
        "scored=%s deck_configs=%s batches=%s "
        "preset_elapsed_ms=%.1f load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "score_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(card_ids),
        len(loaded_cards),
        unsupported_state_cards,
        cards_with_state,
        disabled_config_cards,
        len(eligible_cards),
        len(scores),
        len(deck_configs),
        (
            {
                batch_size: len(inputs_by_card_id)
                for batch_size, inputs_by_card_id in inputs_by_batch_size.items()
            }
            if use_input_scoring
            else {
                batch_size: len(candidates)
                for batch_size, candidates in candidates_by_batch_size.items()
            }
        ),
        preset_elapsed_ms,
        load_elapsed_ms,
        candidate_elapsed_ms,
        score_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _rwkv_stats_graph_scores_for_search(
    *,
    reviewer: object,
    search: str,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    wait_budget: _BackendWaitBudget | None = None,
) -> RwkvStatsSearchScoreResult | None:
    start = time.monotonic()
    if not prediction_batches._reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    ):
        return None

    input_build = input_batches._rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=search,
        include_suspended_review=True,
    )
    if input_build is None:
        return None
    if prepare_instant_due or prepare_curve_due:
        input_build = queue_context._resolve_dynamic_desired_retentions_for_input_build(
            reviewer,
            input_build,
        )

    scores: list[tuple[int, float]] = []
    curve_scores: list[tuple[int, float]] = []
    fully_predicted_card_ids: set[int] = set()
    curve_due_card_ids: set[int] = set()
    queue_score_cache = queue_scores._fresh_rwkv_review_queue_score_map(reviewer)
    queue_score_hits = 0
    score_start = time.monotonic()

    if prepare_curve_due or prepare_curve_retrievability:
        curve_input_build = settings._rwkv_curve_enabled_input_build(
            reviewer, input_build
        )
        for inputs_by_card_id in curve_input_build.inputs_by_batch_size.values():
            for batch in common._chunks(
                inputs_by_card_id,
                constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
            ):
                predictions = prediction_batches._rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=constants._RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                    state_token=state_token,
                    wait_budget=wait_budget,
                )
                if predictions is None:
                    return None
                for (card_id, review_input), prediction in zip(
                    batch,
                    predictions,
                    strict=True,
                ):
                    retrievability = (
                        prediction.retrievability if prediction is not None else None
                    )
                    if not _valid_probability(retrievability):
                        continue
                    scores.append((card_id, retrievability))
                    fully_predicted_card_ids.add(card_id)
                    curve_retrievability = (
                        prediction.curve_retrievability
                        if prediction is not None
                        else None
                    )
                    if _valid_probability(curve_retrievability):
                        curve_scores.append((card_id, curve_retrievability))
                    elapsed_days = review_input.current_elapsed_days
                    current_interval = prediction.current_interval
                    if (
                        review_input.card_type == CARD_TYPE_REV
                        and review_input.card_queue == QUEUE_TYPE_REV
                        and isinstance(elapsed_days, int)
                        and isinstance(current_interval, int)
                        and elapsed_days >= current_interval
                    ):
                        curve_due_card_ids.add(card_id)

    for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        inputs_by_card_id = [
            item
            for item in inputs_by_card_id
            if item[0] not in fully_predicted_card_ids
        ]
        cached_scores, inputs_by_card_id = queue_scores._split_rwkv_queue_score_hits(
            inputs_by_card_id,
            queue_score_cache,
        )
        queue_score_hits += len(cached_scores)
        scores.extend(cached_scores)
        if not inputs_by_card_id:
            continue

        input_scores = prediction_batches._rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=batch_size,
            state_token=state_token,
            wait_budget=wait_budget,
        )
        if input_scores is None:
            return None
        scores.extend(input_scores)

    score_elapsed_ms = (time.monotonic() - score_start) * 1000
    logger.debug(
        "RWKV stats graph search inputs scored: search=%r loaded=%s "
        "unsupported_state=%s with_state=%s disabled_config=%s enabled=%s "
        "scored=%s queue_score_hits=%s deck_configs=%s batches=%s "
        "load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "score_elapsed_ms=%.1f elapsed_ms=%.1f",
        search,
        input_build.parsed_cards,
        input_build.parsed_cards - input_build.cards_with_state,
        input_build.cards_with_state,
        input_build.disabled_config_cards,
        input_build.eligible_cards,
        len(scores),
        queue_score_hits,
        input_build.deck_configs,
        {
            batch_size: len(inputs_by_card_id)
            for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items()
        },
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        score_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    prepare_due = prepare_instant_due or prepare_curve_due
    return RwkvStatsSearchScoreResult(
        scores=scores,
        curve_scores=curve_scores,
        input_build=input_build,
        target_retentions_by_card_id=(
            queue_context._rwkv_review_input_build_target_retentions_by_card_id(
                input_build
            )
            if prepare_due
            else {}
        ),
        intervening_reviews_by_card_id=(
            _rwkv_filtered_deck_intervening_reviews_by_card_id(
                reviewer,
                queue_context._rwkv_review_input_build_inputs(input_build),
            )
            if prepare_instant_due
            else {}
        ),
        curve_due_card_ids=frozenset(curve_due_card_ids),
    )


def _rwkv_filtered_deck_intervening_reviews_by_card_id(
    reviewer: object,
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
) -> dict[int, int]:
    card_ids_by_deck_id: dict[int, set[int]] = {}
    for card_id, review_input in inputs_by_card_id:
        deck_id = review_input.identity.deck_id
        if isinstance(deck_id, int):
            card_ids_by_deck_id.setdefault(deck_id, set()).add(card_id)

    intervening_reviews_by_card_id: dict[int, int] = {}
    for deck_id, card_ids in card_ids_by_deck_id.items():
        intervening_reviews_by_card_id.update(
            (card_id, intervening_reviews)
            for card_id, intervening_reviews in queue_publish._queue_intervening_reviews_by_card_id(
                reviewer,
                deck_id,
            ).items()
            if card_id in card_ids
        )
    return intervening_reviews_by_card_id
