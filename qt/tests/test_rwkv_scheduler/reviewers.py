# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki import cards_pb2, scheduler_pb2
from anki.scheduler.v3 import SchedulingState, SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv_scheduler import RwkvReviewIdentity, RwkvReviewInput

RWKV_AFTER_REVIEW_UNAVAILABLE_ROW = (
    "RWKV : R After Review",
    "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
)
RWKV_AFTER_TEN_MINUTES_UNAVAILABLE_ROW = (
    "RWKV : R After 10min",
    "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
)
RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS = [
    RWKV_AFTER_REVIEW_UNAVAILABLE_ROW,
    RWKV_AFTER_TEN_MINUTES_UNAVAILABLE_ROW,
]
NEXT_S90_UNAVAILABLE_ROWS = [
    (
        "RWKV Curve Next S90",
        "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
    ),
    (
        "FSRS Next S90",
        "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
    ),
]
RWKV_BUTTON_PROBABILITY_ROW = (
    "RWKV : Answer Button Probability",
    "Again:55% Hard:10% Good:20% Easy:15%",
)


def _write_legacy_rwkv_preservation_marker(
    profile_folder: Path, cutoffs: dict[int, int]
) -> None:
    cache_dir = profile_folder / rwkv_scheduler._RWKV_STATE_CACHE_DIR
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "preserved-history-v1.json").write_text(
        json.dumps(
            {
                "version": 1,
                "cards": {str(card): cutoff for card, cutoff in cutoffs.items()},
            }
        ),
        encoding="utf8",
    )


def _warm_up_review_input(*, card_id: int, note_id: int, ease: int) -> RwkvReviewInput:
    return replace(
        _rwkv_review_input(card_id=card_id, note_id=note_id),
        is_query=False,
        ease=ease,
        duration_millis=1234,
    )


class _RwkvQueueScoreRpc:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.patch_calls: list[
            scheduler_pb2.RwkvAnsweredCardQueueScorePatchRequest
        ] = []
        self.intervening_calls: list[
            scheduler_pb2.RwkvReviewQueueInterveningReviewsRequest
        ] = []
        self.stats_calls: list[dict[str, object]] = []
        self.stats_generations: dict[str, int] = {}
        self.card_info_calls: list[dict[str, object]] = []
        self.preset_id_calls: list[list[int]] = []
        self.active_scores: dict[int, float] = {}
        self.active_score_calls: list[int] = []

    def set_rwkv_review_queue_scores(
        self,
        *,
        deck_id: int,
        scores: list[object],
    ) -> None:
        self.calls.append({"deck_id": deck_id, "scores": scores})
        if not scores:
            self.active_scores.clear()
        else:
            self.active_scores = {
                getattr(score, "card_id"): getattr(score, "retrievability")
                for score in scores
            }

    def patch_answered_card_rwkv_review_queue_score_raw(
        self,
        message: bytes,
    ) -> bytes:
        request = scheduler_pb2.RwkvAnsweredCardQueueScorePatchRequest()
        request.ParseFromString(message)
        self.patch_calls.append(request)
        if request.HasField("score"):
            self.active_scores[request.card_id] = request.score.retrievability
        else:
            self.active_scores.pop(request.card_id, None)
        return b""

    def update_rwkv_review_queue_intervening_reviews_raw(
        self,
        message: bytes,
    ) -> bytes:
        request = scheduler_pb2.RwkvReviewQueueInterveningReviewsRequest()
        request.ParseFromString(message)
        self.intervening_calls.append(request)
        return b""

    def set_rwkv_stats_graph_scores(
        self,
        *,
        search: str,
        scores: list[object],
        instant_due: bool = False,
    ) -> int:
        self.stats_calls.append(
            {"search": search, "scores": scores, "instant_due": instant_due}
        )
        if search == rwkv_scheduler.RWKV_FILTERED_BUILD_SNAPSHOT_KEY:
            return 0
        generation = len(self.stats_calls)
        self.stats_generations[search] = generation
        return generation

    def reuse_rwkv_stats_graph_scores(self, generation: int) -> bool:
        return generation in self.stats_generations.values()

    def set_rwkv_card_info_score(self, message: Any) -> None:
        card_id = getattr(message, "card_id")
        retrievability = (
            getattr(message, "retrievability")
            if message.HasField("retrievability")
            else None
        )
        self.card_info_calls.append(
            {
                "card_id": card_id,
                "retrievability": retrievability,
            }
        )
        if retrievability is None:
            self.active_scores.pop(card_id, None)
        else:
            self.active_scores[card_id] = retrievability

    def _active_score_response(
        self,
        card_id: int,
    ) -> scheduler_pb2.RwkvRetrievabilityScoreResponse:
        self.active_score_calls.append(card_id)
        score = self.active_scores.get(card_id)
        response = scheduler_pb2.RwkvRetrievabilityScoreResponse()
        if score is not None:
            response.retrievability = score
        return response

    def get_rwkv_retrievability_score_raw(self, message: bytes) -> bytes:
        request = cards_pb2.CardId()
        request.ParseFromString(message)
        return self._active_score_response(request.cid).SerializeToString()

    def get_rwkv_retrievability_score(self, card_id: int) -> object:
        return self._active_score_response(card_id)

    def get_fsrs_preset_ids_for_cards(self, cids: list[int]) -> SimpleNamespace:
        self.preset_id_calls.append(list(cids))
        return SimpleNamespace(
            items=[
                SimpleNamespace(card_id=card_id, preset_id="1000") for card_id in cids
            ]
        )


