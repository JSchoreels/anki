# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID
from zipfile import ZipFile

import pytest
from requests.exceptions import ConnectionError

import aqt
from anki.collection import Collection
from anki.utils import version_with_build
from aqt import donation_campaign as campaign
from aqt import donation_transfer as transfer
from aqt.preferences import Preferences
from aqt.qt import (
    QApplication,
    QDateTime,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QObject,
    QPushButton,
    QTimer,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

REQUEST_URL = "https://www.dropbox.com/request/Test123"
# The consent wording donors tick now, and values stored by earlier builds.
CONSENT_V4 = "dx-consent-v4"
LEGACY_TICKS = [True, "dx-consent-v2", "dx-consent-v3"]


class FakeUpload(QObject):
    """Stands in for CampaignUpload. `start` reports `result` at once unless it is None."""

    progress = pyqtSignal(int)
    done = pyqtSignal(int)

    def __init__(
        self, path, collection_id, public_sharing=False, inspect=None, result=True
    ):
        super().__init__()
        self.path = path
        self.collection_id = collection_id
        self.public_sharing = public_sharing
        self.inspect = inspect
        self.result = result
        self.started = self.stopped = False

    def start(self):
        self.started = True
        if self.inspect:
            self.inspect(self.path, self.collection_id)
        if self.result is not None:
            self.finish(self.result)

    def finish(self, success):
        code = QDialog.DialogCode.Accepted if success else QDialog.DialogCode.Rejected
        self.done.emit(code)

    def stop(self):
        self.stopped = True


def use_tr(monkeypatch, col):
    for module in (campaign, transfer):
        monkeypatch.setattr(module, "tr", col.tr)


def run_immediately(task, done, **kwargs):
    future = Future()
    future.set_result(task())
    done(future)


def add_review(col):
    # A synthetic review, so the scheduled upload sees new history.
    newest = col.db.scalar("select max(id) from revlog") or 0
    col.db.execute(
        "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
        " values (?, 1, 0, 3, 1, 0, 2500, 1000, 1)",
        max(newest + 1, 1_700_000_000_000),
    )


def wait_until_idle(app, seconds=10):
    deadline = QDateTime.currentMSecsSinceEpoch() + seconds * 1000
    while transfer.busy():
        assert QDateTime.currentMSecsSinceEpoch() < deadline
        app.processEvents()


@pytest.mark.parametrize("profile_ready_first", [True, False])
def test_invitation_waits_for_both_campaign_and_profile(
    profile_ready_first, monkeypatch
):
    mw = Mock()
    mw.pm.profile = {}
    mw.state = "deckBrowser"
    mw._unload_profile_and_exit_pending = False
    mw.progress.single_shot.side_effect = lambda _, callback: callback()
    invite = Mock()
    monkeypatch.setattr(campaign, "_invite", invite)
    profile_ready = Future()
    result = Future()
    result.set_result(campaign.Campaign(REQUEST_URL, None))

    campaign.check_campaign(mw, profile_ready=profile_ready)
    loaded = mw.taskman.run_in_background.call_args.args[1]
    if profile_ready_first:
        profile_ready.set_result(None)
        invite.assert_not_called()
        loaded(result)
    else:
        loaded(result)
        invite.assert_not_called()
        profile_ready.set_result(None)
    invite.assert_called_once_with(mw, result.result())


def test_campaign_requires_a_dropbox_request_but_totals_are_optional(monkeypatch):
    page = Mock()
    client = Mock()
    http = MagicMock()
    http.__enter__.return_value = client
    monkeypatch.setattr(campaign, "HttpClient", lambda: http)
    response = MagicMock()
    response.__enter__.return_value = page
    page.text = '<a href="https://www.dropbox.com.example.org/request/x">Upload</a>'
    client.get.return_value = response
    assert campaign._load_campaign() is None

    page.text = f'<a href="{REQUEST_URL}">Upload</a>'
    client.get.side_effect = [response, ConnectionError()]
    assert campaign._load_campaign() == campaign.Campaign(REQUEST_URL, None)

    page.json.return_value = {
        "donations": {"donors_with_reviews": 5, "reviews_unique": 42}
    }
    client.get.side_effect = [response, response]
    assert campaign._load_campaign() == campaign.Campaign(REQUEST_URL, (5, 42))
    client.get.side_effect = ConnectionError()
    assert campaign._load_campaign() is None


@pytest.mark.parametrize(
    "choices",
    [
        ["Later"],
        ["Don’t remind me"],
        ["Upload my collection"],
    ],
)
def test_campaign_invitation_and_media_free_export(tmp_path, monkeypatch, choices):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    mw.col = Collection(str(tmp_path / "collection.anki2"))
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    mw.state = "deckBrowser"
    mw._unload_profile_and_exit_pending = False
    mw.progress = SimpleNamespace(single_shot=lambda _, callback: callback())
    mw.reopen = mw.col.reopen
    mw._increase_background_ops = mw._decrease_background_ops = lambda: None

    def run(task, *args, on_done=None, **kwargs):
        future = Future()
        future.set_result(task())
        (on_done or args[0])(future)

    mw.taskman = SimpleNamespace(run_in_background=run, with_progress=run)
    monkeypatch.setattr(aqt, "mw", mw)
    use_tr(monkeypatch, mw.col)
    monkeypatch.setattr(campaign, "int_time", lambda: 12345)
    lookup = Mock(return_value=campaign.Campaign(REQUEST_URL, (5, 42)))
    monkeypatch.setattr(campaign, "_load_campaign", lookup)
    received = []
    thanks = Mock()
    monkeypatch.setattr(transfer, "show_info", thanks)

    def inspect_export(path, collection_id):
        assert UUID(collection_id).version == 4
        assert collection_id == mw.col.get_config(campaign.COLLECTION_ID)
        with ZipFile(path) as package:
            assert "collection.anki21b" in package.namelist()
            assert not any(name.isdigit() for name in package.namelist())
        received.append(path)

    monkeypatch.setattr(
        transfer, "_upload", lambda *args: FakeUpload(*args, inspect=inspect_export)
    )
    confirmed = choices == ["Upload my collection"]
    prompts = []

    def click():
        dialog = app.activeModalWidget()
        assert isinstance(dialog, campaign.CampaignDialog)
        prompts.append(dialog.instructions.text())
        button_text = choices[len(prompts) - 1]
        if len(prompts) < len(choices):
            QTimer.singleShot(0, click)
        next(
            button
            for button in dialog.buttons.buttons()
            if button.text() == button_text
        ).click()

    try:
        mw.col.media.write_data("sample.mp3", b"media")
        note = mw.col.new_note(mw.col.models.current())
        note.fields[0] = "Synthetic note [sound:sample.mp3]"
        mw.col.add_note(note, 1)
        QTimer.singleShot(0, click)
        before = QDateTime.currentDateTime().addMonths(1).toSecsSinceEpoch()
        campaign.check_campaign(mw)
        assert (
            mw.col.tr.qt_misc_campaign_status(
                donors_formatted="5", reviews_formatted="42"
            )
            in prompts[0]
        )
        assert bool(received) == confirmed
        assert (mw.col.get_config(campaign.COLLECTION_ID) is not None) == confirmed
        assert thanks.call_count == int(confirmed)
        if confirmed:
            assert len(received) == 1 and not received[0].exists()
            assert mw.col.get_note(note.id).fields == note.fields
        due = mw.pm.profile[campaign.REMINDER]
        if confirmed:
            assert (
                before
                <= due
                <= QDateTime.currentDateTime().addMonths(1).toSecsSinceEpoch()
            )
        elif choices[-1] == "Later":
            assert due == 12345 + 86_400
        else:
            assert due is None
        campaign.check_campaign(mw)
        lookup.assert_called_once()
    finally:
        mw.col.close()
        mw.close()


@pytest.mark.parametrize("chunked", [True, False])
@pytest.mark.parametrize("valid_receipt", [True, False])
def test_one_time_upload_from_invitation(tmp_path, monkeypatch, valid_receipt, chunked):
    import json
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from aqt import donation_upload

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["anki-upload-test"])
    synced_id = "f8098c7e-e2cd-461d-a57f-a9155a404e4d"
    broker_ids = []
    clients = []
    sharing_headers = []
    consent_texts = []
    uploaded = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path in ("/v1/upload-link", "/v1/upload-session"):
                broker_ids.append(self.headers.get("X-Collection-ID"))
                clients.append(
                    (
                        self.headers.get("X-Campaign-Client"),
                        self.headers.get("X-Campaign-Client-Version"),
                    )
                )
                sharing_headers.append(self.headers.get("X-Campaign-Public-Sharing"))
                consent_texts.append(self.headers.get("X-Campaign-Consent-Text"))
            else:
                # Dropbox never gets the client labels or the sharing choice.
                assert self.headers.get("X-Campaign-Client") is None
                assert self.headers.get("X-Campaign-Public-Sharing") is None
                assert self.headers.get("X-Campaign-Consent-Text") is None
            if self.path == "/v1/upload-link":
                response = {"link": origin + "/collection"}
            elif self.path == "/v1/upload-session":
                assert int(self.headers["X-Upload-Size"]) == len(b"synthetic archive")
                response = {"offset": 0, "session": "cursor-0", "chunk_size": 8}
            else:
                uploaded.append((self.path, self.headers["Content-Type"], body))
                offset = sum(len(chunk[2]) for chunk in uploaded)
                if chunked:
                    assert (
                        self.headers["Authorization"]
                        == f"Bearer cursor-{offset - len(body)}"
                    )
                if chunked and offset < len(b"synthetic archive"):
                    response = {
                        "offset": offset,
                        "session": f"cursor-{offset}",
                        "chunk_size": 8,
                    }
                else:
                    response = {"content-hash": "ab" * 32} if valid_receipt else {}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    progress = []
    show_progress = transfer.TransferDialog.show_progress

    def record_progress(dialog, percent):
        show_progress(dialog, percent)
        progress.append((dialog.bar.maximum(), percent, dialog.label.text()))

    mw = QWidget()
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    col = Collection(str(tmp_path / "collection.anki2"))
    mw.col = col
    col.set_config(campaign.COLLECTION_ID, synced_id)
    use_tr(monkeypatch, col)
    if chunked:
        monkeypatch.setattr(transfer, "MAX_DIRECT_BYTES", 8)
    monkeypatch.setattr(transfer, "UPLOAD_BROKER", origin + "/v1/upload-link")
    monkeypatch.setattr(
        donation_upload, "DROPBOX_UPLOAD_PREFIX", origin + "/collection"
    )
    monkeypatch.setattr(transfer.TransferDialog, "show_progress", record_progress)

    def export(parent, path, choices, deck_ids, collection_id, on_success, on_failure):
        # One dialog shows the whole transfer, starting with the export.
        dialog = mw.findChild(transfer.TransferDialog)
        assert dialog.isVisible()
        assert dialog.label.text() == col.tr.qt_misc_campaign_preparing()
        assert (dialog.bar.minimum(), dialog.bar.maximum()) == (0, 0)
        # The transfer dialog offers only Cancel, not the reminder choices.
        assert [
            dialog.buttons.standardButton(button) for button in dialog.buttons.buttons()
        ] == [QDialogButtonBox.StandardButton.Cancel]
        path.write_bytes(b"synthetic archive")
        on_success()

    monkeypatch.setattr(transfer, "_export", export)
    notify = Mock()
    monkeypatch.setattr(transfer, "show_info", notify)

    def choose_one_time():
        dialog = app.activeModalWidget()
        assert dialog.proceed.text() == "Upload my collection"
        assert not dialog.findChild(campaign.QCheckBox).isChecked()
        assert not dialog.findChild(
            campaign.QCheckBox, "campaignPublicSharing"
        ).isChecked()
        dialog.proceed.click()

    try:
        QTimer.singleShot(0, choose_one_time)
        campaign._invite(mw, campaign.Campaign(REQUEST_URL, None))
        wait_until_idle(app)
        assert broker_ids == [synced_id]
        assert clients == [("anki-rwkv", version_with_build())]
        # The checkbox was left unchecked, so the request says no.
        assert sharing_headers == ["no"]
        assert consent_texts == [campaign.CONSENT_TEXT_VERSION]
        assert progress[0] == (100, 0, col.tr.qt_misc_campaign_uploading(percent=0))
        assert progress[-1] == (100, 100, col.tr.qt_misc_campaign_waiting_for_receipt())
        if chunked:
            assert [value for _, value, _ in progress] == [0, 47, 94, 100]
            assert progress[1][2] == col.tr.qt_misc_campaign_uploading(percent=47)
        endpoint = "/v1/upload-chunk" if chunked else "/collection"
        assert all(
            path == endpoint and mime == "application/octet-stream"
            for path, mime, _ in uploaded
        )
        assert [entry[2] for entry in uploaded] == (
            [b"syntheti", b"c archiv", b"e"] if chunked else [b"synthetic archive"]
        )
        assert not mw.pm.profile.get(campaign.AUTO_UPLOAD)
        message = (
            col.tr.qt_misc_campaign_thanks()
            if valid_receipt
            else col.tr.qt_misc_campaign_upload_failed()
        )
        notify.assert_called_once_with(message, parent=mw)
    finally:
        col.close()
        server.shutdown()
        server.server_close()
        mw.close()
        app.processEvents()


