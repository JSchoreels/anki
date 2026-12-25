# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build, run and cancel workload forecast jobs."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from array import array
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import Any, cast

from anki import scheduler_pb2
from anki.collection import Collection
from anki.consts import (
    CARD_TYPE_LRN,
    CARD_TYPE_NEW,
    CARD_TYPE_RELEARNING,
    CARD_TYPE_REV,
)
from anki.decks import DeckId
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    forecast_replay_store,
    input_batches,
    models,
    queue_context,
    runtime_state,
    settings,
    state_cache,
    temporary_backend,
    workload,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewInputBatchBuild,
    _ReviewerBackendWarmupInvalidated,
    _RwkvWorkloadForecastJob,
)
from aqt.rwkv_forecast import (
    _RWKV_FORECAST_STRATIFIED_PATHS,
    RWKV_FORECAST_SCHEDULER_FSRS,
    RWKV_FORECAST_SCHEDULER_RWKV,
    RWKV_FORECAST_SCHEDULER_SM2,
    _rwkv_forecast_col_config,
    _rwkv_forecast_due_day,
    _rwkv_forecast_group,
    _rwkv_forecast_history_calibration,
    _rwkv_forecast_result,
    _rwkv_forecast_retention_valid,
    _rwkv_forecast_review_time_model,
    _rwkv_instant_forecast_rebase_cards,
    _rwkv_instant_forecast_scope,
    _rwkv_partial_forecast_result,
    _RwkvForecastCalibration,
    _RwkvForecastPartial,
    _RwkvForecastReplayPredictions,
    _RwkvForecastReplaySource,
    _RwkvForecastReviewTimeModel,
    _RwkvInstantForecastHistory,
    forecast_history_from_reviews,
)
from aqt.rwkv_history_rows import NativeReviewInputs
from aqt.rwkv_types import (
    RwkvForecastCardInput,
    RwkvReviewInput,
    RwkvWorkloadProgressCallback,
)


def _rwkv_forecast_review_history(
    reviewer: object,
    *,
    deck_ids: set[int],
    recent_count: int,
    include_calibration: bool = False,
) -> _RwkvInstantForecastHistory:
    """Use Anki's canonical history API to capture real review timing."""

    from aqt.rwkv_history import history_fingerprint_request

    timing = common._timing_today(reviewer)
    today = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(today, int) or not isinstance(next_day_at, int):
        raise ValueError("Unable to determine the forecast's scheduler day")
    col = common._collection(reviewer)
    backend = getattr(col, "_backend", None)
    build = getattr(backend, "rwkv_historical_review_inputs", None)
    if not callable(build):
        raise ValueError("RWKV review history is unavailable for the forecast")
    # Read before the history so that a later state change is never missed.
    with runtime_state.lifecycle.lock:
        state_key = (id(runtime_state._reviewer_backend), id(col))
        state_generation = runtime_state.lifecycle.observe_generation(state_key)
    history_request = history_fingerprint_request(reviewer, frozenset())
    history = build(
        scheduler_pb2.RwkvHistoricalReviewInputsRequest(history=history_request)
    )

    def replay_source() -> _RwkvForecastReplaySource:
        return _RwkvForecastReplaySource(
            _rwkv_forecast_history_key(history_request, history),
            (id(col), str(getattr(col, "path", None))),
            state_key,
            state_generation,
            today - 365,
            today,
            history.reviews,
            cache_metadata._rwkv_state_cache_dir(reviewer),
        )

    return forecast_history_from_reviews(
        history.reviews,
        deck_ids=deck_ids,
        recent_count=recent_count,
        today=today,
        next_day_at=next_day_at,
        replay_source=replay_source if include_calibration else None,
    )


def _rwkv_forecast_history_key(
    request: object, history: object
) -> tuple[object, ...] | None:
    """Identify the replayed history: selection, size, last review and a digest.

    The digest covers every field of every row (and so every field the replay
    reads), not only the review, card, ease and kind. None means unidentifiable.
    """
    try:
        reviews = getattr(history, "reviews")
        serialize = getattr(history, "SerializeToString", None)
        digest = hashlib.blake2b(digest_size=16)
        if callable(serialize):
            digest.update(serialize(deterministic=True))
        else:
            for row in reviews:
                digest.update(row.SerializeToString())
        request_digest = hashlib.blake2b(
            request.SerializeToString(deterministic=True),  # type: ignore[attr-defined]
            digest_size=16,
        ).hexdigest()
        return (
            len(reviews),
            max((int(row.review_id) for row in reviews), default=0),
            request_digest,
            digest.hexdigest(),
        )
    except Exception:
        logger.debug("unable to identify the forecast history", exc_info=True)
        return None