def _rwkv_queue_reviewer(
    *,
    rpc: _RwkvQueueScoreRpc,
    review_order: int,
    new_gather_priority: int | None = None,
    batch_size: int | None = None,
    card_count: int = 2,
    rwkv_config_in_other: bool = False,
    rwkv_curve_enabled: bool = True,
    rwkv_instant_order_enabled: bool = True,
    rwkv_candidate_refresh_enabled: bool = False,
    precompute_next_card: bool | None = None,
    rwkv_min_intervening_reviews: int = 0,
    latest_review_elapsed_days_by_card: dict[int, int] | None = None,
) -> SimpleNamespace:
    cards = {
        card_id: _rwkv_card(
            card_id=card_id,
            note_id=card_id * 10,
            duration_millis=1234,
        )
        for card_id in range(1, card_count + 1)
    }
    if 1 in cards:
        cards[1].due = 42
    if 2 in cards:
        cards[2].due = 45

    if latest_review_elapsed_days_by_card is None:
        latest_review_elapsed_days_by_card = {1: 4, 2: 1}

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "did in (100,101)" in sql
            assert "queue = ?" in sql
            assert args == (2,)
            return list(cards)

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            id_prefix = "cid in (" if "from revlog" in sql else "id in ("
            requested_ids_start = sql.index(id_prefix) + len(id_prefix)
            requested_ids_end = sql.index(")", requested_ids_start)
            requested_ids = {
                int(card_id)
                for card_id in sql[requested_ids_start:requested_ids_end].split(",")
            }
            assert requested_ids <= set(cards)
            if "from revlog" in sql:
                assert rwkv_scheduler._rwkv_historical_answer_sql_condition("r") in sql
                return [
                    (
                        card_id,
                        (43 - elapsed_days) * 86_400 * 1000,
                    )
                    for card_id, elapsed_days in latest_review_elapsed_days_by_card.items()
                    if card_id in requested_ids
                ]

            assert "from cards" in sql
            return [
                (
                    card.id,
                    card.nid,
                    card.did,
                    0,
                    card.type,
                    card.queue,
                    card.due,
                    0,
                    card.ivl,
                    card.factor,
                    card.reps,
                    card.lapses,
                    "",
                )
                for card in cards.values()
                if card.id in requested_ids
            ]

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100, 101]

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            config: dict[str, object] = {
                "id": deck_id * 10,
                "reviewOrder": review_order,
            }
            if new_gather_priority is not None:
                config["newCardGatherPriority"] = new_gather_priority
            if rwkv_config_in_other:
                nested: dict[str, object] = {"rwkv_review_enabled": rwkv_curve_enabled}
                nested["rwkv_review_instant_order_enabled"] = rwkv_instant_order_enabled
                nested["rwkv_review_min_intervening_reviews"] = (
                    rwkv_min_intervening_reviews
                )
                nested["rwkv_review_min_elapsed_secs"] = 0
                if rwkv_candidate_refresh_enabled:
                    nested["rwkv_review_candidate_refresh_enabled"] = True
                if precompute_next_card is not None:
                    nested["rwkv_review_precompute_next_card"] = precompute_next_card
                if batch_size is not None:
                    nested["rwkv_review_batch_size"] = batch_size
                config["other"] = {"jschoreels.rwkv": nested}
            else:
                config["rwkvReviewEnabled"] = rwkv_curve_enabled
                config["rwkvReviewInstantOrderEnabled"] = rwkv_instant_order_enabled
                config["rwkvReviewMinInterveningReviews"] = rwkv_min_intervening_reviews
                config["rwkvReviewMinElapsedSecs"] = 0
                if rwkv_candidate_refresh_enabled:
                    config["rwkvReviewCandidateRefreshEnabled"] = True
                if precompute_next_card is not None:
                    config["rwkvReviewPrecomputeNextCard"] = precompute_next_card
                if batch_size is not None:
                    config["rwkvReviewBatchSize"] = batch_size
            return config

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            raise AssertionError("queue scores should bulk-load card rows")

    col = SimpleNamespace(
        _backend=rpc,
        db=DB(),
        decks=Decks(),
        sched=Scheduler(),
        get_card=lambda card_id: (_ for _ in ()).throw(
            AssertionError("queue scores should bulk-load card rows")
        ),
    )
    return SimpleNamespace(mw=SimpleNamespace(col=col), cards=cards)


