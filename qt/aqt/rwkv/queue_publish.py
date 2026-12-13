# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Publish queue, deck count and graph scores to the collection."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet

from anki import scheduler_pb2
from anki.utils import ids2str
from aqt.rwkv import (
    backend_access,
    common,
    queue_context,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv.backend_access import _BackendWaitBudget
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewQueueScoreConfigKey,
    _ReviewerBackendPredictionStateToken,
)
from aqt.rwkv_recall import _valid_probability


def _set_rwkv_review_queue_scores(
    reviewer: object,
    deck_id: int,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    fresh_for_backend_state: bool = True,
    collection_backend: object | None = None,
    collection: object | None = None,
    collection_owner: object | None = None,
    score_config_key: RwkvReviewQueueScoreConfigKey | None = None,
    is_current: Callable[[], bool] | None = None,
) -> bool:
    if collection is None:
        collection = common._collection(reviewer)
    scoped_reviewer = common._reviewer_scoped_to_collection(reviewer, collection)
    backend = (
        collection_backend
        if collection_backend is not None
        else getattr(collection, "_backend", None)
    )
    request = _rwkv_score_request(
        scoped_reviewer,
        deck_id,
        scores,
        target_retentions_by_card_id=target_retentions_by_card_id,
    )
    if scores and score_config_key is None:
        score_config_key = queue_context._rwkv_review_queue_score_config_key(
            scoped_reviewer,
            deck_id,
        )
    if not common._rwkv_collection_identity_is_current(
        collection_owner=collection_owner,
        collection=collection,
        collection_backend=backend,
    ):
        return False

    target_retentions_by_card_id = target_retentions_by_card_id or {}
    with runtime_state._reviewer_backend_state_lock:
        if (
            not common._rwkv_collection_identity_is_current(
                collection_owner=collection_owner,
                collection=collection,
                collection_backend=backend,
            )
            or is_current is not None
            and not is_current()
        ):
            return False
        set_scores_raw = getattr(backend, "set_rwkv_review_queue_scores_raw", None)
        if callable(set_scores_raw):
            set_scores_raw(request.SerializeToString())
        else:
            set_scores = getattr(backend, "set_rwkv_review_queue_scores", None)
            if not callable(set_scores):
                return False

            set_scores(
                deck_id=deck_id,
                scores=list(request.scores),
            )
        if (
            not common._rwkv_collection_identity_is_current(
                collection_owner=collection_owner,
                collection=collection,
                collection_backend=backend,
            )
            or is_current is not None
            and not is_current()
        ):
            return False
        queue_context._ensure_rwkv_review_collection_scope(scoped_reviewer)
        queue_context._clear_rwkv_review_queue_score_cache()
        if scores:
            assert score_config_key is not None
            runtime_state._rwkv_review_queue_score_maps[deck_id] = {
                card_id: retrievability for card_id, retrievability in scores
            }
            targets_for_scores = {
                card_id: target_retention
                for card_id, _ in scores
                if (target_retention := target_retentions_by_card_id.get(card_id))
                is not None
                and _valid_probability(target_retention)
            }
            if targets_for_scores:
                runtime_state._rwkv_review_queue_target_maps[deck_id] = (
                    targets_for_scores
                )
            runtime_state._rwkv_review_queue_score_config_keys[deck_id] = (
                score_config_key
            )
            if fresh_for_backend_state:
                runtime_state._rwkv_review_queue_score_generations[deck_id] = (
                    backend_access._reviewer_backend_state_generation()
                )
    return True


