# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build statistics graph inputs from cards, deck settings and review history."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

from anki.consts import (
    CARD_TYPE_LRN,
    CARD_TYPE_NEW,
    CARD_TYPE_RELEARNING,
    CARD_TYPE_REV,
    QUEUE_TYPE_DAY_LEARN_RELEARN,
    QUEUE_TYPE_LRN,
    QUEUE_TYPE_NEW,
    QUEUE_TYPE_REV,
    QUEUE_TYPE_SUSPENDED,
)
from anki.scheduler.v3 import SchedulingStates
from anki.utils import ids2str
from aqt.rwkv import common, constants, presets, review_history, settings
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import RwkvStatsGraphCard, RwkvStatsGraphCardFields
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import RwkvReviewIdentity, RwkvReviewInput


def _stats_graph_cards_for_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> list[RwkvStatsGraphCard]:
    return _rwkv_cards_for_ids(
        reviewer,
        card_ids,
        reason="stats graph",
        supported_state_filter=True,
        use_enabled_deck_filter=True,
    )


def _rwkv_cards_for_ids(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    reason: str,
    supported_state_filter: bool = False,
    use_enabled_deck_filter: bool = False,
) -> list[RwkvStatsGraphCard]:
    rows = _rwkv_card_rows_for_ids(
        reviewer,
        card_ids,
        reason=reason,
        supported_state_filter=supported_state_filter,
        enabled_deck_ids=(
            _rwkv_enabled_deck_id_filter(reviewer) if use_enabled_deck_filter else None
        ),
    )
    if rows is None:
        return []

    card_order = {card_id: index for index, card_id in enumerate(card_ids)}
    cards = [card for row in rows if (card := _stats_graph_card_from_row(row))]
    missing_review_time_ids = [
        card.id for card in cards if card.last_review_time is None
    ]
    latest_review_times = _latest_eligible_review_times_for_cards(
        reviewer,
        missing_review_time_ids,
        reason=reason,
    )
    if latest_review_times:
        cards = [
            replace(card, last_review_time=latest_review_times[card.id])
            if card.last_review_time is None and card.id in latest_review_times
            else card
            for card in cards
        ]

    return sorted(
        cards,
        key=lambda card: card_order.get(card.id, len(card_order)),
    )


def _rwkv_card_rows_for_ids(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    reason: str,
    supported_state_filter: bool = False,
    enabled_deck_ids: set[int] | None = None,
) -> list[Sequence[object]] | None:
    if not card_ids:
        return []
    if enabled_deck_ids is not None and not enabled_deck_ids:
        return []

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return []

    try:
        start = time.monotonic()
        logger.debug(
            "RWKV %s card bulk load started: cards=%s",
            reason,
            len(card_ids),
        )
        rows = all_rows(
            f"""
select cards.id, cards.nid, did, odid, type, queue, due, odue, ivl, factor, reps, lapses, cards.data,
       ({review_history._rwkv_history_reset_after_sql("cards")}),
       case when type in ({int(CARD_TYPE_LRN)}, {int(CARD_TYPE_RELEARNING)}) and queue = {int(QUEUE_TYPE_REV)} then
         (odid = 0 and left % 1000 = 0) or
         (case when json_valid(cards.data) then json_type(cards.data, '$.review_step_secs') = 'integer' end)
       end as review_queue_step
from cards
where cards.id in {ids2str(card_ids)}
{_rwkv_supported_state_sql_filter() if supported_state_filter else ""}
{_rwkv_enabled_deck_sql_filter(enabled_deck_ids)}
"""
        )
        logger.debug(
            "RWKV %s card bulk load finished: cards=%s rows=%s elapsed_ms=%.1f",
            reason,
            len(card_ids),
            len(rows),
            (time.monotonic() - start) * 1000,
        )
    except Exception:
        logger.debug("failed to bulk-load cards for RWKV %s", reason)
        return None

    return cast(list[Sequence[object]], rows)


def _rwkv_supported_state_sql_filter() -> str:
    return f"""
  and (
    (type = {int(CARD_TYPE_NEW)} and queue = {int(QUEUE_TYPE_NEW)})
    or
    (type = {int(CARD_TYPE_REV)} and queue in ({int(QUEUE_TYPE_REV)}, {int(QUEUE_TYPE_SUSPENDED)}))
    or (type = {int(CARD_TYPE_LRN)} and queue in ({int(QUEUE_TYPE_LRN)}, {int(QUEUE_TYPE_DAY_LEARN_RELEARN)}))
    or (type = {int(CARD_TYPE_RELEARNING)} and queue in ({int(QUEUE_TYPE_LRN)}, {int(QUEUE_TYPE_DAY_LEARN_RELEARN)}))
    or review_queue_step
  )
"""


