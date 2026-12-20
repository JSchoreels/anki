# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aqt
from anki.collection import Collection
from aqt import gui_hooks
from aqt import rwkv_scheduler as scheduler
from aqt.operations import QueryOp
from aqt.qt import QDialog, Qt, QVBoxLayout, qconnect
from aqt.rwkv.calibration import CalibrationProgress
from aqt.rwkv.daily_recall import DailyReplay, Forecasts
from aqt.rwkv_metrics import ReviewMetrics, read_metrics
from aqt.rwkv_model import (
    RWKV_MODEL_BIG,
    RWKV_MODEL_SMALL,
    RWKV_MODEL_TINY,
    RWKV_SIZE_MODELS,
)
from aqt.rwkv_precision import state_precision_for_profile
from aqt.rwkv_status import required_files, state_files
from aqt.utils import disable_help_button, restoreGeom, saveGeom, tr
from aqt.webview import AnkiWebView, AnkiWebViewKind

logger = logging.getLogger(__name__)


class RwkvDashboard:
    """The toolbar outlives the profile. A dialog and its data belong to one collection."""

    def __init__(self, mw: aqt.AnkiQt) -> None:
        self.mw = mw
        self.monitor = mw.rwkv_status
        gui_hooks.rwkv_state_did_change.append(self._state_changed)
        mw.rwkv_state_progress.connect(self._progress)
        qconnect(mw.toolbarWeb.loadFinished, self._toolbar_loaded)

    @property
    def dialog(self) -> RwkvDashboardDialog | None:
        return aqt.dialogs.getInstance(RwkvDashboardDialog.DIALOG_KEY)

    def _progress(self, label: str, value: int, maximum: int) -> None:
        if dialog := self.dialog:
            dialog.send(
                "progress", {"label": label, "value": value, "maximum": maximum}
            )

    def _state_changed(self, mw: aqt.AnkiQt, _state: str, _message: str) -> None:
        if mw is not self.mw:
            return
        self.update_toolbar()
        if dialog := self.dialog:
            dialog.refresh()

    def _toolbar_loaded(self, ok: bool) -> None:
        # A direct webview reload bypasses Toolbar.draw().
        if ok:
            self.update_toolbar()

    def update_toolbar(self) -> None:
        if not self.monitor.current:
            return
        state, message = self.monitor.current
        self.mw.toolbarWeb.eval(
            f"updateRwkvStatus({json.dumps(state)}, {json.dumps(message)})"
        )

    def open(self) -> None:
        if not self.monitor.folder or not self.mw.col:
            return
        self.monitor.refresh_config()
        aqt.dialogs.open(RwkvDashboardDialog.DIALOG_KEY, self, self.monitor.folder)