def _rwkv_forecast_runtime_identity(backend: object) -> tuple[object, ...] | None:
    """What decides a replayed prediction besides the history; None if unknown."""
    model = getattr(backend, "model_name", None)
    precision = getattr(backend, "state_precision", None)
    if not isinstance(model, str) or not isinstance(precision, str):
        return None
    return (
        id(backend),
        type(backend).__qualname__,
        model,
        getattr(backend, "instant_model_name", None),
        precision,
        os.environ.get("ANKI_RWKV_MODEL_PATH"),
    )


def _rwkv_forecast_replay_cache_key(
    backend: object, source: _RwkvForecastReplaySource
) -> tuple[object, ...] | None:
    runtime = _rwkv_forecast_runtime_identity(backend)
    if runtime is None or source.history_key is None:
        return None
    # A change since the history was read (template edit, sync, history
    # edit, profile switch, model change) retires the captured generation.
    if runtime_state.lifecycle.generation(source.state_key) != source.state_generation:
        return None
    return (
        source.profile,
        source.state_key,
        source.state_generation,
        source.history_key,
        runtime,
    )


def _stored_runtime(key: tuple[object, ...]) -> tuple[object, ...]:
    """The runtime identity in a cache key, without its process-local id."""
    return cast(tuple[object, ...], key[4])[1:]


def _rwkv_forecast_remember_replay(
    key: tuple[object, ...],
    source: _RwkvForecastReplaySource,
    replay: _RwkvForecastReplayPredictions,
) -> bool:
    """Cache a replay unless the state changed since the history was read."""
    with runtime_state.lifecycle.lock:
        if (
            runtime_state.lifecycle.generation(source.state_key)
            != source.state_generation
        ):
            return False
        cache = runtime_state._rwkv_forecast_replay_cache
        with runtime_state._rwkv_forecast_replay_cache_lock:
            cache[key] = replay
            cache.move_to_end(key)
            while len(cache) > runtime_state._RWKV_FORECAST_REPLAY_CACHE_SIZE:
                cache.popitem(last=False)
    return True


def _rwkv_forecast_stored_replay(
    key: tuple[object, ...], source: _RwkvForecastReplaySource
) -> _RwkvForecastReplayPredictions | None:
    """A replay saved by an earlier launch that covers this history."""
    if source.cache_dir is None:
        return None
    started = time.monotonic()
    replay = forecast_replay_store.load(source.cache_dir, _stored_runtime(key))
    if replay is None or not forecast_replay_store.replay_covers(replay, source):
        return None
    if replay.row_count < len(source.rows):
        # Keep it under the history it was made for: only an exact match skips
        # the check that few enough days are missing.
        key = (*key[:3], (replay.row_count, replay.rows_digest), key[4])
    _rwkv_forecast_remember_replay(key, source, replay)
    logger.debug(
        "RWKV Instant forecast replay loaded: added=%s saved_ms=%.1f load_ms=%.1f",
        len(source.rows) - replay.row_count,
        replay.elapsed_ms,
        (time.monotonic() - started) * 1000,
    )
    return replay