def _rwkv_enabled_deck_sql_filter(enabled_deck_ids: set[int] | None) -> str:
    if enabled_deck_ids is None:
        return ""

    return (
        "\n  and (case when odid != 0 then odid else did end) "
        f"in {ids2str(sorted(enabled_deck_ids))}"
    )


def _rwkv_enabled_deck_id_filter(reviewer: object) -> set[int] | None:
    all_deck_ids = _all_deck_ids(reviewer)
    if all_deck_ids is None:
        return None

    enabled_deck_ids = {
        deck_id for deck_id in all_deck_ids if _rwkv_deck_id_enabled(reviewer, deck_id)
    }
    if len(enabled_deck_ids) == len(all_deck_ids):
        return None

    return enabled_deck_ids


def _all_deck_ids(reviewer: object) -> set[int] | None:
    col = common._collection(reviewer)
    decks = getattr(col, "decks", None)
    all_names_and_ids = getattr(decks, "all_names_and_ids", None)
    if callable(all_names_and_ids):
        try:
            values = all_names_and_ids()
        except Exception:
            logger.debug("failed to read deck ids for RWKV deck SQL filter")
        else:
            deck_ids = {
                deck_id
                for value in values
                if isinstance((deck_id := getattr(value, "id", None)), int)
                and not isinstance(deck_id, bool)
            }
            if deck_ids:
                return deck_ids

    all_decks = getattr(decks, "all", None)
    if not callable(all_decks):
        return None

    try:
        values = all_decks()
    except Exception:
        logger.debug("failed to read decks for RWKV deck SQL filter")
        return None

    deck_ids = {
        deck_id
        for value in values
        if isinstance(value, dict)
        and isinstance((deck_id := value.get("id")), int)
        and not isinstance(deck_id, bool)
    }
    return deck_ids if deck_ids else None


def _rwkv_deck_id_enabled(reviewer: object, deck_id: int) -> bool:
    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    return isinstance(deck_config, dict) and settings._rwkv_review_config_active(
        deck_config
    )


