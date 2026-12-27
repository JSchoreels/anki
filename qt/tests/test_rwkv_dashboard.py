# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import current_thread, main_thread
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, Mock

import pytest

import anki.lang
import aqt
from anki.collection import Collection, OpChanges
from anki.decks import DeckId
from aqt import gui_hooks
from aqt import rwkv_dashboard as dashboard
from aqt import rwkv_scheduler as scheduler
from aqt import rwkv_status as status
from aqt.qt import QApplication, Qt, QWidget, pyqtSignal
from aqt.rwkv import models, runtime_state
from aqt.rwkv.daily_recall import DailyReplay
from aqt.rwkv_metrics import ReviewMetrics, read_metrics
from aqt.rwkv_model import RwkvRuntimeModels
from aqt.toolbar import Toolbar


class DashboardWindow(QWidget):
    rwkv_state_progress = pyqtSignal(str, int, int)
    toolbar_loaded = pyqtSignal(bool)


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
        gui_hooks.rwkv_state_did_change,
    ):
        monkeypatch.setattr(hook, "_hooks", [])
    mw: Any = DashboardWindow()
    monkeypatch.setattr(aqt, "mw", mw)
    mw.col = object()
    mw.toolbarWeb = Mock()
    mw.toolbarWeb.loadFinished = mw.toolbar_loaded
    mw.rwkv_status = status.RwkvStatusMonitor(mw)
    mw.rwkv_status.timer.setInterval(60_000)
    mw.rwkv_dashboard = dashboard.RwkvDashboard(mw)
    mw.toolbar = Toolbar(mw, mw.toolbarWeb)
    yield mw
    gui_hooks.profile_will_close()
    mw.deleteLater()


@pytest.fixture
def enabled_window(dashboard_window: Any, tmp_path: Path) -> Any:
    mw = dashboard_window
    mw.rwkv_status.folder = tmp_path
    mw.rwkv_status.enabled = True
    for name in status.required_files(tmp_path):
        (tmp_path / name).write_bytes(b"test")
    return mw


def test_toolbar_draw_restores_unchanged_rwkv_status(dashboard_window: Any) -> None:
    mw = dashboard_window
    mw.rwkv_status.current = ("ready", "Context loaded")

    # AnkiMorphs Recalc replaces the toolbar page without changing RWKV state.
    mw.toolbar.draw()

    update = mw.toolbarWeb.eval.call_args.args[0]
    assert '"ready"' in update
    assert "Context loaded" in update

    mw.toolbarWeb.reset_mock()
    mw.toolbarWeb.loadFinished.emit(True)
    mw.toolbarWeb.eval.assert_called_once_with(update)


