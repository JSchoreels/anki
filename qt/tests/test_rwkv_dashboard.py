# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

import anki.lang
import aqt
from anki.collection import Collection, OpChanges
from anki.decks import DeckId
from aqt import gui_hooks
from aqt import rwkv_dashboard as dashboard
from aqt import rwkv_scheduler as scheduler
from aqt.qt import QApplication, Qt, QWidget, pyqtSignal
from aqt.rwkv_metrics import ReviewMetrics, read_metrics
from aqt.toolbar import Toolbar


class DashboardWindow(QWidget):
    rwkv_state_progress = pyqtSignal(str, int, int)


@pytest.fixture
def dashboard_window(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    anki.lang.set_lang("en")
    for hook in (
        gui_hooks.profile_did_open,
        gui_hooks.profile_will_close,
        gui_hooks.operation_did_execute,
        gui_hooks.sync_did_finish,
        gui_hooks.rwkv_state_did_prepare,
    ):
        monkeypatch.setattr(hook, "_hooks", [])
    mw: Any = DashboardWindow()
    mw.col = object()
    mw.toolbarWeb = Mock()
    mw.rwkv_dashboard = dashboard.RwkvDashboard(mw)
    mw.toolbar = Toolbar(mw, mw.toolbarWeb)
    yield mw
    mw.deleteLater()


def test_toolbar_draw_restores_unchanged_rwkv_status(dashboard_window: Any) -> None:
    mw = dashboard_window
    mw.rwkv_dashboard.status = ("ready", "Context loaded")

    # AnkiMorphs Recalc replaces the toolbar page without changing RWKV state.
    mw.toolbar.draw()

    update = mw.toolbarWeb.eval.call_args.args[0]
    assert '"ready"' in update
    assert "Context loaded" in update


def test_toolbar_tracks_rwkv_progress_and_completion_without_polling(
    dashboard_window: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mw = dashboard_window
    controller = mw.rwkv_dashboard
    controller.folder = tmp_path
    controller.enabled = True
    monkeypatch.setattr(scheduler, "_rwkv_resident_state_ready", lambda mw: True)
    for row in dashboard.state_files(tmp_path):
        (tmp_path / row["name"]).write_bytes(b"test")

    mw._rwkv_state_cache_loading = True
    mw.rwkv_state_progress.emit("Building", 1, 2)
    assert '"loading"' in mw.toolbarWeb.eval.call_args.args[0]

    mw._rwkv_state_cache_loading = False
    mw.toolbarWeb.reset_mock()
    gui_hooks.rwkv_state_did_prepare(Mock())
    mw.toolbarWeb.eval.assert_not_called()
    gui_hooks.rwkv_state_did_prepare(mw)
    assert '"ready"' in mw.toolbarWeb.eval.call_args.args[0]


def test_toolbar_tracks_rwkv_presets_on_profile_open_edit_and_sync(
    dashboard_window: Any, tmp_path: Path
) -> None:
    mw = dashboard_window
    mw.pm = SimpleNamespace(profileFolder=lambda: tmp_path)
    mw.reviewer = SimpleNamespace(mw=mw)
    mw.col = Mock()
    mw.col.decks.all_config.return_value = [{}]
    gui_hooks.profile_did_open()
    assert '"disabled"' in mw.toolbarWeb.eval.call_args.args[0]

    mw.col.decks.all_config.return_value = [{"rwkvReviewInstantOrderEnabled": True}]
    gui_hooks.operation_did_execute(OpChanges(deck_config=True), None)
    assert '"error"' in mw.toolbarWeb.eval.call_args.args[0]

    mw.col.decks.all_config.return_value = [{}]
    gui_hooks.sync_did_finish()
    assert '"disabled"' in mw.toolbarWeb.eval.call_args.args[0]
    gui_hooks.profile_will_close()
    assert mw.rwkv_dashboard.status is None
    assert not mw.rwkv_dashboard.timer.isActive()


def test_dashboard_opens_one_nonmodal_window_with_native_controls(
    dashboard_window: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mw = dashboard_window
    mw.pm = SimpleNamespace(profile={})
    mw.garbage_collect_on_dialog_finish = Mock()
    monkeypatch.setattr(aqt, "mw", mw)
    web: Any = QWidget()
    web.set_bridge_command = Mock()
    web.hide_while_preserving_layout = web.hide
    web.load_sveltekit_page = Mock()
    web.cleanup = Mock()
    monkeypatch.setattr(dashboard, "AnkiWebView", Mock(return_value=web))
    controller = mw.rwkv_dashboard
    controller.folder = tmp_path
    monkeypatch.setattr(controller, "_refresh_config", Mock())

    try:
        controller.open()
        window = controller.dialog
        assert window is not None and window.isVisible()
        assert window.windowType() == Qt.WindowType.Window
        assert window.windowModality() == Qt.WindowModality.NonModal
        assert window.windowFlags() & Qt.WindowType.WindowCloseButtonHint

        window.showMinimized()
        controller.open()
        assert controller.dialog is window
        assert not window.isMinimized()

        assert window.close()
        assert controller.dialog is None
        web.cleanup.assert_called_once()
    finally:
        if dialog := controller.dialog:
            dialog.close()


def test_daily_windows_include_partial_days_and_history_before_plot() -> None:
    today = date(2026, 12, 12)
    metrics = ReviewMetrics(today)
    metrics.add(today - timedelta(days=32), True, 0.6, None)
    metrics.add(today - timedelta(days=2), True, 0.7, None)
    metrics.add(today - timedelta(days=2), False, 0.9, None)
    metrics.add(today, True, None, None)
    daily = metrics.daily()
    assert [row["day"] for row in daily] == [-2, 0]
    assert daily[-1]["forecast"] is None
    assert daily[0]["forecast"] == pytest.approx(0.8)
    assert metrics.daily(2)[-1] == {
        "day": 0,
        "date": "2026-12-12",
        "start": "2026-12-10",
        "count": 2,
        "remembered": 1,
        "predictions": 1,
        "forecast": pytest.approx(0.9),
    }
    assert metrics.daily(10)[0]["count"] == 3
    assert metrics.daily(10)[-1]["start"] == "2026-11-10"


def test_matching_predictions_use_separate_calibration_bins_and_signed_errors() -> None:
    metrics = ReviewMetrics(date.today())
    metrics.add(date.today(), True, 0.9, 0.8)
    metrics.add(date.today(), False, 0.9, 0.8)
    metrics.add(date.today(), True, 0.9, None)
    metrics.add(date.today(), True, 0, 1)
    result = metrics.comparison()
    assert result["rwkv"][14] == {"first": 0.9, "second": 0.5, "count": 2}
    assert result["fsrs"][10] == {"first": 0.8, "second": 0.5, "count": 2}
    assert result["fsrs"][19]["first"] == 1
    assert result["um"] == [
        {"first": -1, "second": 0, "count": 1},
        {"first": 0.4, "second": pytest.approx(0.3), "count": 2},
    ]


def test_read_profile_caches_excludes_training_same_day_and_mismatched_folds(
    tmp_path: Path,
) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        notetype = col.models.current()
        assert notetype
        note = col.new_note(notetype)
        note.fields[0] = "dashboard"
        col.add_note(note, DeckId(1))
        cid = note.cards()[0].id
        first = datetime.now().replace(hour=12) - timedelta(days=10)

        def review(day: int, second: int = 0) -> int:
            rid = int((first + timedelta(days=day, seconds=second)).timestamp() * 1000)
            col.db.execute(
                "insert into revlog values (?,?,0,3,1,1,2500,1000,1)", rid, cid
            )
            return rid

        def cache(
            model: str,
            rid: int,
            role: str,
            prediction: float,
            source: str = "rwkv_review",
            updated: int = 1,
            fold: int = -1,
        ) -> None:
            col.db.execute(
                f"insert into retrievability_cache.search_stats_{model}_review_retrievability "
                "values (?,?,?,?,?,?)",
                rid,
                prediction,
                source,
                updated,
                role,
                fold,
            )

        review(0)
        live = review(1)
        cache("fsrs", live, "post_optimization", 0.8)
        cache("rwkv", live, "post_optimization", 0.9)
        cache("rwkv", live, "final_fit", 0.3, "rwkv_calibration_recompute", 2)
        cache("rwkv", review(1, 1), "post_optimization", 0.2)
        train = review(2)
        cache("fsrs", train, "post_optimization", 0.4)
        cache("rwkv", train, "test_fold", 0.5, fold=0)
        cache("rwkv", train, "final_fit", 0.6, "rwkv_calibration_train", 2)
        cache("rwkv", train, "final_fit", 0.7, "rwkv_calibration_recompute", 3)
        mismatch = review(3)
        cache("fsrs", mismatch, "validation_fold", 0.7, fold=1)
        cache("rwkv", mismatch, "test_fold", 0.6, fold=2)
        replay = review(4)
        cache("fsrs", replay, "post_optimization", 0.6)
        cache("rwkv", replay, "final_fit", 0.7, "rwkv_calibration_recompute")
        metrics = read_metrics(col)
        assert [row["predictions"] for row in metrics.daily()] == [0, 1, 0, 1, 1]
        assert metrics.daily()[1]["forecast"] == pytest.approx(0.9)
        assert sum(b["count"] for b in metrics.comparison()["um"]) == 2
    finally:
        col.close()


def test_status_tracks_build_missing_files_and_write_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anki.lang.set_lang("en")
    mw: Any = SimpleNamespace(loading=False)
    monkeypatch.setattr(scheduler, "rwkv_state_cache_loading", lambda mw: mw.loading)
    monkeypatch.setattr(scheduler, "_rwkv_resident_state_ready", lambda mw: True)
    monkeypatch.setattr(scheduler, "rwkv_state_declined", lambda mw: False)
    assert dashboard.state_status(mw, tmp_path, False)[0] == "disabled"
    assert dashboard.state_status(mw, tmp_path, True)[0] == "error"
    mw.loading = True
    assert dashboard.state_status(mw, tmp_path, True)[0] == "loading"
    for row in dashboard.state_files(tmp_path):
        assert row["size"] is None
        (tmp_path / row["name"]).write_bytes(b"test")
    mw.loading = False
    assert dashboard.state_status(mw, tmp_path, True)[0] == "ready"
    assert all(
        row["size"] == 4 and row["modified"] for row in dashboard.state_files(tmp_path)
    )
    mw._rwkv_state_write_error = "OSError"
    assert dashboard.state_status(mw, tmp_path, True)[0] == "error"