def _latest_eligible_review_times_for_cards(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    reason: str,
) -> dict[int, int]:
    if not card_ids:
        return {}

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return {}

    try:
        start = time.monotonic()
        logger.debug(
            "RWKV %s latest eligible revlog load started: cards=%s",
            reason,
            len(card_ids),
        )
        rows = all_rows(
            f"""
select r.cid, max(r.id)
from revlog r
join cards c on c.id = r.cid
where r.cid in {ids2str(card_ids)}
  and c.type != 0
  and {review_history._rwkv_historical_answer_sql_condition("r")}
  and r.id > coalesce((select max(id) from revlog where cid = r.cid and type = 4 and ease = 0 and factor = 0), 0)
  and r.id > ({review_history._rwkv_history_reset_after_sql()})
group by r.cid
"""
        )
        logger.debug(
            "RWKV %s latest eligible revlog load finished: cards=%s rows=%s "
            "elapsed_ms=%.1f",
            reason,
            len(card_ids),
            len(rows),
            (time.monotonic() - start) * 1000,
        )
    except Exception:
        logger.debug("failed to load latest eligible revlogs for RWKV %s", reason)
        return {}

    review_times: dict[int, int] = {}
    for row in rows:
        if len(row) != 2:
            continue
        card_id, revlog_id = row
        if (
            isinstance(card_id, int)
            and not isinstance(card_id, bool)
            and isinstance(revlog_id, int)
            and not isinstance(revlog_id, bool)
        ):
            review_times[card_id] = max(0, revlog_id // 1000)

    return review_times


def _stats_graph_card_fields_from_row(
    row: Sequence[object],
) -> RwkvStatsGraphCardFields | None:
    if len(row) not in (13, 14, 15):
        return None

    (
        card_id,
        note_id,
        deck_id,
        original_deck_id,
        card_type,
        queue,
        due,
        original_due,
        interval_days,
        ease_factor,
        reps,
        lapses,
        data,
    ) = row[:13]
    reset_after = row[13] if len(row) >= 14 else None
    int_values = (
        card_id,
        note_id,
        deck_id,
        original_deck_id,
        card_type,
        queue,
        due,
        original_due,
        interval_days,
        ease_factor,
        reps,
        lapses,
    )
    if not all(isinstance(value, int) for value in int_values):
        return None

    return RwkvStatsGraphCardFields(
        id=cast(int, card_id),
        nid=cast(int, note_id),
        did=cast(int, deck_id),
        odid=cast(int, original_deck_id),
        type=cast(int, card_type),
        queue=cast(int, queue),
        due=cast(int, due),
        odue=cast(int, original_due),
        ivl=cast(int, interval_days),
        factor=cast(int, ease_factor),
        reps=cast(int, reps),
        lapses=cast(int, lapses),
        last_review_time=_stats_graph_last_review_time(data, reset_after),
        review_queue_step=len(row) == 15 and bool(row[14]),
    )


def _stats_graph_card_from_row(row: Sequence[object]) -> RwkvStatsGraphCard | None:
    fields = _stats_graph_card_fields_from_row(row)
    if fields is None:
        return None

    return RwkvStatsGraphCard(
        id=fields.id,
        nid=fields.nid,
        did=fields.did,
        odid=fields.odid,
        type=fields.type,
        queue=fields.queue,
        due=fields.due,
        odue=fields.odue,
        ivl=fields.ivl,
        factor=fields.factor,
        reps=fields.reps,
        lapses=fields.lapses,
        last_review_time=fields.last_review_time,
        review_queue_step=fields.review_queue_step,
    )


def _stats_graph_last_review_time(
    data: object, effective_reset_after: object = None
) -> int | None:
    if not isinstance(data, str) or not data:
        return None

    try:
        card_data = json.loads(data)
        value = card_data.get("lrt")
        reset_after = (
            effective_reset_after
            if effective_reset_after is not None
            else card_data.get("rwkv_reset_after")
        )
    except (AttributeError, json.JSONDecodeError, TypeError):
        return None

    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and isinstance(reset_after, int)
        and not isinstance(reset_after, bool)
        and value * 1000 <= reset_after
    ):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _stats_graph_scheduling_states(
    card: RwkvStatsGraphCard,
    timing: object,
    *,
    include_suspended_review: bool = False,
) -> SchedulingStates | None:
    states = SchedulingStates()

    if card.type == int(CARD_TYPE_NEW) and card.queue == int(QUEUE_TYPE_NEW):
        states.current.normal.new.SetInParent()
        return states

    if card.type == int(CARD_TYPE_REV) and card.queue in (
        int(QUEUE_TYPE_REV),
        int(QUEUE_TYPE_SUSPENDED),
    ):
        if card.queue == int(QUEUE_TYPE_SUSPENDED) and not include_suspended_review:
            return None
        elapsed_days = _stats_graph_elapsed_days(card, timing)
        if elapsed_days is None:
            return states
        review = states.current.normal.review
        review.scheduled_days = max(0, card.ivl)
        review.elapsed_days = elapsed_days
        review.ease_factor = card.factor / 1000
        review.lapses = max(0, card.lapses)
        return states

    if card.type == int(CARD_TYPE_LRN) and card.queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_seconds = _stats_graph_elapsed_seconds(card, timing)
        if elapsed_seconds is None:
            return states
        learning = states.current.normal.learning
        learning.elapsed_secs = elapsed_seconds
        return states

    if card.type == int(CARD_TYPE_RELEARNING) and card.queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_days = _stats_graph_elapsed_days(card, timing)
        elapsed_seconds = _stats_graph_elapsed_seconds(card, timing)
        if elapsed_days is None or elapsed_seconds is None:
            return states
        relearning = states.current.normal.relearning
        relearning.review.scheduled_days = max(0, card.ivl)
        relearning.review.elapsed_days = elapsed_days
        relearning.review.ease_factor = card.factor / 1000
        relearning.review.lapses = max(0, card.lapses)
        relearning.learning.elapsed_secs = elapsed_seconds
        return states

    return None


def _rwkv_review_input_for_stats_graph_card(
    *,
    card: RwkvStatsGraphCard,
    deck_config: dict[str, object],
    timing: object,
    resolved_preset_id: str | None = None,
    include_suspended_review: bool = False,
    state_fields: tuple[object, str | None, int | None, int | None] | None = None,
) -> RwkvReviewInput | None:
    state_kind, normal_state_kind, elapsed_days, elapsed_seconds = (
        state_fields
        or _rwkv_state_fields_for_stats_graph_card(
            card,
            timing,
            include_suspended_review=include_suspended_review,
            first_review_elapsed_from_card_creation=(
                settings._rwkv_review_first_review_elapsed_from_card_creation(
                    deck_config
                )
            ),
        )
    )
    if state_kind is _UNSUPPORTED_RWKV_STATE:
        return None

    deck_id = card.current_deck_id()
    target_retention = _rwkv_target_retention_for_deck_config(deck_config)
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=card.id,
            note_id=card.nid,
            deck_id=deck_id,
            preset_id=_rwkv_preset_id_for_stats_graph_card(
                deck_config,
                resolved_preset_id,
            ),
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=common._rwkv_review_state_for_scheduling_state(
            state_kind=cast(str | None, state_kind),
            normal_state_kind=normal_state_kind,
            card_type=card.type,
        ),
        card_queue=card.queue,
        card_due=card.due,
        interval_days=card.ivl,
        ease_factor=card.factor,
        reps=card.reps,
        lapses=card.lapses,
        day_offset=_day_offset_from_timing(timing),
        current_state_kind=cast(str | None, state_kind),
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=settings._rwkv_review_enforce_grade_order_config(
            deck_config
        ),
    )


