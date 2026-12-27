# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import io
import json
import os.path
from collections.abc import Callable
from concurrent.futures import Future
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from zipfile import ZipFile

import pytest
from mock import MagicMock

import anki.lang
import aqt.addons
from anki.collection import AddonInfo
from aqt import gui_hooks
from aqt.addon_browser import Description
from aqt.addons import (
    AddonManager,
    ChooseAddonsToUpdateDialog,
    ChooseAddonsToUpdateList,
    DownloadError,
    DownloadOk,
    InstallOk,
    check_and_prompt_for_updates,
    download_addon,
    download_and_install_addon,
    package_name_valid,
)
from aqt.main import AnkiQt
from aqt.progress import ProgressManager
from aqt.qt import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QEventLoop,
    QImage,
    QItemSelectionModel,
    QListWidget,
    Qt,
    QTextDocument,
    QTimer,
    QUrl,
    QWidget,
)
from aqt.taskman import TaskManager


@pytest.fixture
def update_check(monkeypatch, addon_manager, app):
    callbacks = []
    timers = []
    finished = []
    addon_manager.mw = SimpleNamespace(
        col=object(),
        progress=SimpleNamespace(
            single_shot=lambda _ms, callback, **_kwargs: timers.append(callback)
        ),
    )
    monkeypatch.setattr(
        aqt.addons,
        "check_for_updates",
        lambda _mgr, callback: callbacks.append(callback),
    )
    monkeypatch.setattr(QApplication, "activeModalWidget", lambda: None)
    try:
        yield addon_manager, callbacks, timers, finished
    finally:
        gui_hooks.profile_will_close()
        app.processEvents()


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_update_check_does_not_repeat_while_waiting_for_a_prompt(
    update_check, monkeypatch
) -> None:
    mgr, callbacks, timers, finished = update_check
    prompts = []
    monkeypatch.setattr(
        aqt.addons,
        "handle_update_info",
        lambda _parent, _mgr, _items, on_done, _requested: prompts.append(on_done),
    )
    check_and_prompt_for_updates(
        mgr.mw, mgr, lambda log: finished.append(("first", log))
    )
    check_and_prompt_for_updates(
        mgr.mw, mgr, lambda log: finished.append(("second", log))
    )
    assert len(callbacks) == 1

    callbacks[0]([])
    assert prompts == []
    timers.pop()()
    check_and_prompt_for_updates(
        mgr.mw, mgr, lambda log: finished.append(("third", log))
    )
    assert len(prompts) == 1
    assert len(callbacks) == 1
    assert finished == []

    prompts[0]([])
    prompts[0]([])
    assert finished == [("first", []), ("second", []), ("third", [])]
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)
    assert len(callbacks) == 2


def test_update_check_raises_visible_prompt(update_check, monkeypatch) -> None:
    mgr, callbacks, _timers, finished = update_check
    calls = []

    class Prompt:
        def isVisible(self) -> bool:
            return True

        def raise_(self) -> None:
            calls.append("raise")

        def activateWindow(self) -> None:
            calls.append("activate")

    monkeypatch.setattr(aqt.addons, "ChooseAddonsToUpdateDialog", Prompt)
    monkeypatch.setattr(QApplication, "topLevelWidgets", lambda: [Prompt()])
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)

    assert calls == ["raise", "activate"]
    assert len(callbacks) == 1
    assert finished == []


@pytest.mark.parametrize("close_profile", [False, True])
def test_update_check_skips_prompt_for_a_previous_collection(
    update_check, monkeypatch, close_profile: bool
) -> None:
    mgr, callbacks, timers, finished = update_check
    prompts = []
    monkeypatch.setattr(
        aqt.addons, "handle_update_info", lambda *args: prompts.append(args)
    )
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)
    waiter_finished: list[list[aqt.addons.DownloadLogEntry]] = []
    check_and_prompt_for_updates(mgr.mw, mgr, waiter_finished.append)
    callbacks.pop()([])
    if close_profile:
        gui_hooks.profile_will_close()
    mgr.mw.col = object()
    timers.pop()()

    assert prompts == []
    assert finished == ([] if close_profile else [[]])
    assert waiter_finished == ([] if close_profile else [[]])
    assert mgr._update_check_waiters == []
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)
    assert len(callbacks) == 1


