# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""The randomized review interface: the section in Sharing preferences (consent, taking part only on save, pausing),
Research settings (shares, exclusions, leaving), the Browser menu, the history window, and the one-time invitation
for campaign donors."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

pytest.importorskip("aqt.qt")

from anki.collection import Collection  # noqa: E402
from aqt.qt import (  # noqa: E402
    QApplication,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    Qt,
    QWidget,
)
from aqt.research import history, hooks, synced, ui  # noqa: E402
from aqt.research import policy as pol  # noqa: E402
from aqt.research.store import CONSENT_VERSION, store_path  # noqa: E402
from tests.test_research import answer, review_card  # noqa: E402


@pytest.fixture
def mw(tmp_path, monkeypatch):
    """A main window with a profile folder on disk and no history yet."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    window: Any = QWidget()
    window.col = Collection(str(tmp_path / "collection.anki2"))
    window.col.set_config("fsrs", True)
    window.pm = SimpleNamespace(
        profile={}, save=Mock(), profileFolder=lambda: str(tmp_path)
    )
    window.taskman = SimpleNamespace(run_in_background=lambda task, done: None)
    hooks.close_store()
    monkeypatch.setattr(hooks, "_mw", None)
    yield window
    hooks.close_store()
    window.col.close()
    window.close()
    app.processEvents()


@pytest.fixture
def consent(monkeypatch):
    """Answer the consent dialog; records whether it was shown."""
    shown: list[bool] = []
    answer_ = {"accept": True}

    def exec_(dialog):
        shown.append(True)
        return (
            QDialog.DialogCode.Accepted
            if answer_["accept"]
            else QDialog.DialogCode.Rejected
        )

    monkeypatch.setattr(ui.ConsentDialog, "exec", exec_)
    return SimpleNamespace(shown=shown, answer=answer_)


def enrolled(mw, consent) -> None:
    section = ui.SharingSection(mw)
    section.take_part.setChecked(True)
    section.save()


def _plain(text: str) -> str:
    return text.replace("\u2068", "").replace("\u2069", "")


def _texts(widget: Any) -> str:
    return " ".join(_plain(label.text()) for label in widget.findChildren(QLabel))


def _clipped(dialog: QWidget) -> list[str]:
    """Labels wider than the dialog that cannot wrap."""
    dialog.adjustSize()
    return [
        label.text()
        for label in dialog.findChildren(QLabel)
        if not label.wordWrap() and label.sizeHint().width() > dialog.width()
    ]


def randomized(mw, n: int) -> list[int]:
    """n cards answered with a randomized interval on this device."""
    store = hooks.current_store(mw)
    store.settings.q = 1.0  # in memory only: every eligible answer
    cids = [review_card(mw.col, ivl=30) for _ in range(n)]
    for cid in cids:
        assert answer(mw.col, store, cid)[2] is not None
    hooks.refresh(mw.col, scan=True)
    return cids


# Sharing preferences and Research settings


def test_taking_part_needs_consent_and_applies_only_on_save(mw, tmp_path, consent):
    section = ui.SharingSection(mw)
    assert not section.take_part.isChecked()
    section.take_part.setChecked(True)
    assert consent.shown == [True]
    assert hooks.current_store(mw) is None  # nothing before the preferences are saved
    section.save()
    store = hooks.current_store(mw)
    assert store is not None and store.path == store_path(str(tmp_path))
    s = store.settings
    assert (s.enabled, s.consent_version) == (True, CONSENT_VERSION)
    assert synced.collection_settings(mw.col).enabled  # shared with the other devices


def test_declining_consent_unticks_and_creates_nothing(mw, consent):
    consent.answer["accept"] = False
    section = ui.SharingSection(mw)
    section.take_part.setChecked(True)
    assert consent.shown == [True] and not section.take_part.isChecked()
    section.save()
    assert hooks.current_store(mw) is None
    assert synced.collection_settings(mw.col) is None


def test_unticking_pauses_and_keeps_the_history(mw, consent):
    enrolled(mw, consent)
    (cid,) = randomized(mw, 1)
    section = ui.SharingSection(mw)  # reopened: shows the saved state
    assert section.take_part.isChecked()
    assert "Participating · 1 randomized · 1 pending" in _plain(section.status.text())
    section.take_part.setChecked(False)
    section.save()
    store = hooks.current_store(mw)
    assert not store.settings.enabled and len(store.rows()) == 1
    assert [r.cid for r in history.records(mw.col, store)] == [cid]
    # resuming asks again
    section.take_part.setChecked(True)
    assert len(consent.shown) == 2


def test_the_sharing_dialog_shows_the_section_and_cancel_changes_nothing(mw, consent):
    from aqt.donation_sharing import SharingDialog

    dialog = SharingDialog(mw, mw)
    dialog.research.take_part.setChecked(True)
    dialog.reject()
    assert hooks.current_store(mw) is None
    dialog = SharingDialog(mw, mw)
    dialog.research.take_part.setChecked(True)
    buttons = dialog.findChild(QDialogButtonBox).buttons()
    next(b for b in buttons if b.text() == "Save preferences").click()
    assert hooks.current_store(mw).settings.enabled


def test_without_a_profile_folder_taking_part_is_refused(mw, consent, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(
        ui, "showWarning", lambda text, parent=None: warnings.append(text)
    )
    mw.pm.profileFolder = Mock(side_effect=RuntimeError("no folder"))
    section = ui.SharingSection(mw)
    section.take_part.setChecked(True)
    assert warnings and consent.shown == [] and not section.take_part.isChecked()


def test_research_settings_change_the_shares_and_kinds(mw, consent):
    enrolled(mw, consent)
    dialog = ui.ResearchDialog(mw)
    assert set(dialog.scope) == {"review", "learn", "relearn"}
    box, rate = dialog.scope["review"]
    assert box.isChecked() and rate.isEnabled()
    assert rate.maximum() == pytest.approx(100 * pol.MAX_RATE)
    rate.setValue(5.0)
    box, rate = dialog.scope["learn"]
    assert not box.isChecked() and not rate.isEnabled()  # off unless turned on
    box.setChecked(True)
    assert rate.isEnabled() and rate.value() == pytest.approx(2.0)
    rate.setValue(3.0)
    dialog.on_ok()
    s = hooks.current_store(mw).settings
    assert s.q == pytest.approx(0.05) and s.enabled
    assert s.learn and s.q_learn == pytest.approx(0.03) and not s.relearn
    assert synced.collection_settings(mw.col).q == pytest.approx(0.05)
    shares = [
        (_plain(k), _plain(v)) for k, v in ui._shares(mw, hooks.current_store(mw))
    ]
    assert shares == [
        ("Reviews", "5%"),
        ("Newly learned cards", "3%"),
        ("Relearned cards", "Off"),
    ]


def test_research_settings_validate_and_save_the_exclusion_search(
    mw, consent, monkeypatch
):
    warnings: list[str] = []
    monkeypatch.setattr(
        ui, "showWarning", lambda text, parent=None: warnings.append(text)
    )
    enrolled(mw, consent)
    dialog = ui.ResearchDialog(mw)
    dialog.exclude.setText("deck:(")
    dialog.on_ok()
    assert warnings and hooks.current_store(mw).settings.exclude_search == ""
    dialog.exclude.setText("deck:Exams or tag:leech")
    dialog.on_ok()
    assert hooks.current_store(mw).settings.exclude_search == "deck:Exams or tag:leech"


def test_research_settings_group_choices_and_set_leaving_apart(mw, consent):
    enrolled(mw, consent)
    dialog = ui.ResearchDialog(mw)
    text = _texts(dialog)
    assert "Participation" in text and "Exclusions" in text
    (buttons,) = dialog.findChildren(QDialogButtonBox)
    assert dialog.leave is not None and dialog.leave.isFlat()
    assert dialog.leave not in buttons.buttons()
    assert {b.text() for b in dialog.findChildren(QPushButton)} >= {
        "History…",
        "Research details…",
        "Leave the study…",
    }
    assert dialog.findChild(QScrollArea) is None
    dialog.reject()


def _leave_with(monkeypatch, choice: str) -> None:
    """Answer the leave question with the button whose text starts with `choice`."""
    monkeypatch.setattr(QMessageBox, "exec", lambda box: 0)
    monkeypatch.setattr(
        QMessageBox,
        "clickedButton",
        lambda box: next(
            (b for b in box.buttons() if b.text().startswith(choice)), None
        ),
    )
    monkeypatch.setattr(ui, "tooltip", lambda *a, **k: None)


@pytest.mark.parametrize("delete", [False, True], ids=["keep", "delete"])
def test_leaving_keeps_or_deletes_the_history(mw, consent, monkeypatch, delete):
    enrolled(mw, consent)
    cids = randomized(mw, 2)
    history.update(mw.col, hooks.current_store(mw))
    dialog = ui.ResearchDialog(mw)
    delete_text = mw.col.tr.qt_misc_research_delete()
    keep_text = mw.col.tr.qt_misc_research_leave_keep()
    _leave_with(monkeypatch, delete_text if delete else keep_text)
    dialog.on_leave()
    store = hooks.current_store(mw)
    s = store.settings
    assert not s.enabled and s.consent_version == ""  # taking part again asks again
    assert not synced.collection_settings(mw.col).enabled
    files = [n for n in os.listdir(mw.col.media.dir()) if n.startswith(history.PREFIX)]
    if delete:
        assert store.rows() == [] and files == [] and hooks.pending_ids() == []
        assert history.records(mw.col, store) == []
        assert (
            s.deleted_ms
            and synced.collection_settings(mw.col).deleted_ms == s.deleted_ms
        )
    else:
        # pending assignments run until each card's next review; the history stays, and the end of participation
        # is written at once, in a new file
        assert sorted(hooks.pending_ids()) == sorted(cids) and len(files) == 2
        assert {r.cid for r in history.records(mw.col, store)} == set(cids)


def test_leave_can_be_cancelled(mw, consent, monkeypatch):
    enrolled(mw, consent)
    dialog = ui.ResearchDialog(mw)
    _leave_with(monkeypatch, "no such button")
    dialog.on_leave()
    assert hooks.current_store(mw).settings.enabled


def test_participants_with_earlier_consent_are_asked_again(mw, consent, monkeypatch):
    from dataclasses import replace

    enrolled(mw, consent)
    store = hooks.current_store(mw)
    hooks.change_settings(mw.col, store, replace(store.settings, consent_version="old"))
    assert not store.consent_current()
    ui.ask_consent(mw)
    assert len(consent.shown) == 2
    s = store.settings
    assert (s.enabled, s.consent_version) == (True, CONSENT_VERSION)
    ui.ask_consent(mw)  # current: not asked again
    assert len(consent.shown) == 2
    hooks.change_settings(mw.col, store, replace(store.settings, consent_version="old"))
    consent.answer["accept"] = False
    monkeypatch.setattr(ui, "tooltip", lambda *a, **k: None)
    ui.ask_consent(mw)
    s = store.settings
    assert (s.enabled, s.consent_version) == (False, "old")  # paused


def test_dialogs_are_compact_with_details_apart(mw, consent):
    dialog = ui.ConsentDialog(mw)
    assert dialog.width() <= ui._em(dialog, 92)
    text = _texts(dialog)
    # what is uploaded, and what donations include
    assert "uploaded to your sync server with your other media" in text
    assert "Campaign donations include no additional information" in text
    # the current settings, one row per kind of answer
    assert "Current participation settings Reviews 2% Newly learned cards Off" in text
    assert dialog.findChild(QScrollArea) is None
    assert _clipped(dialog) == []
    again = ui.ConsentDialog(mw, intro=mw.col.tr.qt_misc_research_reconsent_intro() * 3)
    assert _clipped(again) == []
    full = ui.DetailsDialog(mw)
    titles = [full.sections.item(i).text() for i in range(full.sections.count())]
    assert titles == [
        "Eligibility",
        "Limits",
        "Schedulers",
        "Expected impact",
        "Exclusions",
        "Your data",
    ]
    text = _texts(full)
    assert "Usual interval" in text and "1 or 2 days" in text
    # what the history needs and where it is not: media sync, automatic backups, donations
    data = _plain(
        " ".join(_texts(full.pages.widget(i)) for i in range(full.pages.count()))
    )
    assert "media" in data and "backup" in data.lower()


# The Browser menu and the history window


def test_browser_menu_finds_pending_and_randomized_cards(mw, consent, monkeypatch):
    from aqt.qt import QMenu
    from aqt.research import browser as research_browser

    searches: list[str] = []
    fake: Any = SimpleNamespace(
        mw=mw,
        col=mw.col,
        form=SimpleNamespace(menu_Cards=QMenu()),
        search_for=searches.append,
    )
    research_browser.on_browser_menus(fake)  # never took part: no menu
    assert fake.form.menu_Cards.actions() == []
    enrolled(mw, consent)
    research_browser.on_browser_menus(fake)
    (submenu,) = [a.menu() for a in fake.form.menu_Cards.actions()]
    assert len([a for a in submenu.actions() if not a.isSeparator()]) == 6
    assert submenu.actions()[-1].text() == "History…"
    done, waiting = randomized(mw, 2)
    answer(mw.col, hooks.current_store(mw), done, hook=False)  # its assignment ended
    hooks.refresh(mw.col, scan=True)
    research_browser.find(fake, True)
    research_browser.find(fake, False)
    assert searches == [
        f"cid:{waiting}",
        f"cid:{','.join(map(str, sorted([done, waiting])))}",
    ]


def test_the_history_window_is_empty_before_any_randomized_review(mw, consent):
    enrolled(mw, consent)
    dialog = ui.StatisticsDialog(mw)
    assert dialog.tree is None and "No randomized reviews yet." in _texts(dialog)
    dialog.close()


def _row(dialog, cid: int) -> list[str]:
    tree = dialog.tree
    for i in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(i)
        if item.data(0, Qt.ItemDataRole.UserRole) == cid:
            return [_plain(item.text(c)) for c in range(tree.columnCount())]
    raise AssertionError(cid)


def test_the_history_window_counts_by_kind_and_status_and_lists_each_review(
    mw, consent, monkeypatch
):
    from aqt.research import adapters

    enrolled(mw, consent)
    store = hooks.current_store(mw)
    done, waiting, cancelled = randomized(mw, 3)
    answer(mw.col, store, done, hook=False)
    adapters.cancel(mw.col, store, [cancelled], ui.now_ms())
    hooks.refresh(mw.col, scan=True)
    dialog = ui.StatisticsDialog(mw)
    statuses = {e.record.cid: ui._status(e) for e in dialog.entries}
    assert statuses == {done: "completed", waiting: "pending", cancelled: "cancelled"}
    assert dialog.tree.topLevelItemCount() == 3
    row = _row(dialog, done)
    tr = mw.col.tr
    # date, card, kind, answer, target, interval, factor, status, next review
    assert row[2] == _plain(history.kind_text(mw.col, "review"))
    assert row[3] == _plain(history.grade_text(mw.col, 3))
    assert "→" in row[5] and "×" not in row[5] and row[6].startswith("×")
    assert row[7] == _plain(tr.qt_misc_research_stats_completed())
    assert row[8].startswith(_plain(history.grade_text(mw.col, 3)) + " · ")
    assert _row(dialog, waiting)[7] == _plain(tr.qt_misc_research_stats_pending())
    assert _row(dialog, waiting)[8] == "–"
    # the factor sorts by value
    dialog.tree.sortByColumn(6, Qt.SortOrder.AscendingOrder)
    factors = [dialog.tree.topLevelItem(i).data(6, ui._SORT_ROLE) for i in range(3)]
    assert factors == sorted(factors)
    # every review has a link in the counts table: Total, Randomized
    links = [
        label
        for label in dialog.findChildren(QLabel)
        if "<a " in label.text() and "<b>3</b>" in label.text()
    ]
    assert links
    opened: list[Any] = []
    import aqt

    monkeypatch.setattr(
        aqt.dialogs, "open", lambda name, *a, **k: opened.append((name, k["search"]))
    )
    links[0].linkActivated.emit("#")
    assert opened[-1] == (
        "Browser",
        (f"cid:{','.join(map(str, sorted([done, waiting, cancelled])))}",),
    )
    # the selected review in the Browser and its Card Info
    item = next(
        dialog.tree.topLevelItem(i)
        for i in range(3)
        if dialog.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole) == waiting
    )
    dialog.tree.setCurrentItem(item)
    dialog.browse_selected()
    assert opened[-1] == ("Browser", (f"cid:{waiting}",))
    import aqt.browser.card_info

    infos: list[int] = []
    monkeypatch.setattr(
        aqt.browser.card_info,
        "CardInfoDialog",
        lambda parent, mw, card: infos.append(card.id),
    )
    dialog.card_info()
    assert infos == [waiting]
    dialog.close()


def test_the_history_window_refreshes_after_changes(mw, consent):
    enrolled(mw, consent)
    dialog = ui.StatisticsDialog(mw)
    assert dialog.tree is None
    randomized(mw, 1)
    dialog._changed()
    assert dialog.stale
    dialog._refresh_if_stale()
    assert dialog.tree.topLevelItemCount() == 1 and not dialog.stale
    dialog.close()


def test_the_question_side_never_reveals_the_interval(mw, consent, monkeypatch):
    enrolled(mw, consent)
    (cid,) = randomized(mw, 1)
    monkeypatch.setattr(hooks, "_question_showing", lambda c: c == cid)
    dialog = ui.StatisticsDialog(mw)
    row = _row(dialog, cid)
    assert row[4] == row[5] == row[6] == "–"
    dialog.close()


# The one-time invitation for campaign donors


@pytest.fixture
def donor(mw, monkeypatch):
    """A campaign donor (a donation completed) at a quiet deck browser who has never taken part. `answer` sets what
    the invitation's exec returns (after `choose` ticks); `shown` records the texts."""
    from aqt import donation_campaign as campaign

    mw.col.set_config(campaign.DONATED, 1_700_000_000)
    mw.pm.profile[campaign.REMINDER] = 2**40  # the campaign's next reminder is not due
    mw.state = "deckBrowser"
    mw.safeMode = False
    mw.progress = SimpleNamespace(single_shot=lambda _ms, f: f(), busy=lambda: 0)
    monkeypatch.setattr(hooks, "_mw", mw)
    monkeypatch.setattr(hooks, "_invitation", "")
    monkeypatch.setattr(ui, "tooltip", lambda *a, **k: None)
    env = SimpleNamespace(
        shown=[], answer=QDialog.DialogCode.Rejected, choose=lambda boxes: None
    )

    def exec_(dialog):
        assert dialog.scope_boxes, "only the invitation is expected here"
        env.shown.append(_texts(dialog))
        env.choose(dialog.scope_boxes)
        return env.answer

    monkeypatch.setattr(ui.ConsentDialog, "exec", exec_)
    return env