def test_monthly_upload_enrollment_and_due_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(["anki-campaign-monthly"])
    mw = QWidget()
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    mw.state = "deckBrowser"
    mw._unload_profile_and_exit_pending = False
    mw.progress = SimpleNamespace(single_shot=lambda _, f: f())

    def run(task, done, **kwargs):
        result = Future()
        result.set_result(task())
        done(result)

    mw.taskman = SimpleNamespace(run_in_background=run)
    col = Collection(str(tmp_path / "test.anki2"))
    mw.col = col
    use_tr(monkeypatch, col)
    monkeypatch.setattr(
        campaign, "_load_campaign", lambda: campaign.Campaign(REQUEST_URL, None)
    )
    notify = Mock()
    monkeypatch.setattr(transfer, "show_info", notify)
    tip = Mock()
    monkeypatch.setattr(transfer, "tooltip", tip)

    note = col.new_note(col.models.by_name("Basic"))
    note.fields = ["private front", "private back"]
    col.add_note(note, 1)
    private = col.new_note(col.models.by_name("Basic"))
    private.fields = ["excluded deck front", "excluded deck back"]
    col.add_note(private, col.decks.id("Private"))

    def export(parent, path, choices, deck_ids, collection_id, on_success, on_failure):
        transfer.export_campaign(col, str(path), choices, deck_ids, collection_id)
        on_success()

    monkeypatch.setattr(transfer, "_export", export)

    def inspect_upload(path, collection_id):
        from anki._backend import RustBackend

        # Read the actual outgoing package into a new, synthetic test collection.
        folder = tmp_path / str(upload.call_count)
        folder.mkdir()
        db = str(folder / "copy.anki2")
        RustBackend().import_collection_package(
            backup_path=str(path),
            col_path=db,
            media_folder=str(folder / "media"),
            media_db=str(folder / "media.db"),
        )
        copy = Collection(db)
        try:
            assert copy.find_notes("") == [note.id]
            assert copy.get_note(note.id).fields == ["", ""]
            assert not copy.models.by_name("Basic")["tmpls"][0]["qfmt"]
            assert not copy.models.by_name("Basic")["tmpls"][0]["afmt"]
            assert copy.get_config(campaign.COLLECTION_ID) == collection_id
        finally:
            copy.close()

    upload = Mock(side_effect=inspect_upload)
    monkeypatch.setattr(
        transfer, "_upload", lambda *args: FakeUpload(*args, inspect=upload)
    )

    def enroll():
        dialog = app.activeModalWidget()
        monthly = dialog.findChild(campaign.QCheckBox)
        assert not monthly.isChecked()
        from aqt.qt import QDialogButtonBox, QPushButton, Qt

        def customize():
            editor = app.activeModalWidget()
            assert isinstance(editor, campaign.SharingDialog)
            (excluded_deck,) = editor.decks.findItems(
                "Private", Qt.MatchFlag.MatchExactly
            )
            excluded_deck.setCheckState(Qt.CheckState.Unchecked)
            buttons = editor.findChild(QDialogButtonBox).buttons()
            next(b for b in buttons if b.text() == "Save preferences").click()

        QTimer.singleShot(0, customize)
        next(
            b
            for b in dialog.findChildren(QPushButton)
            if b.text() == "Sharing preferences"
        ).click()
        monthly.click()
        dialog.proceed.click()

    try:
        QTimer.singleShot(0, enroll)
        campaign.check_campaign(mw)
        assert mw.pm.profile[campaign.AUTO_UPLOAD] is True
        campaign.check_campaign(mw)
        assert upload.call_count == notify.call_count == 1
        add_review(col)
        mw.pm.profile[campaign.REMINDER] = 0
        campaign.check_campaign(mw)
        assert upload.call_count == 2
        # The scheduled upload thanks with a tooltip instead of a dialog.
        assert notify.call_count == 1
        tip.assert_called_once_with(
            col.tr.qt_misc_campaign_thanks(), period=8000, parent=mw
        )
        assert col.get_note(note.id).fields == ["private front", "private back"]
        assert [call.args[1] for call in upload.call_args_list] == [
            col.get_config(campaign.COLLECTION_ID)
        ] * 2
        assert all(not call.args[0].exists() for call in upload.call_args_list)

        checkbox = campaign.QCheckBox()
        prefs = SimpleNamespace(
            prof=mw.pm.profile,
            mw=mw,
            form=SimpleNamespace(
                campaign_monthly=checkbox,
                campaign_public=campaign.QCheckBox(),
                campaign_public_help=QLabel(),
                campaign_id_layout=campaign.QVBoxLayout(),
            ),
            setup_network=Mock(),
            update_network=Mock(),
        )
        Preferences.setup_profile(prefs)
        assert not checkbox.isHidden() and checkbox.isChecked()
        checkbox.click()
        Preferences.update_profile(prefs)
        assert not mw.pm.profile.get(campaign.AUTO_UPLOAD)
        invitation = Mock()
        monkeypatch.setattr(campaign, "_invite", invitation)
        mw.pm.profile[campaign.REMINDER] = 0
        campaign.check_campaign(mw)
        invitation.assert_called_once_with(mw, campaign.Campaign(REQUEST_URL, None))
        assert upload.call_count == 2
        checkbox.close()
    finally:
        col.close()
        mw.close()