def test_update_check_cancellation_preserves_other_profile_close_hooks(
    update_check,
) -> None:
    mgr, _callbacks, _timers, finished = update_check
    closed = []
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)
    on_close = lambda: closed.append(True)
    gui_hooks.profile_will_close.append(on_close)
    try:
        gui_hooks.profile_will_close()
        assert closed == [True]
        assert not mgr._update_check_in_progress
    finally:
        gui_hooks.profile_will_close.remove(on_close)


def test_update_check_started_before_profile_open_uses_the_opened_collection(
    update_check, monkeypatch
) -> None:
    mgr, callbacks, timers, finished = update_check
    mgr.mw.col = None
    monkeypatch.setattr(
        aqt.addons,
        "handle_update_info",
        lambda _parent, _mgr, _items, on_done, _requested: on_done([]),
    )
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append)
    mgr.mw.col = object()
    callbacks.pop()([])
    timers.pop()()

    assert finished == [[]]
    assert not mgr._update_check_in_progress


def test_automatic_update_check_finishes_when_updates_are_disabled(
    update_check,
) -> None:
    mgr, callbacks, timers, finished = update_check
    mgr.get_updated_addons = lambda _items: [AddonInfo(id=123)]
    mgr.addon_meta = lambda _id: SimpleNamespace(update_enabled=False)
    check_and_prompt_for_updates(mgr.mw, mgr, finished.append, requested_by_user=False)
    callbacks.pop()([])
    timers.pop()()

    assert finished == [[]]
    assert not mgr._update_check_in_progress


def _wait_for_ui(condition: Callable[[], bool]) -> None:
    loop = QEventLoop()
    poll = QTimer()
    poll.timeout.connect(lambda: loop.quit() if condition() else None)
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    poll.start(10)
    timeout.start(5_000)
    try:
        if not condition():
            loop.exec()
        assert condition(), "Qt did not reach the expected UI state"
    finally:
        poll.stop()
        timeout.stop()


@pytest.mark.parametrize("choice", ["accept", "cancel", "close"])
def test_update_prompt_waits_for_rwkv_modals_and_closes_before_completion(
    monkeypatch, addon_manager, app, choice: str
) -> None:
    from PyQt6.QtTest import QTest

    mw = cast(Any, QWidget())
    mw.app = app
    mw.pm = SimpleNamespace(meta={})
    mw.col = object()
    mw.weakref = lambda: mw
    mw.inMainThread = lambda: True
    mw.progress = ProgressManager(mw)
    mw.taskman = TaskManager(mw)
    mw.show()
    addon_manager.mw = mw
    addon = AddonInfo(id=123, modified=1)
    addon_manager.get_updated_addons = lambda _items: [addon]
    addon_manager.update_supported_versions = lambda _items: None
    addon_manager.addon_meta = lambda _id: SimpleNamespace(
        update_enabled=True, human_name=lambda: "Test add-on"
    )
    addon_manager.write_addon_meta = lambda _meta: None
    monkeypatch.setattr(aqt.addons, "restoreGeom", lambda *_args: None)
    monkeypatch.setattr(aqt.addons, "saveGeom", lambda *_args: None)
    monkeypatch.setattr(
        aqt.addons,
        "tr",
        SimpleNamespace(
            addons_choose_update_window_title=lambda: "Add-on Updates",
            addons_the_following_addons_have_updates_available=lambda: (
                "Updates available"
            ),
            addons_choose_update_update_all=lambda: "Update all",
        ),
    )
    monkeypatch.setattr(
        aqt.addons, "check_for_updates", lambda _mgr, callback: callback([addon])
    )
    finished = []

    def visible_prompts() -> list[ChooseAddonsToUpdateDialog]:
        return [
            widget
            for widget in app.topLevelWidgets()
            if isinstance(widget, ChooseAddonsToUpdateDialog) and widget.isVisible()
        ]

    def download(_parent, _mgr, ids, on_done, _client) -> None:
        assert ids == [123]
        assert visible_prompts() == []
        on_done([])

    monkeypatch.setattr(aqt.addons, "download_addons", download)
    scheduled = []
    single_shot = mw.progress.single_shot

    def observe_timer(ms, callback, requires_collection=True) -> None:
        scheduled.append(callback)
        single_shot(ms, callback, requires_collection)

    monkeypatch.setattr(mw.progress, "single_shot", observe_timer)
    rwkv_prompt = QDialog(mw)
    rwkv_prompt.setWindowTitle("RWKV State Cache")
    rwkv_prompt.setWindowModality(Qt.WindowModality.ApplicationModal)
    rwkv_prompt.show()
    try:
        _wait_for_ui(lambda: app.activeModalWidget() is rwkv_prompt)
        check_and_prompt_for_updates(mw, addon_manager, finished.append)
        _wait_for_ui(lambda: len(scheduled) >= 2)
        assert visible_prompts() == []

        # Choosing a rebuild replaces the question with modal progress.
        rwkv_prompt.reject()
        progress = mw.progress.start(
            parent=mw,
            label="Building RWKV state cache...",
            title="RWKV State Cache",
            immediate=True,
        )
        # The offscreen platform has no native focus window for the show timer.
        mw.progress._showWin()
        _wait_for_ui(lambda: app.activeModalWidget() is progress)
        assert visible_prompts() == []
        mw.progress.finish()
        _wait_for_ui(lambda: len(visible_prompts()) == 1)
        dialog = visible_prompts()[0]
        assert app.activeModalWidget() is None
        if choice == "close":
            dialog.close()
        else:
            buttons = dialog.findChild(QDialogButtonBox)
            assert buttons is not None
            button = buttons.button(
                QDialogButtonBox.StandardButton.Ok
                if choice == "accept"
                else QDialogButtonBox.StandardButton.Cancel
            )
            assert button is not None
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert finished == [[]]
        assert visible_prompts() == []
        assert not addon_manager._update_check_in_progress

        # A profile reload closes an unanswered prompt before another can open.
        check_and_prompt_for_updates(mw, addon_manager, finished.append)
        _wait_for_ui(lambda: len(visible_prompts()) == 1)
        gui_hooks.profile_will_close()
        mw.hide()
        AnkiQt._checkForUnclosedWidgets(mw)
        assert visible_prompts() == []
        assert finished == [[]]
        mw.col = object()
        check_and_prompt_for_updates(mw, addon_manager, finished.append)
        _wait_for_ui(lambda: len(visible_prompts()) == 1)
    finally:
        gui_hooks.profile_will_close()
        for dialog in visible_prompts():
            dialog.close()
        rwkv_prompt.close()
        if mw.progress.busy():
            mw.progress.clear()
            _wait_for_ui(lambda: not mw.progress.busy())
        mw.taskman._collection_executor.shutdown()
        mw.taskman._no_collection_executor.shutdown()
        mw.close()
        app.processEvents()