def _decision(mw) -> str | None:
    value = mw.col.get_config(synced.INVITATION_KEY, None)
    return value and value["decision"]


def test_the_invitation_is_short_and_offers_the_three_kinds(mw, monkeypatch):
    tr = mw.col.tr
    dialog = ui.ConsentDialog(
        mw, intro=tr.qt_misc_research_invite_intro(), invitation=True
    )
    boxes = dialog.scope_boxes
    assert [boxes[p].text() for p in ("review", "learn", "relearn")] == [
        "Reviews",
        "Newly learned cards",
        "Relearned cards",
    ]
    assert [boxes[p].isChecked() for p in ("review", "learn", "relearn")] == [
        True,
        False,
        False,
    ]
    text = _texts(dialog)
    assert tr.qt_misc_research_invite_intro() in text
    assert "varied" in text  # about diverse training histories
    assert "Current participation settings" not in text  # chosen with the boxes
    labels = {b.text(): b for b in dialog.findChildren(QPushButton)}
    assert {"Opt in", "No thanks", "Learn more…"} <= set(labels)
    boxes["review"].setChecked(False)
    assert not labels["Opt in"].isEnabled()  # needs at least one kind
    boxes["relearn"].setChecked(True)
    assert labels["Opt in"].isEnabled()
    assert dialog.chosen_scope() == {"reviews": False, "learn": False, "relearn": True}
    opened = []
    monkeypatch.setattr(ui.DetailsDialog, "exec", lambda d: opened.append(d) or 0)
    labels["Learn more…"].click()
    assert len(opened) == 1
    labels["No thanks"].click()
    assert dialog.result() == ui.ConsentDialog.DECLINED
    assert _clipped(dialog) == []
    assert hooks.current_store(mw) is None  # showing it creates nothing


