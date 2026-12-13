# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import aqt
from anki.collection import OpChanges
from aqt import gui_hooks
from aqt import rwkv_scheduler as scheduler
from aqt.qt import QObject, Qt, QTimer, pyqtSignal, qconnect
from aqt.utils import tr


def required_files(folder: Path) -> list[str]:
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
    names = required_files(folder)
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
            not (folder / name).stat().st_size for name in required_files(folder)
        )
    except OSError:
        missing = True
    if missing:
        return "error", tr.statistics_rwkv_missing()
    if not scheduler._rwkv_resident_state_ready(mw):
        return "error", tr.statistics_rwkv_cold()
    return "ready", tr.statistics_rwkv_ready()


class RwkvStatusMonitor(QObject):
    """Publish one current status per profile, always on the Qt thread."""

    _check_requested = pyqtSignal(object)

    def __init__(self, mw: aqt.AnkiQt) -> None:
        super().__init__(mw)
        self.mw = mw
        self.folder: Path | None = None
        self.enabled = False
        self.current: tuple[str, str] | None = None
        self._pending_lock = threading.Lock()
        self._pending: object | None = None
        # Even a main-thread request can arrive inside a scheduler lock.
        self._check_requested.connect(  # type: ignore[call-arg]  # Stubs omit the connection type.
            self._check_on_main, Qt.ConnectionType.QueuedConnection
        )
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(1000)
        qconnect(self.timer.timeout, self.refresh)
        gui_hooks.profile_did_open.append(self._profile_opened)
        gui_hooks.profile_will_close.append(self._profile_closed)
        gui_hooks.operation_did_execute.append(self._changed)
        gui_hooks.sync_did_finish.append(self.refresh_config)
        gui_hooks.rwkv_state_did_prepare.append(self._state_prepared)
        mw.rwkv_state_progress.connect(self._progress)

    def request_refresh(self) -> None:
        """Coalesce scheduler notifications without carrying stale state across threads."""
        with self._pending_lock:
            col = self.mw.col
            if self.folder is None or col is None or self._pending is col:
                return
            self._pending = col
            self._check_requested.emit(col)

    def _check_on_main(self, col: object) -> None:
        with self._pending_lock:
            if col is not self._pending:
                return
            if col is not self.mw.col:
                self._pending = None
                return
        self.refresh()

    def _profile_opened(self) -> None:
        self.folder = scheduler._rwkv_state_cache_dir(self.mw.reviewer)
        self.refresh_config()

    def _profile_closed(self) -> None:
        self.timer.stop()
        with self._pending_lock:
            self.folder = None
            self._pending = None
        self.enabled = False
        self.current = None

    def _changed(self, changes: OpChanges, _initiator: object | None) -> None:
        if changes.deck_config:
            self.refresh_config()

    def refresh_config(self) -> None:
        if self.folder and self.mw.col:
            self.enabled = scheduler._rwkv_collection_config_state(
                self.mw.reviewer
            ).review_enabled
            self.refresh()

    def _state_prepared(self, mw: aqt.AnkiQt) -> None:
        if mw is self.mw:
            self.refresh()

    def _progress(self, label: str, value: int, maximum: int) -> None:
        if self.enabled and (not self.current or self.current[0] != "loading"):
            self.refresh()

    def refresh(self) -> None:
        with self._pending_lock:
            self._pending = None
        if not self.folder:
            return
        # Check for external file changes one second after the last evaluation.
        if self.enabled:
            self.timer.start()
        else:
            self.timer.stop()
        if not self.mw.col:
            return
        current = state_status(self.mw, self.folder, self.enabled)
        with self._pending_lock:
            # A worker may have changed the resident state during the file checks.
            # Let its queued check publish a consistent result.
            if self._pending is not None or self.current == current:
                return
            self.current = current
        gui_hooks.rwkv_state_did_change(self.mw, *current)
