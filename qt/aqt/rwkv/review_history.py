# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build historical review inputs from the collection and its review log."""

from __future__ import annotations

import time
from collections.abc import Iterable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from typing import cast

from anki import scheduler_pb2
from anki.utils import ids2str
from aqt.rwkv import common, models, presets, settings
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvFirstReviewElapsedSource,
    _RwkvHistoricalReviewFingerprint,
    _RwkvHistoryPrefixIdentity,
)
from aqt.rwkv_backend import _rwkv_warmup_progress_interval
from aqt.rwkv_cache_codec import (
    _rwkv_history_hash_after_review,
    _rwkv_history_hash_is_valid,
)
from aqt.rwkv_history import (
    _report_rwkv_review_input_prepare_progress,
    full_review_inputs,
    history_selection,
)
from aqt.rwkv_history_rows import (
    _benchmark_retained_historical_review_starts,
    _benchmark_retained_historical_review_state,
    _historical_preset_id_for_review,
    _historical_review_day_offset,
    _historical_review_queue,
    _historical_review_state_kinds,
    _historical_rwkv_recovery_cutoff,
    _historical_rwkv_review_card_ids,
)
from aqt.rwkv_types import (
    _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
    RwkvHistoricalReviewInputs,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewState,
    RwkvStateCacheProgressCallback,
)

_FORGET_MARKER_SQL = "type = 4 and ease = 0 and factor = 0"


def _last_forget_sql(card_id: str) -> str:
    return f"coalesce((select max(id) from revlog where cid = {card_id} and {_FORGET_MARKER_SQL}), 0)"


def _rwkv_historical_answer_sql_condition(alias: str | None = None) -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}ease between 1 and 4 "
        f"and {prefix}type in (0, 1, 2, 3, 4, 5) "
        f"and not ({prefix}type = 3 and {prefix}factor = 0)"
    )


def _rwkv_history_reset_after_sql(card_alias: str = "c") -> str:
    data = f"{card_alias}.data"
    return (
        # Read the reset keys once in a non-flattenable subquery (`limit -1`): a
        # per-card lookup in `config` reads the overflow pages of large add-on
        # values next to the missing key. The backtick follows `_`, so the range
        # is exactly the key prefix.
        "coalesce((select case when json_valid(cast(rwkv_resets.val as text)) then "
        "case when json_type(cast(rwkv_resets.val as text), '$.after') = 'integer' "
        "then max(json_extract(cast(rwkv_resets.val as text), '$.after'), 0) end end "
        "from (select key, val from config "
        "where key >= 'rwkvHistoryReset_' and key < 'rwkvHistoryReset`' limit -1) "
        "rwkv_resets "
        f"where rwkv_resets.key = 'rwkvHistoryReset_' || {card_alias}.id), "
        f"case when json_valid({data}) then "
        f"case when json_type({data}, '$.rwkv_reset_after') = 'integer' "
        f"then max(json_extract({data}, '$.rwkv_reset_after'), 0) "
        "else 0 end else 0 end)"
    )