def _rwkv_reviewer(
    *,
    rwkv_review_enabled: bool = True,
    rwkv_review_enforce_grade_order: bool = True,
    rwkv_review_instant_order_enabled: bool = False,
    rwkv_review_dynamic_preset_replay: bool = False,
    rwkv_review_first_review_elapsed_from_card_creation: bool = False,
    resolved_preset_id: str | None = "1000",
    preset_desired_retention: float | None = None,
    deck_desired_retention: float | None = None,
    rpc: _RwkvQueueScoreRpc | None = None,
    historical_review_rows: (list[tuple[object, ...]] | None) = None,
) -> SimpleNamespace:
    if historical_review_rows is not None:
        historical_review_rows = _benchmark_valid_historical_rows(
            historical_review_rows
        )
    states = SchedulingStates()
    states.current.normal.review.elapsed_days = 7

    class Scheduler:
        def __init__(self) -> None:
            self.states = states

        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            return self.states

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return self._config(deck_id)

        def all_config(self) -> list[dict[str, object]]:
            return [self._config(10)]

        def _config(self, deck_id: int) -> dict[str, object]:
            config: dict[str, object] = {
                "id": deck_id * 10,
                "rwkvReviewEnabled": rwkv_review_enabled,
                "rwkvReviewEnforceGradeOrder": rwkv_review_enforce_grade_order,
                "rwkvReviewInstantOrderEnabled": (rwkv_review_instant_order_enabled),
                "rwkvReviewDynamicPresetReplay": rwkv_review_dynamic_preset_replay,
                "rwkvReviewFirstReviewElapsedFromCardCreation": (
                    rwkv_review_first_review_elapsed_from_card_creation
                ),
            }
            if deck_desired_retention is not None:
                config["desiredRetention"] = deck_desired_retention
            return config

    col = SimpleNamespace(
        sched=Scheduler(),
        decks=Decks(),
    )
    if rpc is not None:
        col._backend = rpc
    if historical_review_rows is not None:

        class DB:
            def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
                assert "from revlog r" in sql
                assert "join cards c" in sql
                assert args == ()
                return historical_review_rows

            def execute(self, sql: str) -> None:
                pytest.fail(f"unexpected DB execute: {sql}")

            def executemany(
                self,
                sql: str,
                rows: list[tuple[int, float, str, int, str, int]],
            ) -> None:
                pytest.fail(f"unexpected DB executemany: {sql}, {rows}")

        col.db = DB()
    if resolved_preset_id is not None:
        col.fsrs_preset_for_card = lambda card_id: SimpleNamespace(
            id=resolved_preset_id,
            desired_retention=preset_desired_retention,
        )

    return SimpleNamespace(
        _v3=SimpleNamespace(states=states),
        mw=SimpleNamespace(col=col),
    )


