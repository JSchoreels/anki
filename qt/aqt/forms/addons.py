# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from typing import TYPE_CHECKING

from _aqt.forms.addons_qt6 import Ui_Dialog

if TYPE_CHECKING:
    from aqt.addons import AddonsDialog
    from aqt.qt import QListWidget


class AddonsForm(Ui_Dialog):
    def __init__(self, dialog: AddonsDialog) -> None:
        self.dialog = dialog
        self.setupUi(dialog)

    @property
    def addonList(self) -> QListWidget:
        # Older add-ons access the widget directly, sometimes from a selection
        # hook. Give them a real list before the hook can fail and be removed.
        return self.dialog.classic_list()