def _rwkv_forecast_replay_predictions(
    backend: object,
    replay: Callable[..., Sequence[tuple[int, float]]],
    source: _RwkvForecastReplaySource,
    report_progress: RwkvWorkloadProgressCallback,
    paths: int,
) -> _RwkvForecastReplayPredictions:
    """Replay the whole history, keeping only the predictions calibration reads."""

    started = time.monotonic()
    key = _rwkv_forecast_replay_cache_key(backend, source)
    if key is not None:
        with runtime_state._rwkv_forecast_replay_cache_lock:
            cached = runtime_state._rwkv_forecast_replay_cache.get(key)
            # Targets are the last 365 days: a window not older than the cached
            # one is covered (the clock moving backwards is not).
            if cached is not None and cached.window_start <= source.window_start:
                runtime_state._rwkv_forecast_replay_cache.move_to_end(key)
                logger.debug(
                    "RWKV Instant forecast replay cache hit: reviews=%s "
                    "kept=%s saved_ms=%.1f lookup_ms=%.1f",
                    len(source.rows),
                    len(cached.review_ids),
                    cached.elapsed_ms,
                    (time.monotonic() - started) * 1000,
                )
                return cached
            # Same profile, state and runtime, whatever the history.
            earlier = [
                (other, value)
                for other, value in runtime_state._rwkv_forecast_replay_cache.items()
                if other[:3] == key[:3] and other[4:] == key[4:]
            ]
        for other, value in reversed(earlier):
            if forecast_replay_store.replay_covers(value, source):
                with runtime_state._rwkv_forecast_replay_cache_lock:
                    if other in runtime_state._rwkv_forecast_replay_cache:
                        runtime_state._rwkv_forecast_replay_cache.move_to_end(other)
                logger.debug(
                    "RWKV Instant forecast replay cache reused: added=%s saved_ms=%.1f",
                    len(source.rows) - value.row_count,
                    value.elapsed_ms,
                )
                return value
        stored = _rwkv_forecast_stored_replay(key, source)
        if stored is not None:
            return stored
    # Canonical rows pack to the same bytes without an object per review.
    reviews = NativeReviewInputs(source.rows)
    predictions = replay(
        reviews=reviews,
        progress=lambda _current, _total: report_progress(0, paths),
    )
    del reviews
    review_ids = array("q")
    kept = array("d")
    for index, prediction in predictions:
        if 0 <= index < len(source.rows) and (
            int(source.rows[index].day_offset) >= source.window_start
        ):
            review_ids.append(int(source.rows[index].review_id))
            kept.append(float(prediction))
    result = _RwkvForecastReplayPredictions(
        len(source.rows),
        forecast_replay_store.rows_digest(source.rows) if key is not None else b"",
        source.window_start,
        source.today,
        review_ids,
        kept,
        (time.monotonic() - started) * 1000,
    )
    remembered = False
    if key is not None:
        remembered = _rwkv_forecast_remember_replay(key, source, result)
        if remembered and source.cache_dir is not None:
            forecast_replay_store.save(source.cache_dir, _stored_runtime(key), result)
    logger.debug(
        "RWKV Instant forecast replay cache miss: reviews=%s kept=%s stored=%s "
        "spent_ms=%.1f",
        len(source.rows),
        len(kept),
        remembered,
        result.elapsed_ms,
    )
    return result


def _rwkv_forecast_calibration(
    backend: object,
    history: _RwkvInstantForecastHistory,
    report_progress: RwkvWorkloadProgressCallback,
    paths: int,
    replayed: _RwkvForecastReplayPredictions | None = None,
) -> _RwkvForecastCalibration | None:
    replay = getattr(backend, "forecast_history_predictions", None)
    source = history.calibration_replay
    if source is None or not source.rows or not callable(replay):
        return None
    report_progress(0, paths)
    if replayed is None:
        replayed = _rwkv_forecast_replay_predictions(
            backend, replay, source, report_progress, paths
        )
    # Recomputed on every run: the targets depend on today.
    return _rwkv_forecast_history_calibration(
        history.calibration_targets,
        replayed.review_ids,
        enumerate(replayed.predictions),
    )


def _rwkv_forecast_prepare_review_time(
    backend: object,
    history: _RwkvInstantForecastHistory,
    report_progress: RwkvWorkloadProgressCallback,
    paths: int,
) -> tuple[_RwkvForecastReviewTimeModel | None, _RwkvForecastCalibration | None]:
    replayed = None
    replay = getattr(backend, "forecast_history_predictions", None)
    if history.calibration_replay is not None and callable(replay):
        report_progress(0, paths)
        replayed = _rwkv_forecast_replay_predictions(
            backend, replay, history.calibration_replay, report_progress, paths
        )
    model = _rwkv_forecast_review_time_model(history, replayed)
    logger.debug(
        "RWKV Instant forecast review-time model: samples=%s grades=%s",
        model.samples if model else 0,
        sum(grade is not None for grade in model.grades) if model else 0,
    )
    calibration = None
    if paths in _RWKV_FORECAST_STRATIFIED_PATHS:
        calibration_started = time.monotonic()
        calibration = _rwkv_forecast_calibration(
            backend, history, report_progress, paths, replayed
        )
        logger.debug(
            "RWKV Instant forecast answer calibration: days=%s "
            "observed_sigma=%s modeled_sigma=%s scale=%s elapsed_ms=%.1f",
            calibration.days if calibration else 0,
            calibration.observed_sigma if calibration else None,
            calibration.modeled_sigma if calibration else None,
            calibration.scale if calibration else None,
            (time.monotonic() - calibration_started) * 1000,
        )
    return model, calibration


