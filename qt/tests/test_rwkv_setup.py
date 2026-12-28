# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest

import anki.lang
from anki.collection import Collection
from anki.decks import DeckConfigId, DeckId
from aqt.rwkv.setup import ASCENDING, apply_setup, read_setup, suggested_limits


@pytest.fixture
def col(tmp_path: Path) -> Iterator[Collection]:
    anki.lang.set_lang("en")
    collection = Collection(str(tmp_path / "collection.anki2"))
    try:
        yield collection
    finally:
        collection.close()


def change(col: Collection, scope: str, action: str, *values: int | str) -> None:
    apply_setup(col, read_setup(col), json.dumps([scope, action, values]))


def test_recommendations_preserve_personal_settings_and_deck_assignment(
    col: Collection,
) -> None:
    other = str(col.decks.add_config_returning_id("French"))
    change(col, other, "limits", 171, 86)
    change(col, other, "retention", 87)
    change(col, other, "spacing", 0, 0)
    before = read_setup(col)["settings"]
    assert before["sameDay"]
    assert not before["skip"]
    change(col, other, "recommended")
    after = read_setup(col)["settings"]
    assert after["machineLearning"] and after["skip"] and after["sameDay"]
    default, french = after["presets"]
    assert before["presets"][0]["fsrsScheduler"] == "FSRS-7"
    assert default == dict(before["presets"][0], scheduler="FSRS-7")
    assert french["instant"] and french["order"] == ASCENDING and french["precompute"]
    assert not french["learning"] and not french["relearning"]
    assert (french["reviews"], french["seconds"]) == (0, 60)
    assert (french["maximum"], french["minimum"], french["retention"]) == (171, 86, 87)
    assert col.decks.get_deck_configs_for_update(DeckId(1)).current_deck.config_id == 1
    change(col, "all", "recommended")
    default, french_again = read_setup(col)["settings"]["presets"]
    assert default["instant"] and (default["reviews"], default["seconds"]) == (5, 30)
    assert french == french_again
    col.undo()
    assert read_setup(col)["settings"] == after


def test_preferences_and_optional_settings_are_independent(col: Collection) -> None:
    before = read_setup(col)["settings"]
    change(col, "1", "ahead")
    change(col, "1", "intervals")
    change(col, "1", "remaining")
    assert read_setup(col)["settings"] == dict(
        before, ahead=0, intervals=False, remaining=False
    )
    change(col, "1", "refresh", 5)
    change(col, "1", "approximate", True)
    change(col, "1", "ignoreNew")
    change(col, "1", "ignoreRepeats", True)
    result = read_setup(col)["settings"]
    assert result["ignoreNew"]
    assert result["presets"][0] == dict(
        before["presets"][0], refresh=5, approximate=True, ignoreRepeats=True
    )


def test_refuse_stale_scope_and_invalid_limits(col: Collection) -> None:
    before = read_setup(col)
    assert before["suggestions"] == {}
    col.decks.add_config("Unexpected")
    current = read_setup(col)
    with pytest.raises(ValueError, match="Settings changed"):
        apply_setup(col, before, '["all","recommended",[]]')
    with pytest.raises(ValueError):
        change(col, "1", "limits", 50, 51)
    with pytest.raises(ValueError):
        change(col, "all", "limits", 50, 55)
    assert read_setup(col) == current


def test_percentile_combines_decks_before_ranking_active_days() -> None:
    col = Mock()
    col.sched.day_cutoff = 1_800_000_000
    col.decks.all.return_value = [
        {"id": 1, "conf": 1},
        {"id": 2, "conf": 1},
        {"id": 3, "conf": 2},
    ]
    col.db.all.return_value = [
        *((1, str(day), day) for day in range(1, 11)),
        (2, "9", 20),
        (3, "1", 45),
    ]
    assert suggested_limits(col, 4) == {"1": 10, "2": 45}
    col.db.all.assert_called_once()


