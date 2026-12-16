# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import html
import json
import logging
import traceback
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import aqt
import aqt.operations
import aqt.rwkv_scheduler
from anki.collection import Collection, OpChanges
from anki.decks import DeckCollapseScope, DeckId, DeckTreeNode
from aqt import AnkiQt, gui_hooks
from aqt.deckoptions import display_options_for_deck_id
from aqt.operations import QueryOp
from aqt.operations.deck import (
    add_deck_dialog,
    remove_decks,
    rename_deck,
    reparent_decks,
    set_current_deck,
    set_deck_collapsed,
)
from aqt.qt import *
from aqt.rwkv_review_potential import rwkv_review_potential_label
from aqt.sound import av_player
from aqt.toolbar import BottomBar
from aqt.utils import getOnlyText, openLink, shortcut, showInfo, tr

logger = logging.getLogger(__name__)


class DeckBrowserBottomBar:
    def __init__(self, deck_browser: DeckBrowser) -> None:
        self.deck_browser = deck_browser


@dataclass
class RenderData:
    """Data from collection that is required to show the page."""

    tree: DeckTreeNode
    current_deck_id: DeckId
    studied_today: str
    sched_upgrade_required: bool
    rwkv_count_scope_ids: tuple[int, ...]


@dataclass
class DeckBrowserContent:
    """Stores sections of HTML content that the deck browser will be
    populated with.

    Attributes:
        tree {str} -- HTML of the deck tree section
        stats {str} -- HTML of the stats section
    """

    tree: str
    stats: str


@dataclass
class RenderDeckNodeContext:
    current_deck_id: DeckId
    review_limit_labels: dict[int, tuple[str, str]]