def _study_deck_search(col: Collection, deck_id: int, search: str) -> str:
    # IDs avoid special deck names and wildcard expansion. Group any extra
    # search so an OR cannot include cards outside the study tree.
    ids = col.decks.deck_and_child_ids(DeckId(deck_id))
    if deck_id not in ids:
        raise ValueError("The study deck no longer exists")
    subtree = "did:" + ",".join(map(str, ids))
    return col.build_search_string(subtree, search) if search else subtree


def _forecast_input_build(
    reviewer: object, col: Collection | None, study_deck_id: int | None, search: str
) -> RwkvReviewInputBatchBuild:
    if study_deck_id is not None:
        if col is None:
            raise ValueError("Anki collection is unavailable")
        search = _study_deck_search(col, study_deck_id, search)
    input_build = input_batches._rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=search,
        include_suspended_review=False,
        include_new_cards=True,
        batch_size_override=None,
        include_comparison_data=True,
        track_elapsed_since=True,
        # FSRS and SM-2 presets are forecast with their own schedulers.
        include_disabled_decks=True,
    )
    if input_build is None:
        raise ValueError("Unable to load RWKV review inputs for the requested search")
    return queue_context._resolve_dynamic_desired_retentions_for_input_build(
        reviewer, input_build
    )


def forecast_rwkv_workload(  # noqa: PLR0913
    *,
    mw: object | None = None,
    search: str = "",
    study_deck_id: int | None = None,
    days: int = 30,
    paths: int = 200,
    seed: int = 0,
    state_update_interval: int = 1,
    fast: bool = False,
    max_interval: int = 36500,
    review_limit: int | None = None,
    include_memorized: bool = False,
    progress: RwkvWorkloadProgressCallback | None = None,
    partial_progress: Callable[
        [dict[str, object], int, int, Sequence[float | None]], None
    ]
    | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, object]:
    """Forecast the daily workload of the cards matched by `search`.

    Add-on API (see docs/rwkv.MD, "Workload forecast"). Simulates `paths`
    seeded answer paths of `days` days from the current RWKV state, each
    preset at its own desired retention (Dynamic DR included), scheduler and
    per-deck limits, and returns plain data: per day, mean/p1/p5/p50/p95/p99
    of reviews due, reviews done, new cards, lapses, answer seconds and
    average predicted recall. `review_limit` replaces the maximum reviews per
    day of the whole forecast. `include_memorized` adds the predicted recall
    summed over all studied cards, at the cost of scoring them all every day.
    """

    if mw is None:
        import aqt

        mw = aqt.mw
    days = int(days)
    paths = int(paths)
    if not 1 <= days <= 365:
        raise ValueError("forecast days must be 1..365")
    if not 1 <= paths <= 2000:
        raise ValueError("forecast paths must be 1..2000")
    if review_limit is not None and not 0 <= review_limit <= 9999:
        raise ValueError("forecast review limit must be 0..9999")
    reviewer = SimpleNamespace(mw=mw)
    if (
        not models.configure_reviewer_backend_from_environment()
        or runtime_state._reviewer_backend is None
    ):
        raise ValueError("RWKV backend is not available")
    if not backend_access._reviewer_backend_warmed_up(
        reviewer
    ) and not state_cache.load_rwkv_state_cache(mw):
        raise ValueError("RWKV state cache is not ready. Build it first.")
    backend = runtime_state._reviewer_backend
    supports_resident = getattr(backend, "supports_resident_workload_simulation", None)
    forecast = getattr(backend, "forecast_workload", None)
    if (
        not callable(supports_resident)
        or not supports_resident()
        or not callable(forecast)
    ):
        raise ValueError("RWKV backend does not support workload forecasts")

    col = cast(Collection | None, common._collection(reviewer))
    input_build = _forecast_input_build(reviewer, col, study_deck_id, search)
    all_inputs = [
        review_input
        for batch in input_build.inputs_by_batch_size.values()
        for _, review_input in batch
        if review_input.card_type
        in (CARD_TYPE_NEW, CARD_TYPE_LRN, CARD_TYPE_REV, CARD_TYPE_RELEARNING)
        and not review_input.in_filtered_deck
    ]
    # Keep the existing Curve forecast unchanged. Instant includes cards in
    # learning because their next answer can affect the shared model state.
    all_cards, groups, new_cards_ignore_review_limit = _rwkv_forecast_cards_and_groups(
        col, all_inputs
    )
    scope = None
    if (
        all_cards
        and col is not None
        and (
            study_deck_id is not None
            or review_limit is not None
            or settings._rwkv_collection_config_state(reviewer).instant_enabled
        )
    ):
        scope = _rwkv_instant_forecast_scope(col, all_cards, study_deck_id)
    instant_used = bool(
        scope
        and (scope.instant_decks or models._rwkv_runtime_models().curve_model is None)
    )
    if instant_used:
        cards = all_cards
    else:
        cards, groups, new_cards_ignore_review_limit = _rwkv_forecast_cards_and_groups(
            col,
            [
                review_input
                for _, review_input, _ in workload._rwkv_simulation_inputs(input_build)
            ],
        )
    review_model = (
        None if instant_used else workload._rwkv_simulator_review_model(reviewer)
    )
    # Limits of the decks above an explicit study deck must not reduce the
    # override. Without a study deck, the override caps the whole forecast.
    limit_override = (
        None if review_limit is None else (int(review_limit), study_deck_id)
    )
    start = time.monotonic()
    output: object = (paths, [], [], 0)
    calibration: _RwkvForecastCalibration | None = None
    review_time_model: _RwkvForecastReviewTimeModel | None = None
    if cards:
        restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
        with temporary_backend._temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=workload._no_rwkv_cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot or _no_rwkv_cache_restore,
            restore_required=lambda: False,
        ) as temporary:
            if temporary is None:
                raise ValueError("RWKV backend state is busy")
            operation, _snapshot = temporary

            def report_progress(current: int, total: int) -> None:
                workload._check_rwkv_workload_cancel(cancel_event)
                operation.require_current()
                if progress is not None:
                    progress(current, total)

            try:
                if instant_used:
                    instant_forecast = getattr(
                        backend, "forecast_instant_workload", None
                    )
                    if not callable(instant_forecast):
                        raise ValueError(
                            "RWKV backend does not support Instant forecasts"
                        )
                    if col is None:
                        raise ValueError("Anki collection is unavailable")
                    if scope is None:
                        raise ValueError(
                            "Unable to determine the Instant forecast's study deck"
                        )
                    timing = common._timing_today(reviewer)
                    today = getattr(timing, "days_elapsed", None)
                    next_day_at = getattr(timing, "next_day_at", None)
                    if not isinstance(today, int) or not isinstance(next_day_at, int):
                        raise ValueError(
                            "Unable to determine the forecast's scheduler day"
                        )
                    min_intervening = int(
                        scope.study_config.rwkv_review_min_intervening_reviews
                    )
                    history = _rwkv_forecast_review_history(
                        reviewer,
                        deck_ids={card.group for card in cards},
                        recent_count=min_intervening,
                        include_calibration=True,
                    )
                    review_time_model, calibration = _rwkv_forecast_prepare_review_time(
                        backend, history, report_progress, paths
                    )
                    history = history._replace(
                        calibration_targets={}, calibration_replay=None
                    )
                    intervening: dict[int, int] = {}
                    for count, card_id in enumerate(history.recent_card_ids):
                        intervening.setdefault(card_id, count)
                    day_start = next_day_at - 86_400
                    now_millis = int(time.time() * 1000)
                    cards = _rwkv_instant_forecast_rebase_cards(
                        cards,
                        getattr(input_build, "elapsed_since_secs_by_card_id", {}),
                        now=now_millis // 1000,
                        today=today,
                        next_day_at=next_day_at,
                    )
                    short_term = bool(
                        _rwkv_forecast_col_config(
                            col, "fsrsShortTermWithStepsEnabled", True
                        )
                    )
                    root_config = getattr(col, "decks").config_dict_for_deck_id(
                        scope.study_deck_id
                    )
                    refresh_interval = settings._rwkv_review_refresh_interval(
                        root_config
                    )
                    precompute = settings._rwkv_review_precompute_next_card(root_config)
                    candidate_refresh = settings._rwkv_review_candidate_refresh_enabled(
                        root_config
                    )
                    order = int(scope.study_config.review_order)
                    if not precompute:
                        refresh_interval = 1
                        candidate_refresh = False
                    learn_ahead = _rwkv_forecast_col_config(col, "learnAheadSecs", 1200)
                    if not isinstance(learn_ahead, int):
                        learn_ahead = 1200
                    partial_metadata: dict[str, object] = {
                        "version": 1,
                        "days": days,
                        "paths": paths,
                        "seed": int(seed),
                        "cards": len(cards),
                        "model": "instant",
                    }
                    if paths in _RWKV_FORECAST_STRATIFIED_PATHS:
                        partial_metadata["scenario_kind"] = "stratified"
                        if calibration:
                            partial_metadata["scenario_history_days"] = calibration.days
                            partial_metadata["scenario_bias_sd"] = calibration.bias_sd
                        else:
                            partial_metadata["scenario_calibration"] = (
                                "insufficient_history"
                            )

                    def report_day(
                        path: int, day: int, values: Sequence[float | None]
                    ) -> None:
                        workload._check_rwkv_workload_cancel(cancel_event)
                        operation.require_current()
                        if partial_progress is not None:
                            partial_progress(partial_metadata, path, day, values)

                    output = instant_forecast(
                        cards=cards,
                        decks=scope.decks,
                        deck_configs=scope.deck_configs,
                        study_deck_id=scope.study_deck_id,
                        instant_decks=scope.instant_decks,
                        timing_patterns=[events for _, events in history.patterns],
                        timing_pattern_success_shares=[
                            history.success_shares_by_day[day]
                            for day, _ in history.patterns
                        ],
                        intervening_reviews=intervening,
                        latest_answers_today=history.latest_answers_today,
                        days=days,
                        paths=paths,
                        seed=int(seed) & 0xFFFFFFFF,
                        today=today,
                        new_cards_ignore_review_limit=new_cards_ignore_review_limit,
                        fsrs_enabled=bool(
                            _rwkv_forecast_col_config(col, "fsrs", False)
                        ),
                        fsrs_learning_queues_disabled=bool(
                            _rwkv_forecast_col_config(
                                col, "fsrsLearningQueuesDisabled", False
                            )
                        ),
                        fsrs_short_term_with_steps_enabled=short_term,
                        learn_ahead_secs=max(0, learn_ahead),
                        day_start_secs=day_start,
                        now_millis=max(
                            0, min(86_399_999, now_millis - day_start * 1000)
                        ),
                        same_day_allowed=short_term,
                        min_intervening_reviews=min_intervening,
                        min_elapsed_secs=int(
                            scope.study_config.rwkv_review_min_elapsed_secs
                        ),
                        refresh_interval=refresh_interval,
                        candidate_refresh_enabled=candidate_refresh,
                        candidate_refresh_limit=settings._rwkv_review_batch_size(
                            root_config
                        ),
                        precompute_next_card=precompute,
                        review_order=order,
                        review_model=history.review_model,
                        review_limit=limit_override,
                        include_memorized=include_memorized,
                        progress=report_progress,
                        **(
                            {
                                "review_time_model": (
                                    review_time_model.reference_seconds,
                                    review_time_model.grades,
                                )
                            }
                            if review_time_model
                            else {}
                        ),
                        **(
                            {
                                "stratified_answers": True,
                                "stratified_scale": calibration.scale
                                if calibration
                                else 1.0,
                                "stratified_bias_sd": calibration.bias_sd
                                if calibration
                                else 0.0,
                                "stratified_review_variance": (
                                    calibration.review_variance if calibration else 0.0
                                ),
                            }
                            if paths in _RWKV_FORECAST_STRATIFIED_PATHS
                            else {}
                        ),
                        **({"day_progress": report_day} if partial_progress else {}),
                    )
                else:
                    deck_limits = None
                    if (
                        (study_deck_id is not None or review_limit is not None)
                        and scope
                        and col is not None
                    ):
                        deck_limits = (scope.decks, scope.deck_configs, col.sched.today)
                    output = forecast(
                        cards=cards,
                        groups=groups,
                        deck_limits=deck_limits,
                        days=days,
                        paths=paths,
                        seed=int(seed) & 0xFFFFFFFF,
                        default_review_limit=9999,
                        default_new_limit=0,
                        new_cards_ignore_review_limit=new_cards_ignore_review_limit,
                        max_interval=max_interval,
                        review_order=0,
                        suspend_after_lapses=None,
                        state_update_interval=state_update_interval,
                        single_step_answers=bool(fast),
                        review_model=review_model,
                        review_limit=limit_override,
                        include_memorized=include_memorized,
                        progress=report_progress,
                    )
                operation.require_current()
            except _ReviewerBackendWarmupInvalidated as exc:
                raise InterruptedError(
                    "RWKV workload forecast invalidated by state change"
                ) from exc
    result = _rwkv_forecast_result(output, cards, days=days, seed=seed)
    if instant_used:
        result["review_time_model"] = (
            "r_and_grade" if review_time_model else "historical"
        )
        if review_time_model:
            result["review_time_samples"] = review_time_model.samples
    if instant_used and paths in _RWKV_FORECAST_STRATIFIED_PATHS:
        result["scenario_kind"] = "stratified"
        if calibration:
            result["scenario_history_days"] = calibration.days
            result["scenario_bias_sd"] = calibration.bias_sd
        else:
            result["scenario_calibration"] = "insufficient_history"
    result["elapsed_ms"] = (time.monotonic() - start) * 1000
    result["state_update_interval"] = (
        1 if instant_used else max(1, int(state_update_interval))
    )
    result["fast"] = bool(fast) and not instant_used
    result["model"] = "instant" if instant_used else "curve"
    logger.debug(
        "RWKV workload forecast finished: search=%r cards=%s days=%s paths=%s "
        "elapsed_ms=%.1f",
        search,
        len(cards),
        days,
        paths,
        result["elapsed_ms"],
    )
    return result


