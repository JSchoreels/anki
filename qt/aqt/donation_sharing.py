# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypedDict

from aqt.qt import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    Qt,
    QVBoxLayout,
    QWidget,
    qconnect,
    sip,
)

if TYPE_CHECKING:
    from concurrent.futures import Future

    from anki.collection import Collection
    from anki.decks import DeckNameId
    from anki.import_export_pb2 import CampaignReviewCounts
    from aqt.main import AnkiQt

SHARING = "donationCampaignSharing"
SHARED_DECKS = "donationCampaignDeckIds"
LAST_REVIEW = "donationCampaignLastReview"


class NotetypeChoice(TypedDict):
    include: bool


Sharing = dict[str, NotetypeChoice]


def current_choices(
    models: list[dict[str, Any]], saved: dict[str, dict[str, Any]] | None
) -> Sharing:
    # New note types start unchecked once the user has saved a selection.
    # Saved types without "include" predate that key and were shared, so they
    # stay included. Field and template keys from older builds are ignored:
    # uploads never include card text or layouts.
    choices: Sharing = {}
    for model in models:
        mid = str(model["id"])
        if saved is None:
            include = True
        elif (remembered := saved.get(mid)) is None:
            include = False
        else:
            include = bool(remembered.get("include", True))
        choices[mid] = {"include": include}
    return choices


def save_sharing(
    profile: dict[str, Any],
    models: list[dict[str, Any]],
    decks: Sequence[DeckNameId],
    choices: Sharing,
    deck_ids: set[int],
) -> None:
    """Store the choices. A changed selection resets the upload checkpoint:
    newly shared history can be older than the last uploaded review."""
    previous = (
        current_choices(models, profile.get(SHARING)),
        current_deck_ids(decks, profile.get(SHARED_DECKS)),
    )
    if (choices, deck_ids) != previous:
        profile.pop(LAST_REVIEW, None)
    profile[SHARED_DECKS] = sorted(deck_ids)
    profile[SHARING] = choices


def current_deck_ids(decks: Sequence[DeckNameId], saved: list[int] | None) -> set[int]:
    available = {deck.id for deck in decks}
    return available if saved is None else available.intersection(saved)


def describe_sharing(col: Collection, profile: dict[str, Any]) -> str:
    decks = col.decks.all_names_and_ids(include_filtered=False)
    selected_decks = current_deck_ids(decks, profile.get(SHARED_DECKS))
    models = col.models.all()
    choices = current_choices(models, profile.get(SHARING))
    included = sum(choice["include"] for choice in choices.values())
    if not included or not selected_decks:
        return col.tr.qt_misc_campaign_sharing_empty()
    return (
        col.tr.qt_misc_campaign_deck_count(
            selected=len(selected_decks), total=len(decks)
        )
        + " "
        + col.tr.qt_misc_campaign_notetype_count(selected=included, total=len(models))
    )


def export_campaign(
    col: Collection,
    path: str,
    choices: Sharing,
    deck_ids: list[int],
    collection_id: str,
) -> None:
    col.export_campaign_package(
        out_path=path,
        notetype_ids=[int(mid) for mid, choice in choices.items() if choice["include"]],
        home_deck_ids=deck_ids,
        collection_id=collection_id,
    )


