# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""RWKV recommendations and edits, using the Deck Options and Preferences APIs."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from anki.collection import Collection, OpChanges
from anki.config_pb2 import Preferences
from anki.deck_config_pb2 import (
    DeckConfig,
    DeckConfigsForUpdate,
    UpdateDeckConfigsRequest,
)
from anki.decks import DeckId
from aqt.rwkv.cache_files import _atomic_write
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


def _undo_path(col: Collection) -> Path:
    return Path(col.path).with_suffix(".rwkv-setup-undo.json")


# Only these fields can be saved or restored. Use the original protobuf values
# (in particular, not the rounded retention displayed in the dashboard).
_PRESET_FIELDS = (
    "rwkv_review_instant_order_enabled",
    "review_order",
    "learn_steps",
    "relearn_steps",
    "rwkv_review_min_intervening_reviews",
    "rwkv_review_min_elapsed_secs",
    "rwkv_review_precompute_next_card",
    "reviews_per_day",
    "rwkv_review_minimum_reviews_per_day",
    "desired_retention",
    "same_day_reviews_ignore_review_limit",
    "rwkv_review_refresh_interval",
    "rwkv_review_candidate_refresh_enabled",
)
_PREFERENCE_ACTIONS = ("ahead", "remaining", "intervals")


def _targets(
    options: DeckConfigsForUpdate, prefs: Preferences
) -> dict[str, tuple[Any, tuple[str, ...]]]:
    return {
        "scheduling": (prefs.scheduling, ("learn_ahead_secs",)),
        "reviewing": (
            prefs.reviewing,
            ("show_remaining_due_counts", "show_intervals_on_buttons"),
        ),
        "collection": (
            options,
            (
                "fsrs",
                "fsrs_learning_queues_disabled",
                "fsrs_short_term_with_steps_enabled",
                "new_cards_ignore_review_limit",
            ),
        ),
        **{
            str(entry.config.id): (entry.config.config, _PRESET_FIELDS)
            for entry in options.all_config
        },
    }


def _values(
    options: DeckConfigsForUpdate, prefs: Preferences
) -> dict[str, dict[str, Any]]:
    return {
        key: {
            name: list(getattr(obj, name))
            if name in ("learn_steps", "relearn_steps")
            else getattr(obj, name)
            for name in fields
        }
        for key, (obj, fields) in _targets(options, prefs).items()
    }


