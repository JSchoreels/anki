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
from aqt.operations import QueryOp
from aqt.qt import QDialog, Qt, QTimer, QVBoxLayout, qconnect
from aqt.rwkv_metrics import ReviewMetrics, read_metrics
from aqt.rwkv_model import (
    RWKV_MODEL_BIG,
    RWKV_MODEL_SMALL,
    RWKV_MODEL_TINY,
    RWKV_SIZE_MODELS,
)
from aqt.rwkv_precision import state_precision_for_profile
from aqt.utils import disable_help_button, restoreGeom, saveGeom, tr
from aqt.webview import AnkiWebView, AnkiWebViewKind

logger = logging.getLogger(__name__)


def _required_files(folder: Path) -> list[str]:
    # Older binary snapshots use a separate snapshot file instead of the store.
    store = scheduler._RWKV_STATE_CACHE_STORE_FILE
    snapshot = scheduler._RWKV_STATE_CACHE_SNAPSHOT_FILE
    if not (folder / store).exists() and (folder / snapshot).is_file():
        store = snapshot
    return [
        store,
        scheduler._RWKV_STATE_CACHE_META_FILE,
        scheduler._RWKV_STATE_CACHE_DELTAS_FILE,
    ]


def state_files(folder: Path) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    names = _required_files(folder)
    try:
        names.extend(
            sorted(
                p.name for p in folder.iterdir() if p.name not in names and p.is_file()
            )
        )
    except OSError:
        pass
    for name in names:
        try:
            info = (folder / name).stat()
        except OSError:
            files.append({"name": name, "size": None, "modified": None})
        else:
            files.append(
                {
                    "name": name,
                    "size": info.st_size,
                    "modified": int(info.st_mtime * 1000),
                }
            )
    return files


def state_status(mw: aqt.AnkiQt, folder: Path, enabled: bool) -> tuple[str, str]:
    """Only cheap resident flags and file checks, never a replay or DB query."""
    if not enabled:
        return "disabled", tr.statistics_rwkv_disabled()
    if scheduler.rwkv_state_cache_loading(mw):
        return "loading", tr.statistics_rwkv_loading()
    if getattr(mw, "_rwkv_state_cache_recovery_failed", False):
        return "error", tr.statistics_rwkv_failed()
    if scheduler.rwkv_state_declined(mw):
        return "error", tr.statistics_rwkv_declined()
    if getattr(mw, "_rwkv_state_write_error", None):
        return "error", tr.statistics_rwkv_write_failed()
    try:
        missing = any(
            not (folder / name).stat().st_size for name in _required_files(folder)
        )
    except OSError:
        missing = True
    if missing:
        return "error", tr.statistics_rwkv_missing()
    if not scheduler._rwkv_resident_state_ready(mw):
        return "error", tr.statistics_rwkv_cold()
    return "ready", tr.statistics_rwkv_ready()