def _no_rwkv_cache_restore(_snapshot: object) -> None:
    return None


def _rwkv_forecast_cards_and_groups(
    col: object | None,
    review_inputs: Sequence[RwkvReviewInput],
) -> tuple[list[RwkvForecastCardInput], list[tuple[int, int, int, int, int]], bool]:
    """Per card: scheduler, desired retention, due day and deck limit group."""

    decks = getattr(col, "decks", None)
    today = getattr(getattr(col, "sched", None), "today", None)
    fsrs_enabled = bool(_rwkv_forecast_col_config(col, "fsrs", False))
    ignore_review_limit = bool(
        _rwkv_forecast_col_config(col, "newCardsIgnoreReviewLimit", False)
    )
    config_by_deck: dict[int, dict[str, object]] = {}
    groups: dict[int, tuple[int, int, int, int, int]] = {}

    def deck_config(deck_id: int) -> dict[str, object]:
        if deck_id not in config_by_deck:
            config: object = {}
            getter = getattr(decks, "config_dict_for_deck_id", None)
            if callable(getter):
                try:
                    config = getter(deck_id)
                except Exception:
                    logger.debug("forecast: no deck config for deck %s", deck_id)
            config_by_deck[deck_id] = config if isinstance(config, dict) else {}
            groups[deck_id] = _rwkv_forecast_group(
                decks, deck_id, config_by_deck[deck_id], today
            )
        return config_by_deck[deck_id]

    cards = []
    for review_input in review_inputs:
        deck_id = int(review_input.identity.deck_id or 0)
        config = deck_config(deck_id)
        if settings._rwkv_review_config_active(config):
            scheduler = RWKV_FORECAST_SCHEDULER_RWKV
        elif fsrs_enabled:
            scheduler = RWKV_FORECAST_SCHEDULER_FSRS
        else:
            scheduler = RWKV_FORECAST_SCHEDULER_SM2
        retention: object = review_input.target_retentions[2]
        if not _rwkv_forecast_retention_valid(retention):
            retention = config.get("desiredRetention")
        if not _rwkv_forecast_retention_valid(retention):
            retention = 0.9
        cards.append(
            RwkvForecastCardInput(
                review_input=review_input,
                due_day=_rwkv_forecast_due_day(review_input),
                group=deck_id,
                desired_retention=float(cast(float, retention)),
                scheduler=scheduler,
            )
        )
    return cards, list(groups.values()), ignore_review_limit


