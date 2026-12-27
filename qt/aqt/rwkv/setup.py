# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""RWKV recommendations and edits, using the Deck Options and Preferences APIs."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from anki.collection import Collection, OpChanges
from anki.config_pb2 import Preferences
from anki.deck_config_pb2 import (
    DeckConfig,
    DeckConfigsForUpdate,
    UpdateDeckConfigsRequest,
)
from anki.decks import DeckId
from aqt.utils import tr

ASCENDING = DeckConfig.Config.REVIEW_CARD_ORDER_RETRIEVABILITY_ASCENDING
FSRS_NAMES = {
    DeckConfig.Config.FSRS_VERSION_SEVEN: "FSRS-7",
    DeckConfig.Config.FSRS_VERSION_SIX: "FSRS-6",
    DeckConfig.Config.FSRS_VERSION_FIVE: "FSRS-5",
    DeckConfig.Config.FSRS_VERSION_FOUR: "FSRS-4.5",
}


def suggested_limits(col: Collection, rollover: int) -> dict[str, int]:
    """Nearest-rank P90 of graded answers on active days, by current home preset."""
    end = datetime.fromtimestamp(col.sched.day_cutoff) - timedelta(days=1)
    start = end - timedelta(days=60)
    preset_ids = {d["id"]: d["conf"] for d in col.decks.all() if "conf" in d}
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for deck, day, count in col.db.all(
        """
        select case when c.odid != 0 then c.odid else c.did end as home,
               date(r.id / 1000, 'unixepoch', 'localtime', ?) as study_day,
               count(*)
        from revlog r join cards c on c.id = r.cid
        where r.id >= ? and r.id < ? and r.ease between 1 and 4
        group by home, study_day
        """,
        f"-{rollover} hours",
        int(start.timestamp() * 1000),
        int(end.timestamp() * 1000),
    ):
        if deck in preset_ids:
            counts[str(preset_ids[deck])][day] += count
    return {
        preset: min(9999, sorted(days.values())[-1 - len(days) // 10])
        for preset, days in counts.items()
    }


def snapshot(options: DeckConfigsForUpdate, prefs: Preferences) -> dict[str, Any]:
    presets = []
    for entry in options.all_config:
        preset = entry.config
        config = preset.config
        presets.append(
            dict(
                id=str(preset.id),
                name=preset.name,
                decks=entry.use_count,
                instant=config.rwkv_review_instant_order_enabled,
                scheduler="RWKV-Curve"
                if config.rwkv_review_enabled
                else (
                    FSRS_NAMES.get(config.fsrs_version, "FSRS")
                    if options.fsrs
                    else "SM-2"
                ),
                order=config.review_order,
                learning=list(config.learn_steps),
                relearning=list(config.relearn_steps),
                reviews=config.rwkv_review_min_intervening_reviews,
                seconds=config.rwkv_review_min_elapsed_secs,
                precompute=config.rwkv_review_precompute_next_card,
                maximum=config.reviews_per_day,
                minimum=config.rwkv_review_minimum_reviews_per_day,
                retention=round(config.desired_retention * 100, 4),
                ignoreRepeats=config.same_day_reviews_ignore_review_limit,
                refresh=config.rwkv_review_refresh_interval,
                approximate=config.rwkv_review_candidate_refresh_enabled,
            )
        )
    return dict(
        presets=presets,
        machineLearning=options.fsrs,
        skip=options.fsrs_learning_queues_disabled,
        sameDay=options.fsrs_short_term_with_steps_enabled,
        ignoreNew=options.new_cards_ignore_review_limit,
        ahead=prefs.scheduling.learn_ahead_secs,
        intervals=prefs.reviewing.show_intervals_on_buttons,
        remaining=prefs.reviewing.show_remaining_due_counts,
    )


def read_setup(col: Collection) -> dict[str, Any]:
    prefs = col.get_preferences()
    return dict(
        settings=snapshot(col.decks.get_deck_configs_for_update(DeckId(1)), prefs),
        suggestions=suggested_limits(col, prefs.scheduling.rollover),
    )


def _number(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid RWKV setup value")
    return value


def _change_preset(config: DeckConfig.Config, action: str, values: list[Any]) -> None:
    if action in ("recommended", "instant"):
        config.rwkv_review_instant_order_enabled = True
    if action in ("recommended", "ascending"):
        config.review_order = ASCENDING
    if action in ("recommended", "learning"):
        config.ClearField("learn_steps")
    if action in ("recommended", "relearning"):
        config.ClearField("relearn_steps")
    if action in ("recommended", "precompute"):
        config.rwkv_review_precompute_next_card = True
    if action == "recommended" and not (
        config.rwkv_review_min_intervening_reviews
        or config.rwkv_review_min_elapsed_secs
    ):
        config.rwkv_review_min_elapsed_secs = 60
    if action == "spacing":
        reviews, seconds = values
        config.rwkv_review_min_intervening_reviews = _number(reviews, 0, 10000)
        config.rwkv_review_min_elapsed_secs = _number(seconds, 0, 86400)
    elif action == "limits":
        maximum, minimum = values
        config.reviews_per_day = _number(maximum, 0, 9999)
        config.rwkv_review_minimum_reviews_per_day = _number(minimum, 0, maximum)
    elif action == "retention":
        (percent,) = values
        config.desired_retention = _number(percent, 10, 99) / 100
    elif action == "refresh":
        (interval,) = values
        config.rwkv_review_refresh_interval = _number(interval, 1, 10000)
    elif action == "ignoreRepeats":
        config.same_day_reviews_ignore_review_limit = (
            not config.same_day_reviews_ignore_review_limit
        )
    elif action == "approximate":
        config.rwkv_review_candidate_refresh_enabled = (
            not config.rwkv_review_candidate_refresh_enabled
        )


def apply_setup(col: Collection, expected: dict[str, Any], payload: str) -> OpChanges:
    # Reload in the serialized operation, so a sync or Deck Options save cannot
    # silently change the scope or overwrite unrelated options while confirming.
    options = col.decks.get_deck_configs_for_update(DeckId(1))
    prefs = col.get_preferences()
    if snapshot(options, prefs) != expected["settings"]:
        raise ValueError(tr.statistics_rwkv_setup_changed())
    scope, action, values = json.loads(payload)
    if (
        not isinstance(scope, str)
        or not isinstance(action, str)
        or not isinstance(values, list)
    ):
        raise ValueError("Invalid RWKV setup request")
    if action == "ahead":
        prefs.scheduling.learn_ahead_secs = 0
        return col.set_preferences(prefs)
    if action in ("remaining", "intervals"):
        if action == "remaining":
            prefs.reviewing.show_remaining_due_counts = (
                not prefs.reviewing.show_remaining_due_counts
            )
        else:
            prefs.reviewing.show_intervals_on_buttons = False
        return col.set_preferences(prefs)

    presets = {str(entry.config.id): entry.config for entry in options.all_config}
    selected = list(presets.values()) if scope == "all" else [presets[scope]]
    if action in (
        "spacing",
        "limits",
        "retention",
        "refresh",
        "ignoreRepeats",
        "approximate",
    ):
        if len(selected) != 1:
            raise ValueError("Choose one preset for personal settings")
    elif action not in (
        "recommended",
        "instant",
        "ascending",
        "learning",
        "relearning",
        "precompute",
        "machineLearning",
        "skip",
        "sameDay",
        "ignoreNew",
    ):
        raise ValueError("Invalid RWKV setting")
    if action in ("recommended", "instant", "machineLearning"):
        options.fsrs = True
    if action in ("recommended", "skip"):
        options.fsrs_learning_queues_disabled = True
    if action in ("recommended", "sameDay"):
        options.fsrs_short_term_with_steps_enabled = True
    if action == "ignoreNew":
        options.new_cards_ignore_review_limit = (
            not options.new_cards_ignore_review_limit
        )
    for preset in selected:
        _change_preset(preset.config, action, values)

    # The final config determines the target deck's assignment. Preserve it,
    # its overrides and every unrelated collection option.
    current = presets[str(options.current_deck.config_id)]
    # The backend treats every supplied day limit as active today, even
    # when Deck Options returned it only to remember a previous value.
    limits = options.current_deck.limits
    if not limits.review_today_active:
        limits.ClearField("review_today")
    if not limits.new_today_active:
        limits.ClearField("new_today")
    request = UpdateDeckConfigsRequest(
        target_deck_id=1,
        configs=[p for p in selected if p.id != current.id] + [current],
        limits=limits,
        fsrs=options.fsrs,
        card_state_customizer=options.card_state_customizer,
        new_cards_ignore_review_limit=options.new_cards_ignore_review_limit,
        apply_all_parent_limits=options.apply_all_parent_limits,
        load_balancer_enabled=options.load_balancer_enabled,
        fsrs_health_check=options.fsrs_health_check,
        fsrs_short_term_with_steps_enabled=options.fsrs_short_term_with_steps_enabled,
        fsrs_learning_queues_disabled=options.fsrs_learning_queues_disabled,
        review_fuzz_enabled=options.review_fuzz_enabled,
        review_fuzz_base=options.review_fuzz_base,
        review_fuzz_factor_short=options.review_fuzz_factor_short,
        review_fuzz_factor_mid=options.review_fuzz_factor_mid,
        review_fuzz_factor_long=options.review_fuzz_factor_long,
    )
    return col.decks.update_deck_configs(request)