class RwkvDashboard:
    """The toolbar outlives the profile. A dialog and its data belong to one collection."""

    def __init__(self, mw: aqt.AnkiQt) -> None:
        self.mw = mw
        self.folder: Path | None = None
        self.enabled = False
        self.status: tuple[str, str] | None = None
        self.timer = QTimer(mw)
        qconnect(self.timer.timeout, self.refresh)
        gui_hooks.profile_did_open.append(self._profile_opened)
        gui_hooks.profile_will_close.append(self._profile_closed)
        gui_hooks.operation_did_execute.append(self._changed)
        gui_hooks.sync_did_finish.append(self._refresh_config)
        gui_hooks.rwkv_state_did_prepare.append(self._state_prepared)
        mw.rwkv_state_progress.connect(self._progress)

    @property
    def dialog(self) -> RwkvDashboardDialog | None:
        return aqt.dialogs.getInstance(RwkvDashboardDialog.DIALOG_KEY)

    def _profile_opened(self) -> None:
        self.folder = scheduler._rwkv_state_cache_dir(self.mw.reviewer)
        self._refresh_config()
        # Also notice an externally removed file and background state changes.
        self.timer.start(1000)

    def _profile_closed(self) -> None:
        self.timer.stop()
        self.folder = None
        self.status = None

    def _changed(self, changes: OpChanges, _initiator: object | None) -> None:
        if changes.deck_config:
            self._refresh_config()

    def _refresh_config(self) -> None:
        if self.folder and self.mw.col:
            self.enabled = scheduler._rwkv_collection_config_state(
                self.mw.reviewer
            ).review_enabled
            self.refresh()

    def _state_prepared(self, mw: aqt.AnkiQt) -> None:
        if mw is self.mw:
            self.refresh()

    def _progress(self, label: str, value: int, maximum: int) -> None:
        if self.enabled and (not self.status or self.status[0] != "loading"):
            self.refresh()
        if dialog := self.dialog:
            dialog.send(
                "progress", {"label": label, "value": value, "maximum": maximum}
            )

    def refresh(self) -> None:
        if not self.folder or not self.mw.col:
            return
        current = state_status(self.mw, self.folder, self.enabled)
        if self.status == current:
            return
        self.status = current
        self.update_toolbar()
        if dialog := self.dialog:
            dialog.refresh()

    def update_toolbar(self) -> None:
        if self.status is None:
            return
        state, message = self.status
        self.mw.toolbarWeb.eval(f"""
            (() => {{
                const item = document.getElementById("rwkv");
                if (!item) return;
                item.dataset.state = {json.dumps(state)};
                item.title = {json.dumps(message)};
                item.setAttribute("aria-label", "RWKV · " + item.title);
            }})();
        """)

    def open(self) -> None:
        if not self.folder or not self.mw.col:
            return
        self._refresh_config()
        aqt.dialogs.open(RwkvDashboardDialog.DIALOG_KEY, self, self.folder)


class RwkvDashboardDialog(QDialog):
    DIALOG_KEY = "RwkvDashboard"
    silentlyClose = True

    def __init__(self, owner: RwkvDashboard, folder: Path) -> None:
        super().__init__(owner.mw, Qt.WindowType.Window)
        self.owner = owner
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
        assert self.owner.status
        state, message = self.owner.status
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
            *_required_files(self.folder),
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
            self.owner.refresh()
            if self.preparing or not self.owner.status:
                return
            state = self.owner.status[0]
            if command == "rwkv:build" and state == "error":
                scheduler.build_rwkv_state_cache_with_progress(
                    self.mw, force_rebuild=True
                )
                self.owner.refresh()
            elif command == "rwkv:prepare" and state == "ready":
                self.refresh(prepare=True)

    def _send_days(self) -> None:
        if self.metrics:
            self.send("daily", self.metrics.daily(self.review_window))

    def refresh(self, *, prepare: bool = False) -> None:
        if not self.ready:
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

        def load(col: Collection) -> ReviewMetrics | None:
            if col is not self.col or not self.ready:
                return None
            if prepare and not scheduler.prepare_rwkv_calibration_data(self.mw):
                raise RuntimeError("RWKV calibration failed")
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
            self.owner.refresh()
            if request != self.request:
                return
            self.preparing = False
            if not self.owner.status or self.owner.status[0] != "ready":
                self.send("phase", "unavailable")
                return
            self.metrics = metrics
            self.send("status", self._snapshot())
            if metrics:
                self.send("comparison", metrics.comparison())
                self._send_days()
            self.send(
                "phase", "failed" if self.failure else "loaded" if metrics else "empty"
            )

        def failed(exc: Exception) -> None:
            if request == self.request:
                self.failure = type(exc).__name__
                logger.warning("RWKV dashboard: %s", exc)
                done(None)

        op = QueryOp(parent=self, op=load, success=done).failure(failed)
        if prepare:
            op.with_progress(tr.statistics_rwkv_preparing())
        op.run_in_background()