def rwkv_workload_forecast_available(mw: object | None = None) -> bool:
    """Capability check for add-ons: True when this build and the current
    RWKV backend can run `forecast_rwkv_workload`."""

    del mw
    if (
        not models.configure_reviewer_backend_from_environment()
        or runtime_state._reviewer_backend is None
    ):
        return False
    supports_resident = getattr(
        runtime_state._reviewer_backend, "supports_resident_workload_simulation", None
    )
    runtime = getattr(runtime_state._reviewer_backend, "_runtime", None)
    process = getattr(runtime, "_process", None)
    return (
        callable(supports_resident)
        and bool(supports_resident())
        and callable(
            getattr(runtime_state._reviewer_backend, "forecast_workload", None)
        )
        and callable(getattr(process, "forecast_workload_from_warm_up", None))
    )


def start_rwkv_workload_forecast(
    mw: object | None = None,
    *,
    on_done: Callable[[], None] | None = None,
    **kwargs: Any,
) -> dict[str, object]:
    """Start `forecast_rwkv_workload(**kwargs)` on a background thread and
    return its first progress dict; poll `rwkv_workload_forecast_progress`.
    Starting a new forecast cancels the running one. `on_done` is called on
    the background thread once the final progress can be read."""

    if mw is None:
        import aqt

        mw = aqt.mw
    with runtime_state._rwkv_workload_forecast_jobs_lock:
        for previous in runtime_state._rwkv_workload_forecast_jobs.values():
            previous.cancel.set()
        runtime_state._rwkv_workload_forecast_jobs.clear()
        job = _RwkvWorkloadForecastJob(
            job_id=runtime_state._rwkv_workload_forecast_next_job_id,
            cancel=threading.Event(),
        )
        runtime_state._rwkv_workload_forecast_next_job_id += 1
        runtime_state._rwkv_workload_forecast_jobs[job.job_id] = job

    def report(current: int, total: int) -> None:
        with runtime_state._rwkv_workload_forecast_jobs_lock:
            if job.unit == "paths":
                job.current, job.total = current, total

    def report_day(
        metadata: dict[str, object],
        path: int,
        day: int,
        values: Sequence[float | None],
    ) -> None:
        with runtime_state._rwkv_workload_forecast_jobs_lock:
            if job.partial is None:
                job.partial = _RwkvForecastPartial(metadata=metadata)
            rows = job.partial.rows.setdefault(day, {})
            if path not in rows:
                job.partial.completed += 1
            rows[path] = tuple(values)
            job.current = job.partial.completed
            job.total = cast(int, metadata["paths"]) * cast(int, metadata["days"])
            job.unit = "days"

    def run() -> None:
        try:
            result = forecast_rwkv_workload(
                mw=mw,
                progress=report,
                partial_progress=report_day,
                cancel_event=job.cancel,
                **kwargs,
            )
            with runtime_state._rwkv_workload_forecast_jobs_lock:
                job.result = result
        except Exception as exc:
            with runtime_state._rwkv_workload_forecast_jobs_lock:
                job.error = (
                    "cancelled"
                    if job.cancel.is_set()
                    else str(exc) or type(exc).__name__
                )
        finally:
            with runtime_state._rwkv_workload_forecast_jobs_lock:
                job.partial = None
                job.done = True
            if on_done is not None:
                on_done()

    threading.Thread(target=run, name="rwkv-workload-forecast", daemon=True).start()
    return rwkv_workload_forecast_progress(job.job_id)


