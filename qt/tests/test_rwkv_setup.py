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
from anki.decks import DeckId
from aqt.rwkv.setup import ASCENDING, apply_setup, read_setup, suggested_limits


@pytest.fixture
def col(tmp_path: Path) -> Iterator[Collection]:
    anki.lang.set_lang("en")
    collection = Collection(str(tmp_path / "collection.anki2"))
    try:
        yield collection
    finally:
        collection.close()


def change(col: Collection, scope: str, action: str, *values: int) -> None:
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
    change(col, "1", "approximate")
    change(col, "1", "ignoreNew")
    change(col, "1", "ignoreRepeats")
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
        change(col, "all", "limits", 50, 25)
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
