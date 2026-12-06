# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("close_output", [False, True])
def test_console_logging_allows_cleanup_after_output_pipe_closes(
    tmp_path: Path, close_output: bool
) -> None:
    script = """
import logging
import sys
from aqt.log import setup_logging

setup_logging(sys.argv[1], level=logging.INFO)
logging.info("ready")
sys.stdin.readline()
logging.warning("closing server")
logging.warning("finishing cleanup")
logging.shutdown()
sys.stdout.flush()
sys.stderr.write("cleanup completed\\n")
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        assert "ready" in process.stdout.readline()
        if close_output:
            process.stdout.close()
        process.stdin.write("close\n")
        process.stdin.flush()
        process.wait(timeout=30)
        diagnostics = process.stderr.read()
        if not close_output:
            output = process.stdout.read()
            assert "closing server" in output
            assert "finishing cleanup" in output

    assert process.returncode == 0, diagnostics
    assert diagnostics == "cleanup completed\n"
    captured = (tmp_path / "execution.log").read_text(encoding="utf-8")
    assert "finishing cleanup" in captured
    assert captured.endswith("cleanup completed\n")


@pytest.mark.parametrize(
    "error_number",
    [
        errno.EIO,
        errno.EACCES,
        pytest.param(
            errno.EINVAL,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="Windows uses EINVAL for a closed pipe"
            ),
        ),
    ],
)
def test_console_logging_reports_other_output_errors(
    tmp_path: Path, error_number: int
) -> None:
    script = """
import logging
import sys
from aqt.log import setup_logging

class FailingOutput:
    def write(self, message):
        raise OSError(int(sys.argv[2]), "unexpected output failure")

    def flush(self):
        pass

sys.stdout = FailingOutput()
setup_logging(sys.argv[1], level=logging.INFO)
logging.warning("closing server")
"""
    process = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), str(error_number)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert process.returncode == 0
    assert "unexpected output failure" in process.stderr
    assert "closing server" in process.stderr


def test_execution_log_keeps_console_output_across_restarts(tmp_path: Path) -> None:
    script = """
