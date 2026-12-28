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
from anki.decks import DeckDict, DeckId
from aqt.rwkv.cache_files import _atomic_write
from aqt.utils import tr

ASCENDING = DeckConfig.Config.REVIEW_CARD_ORDER_RETRIEVABILITY_ASCENDING
FSRS_NAMES = {
    DeckConfig.Config.FSRS_VERSION_SEVEN: "FSRS-7",
    DeckConfig.Config.FSRS_VERSION_SIX: "FSRS-6",
    DeckConfig.Config.FSRS_VERSION_FIVE: "FSRS-5",
    DeckConfig.Config.FSRS_VERSION_FOUR: "FSRS-4.5",
}


def suggested_limits(
    col: Collection, rollover: int, decks: list[DeckDict] | None = None
) -> dict[str, int]:
    """Nearest-rank P90 of graded answers on active days, by current home preset."""
    end = datetime.fromtimestamp(col.sched.day_cutoff) - timedelta(days=1)
    start = end - timedelta(days=60)
    if decks is None:
        decks = col.decks.all()
    preset_ids = {d["id"]: d["conf"] for d in decks if "conf" in d}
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
                fsrsScheduler=FSRS_NAMES.get(config.fsrs_version, "FSRS"),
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


_Rows = dict[str, tuple[str, ...]]
_Values = dict[str, dict[str, Any]]
_Targets = dict[str, tuple[Any, _Rows]]

# Only these fields can be saved or restored. Use the original protobuf values
# (in particular, not the rounded retention displayed in the dashboard).
_PRESET_ROWS: _Rows = {
    "instant": ("rwkv_review_instant_order_enabled",),
    "ascending": ("review_order",),
    "learning": ("learn_steps",),
    "relearning": ("relearn_steps",),
    "spacing": ("rwkv_review_min_intervening_reviews", "rwkv_review_min_elapsed_secs"),
    "precompute": ("rwkv_review_precompute_next_card",),
    "limits": ("reviews_per_day", "rwkv_review_minimum_reviews_per_day"),
    "retention": ("desired_retention",),
    "ignoreRepeats": ("same_day_reviews_ignore_review_limit",),
    "refresh": ("rwkv_review_refresh_interval",),
    "approximate": ("rwkv_review_candidate_refresh_enabled",),
}
_COLLECTION_ROWS: _Rows = {
    "machineLearning": ("fsrs",),
    "skip": ("fsrs_learning_queues_disabled",),
    "sameDay": ("fsrs_short_term_with_steps_enabled",),
    "ignoreNew": ("new_cards_ignore_review_limit",),
}
_SCHEDULING_ROWS: _Rows = {"ahead": ("learn_ahead_secs",)}
_REVIEWING_ROWS: _Rows = {
    "remaining": ("show_remaining_due_counts",),
    "intervals": ("show_intervals_on_buttons",),
}


def _targets(options: DeckConfigsForUpdate, prefs: Preferences) -> _Targets:
    return {
        "scheduling": (prefs.scheduling, _SCHEDULING_ROWS),
        "reviewing": (prefs.reviewing, _REVIEWING_ROWS),
        "collection": (options, _COLLECTION_ROWS),
        **{
            str(entry.config.id): (entry.config.config, _PRESET_ROWS)
            for entry in options.all_config
        },
    }


def _values(targets: _Targets) -> _Values:
    return {
        key: {
            name: list(getattr(obj, name))
            if name in ("learn_steps", "relearn_steps")
            else getattr(obj, name)
            for fields in rows.values()
            for name in fields
        }
        for key, (obj, rows) in targets.items()
    }


def _read_history(col: Collection) -> dict[str, Any]:
    try:
        record = json.loads(_undo_path(col).read_bytes())
        if not isinstance(record, dict):
            return {}
        if not all(isinstance(record.get(k), dict) for k in ("before", "after")):
            return {}
        # The previous format stored only the last action. Its before values
        # are also the earliest settings we can restore for those rows.
        record.setdefault("original", record["before"])
        if not isinstance(record["original"], dict) or not _revision(record):
            return {}
        return record
    except (OSError, ValueError):
        return {}


def _revision(history: dict[str, Any]) -> str | None:
    info = history.get("info")
    revision = history.get("revision") or (
        info.get("id") if isinstance(info, dict) else None
    )
    return revision if isinstance(revision, str) else None