def _rwkv_cache_reviewer(
    *,
    profile_folder: Path,
    rows: list[tuple[int, ...]],
    deck_config_overrides: dict[str, object] | None = None,
) -> SimpleNamespace:
    rows[:] = cast(list[tuple[int, ...]], _benchmark_valid_historical_rows(rows))
    states = SchedulingStates()
    rwkv_retrievability_rows: list[tuple[int, float, str, int, str, int]] = []
    saved_deck_configs: list[dict[str, object]] = []

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[int, ...]]:
            if "PRAGMA table_info" in sql:
                if "revlog" in sql:
                    return [
                        (0, "id"),
                        (1, "cid"),
                        (2, "ease"),
                        (3, "ivl"),
                        (4, "lastIvl"),
                        (5, "time"),
                        (6, "factor"),
                        (7, "type"),
                    ]
                return [
                    (0, "revlog_id"),
                    (1, "prediction"),
                    (2, "source"),
                    (3, "updated_at"),
                    (4, "sample_role"),
                    (5, "fold_index"),
                ]
            if "FROM search_stats_rwkv_review_retrievability cache" in sql:
                requested_ids = _sql_integers_inside_first_in_clause(sql)
                return [
                    (review_id, prediction)
                    for review_id, prediction, *_ in rwkv_retrievability_rows
                    if review_id in requested_ids
                ]
            assert "from revlog r" in sql
            assert "join cards c" in sql
            selected = list(rows)
            if "and r.cid in (" in sql:
                _, _, after_in = sql.partition("and r.cid in (")
                card_ids = {
                    int(value) for value in after_in.partition(")")[0].split(",")
                }
                selected = [row for row in selected if row[1] in card_ids]
            if args:
                assert len(args) == 1
                after_review_id = args[0]
                assert isinstance(after_review_id, int)
                return [row for row in selected if row[0] > after_review_id]
            return selected

        def scalar(self, sql: str, *args: object) -> int | None:
            if "select crt from col" in sql:
                assert args == ()
                return 12345
            if sql == "select max(id) from revlog":
                assert not args
                return max((row[0] for row in rows), default=None)
            if "sample_role =" in sql:
                assert len(args) == 2
                last_review_id, sample_role = args
                assert isinstance(last_review_id, int)
                return next(
                    (
                        1
                        for review_id, prediction, _, _, row_sample_role, _ in rwkv_retrievability_rows
                        if review_id <= last_review_id
                        and 0 <= prediction <= 1
                        and row_sample_role == sample_role
                    ),
                    None,
                )
            assert "from revlog" in sql
            assert len(args) == 1
            if "order by id desc" in sql:
                card_id = args[0]
                assert isinstance(card_id, int)
                review_ids = [
                    row[0]
                    for row in rows
                    if row[1] == card_id
                    and 1 <= row[4] <= 4
                    and (row[6] in (0, 1, 2, 3) or row[6] == 4)
                ]
                return max(review_ids, default=None)

            last_review_id = args[0]
            assert isinstance(last_review_id, int)
            if "search_stats_rwkv_review_retrievability" in sql:
                review_ids = {
                    row[0]
                    for row in rows
                    if row[0] <= last_review_id
                    and 1 <= row[4] <= 4
                    and (row[6] in (0, 1, 2, 3) or row[6] == 4)
                }
                return sum(
                    1
                    for review_id, prediction, *_ in rwkv_retrievability_rows
                    if review_id in review_ids and 0 <= prediction <= 1
                )
            return sum(1 for row in rows if row[0] <= last_review_id)

        def execute(self, sql: str) -> None:
            pytest.fail(f"unexpected DB execute: {sql}")

        def executemany(
            self,
            sql: str,
            cache_rows: list[tuple[int, float, str, int, str, int]],
        ) -> None:
            pytest.fail(f"unexpected DB executemany: {sql}, {cache_rows}")

    class Backend:
        def set_rwkv_review_retrievability_cache_rows(
            self,
            *,
            source: str,
            rows: Sequence[object],
        ) -> None:
            existing = {row[0]: row for row in rwkv_retrievability_rows}
            for row in rows:
                review_id = getattr(row, "revlog_id")
                prediction = getattr(row, "prediction")
                sample_role = getattr(row, "sample_role", "final_fit")
                fold_index = getattr(row, "fold_index", -1)
                existing[review_id] = (
                    review_id,
                    prediction,
                    source,
                    0,
                    sample_role,
                    fold_index,
                )
            rwkv_retrievability_rows[:] = [
                existing[review_id] for review_id in sorted(existing)
            ]

        def prune_rwkv_review_retrievability_cache_rows(
            self,
            *,
            source: str,
            keep: Sequence[object],
            superseded_sources: Sequence[str],
        ) -> int:
            kept = {
                (
                    getattr(key, "revlog_id"),
                    getattr(key, "sample_role"),
                    getattr(key, "fold_index"),
                )
                for key in keep
            }
            before = len(rwkv_retrievability_rows)
            rwkv_retrievability_rows[:] = [
                row
                for row in rwkv_retrievability_rows
                if row[2] not in superseded_sources
                and (row[2] != source or (row[0], row[4], row[5]) in kept)
            ]
            return before - len(rwkv_retrievability_rows)

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            return states

    class Decks:
        def all_names_and_ids(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=100)]

        def all_config(self) -> list[dict[str, object]]:
            return [self.config_dict_for_deck_id(100)]

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100]

        def get_config(self, config_id: int) -> dict[str, object] | None:
            if config_id == 1000:
                return self.config_dict_for_deck_id(100)
            return None

        def update_config(self, config: dict[str, object]) -> None:
            saved_deck_configs.append(config)

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            config: dict[str, object] = {
                "id": deck_id * 10,
                "rwkvReviewEnabled": True,
            }
            if deck_config_overrides is not None:
                config.update(deck_config_overrides)
            return config

    col = SimpleNamespace(
        db=DB(),
        sched=Scheduler(),
        decks=Decks(),
        _backend=Backend(),
        path=str(profile_folder / "collection.anki2"),
        fsrs_preset_for_card=lambda card_id: SimpleNamespace(id="1000"),
        rwkv_retrievability_rows=rwkv_retrievability_rows,
        saved_deck_configs=saved_deck_configs,
    )
    mw = SimpleNamespace(
        col=col,
        pm=SimpleNamespace(profileFolder=lambda: str(profile_folder)),
    )
    return SimpleNamespace(_v3=SimpleNamespace(states=states), mw=mw)