import logging, sys
from aqt.log import setup_logging
setup_logging(sys.argv[1], level=logging.INFO)
logger = logging.getLogger("aqt.rwkv_scheduler")
logger.info("review %s", sys.argv[2])
print("日本語")
print("traceback detail", file=sys.stderr)
"""
    for session in ("first", "second"):
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path), session],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        assert f"review {session}" in result.stdout
        assert result.stderr == "traceback detail\n"

    text = (tmp_path / "execution.log").read_text(encoding="utf-8")
    assert text.index("review first") < text.index("review second")
    assert text.count("日本語\ntraceback detail\n") == 2


def test_execution_log_exports_rotated_parts_oldest_first(tmp_path: Path) -> None:
    import logging

    from aqt.log import ExecutionLog

    log = ExecutionLog(tmp_path / "execution.log")
    try:
        # Write the newest part first: only the dated names set the order.
        log.handle(logging.makeLogRecord({"msg": "three\n"}))
        (tmp_path / "execution.log.2026-12-02").write_text("two\n")
        (tmp_path / "execution.log.2026-12-01").write_text("one\n")
        assert log.snapshot() == os.linesep.join(("one", "two", "three", "")).encode()
    finally:
        log.close()


def test_execution_log_rotates_a_file_from_a_previous_day(tmp_path: Path) -> None:
    import logging
    import time

    from aqt.log import ExecutionLog

    path = tmp_path / "execution.log"
    path.write_text("yesterday\n")
    yesterday = time.time() - 24 * 60 * 60
    os.utime(path, (yesterday, yesterday))
    log = ExecutionLog(path)
    try:
        log.handle(logging.makeLogRecord({"msg": "today\n"}))
        log.flush()

        backups = list(tmp_path.glob("execution.log.*"))
        assert len(backups) == 1
        assert backups[0].read_text() == "yesterday\n"
        assert path.read_text() == os.linesep.join(("today", ""))
        assert log.paths() == [backups[0], path]
    finally:
        log.close()


def test_execution_log_orders_legacy_dated_and_live_files(tmp_path: Path) -> None:
    from aqt.log import ExecutionLog

    log = ExecutionLog(tmp_path / "execution.log")
    for suffix in ("2026-12-02", "1", "2026-12-01", "2"):
        (tmp_path / f"execution.log.{suffix}").write_text(suffix)
    (tmp_path / "execution.log.note").write_text("unrelated")
    (tmp_path / "execution.log").write_text("live")
    try:
        assert [p.name for p in log.paths()] == [
            "execution.log.2",
            "execution.log.1",
            "execution.log.2026-12-01",
            "execution.log.2026-12-02",
            "execution.log",
        ]
    finally:
        log.close()


def test_rollover_removes_legacy_backups_older_than_14_days(tmp_path: Path) -> None:
    import time

    from aqt.log import ExecutionLog

    log = ExecutionLog(tmp_path / "execution.log")
    old, recent = tmp_path / "execution.log.2", tmp_path / "execution.log.1"
    old.write_text("old")
    recent.write_text("recent")
    stale = time.time() - 15 * 24 * 60 * 60
    os.utime(old, (stale, stale))
    try:
        log.doRollover()
        assert not old.exists()
        assert recent.exists()
    finally:
        log.close()


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_bytes("".join(line + "\n" for line in lines).encode())


def test_snapshot_keeps_the_newest_content_within_the_limit(
    tmp_path: Path, monkeypatch
) -> None:
    from aqt import log as log_module
    from aqt.log import ExecutionLog

    log = ExecutionLog(tmp_path / "execution.log")
    _write_lines(tmp_path / "execution.log.2026-12-01", ["old-1", "old-2"])
    _write_lines(tmp_path / "execution.log.2026-12-02", ["mid-1", "mid-2"])
    _write_lines(tmp_path / "execution.log", ["new-1", "new-2"])
    try:
        monkeypatch.setattr(log_module, "_SNAPSHOT_LIMIT", 100)
        assert log.snapshot().decode().split() == [
            "old-1",
            "old-2",
            "mid-1",
            "mid-2",
            "new-1",
            "new-2",
        ]

        # Room for the live file and the tail of the previous one, cut at a line.
        monkeypatch.setattr(log_module, "_SNAPSHOT_LIMIT", 12 + 8)
        assert log.snapshot().decode().split() == ["mid-2", "new-1", "new-2"]

        monkeypatch.setattr(log_module, "_SNAPSHOT_LIMIT", 12)
        assert log.snapshot().decode().split() == ["new-1", "new-2"]
    finally:
        log.close()


def test_snapshot_cut_never_exports_a_partial_line(tmp_path: Path, monkeypatch) -> None:
    from aqt import log as log_module
    from aqt.log import ExecutionLog

    log = ExecutionLog(tmp_path / "execution.log")
    _write_lines(tmp_path / "execution.log", [f"line-{n:02d}" for n in range(10)])
    try:
        for limit in range(1, 90):
            monkeypatch.setattr(log_module, "_SNAPSHOT_LIMIT", limit)
            exported = log.snapshot().decode()
            assert len(exported) <= limit
            assert all(line.startswith("line-") for line in exported.splitlines())
            assert exported == "" or exported.endswith("\n")
    finally:
        log.close()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            '{"password": "two \\"quoted\\" words", "status": 401}',
            '{"password": "<redacted>", "status": 401}',
        ),
        ("Authorization: Bearer example-token", "Authorization: <redacted>"),
        ("Authorization: Basic dXNlcjpwYXNz", "Authorization: <redacted>"),
        ("--password 'secret words'", "--password '<redacted>'"),
        ("syncKey=one&two more", "syncKey=<redacted>"),
        ("GET /?access_token=private&deck=12", "GET /?access_token=<redacted>&deck=12"),
        ("https://me:secret@example.org/path", "https://<redacted>@example.org/path"),
        ("user+anki%40example.org", "<redacted>"),
        ("tokenizer=ready token_count=12", "tokenizer=ready token_count=12"),
        ("found ghp_fake123", "found <redacted>"),
        # JSON logged inside a string, including an escaped quote in the value.
        (
            r'body="{\"password\": \"two \\\"q\\\" words\", \"user\": \"x\"}"',
            r'body="{\"password\": \"<redacted>\", \"user\": \"x\"}"',
        ),
        (
            '"password":\n  "multi-line",\n"user": "x"',
            '"password":\n  "<redacted>",\n"user": "x"',
        ),
        ("form password%3Done%26user%3Dme", "form password%3D<redacted>%26user%3Dme"),
        ("Set-Cookie: ankiweb=private; Path=/", "Set-Cookie: <redacted>"),
        (
            "GET /f?X-Amz-Credential=AK%2F1&X-Amz-Date=1&X-Amz-Signature=ff ok",
            "GET /f?X-Amz-Credential=<redacted>&X-Amz-Date=1&X-Amz-Signature=<redacted> ok",
        ),
        (
            "/c?sig=ab&key=cd&code=ef",
            "/c?sig=<redacted>&key=<redacted>&code=<redacted>",
        ),
        ("code: 401 key=deck_config", "code: 401 key=deck_config"),
        ("https://me:se/cr@t@example.org/x", "https://<redacted>@example.org/x"),
        ("https://example.org:8080/x", "https://example.org:8080/x"),
        ("key sk-proj-abcdefghijklmnopqrstu", "key <redacted>"),
        ("dropbox sl.Babcdefghijklmnopqrstu", "dropbox <redacted>"),
        ("missing icon@2x.png", "missing icon@2x.png"),
        ("git@github.com:org/repo.git", "git@github.com:org/repo.git"),
    ],
)
def test_redacts_recognizable_log_values(message: str, expected: str) -> None:
    from aqt.log_redaction import redact_log_text

    assert redact_log_text(message) == expected
    assert redact_log_text(expected) == expected


@pytest.mark.parametrize(
    ("home", "base", "message", "expected"),
    [
        (
            "/home/jane",
            "/home/jane/.local/share/Anki2",
            'File "/home/jane/.local/share/Anki2/Jane Doe/addons21/x.py", line 3',
            'File "~/.local/share/Anki2/<profile>/addons21/x.py", line 3',
        ),
        (
            "C:\\Users\\Jane Doe",
            "C:\\Users\\Jane Doe\\AppData\\Roaming\\Anki2",
            "file:///c:/users/jane%20doe/AppData/Roaming/Anki2/Jane%20Doe/x.jpg",
            "file:///~\\AppData\\Roaming\\Anki2/<profile>/x.jpg",
        ),
        (
            "/home/jane",
            "D:\\Anki Data",
            '"D:\\\\Anki Data\\\\Jane Doe\\\\collection.anki2"',
            '"<anki-base>\\\\<profile>\\\\collection.anki2"',
        ),
        (
            "/home/jane",
            "/home/jane/Anki2",
            "/home/jane/Anki2/Jane Doe2/x /home/janet/y C:\\Users\\Bob Ray\\z",
            "~/Anki2/Jane Doe2/x /home/<user>/y C:\\Users\\<user>\\z",
        ),
    ],
)
def test_personal_path_redactor_masks_personal_folder_names(
    home: str, base: str, message: str, expected: str
) -> None:
    from aqt.log_redaction import personal_path_redactor

    redact = personal_path_redactor(home, base, ["Jane Doe"])

    assert redact(message) == expected
    assert redact(expected) == expected


def test_redaction_stays_fast_on_long_runs() -> None:
    import time

    from aqt.log_redaction import personal_path_redactor, redact_log_text

    redact_paths = personal_path_redactor("/home/jane", "/home/jane/Anki2", ["Jane"])
    started = time.perf_counter()
    for text in ("/" * 100_000, 'password=\\"' + "\\" * 100_000, "a@" * 50_000):
        redact_paths(redact_log_text(text))

    assert time.perf_counter() - started < 5


def test_secrets_are_redacted_before_log_files_are_written(tmp_path: Path) -> None:
    script = """