def test_readMinimalManifest():
    assertReadManifest(
        '{"package": "yes", "name": "no"}', {"package": "yes", "name": "no"}
    )


def test_readExtraKeys():
    assertReadManifest(
        '{"package": "a", "name": "b", "mod": 3, "conflicts": ["d", "e"]}',
        {"package": "a", "name": "b", "mod": 3, "conflicts": ["d", "e"]},
    )


def test_invalidManifest():
    assertReadManifest('{"one": 1}', {})


def test_mustHaveName():
    assertReadManifest('{"package": "something"}', {})


def test_mustHavePackage():
    assertReadManifest('{"name": "something"}', {})


def test_invalidJson():
    assertReadManifest("this is not a JSON dictionary", {})


def test_missingManifest():
    assertReadManifest(
        '{"package": "what", "name": "ever"}', {}, nameInZip="not-manifest.bin"
    )


def test_ignoreExtraKeys():
    assertReadManifest(
        '{"package": "a", "name": "b", "game": "c"}', {"package": "a", "name": "b"}
    )


def test_conflictsMustBeStrings():
    assertReadManifest(
        '{"package": "a", "name": "b", "conflicts": ["c", 4, {"d": "e"}]}', {}
    )


def assertReadManifest(contents, expectedManifest, nameInZip="manifest.json"):
    with TemporaryDirectory() as td:
        zfn = os.path.join(td, "addon.zip")
        with ZipFile(zfn, "w") as zfile:
            zfile.writestr(nameInZip, contents)

        adm = AddonManager(MagicMock())

        with ZipFile(zfn, "r") as zfile:
            assert adm.readManifestFile(zfile) == expectedManifest


def test_package_name_validation():
    assert not package_name_valid("")
    assert not package_name_valid("/")
    assert not package_name_valid("a/b")
    assert not package_name_valid("..")
    assert package_name_valid("ab")


@pytest.fixture
def addon_manager(tmp_path) -> AddonManager:
    adm = AddonManager(MagicMock())
    adm.mw.pm.addonFolder.return_value = tmp_path
    return adm