def test_today_is_excluded_until_the_next_study_day(
    col: Collection, monkeypatch: pytest.MonkeyPatch
) -> None:
    notetype = col.models.current()
    assert notetype
    note = col.new_note(notetype)
    note["Front"] = "Example"
    col.add_note(note, DeckId(1))
    card = col.sched.getCard()
    assert card
    col.sched.answerCard(card, 3)
    assert read_setup(col)["suggestions"] == {}
    cutoff = col.sched.day_cutoff
    monkeypatch.setattr(
        type(col.sched), "day_cutoff", property(lambda _: cutoff + 86400)
    )
    assert read_setup(col)["suggestions"] == {"1": 1}


@pytest.mark.parametrize("active", [False, True])
def test_other_preset_save_does_not_reactivate_default_deck_limits(
    col: Collection, active: bool
) -> None:
    other = str(col.decks.add_config_returning_id("French"))
    deck = col.decks.get(DeckId(1))
    assert deck
    # A fresh collection is on day zero. A different day (e.g. after an
    # import) produces the same inactive fields as yesterday's limits.
    day = col.sched.today if active else col.sched.today + 1
    deck["reviewLimitToday"] = {"today": day, "limit": 0}
    deck["newLimitToday"] = {"today": day, "limit": 17}
    col.decks.update_dict(deck)
    before = col.decks.get_deck_configs_for_update(DeckId(1)).current_deck.limits
    assert before.HasField("review_today") and before.new_today == 17
    assert before.review_today_active == before.new_today_active == active

    change(col, other, "limits", 171, 86)

    after = col.decks.get_deck_configs_for_update(DeckId(1)).current_deck.limits
    assert after.review_today_active == after.new_today_active == active
    if active:
        assert after == before


def test_used_scope_excludes_unused_presets_from_edits_and_restore(
    col: Collection,
) -> None:
    unused = str(col.decks.add_config_returning_id("Unused"))
    change(col, unused, "limits", 321, 71)
    change(col, "used", "limits", 125, 62)
    change(col, "used", "recommended")
    default, other = read_setup(col)["settings"]["presets"]
    assert default["instant"] and default["maximum"] == 125
    assert not other["instant"] and other["maximum"] == 321
    revert(col, "used", "limits")
    assert read_setup(col)["reverts"]["limits"] == [unused]
    restore(col, "used", True)
    assert read_setup(col)["reverts"] == {"limits": [unused]}
    change(col, "all", "limits", 155, 78)
    assert all(p["maximum"] == 155 for p in read_setup(col)["settings"]["presets"])
    revert(col, "used", "limits")
    saved = read_setup(col)
    assert saved["settings"]["presets"][1]["maximum"] == 155
    change(col, "used", "undo", saved["undo"]["id"])
    assert all(p["maximum"] == 155 for p in read_setup(col)["settings"]["presets"])


def test_used_scope_tracks_deck_assignments_and_rejects_stale_saves(
    col: Collection,
) -> None:
    other = col.decks.add_config_returning_id("French")
    previous = read_setup(col)
    deck = col.decks.get(DeckId(1))
    assert deck
    deck["conf"] = other
    col.decks.update_dict(deck)
    with pytest.raises(ValueError, match="Settings changed"):
        apply_setup(col, previous, '["used","limits",[120,60]]')
    change(col, "used", "limits", 171, 86)
    default, french = read_setup(col)["settings"]["presets"]
    assert default["maximum"] == 200 and french["maximum"] == 171


def test_apply_all_and_restore_different_presets(col: Collection) -> None:
    other = str(col.decks.add_config_returning_id("French"))
    change(col, other, "limits", 321, 71)
    change(col, other, "ignoreRepeats", True)
    change(col, "all", "ignoreRepeats", True)
    change(col, "all", "spacing", 3, 60)
    change(col, "all", "refresh", 7)
    before = read_setup(col)["settings"]
    for preset in before["presets"]:
        assert preset["ignoreRepeats"] and preset["refresh"] == 7
        assert (preset["reviews"], preset["seconds"]) == (3, 60)
    change(col, "all", "limits", 220, 110)
    saved = read_setup(col)
    for preset in saved["settings"]["presets"]:
        assert (preset["maximum"], preset["minimum"]) == (220, 110)
    change(col, "all", "undo", saved["undo"]["id"])
    assert read_setup(col)["settings"] == before
    assert read_setup(col)["undo"] is None


