# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

BUNDLES = Path(__file__).parents[2] / "qt/installer/linux-bundles"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX AppImage launcher")
def test_appimage_isolates_profiles_and_preserves_arguments(tmp_path):
    app = tmp_path / "read only mount"
    binary = app / "lib/anki/anki"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        "#!/bin/sh\n"
        'echo "$ANKI_BASE"\n'
        'echo "$ANKI_SINGLE_INSTANCE_KEY"\n'
        'echo "${ANKI_PORTABLE-unset}"\n'
        'echo "$#" "$1"\n'
    )
    binary.chmod(0o755)
    env = dict(
        os.environ,
        APPDIR=str(app),
        XDG_DATA_HOME=str(tmp_path / "data"),
        ANKI_BASE="original",
        ANKI_SINGLE_INSTANCE_KEY="original",
        ANKI_PORTABLE="1",
    )
    result = subprocess.check_output(
        ["sh", BUNDLES / "launch", "a deck.apkg"], env=env, text=True
    )
    assert result.splitlines() == [
        str(tmp_path / "data/AnkiFSRS7-AppImage"),
        f"anki-fsrs7-AppImage-{os.getuid()}",
        "unset",
        "1 a deck.apkg",
    ]


def test_bundle_only_opens_releases_on_manual_update(monkeypatch):
    utils = Mock()
    monkeypatch.setitem(sys.modules, "aqt.utils", utils)
    check = runpy.run_path(str(BUNDLES / "update.py"))["check_for_update"]
    check(parent=None, manual=False)
    utils.openLink.assert_not_called()
    check(parent=None, manual=True)
    utils.openLink.assert_called_once_with(
        "https://github.com/JSchoreels/anki/releases"
    )