def _rwkv_review_input_for_stats_graph_fields(
    *,
    fields: RwkvStatsGraphCardFields,
    deck_config: dict[str, object],
    timing: object,
    resolved_preset_id: str | None = None,
    state_fields: tuple[object, str | None, int | None, int | None] | None = None,
) -> RwkvReviewInput | None:
    state_kind, normal_state_kind, elapsed_days, elapsed_seconds = (
        state_fields
        or _rwkv_state_fields_for_stats_graph_fields(
            fields,
            timing,
            include_suspended_review=True,
            first_review_elapsed_from_card_creation=(
                settings._rwkv_review_first_review_elapsed_from_card_creation(
                    deck_config
                )
            ),
        )
    )
    if state_kind is _UNSUPPORTED_RWKV_STATE:
        return None

    deck_id = fields.current_deck_id()
    target_retention = _rwkv_target_retention_for_deck_config(deck_config)
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=fields.id,
            note_id=fields.nid,
            deck_id=deck_id,
            preset_id=_rwkv_preset_id_for_stats_graph_card(
                deck_config,
                resolved_preset_id,
            ),
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=common._rwkv_review_state_for_scheduling_state(
            state_kind=cast(str | None, state_kind),
            normal_state_kind=normal_state_kind,
            card_type=fields.type,
        ),
        card_queue=fields.queue,
        card_due=fields.due,
        interval_days=fields.ivl,
        ease_factor=fields.factor,
        reps=fields.reps,
        lapses=fields.lapses,
        day_offset=_day_offset_from_timing(timing),
        current_state_kind=cast(str | None, state_kind),
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=settings._rwkv_review_enforce_grade_order_config(
            deck_config
        ),
    )


_UNSUPPORTED_RWKV_STATE = object()


def _rwkv_state_fields_for_stats_graph_card(
    card: RwkvStatsGraphCard,
    timing: object,
    *,
    include_suspended_review: bool,
    first_review_elapsed_from_card_creation: bool = False,
) -> tuple[object, str | None, int | None, int | None]:
    return _rwkv_state_fields_for_stats_graph_values(
        card_id=card.id,
        card_type=card.type,
        queue=QUEUE_TYPE_LRN if card.review_queue_step else card.queue,
        last_review_time=card.last_review_time,
        timing=timing,
        include_suspended_review=include_suspended_review,
        first_review_elapsed_from_card_creation=(
            first_review_elapsed_from_card_creation
        ),
    )


def _rwkv_state_fields_for_stats_graph_fields(
    fields: RwkvStatsGraphCardFields,
    timing: object,
    *,
    include_suspended_review: bool,
    first_review_elapsed_from_card_creation: bool = False,
) -> tuple[object, str | None, int | None, int | None]:
    return _rwkv_state_fields_for_stats_graph_values(
        card_id=fields.id,
        card_type=fields.type,
        queue=QUEUE_TYPE_LRN if fields.review_queue_step else fields.queue,
        last_review_time=fields.last_review_time,
        timing=timing,
        include_suspended_review=include_suspended_review,
        first_review_elapsed_from_card_creation=(
            first_review_elapsed_from_card_creation
        ),
    )