@pytest.mark.parametrize(
    "action", ["recommended", "ahead", "remaining", "intervals", "retention"]
)
def test_restore_after_reopening_collection(col: Collection, action: str) -> None:
    before = read_setup(col)["settings"]
    change(col, "all", action, *([87] if action == "retention" else []))
    col.close()
    col.reopen()
    saved = read_setup(col)
    assert saved["settings"] != before
    change(col, "1", "undo", saved["undo"]["id"])
    assert read_setup(col)["settings"] == before


def test_suggestions_use_each_presets_history_and_skip_empty(
    col: Collection, monkeypatch: pytest.MonkeyPatch
) -> None:
    french = str(col.decks.add_config_returning_id("French"))
    empty = str(col.decks.add_config_returning_id("Empty"))
    change(col, empty, "limits", 333, 25)
    monkeypatch.setattr(
        "aqt.rwkv.setup.suggested_limits", lambda *_: {"1": 101, french: 200}
    )
    change(col, "all", "suggestions")
    assert {
        p["id"]: (p["maximum"], p["minimum"])
        for p in read_setup(col)["settings"]["presets"]
    } == {"1": (101, 51), french: (200, 100), empty: (333, 25)}


def test_undo_rejects_stale_changes_and_broken_files(col: Collection) -> None:
    change(col, "1", "limits", 220, 110)
    saved = read_setup(col)
    token = saved["undo"]["id"]
    change(col, "1", "limits", 221, 110)
    with pytest.raises(ValueError, match="Settings changed"):
        change(col, "1", "undo", token)
    col.undo()
    assert read_setup(col)["undo"] is None
    Path(col.path).with_suffix(".rwkv-setup-undo.json").write_text("{")
    assert read_setup(col)["undo"] is None
    assert read_setup(col)["settings"] == saved["settings"]


def test_failed_apply_keeps_previous_undo(
    col: Collection, monkeypatch: pytest.MonkeyPatch
) -> None:
    change(col, "1", "limits", 123, 45)
    saved = read_setup(col)
    monkeypatch.setattr(
        col.decks, "update_deck_configs", Mock(side_effect=RuntimeError("busy"))
    )
    with pytest.raises(RuntimeError, match="busy"):
        change(col, "1", "recommended")
    assert read_setup(col) == saved


def test_noop_does_not_replace_undo_and_unrelated_deck_changes_survive(
    col: Collection,
) -> None:
    change(col, "1", "limits", 123, 45)
    saved = read_setup(col)
    change(col, "all", "limits", 123, 45)
    assert read_setup(col) == saved
    deck = col.decks.get(DeckId(1))
    assert deck
    deck["reviewLimit"] = 73
    col.decks.update_dict(deck)
    change(col, "1", "undo", saved["undo"]["id"])
    deck = col.decks.get(DeckId(1))
    assert deck and deck["reviewLimit"] == 73
    assert read_setup(col)["settings"]["presets"][0]["maximum"] == 200


def revert(col: Collection, scope: str, row: str) -> None:
    change(col, scope, "revert", row, read_setup(col)["revision"])


def test_revert_keeps_independent_rows_and_survives_restart(col: Collection) -> None:
    before = read_setup(col)["settings"]
    change(col, "1", "limits", 171, 86)
    change(col, "1", "spacing", 3, 70)
    change(col, "1", "limits", 80, 40)
    change(col, "1", "remaining")
    change(col, "1", "intervals")
    col.close()
    col.reopen()
    assert read_setup(col)["reverts"] == {
        "limits": ["1"],
        "spacing": ["1"],
        "intervals": ["all"],
        "remaining": ["all"],
    }
    revert(col, "1", "limits")
    saved = read_setup(col)
    assert saved["settings"]["presets"][0] == dict(
        before["presets"][0], reviews=3, seconds=70
    )
    assert "limits" not in saved["reverts"]
    # The footer can undo a row revert without losing its original baseline.
    change(col, "1", "undo", saved["undo"]["id"])
    assert read_setup(col)["settings"]["presets"][0]["maximum"] == 80
    revert(col, "1", "limits")
    revert(col, "all", "remaining")
    assert (
        read_setup(col)["settings"]["remaining"]
        and not read_setup(col)["settings"]["intervals"]
    )
    revert(col, "1", "intervals")
    revert(col, "1", "spacing")
    assert read_setup(col)["settings"] == before
    assert not read_setup(col)["reverts"]


