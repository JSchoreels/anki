# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
from __future__ import annotations

import html
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import aqt
import aqt.operations
import aqt.rwkv_scheduler
from anki.collection import Collection, OpChanges
from anki.scheduler import UnburyDeck
from anki.scheduler.v3 import QueuedCards
from anki.scheduler.v3 import Scheduler as V3Scheduler
from aqt import gui_hooks
from aqt.deckdescription import DeckDescriptionDialog
from aqt.deckoptions import display_options_for_deck
from aqt.operations import QueryOp
from aqt.operations.scheduling import (
    empty_filtered_deck,
    rebuild_filtered_deck,
    unbury_deck,
)
from aqt.rwkv_review_potential import rwkv_review_potential_label
from aqt.sound import av_player
from aqt.toolbar import BottomBar
from aqt.utils import askUserDialog, openLink, shortcut, tooltip, tr


class OverviewBottomBar:
    def __init__(self, overview: Overview) -> None:
        self.overview = overview


@dataclass
class OverviewContent:
    """Stores sections of HTML content that the overview will be
    populated with.

    Attributes:
        deck {str} -- Plain text deck name
        shareLink {str} -- HTML of the share link section
        desc {str} -- HTML of the deck description section
        table {str} -- HTML of the deck stats table section
        deck_id {int} -- ID of the deck displayed by this page
    """

    deck: str
    shareLink: str
    desc: str
    table: str
    deck_id: int | None = None