class DeckBrowser:
    _render_data: RenderData

    def __init__(self, mw: AnkiQt) -> None:
        self.mw = mw
        self.web = mw.web
        self.bottom = BottomBar(mw, mw.bottomWeb)
        self.scrollPos = QPoint(0, 0)
        self._refresh_needed = False
        self._rwkv_count_generation = 0
        self._rwkv_pending_deck_ids: set[int] = set()
        self._rwkv_unavailable_deck_ids: set[int] = set()

    def show(self) -> None:
        av_player.stop_and_clear_queue()
        self.web.set_bridge_command(self._linkHandler, self)
        # redraw top bar for theme change
        self.mw.toolbar.redraw()
        self.refresh()

    def refresh(self) -> None:
        self._renderPage()
        self._refresh_needed = False

    def refresh_if_needed(self) -> None:
        if self._refresh_needed:
            self.refresh()

    def cancel_rwkv_count_refresh(self) -> None:
        self._rwkv_count_generation += 1

    def op_executed(
        self, changes: OpChanges, handler: object | None, focused: bool
    ) -> bool:
        if changes.study_queues and handler is not self:
            self._refresh_needed = True

        if focused:
            self.refresh_if_needed()

        return self._refresh_needed

    # Event handlers
    ##########################################################################

    def _linkHandler(self, url: str) -> Any:
        if ":" in url:
            (cmd, arg) = url.split(":", 1)
        else:
            cmd = url
            arg = ""
        if cmd == "open":
            self.set_current_deck(DeckId(int(arg)))
        elif cmd == "opts":
            self._showOptions(arg)
        elif cmd == "shared":
            self._onShared()
        elif cmd == "import":
            self.mw.onImport()
        elif cmd == "create":
            self._on_create()
        elif cmd == "drag":
            source, target = arg.split(",")
            self._handle_drag_and_drop(DeckId(int(source)), DeckId(int(target or 0)))
        elif cmd == "collapse":
            self._collapse(DeckId(int(arg)))
        elif cmd == "v2upgrade":
            self._confirm_upgrade()
        elif cmd == "v2upgradeinfo":
            if self.mw.col.sched_ver() == 1:
                openLink("https://docs.ankiweb.net/faqs/the-anki-2.1-scheduler")
            else:
                openLink("https://docs.ankiweb.net/faqs/the-2021-scheduler")
        elif cmd == "select":
            set_current_deck(
                parent=self.mw, deck_id=DeckId(int(arg))
            ).run_in_background()
        return False

    def set_current_deck(self, deck_id: DeckId) -> None:
        self.cancel_rwkv_count_refresh()
        set_current_deck(parent=self.mw, deck_id=deck_id).success(
            lambda _: self.mw.progress.single_shot(0, self.mw.onOverview)
        ).run_in_background(initiator=self)

    # HTML generation
    ##########################################################################

    _body = """
<center>
<table cellspacing=0 cellpadding=3>
%(tree)s
</table>

<br>
%(stats)s
</center>
"""

    def _renderPage(self, reuse: bool = False) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "deck browser render requested: reuse=%s caller=%s",
                reuse,
                aqt.rwkv_scheduler.debug_caller_chain(
                    traceback.extract_stack(limit=8)[:-1]
                ),
            )
        if not reuse:
            self.cancel_rwkv_count_refresh()
            generation = self._rwkv_count_generation

            def get_data(col: Collection) -> RenderData:
                aqt.rwkv_scheduler.clear_deck_browser_rwkv_count_scores(self.mw)
                tree = col.sched.deck_due_tree()
                return RenderData(
                    tree=tree,
                    current_deck_id=col.decks.get_current_id(),
                    studied_today=col.studied_today(),
                    sched_upgrade_required=not col.v3_scheduler(),
                    rwkv_count_scope_ids=(
                        aqt.rwkv_scheduler.deck_browser_rwkv_count_scope_ids(
                            self.mw,
                            tree,
                        )
                    ),
                )

            def success(output: RenderData) -> None:
                if generation != self._rwkv_count_generation:
                    return
                self._render_data = output
                self._rwkv_pending_deck_ids = self._deck_ids_in_rwkv_scopes(
                    output.tree,
                    output.rwkv_count_scope_ids,
                )
                self._rwkv_unavailable_deck_ids = set()
                self.__renderPage(None)
                if not output.rwkv_count_scope_ids:
                    return

                def prepare_rwkv_counts() -> None:
                    aqt.rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
                        self.mw,
                        output.rwkv_count_scope_ids,
                        should_continue=lambda: self._rwkv_count_refresh_active(
                            generation
                        ),
                        on_update=self._update_rwkv_deck_counts,
                        on_unavailable=self._mark_rwkv_scope_unavailable,
                        on_done=lambda clear_pending: self._finish_rwkv_count_refresh(
                            generation,
                            clear_pending=clear_pending,
                        ),
                    )

                self.mw.reviewer.run_deck_count_refresh(prepare_rwkv_counts)

            QueryOp(
                parent=self.mw,
                op=get_data,
                success=success,
            ).run_in_background()
        else:
            self.web.evalWithCallback("window.pageYOffset", self.__renderPage)

    def __renderPage(self, offset: int | None) -> None:
        data = self._render_data
        content = DeckBrowserContent(
            tree=self._renderDeckTree(data.tree),
            stats=self._renderStats(),
        )
        gui_hooks.deck_browser_will_render_content(self, content)
        self.web.stdHtml(
            self._v1_upgrade_message(data.sched_upgrade_required)
            + self._body % content.__dict__,
            css=["css/deckbrowser.css"],
            js=[
                "js/vendor/jquery.min.js",
                "js/vendor/jquery-ui.min.js",
                "js/deckbrowser.js",
            ],
            context=self,
        )
        self._drawButtons()
        if offset is not None:
            self._scrollToOffset(offset)
        self._notify_deck_counts()
        gui_hooks.deck_browser_did_render(self)

    def _notify_deck_counts(self) -> None:
        tree = self._render_data.tree
        gui_hooks.deck_browser_did_update_counts(
            self, tree.new_count, tree.learn_count, tree.review_count
        )

    def _rwkv_count_refresh_active(self, generation: int) -> bool:
        return (
            generation == self._rwkv_count_generation and self.mw.state == "deckBrowser"
        )

    def _deck_ids_in_rwkv_scopes(
        self,
        tree: DeckTreeNode,
        scope_ids: tuple[int, ...] | list[int],
    ) -> set[int]:
        target_scopes = set(scope_ids)
        deck_ids: set[int] = set()

        def collect(node: DeckTreeNode, in_scope: bool = False) -> None:
            in_scope = in_scope or node.deck_id in target_scopes
            if in_scope:
                deck_ids.add(node.deck_id)
            for child in node.children:
                collect(child, in_scope)

        for child in tree.children:
            collect(child)
        return deck_ids

    def _update_rwkv_deck_counts(
        self,
        scope_id: int,
        tree: DeckTreeNode | None,
    ) -> None:
        completed_deck_ids = self._deck_ids_in_rwkv_scopes(
            self._render_data.tree,
            [scope_id],
        )
        self._rwkv_pending_deck_ids.difference_update(completed_deck_ids)
        if tree is not None:
            self._render_data.tree = tree
        self._render_rwkv_deck_counts()

    def _mark_rwkv_scope_unavailable(self, scope_id: int, reason: str) -> None:
        deck_ids = self._deck_ids_in_rwkv_scopes(self._render_data.tree, [scope_id])
        self._rwkv_unavailable_deck_ids.update(deck_ids)
        self._update_rwkv_deck_counts(scope_id, None)

    def _rwkv_unavailable_titles(self, tree: DeckTreeNode) -> dict[int, str]:
        titles: dict[int, str] = {}

        def collect(node: DeckTreeNode) -> None:
            if node.deck_id in self._rwkv_unavailable_deck_ids:
                titles[node.deck_id] = tr.decks_rwkv_count_unavailable_tooltip(
                    count=node.review_uncapped_including_children
                )
            for child in node.children:
                collect(child)

        for child in tree.children:
            collect(child)
        return titles

    def _finish_rwkv_count_refresh(
        self,
        generation: int,
        *,
        clear_pending: bool,
    ) -> None:
        if not self._rwkv_count_refresh_active(generation):
            return
        if clear_pending:
            self._rwkv_pending_deck_ids.clear()
        self._render_rwkv_deck_counts()
        if not self._rwkv_pending_deck_ids:
            self._log_rwkv_count_fallbacks()
            self._notify_deck_counts()

    def _log_rwkv_count_fallbacks(self) -> None:
        # A later scope can replace the whole tree. Inspect the final counts,
        # not the provisional due dates shown while scores are being prepared.
        scopes = set(self._render_data.rwkv_count_scope_ids)

        def check(node: DeckTreeNode) -> None:
            if node.deck_id in scopes:
                if not node.rwkv_instant_count:
                    aqt.rwkv_scheduler.logger.info(
                        "RWKV due count fallback: view=deck_browser deck_id=%s "
                        "source=due_dates (is:fsrs:due) display=%s count=%s uncapped=%s",
                        node.deck_id,
                        "tooltip"
                        if node.deck_id in self._rwkv_unavailable_deck_ids
                        else "number",
                        node.review_count,
                        node.review_uncapped_including_children,
                    )
                return
            for child in node.children:
                check(child)

        check(self._render_data.tree)

    def _review_limit_labels(self, tree: DeckTreeNode) -> dict[int, tuple[str, str]]:
        labels: dict[int, tuple[str, str]] = {}

        def collect(node: DeckTreeNode) -> None:
            total = node.review_uncapped_including_children
            available = (
                node.deck_id not in self._rwkv_pending_deck_ids
                and node.deck_id not in self._rwkv_unavailable_deck_ids
            )
            # An unset headroom reads as 0, which shows no potential label.
            if available and (
                potential := rwkv_review_potential_label(
                    node.review_count, node.rwkv_review_headroom
                )
            ):
                labels[node.deck_id] = potential
            elif available and total > node.review_count:
                labels[node.deck_id] = (
                    f" (/{total})",
                    tr.decks_review_limit_tooltip(total=total, count=node.review_count),
                )
            else:
                labels[node.deck_id] = ("", "")
            for child in node.children:
                collect(child)

        for child in tree.children:
            collect(child)
        return labels

    def _render_rwkv_deck_counts(self) -> None:
        rows: list[tuple[int, int, int, int | None]] = []
        unavailable_titles = self._rwkv_unavailable_titles(self._render_data.tree)

        def collect(node: DeckTreeNode) -> None:
            rows.append(
                (
                    node.deck_id,
                    node.new_count,
                    node.learn_count,
                    (
                        None
                        if node.deck_id in self._rwkv_pending_deck_ids
                        else node.review_count
                    ),
                )
            )
            for child in node.children:
                collect(child)

        for child in self._render_data.tree.children:
            collect(child)

        self.web.eval(
            """
            (() => {
                const rows = %s;
                const limitLabels = %s;
                const unavailableTitles = %s;
                const kinds = ["new", "learn", "review"];
                for (const [deckId, ...counts] of rows) {
                    kinds.forEach((kind, index) => {
                        const element = document.getElementById(
                            `deck-${deckId}-${kind}-count`
                        );
                        if (!element) return;
                        const count = counts[index];
                        const unavailable = kind === "review"
                            && deckId in unavailableTitles;
                        element.textContent = unavailable
                            ? "?"
                            : count === null ? "…" : count;
                        element.className = unavailable || count === null || count
                            ? `${kind}-count`
                            : "zero-count";
                        if (kind === "review") {
                            element.title = unavailable
                                ? unavailableTitles[deckId]
                                : "";
                        }
                    });
                    const limit = document.getElementById(`deck-${deckId}-review-limit`);
                    if (limit) {
                        const [text, title] = limitLabels[deckId];
                        limit.textContent = text;
                        limit.title = title;
                    }
                }
            })();
            """
            % (
                json.dumps(rows),
                json.dumps(self._review_limit_labels(self._render_data.tree)),
                json.dumps(unavailable_titles),
            )
        )

    def _scrollToOffset(self, offset: int) -> None:
        self.web.eval("window.scrollTo(0, %d, 'instant');" % offset)

    def _renderStats(self) -> str:
        return '<div id="studiedToday"><span>{}</span></div>'.format(
            self._render_data.studied_today
        )

    def _renderDeckTree(self, top: DeckTreeNode) -> str:
        buf = """
<tr><th colspan=5 align=start>{}</th>
<th class=count>{}</th>
<th class=count>{}</th>
<th class=count>{}</th>
<th class=optscol></th></tr>""".format(
            tr.decks_deck(),
            tr.actions_new(),
            tr.decks_learn_header(),
            tr.decks_review_header(),
        )
        buf += self._topLevelDragRow()

        ctx = RenderDeckNodeContext(
            current_deck_id=self._render_data.current_deck_id,
            review_limit_labels=self._review_limit_labels(top),
        )

        for child in top.children:
            buf += self._render_deck_node(child, ctx)

        return buf

    def _render_deck_node(self, node: DeckTreeNode, ctx: RenderDeckNodeContext) -> str:
        if node.collapsed:
            prefix = "+"
        else:
            prefix = "−"

        def indent() -> str:
            return "&nbsp;" * 6 * (node.level - 1)

        if node.deck_id == ctx.current_deck_id:
            klass = "deck current"
        else:
            klass = "deck"

        buf = (
            "<tr class='%s' id='%d' onclick='if(event.shiftKey) return pycmd(\"select:%d\")'>"
            % (
                klass,
                node.deck_id,
                node.deck_id,
            )
        )
        # deck link
        if node.children:
            collapse = (
                "<a class=collapse href=# onclick='return pycmd(\"collapse:%d\")'>%s</a>"
                % (node.deck_id, prefix)
            )
        else:
            collapse = "<span class=collapse></span>"
        if node.filtered:
            extraclass = "filtered"
        else:
            extraclass = ""
        buf += """

        <td class=decktd colspan=5>%s%s<a class="deck %s"
        href=# onclick="return pycmd('open:%d')">%s</a></td>""" % (
            indent(),
            collapse,
            extraclass,
            node.deck_id,
            html.escape(node.name),
        )

        # due counts
        def nonzeroColour(cnt: int, klass: str, count_id: str) -> str:
            if not cnt:
                klass = "zero-count"
            return f'<span id="{count_id}" class="{klass}">{cnt}</span>'

        if node.deck_id in self._rwkv_unavailable_deck_ids:
            title = tr.decks_rwkv_count_unavailable_tooltip(
                count=node.review_uncapped_including_children
            )
            review = (
                f'<span id="deck-{node.deck_id}-review-count" class="review-count" '
                f'title="{html.escape(title, quote=True)}">?</span>'
            )
        elif node.deck_id in self._rwkv_pending_deck_ids:
            review = (
                f'<span id="deck-{node.deck_id}-review-count" '
                'class="review-count">…</span>'
            )
        else:
            review = nonzeroColour(
                node.review_count,
                "review-count",
                f"deck-{node.deck_id}-review-count",
            )
        limit_text, limit_title = ctx.review_limit_labels[node.deck_id]
        review += (
            f'<span id="deck-{node.deck_id}-review-limit" class="review-limit" '
            f'title="{html.escape(limit_title, quote=True)}">{html.escape(limit_text)}</span>'
        )
        learn = nonzeroColour(
            node.learn_count,
            "learn-count",
            f"deck-{node.deck_id}-learn-count",
        )

        buf += ("<td align=end>%s</td>" * 3) % (
            nonzeroColour(
                node.new_count,
                "new-count",
                f"deck-{node.deck_id}-new-count",
            ),
            learn,
            review,
        )
        # options
        buf += (
            "<td align=center class=opts><a onclick='return pycmd(\"opts:%d\");'>"
            "<img src='/_anki/imgs/gears.svg' class=gears></a></td></tr>" % node.deck_id
        )
        # children
        if not node.collapsed:
            for child in node.children:
                buf += self._render_deck_node(child, ctx)
        return buf

    def _topLevelDragRow(self) -> str:
        return "<tr class='top-level-drag-row'><td colspan='6'>&nbsp;</td></tr>"

    # Options
    ##########################################################################

    def _showOptions(self, did: str) -> None:
        m = QMenu(self.mw)
        a = m.addAction(tr.actions_rename())
        assert a is not None
        qconnect(a.triggered, lambda b, did=did: self._rename(DeckId(int(did))))
        a = m.addAction(tr.actions_options())
        assert a is not None
        qconnect(a.triggered, lambda b, did=did: self._options(DeckId(int(did))))
        rwkv_menu = m.addMenu(tr.decks_rwkv())
        assert rwkv_menu is not None
        a = rwkv_menu.addAction(tr.decks_reschedule_with_rwkv_curve())
        assert a is not None
        qconnect(
            a.triggered,
            lambda b, did=did: self._reschedule_with_rwkv_curve(DeckId(int(did))),
        )
        a = rwkv_menu.addAction(tr.decks_rwkv_reschedule_all_decks())
        assert a is not None
        qconnect(a.triggered, self._reschedule_all_decks_with_rwkv_curve)
        a = m.addAction(tr.actions_export())
        assert a is not None
        qconnect(a.triggered, lambda b, did=did: self._export(DeckId(int(did))))
        a = m.addAction(tr.actions_delete())
        assert a is not None
        qconnect(a.triggered, lambda b, did=did: self._delete(DeckId(int(did))))
        gui_hooks.deck_browser_will_show_options_menu(m, int(did))
        m.popup(QCursor.pos())

    def _export(self, did: DeckId) -> None:
        self.mw.onExport(did=did)

    def _rename(self, did: DeckId) -> None:
        def prompt(name: str) -> None:
            new_name = getOnlyText(
                tr.decks_new_deck_name(), default=name, title=tr.actions_rename()
            )
            if not new_name or new_name == name:
                return
            else:
                rename_deck(
                    parent=self.mw, deck_id=did, new_name=new_name
                ).run_in_background()

        QueryOp(
            parent=self.mw, op=lambda col: col.decks.name(did), success=prompt
        ).run_in_background()

    def _options(self, did: DeckId) -> None:
        display_options_for_deck_id(did)

    def _reschedule_with_rwkv_curve(self, did: DeckId) -> None:
        aqt.rwkv_scheduler.reschedule_rwkv_review_cards_with_progress(
            self.mw,
            deck_id=did,
        )

    def _reschedule_all_decks_with_rwkv_curve(self) -> None:
        aqt.rwkv_scheduler.reschedule_rwkv_review_cards_with_progress(self.mw)

    def _collapse(self, did: DeckId) -> None:
        node = self.mw.col.decks.find_deck_in_tree(self._render_data.tree, did)
        if node:
            node.collapsed = not node.collapsed
            set_deck_collapsed(
                parent=self.mw,
                deck_id=did,
                collapsed=node.collapsed,
                scope=DeckCollapseScope.REVIEWER,
            ).run_in_background(initiator=self)
            self._renderPage(reuse=True)

    def _handle_drag_and_drop(self, source: DeckId, target: DeckId) -> None:
        reparent_decks(
            parent=self.mw, deck_ids=[source], new_parent=target
        ).run_in_background()

    def _delete(self, did: DeckId) -> None:
        deck = self.mw.col.decks.find_deck_in_tree(self._render_data.tree, did)
        assert deck is not None
        deck_name = deck.name
        remove_decks(
            parent=self.mw, deck_ids=[did], deck_name=deck_name
        ).run_in_background()

    # Top buttons
    ######################################################################

    drawLinks = [
        ["", "shared", tr.decks_get_shared()],
        ["", "create", tr.decks_create_deck()],
        ["Ctrl+Shift+I", "import", tr.decks_import_file()],
    ]

    def _drawButtons(self) -> None:
        buf = ""
        drawLinks = deepcopy(self.drawLinks)
        for b in drawLinks:
            if b[0]:
                b[0] = tr.actions_shortcut_key(val=shortcut(b[0]))
            buf += """
<button title='%s' onclick='pycmd(\"%s\");'>%s</button>""" % tuple(b)
        self.bottom.draw(
            buf=buf,
            link_handler=self._linkHandler,
            web_context=DeckBrowserBottomBar(self),
        )

    def _onShared(self) -> None:
        openLink(f"{aqt.appShared}decks")

    def _on_create(self) -> None:
        if op := add_deck_dialog(
            parent=self.mw, default_text=self.mw.col.decks.current()["name"]
        ):
            op.run_in_background()

    ######################################################################

    def _v1_upgrade_message(self, required: bool) -> str:
        if not required:
            return ""

        update_required = tr.scheduling_update_required().replace("V2", "v3")

        return f"""
<center>
<div class=callout>
    <div>
      {update_required}
    </div>
    <div>
      <button onclick='pycmd("v2upgrade")'>
        {tr.scheduling_update_button()}
      </button>
      <button onclick='pycmd("v2upgradeinfo")'>
        {tr.scheduling_update_more_info_button()}
      </button>
    </div>
</div>
</center>
"""

    def _confirm_upgrade(self) -> None:
        if self.mw.col.sched_ver() == 1:
            self.mw.col.mod_schema(check=True)
            self.mw.col.upgrade_to_v2_scheduler()
        self.mw.col.set_v3_scheduler(True)

        showInfo(tr.scheduling_update_done())
        self.refresh()
