# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Best-effort redaction for Anki-managed Python logs."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

_MASK = "<redacted>"

# Match JSON, Python repr, query strings and ordinary key=value diagnostics.
_KEY = r"""(?:
        pass(?:word|wd)|pwd|token|secret|signature|credentials?|cookie
        |(?:access|refresh|auth|api|id|session)[_-]?token|(?:client|api)[_-]?secret
        |(?:x[_-]?)?api[_-]?key|sync[_-]?key|hkey|(?:access|secret|private)[_-]?key
        |session[_-]?id
        |x-(?:amz|goog)-(?:credential|signature|security-token)
        |(?:proxy-)?authorization
    )"""
# Names too common in ordinary diagnostics to mask outside a URL query.
_QUERY_KEY = rf"(?:{_KEY}|sig|code|key)"
_CREDENTIAL = re.compile(
    rf"""(?ix)
    (?P<label>
        (?P<query>[?&]{_QUERY_KEY}=)
        |(?P<encoded>(?<![^\W_]){_KEY}%3D)
        |--{_KEY}[ \t]+
        # A value may follow on the next line in pretty-printed output, and
        # JSON embedded in a string escapes its quotes.
        |(?<![^\W_]){_KEY}(?:\\*['"])?[ \t]*[:=](?:[ \t]*|\s*(?=\\*['"]))
    )
    (?:
        (?P<open>\\*['"])
        |(?(query)[^&#\s]*|(?(encoded)(?:(?!%26)[^&#\s])*|[^\r\n]+))
    )
    """
)
_URL_LOGIN = re.compile(
    r"""(?ix)
    (?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)
    (?:
        # A password may contain '/' or '@'; the host follows the last '@'.
        [^/\s?#@:]+:(?![0-9]*(?:[/?#\s]|$))\S*?@(?=[^\s@/?#]+(?:[/?#\s'"]|$))
        |[^/\s?#@]+@
    )
    """
)
_BEARER = re.compile(r"(?i)(\bbearer[ \t]+)[a-z0-9._~+/=-]+")
_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|glpat-[A-Za-z0-9_-]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}|xox[abeoprs]-[A-Za-z0-9-]+|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}|sl\.[A-Za-z0-9._-]{20,}"
    r"|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)
_EMAIL = re.compile(r"(?<![\w.%+'-])[\w.%+'-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+", re.I)
# Media named like icon@2x.png, and SSH Git remotes, are not addresses.
_NOT_EMAIL = re.compile(
    r"(?i)git(?:@|%40).*|.*\.(?:png|jpe?g|gif|svg|webp|avif|heic|bmp|tiff?"
    r"|mp3|mp4|m4a|ogg|oga|opus|wav|flac|webm)"
)

_SEPARATOR = r"(?:[\\/]|%2F|%5C)+"
# Start only at the first separator of a run, so long runs stay linear.
_SEPARATOR_START = r"(?<![\\/])(?<!%2F)(?<!%5C)"
# Other accounts' home folders, for example in logs copied from another computer.
_USER_FOLDER = re.compile(
    rf"""(?ix)
    (
        (?:(?<![\w.%-])[a-z]:|(?<![\w.%-]){_SEPARATOR_START})
        {_SEPARATOR}(?:users|home|documents[ ]and[ ]settings){_SEPARATOR}
    )
    (?!\s)(?:[^\\/\r\n"'<>:;|=,+*?\[\]%]|%20)+
    """
)


def redact_log_text(text: str) -> str:
    text = _URL_LOGIN.sub(r"\g<1>" + _MASK + "@", text)
    text = _redact_credentials(text)
    text = _BEARER.sub(r"\g<1>" + _MASK, text)
    text = _TOKEN.sub(_MASK, text)
    return _EMAIL.sub(_mask_email, text)


def personal_path_redactor(
    home: str, base: str | None = None, profiles: Iterable[str] = ()
) -> Callable[[str], str]:
    """Mask home, Anki data and profile folder names in shared copies of a log.

    Paths can be written with either separator, escaped or URL-encoded, so each
    folder is matched by its names rather than its exact spelling.
    """
    # Apply the most specific folder first: a profile folder is inside the
    # Anki data folder, which is usually inside the home folder.
    rules: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = []
    base = (base or "").rstrip("\\/")
    if _names_a_folder(base):
        shown_base = _shown_base(base, home)
        if names := sorted(filter(None, profiles), key=len, reverse=True):
            profile = "|".join(_name_pattern(name) for name in names)
            rules.append(
                (
                    _folder(rf"{_path_pattern(base)}({_SEPARATOR})(?:{profile})"),
                    lambda match: f"{shown_base}{match[1]}<profile>",
                )
            )
        rules.append((_folder(_path_pattern(base)), lambda _match: shown_base))
    if _names_a_folder(home):
        rules.append((_folder(_path_pattern(home)), "~"))
    rules.append((_USER_FOLDER, r"\g<1><user>"))

    def redact(text: str) -> str:
        for pattern, replacement in rules:
            text = pattern.sub(replacement, text)
        return text

    return redact


def _names_a_folder(path: str) -> bool:
    # A bare root such as / or C:\ would match every path in the log.
    return len([part for part in re.split(r"[\\/]+", path) if part]) >= 2


def _shown_base(base: str, home: str) -> str:
    home = home.rstrip("\\/")
    rest = base[len(home) :]
    if _names_a_folder(home) and base.lower().startswith(home.lower()):
        if rest[:1] in ("/", "\\"):
            return "~" + rest
    return "<anki-base>"


def _folder(pattern: str) -> re.Pattern[str]:
    # Do not match the start of a longer name, such as User 1 in User 10.
    return re.compile(rf"{pattern}(?![\w.-])", re.I)


def _path_pattern(path: str) -> str:
    parts = re.split(r"[\\/]+", path.rstrip("\\/"))
    # A POSIX or UNC path starts with a separator.
    start = _SEPARATOR_START if not parts[0] else r"(?<![\w.%-])"
    return start + _SEPARATOR.join(_name_pattern(part) for part in parts)


def _name_pattern(name: str) -> str:
    return re.escape(name).replace(r"\ ", "(?: |%20)")


def _redact_credentials(text: str) -> str:
    parts = []
    position = 0
    while match := _CREDENTIAL.search(text, position):
        parts += [text[position : match.start()], match["label"]]
        if opening := match["open"]:
            position, closing = _quoted_value_end(text, match.end(), opening)
            parts += [opening, _MASK, closing]
        else:
            position = match.end()
            parts.append(_MASK)
    parts.append(text[position:])
    return "".join(parts)


def _quoted_value_end(text: str, start: int, opening: str) -> tuple[int, str]:
    """Find the quote closing a value opened by `opening`, or the end of line.

    A value opened by an escaped quote is a string inside a string. There, a
    quote closes the value only after a backslash run of the opening's length,
    plus any number of escaped backslashes: 1, 5, 9... for an opening of \\".
    """
    escapes = len(opening) - 1
    period = 2 * (escapes + 1)
    quote = opening[-1]
    backslashes = 0
    for index in range(start, len(text)):
        char = text[index]
        if char in "\r\n":
            return index, ""
        if char == quote and backslashes % period == escapes:
            return index + 1, opening
        backslashes = backslashes + 1 if char == "\\" else 0
    return len(text), ""


def _mask_email(match: re.Match[str]) -> str:
    return match[0] if _NOT_EMAIL.fullmatch(match[0]) else _MASK