def test_note_types_can_be_excluded_and_bulk_toggled(tmp_path, monkeypatch):
    from aqt.donation_sharing import SHARING, SharingDialog
    from aqt.qt import Qt

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    mw.taskman = SimpleNamespace(run_in_background=run_immediately)
    col = Collection(str(tmp_path / "types.anki2"))
    mw.col = col
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    checked = Qt.CheckState.Checked
    unchecked = Qt.CheckState.Unchecked
    reversed_name = "Basic (and reversed card)"

    def open_editor():
        dialog = SharingDialog(mw, mw)
        dialog.show()
        app.processEvents()
        return dialog

    def type_item(dialog, name):
        (item,) = dialog.types.findItems(name, Qt.MatchFlag.MatchExactly)
        return item

    def states(widget):
        return [widget.item(i).checkState() for i in range(widget.count())]

    def save(dialog):
        next(
            b
            for b in dialog.findChildren(campaign.QPushButton)
            if b.text() == "Save preferences"
        ).click()

    try:
        dialog = open_editor()
        assert set(states(dialog.types)) == {checked}
        # Only decks and note types are chosen: card text is never shared.
        assert not hasattr(dialog, "fields") and not hasattr(dialog, "templates")
        dialog.exclude_types.click()
        assert set(states(dialog.types)) == {unchecked}
        dialog.include_types.click()
        assert set(states(dialog.types)) == {checked}
        type_item(dialog, reversed_name).setCheckState(unchecked)
        save(dialog)
        reversed_id = str(col.models.by_name(reversed_name)["id"])
        assert mw.pm.profile[SHARING][reversed_id] == {"include": False}
        basic_id = str(col.models.by_name("Basic")["id"])
        assert mw.pm.profile[SHARING][basic_id] == {"include": True}

        # New note types start excluded once a selection is saved, and
        # cancelling keeps the saved choices.
        added = col.models.copy(col.models.by_name("Basic"))
        dialog = open_editor()
        assert type_item(dialog, reversed_name).checkState() == unchecked
        assert type_item(dialog, added["name"]).checkState() == unchecked
        assert type_item(dialog, "Basic").checkState() == checked
        type_item(dialog, "Basic").setCheckState(unchecked)
        dialog.reject()
        dialog = open_editor()
        assert type_item(dialog, "Basic").checkState() == checked
        dialog.reject()
    finally:
        col.close()
        mw.close()


def test_saved_note_types_without_include_stay_included():
    from aqt.donation_sharing import current_choices

    model = {
        "id": 7,
        "flds": [{"id": 1, "name": "Front"}, {"id": 2, "name": "Back"}],
        "tmpls": [{"id": 3, "name": "Card 1"}],
    }
    # Field and template keys saved by older builds are ignored.
    saved = {"7": {"flds": ["id:1:Front"], "tmpls": []}}
    assert current_choices([model], saved) == {"7": {"include": True}}
    assert current_choices(
        [model], {"7": {"include": False, "flds": ["id:1:Front"]}}
    ) == {"7": {"include": False}}
    assert current_choices([model], {})["7"]["include"] is False
    assert current_choices([model], None) == {"7": {"include": True}}


def test_fields_and_templates_saved_as_shared_are_still_left_out(tmp_path):
    from anki._backend import RustBackend
    from aqt.donation_sharing import current_choices, export_campaign

    col = Collection(str(tmp_path / "legacy.anki2"))
    path = str(tmp_path / "campaign.colpkg")
    try:
        basic = col.models.by_name("Basic")
        note = col.new_note(basic)
        note.fields = ["private front", "private back"]
        col.add_note(note, 1)
        # A preference saved before this change, sharing every field and
        # template of Basic.
        saved = {
            str(basic["id"]): {
                "include": True,
                "flds": [f"id:{f['id']}:{f['name']}" for f in basic["flds"]],
                "tmpls": [f"id:{t['id']}:{t['name']}" for t in basic["tmpls"]],
            }
        }
        export_campaign(col, path, current_choices(col.models.all(), saved), [1], "id")
    finally:
        col.close()

    folder = tmp_path / "copy"
    folder.mkdir()
    db = str(folder / "copy.anki2")
    RustBackend().import_collection_package(
        backup_path=path,
        col_path=db,
        media_folder=str(folder / "media"),
        media_db=str(folder / "media.db"),
    )
    copy = Collection(db)
    try:
        assert copy.find_notes("") == [note.id]
        assert copy.get_note(note.id).fields == ["", ""]
        template = copy.models.by_name("Basic")["tmpls"][0]
        assert not template["qfmt"] and not template["afmt"]
        assert not copy.models.by_name("Basic")["css"]
    finally:
        copy.close()


