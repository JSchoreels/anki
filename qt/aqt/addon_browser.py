# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aqt.qt import (
    QAbstractItemView,
    QCheckBox,
    QCollator,
    QHeaderView,
    QImage,
    QItemSelectionModel,
    QLocale,
    QMenu,
    QPalette,
    QPoint,
    QSignalBlocker,
    QSplitter,
    Qt,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QUrl,
    QVBoxLayout,
    qconnect,
)
from aqt.utils import (
    openLink,
    restore_is_checked,
    restoreHeader,
    restoreSplitter,
    save_is_checked,
    saveHeader,
    saveSplitter,
    tr,
)

if TYPE_CHECKING:
    from aqt.addons import AddonManager, AddonMeta


def recommendations() -> dict[str, tuple[str, str]]:
    return {
        "1542952656": ("FSRS Preset Manager", tr.addons_manager_summary()),
        "1339555413": (
            "Search Stats Extended (Sound’s Fork)",
            tr.addons_search_summary(),
        ),
        "218829258": ("FSRS Helper (Sound’s Fork)", tr.addons_helper_summary()),
        "160848019": ("Dynamic Desired Retention", tr.addons_retention_summary()),
        "1798968356": ("FSRS Dynamic Preset Selection", tr.addons_presets_summary()),
        "1635024181": ("AnkiConnect Extended", tr.addons_connect_summary()),
    }


def installed_version(folder: Path, addon: AddonMeta) -> str | None:
    # Anki only copies human_version into meta.json. Some packages use
    # version instead, and a previous installation can leave stale metadata.
    manifest = folder / "manifest.json"
    try:
        if manifest.is_file() and not manifest.is_symlink():
            with manifest.open("rb") as source:
                data = json.loads(source.read(128 * 1024))
            if isinstance(data, dict):
                for key in ("human_version", "version"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    except (OSError, ValueError, RecursionError):
        pass
    return addon.human_version


def bundled_help(folder: Path) -> tuple[str, str] | None:
    try:
        files = {path.name.lower(): path for path in folder.iterdir()}
    except OSError:
        return None
    for name in ("readme.md", "readme.markdown", "readme.txt", "readme", "config.md"):
        path = files.get(name)
        try:
            if not path or path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as source:
                text = (
                    source.read(128 * 1024)
                    .decode("utf-8-sig", errors="replace")
                    .strip()
                )
            if text:
                return name, text
        except OSError:
            continue
    return None


class Description(QTextBrowser):
    # Package documentation must not load local or remote resources.
    def loadResource(self, type: int, name: QUrl) -> QImage:
        # A null resource lets Qt retry the URL directly from the file system.
        placeholder = QImage(1, 1, QImage.Format.Format_ARGB32)
        placeholder.fill(Qt.GlobalColor.transparent)
        return placeholder

    def __init__(self) -> None:
        super().__init__()
        self.setOpenLinks(False)
        qconnect(self.anchorClicked, self._open_link)

    def _open_link(self, url: QUrl) -> None:
        if url.scheme() in ("http", "https") and url.host():
            openLink(url.toString())

    def show_help(self, folder: Path | None, summary: str) -> None:
        if folder and (doc := bundled_help(folder)):
            name, text = doc
            if name.endswith((".md", ".markdown")):
                self.document().setMarkdown(
                    text,
                    QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                    | QTextDocument.MarkdownFeature.MarkdownNoHTML,
                )
                self._highlight_headings()
            else:
                self.document().setPlainText(text)
        else:
            self.document().setPlainText(summary or tr.addons_no_description())
        self.verticalScrollBar().setValue(0)

    def _highlight_headings(self) -> None:
        accent = QTextCharFormat()
        accent.setForeground(self.palette().color(QPalette.ColorRole.Link))
        block = self.document().begin()
        while block.isValid():
            if block.blockFormat().headingLevel():
                cursor = QTextCursor(block)
                cursor.movePosition(
                    QTextCursor.MoveOperation.EndOfBlock,
                    QTextCursor.MoveMode.KeepAnchor,
                )
                cursor.mergeCharFormat(accent)
                fmt = block.blockFormat()
                fmt.setTopMargin(14 if block.position() else 4)
                fmt.setBottomMargin(6)
                cursor.setBlockFormat(fmt)
            block = block.next()


def display_date(timestamp: int) -> str:
    if timestamp:
        try:
            return datetime.fromtimestamp(timestamp).date().isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return "—"


class SortableItem(QTableWidgetItem):
    def __init__(self, text: str, key: tuple[int, str]) -> None:
        super().__init__(text)
        self.key = key

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, SortableItem):
            return self.key < other.key
        return super().__lt__(other)


class VersionItem(QTableWidgetItem):
    # The C locale ignores numeric mode on some platforms.
    collator = QCollator(QLocale("en_US"))
    collator.setNumericMode(True)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        return self.collator.compare(self.text(), other.text()) < 0