def test_toolbar_tracks_rwkv_progress_and_completion_without_polling(
    enabled_window: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    mw = enabled_window
    monkeypatch.setattr(scheduler, "_rwkv_resident_state_ready", lambda mw: True)

    mw._rwkv_state_cache_loading = True
    mw.rwkv_state_progress.emit("Building", 1, 2)
    assert '"loading"' in mw.toolbarWeb.eval.call_args.args[0]

    mw._rwkv_state_cache_loading = False
    mw.toolbarWeb.reset_mock()
    gui_hooks.rwkv_state_did_prepare(Mock())
    mw.toolbarWeb.eval.assert_not_called()
    gui_hooks.rwkv_state_did_prepare(mw)
    assert '"ready"' in mw.toolbarWeb.eval.call_args.args[0]


def test_worker_recovery_publishes_latest_status_once_on_main_thread(
    enabled_window: Any, qapp: QApplication
) -> None:
    mw = enabled_window
    changes = []
    gui_hooks.rwkv_state_did_change.append(
        lambda window, state, message: changes.append(
            (state, message, current_thread())
        )
    )
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(
            scheduler._set_rwkv_state_cache_recovery_scheduled, mw, True
        ).result()
        assert changes == []
        qapp.processEvents()
        assert changes == [("loading", "Preparing RWKV state…", main_thread())]

        def finish_recovery() -> None:
            scheduler._set_rwkv_state_cache_recovery_scheduled(mw, False)
            scheduler._set_rwkv_state_cache_recovery_failed(mw, True)

        worker.submit(finish_recovery).result()
        qapp.processEvents()
    assert changes[1:] == [("error", "RWKV state could not be built.", main_thread())]

    scheduler._set_rwkv_state_cache_recovery_failed(mw, False)
    scheduler.mark_rwkv_state_declined(mw, source="startup prompt")
    qapp.processEvents()
    assert changes[2:] == [("error", "The state build was postponed.", main_thread())]


def test_resident_state_and_file_changes_share_one_status_hook(
    enabled_window: Any, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    mw = enabled_window
    mw.col = SimpleNamespace(db=object())
    reviewer = SimpleNamespace(mw=mw)
    backend = Mock()
    key = (id(backend), id(mw.col))
    monkeypatch.setattr(runtime_state, "_reviewer_backend", backend)
    monkeypatch.setitem(runtime_state._reviewer_backend_warmup_states, key, None)
    changes = []
    gui_hooks.rwkv_state_did_change.append(
        lambda window, state, message: changes.append(state)
    )
    monitor = mw.rwkv_status
    monitor.refresh()
    with scheduler._temporary_reviewer_backend_operation(
        reviewer,
        backend,
        cache_snapshot=lambda: b"state",
        restore_cache_snapshot=Mock(),
    ):
        qapp.processEvents()
        assert changes == ["ready", "loading"]
    qapp.processEvents()
    assert changes == ["ready", "loading", "ready"]

    gui_hooks.rwkv_state_did_prepare(mw)
    monitor.timer.timeout.emit()
    assert changes == ["ready", "loading", "ready"]
    store = monitor.folder / scheduler._RWKV_STATE_CACHE_STORE_FILE
    store.write_bytes(b"")
    monitor.timer.timeout.emit()
    store.write_bytes(b"restored")
    monitor.timer.timeout.emit()
    assert changes[3:] == ["error", "ready"]


def test_queued_status_check_does_not_follow_a_profile_switch(
    enabled_window: Any, qapp: QApplication
) -> None:
    mw = enabled_window
    scheduler._set_rwkv_state_cache_loading(mw, True)
    gui_hooks.profile_will_close()
    mw.col = object()
    qapp.processEvents()
    mw.toolbarWeb.eval.assert_not_called()
    assert mw.rwkv_status.current is None


def test_warmup_start_during_status_check_does_not_publish_a_cold_error(
    enabled_window: Any, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    mw = enabled_window
    changes = []
    gui_hooks.rwkv_state_did_change.append(
        lambda window, state, message: changes.append(state)
    )

    def started_during_file_check(window: Any) -> bool:
        scheduler._set_rwkv_state_cache_loading(window, True)
        return False

    monkeypatch.setattr(
        scheduler, "_rwkv_resident_state_ready", started_during_file_check
    )
    mw.rwkv_status.refresh()
    qapp.processEvents()
    assert changes == ["loading"]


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
    assert mw.rwkv_status.current is None
    assert not mw.rwkv_status.timer.isActive()


@pytest.fixture
def open_dashboard(
    dashboard_window: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    mw = dashboard_window
    mw.pm = SimpleNamespace(profile={})
    mw.garbage_collect_on_dialog_finish = Mock()
    web: Any = QWidget()
    web.set_bridge_command = Mock()
    web.hide_while_preserving_layout = web.hide
    web.load_sveltekit_page = Mock()
    web.cleanup = Mock()
    web.eval = Mock()
    monkeypatch.setattr(dashboard, "AnkiWebView", Mock(return_value=web))
    controller = mw.rwkv_dashboard
    mw.rwkv_status.folder = tmp_path
    monkeypatch.setattr(mw.rwkv_status, "refresh_config", Mock())

    try:
        controller.open()
        yield controller.dialog
    finally:
        if dialog := controller.dialog:
            dialog.close()


def test_dashboard_opens_one_nonmodal_window_with_native_controls(
    open_dashboard: Any,
) -> None:
    window = open_dashboard
    controller = window.owner
    assert window.isVisible()
    assert window.windowType() == Qt.WindowType.Window
    assert window.windowModality() == Qt.WindowModality.NonModal
    assert window.windowFlags() & Qt.WindowType.WindowCloseButtonHint

    window.showMinimized()
    controller.open()
    assert controller.dialog is window
    assert not window.isMinimized()

    assert window.close()
    assert controller.dialog is None
    window.web.cleanup.assert_called_once()


@pytest.mark.parametrize("saved_size", [(100, 30), (600, 500)])
def test_dashboard_reopens_at_a_usable_size(
    open_dashboard: Any, saved_size: tuple[int, int]
) -> None:
    controller = open_dashboard.owner
    open_dashboard.mw.progress = Mock()
    open_dashboard.close()
    previous = QWidget()
    previous.resize(*saved_size)
    dashboard.saveGeom(previous, dashboard.RwkvDashboardDialog.DIALOG_KEY)

    controller.open()

    window = controller.dialog
    if saved_size == (100, 30):
        assert window.width() >= 400
        assert window.height() >= 300
    else:
        assert window.size() == previous.size()


def test_dashboard_uses_default_size_when_qt_rejects_geometry(
    open_dashboard: Any,
) -> None:
    controller = open_dashboard.owner
    default_size = open_dashboard.size()
    profile = open_dashboard.mw.pm.profile
    open_dashboard.mw.progress = Mock()
    open_dashboard.close()
    (geometry_key,) = profile
    profile[geometry_key] = b"invalid"

    controller.open()

    assert controller.dialog.size() == default_size


def test_workload_streams_results_and_cancels_only_its_active_job(
    open_dashboard: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = open_dashboard
    window.ready = True
    window.monitor.current = ("ready", "Context loaded")
    start = Mock(side_effect=[{"phase": "running", "job_id": n} for n in (1, 2, 3)])
    cancel = Mock()
    poll = Mock(
        side_effect=[
            {"phase": "running", "job_id": 1, "partial_result": {"partial": True}},
            {"phase": "complete", "result": {"days": 14, "groups": []}},
        ]
    )
    monkeypatch.setattr(scheduler, "rwkv_workload_forecast_available", lambda mw: True)
    monkeypatch.setattr(scheduler, "start_rwkv_workload_forecast", start)
    monkeypatch.setattr(scheduler, "rwkv_workload_forecast_progress", poll)
    monkeypatch.setattr(scheduler, "cancel_rwkv_workload_forecast", cancel)
    command = window.web.set_bridge_command.call_args.args[0]
    command("rwkv:workload:14:5:9007199254740993:0:tag:French")
    start.assert_called_once_with(
        window.mw,
        days=14,
        paths=5,
        study_deck_id=9007199254740993,
        review_limit=0,
        include_memorized=True,
        search="tag:French",
        on_done=ANY,
    )
    window.workload_timer.timeout.emit()
    poll.assert_called_once_with(1)
    assert '"partial": true' in window.web.eval.call_args.args[0]
    window.workload_timer.timeout.emit()
    assert '"days": 14' in window.web.eval.call_args.args[0]
    assert not window.workload_timer.isActive()
    cancel.assert_not_called()

    command("rwkv:workload:7:3:::")
    assert start.call_args.kwargs["review_limit"] is None
    command("rwkv:cancel")
    cancel.assert_called_once_with(2)
    assert not window.workload_timer.isActive()
    command("rwkv:workload:7:3:::")
    window.close()
    cancel.assert_called_with(3)


def test_workload_shows_the_result_as_soon_as_it_is_ready(
    open_dashboard: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = open_dashboard
    window.ready = True
    window.monitor.current = ("ready", "Context loaded")
    start = Mock(return_value={"phase": "running", "job_id": 1})
    poll = Mock(return_value={"phase": "complete", "result": {"days": 7}})
    monkeypatch.setattr(scheduler, "rwkv_workload_forecast_available", lambda mw: True)
    monkeypatch.setattr(scheduler, "start_rwkv_workload_forecast", start)
    monkeypatch.setattr(scheduler, "rwkv_workload_forecast_progress", poll)
    monkeypatch.setattr(scheduler, "cancel_rwkv_workload_forecast", Mock())
    window.mw.taskman = SimpleNamespace(run_on_main=lambda call: call())
    command = window.web.set_bridge_command.call_args.args[0]
    command("rwkv:workload:7:3:::")
    on_done = start.call_args.kwargs["on_done"]
    on_done()
    assert '"days": 7' in window.web.eval.call_args.args[0]
    assert not window.workload_timer.isActive()

    # A forecast that ends after its window closed is ignored.
    command("rwkv:workload:7:3:::")
    window.close()
    poll.reset_mock()
    on_done()
    poll.assert_not_called()


def test_daily_windows_include_partial_days_and_history_before_plot() -> None:
    today = date(2026, 12, 12)
    metrics = ReviewMetrics(today)
    metrics.add(today - timedelta(days=32), True, 0.6, None)
    metrics.add(today - timedelta(days=2), True, 0.7, None)
    metrics.add(today - timedelta(days=2), False, 0.9, None)
    metrics.add(today, True, None, None)
    daily = metrics.daily()
    assert [row["day"] for row in daily] == [-2, -1, 0]
    assert daily[1]["count"] == daily[1]["predictions"] == 0
    assert daily[1]["forecast"] is None
    assert daily[-1]["forecast"] is None
    assert daily[-1]["actual"] is None
    assert daily[0]["actual"] == 0.5
    assert daily[0]["forecast"] == pytest.approx(0.8)
    assert metrics.daily(2)[-1] == {
        "day": 0,
        "date": "2026-12-12",
        "start": "2026-12-10",
        "count": 2,
        "actual": 0.0,
        "predictions": 1,
        "forecast": pytest.approx(0.9),
    }
    assert metrics.daily(10)[0]["count"] == 3
    assert metrics.daily(10)[-1]["start"] == "2026-11-10"


def test_daily_and_rolling_recall_only_use_answers_with_rwkv_predictions() -> None:
    today = date(2026, 12, 12)
    metrics = ReviewMetrics(today)
    metrics.add(today - timedelta(days=1), True, 0.9, None)
    metrics.add(today - timedelta(days=1), False, 0.6, None)
    metrics.add(today, True, 0.0, None)
    metrics.add(today, False, None, 0.8)
    metrics.add(today, True, None, None)

    daily = metrics.daily()[-1]
    assert daily["count"] == 3
    assert daily["predictions"] == 1
    assert daily["actual"] == 1.0
    assert daily["forecast"] == 0.0

    rolling = metrics.daily(4)[-1]
    assert rolling["count"] == 4
    assert rolling["predictions"] == 2
    assert rolling["actual"] == 0.5
    assert rolling["forecast"] == pytest.approx(0.3)
    assert metrics.daily(2)[-1]["actual"] is None


def test_rolling_window_is_unchanged_on_days_without_reviews() -> None:
    metrics = ReviewMetrics(date(2026, 12, 12))
    metrics.add(date(2026, 12, 8), True, 0.6, None)
    metrics.add(date(2026, 12, 9), False, 0.8, None)
    metrics.add(date(2026, 12, 11), True, 1, None)
    days = metrics.daily(2)
    assert days[2] == {**days[1], "day": -2, "date": "2026-12-10"}
    assert days[2]["forecast"] == pytest.approx(0.7)
    assert days[3]["forecast"] == pytest.approx(0.9)
    assert days[4] == {**days[3], "day": 0, "date": "2026-12-12"}


def test_skipped_days_use_the_next_sessions_cards_before_any_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        models,
        "_rwkv_runtime_models",
        lambda: RwkvRuntimeModels("sm209tth", "sm204tio"),
    )
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        notetype = col.models.current()
        assert notetype
        note = col.new_note(notetype)
        note.fields[0] = "skipped days"
        # Native replay clamps all study dates before collection creation to day 0.
        col.db.execute("update col set crt=crt-30*86400")
        col.add_note(note, DeckId(1))
        cid = note.cards()[0].id
        col.db.execute("update cards set type=2, queue=2, reps=5 where id=?", cid)
        start = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        start -= timedelta(days=8)

        def review(day: int, minute: int = 0) -> int:
            rid = int((start + timedelta(days=day, minutes=minute)).timestamp() * 1000)
            col.db.execute(
                "insert into revlog values (?,?,0,3,1,1,2500,1000,?)",
                rid,
                cid,
                int(day > 0),
            )
            col.db.execute(
                "insert into retrievability_cache.search_stats_rwkv_review_retrievability "
                "values (?,0.8,'rwkv_review',1,'post_optimization',-1)",
                rid,
            )
            return rid

        review(0)
        review(1)
        next_session = review(4)
        review(4, 1)
        review(6)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))

        def project() -> ReviewMetrics:
            metrics = read_metrics(col)
            assert metrics.daily()[2]["pending"]
            replay = DailyReplay.prepare(reviewer)
            assert replay
            metrics.forecasts = replay.forecast(metrics.gaps, lambda: False)
            return metrics

        metrics = project()
        rows = metrics.daily()
        assert [row["count"] for row in rows] == [1, 1, 0, 0, 2, 0, 1]
        assert [row["predictions"] for row in rows] == [0, 1, 1, 1, 1, 1, 1]
        assert 0 < rows[2]["forecast"] < 1
        assert rows[2]["actual"] is None
        assert rows[2]["forecast"] != rows[3]["forecast"]
        assert rows[4]["forecast"] == pytest.approx(0.8)
        assert metrics.daily(1)[3]["forecast"] == pytest.approx(0.8)
        assert [b["count"] for b in metrics.comparison()["um"]] == []

        col.db.execute("update revlog set ease=1 where id=?", next_session)
        changed = project().daily()
        assert changed[4]["actual"] == 0.0
        assert changed[2:4] == rows[2:4]
        assert changed[5]["forecast"] != rows[5]["forecast"]
        assert col.db.scalar("select count(*) from revlog") == 5
    finally:
        col.close()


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
        assert [row["actual"] for row in metrics.daily()] == [None, 1, None, 1, 1]
        assert metrics.daily()[1]["forecast"] == pytest.approx(0.9)
        assert sum(b["count"] for b in metrics.comparison()["um"]) == 2
    finally:
        col.close()


def test_dashboard_respects_imported_history_boundaries_and_their_removal(
    tmp_path: Path,
) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        notetype = col.models.current()
        assert notetype
        note = col.new_note(notetype)
        note.fields[0] = "reimported"
        col.add_note(note, DeckId(1))
        cid = note.cards()[0].id
        first = datetime.now().replace(hour=12) - timedelta(days=5)
        ids = [int((first + timedelta(days=i)).timestamp() * 1000) for i in range(3)]
        for rid, ease in zip(ids, [3, 1, 3], strict=True):
            col.db.execute(
                "insert into revlog values (?,?,0,?,1,1,2500,1000,1)", rid, cid, ease
            )
            for model in ("fsrs", "rwkv"):
                col.db.execute(
                    f"insert into retrievability_cache.search_stats_{model}_review_retrievability "
                    "values (?,0.8,'rwkv_review',1,'post_optimization',-1)",
                    rid,
                )

        def check_matches(expected: int) -> None:
            metrics = read_metrics(col)
            window = metrics.daily(3)[-1]
            assert window["count"] == 3
            assert window["predictions"] == expected
            assert window["actual"] == 1 / expected
            assert sum(b["count"] for b in metrics.comparison()["um"]) == expected

        key = f"rwkvHistoryReset_{cid}"
        col.set_config(key, {"after": ids[0]})
        check_matches(1)
        col.remove_config(key)
        col.db.execute(
            "update cards set data=json_object('rwkv_reset_after', ?) where id=?",
            ids[0],
            cid,
        )
        check_matches(1)
        col.set_config(key, {"after": 0})
        check_matches(2)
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
    assert status.state_status(mw, tmp_path, False)[0] == "disabled"
    assert status.state_status(mw, tmp_path, True)[0] == "error"
    mw.loading = True
    assert status.state_status(mw, tmp_path, True)[0] == "loading"
    for row in status.state_files(tmp_path):
        assert row["size"] is None
        (tmp_path / row["name"]).write_bytes(b"test")
    mw.loading = False
    assert status.state_status(mw, tmp_path, True)[0] == "ready"
    assert all(
        row["size"] == 4 and row["modified"] for row in status.state_files(tmp_path)
    )
    mw._rwkv_state_write_error = "OSError"
    assert status.state_status(mw, tmp_path, True)[0] == "error"


def test_offer_setup_once_after_loading_a_disabled_profile(
    open_dashboard: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = open_dashboard
    controller = window.owner
    window.mw.pm.save = Mock()
    window.monitor.enabled = True
    controller.offer_setup()
    assert not window.setup_requested

    window.monitor.enabled = False
    controller.offer_setup()
    assert window.setup_requested
    monkeypatch.setattr(window, "refresh", Mock())
    window._command("rwkv:ready")
    assert '"showSetup": true' in window.web.eval.call_args.args[0]
    query = Mock()
    monkeypatch.setattr(dashboard, "QueryOp", query)
    window._command("rwkv:setup")
    query.call_args.kwargs["success"]({"settings": {}, "suggestions": {}})
    window.mw.pm.save.assert_called_once()
    window.web.eval.reset_mock()
    controller.offer_setup()
    window.web.eval.assert_not_called()