@pytest.mark.parametrize("scope", ["intersection", "no decks", "no types"])
def test_export_matches_deck_and_type_review_preview(tmp_path, monkeypatch, scope):
    from anki._backend import RustBackend
    from aqt.donation_sharing import (
        SHARED_DECKS,
        SHARING,
        SharingDialog,
        export_campaign,
    )
    from aqt.qt import Qt

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    mw.taskman = SimpleNamespace(run_in_background=run_immediately)
    col = Collection(str(tmp_path / "source.anki2"))
    mw.col = col
    path = str(tmp_path / "campaign.colpkg")

    review_label = col.tr.qt_misc_campaign_reviews_included

    def uncheck(widget, name):
        (item,) = widget.findItems(name, Qt.MatchFlag.MatchExactly)
        item.setCheckState(Qt.CheckState.Unchecked)

    try:
        child = col.decks.id("Default::Private")
        second = col.decks.id("Second")

        def reviewed_cards(deck, model, front):
            note = col.new_note(col.models.by_name(model))
            note.fields = [front, "back"]
            col.add_note(note, deck)
            for card in note.cards():
                card.start_timer()
                col.sched.answerCard(card, 3)
            return note.card_ids()

        (basic,) = reviewed_cards(1, "Basic", "included")
        forward, reverse = reviewed_cards(
            second, "Basic (and reversed card)", "split siblings"
        )
        col.set_deck([reverse], child)
        reviewed_cards(child, "Basic", "excluded deck")
        reviewed_cards(1, "Basic (type in the answer)", "excluded type")

        basic_card = col.get_card(basic)
        basic_card.start_timer()
        col.sched.answerCard(basic_card, 3)
        col.sched.set_due_date([basic], "5")

        editor = SharingDialog(mw, mw)
        editor.show()
        app.processEvents()
        assert editor.reviews.text() == review_label(count=6)
        uncheck(editor.decks, "Default::Private")
        assert editor.reviews.text() == review_label(count=4)
        uncheck(editor.types, "Basic (type in the answer)")
        assert editor.reviews.text() == review_label(count=3)
        if scope == "no decks":
            editor.set_all_decks(False)
        elif scope == "no types":
            editor.exclude_types.click()
        expected_cards = {basic, forward} if scope == "intersection" else set()
        expected_reviews = 3 if expected_cards else 0
        assert editor.reviews.text() == review_label(count=expected_reviews)
        editor.accept()
        export_campaign(
            col, path, mw.pm.profile[SHARING], mw.pm.profile[SHARED_DECKS], "test-id"
        )
        col.decks.id("Added later")
        reopened = SharingDialog(mw, mw)
        assert reopened.reviews.text() == review_label(count=expected_reviews)
        assert not reopened.checked_deck_ids().intersection(
            [child, col.decks.id("Added later")]
        )
        reopened.reject()
    finally:
        col.close()
        mw.close()

    folder = tmp_path / "copy"
    folder.mkdir()
    db = str(folder / "copy.anki2")
    RustBackend().import_collection_package(
        backup_path=path,
        col_path=db,
        media_folder=str(folder / "media"),
        media_db=str(folder / "media.db"),
    )
    copy = Collection(db)
    try:
        assert set(copy.find_cards("")) == expected_cards
        assert set(copy.find_notes("")) == {
            copy.get_card(cid).nid for cid in expected_cards
        }
        expected_history = [basic, basic, basic, forward] if expected_cards else []
        assert sorted(copy.db.list("select cid from revlog")) == sorted(
            expected_history
        )
    finally:
        copy.close()


def test_invitation_shows_the_current_sharing_state(tmp_path, monkeypatch):
    from aqt.donation_sharing import SHARING, current_choices
    from aqt.qt import QPushButton

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    mw.taskman = SimpleNamespace(run_in_background=run_immediately)
    col = Collection(str(tmp_path / "sharing.anki2"))
    mw.col = col
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    use_tr(monkeypatch, col)
    prepare = Mock()
    monkeypatch.setattr(transfer, "prepare", prepare)
    models = col.models.all()
    shown = []

    deck_summary = col.tr.qt_misc_campaign_deck_count(selected=1, total=1) + " "

    def read_state(then):
        def inspect():
            dialog = app.activeModalWidget()
            shown.append(dialog.findChild(QLabel, "campaignSharingState").text())
            then(dialog)

        return inspect

    def later(dialog):
        next(b for b in dialog.buttons.buttons() if b.text() == "Later").click()

    def invite(saved, then=later):
        if saved is None:
            mw.pm.profile.pop(SHARING, None)
        else:
            mw.pm.profile[SHARING] = saved
        QTimer.singleShot(0, read_state(then))
        campaign._invite(mw, campaign.Campaign(REQUEST_URL, None))
        return shown[-1]

    def types_summary(selected):
        return col.tr.qt_misc_campaign_notetype_count(
            selected=selected, total=len(models)
        )

    try:
        assert invite(None) == deck_summary + types_summary(len(models))
        assert invite({}) == col.tr.qt_misc_campaign_sharing_empty()
        choices = current_choices(models, None)
        cloze = col.models.by_name("Cloze")
        choices[str(cloze["id"])]["include"] = False
        assert invite(choices) == deck_summary + types_summary(len(models) - 1)

        def include_everything(dialog):
            def save():
                editor = app.activeModalWidget()
                assert isinstance(editor, campaign.SharingDialog)
                editor.include_types.click()
                buttons = editor.findChild(QDialogButtonBox).buttons()
                next(b for b in buttons if b.text() == "Save preferences").click()

            QTimer.singleShot(0, save)
            next(
                b
                for b in dialog.findChildren(QPushButton)
                if b.text() == "Sharing preferences"
            ).click()
            shown.append(dialog.findChild(QLabel, "campaignSharingState").text())
            later(dialog)

        assert invite({}, include_everything) == deck_summary + types_summary(
            len(models)
        )
        assert shown[-2] == col.tr.qt_misc_campaign_sharing_empty()
        prepare.assert_not_called()
    finally:
        col.close()
        mw.close()