def test_revert_recommendation_per_preset_and_all(col: Collection) -> None:
    other = str(col.decks.add_config_returning_id("French"))
    before = read_setup(col)["settings"]
    change(col, "all", "recommended")
    after = read_setup(col)["settings"]
    revert(col, other, "learning")
    saved = read_setup(col)
    assert saved["reverts"]["learning"] == ["1"]
    assert saved["settings"]["presets"][0] == after["presets"][0]
    assert saved["settings"]["presets"][1] == dict(
        after["presets"][1], learning=before["presets"][1]["learning"]
    )
    with pytest.raises(ValueError, match="Settings changed"):
        revert(col, other, "learning")
    revert(col, "all", "learning")
    revert(col, "1", "skip")
    saved = read_setup(col)
    assert not saved["settings"]["skip"]
    assert saved["settings"]["machineLearning"]
    assert "learning" not in saved["reverts"]
    for i, preset in enumerate(saved["settings"]["presets"]):
        assert preset == dict(
            after["presets"][i], learning=before["presets"][i]["learning"]
        )


def test_revert_all_uses_each_presets_original_limits(col: Collection) -> None:
    col.decks.add_config("French")
    cfg = col.decks.get_config(DeckConfigId(1))
    assert cfg
    cfg["rev"]["perDay"] = 173
    col.decks.update_config(cfg)
    before = read_setup(col)["settings"]
    change(col, "all", "limits", 110, 55)
    change(col, "1", "limits", 93, 45)
    revert(col, "all", "limits")
    assert read_setup(col)["settings"] == before


def test_external_edits_invalidate_only_the_conflicting_row(col: Collection) -> None:
    change(col, "1", "limits", 150, 100)
    change(col, "1", "retention", 87)
    change(col, "1", "approximate", True)
    revision = read_setup(col)["revision"]
    cfg = col.decks.get_config(DeckConfigId(1))
    assert cfg
    cfg["rev"]["perDay"] = 155
    col.decks.update_config(cfg)
    assert "limits" not in read_setup(col)["reverts"]
    assert read_setup(col)["excluded"] == {"limits": ["1"]}
    with pytest.raises(ValueError, match="Settings changed"):
        revert(col, "1", "limits")
    revert(col, "1", "approximate")
    with pytest.raises(ValueError, match="Settings changed"):
        change(col, "1", "revert", "retention", revision)
    revert(col, "1", "retention")
    preset = read_setup(col)["settings"]["presets"][0]
    assert not preset["approximate"]
    assert (preset["maximum"], preset["minimum"], preset["retention"]) == (155, 100, 90)
    assert read_setup(col)["excluded"] == {"limits": ["1"]}
    change(col, "1", "ahead")
    restore(col, "all", True)
    assert read_setup(col)["excluded"] == {"limits": ["1"]}
    assert "limits" not in read_setup(col)["reverts"]
    change(col, "1", "limits", 120, 60)
    assert not read_setup(col)["excluded"]
    revert(col, "1", "limits")
    preset = read_setup(col)["settings"]["presets"][0]
    assert (preset["maximum"], preset["minimum"]) == (155, 100)


def test_upgrade_previous_undo_record(col: Collection) -> None:
    change(col, "1", "refresh", 8)
    path = Path(col.path).with_suffix(".rwkv-setup-undo.json")
    record = json.loads(path.read_text())
    path.write_text(
        json.dumps({key: record[key] for key in ("before", "after", "info")})
    )
    assert read_setup(col)["reverts"] == {"refresh": ["1"]}
    change(col, "1", "ignoreNew")
    revert(col, "1", "refresh")
    assert read_setup(col)["settings"]["presets"][0]["refresh"] == 1
    assert read_setup(col)["settings"]["ignoreNew"]