def test_only_campaign_donors_who_never_took_part_or_answered_are_invited(
    mw, consent, monkeypatch
):
    from aqt import donation_campaign as campaign
    from aqt.donation_sharing import LAST_REVIEW

    assert not ui.invitation_due(mw)  # not a donor
    # a campaign ID alone: an upload was started, perhaps cancelled or failed
    mw.col.set_config(campaign.COLLECTION_ID, "8b1f4a2e-3c5d-4e6f-8a7b-9c0d1e2f3a4b")
    assert not ui.invitation_due(mw)
    for key in (campaign.AUTO_UPLOAD, LAST_REVIEW):
        mw.pm.profile[key] = True if key == campaign.AUTO_UPLOAD else 123
        assert ui.invitation_due(mw)
        del mw.pm.profile[key]
    mw.col.set_config(campaign.DONATED, 1_700_000_000)
    assert ui.invitation_due(mw)
    mw.safeMode = True
    assert not ui.invitation_due(mw)
    mw.safeMode = False
    # answered on any device (the answer syncs with the collection)
    mw.col.set_config(synced.INVITATION_KEY, {"decision": "declined"})
    assert not ui.invitation_due(mw)
    mw.col.remove_config(synced.INVITATION_KEY)
    # took part on another device (the settings are the collection's)
    mw.col.set_config(synced.SETTINGS_KEY, {"enabled": False, "deleted": 1})
    assert not ui.invitation_due(mw)
    mw.col.remove_config(synced.SETTINGS_KEY)
    assert ui.invitation_due(mw)
    enrolled(mw, consent)
    assert not ui.invitation_due(mw)
    hooks.close_store()
    monkeypatch.setattr(hooks, "profile_folder", lambda mw: None)
    assert not ui.invitation_due(mw)