@pytest.mark.parametrize(
    ("saved", "click", "button", "stored"),
    [
        (None, False, "Upload my collection", None),
        (None, True, "Upload my collection", CONSENT_V4),
        (CONSENT_V4, False, "Upload my collection", CONSENT_V4),
        (CONSENT_V4, True, "Upload my collection", None),
        (None, True, "Later", None),
        (CONSENT_V4, True, "Later", CONSENT_V4),
        (CONSENT_V4, True, "Don’t remind me", CONSENT_V4),
        # A tick of an earlier wording shows unticked and is not kept.
        *((legacy, False, "Upload my collection", None) for legacy in LEGACY_TICKS),
        *(
            (legacy, True, "Upload my collection", CONSENT_V4)
            for legacy in LEGACY_TICKS
        ),
    ],
)
def test_invitation_stores_the_public_sharing_choice_only_on_upload(
    tmp_path, monkeypatch, saved, click, button, stored
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    col = Collection(str(tmp_path / "public.anki2"))
    mw.col = col
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    if saved is not None:
        mw.pm.profile[campaign.PUBLIC_SHARING] = saved
    use_tr(monkeypatch, col)
    stored_at_prepare = []

    def prepare(mw, automatic, scheduled=False):
        stored_at_prepare.append(mw.pm.profile.get(campaign.PUBLIC_SHARING))

    monkeypatch.setattr(transfer, "prepare", prepare)
    shown = []

    def answer():
        dialog = app.activeModalWidget()
        public = dialog.findChild(campaign.QCheckBox, "campaignPublicSharing")
        monthly = dialog.findChild(campaign.QCheckBox)
        # The new checkbox comes right after the monthly one and its help.
        layout = dialog.content
        order = [layout.itemAt(i).widget() for i in range(layout.count())]
        assert order.index(public) == order.index(monthly) + 2
        assert order[order.index(public) + 1].text() == (
            col.tr.qt_misc_campaign_public_help()
        )
        assert public.text() == col.tr.qt_misc_campaign_public()
        shown.append(public.isChecked())
        if click:
            public.click()
        next(b for b in dialog.buttons.buttons() if b.text() == button).click()

    try:
        QTimer.singleShot(0, answer)
        campaign._invite(mw, campaign.Campaign(REQUEST_URL, None))
        # Never pre-checked for a donor who has not ticked the current wording.
        assert shown == [saved == CONSENT_V4]
        assert mw.pm.profile.get(campaign.PUBLIC_SHARING) == stored
        # The choice is already saved when the upload starts.
        assert stored_at_prepare == (
            [stored] if button == "Upload my collection" else []
        )
    finally:
        col.close()
        mw.close()


@pytest.mark.parametrize(
    ("visible", "saved", "checked", "stored"),
    [
        (True, CONSENT_V4, True, CONSENT_V4),
        (True, CONSENT_V4, False, None),
        (True, None, True, CONSENT_V4),
        (False, CONSENT_V4, False, CONSENT_V4),
        # A tick of an earlier wording shows unticked until the donor ticks again.
        *((True, legacy, False, None) for legacy in LEGACY_TICKS),
        *((True, legacy, True, CONSENT_V4) for legacy in LEGACY_TICKS),
    ],
)
def test_preferences_change_public_sharing_only_for_monthly_donors(
    tmp_path, monkeypatch, qapp, visible, saved, checked, stored
):
    from _aqt.forms import preferences_qt6

    col = Collection(str(tmp_path / "prefs.anki2"))
    monkeypatch.setattr(preferences_qt6, "tr", col.tr)
    profile = {campaign.AUTO_UPLOAD: True} if visible else {}
    if saved is not None:
        profile[campaign.PUBLIC_SHARING] = saved
    dialog = QDialog()
    form = preferences_qt6.Ui_Preferences()
    form.setupUi(dialog)
    public = form.campaign_public
    help_text = form.campaign_public_help
    prefs = SimpleNamespace(
        prof=profile,
        mw=SimpleNamespace(col=Mock(get_config=Mock(return_value=None))),
        form=form,
        setup_network=Mock(),
        update_network=Mock(),
    )

    try:
        Preferences.setup_profile(prefs)
        assert public.isHidden() is not visible
        # The full consent text sits right under the checkbox, shown with it.
        assert help_text.isHidden() is not visible
        assert help_text.text() == col.tr.qt_misc_campaign_public_help()
        assert help_text.wordWrap()
        layout = form.verticalLayout_4
        assert layout.indexOf(help_text) == layout.indexOf(public) + 1
        assert public.isChecked() == (saved == CONSENT_V4)
        public.setChecked(checked)
        Preferences.update_profile(prefs)
    finally:
        col.close()
        dialog.close()

    assert profile.get(campaign.PUBLIC_SHARING) == stored
    # Withdrawing consent leaves the monthly enrollment alone.
    assert profile.get(campaign.AUTO_UPLOAD) is (True if visible else None)


@pytest.fixture
def scheduled(tmp_path, monkeypatch):
    """A profile enrolled in monthly uploads whose reminder is due."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    col = Collection(str(tmp_path / "scheduled.anki2"))
    mw.col = col
    mw.pm = SimpleNamespace(
        profile={campaign.AUTO_UPLOAD: True, campaign.REMINDER: 0}, save=Mock()
    )
    mw.state = "deckBrowser"
    mw._unload_profile_and_exit_pending = False
    mw.progress = SimpleNamespace(single_shot=lambda _, f: f())

    def run(task, done, **kwargs):
        result = Future()
        result.set_result(task())
        done(result)

    mw.taskman = SimpleNamespace(run_in_background=run, with_progress=run)
    use_tr(monkeypatch, col)
    monkeypatch.setattr(
        campaign, "_load_campaign", lambda: campaign.Campaign(REQUEST_URL, None)
    )
    monkeypatch.setattr(transfer, "int_time", lambda: 12345)
    env = SimpleNamespace(
        app=app,
        mw=mw,
        col=col,
        profile=mw.pm.profile,
        notify=Mock(),
        tip=Mock(),
        campaign_tip=Mock(),
        exports=[],
        uploads=[],
        result=True,
        defer_export=False,
    )
    monkeypatch.setattr(transfer, "show_info", env.notify)
    monkeypatch.setattr(transfer, "tooltip", env.tip)
    monkeypatch.setattr(campaign, "tooltip", env.campaign_tip)

    def export(parent, path, choices, deck_ids, collection_id, on_success, on_failure):
        path.write_bytes(b"synthetic archive")
        env.exports.append((path, on_success))
        if not env.defer_export:
            on_success()

    def upload(path, collection_id, public_sharing):
        env.uploads.append(
            FakeUpload(path, collection_id, public_sharing, result=env.result)
        )
        return env.uploads[-1]

    monkeypatch.setattr(transfer, "_export", export)
    monkeypatch.setattr(transfer, "_upload", upload)
    add_review(col)
    try:
        yield env
    finally:
        transfer._cancel_active()
        col.close()
        mw.close()


def test_scheduled_upload_runs_without_a_dialog(scheduled):
    scheduled.result = None
    campaign.check_campaign(scheduled.mw)
    (upload,) = scheduled.uploads
    assert upload.started and transfer.busy()
    assert scheduled.app.activeModalWidget() is None
    assert scheduled.mw.findChild(transfer.TransferDialog) is None
    upload.finish(True)
    assert not transfer.busy() and not upload.path.exists()
    scheduled.notify.assert_not_called()
    scheduled.tip.assert_called_once_with(
        scheduled.col.tr.qt_misc_campaign_thanks(), period=8000, parent=scheduled.mw
    )
    due = scheduled.profile[campaign.REMINDER]
    assert due >= QDateTime.currentDateTime().addDays(27).toSecsSinceEpoch()
    assert scheduled.profile[transfer.LAST_REVIEW] == scheduled.col.db.scalar(
        "select max(id) from revlog"
    )


def test_scheduled_failures_are_reported_on_the_third_in_a_row(scheduled):
    failed = scheduled.col.tr.qt_misc_campaign_upload_failed()

    def attempt(result):
        scheduled.result = result
        scheduled.profile[campaign.REMINDER] = 0
        campaign.check_campaign(scheduled.mw)
        assert not transfer.busy()

    for count in (1, 2):
        attempt(False)
        assert scheduled.profile[transfer.FAILED_UPLOADS] == count
        # The next attempt is tomorrow.
        assert scheduled.profile[campaign.REMINDER] == 12345 + 86_400
        scheduled.notify.assert_not_called()
    attempt(False)
    scheduled.notify.assert_called_once_with(failed, parent=scheduled.mw)
    assert transfer.FAILED_UPLOADS not in scheduled.profile
    assert scheduled.profile[campaign.REMINDER] == 12345 + 86_400

    attempt(False)
    assert scheduled.profile[transfer.FAILED_UPLOADS] == 1
    attempt(True)
    assert transfer.FAILED_UPLOADS not in scheduled.profile
    assert scheduled.notify.call_count == 1
    assert len(scheduled.uploads) == 5

    # Manual uploads report a failure at once.
    scheduled.result = False
    transfer.prepare(scheduled.mw, automatic=False)
    assert scheduled.notify.call_count == 2
    assert scheduled.notify.call_args.args == (failed,)
    assert transfer.FAILED_UPLOADS not in scheduled.profile


def test_unchanged_review_history_skips_the_monthly_upload(scheduled):
    newest = scheduled.col.db.scalar("select max(id) from revlog")
    scheduled.profile[transfer.LAST_REVIEW] = newest
    campaign.check_campaign(scheduled.mw)
    assert not scheduled.exports and not transfer.busy()
    due = scheduled.profile[campaign.REMINDER]
    assert due >= QDateTime.currentDateTime().addDays(27).toSecsSinceEpoch()
    scheduled.tip.assert_not_called()

    # Manual uploads always proceed.
    transfer.prepare(scheduled.mw, automatic=False)
    assert len(scheduled.exports) == 1

    add_review(scheduled.col)
    scheduled.profile[campaign.REMINDER] = 0
    campaign.check_campaign(scheduled.mw)
    assert len(scheduled.exports) == 2
    assert scheduled.profile[transfer.LAST_REVIEW] > newest


def test_manual_upload_shows_one_dialog_and_cancel_skips_the_upload(scheduled):
    tr = scheduled.col.tr
    scheduled.defer_export = True
    scheduled.result = None
    transfer.prepare(scheduled.mw, automatic=False)
    dialog = scheduled.mw.findChild(transfer.TransferDialog)
    assert dialog.isVisible() and dialog.isModal()
    assert dialog.label.text() == tr.qt_misc_campaign_preparing()
    assert (dialog.bar.minimum(), dialog.bar.maximum()) == (0, 0)
    assert [dialog.buttons.standardButton(b) for b in dialog.buttons.buttons()] == [
        QDialogButtonBox.StandardButton.Cancel
    ]

    path, exported = scheduled.exports[-1]
    exported()
    (upload,) = scheduled.uploads
    assert dialog.label.text() == tr.qt_misc_campaign_uploading(percent=0)
    upload.progress.emit(40)
    assert dialog.label.text() == tr.qt_misc_campaign_uploading(percent=40)
    assert (dialog.bar.maximum(), dialog.bar.value()) == (100, 40)
    upload.progress.emit(100)
    assert dialog.label.text() == tr.qt_misc_campaign_waiting_for_receipt()
    upload.finish(True)
    assert not dialog.isVisible() and not path.exists()
    scheduled.notify.assert_called_once_with(
        tr.qt_misc_campaign_thanks(), parent=scheduled.mw
    )

    # Cancelling while the export runs skips the upload once it finishes.
    scheduled.profile[campaign.REMINDER] = 0
    transfer.prepare(scheduled.mw, automatic=False)
    dialog = next(
        d for d in scheduled.mw.findChildren(transfer.TransferDialog) if d.isVisible()
    )
    dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel).click()
    assert not dialog.isVisible() and not transfer.busy()
    path, exported = scheduled.exports[-1]
    assert path.exists()
    exported()
    assert len(scheduled.uploads) == 1 and not path.exists()
    assert scheduled.profile[campaign.REMINDER] == 12345 + 86_400
    assert scheduled.notify.call_count == 1


def test_profile_close_stops_a_background_transfer(scheduled):
    from aqt import gui_hooks

    scheduled.result = None
    campaign.check_campaign(scheduled.mw)
    (upload,) = scheduled.uploads
    assert upload.started and transfer.busy()

    # The menu does not start a second transfer.
    campaign.check_campaign(scheduled.mw, manual=True)
    scheduled.campaign_tip.assert_called_once_with(
        scheduled.col.tr.qt_misc_campaign_upload_in_progress(), parent=scheduled.mw
    )
    assert len(scheduled.exports) == 1

    gui_hooks.profile_will_close()
    assert upload.stopped and not transfer.busy()
    assert not upload.path.parent.exists()
    # A late completion signal changes nothing.
    upload.finish(True)
    scheduled.tip.assert_not_called()
    assert transfer.LAST_REVIEW not in scheduled.profile

    # A profile closed mid-export removes the archive once the export ends.
    scheduled.defer_export = True
    scheduled.profile[campaign.REMINDER] = 0
    campaign.check_campaign(scheduled.mw)
    path, exported = scheduled.exports[-1]
    gui_hooks.profile_will_close()
    assert not transfer.busy() and path.exists()
    exported()
    assert len(scheduled.uploads) == 1 and not path.parent.exists()


@pytest.mark.parametrize("saved", [None, CONSENT_V4, *LEGACY_TICKS])
def test_every_upload_sends_the_saved_public_sharing_choice(scheduled, saved):
    if saved is not None:
        scheduled.profile[campaign.PUBLIC_SHARING] = saved
    # Only a tick of the current wording allows publishing.
    expected = saved == CONSENT_V4

    # Scheduled upload.
    campaign.check_campaign(scheduled.mw)
    # Manual upload, after the stored choice changed in between.
    transfer.prepare(scheduled.mw, automatic=False)
    scheduled.profile.pop(campaign.PUBLIC_SHARING, None)
    transfer.prepare(scheduled.mw, automatic=False)

    assert [u.public_sharing for u in scheduled.uploads] == [expected, expected, False]


@pytest.mark.parametrize(("public_sharing", "value"), [(True, "yes"), (False, "no")])
def test_upload_request_carries_the_public_sharing_header(
    tmp_path, monkeypatch, public_sharing, value
):
    from aqt import donation_upload

    created = {}

    class Upload:
        def __init__(self, path, broker, headers, limit):
            created["headers"] = headers

    monkeypatch.setattr(donation_upload, "CampaignUpload", Upload)
    transfer._upload(tmp_path / "collection.colpkg", "id", public_sharing)

    assert created["headers"]["X-Campaign-Public-Sharing"] == value
    # Sent whether the box is ticked or not.
    assert created["headers"]["X-Campaign-Consent-Text"] == CONSENT_V4


CAMPAIGN_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def show_invitation(app, mw, inspect, role=QDialogButtonBox.ButtonRole.RejectRole):
    from PyQt6.QtTest import QTest

    # Propagate failures to pytest outside the Qt callback, after closing the modal.
    result = Future()

    def answer():
        dialog = app.activeModalWidget()
        try:
            inspect(dialog)
            buttons = dialog.buttons
            button = next(b for b in buttons.buttons() if buttons.buttonRole(b) == role)
            QTest.mouseClick(button, campaign.Qt.MouseButton.LeftButton)
            assert not dialog.isVisible()
        except Exception as error:
            dialog.reject()
            result.set_exception(error)
        else:
            result.set_result(None)

    QTimer.singleShot(0, answer)
    campaign._invite(mw, campaign.Campaign(REQUEST_URL, None))
    result.result(timeout=0)


@pytest.fixture
def invitation_mw(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    mw = QWidget()
    col = Collection(str(tmp_path / "id.anki2"))
    mw.col = col
    mw.pm = SimpleNamespace(profile={}, save=Mock())
    use_tr(monkeypatch, col)
    yield app, mw
    col.close()
    mw.close()


def test_invitation_shows_an_existing_campaign_id_under_the_public_help(invitation_mw):
    app, mw = invitation_mw
    mw.col.set_config(campaign.COLLECTION_ID, CAMPAIGN_ID)
    seen = {}

    def inspect(dialog):
        layout = dialog.content
        order = [layout.itemAt(i).widget() for i in range(layout.count())]
        row = dialog.findChild(QWidget, "campaignId")
        public = dialog.findChild(campaign.QCheckBox, "campaignPublicSharing")
        # Directly under the public-sharing checkbox and its help.
        assert order.index(row) == order.index(public) + 2
        value = row.findChild(QLabel, "campaignIdValue")
        seen["text"] = value.text()
        seen["format"] = value.textFormat()
        seen["flags"] = value.textInteractionFlags()
        seen["help"] = row.findChild(QLabel, "campaignIdHelp").text()
        seen["button"] = row.findChild(QPushButton, "campaignIdCopy").text()

    show_invitation(app, mw, inspect)
    tr = mw.col.tr
    assert seen["text"] == tr.qt_misc_campaign_id(id=CAMPAIGN_ID)
    assert CAMPAIGN_ID in seen["text"]
    assert seen["format"] == campaign.Qt.TextFormat.PlainText
    assert (
        seen["flags"] & campaign.Qt.TextInteractionFlag.TextSelectableByMouse
    ) == campaign.Qt.TextInteractionFlag.TextSelectableByMouse
    assert seen["help"] == tr.qt_misc_campaign_id_help()
    assert seen["button"] == tr.qt_misc_campaign_id_copy()


@pytest.mark.parametrize("stored", [None, "", "not-a-uuid", 7])
def test_invitation_hides_the_campaign_id_without_creating_one(invitation_mw, stored):
    app, mw = invitation_mw
    if stored is not None:
        mw.col.set_config(campaign.COLLECTION_ID, stored)
    rows = []

    show_invitation(
        app, mw, lambda dialog: rows.extend(dialog.findChildren(QWidget, "campaignId"))
    )

    assert rows == []
    # Showing the dialog must not create or repair the ID.
    assert mw.col.get_config(campaign.COLLECTION_ID, None) == stored


def test_showing_the_campaign_id_leaves_the_collection_unchanged(invitation_mw):
    app, mw = invitation_mw
    mw.col.set_config(campaign.COLLECTION_ID, CAMPAIGN_ID)
    mtime = mw.col.db.scalar("select mod from col")
    config = mw.col.db.scalar("select count(*) from config")

    show_invitation(app, mw, lambda dialog: None)

    assert mw.col.get_config(campaign.COLLECTION_ID) == CAMPAIGN_ID
    assert mw.col.db.scalar("select mod from col") == mtime
    assert mw.col.db.scalar("select count(*) from config") == config


def test_copy_button_puts_only_the_campaign_id_on_the_clipboard(invitation_mw):
    app, mw = invitation_mw
    mw.col.set_config(campaign.COLLECTION_ID, CAMPAIGN_ID)
    app.clipboard().setText("before")

    def inspect(dialog):
        dialog.findChild(QPushButton, "campaignIdCopy").click()

    show_invitation(app, mw, inspect)

    assert app.clipboard().text() == CAMPAIGN_ID


@pytest.mark.parametrize(
    ("monthly", "stored", "shown"),
    [
        (True, CAMPAIGN_ID, True),
        (True, None, False),
        (False, CAMPAIGN_ID, False),
    ],
)
def test_preferences_show_the_campaign_id_only_for_monthly_donors_with_one(
    invitation_mw, monthly, stored, shown
):
    app, mw = invitation_mw
    if stored:
        mw.col.set_config(campaign.COLLECTION_ID, stored)
    mw.pm.profile[campaign.AUTO_UPLOAD] = monthly or None
    layout = QVBoxLayout()
    prefs = SimpleNamespace(
        prof=mw.pm.profile,
        mw=mw,
        form=SimpleNamespace(
            campaign_monthly=campaign.QCheckBox(),
            campaign_public=campaign.QCheckBox(),
            campaign_public_help=QLabel(),
            campaign_id_layout=layout,
        ),
        setup_network=Mock(),
        update_network=Mock(),
    )

    Preferences.setup_profile(prefs)

    assert layout.count() == int(shown)
    if shown:
        row = layout.itemAt(0).widget()
        assert row.findChild(QLabel, "campaignIdValue").text() == (
            mw.col.tr.qt_misc_campaign_id(id=CAMPAIGN_ID)
        )
        row.findChild(QPushButton, "campaignIdCopy").click()
        assert app.clipboard().text() == CAMPAIGN_ID
    assert mw.col.get_config(campaign.COLLECTION_ID, None) == stored


def open_sharing(scheduled):
    dialog = campaign.SharingDialog(scheduled.mw, scheduled.mw)
    dialog.show()
    scheduled.app.processEvents()
    return dialog


def save_sharing_dialog(dialog):
    next(
        b
        for b in dialog.findChildren(campaign.QPushButton)
        if b.text() == "Save preferences"
    ).click()


def test_changed_sharing_selection_resets_the_upload_checkpoint(scheduled):
    from aqt.qt import Qt

    newest = scheduled.col.db.scalar("select max(id) from revlog")
    scheduled.profile[transfer.LAST_REVIEW] = newest
    save_sharing_dialog(open_sharing(scheduled))
    assert scheduled.profile[transfer.LAST_REVIEW] == newest
    campaign.check_campaign(scheduled.mw)
    assert not scheduled.exports

    # Newly shared history can be older than the last uploaded review.
    scheduled.profile[campaign.REMINDER] = 0
    dialog = open_sharing(scheduled)
    (basic,) = dialog.types.findItems("Basic", Qt.MatchFlag.MatchExactly)
    basic.setCheckState(Qt.CheckState.Unchecked)
    save_sharing_dialog(dialog)
    assert transfer.LAST_REVIEW not in scheduled.profile
    campaign.check_campaign(scheduled.mw)
    assert len(scheduled.exports) == len(scheduled.uploads) == 1
    assert scheduled.profile[transfer.LAST_REVIEW] == newest


def test_selection_changed_during_upload_leaves_the_checkpoint_unset(scheduled):
    from aqt.qt import Qt

    scheduled.profile[transfer.LAST_REVIEW] = 1
    scheduled.result = None
    campaign.check_campaign(scheduled.mw)
    (upload,) = scheduled.uploads
    dialog = open_sharing(scheduled)
    (deck,) = dialog.decks.findItems("Default", Qt.MatchFlag.MatchExactly)
    deck.setCheckState(Qt.CheckState.Unchecked)
    save_sharing_dialog(dialog)
    upload.finish(True)
    assert not transfer.busy()
    scheduled.tip.assert_called_once()
    assert transfer.LAST_REVIEW not in scheduled.profile


@pytest.mark.parametrize("blocked_by", ["review", "disabled"])
def test_due_scheduled_upload_waits_for_the_deck_browser(
    scheduled, blocked_by, monkeypatch
):
    from aqt import gui_hooks

    hooks = list(gui_hooks.state_did_change._hooks)
    # A failed assertion must not leave the waiting hook for later tests.
    monkeypatch.setattr(gui_hooks.state_did_change, "_hooks", list(hooks))
    if blocked_by == "review":
        scheduled.mw.state = "review"
    else:
        scheduled.mw.setEnabled(False)
    campaign.check_campaign(scheduled.mw)
    assert not scheduled.exports
    gui_hooks.state_did_change("overview", "deckBrowser")
    assert not scheduled.exports

    scheduled.mw.state = "deckBrowser"
    scheduled.mw.setEnabled(True)
    gui_hooks.state_did_change("deckBrowser", "overview")
    assert len(scheduled.exports) == len(scheduled.uploads) == 1
    assert gui_hooks.state_did_change._hooks == hooks
    gui_hooks.state_did_change("deckBrowser", "overview")
    assert len(scheduled.exports) == 1


def test_invitation_outside_the_deck_browser_waits_for_the_next_startup(
    scheduled, monkeypatch
):
    from aqt import gui_hooks

    invite = Mock()
    monkeypatch.setattr(campaign, "_invite", invite)
    scheduled.profile.pop(campaign.AUTO_UPLOAD)
    hooks = list(gui_hooks.state_did_change._hooks)
    monkeypatch.setattr(gui_hooks.state_did_change, "_hooks", list(hooks))
    scheduled.mw.state = "review"
    campaign.check_campaign(scheduled.mw)
    assert gui_hooks.state_did_change._hooks == hooks
    invite.assert_not_called()


@pytest.mark.parametrize("ignored", [True, False])
def test_campaign_requests_ignore_netrc_logins_after_redirects(
    tmp_path, monkeypatch, ignored
):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from anki.httpclient import HttpClient

    monkeypatch.setenv("no_proxy", "*")
    netrc = tmp_path / "netrc"
    netrc.write_text(
        "machine 127.0.0.1 login donor password private-netrc-8672\n"
        "machine localhost login donor password private-netrc-8672\n"
    )
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", self.path.split("to=", 1)[1])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    same_host = f"http://127.0.0.1:{port}/page"
    other_host = f"http://localhost:{port}/page"
    try:
        with HttpClient() as client:
            if ignored:
                campaign.ignore_netrc(client.session)
            get = client.session.get
            get(f"http://127.0.0.1:{port}/redirect?to={same_host}").raise_for_status()
            bearer = {"Authorization": "Bearer token"}
            get(f"http://127.0.0.1:{port}/redirect?to={same_host}", headers=bearer)
            get(f"http://127.0.0.1:{port}/redirect?to={other_host}", headers=bearer)
    finally:
        server.shutdown()
        server.server_close()
    if not ignored:
        # The netrc file applies when nothing ignores it.
        assert seen[0][1] is not None and seen[0][1].startswith("Basic ")
        return
    assert [auth for _, auth in seen] == [
        None,
        None,
        "Bearer token",
        "Bearer token",
        "Bearer token",
        # Requests still strips credentials sent to another host.
        None,
    ]


@pytest.mark.parametrize("height", [672, 1008])
@pytest.mark.parametrize(
    "role",
    [
        QDialogButtonBox.ButtonRole.AcceptRole,
        QDialogButtonBox.ButtonRole.ActionRole,
        QDialogButtonBox.ButtonRole.RejectRole,
    ],
)
def test_invitation_actions_stay_accessible(invitation_mw, monkeypatch, height, role):
    from aqt.qt import QRect, QToolButton

    app, mw = invitation_mw
    mw.col.set_config(campaign.COLLECTION_ID, CAMPAIGN_ID)
    prepare = Mock()
    monkeypatch.setattr(transfer, "prepare", prepare)
    # 1920x1080 with the taskbar excluded, at 150% and 100% scaling.
    avail = QRect(0, 0, 1280 if height == 672 else 1920, height)
    monkeypatch.setattr(
        campaign.CampaignDialog, "_available_geometry", lambda self: avail
    )

    def inspect(dialog):
        app.processEvents()
        assert avail.contains(dialog.frameGeometry())
        area = dialog.scroll_area
        scrollbar = area.verticalScrollBar()
        collapsed_max = scrollbar.maximum()
        assert not area.isAncestorOf(dialog.buttons)
        dialog.findChild(QToolButton).click()
        app.processEvents()
        assert avail.contains(dialog.frameGeometry())
        if height == 672:
            assert collapsed_max > 0
            assert scrollbar.maximum() > collapsed_max
        assert area.horizontalScrollBar().maximum() == 0
        buttons = dialog.buttons.buttons()
        assert len(buttons) == 3
        positions = [b.mapToGlobal(b.rect().topLeft()) for b in buttons]
        scrollbar.setValue(scrollbar.maximum())
        app.processEvents()
        row = dialog.findChild(QWidget, "campaignId")
        assert (
            area.viewport()
            .rect()
            .contains(row.mapTo(area.viewport(), row.rect().bottomLeft()))
        )
        for button, pos in zip(buttons, positions, strict=True):
            assert button.mapToGlobal(button.rect().topLeft()) == pos
            assert avail.contains(QRect(pos, button.size()))
            assert button.isVisible() and button.isEnabled()
            assert (
                dialog.childAt(button.mapTo(dialog, button.rect().center())) is button
            )

    show_invitation(app, mw, inspect, role)
    if role == QDialogButtonBox.ButtonRole.AcceptRole:
        prepare.assert_called_once_with(mw, automatic=False)
    else:
        prepare.assert_not_called()
        if role == QDialogButtonBox.ButtonRole.ActionRole:
            assert mw.pm.profile[campaign.REMINDER] is None
        else:
            assert mw.pm.profile[campaign.REMINDER] > 0


@pytest.mark.parametrize("height", [672, 1008])
def test_invitation_fits_a_wide_campaign_id(invitation_mw, monkeypatch, height):
    from aqt.qt import QRect, QToolButton

    app, mw = invitation_mw
    mw.col.set_config(campaign.COLLECTION_ID, CAMPAIGN_ID)
    # Model a wider system font without depending on the host's font metrics.
    mw.setStyleSheet("QWidget#campaignId { min-width: 710px; }")
    avail = QRect(0, 0, 1280, height)
    monkeypatch.setattr(
        campaign.CampaignDialog, "_available_geometry", lambda self: avail
    )

    def inspect(dialog):
        area = dialog.scroll_area
        for expanded in (False, True):
            dialog.findChild(QToolButton).setChecked(expanded)
            app.processEvents()
            assert avail.contains(dialog.frameGeometry())
            assert area.viewport().width() >= 710
            assert area.horizontalScrollBar().maximum() == 0

    show_invitation(app, mw, inspect)


def test_invitation_has_no_scrollbar_on_tall_screen(invitation_mw, monkeypatch):
    from aqt.qt import QRect, QToolButton

    app, mw = invitation_mw
    avail = QRect(0, 0, 1920, 1400)
    monkeypatch.setattr(
        campaign.CampaignDialog, "_available_geometry", lambda self: avail
    )

    def inspect(dialog):
        app.processEvents()
        assert avail.contains(dialog.frameGeometry())
        scrollbar = dialog.scroll_area.verticalScrollBar()
        assert scrollbar.maximum() == 0
        collapsed_height = dialog.height()

        toggle = dialog.findChild(QToolButton)
        assert toggle is not None
        toggle.click()
        app.processEvents()
        assert avail.contains(dialog.frameGeometry())
        assert dialog.height() > collapsed_height
        assert scrollbar.maximum() == 0

    show_invitation(app, mw, inspect)


def test_short_campaign_dialog_stays_compact(invitation_mw, monkeypatch):
    from aqt.qt import QRect

    app, mw = invitation_mw
    avail = QRect(0, 0, 1280, 672)
    monkeypatch.setattr(
        campaign.CampaignDialog, "_available_geometry", lambda self: avail
    )

    dialog = campaign.CampaignDialog(
        mw,
        mw.col.tr.qt_misc_campaign_large_monthly_consent(),
        mw.col.tr.qt_misc_campaign_upload(),
    )
    try:
        dialog.show()
        app.processEvents()
        assert avail.contains(dialog.frameGeometry())
        assert dialog.height() < 350
        assert dialog.scroll_area.verticalScrollBar().maximum() == 0
    finally:
        dialog.close()