def _benchmark_valid_historical_rows(
    rows: Sequence[tuple[object, ...]],
) -> list[tuple[object, ...]]:
    seen_cards: set[int] = set()
    normalized: list[tuple[object, ...]] = []
    for row in rows:
        if len(row) < 7 or not isinstance(row[1], int):
            normalized.append(row)
            continue
        card_id = row[1]
        if card_id in seen_cards:
            normalized.append(row)
            continue
        seen_cards.add(card_id)
        normalized.append((*row[:6], 0, *row[7:]))
    return normalized


def _rwkv_sse_harness_review_retrievability(
    col: SimpleNamespace,
    revlog_ids: list[int],
) -> dict[str, object]:
    requested_review_ids = list(dict.fromkeys(revlog_ids))
    if not requested_review_ids:
        return {"column": None, "data": []}

    table = "search_stats_rwkv_review_retrievability"
    reviews = ",".join(str(revlog_id) for revlog_id in requested_review_ids)
    predictions_by_revlog_id = {
        row[0]: row[1]
        for row in col.db.all(f"""
        SELECT cache.revlog_id, cache.prediction
        FROM {table} cache
        WHERE cache.revlog_id IN ({reviews})
        ORDER BY cache.revlog_id
        """)
        if row[0] in requested_review_ids
        and _rwkv_sse_harness_valid_probability(row[1])
    }

    if set(requested_review_ids) - set(predictions_by_revlog_id):
        return {"column": None, "data": []}

    return {
        "column": table,
        "data": sorted(predictions_by_revlog_id.items()),
    }