def _read_undo(
    col: Collection, current: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    try:
        record = json.loads(_undo_path(col).read_bytes())
        info = record["info"]
        if not all(isinstance(info[k], str) for k in ("id", "scope", "action")):
            return None
        # Reject stale or incomplete groups, e.g. if Deck Options has since
        # changed the maximum but the last edit only touched the minimum.
        if not record["after"] or record["before"].keys() != record["after"].keys():
            return None
        for key, saved in record["after"].items():
            old = record["before"][key]
            if current[key] != saved or old.keys() != saved.keys():
                return None
            if any(
                type(old[name]) is not type(value)
                for name, value in current[key].items()
            ):
                return None
        return record
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def read_setup(col: Collection) -> dict[str, Any]:
    prefs = col.get_preferences()
    options = col.decks.get_deck_configs_for_update(DeckId(1))
    undo = _read_undo(col, _values(options, prefs))
    return dict(
        settings=snapshot(options, prefs),
        suggestions=suggested_limits(col, prefs.scheduling.rollover),
        undo=undo["info"] if undo else None,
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
    elif action in ("ignoreRepeats", "approximate"):
        (enabled,) = values
        if not isinstance(enabled, bool):
            raise ValueError("Expected On or Off")
        if action == "ignoreRepeats":
            config.same_day_reviews_ignore_review_limit = enabled
        else:
            config.rwkv_review_candidate_refresh_enabled = enabled


def _change_settings(
    options: DeckConfigsForUpdate,
    prefs: Preferences,
    scope: str,
    action: str,
    values: list[Any],
    suggestions: dict[str, int],
) -> None:
    if action == "ahead":
        prefs.scheduling.learn_ahead_secs = 0
    elif action == "remaining":
        prefs.reviewing.show_remaining_due_counts = (
            not prefs.reviewing.show_remaining_due_counts
        )
    elif action == "intervals":
        prefs.reviewing.show_intervals_on_buttons = False
    elif action == "ignoreNew":
        options.new_cards_ignore_review_limit = (
            not options.new_cards_ignore_review_limit
        )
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
        "spacing",
        "limits",
        "suggestions",
        "retention",
        "refresh",
        "ignoreRepeats",
        "approximate",
    ):
        raise ValueError("Invalid RWKV setting")
    if action in ("recommended", "instant", "machineLearning"):
        options.fsrs = True
    if action in ("recommended", "skip"):
        options.fsrs_learning_queues_disabled = True
    if action in ("recommended", "sameDay"):
        options.fsrs_short_term_with_steps_enabled = True
    for entry in options.all_config:
        key = str(entry.config.id)
        if scope not in ("all", key):
            continue
        if action == "suggestions":
            if maximum := suggestions.get(key):
                _change_preset(
                    entry.config.config, "limits", [maximum, (maximum + 1) // 2]
                )
        else:
            _change_preset(entry.config.config, action, values)


def apply_setup(col: Collection, expected: dict[str, Any], payload: str) -> OpChanges:
    # Reload inside the serialized operation to protect against sync and edits
    # made in Deck Options while the guide was open.
    options = col.decks.get_deck_configs_for_update(DeckId(1))
    prefs = col.get_preferences()
    if snapshot(options, prefs) != expected["settings"]:
        raise ValueError(tr.statistics_rwkv_setup_changed())
    scope, action, values = json.loads(payload)
    presets = {str(entry.config.id): entry.config for entry in options.all_config}
    if (
        not isinstance(scope, str)
        or (scope != "all" and scope not in presets)
        or not isinstance(action, str)
        or not isinstance(values, list)
    ):
        raise ValueError("Invalid RWKV setup request")

    before = _values(options, prefs)
    path = _undo_path(col)
    if action == "undo":
        undo = _read_undo(col, before)
        if (
            not undo
            or undo["info"] != expected["undo"]
            or values != [undo["info"]["id"]]
        ):
            raise ValueError(tr.statistics_rwkv_setup_changed())
        targets = _targets(options, prefs)
        for key, fields in undo["before"].items():
            obj, _ = targets[key]
            for name, value in fields.items():
                if value == before[key][name]:
                    continue
                if isinstance(value, list):
                    getattr(obj, name)[:] = value
                else:
                    setattr(obj, name, value)
        changes = _save(
            col, options, prefs, undo["info"]["action"], set(undo["before"])
        )
        path.unlink(missing_ok=True)
        return changes

    _change_settings(options, prefs, scope, action, values, expected["suggestions"])
    after = _values(options, prefs)
    changed = {key for key in before if before[key] != after[key]}
    if not changed:
        return OpChanges()
    record = dict(
        info=dict(id=uuid4().hex, scope=scope, action=action),
        before={key: before[key] for key in changed},
        after={key: after[key] for key in changed},
    )
    previous = path.read_bytes() if path.exists() else None
    _atomic_write(path, json.dumps(record, allow_nan=False).encode())
    try:
        return _save(col, options, prefs, action, changed)
    except Exception:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, previous)
        raise


def _save(
    col: Collection,
    options: DeckConfigsForUpdate,
    prefs: Preferences,
    action: str,
    changed: set[str],
) -> OpChanges:
    if action in _PREFERENCE_ACTIONS:
        return col.set_preferences(prefs)
    presets = {str(entry.config.id): entry.config for entry in options.all_config}
    selected = [preset for key, preset in presets.items() if key in changed]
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