def _rwkv_state_fields_for_stats_graph_values(
    *,
    card_id: int,
    card_type: int,
    queue: int,
    last_review_time: int | None,
    timing: object,
    include_suspended_review: bool,
    first_review_elapsed_from_card_creation: bool,
) -> tuple[object, str | None, int | None, int | None]:
    if card_type == int(CARD_TYPE_NEW) and queue == int(QUEUE_TYPE_NEW):
        elapsed_seconds = (
            common._elapsed_seconds_since_card_created_for_timing(
                timing,
                card_id,
            )
            if first_review_elapsed_from_card_creation
            else None
        )
        if first_review_elapsed_from_card_creation and elapsed_seconds is None:
            return None, None, None, None
        elapsed_days = (
            elapsed_seconds // 86_400 if elapsed_seconds is not None else None
        )
        return "normal", "new", elapsed_days, elapsed_seconds

    if card_type == int(CARD_TYPE_REV) and queue in (
        int(QUEUE_TYPE_REV),
        int(QUEUE_TYPE_SUSPENDED),
    ):
        if queue == int(QUEUE_TYPE_SUSPENDED) and not include_suspended_review:
            return _UNSUPPORTED_RWKV_STATE, None, None, None
        elapsed_days = common._stats_graph_elapsed_days_for_review_time(
            last_review_time,
            timing,
        )
        elapsed_seconds = _stats_graph_elapsed_seconds_for_review_time(last_review_time)
        if elapsed_days is None or elapsed_seconds is None:
            return None, None, None, None
        return "normal", "review", elapsed_days, elapsed_seconds

    if card_type == int(CARD_TYPE_LRN) and queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_days = common._stats_graph_elapsed_days_for_review_time(
            last_review_time,
            timing,
        )
        elapsed_seconds = _stats_graph_elapsed_seconds_for_review_time(last_review_time)
        if elapsed_days is None or elapsed_seconds is None:
            return None, None, None, None
        return "normal", "learning", elapsed_days, elapsed_seconds

    if card_type == int(CARD_TYPE_RELEARNING) and queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_days = common._stats_graph_elapsed_days_for_review_time(
            last_review_time,
            timing,
        )
        elapsed_seconds = _stats_graph_elapsed_seconds_for_review_time(last_review_time)
        if elapsed_days is None or elapsed_seconds is None:
            return None, None, None, None
        return "normal", "relearning", elapsed_days, elapsed_seconds

    return _UNSUPPORTED_RWKV_STATE, None, None, None


def _rwkv_target_retention_for_deck_config(deck_config: dict[str, object]) -> float:
    value = deck_config.get("desiredRetention", deck_config.get("desired_retention"))
    return (
        cast(float, value)
        if _valid_probability(value)
        else constants._RWKV_DEFAULT_TARGET_RETENTION
    )


def _rwkv_preset_id_for_stats_graph_card(
    deck_config: dict[str, object],
    resolved_preset_id: str | None,
) -> int | None:
    if resolved_preset_id is not None:
        return presets._stable_preset_id(resolved_preset_id)

    value = deck_config.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _day_offset_from_timing(timing: object) -> int | None:
    days_elapsed = getattr(timing, "days_elapsed", None)
    return days_elapsed if isinstance(days_elapsed, int) else None


def _stats_graph_elapsed_days(card: RwkvStatsGraphCard, timing: object) -> int | None:
    return common._stats_graph_elapsed_days_for_review_time(
        card.last_review_time, timing
    )


def _stats_graph_elapsed_seconds(
    card: RwkvStatsGraphCard, timing: object
) -> int | None:
    return _stats_graph_elapsed_seconds_for_review_time(card.last_review_time)


def _stats_graph_elapsed_seconds_for_review_time(
    last_review_time: int | None,
) -> int | None:
    return common._elapsed_seconds_since_review_time(last_review_time)


def _stats_graph_reviewer_context(
    *,
    deck_config: dict[str, object],
    states: SchedulingStates,
    timing: object,
    resolved_preset_id: str | None = None,
) -> object:
    return SimpleNamespace(
        _rwkv_resolved_preset_id=resolved_preset_id,
        _v3=SimpleNamespace(states=states),
        mw=SimpleNamespace(
            col=SimpleNamespace(
                decks=SimpleNamespace(
                    config_dict_for_deck_id=lambda deck_id: deck_config
                ),
                sched=SimpleNamespace(_timing_today=lambda: timing),
            )
        ),
    )


def _stats_graph_card_ids(reviewer: object, search: str) -> list[int]:
    col = common._collection(reviewer)
    find_cards = getattr(col, "find_cards", None)
    if not callable(find_cards):
        return []

    try:
        start = time.monotonic()
        logger.debug("RWKV stats card search started: search=%r", search)
        card_ids = [
            int(card_id)
            for card_id in find_cards(search, order=False)
            if isinstance(card_id, int)
        ]
        logger.debug(
            "RWKV stats card search finished: search=%r cards=%s elapsed_ms=%.1f",
            search,
            len(card_ids),
            (time.monotonic() - start) * 1000,
        )
        return card_ids
    except Exception:
        logger.debug("failed to search cards for RWKV stats graph")
        return []