def _patch_answered_card_rwkv_review_queue_score(
    reviewer: object,
    deck_id: int,
    card_id: int,
    retrievability: float | None,
    *,
    target_retention: float | None,
) -> bool:
    backend = getattr(common._collection(reviewer), "_backend", None)
    request_type = getattr(
        scheduler_pb2,
        "RwkvAnsweredCardQueueScorePatchRequest",
        None,
    )
    if request_type is None:
        return False

    request = request_type(deck_id=deck_id, card_id=card_id)
    if retrievability is not None:
        score_request = _rwkv_score_request(
            reviewer,
            deck_id,
            [(card_id, retrievability)],
            target_retentions_by_card_id=(
                {card_id: target_retention} if target_retention is not None else None
            ),
        )
        request.score.CopyFrom(score_request.scores[0])

    patch_raw = getattr(
        backend,
        "patch_answered_card_rwkv_review_queue_score_raw",
        None,
    )
    if callable(patch_raw):
        patch_raw(request.SerializeToString())
    else:
        patch = getattr(
            backend,
            "patch_answered_card_rwkv_review_queue_score",
            None,
        )
        if not callable(patch):
            return False
        patch(
            deck_id=deck_id,
            card_id=card_id,
            score=request.score if request.HasField("score") else None,
        )

    scores = runtime_state._rwkv_review_queue_score_maps.get(deck_id)
    if scores is not None:
        if retrievability is None:
            scores.pop(card_id, None)
        else:
            scores[card_id] = retrievability
        if not scores:
            runtime_state._rwkv_review_queue_score_maps.pop(deck_id, None)
            runtime_state._rwkv_review_queue_score_config_keys.pop(deck_id, None)

    targets = runtime_state._rwkv_review_queue_target_maps.get(deck_id)
    if target_retention is None:
        if targets is not None:
            targets.pop(card_id, None)
            if not targets:
                runtime_state._rwkv_review_queue_target_maps.pop(deck_id, None)
    else:
        runtime_state._rwkv_review_queue_target_maps.setdefault(deck_id, {})[
            card_id
        ] = target_retention
    runtime_state._rwkv_review_queue_score_generations.pop(deck_id, None)
    return True


def _rwkv_score_request(
    reviewer: object,
    deck_id: int,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
) -> scheduler_pb2.RwkvReviewQueueScoresRequest:
    request = scheduler_pb2.RwkvReviewQueueScoresRequest(deck_id=deck_id)
    intervening_reviews_by_card_id = (
        _queue_intervening_reviews_by_card_id(reviewer, deck_id) if scores else {}
    )
    target_retentions_by_card_id = target_retentions_by_card_id or {}
    for card_id, retrievability in scores:
        score = request.scores.add(card_id=card_id, retrievability=retrievability)
        intervening_reviews = intervening_reviews_by_card_id.get(card_id)
        if intervening_reviews is not None:
            score.intervening_reviews = intervening_reviews
        target_retention = target_retentions_by_card_id.get(card_id)
        if _valid_probability(target_retention):
            score.target_retention = target_retention
    return request


def _set_rwkv_deck_count_scores(
    reviewer: object,
    deck_id: int,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    collection_backend: object | None = None,
    collection: object | None = None,
    collection_owner: object | None = None,
    is_current: Callable[[], bool] | None = None,
) -> bool:
    if collection is None:
        collection = common._collection(reviewer)
    scoped_reviewer = common._reviewer_scoped_to_collection(reviewer, collection)
    backend = (
        collection_backend
        if collection_backend is not None
        else getattr(collection, "_backend", None)
    )
    requests = [
        _rwkv_score_request(
            scoped_reviewer,
            deck_id,
            scores,
            target_retentions_by_card_id=target_retentions_by_card_id,
        )
    ]
    child_ids = [
        child_id
        for child_id in review_history._deck_tree_ids(scoped_reviewer, deck_id)
        if child_id != deck_id
    ]
    if child_ids:
        # Predictions are shared, but repeat spacing uses the same history as
        # opening each deck. Passing the parent's intervening counts to a child
        # would incorrectly include answers from its siblings.
        card_decks = (
            dict(
                getattr(collection, "db").all(
                    f"select id, did from cards where id in {ids2str([card_id for card_id, _ in scores])}"
                )
            )
            if scores
            else {}
        )
        for child_id in child_ids:
            scope = set(review_history._deck_tree_ids(scoped_reviewer, child_id))
            child_scores = [
                (card_id, score)
                for card_id, score in scores
                if card_decks.get(card_id) in scope
            ]
            requests.append(
                _rwkv_score_request(
                    scoped_reviewer,
                    child_id,
                    child_scores,
                    target_retentions_by_card_id=target_retentions_by_card_id,
                )
            )
    if not common._rwkv_collection_identity_is_current(
        collection_owner=collection_owner,
        collection=collection,
        collection_backend=backend,
    ):
        return False

    with runtime_state._reviewer_backend_state_lock:
        if (
            not common._rwkv_collection_identity_is_current(
                collection_owner=collection_owner,
                collection=collection,
                collection_backend=backend,
            )
            or is_current is not None
            and not is_current()
        ):
            return False
        set_scores_raw = getattr(backend, "set_rwkv_deck_count_scores_raw", None)
        set_scores = getattr(backend, "set_rwkv_deck_count_scores", None)
        if not callable(set_scores_raw) and not callable(set_scores):
            return False
        for request in requests:
            if callable(set_scores_raw):
                set_scores_raw(request.SerializeToString())
            else:
                assert callable(set_scores)
                set_scores(deck_id=request.deck_id, scores=list(request.scores))
        return common._rwkv_collection_identity_is_current(
            collection_owner=collection_owner,
            collection=collection,
            collection_backend=backend,
        ) and (is_current is None or is_current())