def test_opting_in_takes_part_with_the_chosen_kinds(mw, donor):
    donor.answer = QDialog.DialogCode.Accepted
    donor.choose = lambda boxes: boxes["relearn"].setChecked(True)
    assert ui.invite(mw)
    s = hooks.current_store(mw).settings
    assert (s.enabled, s.consent_version) == (True, CONSENT_VERSION)
    assert (s.reviews, s.learn, s.relearn) == (True, False, True)
    assert (s.q, s.q_learn, s.q_relearn) == (pol.DEFAULT_RATE,) * 3
    shared = synced.collection_settings(mw.col)
    assert shared.enabled and shared.consent_version == CONSENT_VERSION
    assert _decision(mw) == "joined"
    assert not ui.invite(mw) and len(donor.shown) == 1
    section = ui.SharingSection(mw)  # still changed in Sharing preferences
    assert section.take_part.isChecked()
    section.take_part.setChecked(False)
    section.save()
    assert not hooks.current_store(mw).settings.enabled


@pytest.mark.parametrize(
    ("result", "decision"),
    [
        (ui.ConsentDialog.DECLINED, "declined"),
        (QDialog.DialogCode.Rejected, "dismissed"),
    ],
)
def test_no_thanks_or_closing_changes_nothing_and_is_not_asked_again(
    mw, tmp_path, donor, monkeypatch, result, decision
):
    donor.answer = result
    donor.choose = lambda boxes: boxes["learn"].setChecked(True)
    assert ui.invite(mw)
    assert hooks.current_store(mw) is None
    assert not os.path.exists(store_path(str(tmp_path)))
    assert synced.collection_settings(mw.col) is None
    assert _decision(mw) == decision
    assert not ui.invite(mw) and len(donor.shown) == 1
    asked = []
    monkeypatch.setattr(
        ui.ConsentDialog,
        "exec",
        lambda d: asked.append(bool(d.scope_boxes)) or QDialog.DialogCode.Accepted,
    )
    enrolled(mw, SimpleNamespace())
    assert hooks.current_store(mw).settings.enabled and asked == [False]