class SharingDialog(QDialog):
    def __init__(self, mw: AnkiQt, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # Modal to the window it was opened from only, so windows opened from it (research statistics: the
        # Browser, Card Info) stay usable.
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.mw = mw
        self.profile = mw.pm.profile
        self.trs = mw.col.tr
        self.models = sorted(mw.col.models.all(), key=lambda m: m["name"].casefold())
        self.choices = current_choices(self.models, self.profile.get(SHARING))
        self.setWindowTitle(self.trs.qt_misc_campaign_preferences())
        self.resize(640, 480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(14)
        columns = QHBoxLayout()
        columns.setSpacing(18)
        layout.addLayout(columns, 1)

        def column(label: str, widget: QListWidget) -> tuple[QPushButton, QPushButton]:
            box = QVBoxLayout()
            box.setSpacing(8)
            columns.addLayout(box, 1)
            box.addWidget(QLabel(label))
            widget.setAccessibleName(label)
            box.addWidget(widget)
            buttons = QHBoxLayout()
            box.addLayout(buttons)
            return (
                self._button(self.trs.qt_misc_campaign_include_all(), label, buttons),
                self._button(self.trs.qt_misc_campaign_exclude_all(), label, buttons),
            )

        decks = self.deck_list = mw.col.decks.all_names_and_ids(include_filtered=False)
        selected_decks = current_deck_ids(decks, self.profile.get(SHARED_DECKS))
        self.review_groups: Sequence[CampaignReviewCounts.Group] | None = None
        self.decks = QListWidget()
        for deck in decks:
            entry = QListWidgetItem(deck.name)
            entry.setData(Qt.ItemDataRole.UserRole, deck.id)
            entry.setCheckState(self._state(deck.id in selected_decks))
            self.decks.addItem(entry)
        include_decks, exclude_decks = column(self.trs.actions_decks(), self.decks)
        self.types = QListWidget()
        for model in self.models:
            entry = QListWidgetItem(model["name"])
            entry.setFlags(entry.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            entry.setCheckState(self._state(self.choices[str(model["id"])]["include"]))
            self.types.addItem(entry)
        self.include_types, self.exclude_types = column(
            self.trs.qt_misc_campaign_note_types(), self.types
        )

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(divider)
        self.reviews = QLabel(self.trs.qt_misc_campaign_counting_reviews())
        layout.addWidget(self.reviews)
        footer = QLabel(self.trs.qt_misc_campaign_saved())
        footer.setWordWrap(True)
        layout.addWidget(footer)
        from aqt.research.ui import SharingSection

        research_divider = QFrame()
        research_divider.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(research_divider)
        self.research = SharingSection(mw, self)
        layout.addWidget(self.research)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        save = buttons.addButton(
            self.trs.qt_misc_campaign_save(), QDialogButtonBox.ButtonRole.AcceptRole
        )
        save.setDefault(True)
        layout.addWidget(buttons)
        qconnect(buttons.accepted, self.accept)
        qconnect(buttons.rejected, self.reject)
        qconnect(include_decks.clicked, lambda: self.set_all_decks(True))
        qconnect(exclude_decks.clicked, lambda: self.set_all_decks(False))
        qconnect(self.decks.itemChanged, self.update_review_count)
        qconnect(self.types.itemChanged, self.toggle_type)
        qconnect(self.include_types.clicked, lambda: self.set_all_types(True))
        qconnect(self.exclude_types.clicked, lambda: self.set_all_types(False))
        self.decks.setFocus()
        mw.taskman.run_in_background(
            mw.col._backend.get_campaign_review_counts, self.on_review_counts
        )

    def on_review_counts(
        self, future: Future[Sequence[CampaignReviewCounts.Group]]
    ) -> None:
        if not sip.isdeleted(self):
            self.review_groups = future.result()
            self.update_review_count()

    @staticmethod
    def _state(checked: bool) -> Qt.CheckState:
        return Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked

    def _button(self, text: str, target: str, layout: QHBoxLayout) -> QPushButton:
        button = QPushButton(text)
        button.setAccessibleName(f"{text}: {target}")
        button.setAutoDefault(False)
        layout.addWidget(button)
        return button

    def update_review_count(self) -> None:
        if self.review_groups is None:
            return
        selected_decks = self.checked_deck_ids()
        selected_types = {
            int(mid) for mid, choice in self.choices.items() if choice["include"]
        }
        total = sum(
            group.reviews
            for group in self.review_groups
            if group.home_deck_id in selected_decks
            and group.notetype_id in selected_types
        )
        self.reviews.setText(self.trs.qt_misc_campaign_reviews_included(count=total))

    def checked_deck_ids(self) -> set[int]:
        return {
            item.data(Qt.ItemDataRole.UserRole)
            for row in range(self.decks.count())
            if (item := self.decks.item(row)).checkState() == Qt.CheckState.Checked
        }

    def set_all_decks(self, checked: bool) -> None:
        self.decks.blockSignals(True)
        for row in range(self.decks.count()):
            self.decks.item(row).setCheckState(self._state(checked))
        self.decks.blockSignals(False)
        self.update_review_count()

    def toggle_type(self, item: QListWidgetItem) -> None:
        model = self.models[self.types.row(item)]
        self.choices[str(model["id"])]["include"] = (
            item.checkState() == Qt.CheckState.Checked
        )
        self.update_review_count()

    def set_all_types(self, include: bool) -> None:
        self.types.blockSignals(True)
        for row in range(self.types.count()):
            self.choices[str(self.models[row]["id"])]["include"] = include
            self.types.item(row).setCheckState(self._state(include))
        self.types.blockSignals(False)
        self.update_review_count()

    def accept(self) -> None:
        if self.mw.pm.profile is self.profile:
            save_sharing(
                self.profile,
                self.models,
                self.deck_list,
                self.choices,
                self.checked_deck_ids(),
            )
            self.mw.pm.save()
            self.research.save()
        super().accept()