import logging, sys
from aqt.log import setup_logging
log = setup_logging(sys.argv[1], level=logging.INFO)
sys.stdout.write("pass")
sys.stderr.write("user+")
sys.stdout.write("word=synthetic-pass")
sys.stdout.flush()
assert b"synthetic-pass" not in log.snapshot()
sys.stderr.write("anki@example.invalid\\n")
print()
logging.getLogger("addon.example").warning("Authorization: Bearer %s", "synthetic-token")
sys.stderr.write("token=synthetic-unfinished")
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], check=True, capture_output=True
    )
    execution = (tmp_path / "execution.log").read_text()
    addon = (tmp_path / "addons/example/example.log").read_text()
    assert execution.count("<redacted>") == 4
    assert "Authorization: <redacted>" in addon
    for secret in ("synthetic-", "user+", "example.invalid"):
        assert secret not in execution
        assert secret not in addon


def test_github_attachment_keeps_full_rotated_log(tmp_path, monkeypatch):
    from aqt import execution_logs
    from aqt.log import ExecutionLog
    from aqt.qt import QApplication, QTimer

    app = QApplication.instance() or QApplication([])
    older = ("older 日本語 & # + %\r\n" * 6000).encode()
    latest = "session\u00a0finished\r\n".encode()
    log = ExecutionLog(tmp_path / "execution.log")
    Path(log.baseFilename + ".1").write_bytes(older + b"password=")
    Path(log.baseFilename).write_bytes(b"legacy password\r\n" + latest)
    opened = []
    folders = []
    reviews = []

    def accept():
        dialog = app.activeModalWidget()
        reviews.append(dialog.textValue())
        dialog.accept()

    monkeypatch.setattr(execution_logs.tr, "_translate", lambda *args, **kwargs: "")
    monkeypatch.setattr(execution_logs, "openLink", opened.append)
    monkeypatch.setattr(
        execution_logs, "openFolder", lambda path: folders.append(Path(path))
    )
    try:
        QTimer.singleShot(0, lambda: app.activeModalWidget().reject())
        execution_logs.post_logs(None, log)
        assert not opened and not folders

        QTimer.singleShot(0, accept)
        execution_logs.post_logs(None, log)
        assert reviews[0].count("older 日本語") == 6000
        assert "finished" in reviews[0]
        assert "password=<redacted>" in reviews[0]
        assert "legacy password" not in reviews[0]
        assert opened == ["https://github.com/JSchoreels/anki/issues/new"]
        attachment = (folders[0] / "anki-execution.log").read_bytes()
        assert attachment == older + b"password=<redacted>\r\n" + latest
    finally:
        log.close()