def test_undo_latest_change_keeps_earlier_reverts(col: Collection) -> None:
    change(col, "1", "retention", 83)
    change(col, "1", "limits", 300, 150)
    change(col, "1", "undo", read_setup(col)["undo"]["id"])
    assert read_setup(col)["reverts"] == {"retention": ["1"]}
    revert(col, "1", "retention")
    assert read_setup(col)["settings"]["presets"][0]["retention"] == 90


def restore(col: Collection, scope: str, shared: bool) -> None:
    change(col, scope, "restore", shared, read_setup(col)["revision"])


def test_restore_includes_preferences_and_undo_is_one_action(col: Collection) -> None:
    col.decks.add_config("French")
    initial = read_setup(col)["settings"]
    change(col, "all", "recommended")
    change(col, "1", "limits", 163, 82)
    change(col, "all", "ahead")
    change(col, "all", "intervals")
    change(col, "all", "remaining")
    edited = read_setup(col)
    assert edited["original"] == initial
    restore(col, "all", True)
    restored = read_setup(col)
    assert restored["settings"] == initial
    assert not restored["reverts"]
    assert restored["undo"]["kind"] == "restore"
    change(col, "all", "undo", restored["undo"]["id"])
    assert read_setup(col)["settings"] == edited["settings"]
    col.undo()
    assert read_setup(col)["settings"] == initial


def test_restore_scope_and_shared_dependency(col: Collection) -> None:
    other = str(col.decks.add_config_returning_id("French"))
    change(col, "all", "recommended")
    change(col, "all", "ahead")
    initial = read_setup(col)
    restore(col, "1", False)
    first = read_setup(col)
    assert first["settings"]["presets"][1] == initial["settings"]["presets"][1]
    assert first["settings"]["machineLearning"] and first["settings"]["skip"]
    assert not first["settings"]["presets"][0]["instant"]
    assert first["settings"]["ahead"] == 0
    with pytest.raises(ValueError, match="Machine learning"):
        revert(col, "1", "machineLearning")
    restore(col, "1", True)
    second = read_setup(col)
    assert second["settings"]["machineLearning"]
    assert not second["settings"]["skip"]
    assert second["settings"]["ahead"] == initial["original"]["ahead"]
    revert(col, other, "instant")
    assert read_setup(col)["settings"]["presets"][1]["scheduler"] == "FSRS-7"
    revert(col, other, "machineLearning")
    assert read_setup(col)["settings"]["presets"][1]["scheduler"] == "SM-2"


def test_repeated_revert_preview_and_stale_restore(col: Collection) -> None:
    change(col, "1", "limits", 171, 85)
    revision = read_setup(col)["revision"]
    change(col, "1", "limits", 150, 75)
    saved = read_setup(col)
    assert saved["original"]["presets"][0]["maximum"] == 200
    assert saved["undo"]["affected"] == {"1": ["limits"]}
    with pytest.raises(ValueError, match="Settings changed"):
        change(col, "1", "restore", True, revision)
    assert read_setup(col) == saved
    revert(col, "1", "limits")
    assert read_setup(col)["undo"]["kind"] == "revert"


def test_limit_override_names_include_zero_and_active_today_only(
    col: Collection,
) -> None:
    deck = col.decks.get(DeckId(1))
    assert deck
    deck["reviewLimit"] = 0
    deck["reviewLimitToday"] = {"limit": 32, "today": col.sched.today + 1}
    col.decks.update_dict(deck)
    assert read_setup(col)["overrides"] == {
        "1": [dict(name=deck["name"], maximum=0, today=False)]
    }
    deck["reviewLimitToday"] = {"limit": 32, "today": col.sched.today}
    col.decks.update_dict(deck)
    assert read_setup(col)["overrides"] == {
        "1": [dict(name=deck["name"], maximum=32, today=True)]
    }