def _rwkv_sse_harness_valid_probability(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value <= 1
    )


def _sql_integers_inside_first_in_clause(sql: str) -> set[int]:
    _, _, after_in = sql.partition(" IN (")
    inside, _, _ = after_in.partition(")")
    return {int(value.strip()) for value in inside.split(",") if value.strip()}


def _attach_progress_taskman(
    mw: SimpleNamespace,
) -> tuple[Any, list[dict[str, object]]]:
    progress_updates: list[dict[str, object]] = []

    class Progress:
        def update(self, **kwargs: object) -> None:
            progress_updates.append(kwargs)

    class Taskman:
        def __init__(self) -> None:
            self.with_progress_kwargs: dict[str, object] | None = None

        def run_on_main(self, callback: object) -> None:
            assert callable(callback)
            callback()

        def with_progress(
            self,
            task: object,
            on_done: object,
            **kwargs: object,
        ) -> None:
            assert callable(task)
            assert callable(on_done)
            self.with_progress_kwargs = kwargs
            future: Future[bool] = Future()
            try:
                future.set_result(task())
            except Exception as exc:
                future.set_exception(exc)
            on_done(future)

    taskman = Taskman()
    mw.taskman = taskman
    mw.progress = Progress()
    mw.inMainThread = lambda: True
    return taskman, progress_updates


def _expected_preset_hash(preset_id: str) -> int:
    digest = hashlib.blake2b(preset_id.encode("utf8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & ((1 << 63) - 1)


def _rwkv_card(
    *,
    card_id: int,
    note_id: int,
    duration_millis: int,
    deck_id: int = 100,
    last_review_time: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=card_id,
        nid=note_id,
        did=deck_id,
        type=2,
        queue=2,
        due=50,
        ivl=4,
        factor=2500,
        reps=5,
        lapses=1,
        last_review_time=last_review_time,
        time_taken=lambda capped=True: duration_millis,
    )


def _rwkv_review_input(*, card_id: int, note_id: int) -> RwkvReviewInput:
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=card_id,
            note_id=note_id,
            deck_id=100,
            preset_id=1000,
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=2,
        card_queue=2,
        card_due=50,
        interval_days=4,
        ease_factor=2500,
        reps=5,
        lapses=1,
        day_offset=42,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=7,
        current_elapsed_seconds=604800,
    )


def _start_multi_batch_execution_lock_holder(
    release: threading.Event,
) -> threading.Thread:
    acquired = threading.Event()

    def hold() -> None:
        rwkv_scheduler._reviewer_backend_execution_lock.acquire()
        try:
            acquired.set()
            assert release.wait(timeout=5)
        finally:
            rwkv_scheduler._reviewer_backend_execution_lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    assert acquired.wait(timeout=5)
    return thread


def _rwkv_async_test_work(
    backend: object,
    *,
    state_generation: int = 0,
) -> rwkv_scheduler.RwkvReviewQueueOrderAsyncWork:
    review_input = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, review_input)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    return rwkv_scheduler.RwkvReviewQueueOrderAsyncWork(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        batch_size=512,
        state_generation=state_generation,
        input_build=input_build,
        inputs_by_card_id=((1, review_input),),
        predictions=(None,),
        requests_by_index=(),
        resident_inputs_by_index=((0, review_input),),
        cache_hits=0,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        backend=cast(Any, backend),
    )