def test_install_prefers_packaged_name(addon_manager):
    data = io.BytesIO()
    with ZipFile(data, "w") as zfile:
        zfile.writestr(
            "manifest.json",
            '{"package": "12345", "name": "Packaged & Name"}',
        )

    result = addon_manager.install(
        data, manifest={"package": "12345", "name": "Fallback Name"}
    )

    assert isinstance(result, InstallOk)
    assert result.name == "Packaged & Name"


def _addon_download(data: bytes, filename: str = "Fallback_Name.zip") -> DownloadOk:
    return DownloadOk(
        data=data,
        filename=filename,
        mod_time=0,
        min_point_version=0,
        max_point_version=0,
        branch_index=0,
    )


def test_download_prefers_packaged_name(monkeypatch, addon_manager):
    data = io.BytesIO()
    with ZipFile(data, "w") as zfile:
        zfile.writestr(
            "manifest.json",
            '{"package": "12345", "name": "Packaged & Name"}',
        )

    monkeypatch.setattr(
        "aqt.addons.download_addon",
        lambda _client, _id: _addon_download(data.getvalue()),
    )

    _, result = download_and_install_addon(addon_manager, MagicMock(), 12345)

    assert isinstance(result, InstallOk)
    assert result.name == "Packaged & Name"


def test_download_falls_back_to_filename_name(monkeypatch, addon_manager):
    data = io.BytesIO()
    with ZipFile(data, "w") as zfile:
        zfile.writestr("__init__.py", "")

    monkeypatch.setattr(
        "aqt.addons.download_addon",
        lambda _client, _id: _addon_download(data.getvalue()),
    )

    _, result = download_and_install_addon(addon_manager, MagicMock(), 12345)

    assert isinstance(result, InstallOk)
    assert result.name == "Fallback Name"


def test_install_extracts_safe_files(tmp_path, addon_manager):
    zfn = os.path.join(tmp_path, "addon.zip")
    with ZipFile(zfn, "w") as zfile:
        zfile.writestr("main.py", "content")
        zfile.writestr("../unsafe.txt", "content")
        zfile.writestr("subdir/helper.py", "content")
    with ZipFile(zfn) as zfile:
        addon_manager._install("12345", zfile)
    addon_dir = os.path.join(tmp_path, "12345")
    assert os.path.exists(os.path.join(addon_dir, "main.py"))
    assert os.path.exists(os.path.join(addon_dir, "subdir", "helper.py"))
    assert not os.path.exists(os.path.join(tmp_path, "unsafe.txt"))


def test_download_addon_rejects_bad_content_disposition():
    client = MagicMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-disposition": "inline; not-a-filename"}
    client.get.return_value = resp
    client.stream_content.return_value = b"data"

    result = download_addon(client, 123)

    assert isinstance(result, DownloadError)
    assert isinstance(result.exception, ValueError)
    assert "content-disposition" in str(result.exception)


def make_update_list(parent: QWidget) -> ChooseAddonsToUpdateList:
    anki.lang.set_lang("en")
    mgr = MagicMock()
    mgr.addon_meta.return_value.human_name.return_value = "Example add-on"
    updated_addons = [MagicMock(id=123, modified=0)]
    return ChooseAddonsToUpdateList(parent, mgr, updated_addons)


def test_update_list_uses_fusion_on_macos(qapp, monkeypatch):
    # Qt's native macOS style doesn't draw check indicators on macOS 27
    monkeypatch.setattr("aqt.addons.is_mac", True)
    parent = QWidget()

    addons_list = make_update_list(parent)

    assert addons_list.style().objectName() == "fusion"
    assert addons_list.style() is not QApplication.style()


def test_update_list_keeps_app_style_elsewhere(qapp, monkeypatch):
    monkeypatch.setattr("aqt.addons.is_mac", False)
    parent = QWidget()

    addons_list = make_update_list(parent)

    assert addons_list.style() is QApplication.style()