class RwkvDashboardDialog(QDialog):
    DIALOG_KEY = "RwkvDashboard"
    silentlyClose = True

    def __init__(self, owner: RwkvDashboard, folder: Path) -> None:
        super().__init__(owner.mw, Qt.WindowType.Window)
        self.owner = owner
        self.monitor = owner.monitor
        self.mw = owner.mw
        self.mw.garbage_collect_on_dialog_finish(self)
        self.col = self.mw.col
        self.folder = folder
        self.metrics: ReviewMetrics | None = None
        self.review_window = 0
        self.request = 0
        self.ready = False
        self.preparing = False
        self.failure: str | None = None
        self.report = ""
        self.setWindowTitle("RWKV")
        disable_help_button(self)
        restoreGeom(self, self.DIALOG_KEY, default_size=(740, 670))
        self.web = AnkiWebView(self, kind=AnkiWebViewKind.RWKV_DASHBOARD)
        self.web.set_bridge_command(self._command, self)
        self.web.hide_while_preserving_layout()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.web)
        qconnect(self.finished, self._finished)
        self.web.load_sveltekit_page("rwkv-dashboard")
        self.show()
        self.activateWindow()

    def _finished(self, _result: int) -> None:
        self.ready = False
        saveGeom(self, self.DIALOG_KEY)
        aqt.dialogs.markClosed(self.DIALOG_KEY)
        self.web.cleanup()
        self.metrics = None

    def send(self, key: str, value: Any) -> None:
        if self.ready and self.mw.col is self.col:
            detail = json.dumps({key: value}, allow_nan=False)
            self.web.eval(
                f'window.dispatchEvent(new CustomEvent("rwkv-dashboard", {{detail:{detail}}}))'
            )

    def _snapshot(self) -> dict[str, Any]:
        assert self.monitor.current
        state, message = self.monitor.current
        models = scheduler._rwkv_runtime_models()
        model = " + ".join(m for m in models if m)
        sizes = {
            RWKV_MODEL_BIG: tr.deck_config_rwkv_model_big,
            RWKV_MODEL_SMALL: tr.deck_config_rwkv_model_small,
            RWKV_MODEL_TINY: tr.deck_config_rwkv_model_tiny,
        }
        label = next(
            (
                sizes[key]()
                for key, pair in RWKV_SIZE_MODELS.items()
                if models.model in pair
            ),
            model,
        )
        if models.curve_model is None:
            label += " " + tr.deck_config_rwkv_model_instant_label()
        return {
            "state": state,
            "message": message,
            "model": model,
            "modelLabel": label,
            "precision": state_precision_for_profile(self.mw.pm.profile),
            "files": state_files(self.folder),
        }

    def _report(self) -> str:
        # Never include paths, raw exceptions, card content, or review IDs.
        snapshot = self._snapshot()
        names = {
            *required_files(self.folder),
            scheduler._RWKV_CALIBRATION_EPOCH_FILE,
            "collection.retrievability-cache.sqlite",
        }
        snapshot["files"] = [f for f in snapshot["files"] if f["name"] in names]
        data = {
            "anki": aqt.appVersion,
            **snapshot,
            "resident": scheduler._rwkv_resident_state_ready(self.mw),
            "declined": scheduler.rwkv_state_declined(self.mw),
            "writeError": getattr(self.mw, "_rwkv_state_write_error", None),
            "metricsError": self.failure,
        }
        return json.dumps(data, ensure_ascii=False, indent=2)

    def _command(self, command: str) -> None:
        if self.owner.dialog is not self or self.mw.col is not self.col:
            return
        if command == "rwkv:ready":
            self.ready = True
            self.refresh()
        elif command == "rwkv:diagnostics":
            self.report = self._report()
            self.send("report", self.report)
        elif command == "rwkv:copy" and self.report:
            if clipboard := self.mw.app.clipboard():
                clipboard.setText(self.report)
                self.send("copied", True)
        elif command.startswith("rwkv:window:"):
            raw = command.removeprefix("rwkv:window:")
            if raw.isdecimal() and len(raw) <= 10:
                self.review_window = int(raw)
                self._send_days()
        elif command in ("rwkv:build", "rwkv:prepare"):
            self.monitor.refresh()
            if self.preparing or not self.monitor.current:
                return
            state = self.monitor.current[0]
            if command == "rwkv:build" and state == "error":
                scheduler.build_rwkv_state_cache_with_progress(
                    self.mw, force_rebuild=True
                )
                self.monitor.refresh()
            elif command == "rwkv:prepare" and state == "ready":
                self.refresh(prepare=True)

    def _send_days(self) -> None:
        if self.metrics:
            self.send("daily", self.metrics.daily(self.review_window))

    def _forecast_skipped_days(self, metrics: ReviewMetrics) -> None:
        if not metrics.gaps:
            return

        def cancelled() -> bool:
            return (
                not self.ready
                or self.metrics is not metrics
                or self.mw.col is not self.col
            )

        def prepare(col: Collection) -> DailyReplay | None:
            if cancelled() or col is not self.col:
                return None
            return DailyReplay.prepare(SimpleNamespace(mw=self.mw))

        def done(forecasts: Forecasts) -> None:
            if not cancelled():
                metrics.forecasts = forecasts
                if not self.review_window:
                    self._send_days()

        def failed(exc: Exception) -> None:
            if not cancelled():
                logger.warning("RWKV skipped day forecast: %s", exc)
                done({})

        def run(replay: DailyReplay | None) -> None:
            if replay is None:
                done({})
                return
            if cancelled():
                return
            QueryOp(
                parent=self,
                op=lambda _: replay.forecast(metrics.gaps, cancelled),
                success=done,
            ).without_collection().failure(failed).run_in_background()

        QueryOp(parent=self, op=prepare, success=run).failure(
            failed
        ).run_in_background()

    def refresh(self, *, prepare: bool = False) -> None:
        if not self.ready or not self.monitor.current:
            return
        snapshot = self._snapshot()
        self.send("status", snapshot)
        if self.preparing:
            return
        self.request += 1
        request = self.request
        self.metrics = None
        self.failure = None
        if snapshot["state"] != "ready":
            self.send("phase", "unavailable")
            return
        self.preparing = prepare
        self.send("phase", "preparing" if prepare else "reading")
        progress = CalibrationProgress() if prepare else None

        def load(col: Collection) -> ReviewMetrics | None:
            if col is not self.col or not self.ready:
                return None
            if progress:
                if not scheduler.prepare_rwkv_calibration_data(
                    self.mw, progress=progress.report
                ):
                    raise RuntimeError("RWKV calibration failed")
                progress.report(tr.statistics_rwkv_reading())
            if not scheduler._rwkv_calibration_epoch_current(
                SimpleNamespace(mw=self.mw)
            ):
                return None
            return read_metrics(
                col, cancelled=lambda: not self.ready or request != self.request
            )

        def done(metrics: ReviewMetrics | None) -> None:
            if not self.ready or self.mw.col is not self.col or request != self.request:
                return
            # A temporary calibration replay can make the context appear busy.
            # Refresh the light before allowing a change to enqueue another read.
            self.monitor.refresh()
            if request != self.request:
                return
            self.preparing = False
            if not self.monitor.current or self.monitor.current[0] != "ready":
                self.send("phase", "unavailable")
                return
            self.metrics = metrics
            self.send("status", self._snapshot())
            if metrics:
                self.send("comparison", metrics.comparison())
                self._send_days()
                self._forecast_skipped_days(metrics)
            self.send(
                "phase", "failed" if self.failure else "loaded" if metrics else "empty"
            )

        def failed(exc: Exception) -> None:
            if request == self.request:
                self.failure = type(exc).__name__
                logger.warning("RWKV dashboard: %s", exc)
                done(None)

        op = QueryOp(parent=self, op=load, success=done).failure(failed)
        if progress:
            op.with_progress(tr.statistics_rwkv_preparing()).with_backend_progress(
                progress.update
            )
        op.run_in_background()
