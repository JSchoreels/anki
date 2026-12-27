# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aqt
from anki.collection import Collection, OpChanges
from aqt import gui_hooks
from aqt import rwkv_scheduler as scheduler
from aqt.deckoptions_save import deck_options_progress
from aqt.errors import show_exception
from aqt.operations import CollectionOp, QueryOp
from aqt.qt import QDialog, Qt, QTimer, QVBoxLayout, qconnect
from aqt.rwkv.calibration import CalibrationProgress
from aqt.rwkv.daily_recall import DailyReplay, Forecasts
from aqt.rwkv.setup import apply_setup, read_setup
from aqt.rwkv_metrics import ReviewMetrics, read_metrics
from aqt.rwkv_model import (
    RWKV_MODEL_BIG,
    RWKV_MODEL_SMALL,
    RWKV_MODEL_TINY,
    RWKV_SIZE_MODELS,
)
from aqt.rwkv_precision import state_precision_for_profile
from aqt.rwkv_status import required_files, state_files
from aqt.utils import disable_help_button, restoreGeom, saveGeom, show_warning, tr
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

    def offer_setup(self) -> None:
        if (
            self.monitor.folder
            and self.mw.col
            and not self.monitor.enabled
            and not self.mw.pm.profile.get("rwkvSetupSeen")
        ):
            self.open()
            if dialog := self.dialog:
                dialog.show_setup()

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
        self.setup_requested = False
        self.setup_data: dict[str, Any] | None = None
        self.saving_setup = False
        self.preparing = False
        self.workload_job: int | None = None
        self.workload_timer = QTimer(self)
        self.workload_timer.setInterval(1000)
        qconnect(self.workload_timer.timeout, self._poll_workload)
        self.failure: str | None = None
        self.report = ""
        self.setWindowTitle("RWKV")
        disable_help_button(self)
        self.setMinimumSize(480, 400)
        # Keep the default if Qt rejects the saved geometry after a screen change.
        self.resize(740, 670)
        restoreGeom(self, self.DIALOG_KEY)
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
        self._cancel_workload()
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

    def show_setup(self) -> None:
        self.setup_requested = True
        if self.ready:
            self.send("showSetup", True)
            self.setup_requested = False

    def _load_setup(self, *, previous: dict[str, Any] | None = None) -> None:
        def loaded(data: dict[str, Any]) -> None:
            if self.ready and self.owner.dialog is self and self.mw.col is self.col:
                if previous and data.get("revision") != previous.get("revision"):
                    if data.get("undo"):
                        data["applied"] = data["undo"]
                    elif previous.get("undo"):
                        data["undone"] = previous["undo"]
                self.setup_data = data
                self.send("setup", data)
                if not self.mw.pm.profile.get("rwkvSetupSeen"):
                    self.mw.pm.profile["rwkvSetupSeen"] = True
                    self.mw.pm.save()

        def failed(error: Exception) -> None:
            if self.ready and self.owner.dialog is self and self.mw.col is self.col:
                self.send("setupFailed", True)
                show_exception(parent=self, exception=error)

        QueryOp(parent=self.mw, op=read_setup, success=loaded).failure(
            failed
        ).run_in_background()

    def _save_setup(self, command: str) -> None:
        expected = self.setup_data
        if not expected or self.saving_setup:
            return
        self.saving_setup = True

        def finished(error: Exception | None = None) -> None:
            self.saving_setup = False
            if self.ready and self.owner.dialog is self and self.mw.col is self.col:
                self._load_setup(previous=expected if error is None else None)
                if isinstance(error, ValueError):
                    show_warning(str(error), parent=self)
                elif error:
                    show_exception(parent=self, exception=error)

        CollectionOp[OpChanges](
            parent=self.mw, op=lambda col: apply_setup(col, expected, command)
        ).success(lambda _: finished()).failure(finished).with_backend_progress(
            deck_options_progress()
        ).run_in_background()

    def _command(self, command: str) -> None:
        if self.owner.dialog is not self or self.mw.col is not self.col:
            return
        if command == "rwkv:ready":
            self._cancel_workload()
            self.ready = True
            if self.setup_requested:
                self.show_setup()
            self.refresh()
        elif command == "rwkv:setup":
            self._load_setup()
        elif command.startswith("rwkv:apply:"):
            self._save_setup(command.removeprefix("rwkv:apply:"))
        elif command == "rwkv:cancel":
            self._cancel_workload()
            self.send("workload", {"phase": "idle"})
        elif command.startswith("rwkv:workload:"):
            self._start_workload(command.removeprefix("rwkv:workload:"))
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
            if (
                self.preparing
                or self.workload_job is not None
                or not self.monitor.current
            ):
                return
            state = self.monitor.current[0]
            if command == "rwkv:build" and state == "error":
                scheduler.build_rwkv_state_cache_with_progress(
                    self.mw, force_rebuild=True
                )
                self.monitor.refresh()
            elif command == "rwkv:prepare" and state == "ready":
                self.refresh(prepare=True)

    def _start_workload(self, request: str) -> None:
        if self.workload_job is not None:
            return
        try:
            days, paths, deck, limit, search = request.split(":", 4)
            if not 1 <= int(days) <= 365 or int(paths) not in (3, 5, 7):
                raise ValueError("Invalid workload settings")
            if (
                self.preparing
                or not self.monitor.current
                or self.monitor.current[0] != "ready"
                or not scheduler.rwkv_workload_forecast_available(self.mw)
            ):
                self.send(
                    "workload",
                    {"phase": "failed", "error": tr.statistics_rwkv_unavailable()},
                )
                return
            progress = scheduler.start_rwkv_workload_forecast(
                self.mw,
                days=int(days),
                paths=int(paths),
                study_deck_id=int(deck) if deck else None,
                review_limit=int(limit) if limit else None,
                include_memorized=True,
                search=search,
                on_done=lambda: self.mw.taskman.run_on_main(self._workload_done),
            )
        except Exception as exc:
            logger.warning("RWKV workload: %s", exc)
            self.send("workload", {"phase": "failed"})
            return
        self._send_workload(progress)

    def _workload_done(self) -> None:
        # Show the result now, not at the next tick. The window may be closed.
        if self.ready:
            self._poll_workload()

    def _poll_workload(self) -> None:
        if self.mw.col is not self.col:
            self._cancel_workload()
        elif self.workload_job is not None:
            self._send_workload(
                scheduler.rwkv_workload_forecast_progress(self.workload_job)
            )

    def _send_workload(self, progress: dict[str, Any]) -> None:
        if progress["phase"] == "running":
            self.workload_job = progress["job_id"]
            self.workload_timer.start()
        else:
            self.workload_job = None
            self.workload_timer.stop()
        # Per-deck arrays can dwarf the graph for large collections.
        result = progress.get("result") or progress.get("partial_result")
        self.send(
            "workload",
            {
                "phase": progress["phase"],
                "current": progress.get("current"),
                "total": progress.get("total"),
                "error": progress.get("error"),
                "result": {k: v for k, v in result.items() if k != "groups"}
                if result
                else None,
            },
        )

    def _cancel_workload(self) -> None:
        self.workload_timer.stop()
        if self.workload_job is not None:
            scheduler.cancel_rwkv_workload_forecast(self.workload_job)
            self.workload_job = None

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