@pytest.fixture
def browser_manager(app, addon_manager, monkeypatch, tmp_path):
    anki.lang.set_lang("en")
    addon_manager.mw.pm.profile = {}
    addon_manager.mw.pm.meta = {}
    monkeypatch.setattr(aqt, "mw", addon_manager.mw)
    for module, name in (("1542952656", "Zulu"), ("local", "Alpha")):
        folder = tmp_path / module
        folder.mkdir()
        (folder / "__init__.py").touch()
        (folder / "meta.json").write_text('{"name":"' + name + '"}')
    monkeypatch.setattr(aqt.dialogs, "markClosed", lambda _: None)
    window = QWidget()
    addon_manager.mw = window
    window.pm = aqt.mw.pm
    window.taskman = MagicMock()
    return addon_manager


def test_addon_browser_preserves_selection_and_local_help(browser_manager, tmp_path):
    addon_manager = browser_manager
    window = addon_manager.mw
    folder = tmp_path / "1542952656"
    (folder / "README.md").write_text("# Instructions\n\n**Local** help")
    (folder / "config.md").write_text("Config help")
    addon_manager.web_dates["1542952656"] = 1700000000
    dialog = aqt.addons.AddonsDialog(addon_manager)
    try:
        table = dialog.form.addonTable
        table.sortItems(0, Qt.SortOrder.DescendingOrder)
        table.selectRow(0)
        assert dialog.selectedAddons() == ["1542952656"]
        assert table.item(0, 2).text() == "Update available"
        assert "Local help" in dialog.browser.preview.toPlainText()
        (folder / "README.md").unlink()
        dialog.redrawAddons()
        assert dialog.selectedAddons() == ["1542952656"]
        assert dialog.browser.preview.toPlainText() == "Config help"
        dialog.browser.toggle.click()
        assert dialog.browser.preview.isHidden()
        recommended = aqt.addons.RecommendedAddons(dialog)
        recommended.show()
        recommended.browser.table.selectAll()
        ids = recommended.selected_ids()
        assert 1542952656 not in ids
        assert 1635024181 in ids
        _, receive = window.taskman.run_in_background.call_args.args
        dates = Future()
        dates.set_result([AddonInfo(id=1635024181, modified=1700000000)])
        receive(dates)
        assert sorted(recommended.selected_ids()) == sorted(ids)
        assert addon_manager.web_dates["1635024181"] == 1700000000
        assert "1542952656" not in addon_manager.web_dates
        assert AddonManager(aqt.mw).web_dates["1635024181"] == 1700000000
        recommended.reject()
        late = Future()
        late.set_result([AddonInfo(id=1635024181, modified=1800000000)])
        receive(late)
        assert addon_manager.web_dates["1635024181"] == 1700000000
    finally:
        dialog.reject()


def test_package_markdown_tables_without_local_images(app, tmp_path):
    image = QImage(320, 340, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.red)
    path = tmp_path / "private.png"
    assert image.save(str(path))
    url = QUrl.fromLocalFile(str(path))
    (tmp_path / "README.md").write_text(
        f"| A | B |\n|---|---|\n| 1 | 2 |\n\n![image]({url.toString()})"
    )
    preview = Description()
    preview.show_help(tmp_path, "")
    preview.show()
    try:
        preview.grab()
        assert "<table" in preview.toHtml()
        resource = preview.document().resource(
            QTextDocument.ResourceType.ImageResource, url
        )
        assert resource.width() == 1
        assert preview.document().size().height() < image.height()
    finally:
        preview.close()


def test_addon_sort_and_row_hook(browser_manager, tmp_path, monkeypatch):
    for module, name, disabled, version in (
        ("160848019", "beta", False, "1.10"),
        ("218829258", "Aaron", True, "1.9"),
    ):
        folder = tmp_path / module
        folder.mkdir()
        (folder / "__init__.py").touch()
        (folder / "meta.json").write_text(
            json.dumps({"name": name, "disabled": disabled, "human_version": version})
        )
    browser_manager.web_dates.update(
        {"160848019": 1700000000, "1542952656": 1710000000}
    )
    dialog = aqt.addons.AddonsDialog(browser_manager)
    changed = MagicMock()
    monkeypatch.setattr(gui_hooks, "addons_dialog_did_change_selected_addon", changed)
    try:
        table = dialog.form.addonTable
        assert [a.dir_name for a in dialog.addons] == [
            "local",
            "160848019",
            "1542952656",
            "218829258",
        ]
        table.sortItems(1, Qt.SortOrder.DescendingOrder)
        assert [a.dir_name for a in dialog.addons[:2]] == ["1542952656", "160848019"]
        assert not table.tabKeyNavigation()
        table.sortItems(3, Qt.SortOrder.AscendingOrder)
        assert [a.human_version for a in dialog.addons if a.human_version] == [
            "1.9",
            "1.10",
        ]
        table.sortItems(4, Qt.SortOrder.AscendingOrder)
        assert [a.dir_name for a in dialog.addons] == [
            "local",
            "160848019",
            "218829258",
            "1542952656",
        ]
        table.setCurrentCell(1, 0)
        changed.reset_mock()
        table.setCurrentCell(1, 2)
        changed.assert_not_called()
        table.setCurrentCell(2, 2)
        changed.assert_called_once_with(dialog, dialog.addons[2])
    finally:
        dialog.reject()


