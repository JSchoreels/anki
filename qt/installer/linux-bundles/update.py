# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Update policy for read-only Linux bundles distributed on GitHub."""

from aqt.utils import openLink


def check_for_update(*, parent, manual: bool) -> None:
    if manual:
        openLink("https://github.com/JSchoreels/anki/releases")