def _rwkv_checkpoint_test_history(
    review_count: int,
) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
    reviews = [
        replace(
            _rwkv_review_input(
                card_id=(index % 2) + 1,
                note_id=10 + (index % 2),
            ),
            is_query=False,
            ease=(index % 4) + 1,
            interval_days=index + 1,
        )
        for index in range(review_count)
    ]
    review_ids = [1_000 + index * 1_000 for index in range(review_count)]
    previous_ids: dict[int, int] = {}
    previous_intervals: dict[int, int] = {}
    review_counts: dict[int, int] = {}
    history_hash = rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    for review_id, review in zip(review_ids, reviews, strict=True):
        card_id = review.identity.card_id
        previous_ids[card_id] = review_id
        if review.interval_days is not None:
            previous_intervals[card_id] = review.interval_days
        review_counts[card_id] = review_counts.get(card_id, 0) + 1
        history_hash = rwkv_scheduler._rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )

    return rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=review_ids,
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=review_ids[-1],
        review_count=review_count,
        history_hash=history_hash,
        replay_key="checkpoint-replay",
    )


def _assert_rwkv_checkpoint_history_matches(
    actual: rwkv_scheduler.RwkvHistoricalReviewInputs,
    expected: rwkv_scheduler.RwkvHistoricalReviewInputs,
) -> None:
    assert actual.reviews == []
    assert actual.review_ids == []
    assert actual.previous_review_id_by_card == expected.previous_review_id_by_card
    assert (
        actual.previous_interval_days_by_card == expected.previous_interval_days_by_card
    )
    assert actual.review_count_by_card == expected.review_count_by_card
    assert actual.last_review_id == expected.last_review_id
    assert actual.review_count == expected.review_count
    assert actual.history_hash == expected.history_hash
    assert actual.replay_key == expected.replay_key


def _rwkv_resident_identity(
    *,
    last_review_id: int = 2000,
    review_count: int = 2,
    history_hash: str = "c" * 64,
    replay_key: str = "canonical-replay",
) -> rwkv_scheduler.RwkvResidentStateIdentity:
    return rwkv_scheduler.RwkvResidentStateIdentity(
        last_review_id=last_review_id,
        review_count=review_count,
        history_hash=history_hash,
        replay_key=replay_key,
    )


def _rwkv_canonical_history() -> rwkv_scheduler.RwkvHistoricalReviewInputs:
    return rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card={},
        previous_interval_days_by_card={},
        review_count_by_card={},
        last_review_id=2000,
        review_count=2,
        history_hash="d" * 64,
        replay_key="canonical-replay",
    )


def _rwkv_memorised_test_identity(
    *,
    day_offset: int,
    review_ids: Sequence[int],
    reviews: Sequence[RwkvReviewInput],
    model: str = "same",
    replay_key: str = "same-replay",
) -> str:
    history_hash = rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    for review_id, review in zip(review_ids, reviews, strict=True):
        history_hash = rwkv_scheduler._rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )
    return json.dumps(
        {
            "version": 3,
            "model": model,
            "replayKey": replay_key,
            "historyHash": history_hash,
            "dayOffset": day_offset,
            "lastReviewId": review_ids[-1] if review_ids else 0,
            "reviewCount": len(review_ids),
        },
        sort_keys=True,
    )


def _normal_review_state(interval: int, fuzz_delta: int) -> SchedulingState:
    state = SchedulingState()
    state.normal.review.scheduled_days = interval
    state.normal.review.fuzz_delta_days = fuzz_delta
    return state


def _learning_state() -> SchedulingState:
    state = SchedulingState()
    state.normal.learning.scheduled_secs = 60
    return state


def _relearning_state() -> SchedulingState:
    state = SchedulingState()
    state.normal.relearning.review.scheduled_days = 2
    state.normal.relearning.learning.scheduled_secs = 120
    return state


def _filtered_preview_state() -> SchedulingState:
    state = SchedulingState()
    state.filtered.preview.scheduled_secs = 180
    return state