def _rwkv_historical_review_fingerprint(
    reviewer: object,
    *,
    ignored_review_ids: Sequence[int] = (),
    expected_identity: _RwkvHistoryPrefixIdentity | None = None,
) -> _RwkvHistoricalReviewFingerprint | None:
    col = common._collection(reviewer)
    backend = getattr(col, "_backend", None)
    fingerprint = getattr(backend, "rwkv_historical_review_fingerprint", None)
    if not callable(fingerprint):
        return None

    start = time.monotonic()
    try:
        response = fingerprint(
            **history_selection(reviewer, ignored_review_ids),
            expected_identity=(
                scheduler_pb2.RwkvHistoricalReviewIdentity(
                    last_review_id=expected_identity.last_review_id,
                    review_count=expected_identity.review_count,
                    history_hash=expected_identity.history_hash,
                )
                if expected_identity is not None
                else None
            ),
        )
    except Exception:
        logger.debug(
            "Rust RWKV historical fingerprint unavailable",
            exc_info=True,
        )
        return None

    last_review_id = getattr(response, "last_review_id", None)
    review_count = getattr(response, "review_count", None)
    history_hash = getattr(response, "history_hash", None)
    queried_review_count = getattr(response, "queried_review_count", None)
    history_is_valid = getattr(
        response,
        "history_is_valid",
        None,
    )
    history_prefix_is_valid = getattr(response, "history_prefix_is_valid", False)
    if not (
        isinstance(last_review_id, int)
        and not isinstance(last_review_id, bool)
        and last_review_id >= 0
        and isinstance(review_count, int)
        and not isinstance(review_count, bool)
        and review_count >= 0
        and _rwkv_history_hash_is_valid(history_hash)
        and isinstance(queried_review_count, int)
        and not isinstance(queried_review_count, bool)
        and queried_review_count >= 0
        and isinstance(history_is_valid, bool)
        and isinstance(history_prefix_is_valid, bool)
    ):
        return None
    active_ignored_review_ids = tuple(
        sorted(
            {
                review_id
                for value in getattr(response, "active_ignored_review_ids", ())
                if (review_id := common._valid_card_id(value)) is not None
            }
        )
    )
    logger.debug(
        "Rust RWKV historical fingerprint built: reviews=%s elapsed_ms=%.1f",
        queried_review_count,
        (time.monotonic() - start) * 1000,
    )
    return _RwkvHistoricalReviewFingerprint(
        identity=_RwkvHistoryPrefixIdentity(
            last_review_id=last_review_id,
            review_count=review_count,
            history_hash=cast(str, history_hash),
        ),
        active_ignored_review_ids=active_ignored_review_ids,
        queried_review_count=queried_review_count,
        history_is_valid=history_is_valid,
        history_prefix_is_valid=history_prefix_is_valid,
    )


