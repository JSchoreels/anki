# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from typing import Any, cast

import anki.collection  # Initialize collection before the cards/decks import cycle.
from anki.decks import DeckId
from aqt.stats import NewDeckStats


class DeckChooser:
    selected_deck_id: DeckId

    def __init__(self, deck_id: int) -> None:
        self.selected_deck_id = DeckId(deck_id)


class Web:
    def __init__(self) -> None:
        self.loaded_paths: list[str] = []
        self.cache_busts: list[bool] = []

    def load_sveltekit_page(self, path: str, *, cache_bust: bool = False) -> None:
        self.loaded_paths.append(path)
        self.cache_busts.append(cache_bust)


class Form:
    def __init__(self) -> None:
        self.web = Web()


class Taskman:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.tasks: list[tuple[Any, Any, bool]] = []

    def run_in_background(self, task: Any, on_done: Any = None, **kwargs: Any) -> None:
        self.events.append("prewarm")
        self.tasks.append((task, on_done, kwargs.get("uses_collection", True)))


class Mw:
    def __init__(self, events: list[str], col: object | None) -> None:
        self.col = col
        self.taskman = Taskman(events)


def test_new_stats_refresh_url_changes_with_selected_deck() -> None:
    stats = cast(Any, NewDeckStats.__new__(NewDeckStats))
    stats.deck_chooser = DeckChooser(123)
    stats.form = Form()
    stats.mw = Mw([], None)

    stats.refresh()
    stats.deck_chooser.selected_deck_id = DeckId(456)
    stats.refresh()

    assert stats.form.web.loaded_paths == [
        "graphs?currentDeckId=123",
        "graphs?currentDeckId=456",
    ]
    assert stats.form.web.cache_busts == [True, True]


def test_new_stats_refresh_starts_one_prewarm_before_loading_page(monkeypatch) -> None:
    import aqt.rwkv_scheduler

    events: list[str] = []
    calls: list[tuple[object, str, bool]] = []

    def fake_prepare(reviewer: Any, search: str, *, wait_for_warmup: bool) -> str:
        calls.append((reviewer, search, wait_for_warmup))
        return "ready"

    monkeypatch.setattr(
        aqt.rwkv_scheduler, "prepare_stats_retrievability_scores", fake_prepare
    )
    stats = cast(Any, NewDeckStats.__new__(NewDeckStats))
    stats.deck_chooser = DeckChooser(123)
    stats.form = Form()
    stats.mw = Mw(events, object())
    original = stats.form.web.load_sveltekit_page

    def load(path: str, *, cache_bust: bool = False) -> None:
        events.append("load")
        original(path, cache_bust=cache_bust)

    stats.form.web.load_sveltekit_page = load

    stats.refresh()

    assert events == ["prewarm", "load"]
    ((task, on_done, uses_collection),) = stats.mw.taskman.tasks
    assert not uses_collection
    task()
    assert [(c[1], c[2]) for c in calls] == [("deck:current", False)]


def test_new_stats_refresh_skips_prewarm_without_collection() -> None:
    stats = cast(Any, NewDeckStats.__new__(NewDeckStats))
    stats.deck_chooser = DeckChooser(123)
    stats.form = Form()
    stats.mw = Mw([], None)

    stats.refresh()

    assert stats.mw.taskman.tasks == []
    assert stats.form.web.loaded_paths == ["graphs?currentDeckId=123"]