def _last_change(record: dict[str, Any], current: _Values) -> dict[str, Any] | None:
    info = record.get("info")
    if not isinstance(info, dict) or not record.get("before"):
        return None
    if not all(isinstance(info.get(k), str) for k in ("id", "scope", "action")):
        return None
    for key, old in record["before"].items():
        if key not in current or current[key] != record["after"].get(key):
            return None
        if not isinstance(old, dict) or old.keys() != current[key].keys():
            return None
        if any(
            type(old[name]) is not type(value) for name, value in current[key].items()
        ):
            return None
    return info


def _row_changes(
    record: dict[str, Any],
    current: _Values,
    targets: _Targets,
) -> tuple[dict[str, _Values], dict[str, _Values]]:
    changes: dict[str, _Values] = {}
    excluded: dict[str, _Values] = {}
    blocked = record.get("excluded", {})
    for key, old in record.get("original", {}).items():
        saved = record["after"].get(key)
        if (
            key not in targets
            or not isinstance(old, dict)
            or not isinstance(saved, dict)
        ):
            continue
        _, rows = targets[key]
        for row, fields in rows.items():
            # Invalidate just the conflicting row. Check coupled fields together
            # so restoring a minimum cannot conflict with a new maximum.
            if any(
                name not in old
                or type(old[name]) is not type(current[key][name])
                or name not in saved
                for name in fields
            ):
                continue
            if all(old[name] == current[key][name] for name in fields):
                continue
            keys = blocked.get(row) if isinstance(blocked, dict) else None
            if isinstance(keys, list) and key in keys:
                group = excluded
            elif any(saved[name] != current[key][name] for name in fields):
                if all(saved[name] == old[name] for name in fields):
                    continue
                group = excluded
            else:
                group = changes
            group.setdefault(row, {})[key] = {name: old[name] for name in fields}
    return changes, excluded


def _row_scopes(rows: dict[str, _Values]) -> dict[str, list[str]]:
    return {
        row: list(changes) if row in _PRESET_ROWS else ["all"]
        for row, changes in rows.items()
    }


def _restore(targets: _Targets, values: _Values) -> None:
    for key, fields in values.items():
        obj, _ = targets[key]
        for name, value in fields.items():
            if isinstance(value, list):
                getattr(obj, name)[:] = value
            else:
                setattr(obj, name, value)


def _limit_overrides(
    decks: list[DeckDict], today: int
) -> dict[str, list[dict[str, Any]]]:
    overrides: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for deck in decks:
        if "conf" not in deck:
            continue
        daily = deck.get("reviewLimitToday") or {}
        active = daily.get("today") == today
        if active or deck.get("reviewLimit") is not None:
            overrides[str(deck["conf"])].append(
                dict(
                    name=deck["name"],
                    maximum=daily["limit"] if active else deck["reviewLimit"],
                    today=active,
                )
            )
    return overrides