def _historical_rwkv_review_inputs(  # noqa: PLR0913
    reviewer: object,
    *,
    after_review_id: int | None = None,
    deck_id: int | None = None,
    progress: RwkvStateCacheProgressCallback | None = None,
    previous_review_id_by_card: dict[int, int] | None = None,
    previous_interval_days_by_card: dict[int, int] | None = None,
    review_count_by_card: dict[int, int] | None = None,
    previous_history_hash: str | None = None,
    previous_replay_key: str | None = None,
    first_review_elapsed_source: RwkvFirstReviewElapsedSource = RwkvFirstReviewElapsedSource.DECK_CONFIG,
    ignored_review_ids: AbstractSet[int] = frozenset(),
    prepare_recovery_checkpoint: bool = False,
    native_replay: bool = False,
) -> RwkvHistoricalReviewInputs:
    """Build replay inputs for the canonical history, or its suffix.

    With `after_review_id` and the previous per-card maps, only the reviews
    after that id are returned. The history through that id must still match
    those maps and `ignored_review_ids`, so only the cards reviewed since are
    read.
    """
    start = time.monotonic()
    requested_deck_id = deck_id
    previous_ids = dict(previous_review_id_by_card or {})
    previous_intervals = dict(previous_interval_days_by_card or {})
    review_counts = dict(review_count_by_card or {})
    replay_key = models._rwkv_replay_semantics_key(
        reviewer,
        first_review_elapsed_source=first_review_elapsed_source,
    )
    if previous_replay_key and previous_replay_key != replay_key:
        raise ValueError("RWKV replay semantics changed during incremental replay")
    if previous_history_hash is not None and not _rwkv_history_hash_is_valid(
        previous_history_hash
    ):
        raise ValueError("invalid previous RWKV history identity")

    # Full collection rebuilds share Rust's canonical fingerprint traversal.
    # Keep scoped/suffix replay here: it consumes caller-supplied prefix maps.
    if all(
        value is None
        for value in (
            after_review_id,
            deck_id,
            previous_review_id_by_card,
            previous_interval_days_by_card,
            review_count_by_card,
            previous_history_hash,
        )
    ):
        backend = getattr(common._collection(reviewer), "_backend", None)
        build_history = getattr(backend, "rwkv_historical_review_inputs", None)
        if callable(build_history):
            native_history = full_review_inputs(
                reviewer,
                build_history,
                replay_key=replay_key,
                first_review_elapsed_source=first_review_elapsed_source,
                ignored_review_ids=ignored_review_ids,
                prepare_recovery_checkpoint=prepare_recovery_checkpoint,
                native_replay=native_replay,
                build_raw=getattr(backend, "rwkv_historical_review_inputs_raw", None),
                progress=progress,
            )
            if native_history is not None:
                return native_history
    history_hash = (
        previous_history_hash
        if previous_history_hash is not None
        else _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    )

    have_previous_state = all(
        value is not None
        for value in (
            previous_review_id_by_card,
            previous_interval_days_by_card,
            review_count_by_card,
        )
    )
    suffix_card_ids: list[int] | None = None
    if after_review_id is not None and have_previous_state:
        incremental_rows = _historical_rwkv_review_rows(
            reviewer,
            after_review_id=after_review_id,
            deck_id=deck_id,
        )
        if not incremental_rows:
            review_count = sum(review_counts.values())
            logger.debug(
                "RWKV historical review inputs unchanged: "
                "last_review_id=%s review_count=%s deck_id=%s elapsed_ms=%.1f",
                after_review_id,
                review_count,
                requested_deck_id,
                (time.monotonic() - start) * 1000,
            )
            return RwkvHistoricalReviewInputs(
                reviews=[],
                review_ids=[],
                previous_review_id_by_card=previous_ids,
                previous_interval_days_by_card=previous_intervals,
                review_count_by_card=review_counts,
                last_review_id=after_review_id,
                review_count=review_count,
                deck_id=requested_deck_id,
                history_hash=history_hash,
                replay_key=replay_key,
                ignored_review_ids=tuple(sorted(ignored_review_ids)),
            )
        suffix_card_ids = _historical_rwkv_review_card_ids(incremental_rows)

    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(days_elapsed, int) or not isinstance(next_day_at, int):
        return RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            previous_review_id_by_card=previous_ids,
            previous_interval_days_by_card=previous_intervals,
            review_count_by_card=review_counts,
            last_review_id=after_review_id or 0,
            review_count=sum(review_counts.values()),
            deck_id=requested_deck_id,
            history_hash=history_hash,
            replay_key=replay_key,
        )

    rows_start = time.monotonic()
    raw_rows, active_ignored_review_ids = _historical_rwkv_replay_rows(
        reviewer,
        deck_id=deck_id,
        card_ids=suffix_card_ids,
        ignored_review_ids=ignored_review_ids,
    )
    retained_start_by_card = _benchmark_retained_historical_review_starts(
        raw_rows,
    )
    recovery_cutoff_review_id = (
        _historical_rwkv_recovery_cutoff(
            raw_rows, retained_start_by_card, after_review_id
        )
        if prepare_recovery_checkpoint
        else None
    )

    def retained_rows() -> Iterator[tuple[int, Sequence[object], int]]:
        for index, row in enumerate(raw_rows):
            historical_state = _benchmark_retained_historical_review_state(
                index,
                row,
                retained_start_by_card,
            )
            if historical_state is None:
                continue
            if after_review_id is not None and (
                not isinstance(row[0], int) or row[0] <= after_review_id
            ):
                continue
            yield index, row, historical_state

    row_count = sum(1 for _ in retained_rows())
    rows_elapsed_ms = (time.monotonic() - rows_start) * 1000
    dynamic_preset_replay = settings._rwkv_dynamic_preset_replay_enabled_for_collection(
        reviewer
    )
    historical_preset_rules_start = time.monotonic()
    historical_preset_rules = (
        presets._historical_preset_rules(reviewer) if dynamic_preset_replay else []
    )
    historical_preset_rules_elapsed_ms = (
        time.monotonic() - historical_preset_rules_start
    ) * 1000
    deck_config_start = time.monotonic()
    deck_configs_by_deck_id = presets._historical_deck_configs_by_deck_id(
        reviewer,
        (row for _index, row, _state in retained_rows()),
    )
    deck_config_elapsed_ms = (time.monotonic() - deck_config_start) * 1000
    preset_start = time.monotonic()
    # Resolve each static preset once per card. Dynamic rules below can still
    # select a different preset at each point in the card's history.
    preset_id_by_card = {
        card_id: presets._stable_preset_id(str(config_id))
        if config_id is not None
        else None
        for card_id, config_id in presets._historical_deck_config_ids_by_card(
            reviewer,
            (row for _index, row, _state in retained_rows()),
            deck_configs_by_deck_id=deck_configs_by_deck_id,
        ).items()
    }
    preset_id_by_card.update(
        presets._preset_ids_for_card_ids(reviewer, list(preset_id_by_card))
    )
    preset_elapsed_ms = (time.monotonic() - preset_start) * 1000
    reviews: list[RwkvReviewInput] = []
    review_ids: list[int] = []
    last_review_id = after_review_id or 0
    retained_review_count = 0
    review_count = 0
    historical_preset_rule_matches = 0
    prepared_checkpoint_histories: dict[int, RwkvHistoricalReviewInputs] = {}
    prepare_started_at = time.monotonic()
    prepare_report_every = _rwkv_warmup_progress_interval(row_count)
    _report_rwkv_review_input_prepare_progress(
        progress,
        processed=0,
        total=row_count,
        started_at=prepare_started_at,
    )

    prepared_row_count = 0
    for raw_row_index, row in enumerate(raw_rows):
        historical_state = _benchmark_retained_historical_review_state(
            raw_row_index,
            row,
            retained_start_by_card,
        )
        if historical_state is None:
            raw_rows[raw_row_index] = ()
            continue
        review_id_value = row[0] if row else None
        if isinstance(review_id_value, int):
            retained_review_count += 1
            if review_id_value <= last_review_id:
                review_count = retained_review_count
        if after_review_id is not None and (
            not isinstance(review_id_value, int) or review_id_value <= after_review_id
        ):
            raw_rows[raw_row_index] = ()
            continue
        prepared_row_count += 1
        raw_rows[raw_row_index] = ()
        if len(row) < 9:
            continue
        (
            review_id,
            card_id,
            note_id,
            row_deck_id,
            ease,
            duration_millis,
            review_kind,
            interval_days,
            ease_factor,
        ) = row[:9]
        if not (
            isinstance(review_id, int)
            and isinstance(card_id, int)
            and isinstance(note_id, int)
            and isinstance(row_deck_id, int)
            and isinstance(ease, int)
            and isinstance(duration_millis, int)
            and isinstance(review_kind, int)
            and isinstance(interval_days, int)
            and isinstance(ease_factor, int)
        ):
            continue

        if (
            recovery_cutoff_review_id is not None
            and review_id > recovery_cutoff_review_id
            and reviews
            and not prepared_checkpoint_histories
        ):
            checkpoint_review_count = len(reviews)
            prepared_checkpoint_histories[checkpoint_review_count] = (
                RwkvHistoricalReviewInputs(
                    reviews=[],
                    review_ids=[],
                    previous_review_id_by_card=dict(previous_ids),
                    previous_interval_days_by_card=dict(previous_intervals),
                    review_count_by_card=dict(review_counts),
                    last_review_id=review_ids[-1],
                    review_count=checkpoint_review_count,
                    deck_id=requested_deck_id,
                    history_hash=history_hash,
                    replay_key=replay_key,
                    ignored_review_ids=active_ignored_review_ids,
                )
            )

        day_offset = _historical_review_day_offset(
            review_id,
            days_elapsed=days_elapsed,
            next_day_at=next_day_at,
        )
        previous_review_id = previous_ids.get(card_id)
        if previous_review_id is not None:
            elapsed_seconds = max(0, (review_id - previous_review_id) // 1000)
            elapsed_days = max(
                0,
                day_offset
                - _historical_review_day_offset(
                    previous_review_id,
                    days_elapsed=days_elapsed,
                    next_day_at=next_day_at,
                ),
            )
        else:
            deck_config = deck_configs_by_deck_id.get(row_deck_id)
            elapsed_source = first_review_elapsed_source
            if elapsed_source == RwkvFirstReviewElapsedSource.DECK_CONFIG:
                elapsed_source = (
                    RwkvFirstReviewElapsedSource.CARD_CREATION
                    if isinstance(deck_config, dict)
                    and settings._rwkv_review_first_review_elapsed_from_card_creation(
                        deck_config
                    )
                    else RwkvFirstReviewElapsedSource.MISSING
                )
            elapsed_seconds = (
                max(0, (review_id - card_id) // 1000)
                if elapsed_source == RwkvFirstReviewElapsedSource.CARD_CREATION
                and historical_state == int(RwkvReviewState.LEARN_START)
                else -1
            )
            elapsed_days = elapsed_seconds // 86_400 if elapsed_seconds >= 0 else -1
        review_count_so_far = review_counts.get(card_id, 0)
        historical_interval_days = previous_intervals.get(card_id, 0)
        historical_preset_id = _historical_preset_id_for_review(
            historical_preset_rules,
            card_id=card_id,
            interval_days=historical_interval_days,
            review_count=review_count_so_far,
        )
        if historical_preset_id is not None:
            preset_id: int | None = presets._stable_preset_id(historical_preset_id)
            historical_preset_rule_matches += 1
        else:
            preset_id = preset_id_by_card[card_id]
        previous_ids[card_id] = review_id
        previous_intervals[card_id] = interval_days
        review_counts[card_id] = review_count_so_far + 1
        last_review_id = max(last_review_id, review_id)
        review_count = retained_review_count

        state_kind, normal_state_kind = _historical_review_state_kinds(review_kind)
        review_input = RwkvReviewInput(
            identity=RwkvReviewIdentity(
                card_id=card_id,
                note_id=note_id,
                deck_id=row_deck_id,
                preset_id=preset_id,
            ),
            is_query=False,
            ease=ease,
            duration_millis=duration_millis,
            card_type=historical_state,
            card_queue=_historical_review_queue(review_kind),
            card_due=None,
            interval_days=interval_days,
            ease_factor=ease_factor,
            reps=None,
            lapses=None,
            day_offset=day_offset,
            current_state_kind=state_kind,
            current_normal_state_kind=normal_state_kind,
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_seconds,
            show_millis=(
                review_id - duration_millis if duration_millis is not None else None
            ),
        )
        review_ids.append(review_id)
        reviews.append(review_input)
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review_input,
        )
        if (
            prepared_row_count == row_count
            or prepared_row_count % prepare_report_every == 0
        ):
            _report_rwkv_review_input_prepare_progress(
                progress,
                processed=prepared_row_count,
                total=row_count,
                started_at=prepare_started_at,
            )
    if suffix_card_ids is not None:
        # Cards without new reviews were not read; the prefix counts them.
        review_count = sum(review_counts.values())
    logger.debug(
        "RWKV historical review inputs built: rows=%s reviews=%s "
        "dynamic_preset_replay=%s historical_preset_rules=%s "
        "historical_preset_rule_matches=%s "
        "rows_elapsed_ms=%.1f historical_preset_rules_elapsed_ms=%.1f "
        "deck_config_elapsed_ms=%.1f "
        "preset_elapsed_ms=%.1f elapsed_ms=%.1f "
        "deck_id=%s",
        row_count,
        len(reviews),
        dynamic_preset_replay,
        len(historical_preset_rules),
        historical_preset_rule_matches,
        rows_elapsed_ms,
        historical_preset_rules_elapsed_ms,
        deck_config_elapsed_ms,
        preset_elapsed_ms,
        (time.monotonic() - start) * 1000,
        requested_deck_id,
    )
    return RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=review_ids,
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=last_review_id,
        review_count=review_count,
        deck_id=requested_deck_id,
        history_hash=history_hash,
        replay_key=replay_key,
        ignored_review_ids=active_ignored_review_ids,
        prepared_checkpoint_histories=prepared_checkpoint_histories,
    )


