# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""CI-only add-on installed into an empty profile outside the package."""

from pathlib import Path

from anki.buildinfo import artifact_version
from aqt import gui_hooks, mw, sound
from aqt.qt import QTimer


def check_deck_browser() -> None:
    def rendered(ready: bool) -> None:
        if ready and mw.col and mw.state == "deckBrowser":
            if not sound.mpvManager or not sound.mpvManager.is_running():
                print("Anki failed to start mpv")
                mw.close()
                return
            (Path(mw.pm.base) / "smoke-ok").write_text(artifact_version)
            mw.close()
        else:
            QTimer.singleShot(250, check_deck_browser)

    mw.web.evalWithCallback("!!document.querySelector('a.deck')", rendered)


gui_hooks.profile_did_open.append(check_deck_browser)