def test_the_invitation_waits_for_a_quiet_deck_browser_and_shows_once(
    mw, donor, monkeypatch
):
    mw.state = "review"
    hooks.on_profile_open()
    assert donor.shown == [] and hooks._invitation == ""
    mw.state = "deckBrowser"
    mw.progress.busy = lambda: 1
    hooks.on_state_did_change("deckBrowser", "review")
    assert donor.shown == []
    monkeypatch.setattr(QApplication, "activeModalWidget", QWidget)
    mw.progress.busy = lambda: 0
    hooks.on_state_did_change("deckBrowser", "review")
    assert donor.shown == []
    monkeypatch.setattr(QApplication, "activeModalWidget", lambda: None)
    hooks.on_state_did_change("deckBrowser", "overview")
    assert len(donor.shown) == 1 and _decision(mw) == "dismissed"
    hooks.on_state_did_change("deckBrowser", "overview")
    hooks.on_profile_open()
    assert len(donor.shown) == 1


def test_the_invitation_waits_while_the_campaign_reminder_is_due(mw, donor):
    from aqt import donation_campaign as campaign

    mw.pm.profile[campaign.REMINDER] = 0  # the campaign's own dialog is due
    hooks.on_profile_open()
    hooks.on_state_did_change("deckBrowser", "overview")
    assert donor.shown == [] and _decision(mw) is None
    hooks.on_profile_will_close()
    mw.pm.profile[campaign.REMINDER] = 2**40
    hooks.on_profile_open()
    assert len(donor.shown) == 1 and _decision(mw) == "dismissed"


def test_a_profile_that_syncs_is_invited_only_after_a_sync(mw, donor, monkeypatch):
    mw.pm.sync_auth = object
    monkeypatch.setattr(hooks, "_sync_finished", False)
    hooks.on_profile_open()
    assert not ui.invite(mw) and donor.shown == []
    assert not ui.invite(mw, after_donation=True)
    hooks.on_sync_did_finish()
    assert len(donor.shown) == 1


def test_after_a_donation_the_invitation_opens_with_the_thanks(mw, donor):
    tr = mw.col.tr
    mw.state = "review"  # follows the donation directly, not the quiet-moment rule
    assert ui.invite(mw, after_donation=True)
    (text,) = donor.shown
    assert tr.qt_misc_research_invite_after_donation() in text
    assert tr.qt_misc_research_invite_intro() not in text
    assert mw.col.get_config(synced.INVITATION_KEY)["after_donation"] is True