class Overview:
    "Deck overview."

    def __init__(self, mw: aqt.AnkiQt) -> None:
        self.mw = mw
        self.web = mw.web
        self.bottom = BottomBar(mw, mw.bottomWeb)
        self._refresh_needed = False
        self._rwkv_count_generation = 0
        self._rwkv_counts_pending = False

    def show(self) -> None:
        av_player.stop_and_clear_queue()
        self.web.set_bridge_command(self._linkHandler, self)
        self.mw.setStateShortcuts(self._shortcutKeys())
        self.refresh()

    def refresh(self) -> None:
        self._rwkv_count_generation += 1
        generation = self._rwkv_count_generation
        collection = self.mw.col
        rendered_pending = False

        def is_current() -> bool:
            return (
                generation == self._rwkv_count_generation
                and self.mw.state == "overview"
                and self.mw.col is collection
            )

        def success(result: tuple[bool, bool]) -> None:
            nonlocal rendered_pending
            if not is_current():
                return
            scoring_busy, counts_pending = result
            if scoring_busy:
                self.mw.progress.single_shot(100, query_counts)
            if rendered_pending and counts_pending:
                return
            rendered_pending = counts_pending
            self._refresh_needed = False
            self._rwkv_counts_pending = counts_pending
            self._renderPage()
            self._renderBottom()
            self.mw.web.setFocus()
            gui_hooks.overview_did_refresh(self)
            aqt.rwkv_scheduler.request_rwkv_state_cache_recovery(
                self.mw,
                reason="overview",
            )

        def get_counts(col: Collection) -> tuple[bool, bool]:
            if not is_current():
                return False, False
            cache_loading = aqt.rwkv_scheduler.rwkv_state_cache_loading(self.mw)
            scoring_busy = (
                not aqt.rwkv_scheduler.prepare_current_deck_review_queue_scores(
                    self.mw,
                    reason="overview counts",
                )
            )
            col.sched.counts()
            return scoring_busy, scoring_busy or cache_loading or (
                aqt.rwkv_scheduler.rwkv_state_cache_loading(self.mw)
            )

        def query_counts() -> None:
            if is_current():
                QueryOp(
                    parent=self.mw, op=get_counts, success=success
                ).run_in_background()

        query_counts()

    def refresh_if_needed(self) -> None:
        if self._refresh_needed:
            self.refresh()

    def op_executed(
        self, changes: OpChanges, handler: object | None, focused: bool
    ) -> bool:
        if changes.study_queues:
            self._refresh_needed = True

        if focused:
            self.refresh_if_needed()

        return self._refresh_needed

    # Handlers
    ############################################################

    def _linkHandler(self, url: str) -> bool:
        if url == "study":
            self.mw.col.startTimebox()
            self.mw.moveToState("review")
            if self.mw.state == "overview":
                tooltip(tr.studying_no_cards_are_due_yet())
        elif url == "anki":
            print("anki menu")
        elif url == "opts":
            display_options_for_deck(self.mw.col.decks.current())
        elif url == "cram":
            aqt.dialogs.open("FilteredDeckConfigDialog", self.mw)
        elif url == "refresh":
            self.rebuild_current_filtered_deck()
        elif url == "empty":
            self.empty_current_filtered_deck()
        elif url == "decks":
            self.mw.moveToState("deckBrowser")
        elif url == "review":
            openLink(f"{aqt.appShared}info/{self.sid}?v={self.sidVer}")
        elif url in {"studymore", "customStudy"}:
            self.onStudyMore()
        elif url == "unbury":
            self.on_unbury()
        elif url == "description":
            self.edit_description()
        elif url.lower().startswith("http"):
            openLink(url)
        return False

    def _shortcutKeys(self) -> list[tuple[str, Callable]]:
        return [
            ("o", lambda: display_options_for_deck(self.mw.col.decks.current())),
            ("r", self.rebuild_current_filtered_deck),
            ("e", self.empty_current_filtered_deck),
            ("c", self.onCustomStudyKey),
            ("u", self.on_unbury),
        ]

    def _current_deck_is_filtered(self) -> int:
        return self.mw.col.decks.current()["dyn"]

    def rebuild_current_filtered_deck(self) -> None:
        from aqt.rwkv_filtered_deck import run_filtered_deck_op_with_rwkv_check

        deck_id = self.mw.col.decks.selected()
        if not self.mw.col.decks.is_filtered(deck_id):
            # The "r" shortcut also fires on normal decks; let the op report it.
            rebuild_filtered_deck(parent=self.mw, deck_id=deck_id).run_in_background()
            return
        config = self.mw.col.sched.get_or_create_filtered_deck(deck_id=deck_id).config
        run_filtered_deck_op_with_rwkv_check(
            mw=self.mw,
            parent=self.mw,
            config=config,
            make_op=lambda policy: rebuild_filtered_deck(
                parent=self.mw, deck_id=deck_id, rwkv_policy=policy
            ),
        )

    def empty_current_filtered_deck(self) -> None:
        empty_filtered_deck(
            parent=self.mw, deck_id=self.mw.col.decks.selected()
        ).run_in_background()

    def onCustomStudyKey(self) -> None:
        if not self._current_deck_is_filtered():
            self.onStudyMore()

    def on_unbury(self) -> None:
        mode = UnburyDeck.Mode.ALL
        info = self.mw.col.sched.congratulations_info()
        if info.have_sched_buried and info.have_user_buried:
            opts = [
                tr.studying_manually_buried_cards(),
                tr.studying_buried_siblings(),
                tr.studying_all_buried_cards(),
                tr.actions_cancel(),
            ]

            diag = askUserDialog(tr.studying_what_would_you_like_to_unbury(), opts)
            diag.setDefault(0)
            ret = diag.run()
            if ret == opts[0]:
                mode = UnburyDeck.Mode.USER_ONLY
            elif ret == opts[1]:
                mode = UnburyDeck.Mode.SCHED_ONLY
            elif ret == opts[3]:
                return

        unbury_deck(
            parent=self.mw, deck_id=self.mw.col.decks.get_current_id(), mode=mode
        ).run_in_background()

    onUnbury = on_unbury

    # HTML
    ############################################################

    def _renderPage(self) -> None:
        deck = self.mw.col.decks.current()
        self.sid = deck.get("sharedFrom")
        if self.sid:
            self.sidVer = deck.get("ver", None)
            shareLink = '<a class=smallLink href="review">Reviews and Updates</a>'
        else:
            shareLink = ""
        if not self._rwkv_counts_pending and self.mw.col.sched._is_finished():
            self._show_finished_screen()
            return
        content = OverviewContent(
            deck=deck["name"],
            deck_id=deck["id"],
            shareLink=shareLink,
            desc=self._desc(deck),
            table=self._table(),
        )
        gui_hooks.overview_will_render_content(self, content)
        content.deck = html.escape(content.deck)
        self.web.stdHtml(
            self._body % content.__dict__,
            css=["css/overview.css"],
            js=["js/vendor/jquery.min.js"],
            context=self,
        )

    def _show_finished_screen(self) -> None:
        self.web.load_sveltekit_page("congrats")

    def _desc(self, deck: dict[str, Any]) -> str:
        if deck["dyn"]:
            desc = tr.studying_this_is_a_special_deck_for()
            desc += f" {tr.studying_cards_will_be_automatically_returned_to()}"
            desc += f" {tr.studying_deleting_this_deck_from_the_deck()}"
        else:
            desc = deck.get("desc", "")
            if deck.get("md", False):
                desc = self.mw.col.render_markdown(desc)
        if not desc:
            return "<p>"
        if deck["dyn"]:
            dyn = "dyn"
        else:
            dyn = ""
        return f'<div class="descfont descmid description {dyn}">{desc}</div>'

    def _table(self) -> str:
        queued: QueuedCards | None = None
        if self.mw.col.v3_scheduler():
            # The same queue the reviewer shows, fetched once for counts and
            # the RWKV-Instant review potential.
            queued = cast(
                V3Scheduler, self.mw.col.sched
            ).get_queued_cards_without_states(fetch_limit=0)
            new_count, learning_count, review_count = (
                queued.new_count,
                queued.learning_count,
                queued.review_count,
            )
        else:
            new_count, learning_count, review_count = self.mw.col.sched.counts()
        counts: list[int | str] = [new_count, learning_count, review_count]
        current_did = self.mw.col.decks.get_current_id()
        deck_node = self.mw.col.sched.deck_due_tree(current_did)

        but = self.mw.button
        review_limit = ""
        if queued is not None:
            assert deck_node is not None
            buried_new = deck_node.new_count - new_count
            buried_learning = deck_node.learn_count - learning_count
            if self._rwkv_counts_pending:
                counts[2] = "…"
                buried_review = 0
            else:
                buried_review = deck_node.review_count - review_count
                if self.mw.col.conf["dueCounts"] and (
                    label := rwkv_review_potential_label(
                        review_count,
                        queued.rwkv_review_headroom,
                        queued.rwkv_waiting_review_count,
                    )
                ):
                    text, title = label
                    review_limit = (
                        f'<span class=review-limit title="'
                        f'{html.escape(title, quote=True)}">{text}</span>'
                    )
        else:
            buried_new = buried_learning = buried_review = 0
        buried_label = tr.studying_counts_differ()

        def number_row(
            title: str,
            klass: str,
            count: int | str,
            buried_count: int,
            limit: str = "",
        ) -> str:
            buried = f"{buried_count:+}" if buried_count else ""
            return f"""
<tr>
    <td>{title}:</td>
    <td>
        <b>
            <span class={klass}>{count}</span>{limit}
            <span class=bury-count title="{buried_label}">{buried}</span>
        </b>
    </td>
</tr>
"""

        return f"""
<table width=400 cellpadding=5>
<tr><td align=center valign=top>
<table cellspacing=5>
{number_row(tr.actions_new(), "new-count", counts[0], buried_new)}
{number_row(tr.scheduling_learning(), "learn-count", counts[1], buried_learning)}
{number_row(tr.studying_to_review(), "review-count", counts[2], buried_review, review_limit)}
</table>
</td><td align=center>
{but("study", tr.studying_study_now(), id="study", extra=" autofocus")}</td></tr></table>"""

    _body = """
<center>
<h3>%(deck)s</h3>
%(shareLink)s
%(desc)s
%(table)s
</center>
"""

    def edit_description(self) -> None:
        DeckDescriptionDialog(self.mw)

    # Bottom area
    ######################################################################

    def _make_bottom_links(self) -> list[list[str]]:
        """Create a list of lists, each holding [shortcut, pycmd, button text]."""
        links = [
            ["O", "opts", tr.actions_options()],
        ]
        is_dyn = self.mw.col.decks.current()["dyn"]
        if is_dyn:
            links.append(["R", "refresh", tr.actions_rebuild()])
            links.append(["E", "empty", tr.studying_empty()])
        else:
            links.append(["C", "studymore", tr.actions_custom_study()])
            # links.append(["F", "cram", _("Filter/Cram")])
        if self.mw.col.sched.have_buried():
            links.append(["U", "unbury", tr.studying_unbury()])
        if not is_dyn:
            links.append(["", "description", tr.scheduling_description()])
        return links

    def _renderBottom(self) -> None:
        links = self._make_bottom_links()
        link_handler = gui_hooks.overview_will_render_bottom(
            self._linkHandler,
            links,
        )
        if not callable(link_handler):
            link_handler = self._linkHandler
        buf = ""
        for b in links:
            if b[0]:
                b[0] = tr.actions_shortcut_key(val=shortcut(b[0]))
            buf += """
<button title="%s" onclick='pycmd("%s")'>%s</button>""" % tuple(b)
        self.bottom.draw(
            buf=buf,
            link_handler=link_handler,
            web_context=OverviewBottomBar(self),
        )

    # Studying more
    ######################################################################

    def onStudyMore(self) -> None:
        import aqt.customstudy

        aqt.customstudy.CustomStudy.fetch_data_and_show(self.mw)
