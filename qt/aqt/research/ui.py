# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Randomized review UI: a compact section in the campaign's Sharing preferences (take part), the explanation shown
for consent and the one-time invitation, the Research settings dialog (what is randomized and at which share,
exclusions, leaving), the full details and the history of randomized reviews."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from aqt.qt import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QEvent,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSize,
    QStackedWidget,
    QStyle,
    Qt,
    QTimer,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    qconnect,
)
from aqt.utils import showWarning, tooltip

from . import adapters, history, hooks
from . import policy as pol
from .store import CONSENT_VERSION, ResearchStore, now_ms

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from aqt.main import AnkiQt


def _label(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    return label


def _note(text: str, smaller: bool = False) -> QLabel:
    """Secondary text (help, hints): the theme's subtle colour at the normal size, so it stays readable in light
    and dark themes; `smaller` only for incidental details."""
    from aqt import colors
    from aqt.theme import theme_manager

    label = _label(text)
    label.setStyleSheet(f"color: {theme_manager.var(colors.FG_SUBTLE)}")
    if smaller:
        font = label.font()
        font.setPointSizeF(font.pointSizeF() * 0.9)
        label.setFont(font)
    return label


def _section(text: str) -> QLabel:
    "A bold section heading."
    return _bold(text, wrap=False)


def _bold(text: str, wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(wrap)
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    return label


def _percent(q: float) -> str:
    return f"{100 * q:g}"


def _em(widget: QWidget, n: float) -> int:
    """n average character widths of the widget's font: widths that follow the font size and display scaling."""
    return round(n * widget.fontMetrics().averageCharWidth())


def _bullets(title: str, *items: str) -> QWidget:
    """A bold heading and a compact bulleted list (one label per item: Qt mis-sizes rich-text lists)."""
    box = QWidget()
    grid = QGridLayout(box)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(6)
    grid.setVerticalSpacing(3)
    # not wrapped: Qt sizes the rows below a wrapping label that spans columns too short
    grid.addWidget(_bold(title, wrap=False), 0, 0, 1, 2)
    for row, item in enumerate(items, start=1):
        dot = QLabel("•")
        dot.setAlignment(Qt.AlignmentFlag.AlignTop)
        grid.addWidget(dot, row, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(_label(item), row, 1)
    grid.setColumnStretch(1, 1)
    return box


def _shares(mw: AnkiQt, store: ResearchStore | None) -> list[tuple[str, str]]:
    """The current share of each kind of answer (the defaults before joining): ("Reviews", "2%"), ("…", "Off")."""
    from .store import Settings

    tr = mw.col.tr
    s = store.settings if store is not None else Settings()
    return [
        (
            kind,
            tr.qt_misc_research_current_on(percent=_percent(s.rate(population)))
            if on
            else tr.qt_misc_research_current_off(),
        )
        for population, kind, on in (
            ("review", tr.qt_misc_research_scope_reviews(), s.reviews),
            ("learn", tr.qt_misc_research_scope_learn(), s.learn),
            ("relearn", tr.qt_misc_research_scope_relearn(), s.relearn),
        )
    ]


def _shares_box(mw: AnkiQt, store: ResearchStore | None) -> QWidget:
    "The current shares as a heading and one row per kind of answer, the share on the right."
    box = QWidget()
    grid = QGridLayout(box)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(12)
    grid.setVerticalSpacing(3)
    grid.addWidget(_bold(mw.col.tr.qt_misc_research_current(), wrap=False), 0, 0, 1, 2)
    for row, (kind, share) in enumerate(_shares(mw, store), start=1):
        grid.addWidget(QLabel(kind), row, 0)
        value = QLabel(share)
        value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(value, row, 1)
    grid.setColumnStretch(0, 1)
    return box


def _fit_height(dialog: QDialog) -> None:
    """Make the dialog as tall as its wrapped text needs at its width. adjustSize() stops at two thirds of the
    screen, which squeezes the text with large fonts or display scaling on small screens."""
    layout = dialog.layout()
    if layout is None:
        return
    layout.activate()
    width = dialog.width()
    need = (
        layout.totalHeightForWidth(width)
        if layout.hasHeightForWidth()
        else layout.totalSizeHint().height()
    )
    screen = dialog.screen()
    if screen is not None:
        need = min(need, int(screen.availableGeometry().height() * 0.9))
    dialog.resize(width, max(need, dialog.minimumSizeHint().height()))


def _heading(text: str) -> QLabel:
    label = _bold(text)
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 1.15)
    label.setFont(font)
    return label


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> QFrame:
    """A small framed table of wrapped text, header row bold."""
    frame = QFrame()
    frame.setFrameShape(QFrame.Shape.StyledPanel)
    grid = QGridLayout(frame)
    grid.setHorizontalSpacing(14)
    grid.setVerticalSpacing(4)
    for col, head in enumerate(headers):
        grid.addWidget(_bold(head), 0, col, Qt.AlignmentFlag.AlignTop)
    for r, row in enumerate(rows, start=1):
        for col, text in enumerate(row):
            grid.addWidget(_label(text), r, col, Qt.AlignmentFlag.AlignTop)
    grid.setColumnStretch(len(headers) - 1, 1)
    return frame


def _list(*items: str) -> QWidget:
    """Bullets without a heading."""
    box = QWidget()
    grid = QGridLayout(box)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(6)
    grid.setVerticalSpacing(5)
    for row, item in enumerate(items):
        grid.addWidget(QLabel("•"), row, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(_label(item), row, 1)
    grid.setColumnStretch(1, 1)
    return box


def reviews_per_day(col: Any, days: int = 30) -> float:
    """Hard, Good and Easy answers to review cards a day, over the last `days` days."""
    cutoff = now_ms() - days * 86_400_000
    n = col.db.scalar(
        "select count() from revlog where id > ? and type = 1 and ease > 1", cutoff
    )
    return int(n or 0) / days


def _impact_text(mw: AnkiQt) -> str:
    """The expected extra forgotten cards a year at the user's review share and volume (about one per 40,000
    reviews per percent: one every 400 days at 100 reviews a day)."""
    from .store import Settings

    store = hooks.current_store(mw)
    s = store.settings if store is not None else Settings()
    percent = 100 * s.rate("review") if s.reviews else 0.0
    per_day = reviews_per_day(mw.col)
    extra = per_day * 365 * percent / 40_000
    return mw.col.tr.qt_misc_research_impact_yours(
        reviews=round(per_day),
        percent=_percent(percent / 100),
        extra=f"{extra:.1f}" if extra < 10 else f"{extra:.0f}",
    )


def _status_text(mw: AnkiQt, store: ResearchStore | None) -> str:
    """One compact line: state, then randomized (every device's history) and pending counts."""
    tr = mw.col.tr
    if store is None:
        return tr.qt_misc_research_status_off()
    try:
        randomized = len(history.records(mw.col, store))
    except Exception:
        logger.exception("randomized review history could not be read")
        randomized = 0
    return tr.qt_misc_research_status(
        state=tr.qt_misc_research_state_on()
        if store.settings.enabled
        else tr.qt_misc_research_state_paused(),
        randomized=str(randomized),
        pending=str(len(hooks.pending_ids())),
    )


class DetailsDialog(QDialog):
    """The full explanation in labelled sections (a list on the left, one section at a time): eligibility,
    limits, schedulers, expected impact, exclusions, and the history and how it is kept."""

    def __init__(self, mw: AnkiQt, parent: QWidget | None = None) -> None:
        super().__init__(parent or mw)
        tr = mw.col.tr
        self.setWindowTitle(tr.qt_misc_research_details())
        self.sections = QListWidget()
        self.pages = QStackedWidget()
        contents: list[QWidget] = []
        for title, content in (
            (
                tr.qt_misc_research_details_tab_eligibility(),
                [
                    _list(
                        tr.qt_misc_research_elig_reviews(),
                        tr.qt_misc_research_elig_learn(),
                        tr.qt_misc_research_elig_relearn(),
                        tr.qt_misc_research_elig_steps(),
                        tr.qt_misc_research_elig_never(),
                        tr.qt_misc_research_elig_share(),
                    )
                ],
            ),
            (
                tr.qt_misc_research_details_tab_limits(),
                [
                    _table(
                        (
                            tr.qt_misc_research_limits_usual(),
                            tr.qt_misc_research_limits_randomized(),
                        ),
                        [
                            (
                                tr.qt_misc_research_limits_1(),
                                tr.qt_misc_research_limits_1_to(),
                            ),
                            (
                                tr.qt_misc_research_limits_2(),
                                tr.qt_misc_research_limits_2_to(),
                            ),
                            (
                                tr.qt_misc_research_limits_3(),
                                tr.qt_misc_research_limits_3_to(),
                            ),
                            (
                                tr.qt_misc_research_limits_4(),
                                tr.qt_misc_research_limits_4_to(),
                            ),
                        ],
                    ),
                    _list(
                        tr.qt_misc_research_limits_bounds(),
                        tr.qt_misc_research_limits_room(),
                        tr.qt_misc_research_limits_target(),
                    ),
                ],
            ),
            (
                tr.qt_misc_research_details_tab_schedulers(),
                [
                    _table(
                        (
                            tr.qt_misc_research_sched_scheduler(),
                            tr.qt_misc_research_sched_changes(),
                        ),
                        [
                            (
                                tr.qt_misc_research_sched_interval(),
                                tr.qt_misc_research_sched_interval_what(),
                            ),
                            (
                                tr.qt_misc_research_sched_instant(),
                                tr.qt_misc_research_sched_instant_what(),
                            ),
                            (
                                tr.qt_misc_research_sched_rule(),
                                tr.qt_misc_research_sched_rule_what(),
                            ),
                            (
                                tr.qt_misc_research_sched_none(),
                                tr.qt_misc_research_sched_none_what(),
                            ),
                        ],
                    ),
                    _list(
                        tr.qt_misc_research_sched_ends(),
                        tr.qt_misc_research_sched_instant_note(),
                    ),
                ],
            ),
            (
                tr.qt_misc_research_details_tab_impact(),
                [
                    _table(
                        (
                            tr.qt_misc_research_impact_what(),
                            tr.qt_misc_research_impact_extra(),
                        ),
                        [
                            (
                                tr.qt_misc_research_impact_reviews(),
                                tr.qt_misc_research_impact_reviews_value(),
                            ),
                            (
                                tr.qt_misc_research_impact_learn(),
                                tr.qt_misc_research_impact_learn_value(),
                            ),
                        ],
                    ),
                    _label(_impact_text(mw)),
                    _list(
                        tr.qt_misc_research_impact_total(),
                        tr.qt_misc_research_impact_caveat(),
                    ),
                ],
            ),
            (
                tr.qt_misc_research_details_tab_exclusions(),
                [
                    _list(
                        tr.qt_misc_research_excl_search(),
                        tr.qt_misc_research_excl_tag(),
                        tr.qt_misc_research_excl_normal(),
                        tr.qt_misc_research_excl_cancel(),
                    )
                ],
            ),
            (
                tr.qt_misc_research_details_tab_data(),
                [
                    _list(
                        tr.qt_misc_research_data_files(),
                        tr.qt_misc_research_data_settings(),
                        tr.qt_misc_research_data_shared(),
                        tr.qt_misc_research_data_lost(),
                        tr.qt_misc_research_data_pause(),
                        tr.qt_misc_research_data_leave(),
                        tr.qt_misc_research_tech_draw(),
                        tr.qt_misc_research_tech_early(),
                        tr.qt_misc_research_tech_rounding(),
                        tr.qt_misc_research_tech_fallback(),
                    )
                ],
            ),
        ):
            self.sections.addItem(title)
            page = QWidget()
            v = QVBoxLayout(page)
            v.setSpacing(10)
            v.addWidget(_heading(title))
            for widget in content:
                v.addWidget(widget)
            v.addStretch()
            # Only scrolls with very large fonts; the sections are sized to fit without.
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidget(page)
            self.pages.addWidget(scroll)
            contents.append(page)
        qconnect(self.sections.currentRowChanged, self.pages.setCurrentIndex)
        self.sections.setCurrentRow(0)
        self.sections.setFixedWidth(
            max(self.sections.sizeHintForColumn(0) + _em(self, 3), _em(self, 16))
        )
        body = QHBoxLayout()
        body.addWidget(self.sections)
        body.addWidget(self.pages, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(body, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        qconnect(buttons.rejected, self.reject)
        layout.addWidget(buttons)
        # As tall as the tallest section at this width: no scrolling at any font size or scaling that fits
        # the screen.
        width = _em(self, 104)
        page_width = width - self.sections.width() - _em(self, 8)
        tallest = max(page.heightForWidth(page_width) for page in contents)
        rest = buttons.sizeHint().height() + _em(self, 8)
        screen = self.screen()
        limit = screen.availableGeometry().height() * 0.85 if screen else 10_000
        self.resize(width, int(min(tallest + rest, limit)))


def _details_button(mw: AnkiQt, parent: QWidget) -> QPushButton:
    button = QPushButton(mw.col.tr.qt_misc_research_details_button())
    qconnect(button.clicked, lambda: DetailsDialog(mw, parent).exec())
    return button


class ConsentDialog(QDialog):
    """The explanation shown before taking part (Take part / Cancel). It changes nothing itself. Short lists to
    scan, at a readable width; the full explanation is one click away.

    As the one-time invitation (`invitation`, for campaign donors): the same terms, with the three kinds of answer
    to choose at their default shares (reviews ticked) and Opt in / No thanks / Learn more. No thanks ends with
    DECLINED; closing the dialog with Rejected."""

    DECLINED = 2

    def __init__(
        self,
        mw: AnkiQt,
        parent: QWidget | None = None,
        *,
        intro: str | None = None,
        invitation: bool = False,
    ) -> None:
        super().__init__(parent or mw)
        tr = mw.col.tr
        self.scope_boxes: dict[str, QCheckBox] = {}
        self.setWindowTitle(tr.qt_misc_research_title())
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.addWidget(_heading(tr.qt_misc_research_heading()))
        if invitation:
            layout.addWidget(
                _label(f"{intro or ''} {tr.qt_misc_research_invite_body()}".strip())
            )
        else:
            if intro:
                layout.addWidget(_bold(intro))  # wraps (_bold sets word wrap)
            layout.addWidget(_label(tr.qt_misc_research_purpose()))
        layout.addSpacing(4)
        layout.addWidget(
            _bullets(
                tr.qt_misc_research_changes_title(),
                tr.qt_misc_research_change_interval(),
                tr.qt_misc_research_change_instant(),
                tr.qt_misc_research_change_buttons(),
                tr.qt_misc_research_change_cost(),
            )
        )
        layout.addSpacing(4)
        layout.addWidget(_section(tr.qt_misc_research_data_title()))
        layout.addWidget(_label(tr.qt_misc_research_data_record()))
        layout.addWidget(_label(tr.qt_misc_research_data_donations()))
        layout.addSpacing(4)
        layout.addWidget(_rule())
        footer = QHBoxLayout()
        if invitation:
            from .store import Settings

            defaults = Settings()
            layout.addSpacing(4)
            layout.addWidget(_section(tr.qt_misc_research_invite_include()))
            grid = QGridLayout()
            grid.setHorizontalSpacing(12)
            grid.setVerticalSpacing(2)
            for row, (population, kind, on) in enumerate(
                (
                    ("review", tr.qt_misc_research_scope_reviews(), defaults.reviews),
                    ("learn", tr.qt_misc_research_scope_learn(), defaults.learn),
                    ("relearn", tr.qt_misc_research_scope_relearn(), defaults.relearn),
                )
            ):
                box = QCheckBox(kind)
                box.setChecked(on)
                grid.addWidget(box, row, 0)
                share = _note(
                    tr.qt_misc_research_share_rate(
                        percent=_percent(defaults.rate(population))
                    )
                )
                share.setWordWrap(False)
                grid.addWidget(share, row, 1)
                self.scope_boxes[population] = box
            grid.setColumnStretch(2, 1)
            layout.addLayout(grid)
            layout.addWidget(_note(tr.qt_misc_research_scope_help()))
            layout.addSpacing(4)
            layout.addWidget(_label(tr.qt_misc_research_invite_changes()))
            learn_more = QPushButton(tr.qt_misc_research_invite_learn_more())
            qconnect(learn_more.clicked, lambda: DetailsDialog(mw, self).exec())
            footer.addWidget(learn_more)
            buttons = QDialogButtonBox()
            buttons.addButton(
                tr.qt_misc_research_invite_decline(),
                QDialogButtonBox.ButtonRole.RejectRole,
            )
            join = buttons.addButton(
                tr.qt_misc_research_invite_join(),
                QDialogButtonBox.ButtonRole.AcceptRole,
            )
            qconnect(buttons.rejected, lambda: self.done(self.DECLINED))

            def any_chosen() -> None:
                join.setEnabled(any(b.isChecked() for b in self.scope_boxes.values()))

            for box in self.scope_boxes.values():
                qconnect(box.toggled, any_chosen)
        else:
            layout.addWidget(_shares_box(mw, hooks.current_store(mw)))
            layout.addWidget(_label(tr.qt_misc_research_current_help()))
            footer.addWidget(_details_button(mw, self))
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
            join = buttons.addButton(
                tr.qt_misc_research_join(), QDialogButtonBox.ButtonRole.AcceptRole
            )
            qconnect(buttons.rejected, self.reject)
        join.setDefault(True)
        qconnect(buttons.accepted, self.accept)
        footer.addStretch()
        footer.addWidget(buttons)
        layout.addLayout(footer)
        self.setFixedWidth(_em(self, 90))
        _fit_height(self)

    def chosen_scope(self) -> dict:
        "The kinds of answer chosen in the invitation (Settings fields; the shares stay the defaults)."
        return {
            "reviews": self.scope_boxes["review"].isChecked(),
            "learn": self.scope_boxes["learn"].isChecked(),
            "relearn": self.scope_boxes["relearn"].isChecked(),
        }


class ResearchDialog(QDialog):
    """Research settings: what is randomized and at which share, exclusions, statistics, details and leaving.
    Compact; the explanation is in DetailsDialog."""

    def __init__(self, mw: AnkiQt, parent: QWidget | None = None) -> None:
        super().__init__(parent or mw)
        self.mw = mw
        tr = mw.col.tr
        store = hooks.current_store(mw)
        self.setWindowTitle(tr.qt_misc_research_settings_title())
        # per population (pol.POPULATIONS): its opt-in and its rate
        self.scope: dict[str, tuple[QCheckBox, QDoubleSpinBox]] = {}
        self.leave: QPushButton | None = None
        self.exclude: QLineEdit | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(6)
        self.status = _label(_status_text(mw, store))
        layout.addWidget(self.status)
        if store is not None:
            s = store.settings
            layout.addSpacing(10)
            layout.addWidget(_section(tr.qt_misc_research_participation()))
            scope_box = QGridLayout()
            scope_box.setContentsMargins(0, 2, 0, 0)
            scope_box.setHorizontalSpacing(12)
            scope_box.setVerticalSpacing(4)
            for row, (population, label, on) in enumerate(
                (
                    ("review", tr.qt_misc_research_scope_reviews(), s.reviews),
                    ("learn", tr.qt_misc_research_scope_learn(), s.learn),
                    ("relearn", tr.qt_misc_research_scope_relearn(), s.relearn),
                )
            ):
                box = QCheckBox(label)
                box.setChecked(on)
                rate = QDoubleSpinBox()
                rate.setSuffix(" %")
                rate.setDecimals(1)
                rate.setRange(0.5, 100 * pol.MAX_RATE)
                rate.setSingleStep(0.5)
                rate.setValue(round(100 * s.rate(population), 1))
                rate.setAccessibleName(label)
                rate.setFixedWidth(_em(self, 12))
                rate.setEnabled(on)
                qconnect(box.toggled, rate.setEnabled)
                scope_box.addWidget(box, row, 0)
                scope_box.addWidget(rate, row, 1)
                self.scope[population] = (box, rate)
            scope_box.setColumnStretch(2, 1)
            layout.addLayout(scope_box)
            layout.addWidget(_note(tr.qt_misc_research_scope_help()))
            layout.addSpacing(10)
            layout.addWidget(_section(tr.qt_misc_research_exclusions()))
            exclude_row = QHBoxLayout()
            exclude_label = QLabel(tr.qt_misc_research_exclude_label())
            exclude_row.addWidget(exclude_label)
            self.exclude = QLineEdit(store.settings.exclude_search)
            self.exclude.setPlaceholderText("deck:Exams or tag:leech")
            exclude_label.setBuddy(self.exclude)
            exclude_row.addWidget(self.exclude, 1)
            layout.addLayout(exclude_row)
            layout.addWidget(_note(tr.qt_misc_research_exclude_help()))
        layout.addStretch()

        # secondary actions in a row of their own, leaving at its end in the theme's danger colour; then a line, and
        # OK / Cancel on the right
        layout.addSpacing(10)
        actions = QHBoxLayout()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        if store is not None:
            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel
            )
            stats = QPushButton(tr.qt_misc_research_statistics())
            qconnect(stats.clicked, lambda: show_statistics(mw, self))
            actions.addWidget(stats)
        actions.addWidget(_details_button(mw, self))
        actions.addStretch()
        if store is not None:
            from aqt import colors
            from aqt.theme import theme_manager

            self.leave = QPushButton(tr.qt_misc_research_leave())
            self.leave.setFlat(True)
            self.leave.setStyleSheet(
                f"QPushButton {{ color: {theme_manager.var(colors.ACCENT_DANGER)}; padding: 4px 6px; }}"
            )
            self.leave.setToolTip(tr.qt_misc_research_leave_tip())
            qconnect(self.leave.clicked, self.on_leave)
            actions.addWidget(self.leave)
        layout.addLayout(actions)
        layout.addSpacing(4)
        layout.addWidget(_rule())
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(buttons)
        qconnect(buttons.accepted, self.on_ok)
        qconnect(buttons.rejected, self.reject)
        layout.addLayout(footer)
        self.setMinimumWidth(_em(self, 84))
        self.adjustSize()
        # Modal to its own window only, so the Browser and Card Info opened from Statistics stay usable.
        self.setWindowModality(Qt.WindowModality.WindowModal)

    def on_ok(self) -> None:
        store = hooks.current_store(self.mw)
        if store is None or self.exclude is None:
            self.accept()
            return
        s = store.settings
        search = self.exclude.text().strip()
        if search and search != s.exclude_search:
            try:
                self.mw.col.find_cards(f"({search})")
            except Exception as err:
                showWarning(
                    self.mw.col.tr.qt_misc_research_exclude_invalid()
                    + "\n\n"
                    + str(err),
                    parent=self,
                )
                return
        chosen = {
            p: (b.isChecked(), r.value() / 100) for p, (b, r) in self.scope.items()
        }
        new = replace(
            s,
            exclude_search=search,
            reviews=chosen["review"][0],
            q=chosen["review"][1],
            learn=chosen["learn"][0],
            q_learn=chosen["learn"][1],
            relearn=chosen["relearn"][0],
            q_relearn=chosen["relearn"][1],
        )
        if new != s:
            hooks.change_settings(self.mw.col, store, new)
        self.accept()

    def on_leave(self) -> None:
        tr = self.mw.col.tr
        store = hooks.current_store(self.mw)
        if store is None:
            return
        box = QMessageBox(self)
        box.setWindowTitle(tr.qt_misc_research_leave_title())
        box.setText(tr.qt_misc_research_leave_body())
        box.setInformativeText(
            tr.qt_misc_research_leave_effects()
            + "\n\n"
            + tr.qt_misc_research_delete_help()
        )
        delete = box.addButton(
            tr.qt_misc_research_delete(), QMessageBox.ButtonRole.DestructiveRole
        )
        keep = box.addButton(
            tr.qt_misc_research_leave_keep(), QMessageBox.ButtonRole.AcceptRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked not in (delete, keep):
            return
        hooks.leave(self.mw.col, store, clicked is delete)
        tooltip(tr.qt_misc_research_status_off(), parent=self.mw)
        self.accept()


def ask_consent(mw: AnkiQt) -> None:
    """Ask a participant who consented to other terms to consent to the current ones. Declining pauses
    participation."""
    tr = mw.col.tr
    store = hooks.current_store(mw)
    if store is None or not store.settings.enabled or store.consent_current():
        return
    dialog = ConsentDialog(mw, intro=tr.qt_misc_research_reconsent_intro())
    if dialog.exec() == QDialog.DialogCode.Accepted:
        new = replace(store.settings, consent_version=CONSENT_VERSION)
    else:
        new = replace(store.settings, enabled=False)
        tooltip(tr.qt_misc_research_synced_consent_paused(), parent=mw)
    hooks.change_settings(mw.col, store, new)


def join(mw: AnkiQt, parent: QWidget | None = None, scope: dict | None = None) -> bool:
    """Take part with the current consent. `scope`: the kinds of answer to randomize (the stored or default choice
    otherwise). Used by Sharing preferences and the invitation. False if the history cannot be kept here."""
    store = hooks.current_store(mw, create=True)
    if store is None:
        showWarning(mw.col.tr.qt_misc_research_unavailable(), parent=parent or mw)
        return False
    s = store.settings
    if s.enabled and store.consent_current():
        return True
    hooks.change_settings(
        mw.col,
        store,
        replace(s, enabled=True, consent_version=CONSENT_VERSION, **(scope or {})),
    )
    return True


def _campaign_donor(mw: AnkiQt) -> bool:
    """Whether a campaign donation has completed: recorded in the collection (any device, from this version), or
    on this profile before it: monthly uploads on (set only once an upload succeeded) or the last donated review.
    The campaign ID is not enough: it is created when an upload starts, so a cancelled or failed one leaves it."""
    from aqt.donation_campaign import AUTO_UPLOAD, DONATED
    from aqt.donation_sharing import LAST_REVIEW

    profile = mw.pm.profile
    return bool(
        mw.col.get_config(DONATED, None)
        or profile.get(AUTO_UPLOAD) is True
        or profile.get(LAST_REVIEW)
    )


def invitation_due(mw: AnkiQt) -> bool:
    """Whether to invite this profile: a campaign donor who has never taken part (no history here, no settings in the
    collection) and has never answered the invitation, on any device whose answer has synced. Reads only."""
    from . import synced

    col = getattr(mw, "col", None)
    if col is None or mw.pm.profile is None or getattr(mw, "safeMode", False):
        return False
    if hooks.profile_folder(mw) is None:
        return False
    try:
        return (
            col.get_config(synced.INVITATION_KEY, None) is None
            and _campaign_donor(mw)
            and synced.collection_settings(col) is None
            and hooks.current_store(mw) is None
        )
    except Exception:
        logger.exception("randomized review invitation check failed")
        return False


def campaign_prompt_due(mw: AnkiQt) -> bool:
    """Whether the campaign's own reminder is due at this startup: its dialog comes first, and the invitation
    waits for a later startup (or follows the donation), so the two never stack."""
    from anki.utils import int_time
    from aqt.donation_campaign import AUTO_UPLOAD, REMINDER

    profile = mw.pm.profile
    due = profile.get(REMINDER, 0)
    return (
        profile.get(AUTO_UPLOAD) is not True and due is not None and due <= int_time()
    )


def _quiet(mw: AnkiQt) -> bool:
    "The deck browser is showing and nothing else is: no sync or other progress, no other dialog."
    from aqt.qt import QApplication

    return (
        getattr(mw, "state", None) == "deckBrowser"
        and mw.isEnabled()
        and not getattr(mw, "_unload_profile_and_exit_pending", False)
        and not mw.progress.busy()
        and QApplication.activeModalWidget() is None
    )


def invite(mw: AnkiQt, *, after_donation: bool = False) -> bool:
    """Show the one-time invitation if it is due (see invitation_due) and the moment is quiet; True if shown.
    After a donation it takes the place of the thanks message. Opt in joins (join()); No thanks or closing the
    dialog changes nothing. The answer is kept in the collection, so it syncs and the invitation is not shown again
    on any device; an opt-in that fails (no history possible here) is not kept."""
    from . import synced

    if not invitation_due(mw) or not hooks.synced_this_session(mw):
        return False
    if not (after_donation or _quiet(mw)):
        return False
    tr = mw.col.tr
    col, profile = mw.col, mw.pm.profile
    dialog = ConsentDialog(
        mw,
        intro=tr.qt_misc_research_invite_after_donation()
        if after_donation
        else tr.qt_misc_research_invite_intro(),
        invitation=True,
    )
    result = dialog.exec()
    if mw.pm.profile is not profile or getattr(mw, "col", None) is not col:
        return True
    if result == QDialog.DialogCode.Accepted:
        if not join(mw, mw, dialog.chosen_scope()):
            return True
        decision = "joined"
        tooltip(tr.qt_misc_research_invite_joined(), period=6000, parent=mw)
    else:
        decision = "declined" if result == ConsentDialog.DECLINED else "dismissed"
    col.set_config(
        synced.INVITATION_KEY,
        {"decision": decision, "at_ms": now_ms(), "after_donation": after_donation},
    )
    return True


class SharingSection(QWidget):
    """The research part of Sharing preferences. Changes apply when the preferences are saved (save()); taking
    part first shows the full explanation and asks for consent."""

    def __init__(self, mw: AnkiQt, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.mw = mw
        self.consented = False
        tr = mw.col.tr
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(_section(tr.qt_misc_research_section()))
        self.help = _note("")
        layout.addWidget(self.help)
        layout.addSpacing(2)
        row = QHBoxLayout()
        self.take_part = QCheckBox(tr.qt_misc_research_enable())
        self.settings = QPushButton(tr.qt_misc_research_settings())
        row.addWidget(self.take_part)
        row.addStretch()
        row.addWidget(self.settings)
        layout.addLayout(row)
        self.status = _note("")
        indent = self.take_part.style().pixelMetric(
            QStyle.PixelMetric.PM_IndicatorWidth
        ) + self.take_part.style().pixelMetric(
            QStyle.PixelMetric.PM_CheckBoxLabelSpacing
        )
        self.status.setIndent(indent)
        layout.addWidget(self.status)
        qconnect(self.take_part.toggled, self.on_take_part)
        qconnect(self.settings.clicked, self.on_settings)
        self.refresh()

    def refresh(self) -> None:
        tr = self.mw.col.tr
        store = hooks.current_store(self.mw)
        s = store.settings if store is not None else None
        self.help.setText(tr.qt_misc_research_section_help())
        self.take_part.blockSignals(True)
        self.take_part.setChecked(bool(s and s.enabled))
        self.take_part.blockSignals(False)
        self.status.setText(_status_text(self.mw, store) if store is not None else "")
        self.status.setVisible(store is not None)

    def on_take_part(self, checked: bool) -> None:
        tr = self.mw.col.tr
        store = hooks.current_store(self.mw)
        joining = checked and not (store is not None and store.settings.enabled)
        if joining and not self.consented:
            if hooks.profile_folder(self.mw) is None:
                showWarning(tr.qt_misc_research_unavailable(), parent=self)
                self.consented = False
            else:
                self.consented = (
                    ConsentDialog(self.mw, self).exec() == QDialog.DialogCode.Accepted
                )
            if not self.consented:
                self.take_part.blockSignals(True)
                self.take_part.setChecked(False)
                self.take_part.blockSignals(False)

    def on_settings(self) -> None:
        ResearchDialog(self.mw, self).exec()
        self.consented = False
        self.refresh()

    def save(self) -> None:
        """Apply the section. Nothing is created unless the user takes part; unticking pauses."""
        if self.take_part.isChecked():
            join(self.mw, self)
            return
        store = hooks.current_store(self.mw)
        if store is None or not store.settings.enabled:
            return
        if getattr(self.mw, "col", None) is not None:
            hooks.change_settings(
                self.mw.col, store, replace(store.settings, enabled=False)
            )


def show_statistics(mw: AnkiQt, parent: QWidget | None = None) -> StatisticsDialog:
    """Open the history as a window of its own (not modal), so the Browser and Card Info can be used with it."""
    dialog = StatisticsDialog(mw, parent)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.show()
    return dialog


STATUSES = ("randomized", "pending", "completed", "cancelled", "ended")
POPULATION_ORDER = ("review", "learn", "relearn")
# the list's column layout (saved when the window closes); the key changed with the columns
_HEADER_KEY = "researchReviewList"


def _status(e: history.Entry) -> str:
    if e.record.cancelled_ms is not None:
        return "cancelled"
    return e.outcome.status


class StatisticsDialog(QDialog):
    """The history of randomized reviews from every device: counts by kind of answer and status, each opening its
    cards in the Browser, and the list of randomized reviews, each opening its Card Info."""

    def __init__(self, mw: AnkiQt, parent: QWidget | None = None) -> None:
        super().__init__(parent or mw)
        from aqt import gui_hooks

        self.mw = mw
        self.setWindowTitle(mw.col.tr.qt_misc_research_stats_title())
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(14, 12, 14, 12)
        self.content: QWidget | None = None
        self.tree: QTreeWidget | None = None
        self.stale = False
        self.refresh()
        _restore_geometry(self, "researchStatistics", (_em(self, 150), _em(self, 100)))
        qconnect(self.finished, self._save_layout)
        # answers, cancellations, undo and syncs change the history: shown again when this window is next used
        gui_hooks.operation_did_execute.append(self._changed)
        gui_hooks.sync_did_finish.append(self._changed)
        qconnect(self.finished, self._unhook)

    def _save_layout(self, *_: Any) -> None:
        _save_geometry(self, "researchStatistics")
        if self.tree is not None:
            _save_header(self.tree, _HEADER_KEY)

    def _unhook(self, *_: Any) -> None:
        from aqt import gui_hooks

        gui_hooks.operation_did_execute.remove(self._changed)
        gui_hooks.sync_did_finish.remove(self._changed)

    def _changed(self, *_: Any) -> None:
        self.stale = True
        try:
            if self.isVisible() and self.isActiveWindow():
                QTimer.singleShot(0, self._refresh_if_stale)
        except RuntimeError:  # already deleted
            self._unhook()

    def _refresh_if_stale(self) -> None:
        if self.stale:
            self.refresh()

    def changeEvent(self, event: QEvent | None) -> None:
        super().changeEvent(event)
        if (
            event is not None
            and event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
        ):
            self._refresh_if_stale()

    def refresh(self) -> None:
        self.stale = False
        tr = self.mw.col.tr
        if self.tree is not None:
            _save_header(self.tree, _HEADER_KEY)
        if self.content is not None:
            self.body.removeWidget(self.content)
            self.content.deleteLater()
        self.content = page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)
        v.addWidget(_label(tr.qt_misc_research_stats_intro()))
        try:
            self.entries = history.entries(self.mw.col, hooks.current_store(self.mw))
        except Exception:
            logger.exception("randomized review history could not be read")
            self.entries = []
        self.tree = None
        if not self.entries:
            v.addWidget(_label(tr.qt_misc_research_stats_none()))
            v.addStretch()
        else:
            v.addWidget(self._counts_table())
            v.addWidget(_label(tr.qt_misc_research_stats_click_hint()))
            v.addSpacing(6)
            v.addWidget(_section(tr.qt_misc_research_stats_list()))
            self.tree = self._reviews_list()
            v.addWidget(self.tree, 1)
            v.addWidget(_label(tr.qt_misc_research_stats_list_help()))
            row = QHBoxLayout()
            row.addStretch()
            for text, slot in (
                (tr.qt_misc_research_stats_card_info(), self.card_info),
                (tr.qt_misc_research_stats_browse(), self.browse_selected),
            ):
                button = QPushButton(text)
                qconnect(button.clicked, slot)
                row.addWidget(button)
            v.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        qconnect(buttons.rejected, self.reject)
        v.addWidget(buttons)
        self.body.addWidget(page)

    def _counts_table(self) -> QFrame:
        tr = self.mw.col.tr
        names = {
            "randomized": tr.qt_misc_research_stats_randomized(),
            "pending": tr.qt_misc_research_stats_pending(),
            "completed": tr.qt_misc_research_stats_completed(),
            "cancelled": tr.qt_misc_research_stats_cancelled(),
            "ended": tr.qt_misc_research_stats_ended(),
        }
        cards: dict[tuple[str, str], list[int]] = {}
        for e in self.entries:
            for population in (e.record.population, "*"):
                for status in ("randomized", _status(e)):
                    cards.setdefault((population, status), []).append(e.record.cid)
        frame = QFrame()
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        grid = QGridLayout(frame)
        grid.setContentsMargins(12, 8, 12, 8)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        grid.addWidget(
            _cell(tr.qt_misc_research_stats_kind(), bold=True, left=True), 0, 0
        )
        for column, status in enumerate(STATUSES, start=1):
            grid.addWidget(_cell(names[status], bold=True), 0, column)
        grid.addWidget(_rule(), 1, 0, 1, len(STATUSES) + 1)
        row = 2
        for population, name in (
            ("review", tr.qt_misc_research_scope_reviews()),
            ("learn", tr.qt_misc_research_scope_learn()),
            ("relearn", tr.qt_misc_research_scope_relearn()),
            ("*", tr.qt_misc_research_stats_total()),
        ):
            total = population == "*"
            if total:
                grid.addWidget(_rule(), row, 0, 1, len(STATUSES) + 1)
                row += 1
            grid.addWidget(_cell(name, bold=total, left=True), row, 0)
            for column, status in enumerate(STATUSES, start=1):
                grid.addWidget(
                    self._count(cards.get((population, status), []), total), row, column
                )
            row += 1
        grid.setColumnStretch(0, 1)
        return frame

    def _count(self, cids: list[int], bold: bool) -> QLabel:
        """A count of answers; a link to their cards in the Browser when there are any."""
        n = len(cids)
        text = f"<b>{n}</b>" if bold else str(n)
        if not n:
            return _cell(text)
        label = _cell(f'<a href="#">{text}</a>')
        unique = sorted(set(cids))
        label.setToolTip(
            self.mw.col.tr.qt_misc_research_stats_show_cards(count=n, cards=len(unique))
        )
        label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        qconnect(label.linkActivated, lambda _: self.browse(unique))
        return label

    def _reviews_list(self) -> QTreeWidget:
        tr = self.mw.col.tr
        tree = QTreeWidget()
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.setUniformRowHeights(True)
        tree.setHeaderLabels(
            [
                tr.qt_misc_research_stats_date(),
                tr.qt_misc_research_stats_card(),
                tr.qt_misc_research_stats_kind(),
                tr.qt_misc_research_stats_answer(),
                tr.qt_misc_research_stats_target_column(),
                tr.qt_misc_research_stats_interval_column(),
                tr.qt_misc_research_stats_factor(),
                tr.qt_misc_research_stats_status(),
                tr.qt_misc_research_stats_next(),
            ]
        )
        head = tree.headerItem()
        if head is not None:
            for column, help in (
                (4, tr.qt_misc_research_stats_target_help()),
                (5, tr.qt_misc_research_stats_interval_help()),
                (6, tr.qt_misc_research_stats_factor_help()),
            ):
                head.setToolTip(column, help)
        # a little more room than the font's line height, at any display scaling
        row_height = round(tree.fontMetrics().height() * 1.7)
        names = {
            "pending": tr.qt_misc_research_stats_pending(),
            "completed": tr.qt_misc_research_stats_completed(),
            "cancelled": tr.qt_misc_research_stats_cancelled(),
            "ended": tr.qt_misc_research_stats_ended(),
        }
        texts = self._card_texts({e.record.cid for e in self.entries})
        for e in self.entries:
            r, o = e.record, e.outcome
            hidden = hooks._question_showing(
                r.cid
            )  # never reveal it while the question shows
            if r.base_target is not None and not hidden:
                target = (
                    f"{adapters.target_text(r.base_target)} → "
                    f"{adapters.target_text(pol.instant_target(r.base_target, r.m))}"
                )
            else:
                target = "–"
            interval = (
                "–"
                if hidden
                else tr.qt_misc_research_stats_days(
                    days_start=r.base_ivl, days_end=r.assigned_ivl
                )
            )
            factor = "–" if hidden else f"×{r.m:.2f}"
            if o.status == "completed" and o.days is not None:
                following = tr.qt_misc_research_stats_outcome_done(
                    grade=history.grade_text(self.mw.col, o.grade), days=round(o.days)
                )
                following_key: Any = o.days
            else:
                following, following_key = "–", float("inf")
            status = _status(e)
            card = texts.get(r.cid, tr.qt_misc_research_stats_deleted())
            cells = (
                (hooks._date(r.rid), r.rid),
                (card, card.casefold()),
                (
                    history.kind_text(self.mw.col, r.population),
                    POPULATION_ORDER.index(r.population)
                    if r.population in POPULATION_ORDER
                    else len(POPULATION_ORDER),
                ),
                (history.grade_text(self.mw.col, r.grade), r.grade),
                (target, r.base_target if r.base_target is not None else -1),
                (interval, r.base_ivl),
                (factor, -1.0 if hidden else r.m),
                (names[status], STATUSES.index(status)),
                (following, following_key),
            )
            item = _SortableItem([text for text, _ in cells])
            for column, (_, key) in enumerate(cells):
                item.setData(column, _SORT_ROLE, key)
            item.setData(0, Qt.ItemDataRole.UserRole, r.cid)
            # the hint sets the row's height; its width must still fit the date (resizeColumnToContents uses it)
            item.setSizeHint(
                0,
                QSize(tree.fontMetrics().horizontalAdvance(item.text(0)), row_height),
            )
            tree.addTopLevelItem(item)
        header = tree.header()
        header.setSectionsMovable(True)
        # columns fit their contents; space left over stays at the right instead of widening the last column
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        pad = _em(self, 2)
        for column in range(tree.columnCount()):
            tree.resizeColumnToContents(column)
            tree.setColumnWidth(column, tree.columnWidth(column) + pad)
        tree.setColumnWidth(1, min(tree.columnWidth(1), _em(self, 24)))
        tree.setSortingEnabled(True)
        tree.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        _restore_header(tree, _HEADER_KEY)
        qconnect(tree.itemDoubleClicked, lambda item, _: self.card_info())
        if tree.topLevelItemCount():
            tree.setCurrentItem(tree.topLevelItem(0))
        return tree

    def _card_texts(self, cids: set[int]) -> dict[int, str]:
        texts: dict[int, str] = {}
        ordered = sorted(cids)
        for i in range(0, len(ordered), 500):
            chunk = ",".join(str(c) for c in ordered[i : i + 500])
            for cid, sfld in self.mw.col.db.all(
                f"select c.id, n.sfld from cards c join notes n on n.id = c.nid where c.id in ({chunk})"
            ):
                texts[int(cid)] = self.mw.col._backend.html_to_text_line(
                    text=str(sfld), preserve_media_filenames=True
                )[:80]
        return texts

    def selected_card(self) -> int | None:
        item = self.tree.currentItem() if self.tree is not None else None
        return int(item.data(0, Qt.ItemDataRole.UserRole)) if item is not None else None

    def card_info(self) -> None:
        cid = self.selected_card()
        if cid is None:
            return
        try:
            card = self.mw.col.get_card(cid)  # type: ignore[arg-type]
        except Exception:
            tooltip(self.mw.col.tr.qt_misc_research_stats_deleted(), parent=self)
            return
        from aqt.browser.card_info import CardInfoDialog

        CardInfoDialog(parent=self, mw=self.mw, card=card)

    def browse_selected(self) -> None:
        cid = self.selected_card()
        if cid is not None:
            self.browse([cid])

    def browse(self, cids: list[int]) -> None:
        import aqt

        from .browser import search_for_cards

        search = search_for_cards(cids)
        if search is not None:
            aqt.dialogs.open("Browser", self.mw, search=(search,))


_SORT_ROLE = Qt.ItemDataRole.UserRole + 1


class _SortableItem(QTreeWidgetItem):
    "Sorts by each column's key (_SORT_ROLE), so dates, intervals and statuses sort by value, not by text."

    def __lt__(self, other: QTreeWidgetItem) -> bool:
        tree = self.treeWidget()
        column = tree.sortColumn() if tree is not None else 0
        a, b = self.data(column, _SORT_ROLE), other.data(column, _SORT_ROLE)
        if a is None or b is None:
            return super().__lt__(other)
        try:
            return bool(a < b)
        except TypeError:
            return str(a) < str(b)


def _rule() -> QFrame:
    "A thin horizontal line in the theme's subtle border colour."
    from aqt import colors
    from aqt.theme import theme_manager

    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setStyleSheet(f"color: {theme_manager.var(colors.BORDER_SUBTLE)}")
    return line


def _profile_ready() -> bool:
    import aqt

    return getattr(getattr(aqt.mw, "pm", None), "profile", None) is not None


def _restore_geometry(widget: QWidget, key: str, default: tuple[int, int]) -> None:
    "Anki's saved window size and place (restoreGeom), or `default`."
    if _profile_ready():
        from aqt.utils import restoreGeom

        restoreGeom(widget, key, default_size=default)
    else:
        widget.resize(*default)


def _save_geometry(widget: QWidget, key: str) -> None:
    if _profile_ready():
        from aqt.utils import saveGeom

        saveGeom(widget, key)


def _restore_header(tree: QTreeWidget, key: str) -> None:
    if _profile_ready():
        from aqt.utils import restoreHeader

        restoreHeader(tree.header(), key)


def _save_header(tree: QTreeWidget, key: str) -> None:
    if _profile_ready():
        from aqt.utils import saveHeader

        saveHeader(tree.header(), key)


def _cell(text: str, bold: bool = False, left: bool = False) -> QLabel:
    label = _bold(text) if bold else QLabel(text)
    label.setAlignment(
        (Qt.AlignmentFlag.AlignLeft if left else Qt.AlignmentFlag.AlignRight)
        | Qt.AlignmentFlag.AlignVCenter
    )
    return label