def _queue_intervening_reviews_by_card_id(
    reviewer: object,
    deck_id: int,
) -> dict[int, int]:
    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if not isinstance(deck_config, dict):
        return {}

    min_intervening_reviews = settings._rwkv_review_min_intervening_reviews(deck_config)
    if min_intervening_reviews <= 0:
        return {}

    intervening_reviews = {
        card_id: reviews
        for card_id, reviews in _session_intervening_reviews_by_card_id(
            reviewer,
            max_intervening_reviews=min_intervening_reviews - 1,
        ).items()
        if reviews < min_intervening_reviews
    }
    intervening_reviews.update(
        _revlog_intervening_reviews_by_card_id(
            reviewer,
            deck_id,
            min_intervening_reviews,
        )
    )
    return intervening_reviews


def _revlog_intervening_reviews_by_card_id(
    reviewer: object,
    deck_id: int,
    review_count: int,
) -> dict[int, int]:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows) or review_count <= 0:
        return {}

    deck_ids = review_history._deck_tree_ids(reviewer, deck_id)
    effective_deck_sql = "(case when c.odid != 0 then c.odid else c.did end)"
    deck_clause = f"and {effective_deck_sql} in {ids2str(deck_ids)}" if deck_ids else ""
    try:
        rows = all_rows(
            f"""
select r.cid
from revlog r
join cards c on c.id = r.cid
where {review_history._rwkv_historical_answer_sql_condition("r")}
  {deck_clause}
order by r.id desc, r.cid desc
limit ?
""",
            review_count,
        )
    except Exception:
        logger.debug(
            "failed to read recent RWKV review cards: deck_id=%s review_count=%s",
            deck_id,
            review_count,
        )
        return {}

    intervening_reviews: dict[int, int] = {}
    for index, row in enumerate(rows):
        card_id = common._valid_card_id(row[0] if isinstance(row, Sequence) else row)
        if card_id is not None and card_id not in intervening_reviews:
            intervening_reviews[card_id] = index
    return intervening_reviews


def _session_intervening_reviews_by_card_id(
    reviewer: object,
    *,
    max_intervening_reviews: int | None = None,
) -> dict[int, int]:
    answered_ids = queue_context._session_answered_ids(
        reviewer,
        max_items=(
            max_intervening_reviews + 1 if max_intervening_reviews is not None else None
        ),
    )
    if not answered_ids:
        return {}

    last_answer_index_by_card_id: dict[int, int] = {}
    for index, card_id in enumerate(answered_ids):
        last_answer_index_by_card_id[card_id] = index

    answered_count = len(answered_ids)
    return {
        card_id: max(0, answered_count - answer_index - 1)
        for card_id, answer_index in last_answer_index_by_card_id.items()
    }