def test_help_menu_exports_and_opens_a_reviewed_issue(tmp_path, monkeypatch):
    import logging
    from types import SimpleNamespace

    from aqt import execution_logs
    from aqt.forms.main import Ui_MainWindow
    from aqt.log import ExecutionLog
    from aqt.main import AnkiQt
    from aqt.qt import QApplication, QMainWindow, QTimer
    from aqt.utils import tr

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    window = AnkiQt.__new__(AnkiQt)
    QMainWindow.__init__(window)
    window.form = Ui_MainWindow()
    window.form.setupUi(window)
    log = ExecutionLog(tmp_path / "execution.log")
    home = tmp_path / "home" / "Jane Doe"
    base = home / "Anki2"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    try:
        window.app = SimpleNamespace(execution_log=log)
        window.pm = SimpleNamespace(
            base=str(base), name="Jane", db=object(), profiles=lambda: ["Jane"]
        )
        window.setupMenus()
        export = window.form.actionExportExecutionLog
        report = window.form.actionPostLogs
        assert {export, report} <= set(window.form.menuHelp.actions())
        log.handle(logging.makeLogRecord({"msg": "review complete\n"}))
        log.handle(logging.makeLogRecord({"msg": f"opened {base / 'Jane'}\n"}))
        destination = tmp_path / "export.log"
        monkeypatch.setattr(
            execution_logs.QFileDialog,
            "getSaveFileName",
            lambda *args: (str(destination), ""),
        )
        export.trigger()
        opened_profile = os.path.join("~", "Anki2") + os.sep + "<profile>"
        original_log = os.linesep.join(
            ("review complete", f"opened {opened_profile}", "")
        ).encode()
        assert destination.read_bytes() == original_log

        opened = []

        def edit_attachment():
            dialog = app.activeModalWidget()
            dialog.setTextValue(f"edited review by reviewer@example.invalid in {home}")
            dialog.accept()

        monkeypatch.setattr(execution_logs, "openLink", opened.append)
        folders = []
        monkeypatch.setattr(
            execution_logs, "openFolder", lambda path: folders.append(Path(path))
        )
        retained = log.snapshot()
        QTimer.singleShot(0, edit_attachment)
        report.trigger()
        assert opened == ["https://github.com/JSchoreels/anki/issues/new"]
        attachment = (folders[0] / "anki-execution.log").read_bytes()
        assert attachment == b"edited review by <redacted> in ~"
        assert log.snapshot() == retained
    finally:
        log.close()
        window.deleteLater()
        app.processEvents()


def test_execution_log_writes_unfinished_output_in_bounded_parts(
    tmp_path: Path,
) -> None:
    from aqt.log import ExecutionLog

    log = ExecutionLog(tmp_path / "execution.log")
    progress = "".join(
        f"\r{percent}% token=synthetic-progress" for percent in range(5000)
    )
    try:
        log.write_console("stderr", progress)

        assert Path(log.baseFilename).stat().st_size > 0
        exported = log.snapshot().decode()
        assert exported.count("% token=<redacted>") == 5000
        assert "synthetic-progress" not in exported
    finally:
        log.close()


def test_stale_github_attachments_are_removed(tmp_path: Path, monkeypatch) -> None:
    import tempfile
    import time

    from aqt import execution_logs

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stale = tmp_path / "anki-github-issue-stale"
    recent = tmp_path / "anki-github-issue-recent"
    unrelated = tmp_path / "other-stale"
    for folder in (stale, recent, unrelated):
        folder.mkdir()
        (folder / "anki-execution.log").write_text("log")
    two_hours_ago = time.time() - 2 * 60 * 60
    for folder in (stale, unrelated):
        os.utime(folder, (two_hours_ago, two_hours_ago))

    execution_logs.remove_stale_attachments()

    assert not stale.exists()
    assert recent.exists()
    assert unrelated.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file permissions")
def test_addon_log_files_are_private(tmp_path: Path) -> None:
    script = """
import logging, sys
from aqt.log import setup_logging
setup_logging(sys.argv[1], level=logging.INFO)
logging.getLogger("addon.example").warning("ready")
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], check=True, capture_output=True
    )

    mode = (tmp_path / "addons/example/example.log").stat().st_mode
    assert mode & 0o777 == 0o600
