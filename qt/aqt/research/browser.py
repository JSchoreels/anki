# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Browser integration: find randomized cards (an ordinary cid: search), exclude or re-allow notes (an ordinary
tag), and cancel pending randomizations. Shown in collections that take part or took part."""

from __future__ import annotations

from typing import TYPE_CHECKING

from anki.collection import OpChanges
from aqt.operations import CollectionOp
from aqt.operations.tag import add_tags_to_notes, remove_tags_from_notes
from aqt.qt import qconnect
from aqt.utils import askUser, tooltip

from . import adapters, history, hooks, synced
from .store import now_ms

if TYPE_CHECKING:
    from aqt.browser.browser import Browser


def on_browser_menus(browser: Browser) -> None:
    if (
        hooks.current_store(browser.mw) is None
        and browser.col.get_config(synced.SETTINGS_KEY, None) is None
    ):
        return
    menu = browser.form.menu_Cards.addMenu(
        browser.col.tr.qt_misc_research_browser_menu()
    )
    _build(browser, menu)


def _build(browser: Browser, menu) -> None:  # type: ignore[no-untyped-def]
    tr = browser.col.tr
    items = [
        (tr.qt_misc_research_browser_active(), lambda: find(browser, True)),
        (tr.qt_misc_research_browser_all(), lambda: find(browser, False)),
        None,
        (tr.qt_misc_research_browser_exclude(), lambda: set_excluded(browser, True)),
        (tr.qt_misc_research_browser_include(), lambda: set_excluded(browser, False)),
        None,
        (tr.qt_misc_research_browser_cancel(), lambda: cancel_selected(browser)),
        None,
        (tr.qt_misc_research_browser_stats(), lambda: show_statistics(browser)),
    ]
    for item in items:
        if item is None:
            menu.addSeparator()
            continue
        action = menu.addAction(item[0])
        qconnect(action.triggered, item[1])


def show_statistics(browser: Browser) -> None:
    from . import ui

    ui.show_statistics(browser.mw, browser)


def search_for_cards(card_ids: list[int]) -> str | None:
    return f"cid:{','.join(str(c) for c in sorted(card_ids))}" if card_ids else None


def find(browser: Browser, pending_only: bool) -> None:
    cards = set(hooks.pending_ids())
    if not pending_only:
        store = hooks.current_store(browser.mw)
        cards |= {r.cid for r in history.records(browser.col, store)}
    search = search_for_cards(sorted(cards))
    if search is None:
        tooltip(browser.col.tr.qt_misc_research_browser_none(), parent=browser)
        return
    browser.search_for(search)


def set_excluded(browser: Browser, excluded: bool) -> None:
    note_ids = browser.selected_notes()
    if not note_ids:
        return
    op = add_tags_to_notes if excluded else remove_tags_from_notes
    op(
        parent=browser, note_ids=note_ids, space_separated_tags=adapters.EXCLUDE_TAG
    ).run_in_background()


def cancel_selected(browser: Browser) -> None:
    pending = set(hooks.pending_ids())
    cards = [c for c in browser.selected_cards() if c in pending]
    tr = browser.col.tr
    if not cards:
        tooltip(tr.qt_misc_research_browser_none(), parent=browser)
        return
    if not askUser(
        tr.qt_misc_research_browser_cancel_confirm(count=len(cards)), parent=browser
    ):
        return
    store = hooks.current_store(browser.mw)
    counted: list[int] = []

    def op(col) -> OpChanges:  # type: ignore[no-untyped-def]
        n, changes = adapters.cancel(col, store, cards, now_ms())
        counted.append(n)
        return changes

    def done(_: OpChanges) -> None:
        tooltip(
            tr.qt_misc_research_browser_cancelled(count=sum(counted)), parent=browser
        )

    CollectionOp(parent=browser, op=op).success(done).run_in_background()