@pytest.mark.parametrize("at_open", [True, False])
def test_legacy_addon_gets_classic_list_once(
    browser_manager, app, monkeypatch, at_open
):
    notice = MagicMock()
    monkeypatch.setattr(aqt.addons, "show_info", notice)
    seen = []

    def legacy(dialog, *args):
        seen.append(dialog.form.addonList.count())

    hook = (
        gui_hooks.addons_dialog_will_show
        if at_open
        else gui_hooks.addons_dialog_did_change_selected_addon
    )
    hook.append(legacy)
    try:
        dialog = aqt.addons.AddonsDialog(browser_manager)
        if not at_open:
            dialog.form.addonTable.sortItems(0, Qt.SortOrder.DescendingOrder)
            dialog.form.addonTable.setCurrentCell(0, 0)
            assert dialog.selectedAddons() == ["1542952656"]
        assert seen == [2]
        widget = dialog.form.addonList
        assert isinstance(widget, QListWidget)
        assert widget.isVisible() and not dialog.form.addonTable.isVisible()
        widget.setCurrentRow(1, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        selected = dialog.addons[1].dir_name
        dialog.redrawAddons()
        assert dialog.selectedAddons() == [selected]
        assert dialog.addons[widget.currentRow()].dir_name == selected
        app.processEvents()
        notice.assert_called_once()
        dialog.reject()
    finally:
        hook.remove(legacy)


def test_update_cache_distinguishes_empty_response_from_failure(
    browser_manager, monkeypatch
):
    mgr = browser_manager
    mgr.mw.col = object()
    mgr.web_dates.update({"1542952656": 10, "999": 20})
    monkeypatch.setattr(aqt.addons, "_fetch_update_info_batch", lambda ids: [])
    aqt.addons.check_for_updates(mgr, lambda _: None)
    fetch, receive = mgr.mw.taskman.run_in_background.call_args.args
    failure = Future()
    failure.set_exception(OSError("offline"))
    receive(failure)
    assert mgr.web_dates == {"1542952656": 10, "999": 20}
    success = Future()
    success.set_result(fetch())
    receive(success)
    assert mgr.web_dates == {"999": 20}


@pytest.mark.parametrize("mode", ["click", "shift", "already_selected"])
def test_click_switching_to_classic_targets_clicked_addon(
    browser_manager, app, monkeypatch, mode
):
    from PyQt6.QtTest import QTest

    monkeypatch.setattr(aqt.addons, "show_info", MagicMock())
    dialog = aqt.addons.AddonsDialog(browser_manager)
    table = dialog.form.addonTable
    app.processEvents()
    table.setCurrentCell(0, 0)
    assert dialog.selectedAddons() == ["local"]

    def legacy(dialog, addon):
        if addon.dir_name == "1542952656":
            dialog.form.addonList.count()

    hook = gui_hooks.addons_dialog_did_change_selected_addon
    hook.append(legacy)
    try:
        pos = table.visualItemRect(table.item(1, 0)).center()
        if mode == "already_selected":
            table.selectAll()
            QTest.mousePress(table.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        else:
            QTest.mouseClick(
                table.viewport(),
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.ShiftModifier
                if mode == "shift"
                else Qt.KeyboardModifier.NoModifier,
                pos=pos,
            )
        app.processEvents()
        assert not table.isVisible()
        if mode == "shift":
            assert set(dialog.selectedAddons()) == {"local", "1542952656"}
        else:
            assert dialog.selectedAddons() == ["1542952656"]
            assert dialog.selected_addon_meta().dir_name == "1542952656"
    finally:
        hook.remove(legacy)
        if mode == "already_selected":
            QTest.mouseRelease(dialog, Qt.MouseButton.LeftButton)
        dialog.reject()


def test_first_open_fetches_missing_dates_without_prompt(browser_manager, monkeypatch):
    mgr = browser_manager
    mgr.mw.pm.check_for_addon_updates.return_value = True
    fetch = MagicMock(return_value=[AddonInfo(id=1542952656, modified=1710000000)])
    monkeypatch.setattr(aqt.addons, "_fetch_update_info_batch", fetch)
    dialog = aqt.addons.AddonsDialog(mgr)
    monkeypatch.setattr(aqt.dialogs, "getInstance", lambda key: dialog)
    try:
        table = dialog.form.addonTable
        table.sortItems(1, Qt.SortOrder.DescendingOrder)
        table.selectRow(0)
        selected = dialog.selectedAddons()
        work, receive = mgr.mw.taskman.run_in_background.call_args.args
        result = Future()
        result.set_result(work())
        receive(result)
        fetch.assert_called_once_with([1542952656])
        assert table.item(0, 1).text() != "—"
        assert table.item(0, 2).text() == "Update available"
        assert dialog.selectedAddons() == selected
        assert table.item(1, 2).text() == "Installed"
        assert not mgr._update_check_in_progress
    finally:
        dialog.reject()
    reopened = aqt.addons.AddonsDialog(mgr)
    try:
        mgr.mw.taskman.run_in_background.assert_called_once()
    finally:
        reopened.reject()


@pytest.mark.parametrize("reason", ["disabled", "in_progress", "cached"])
def test_open_skips_unnecessary_checks(browser_manager, reason):
    mgr = browser_manager
    mgr.mw.pm.check_for_addon_updates.return_value = reason != "disabled"
    mgr._update_check_in_progress = reason == "in_progress"
    if reason == "cached":
        mgr.web_dates["1542952656"] = 1700000000
    dialog = aqt.addons.AddonsDialog(mgr)
    try:
        mgr.mw.taskman.run_in_background.assert_not_called()
    finally:
        dialog.reject()


def test_version_and_column_order(browser_manager, tmp_path):
    folder = tmp_path / "1542952656"
    (folder / "meta.json").write_text('{"name":"Zulu","human_version":"0.1.0"}')
    manifest = folder / "manifest.json"
    manifest.write_text('{"version":"0.2.0"}')
    dialog = aqt.addons.AddonsDialog(browser_manager)
    try:
        table = dialog.form.addonTable
        assert table.horizontalHeader().logicalIndex(0) == 4
        assert not table.isColumnHidden(4)
        assert table.horizontalHeader().logicalIndex(1) == 0
        assert table.item(1, 3).text() == "0.2.0"
        assert table.item(0, 3).text() == "—"
        manifest.write_text("invalid")
        dialog.redrawAddons()
        assert table.item(1, 3).text() == "0.1.0"
        table.hideColumn(4)
    finally:
        dialog.reject()
    reopened = aqt.addons.AddonsDialog(browser_manager)
    try:
        assert reopened.form.addonTable.isColumnHidden(4)
    finally:
        reopened.reject()


def test_markdown_heading_uses_palette_accent(app, tmp_path):
    from aqt.qt import QColor, QPalette

    (tmp_path / "README.md").write_text("# Title\n\nBody\n\n## Section\n\nMore text")
    preview = Description()
    palette = preview.palette()
    accent = QColor("#cc5500")
    palette.setColor(QPalette.ColorRole.Link, accent)
    preview.setPalette(palette)
    preview.show_help(tmp_path, "")
    doc = preview.document()
    assert doc.find("Title").charFormat().foreground().color() == accent
    assert doc.find("Section").charFormat().foreground().color() == accent
    assert doc.find("Body").charFormat().foreground().color() != accent


def test_silent_date_check_retries_after_failure_but_not_empty_response(
    browser_manager,
):
    mgr = browser_manager
    mgr.mw.pm.check_for_addon_updates.return_value = True
    addons = list(mgr.all_addon_meta())
    mgr.fetch_missing_dates(addons)
    mgr.fetch_missing_dates(addons)
    run = mgr.mw.taskman.run_in_background
    run.assert_called_once()
    failed = Future()
    failed.set_exception(OSError("offline"))
    run.call_args.args[1](failed)
    mgr.fetch_missing_dates(addons)
    assert run.call_count == 2
    empty = Future()
    empty.set_result([])
    run.call_args.args[1](empty)
    mgr.fetch_missing_dates(addons)
    assert run.call_count == 2