def _set_rwkv_stats_graph_scores(
    reviewer: object,
    search: str,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    intervening_reviews_by_card_id: Mapping[int, int] | None = None,
    curve_due_card_ids: AbstractSet[int] = frozenset(),
    curve_retrievabilities_by_card_id: Mapping[int, float] | None = None,
    instant_due: bool = False,
    collection_backend: object | None = None,
) -> int:
    if collection_backend is None:
        mw = getattr(reviewer, "mw", None)
        col = getattr(mw, "col", None)
        collection_backend = getattr(col, "_backend", None)
    set_scores = getattr(
        collection_backend,
        "set_rwkv_stats_graph_scores",
        None,
    )
    if not callable(set_scores):
        return 0

    target_retentions_by_card_id = target_retentions_by_card_id or {}
    intervening_reviews_by_card_id = intervening_reviews_by_card_id or {}
    curve_retrievabilities_by_card_id = curve_retrievabilities_by_card_id or {}
    score_messages: list[scheduler_pb2.RwkvStatsGraphScoresRequest.Score] = []
    for card_id, retrievability in scores:
        score = scheduler_pb2.RwkvStatsGraphScoresRequest.Score(
            card_id=card_id,
            retrievability=retrievability,
        )
        target_retention = target_retentions_by_card_id.get(card_id)
        if _valid_probability(target_retention):
            score.target_retention = target_retention
        intervening_reviews = intervening_reviews_by_card_id.get(card_id)
        if isinstance(intervening_reviews, int) and intervening_reviews >= 0:
            score.intervening_reviews = intervening_reviews
        if card_id in curve_due_card_ids:
            score.curve_due = True
        curve_retrievability = curve_retrievabilities_by_card_id.get(card_id)
        if _valid_probability(curve_retrievability):
            score.curve_retrievability = curve_retrievability
        score_messages.append(score)

    return set_scores(
        search=search,
        scores=score_messages,
        instant_due=instant_due,
    )


def _set_rwkv_stats_graph_scores_if_current(
    reviewer: object,
    search: str,
    scores: Sequence[tuple[int, float]],
    *,
    state_token: _ReviewerBackendPredictionStateToken,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    intervening_reviews_by_card_id: Mapping[int, int] | None = None,
    curve_due_card_ids: AbstractSet[int] = frozenset(),
    curve_scores: Sequence[tuple[int, float]] = (),
    instant_due: bool = False,
    reuse_generation: int = 0,
    wait_budget: _BackendWaitBudget | None = None,
) -> int | None:
    """Return the installed generation, or None if publication was unsafe.

    Without a wait budget, a busy backend fails publication immediately.
    """

    if (
        getattr(reviewer, "mw", None) is not state_token.collection_owner
        or state_token.collection_backend is None
    ):
        return None
    with backend_access._try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
        wait_budget=wait_budget,
    ) as backend:
        if backend is None:
            return None
        with runtime_state._reviewer_backend_state_lock:
            if not backend_access._reviewer_backend_prediction_access_is_current(
                backend,
                expected_state_token=state_token,
            ) or not backend_access._rwkv_review_queue_context_epochs_are_current(
                state_token
            ):
                return None
            reuse = getattr(
                state_token.collection_backend, "reuse_rwkv_stats_graph_scores", None
            )
            if reuse_generation and callable(reuse) and reuse(reuse_generation):
                return reuse_generation
            return _set_rwkv_stats_graph_scores(
                reviewer,
                search,
                scores,
                target_retentions_by_card_id=target_retentions_by_card_id,
                intervening_reviews_by_card_id=intervening_reviews_by_card_id,
                curve_due_card_ids=curve_due_card_ids,
                curve_retrievabilities_by_card_id=dict(curve_scores),
                instant_due=instant_due,
                collection_backend=state_token.collection_backend,
            )


def _set_rwkv_card_info_score(
    reviewer: object,
    card_id: int,
    retrievability: float | None,
    curve_retrievability: float | None = None,
    *,
    collection_backend: object | None = None,
) -> None:
    backend = (
        collection_backend
        if collection_backend is not None
        else getattr(common._collection(reviewer), "_backend", None)
    )
    set_score = getattr(backend, "set_rwkv_card_info_score", None)
    if not callable(set_score):
        return

    request = scheduler_pb2.RwkvCardInfoScoreRequest(card_id=card_id)
    if retrievability is not None:
        request.retrievability = retrievability
    if curve_retrievability is not None:
        request.curve_retrievability = curve_retrievability
    set_score(request)


def _clear_rwkv_review_queue_scores(
    reviewer: object,
    deck_id: int | None = None,
) -> None:
    if deck_id is None:
        deck_id = common._current_deck_id(reviewer) or 0
    _set_rwkv_review_queue_scores(reviewer, deck_id, [])