def _historical_rwkv_replay_rows(
    reviewer: object,
    *,
    deck_id: int | None,
    card_ids: Sequence[int] | None,
    ignored_review_ids: AbstractSet[int],
) -> tuple[list[Sequence[object]], tuple[int, ...]]:
    """Load history rows without ignored reviews, and the ignored ids found.

    Rows restricted to `card_ids` continue a known history prefix, which holds
    the ignored reviews of the other cards, so all ignored ids stay active.
    """

    raw_rows = list(
        _historical_rwkv_review_rows(
            reviewer, deck_id=deck_id, card_ids=card_ids, exclude_new=True
        )
    )
    active_ignored_review_ids = tuple(
        sorted(
            ignored_review_ids
            if card_ids is not None
            else {
                review_id
                for row in raw_rows
                if row
                and isinstance((review_id := row[0]), int)
                and review_id in ignored_review_ids
            }
        )
    )
    active_ignored_review_id_set = set(active_ignored_review_ids)
    return [
        row
        for row in raw_rows
        if not (
            row and isinstance(row[0], int) and row[0] in active_ignored_review_id_set
        )
    ], active_ignored_review_ids


def _pending_rwkv_learning_restarts(
    reviewer: object,
    *,
    ignored_review_ids: Iterable[int] = (),
    card_ids: Sequence[int] | None = None,
) -> dict[int, int]:
    """Find new cards that still have an unrecorded history reset."""

    db = getattr(common._collection(reviewer), "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return {}
    if card_ids is not None and not card_ids:
        return {}
    card_clause = f"and c.id in {ids2str(card_ids)}" if card_ids is not None else ""
    ignored_ids = sorted(set(ignored_review_ids))
    ignored_clause = (
        f"and latest.id not in {ids2str(ignored_ids)}" if ignored_ids else ""
    )
    try:
        rows = all_rows(
            f"""
select c.id, r.id
from cards c
join revlog r on r.id = (
  select latest.id from revlog latest
  where latest.cid = c.id
    and {_rwkv_historical_answer_sql_condition("latest")}
    and latest.id > {_last_forget_sql("c.id")}
    and latest.id > ({_rwkv_history_reset_after_sql()})
    {ignored_clause}
  order by latest.id desc limit 1
)
where c.type = 0
  {card_clause}
"""
        )
        return {int(card_id): int(review_id) for card_id, review_id in rows}
    except Exception:
        logger.debug(
            "failed to prepare RWKV learning restart boundaries", exc_info=True
        )
        return {}


def _historical_rwkv_review_rows(
    reviewer: object,
    *,
    after_review_id: int | None = None,
    deck_id: int | None = None,
    card_ids: Sequence[int] | None = None,
    limit: int | None = None,
    exclude_new: bool = False,
) -> list[Sequence[object]]:
    col = common._collection(reviewer)
    if card_ids is not None:
        card_ids = [
            card_id
            for value in card_ids
            if (card_id := common._valid_card_id(value)) is not None
        ]
        # In a backend request an empty ID list selects the entire collection.
        if not card_ids:
            return []
    if limit is not None and limit <= 0:
        return []
    deck_ids = _deck_tree_ids(reviewer, deck_id)
    start = time.monotonic()
    logger.debug(
        "RWKV historical review rows query started: after_review_id=%s deck_id=%s",
        after_review_id,
        deck_id,
    )
    read = getattr(getattr(col, "_backend", None), "rwkv_historical_review_rows", None)
    if callable(read):
        selected = read(
            scheduler_pb2.RwkvHistoricalReviewRowsRequest(
                card_ids=card_ids or (),
                deck_ids=deck_ids,
                after_review_id=after_review_id,
                include_new_cards=not exclude_new,
            )
        )
        rows: list[Sequence[object]] = [
            (
                row.review_id,
                row.card_id,
                row.note_id,
                row.deck_id,
                row.ease,
                row.duration_millis,
                row.review_kind,
                row.interval_days,
                row.ease_factor,
            )
            for row in (selected if limit is None else selected[:limit])
        ]
    else:
        rows = _historical_review_rows_from_db(
            col,
            after_review_id=after_review_id,
            deck_ids=deck_ids,
            card_ids=card_ids,
            limit=limit,
            exclude_new=exclude_new,
        )

    logger.debug(
        "RWKV historical review rows query finished: rows=%s elapsed_ms=%.1f",
        len(rows),
        (time.monotonic() - start) * 1000,
    )
    return rows


def _historical_review_rows_from_db(
    col: object | None,
    *,
    after_review_id: int | None,
    deck_ids: Sequence[int],
    card_ids: Sequence[int] | None,
    limit: int | None,
    exclude_new: bool,
) -> list[Sequence[object]]:
    """Compatibility path for collections without the scoped history RPC."""
    all_rows = getattr(getattr(col, "db", None), "all", None)
    if not callable(all_rows):
        return []

    if after_review_id is not None:
        after_clause = "and r.id > ?1"
        # Only cards reviewed after the boundary can return rows, so read the
        # reset markers of those cards instead of grouping the whole revlog
        # (~90 ms on 228K reviews, even when one review was appended).
        reset_card_clause = "cid in (select cid from revlog where id > ?1) and "
    else:
        after_clause = ""
        reset_card_clause = ""
    effective_deck_sql = "(case when c.odid != 0 then c.odid else c.did end)"
    deck_clause = f"and {effective_deck_sql} in {ids2str(deck_ids)}" if deck_ids else ""
    if card_ids is not None:
        card_clause = f"and r.cid in {ids2str(card_ids)}"
        reset_card_clause += f"cid in {ids2str(card_ids)} and "
    else:
        card_clause = ""
    limit_clause = f"limit {max(0, limit)}" if limit is not None else ""
    new_clause = "and c.type != 0" if exclude_new else ""
    # Start with SELECT so DBProxy treats this history read as read-only and
    # preserves Anki's undo history.
    sql = f"""
select
  r.id,
  r.cid,
  c.nid,
  {effective_deck_sql},
  r.ease,
  r.time,
  r.type,
  cast(r.ivl as integer),
  cast(r.factor as integer)
from revlog r
join cards c on c.id = r.cid
left join (
  select cid, max(id) as reset_id
  from revlog
  where {reset_card_clause}{_FORGET_MARKER_SQL}
  group by cid
) resets on resets.cid = r.cid
where {_rwkv_historical_answer_sql_condition("r")}
  and r.id > coalesce(resets.reset_id, 0)
  and r.id > ({_rwkv_history_reset_after_sql()})
  {new_clause}
  {after_clause}
  {deck_clause}
  {card_clause}
order by r.id, r.cid
{limit_clause}
"""
    if after_review_id is not None:
        return all_rows(sql, after_review_id)
    return all_rows(sql)


def _historical_rwkv_review_count_through(
    reviewer: object,
    last_review_id: int,
    *,
    deck_id: int | None = None,
) -> int:
    backend = getattr(common._collection(reviewer), "_backend", None)
    count = getattr(backend, "rwkv_historical_review_count", None)
    if not callable(count):
        return 0
    return count(
        last_review_id=last_review_id, deck_ids=_deck_tree_ids(reviewer, deck_id)
    )


def _deck_tree_ids(reviewer: object, deck_id: int | None) -> list[int]:
    if deck_id is None:
        return []

    col = common._collection(reviewer)
    decks = getattr(col, "decks", None)
    deck_and_child_ids = getattr(decks, "deck_and_child_ids", None)
    if not callable(deck_and_child_ids):
        return [deck_id]

    try:
        deck_ids = deck_and_child_ids(deck_id)
    except Exception:
        logger.debug("failed to read deck tree for RWKV historical replay")
        return [deck_id]

    valid_ids = [
        int(value)
        for value in deck_ids
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    return valid_ids or [deck_id]


def _historical_rwkv_card_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> set[int] | None:
    if not card_ids:
        return set()

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return None

    try:
        values = list_rows(
            f"""
select distinct r.cid
from revlog r
left join cards c on c.id = r.cid
left join (
  select cid, max(id) as reset_id
  from revlog
  where cid in {ids2str(card_ids)}
    and {_FORGET_MARKER_SQL}
  group by cid
) resets on resets.cid = r.cid
where r.cid in {ids2str(card_ids)}
  and {_rwkv_historical_answer_sql_condition("r")}
  and r.id > coalesce(resets.reset_id, 0)
  and r.id > ({_rwkv_history_reset_after_sql()})
  and (c.id is null or c.type != 0)
"""
        )
    except Exception:
        logger.debug(
            "failed to resolve changed cards with RWKV history",
            exc_info=True,
        )
        return None

    return {
        card_id
        for value in values
        if (card_id := common._valid_card_id(value)) is not None
    }