def read_setup(col: Collection) -> dict[str, Any]:
    prefs = col.get_preferences()
    options = col.decks.get_deck_configs_for_update(DeckId(1))
    history = _read_history(col)
    targets = _targets(options, prefs)
    current = _values(targets)
    rows, excluded = _row_changes(history, current, targets)
    decks = col.decks.all()
    settings = snapshot(options, prefs)
    # Render the original values through the same formatter as current values.
    # These messages are detached from the collection.
    for changes in rows.values():
        _restore(targets, changes)
    return dict(
        settings=settings,
        excluded=_row_scopes(excluded),
        original=snapshot(options, prefs),
        overrides=_limit_overrides(decks, col.sched.today),
        suggestions=suggested_limits(col, prefs.scheduling.rollover, decks),
        undo=_last_change(history, current),
        revision=_revision(history),
        reverts=_row_scopes(rows),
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
    selected_ids: set[str],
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
    elif (
        action not in _PRESET_ROWS
        and action not in _COLLECTION_ROWS
        and action not in ("recommended", "suggestions")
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
        if key not in selected_ids:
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
        or (scope not in ("all", "used") and scope not in presets)
        or not isinstance(action, str)
        or not isinstance(values, list)
    ):
        raise ValueError("Invalid RWKV setup request")

    # Resolve the scope from the same use counts as the UI, after checking
    # for changed deck assignments. Shared settings remain collection-wide.
    selected_ids = {
        str(entry.config.id)
        for entry in options.all_config
        if scope == "all"
        or (scope == "used" and entry.use_count)
        or scope == str(entry.config.id)
    }
    if not selected_ids:
        raise ValueError(tr.statistics_rwkv_setup_changed())

    targets = _targets(options, prefs)
    before = _values(targets)
    history = _read_history(col)
    rows, excluded = _row_changes(history, before, targets)
    path = _undo_path(col)
    kind = action
    if action == "undo":
        info = _last_change(history, before)
        if not info or info != expected["undo"] or values != [info["id"]]:
            raise ValueError(tr.statistics_rwkv_setup_changed())
        _restore(targets, history["before"])
    elif action in ("revert", "restore"):
        selection, revision = values
        if (
            not revision
            or revision != _revision(history)
            or revision != expected["revision"]
        ):
            raise ValueError(tr.statistics_rwkv_setup_changed())
        if action == "revert":
            if not isinstance(selection, str) or selection not in rows:
                raise ValueError(tr.statistics_rwkv_setup_changed())
            action = selection
            selected_rows = [selection]
        else:
            if not isinstance(selection, bool):
                raise ValueError("Invalid shared settings selection")
            selected_rows = [name for name in rows if selection or name in _PRESET_ROWS]
        for row in selected_rows:
            selected = {
                key: fields
                for key, fields in rows[row].items()
                if row not in _PRESET_ROWS or key in selected_ids
            }
            _restore(targets, selected)
        if (
            "machineLearning" in selected_rows
            and not options.fsrs
            and any(
                preset.config.rwkv_review_instant_order_enabled
                or preset.config.rwkv_review_enabled
                for preset in presets.values()
            )
        ):
            if kind == "revert":
                raise ValueError(tr.statistics_rwkv_setup_dependency())
            # A different preset still needs machine learning.
            options.fsrs = True
    else:
        _change_settings(
            options, prefs, selected_ids, action, values, expected["suggestions"]
        )
    after = _values(targets)
    changed = {key for key in before if before[key] != after[key]}
    if not changed:
        if kind in ("restore", "revert"):
            raise ValueError(tr.statistics_rwkv_setup_changed())
        return OpChanges()

    # Start new rows at their current value, retaining the original value of
    # every still-valid row even across repeated edits and global Undo.
    original = {key: before[key].copy() for key in changed}
    for changes in rows.values():
        for key, fields in changes.items():
            original.setdefault(key, {}).update(fields)
    # Keep explaining external changes until the user edits that row in
    # Setup again. Only then does the external value become its new baseline.
    blocked: dict[str, list[str]] = {}
    for row, changes in excluded.items():
        for key, fields in changes.items():
            if all(before[key][name] == after[key][name] for name in fields):
                original.setdefault(key, {}).update(fields)
                blocked.setdefault(row, []).append(key)
    revision = uuid4().hex
    record = dict(
        revision=revision,
        info=None
        if action == "undo"
        else dict(
            id=revision,
            scope=scope,
            action=action,
            kind=kind,
            shared=bool(changed - presets.keys()),
            affected={
                key: [
                    row
                    for row, fields in _PRESET_ROWS.items()
                    if any(before[key][field] != after[key][field] for field in fields)
                ]
                for key in changed
                if key in presets
            },
        ),
        before={} if action == "undo" else {key: before[key] for key in changed},
        original=original,
        excluded=blocked,
        after={key: after[key] for key in original},
    )
    previous = path.read_bytes() if path.exists() else None
    _atomic_write(path, json.dumps(record, allow_nan=False).encode())
    try:
        return _save(col, options, prefs, changed)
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
    changed: set[str],
) -> OpChanges:
    if changed <= {"scheduling", "reviewing"}:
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
    # A full restore (and its Undo) may include preferences. Save them in the
    # same transaction, without writing back unrelated or stale preferences.
    if "scheduling" in changed:
        request.rwkv_setup_preferences.learn_ahead_secs = (
            prefs.scheduling.learn_ahead_secs
        )
    if "reviewing" in changed:
        request.rwkv_setup_preferences.show_intervals_on_buttons = (
            prefs.reviewing.show_intervals_on_buttons
        )
        request.rwkv_setup_preferences.show_remaining_due_counts = (
            prefs.reviewing.show_remaining_due_counts
        )
    return col.decks.update_deck_configs(request)