def rwkv_workload_forecast_progress(job_id: int) -> dict[str, object]:
    """JSON-able job state; `result` is set once `phase` is "complete"."""

    with runtime_state._rwkv_workload_forecast_jobs_lock:
        job = runtime_state._rwkv_workload_forecast_jobs.get(int(job_id))
        if job is None:
            return {"job_id": job_id, "phase": "missing", "done": True, "error": None}
        phase = (
            "running"
            if not job.done
            else "failed"
            if job.error is not None
            else "complete"
        )
        partial = (
            _RwkvForecastPartial(
                metadata=dict(job.partial.metadata),
                rows={day: dict(rows) for day, rows in job.partial.rows.items()},
                completed=job.partial.completed,
            )
            if phase == "running" and job.partial is not None
            else None
        )
        current, total, unit, done, error, result = (
            job.current,
            job.total,
            job.unit,
            job.done,
            job.error,
            job.result,
        )
    return {
        "job_id": job.job_id,
        "phase": phase,
        "current": current,
        "total": total,
        "unit": unit,
        "done": done,
        "error": error,
        "result": result if phase == "complete" else None,
        "partial_result": _rwkv_partial_forecast_result(partial) if partial else None,
    }


def cancel_rwkv_workload_forecast(job_id: int) -> None:
    with runtime_state._rwkv_workload_forecast_jobs_lock:
        job = runtime_state._rwkv_workload_forecast_jobs.get(int(job_id))
    if job is not None:
        job.cancel.set()