class AddonBrowser:
    def __init__(
        self, mgr: AddonManager, layout: QVBoxLayout, table: QTableWidget, key: str
    ) -> None:
        self.mgr = mgr
        self.key = key
        self.table = table
        self.catalog = recommendations()
        self.installed: dict[str, AddonMeta] = {}
        self.toggle = QCheckBox(tr.addons_show_description())
        self.toggle.setChecked(True)
        restore_is_checked(self.toggle, key)
        layout.addWidget(self.toggle)
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        layout.addWidget(self.splitter)
        self.preview = Description()
        self.splitter.addWidget(table)
        self.splitter.addWidget(self.preview)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes([450, 180])
        restoreSplitter(self.splitter, key)
        qconnect(self.toggle.toggled, self.update_preview)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        table.setTabKeyNavigation(False)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setAlternatingRowColors(True)
        labels = [
            tr.addons_name_column(),
            tr.addons_updated_column(),
            tr.addons_status_column(),
            tr.addons_version_column(),
            tr.addons_id_column(),
        ]
        table.setColumnCount(len(labels))
        table.setHorizontalHeaderLabels(labels)
        table.horizontalHeaderItem(1).setToolTip(tr.addons_updated_hint())
        table.horizontalHeaderItem(3).setToolTip(tr.addons_version_hint())
        header = table.horizontalHeader()
        header.setSectionsMovable(True)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        qconnect(header.customContextMenuRequested, self.column_menu)
        for column, width in enumerate((240, 105, 130, 130, 108)):
            table.setColumnWidth(column, width)
        header.setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        restoreHeader(header, key)
        # Migrate the old hidden, trailing ID once, then respect user changes.
        if not mgr.mw.pm.profile.get(key + "IdFirst"):
            header.moveSection(header.visualIndex(4), 0)
            table.showColumn(4)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setSortingEnabled(True)
        qconnect(table.itemSelectionChanged, self.update_preview)

    def column_menu(self, pos: QPoint) -> None:
        header = self.table.horizontalHeader()
        menu = QMenu(header)
        for col in range(1, self.table.columnCount()):
            action = menu.addAction(self.table.horizontalHeaderItem(col).text())
            action.setCheckable(True)
            action.setChecked(not header.isSectionHidden(col))
            action.setData(col)
        if selected := menu.exec(header.mapToGlobal(pos)):
            header.setSectionHidden(selected.data(), not selected.isChecked())
        menu.deleteLater()

    def save(self) -> None:
        saveHeader(self.table.horizontalHeader(), self.key)
        self.mgr.mw.pm.profile[self.key + "IdFirst"] = True
        saveSplitter(self.splitter, self.key)
        save_is_checked(self.toggle, self.key)

    def module(self, row: int) -> str:
        return self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)

    def selected(self) -> list[str]:
        return [
            self.module(idx.row()) for idx in self.table.selectionModel().selectedRows()
        ]

    def update_preview(self) -> None:
        self.preview.setVisible(self.toggle.isChecked())
        if not self.toggle.isChecked():
            return
        selected = self.selected()
        if len(selected) != 1:
            self.preview.document().setPlainText(tr.addons_select_description())
            return
        module = selected[0]
        folder = (
            Path(self.mgr.addonsFolder(module)) if module in self.installed else None
        )
        self.preview.show_help(folder, self.catalog.get(module, ("", ""))[1])

    def _status(self, addon: AddonMeta | None, updated: int) -> str:
        if not addon:
            return tr.addons_available_status()
        if not updated:
            return tr.addons_installed_status()
        if addon.is_latest(updated) and addon.compatible():
            return tr.addons_current_status()
        return tr.addons_update_status()

    def refresh_dates(self) -> None:
        # Keep the user's selection, preview scroll position and column order.
        table = self.table
        with QSignalBlocker(table):
            table.setSortingEnabled(False)
            for row in range(table.rowCount()):
                module = self.module(row)
                updated = self.mgr.web_dates.get(module, 0)
                date = table.item(row, 1)
                assert isinstance(date, SortableItem)
                date.key = (updated, "")
                date.setText(display_date(updated))
                date.setToolTip(date.text())
                status = table.item(row, 2)
                status.setText(self._status(self.installed.get(module), updated))
                status.setToolTip(status.text())
            table.setSortingEnabled(True)

    def populate(self, installed: dict[str, AddonMeta], names: dict[str, str]) -> None:
        table = self.table
        selected = set(self.selected())
        current = self.module(table.currentRow()) if table.currentRow() >= 0 else None
        self.installed = installed
        with QSignalBlocker(table):
            table.setSortingEnabled(False)
            table.clearContents()
            table.setRowCount(len(names))
            for row, (module, name) in enumerate(names.items()):
                addon = installed.get(module)
                updated = self.mgr.web_dates.get(module, 0)
                status = self._status(addon, updated)
                version = (
                    installed_version(Path(self.mgr.addonsFolder(module)), addon)
                    if addon
                    else None
                )
                web_id = addon.ankiweb_id() if addon else int(module)
                values = (
                    name,
                    display_date(updated),
                    status,
                    version or "—",
                    str(web_id or "—"),
                )
                grey = bool(addon and (not addon.enabled or not addon.compatible()))
                keys: dict[int, tuple[int, str]] = {
                    0: (grey, name.casefold()),
                    1: (updated, ""),
                    4: (web_id or 0, ""),
                }
                for column, value in enumerate(values):
                    item: QTableWidgetItem
                    if column in keys:
                        item = SortableItem(value, keys[column])
                    elif column == 3:
                        item = VersionItem(value)
                    else:
                        item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, module)
                    item.setToolTip(value)
                    if grey:
                        item.setForeground(Qt.GlobalColor.gray)
                    table.setItem(row, column, item)
                    if module == current and column == 0:
                        table.setCurrentItem(
                            item, QItemSelectionModel.SelectionFlag.NoUpdate
                        )
                    if module in selected:
                        item.setSelected(True)
            table.setSortingEnabled(True)
            if current_item := table.currentItem():
                table.scrollToItem(current_item)
        self.update_preview()
