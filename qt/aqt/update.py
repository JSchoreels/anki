# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from typing import Callable

import aqt
from anki.buildinfo import artifact_version, buildhash
from anki.collection import Collection, GithubRelease
from aqt.operations import QueryOp
from aqt.package import (
    download_github_update_and_install as _download_github_update_and_install,
)
from aqt.qt import *
from aqt.utils import show_warning, tooltip, tr


def _release_is_newer(
    release: GithubRelease,
    *,
    current_version: str,
    current_buildhash: str = buildhash,
) -> bool:
    from packaging.version import Version

    release_version = Version(release.tag_name)
    installed_version = Version(current_version)
    release_base = Version(release_version.public.split("+", maxsplit=1)[0])
    installed_base = Version(installed_version.public.split("+", maxsplit=1)[0])

    if release_base != installed_base:
        return release_base > installed_base

    target = release.target_commitish.lower()
    installed_hash = current_buildhash.lower()
    if target and installed_hash and target.startswith(installed_hash):
        return False

    return release_version > installed_version


def check_for_update(*, parent: aqt.AnkiQt, manual: bool) -> None:
    def on_success(release: GithubRelease) -> None:
        if _release_is_newer(release, current_version=artifact_version):
            prompt_and_install_github_update(parent, release)
        elif manual:
            tooltip(tr.addons_no_updates_available(), parent=parent)

    def on_failure(exc: Exception) -> None:
        if manual:
            show_warning(str(exc), parent=parent)
        else:
            print(f"update check failed: {exc}")

    op = get_latest_release_op(
        parent=parent,
        include_prerelease=parent.pm.include_beta_releases(),
        skipped_betas=() if manual else tuple(parent.pm.skipped_beta_releases()),
        on_success=on_success,
    ).failure(on_failure)
    if manual:
        op = op.with_progress()
    op.run_in_background()


def prompt_and_install_github_update(
    mw: aqt.AnkiQt, release: GithubRelease
) -> QMessageBox:
    if release.prerelease:
        msg = tr.qt_misc_beta_update_available(version=release.tag_name)
    else:
        msg = tr.qt_misc_stable_update_available(version=release.tag_name)
    if aqt.is_portable():
        msg += tr.qt_misc_portable_update_download() + "<br><br>"
    msg += tr.qt_misc_would_you_like_to_download_it()

    msgbox = QMessageBox(mw)
    msgbox.setIcon(QMessageBox.Icon.Information)
    msgbox.setTextFormat(Qt.TextFormat.RichText)
    msgbox.setText(msg)
    msgbox.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    )
    download = msgbox.button(QMessageBox.StandardButton.Yes)
    dismiss = msgbox.button(QMessageBox.StandardButton.No)
    assert download and dismiss
    download.setText(tr.qt_misc_download_update())
    dismiss.setText(
        tr.qt_misc_skip_beta() if release.prerelease else tr.qt_misc_update_later()
    )
    if release.prerelease:
        # Escape clicks the only negative button unless told otherwise, which
        # would silence this beta for good.
        later = msgbox.addButton(QMessageBox.StandardButton.Cancel)
        assert later
        later.setText(tr.qt_misc_update_later())
        msgbox.setEscapeButton(later)
    msgbox.setDefaultButton(QMessageBox.StandardButton.Yes)

    def on_finished(_result: int) -> None:
        if msgbox.clickedButton() is download:
            _download_github_update_and_install(release)
        elif release.prerelease and msgbox.clickedButton() is dismiss:
            mw.pm.skip_beta_release(release.tag_name)

    msgbox.finished.connect(on_finished)
    # Non-modal, shown without exec()/open(): the check finishes in the
    # background, often while a window-modal sheet on the main window is up. On
    # macOS an exec() here started an app-modal session that only let this
    # prompt take clicks, while Qt blocked it under a sheet opened later,
    # freezing both.
    msgbox.setWindowModality(Qt.WindowModality.NonModal)
    msgbox.show()
    return msgbox


def get_latest_release_op(
    parent: QWidget,
    include_prerelease: bool,
    on_success: Callable[[GithubRelease], None],
    skipped_betas: tuple[str, ...] = (),
) -> QueryOp:
    portable = aqt.is_portable()

    def latest_release(col: Collection) -> GithubRelease:
        release = col._backend.get_latest_release(
            include_prerelease=include_prerelease, portable=portable
        )
        # A skipped beta must not hide an available stable update.
        if release.prerelease and release.tag_name in skipped_betas:
            return col._backend.get_latest_release(
                include_prerelease=False, portable=portable
            )
        return release

    return QueryOp(parent=parent, op=latest_release, success=on_success)
