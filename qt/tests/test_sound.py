# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import gc
import shutil
import subprocess
import threading
import wave
import weakref
from collections.abc import Callable
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import aqt
import aqt.sound
from anki.sound import SoundOrVideoTag
from anki.utils import is_lin, is_mac, is_win
from aqt.qt import QEventLoop, QTimer
from aqt.sound import (
    AVPlayer,
    MpvManager,
    SimpleProcessPlayer,
    _packagedCmd,
    is_audio_file,
)
from aqt.taskman import TaskManager


class _ProcessPlayer(SimpleProcessPlayer):
    def rank_for_tag(self, tag) -> int:
        return 0


class FakeTaskman:
    def run_on_main(self, fn: Callable[[], None]) -> None:
        fn()


class FakeStdin:
    closed = False

    def close(self) -> None:
        self.closed = True


class SlowToStopProcess:
    args = ["player"]
    returncode = 0

    def __init__(self) -> None:
        self.stdin = FakeStdin()
        self.terminated = False
        self.killed = False
        self._first_wait = True

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        if timeout == 1 and self._first_wait:
            self._first_wait = False
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode


def test_stopping_slow_player_kills_process(monkeypatch) -> None:
    monkeypatch.setattr(
        aqt.sound.gui_hooks, "av_player_did_begin_playing", lambda *_args: None
    )
    player = _ProcessPlayer(FakeTaskman())
    process = SlowToStopProcess()
    player._process = process
    player._terminate_flag = True

    player._wait_for_termination(object())

    assert process.terminated
    assert process.killed
    assert process.stdin.closed
    assert player._process is None


def test_is_audio_file_recognizes_common_formats():
    for ext in ("mp3", "wav", "ogg", "flac", "m4a", "opus", "spx", "oga"):
        assert is_audio_file(f"test.{ext}")


def test_is_audio_file_is_case_insensitive():
    for ext in ("MP3", "WAV", "OGG", "FLAC"):
        assert is_audio_file(f"test.{ext}")


def test_is_audio_file_rejects_non_audio():
    for ext in ("mp4", "avi", "jpg", "png", "pdf"):
        assert not is_audio_file(f"test.{ext}")


def test_is_audio_file_rejects_no_extension():
    assert not is_audio_file("audiofile")


def test_packagedcmd_returns_absolute_path_when_anki_audio_available():
    if not (is_mac or is_win):
        pytest.skip("anki_audio binary preference is only used on macOS/Windows")

    try:
        from pathlib import Path as _Path

        import anki_audio

        audio_pkg_path = _Path(anki_audio.__file__).parent
    except ImportError:
        pytest.skip("anki_audio package not installed")

    cmd, _env = _packagedCmd(["mpv"])
    mpv_path = Path(cmd[0])

    assert mpv_path.is_absolute(), "expected an absolute path to the packaged binary"
    assert str(audio_pkg_path) in str(mpv_path), (
        f"expected binary inside anki_audio package at {audio_pkg_path}, got {mpv_path}"
    )


def _resolved_mpv_command(args: list[str]) -> tuple[list[str], dict[str, str]]:
    cmd, env = _packagedCmd(args)
    mpv = cmd[0]
    if not Path(mpv).is_absolute():
        mpv = shutil.which(mpv)
        if mpv is None:
            pytest.skip("mpv not found")
        cmd[0] = mpv

    return cmd, env


def test_mpv_binary_runs():
    cmd, env = _resolved_mpv_command(["mpv"])
    result = subprocess.run(cmd + ["--version"], env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


def test_windows_mpv_wakes_for_commands_and_routes_replies(monkeypatch) -> None:
    from aqt import mpv

    class FakePipeError(Exception):
        pass

    class FakePlayer(mpv.MPVBase):
        def __init__(self):
            self.debug = False
            self._sock = object()
            self._prepare_thread()

    player = FakePlayer()
    writes: list[bytes] = []
    sleeps: list[float] = []
    waits: list[float] = []
    thread_id = 11
    reads = iter(
        [
            None,  # idle: sending a command should wake the reader
            None,  # command sent, reply not ready yet
            b'{"event":"file-loaded"}\n{"error":"success",',
            b'"data":"first reply"}\n',
            None,  # idle again: a second caller sends another command
            b'{"error":"property unavailable"}\n',
            None,  # idle: stop the reader
        ]
    )

    def read_file(sock, size):
        assert sock is player._sock
        chunk = next(reads)
        if chunk is None:
            raise FakePipeError(232)
        return 0, chunk

    def wait_for_request(timeout):
        nonlocal thread_id
        waits.append(timeout)
        if len(waits) <= 2:
            thread_id = 11 if len(waits) == 1 else 22
            player._send_message({"command": ["get_property", "filename"]})
            # A successful write wakes an idle pipe reader immediately.
            assert player._request_sent.is_set()
        else:
            player._stop_event.set()
        return player._request_sent.is_set()

    monkeypatch.setattr(mpv, "is_win", True)
    monkeypatch.setattr(
        mpv, "pywintypes", SimpleNamespace(error=FakePipeError), raising=False
    )
    monkeypatch.setattr(
        mpv,
        "winerror",
        SimpleNamespace(ERROR_NO_DATA=232, ERROR_BROKEN_PIPE=109),
        raising=False,
    )
    monkeypatch.setattr(
        mpv,
        "win32file",
        SimpleNamespace(
            ReadFile=read_file, WriteFile=lambda sock, data: writes.append(data)
        ),
        raising=False,
    )
    monkeypatch.setattr(player, "_thread_id", lambda: thread_id)
    monkeypatch.setattr(player._request_sent, "wait", wait_for_request)
    monkeypatch.setattr(mpv.time, "sleep", sleeps.append)

    player._reader()

    thread_id = 11
    assert player._get_response(timeout=0) == "first reply"
    thread_id = 22
    with pytest.raises(mpv.MPVCommandError, match="property unavailable"):
        player._get_response(timeout=0)
    assert player._get_event() == {"event": "file-loaded"}
    assert player._get_event() is None
    assert len(writes) == 2
    assert sleeps == [0.001]
    assert waits == [0.1, 0.1, 0.1]
    assert player._request_queue.empty()


@pytest.fixture
def generated_wav(tmp_path: Path) -> Path:
    wav_path = tmp_path / "silence.wav"
    with wave.open(str(wav_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(44_100)
        wav.writeframes(b"\0\0" * 4_410)
    return wav_path


def test_mpv_can_play_generated_wav(generated_wav: Path):
    cmd, env = _resolved_mpv_command(
        [
            "mpv",
            "--no-terminal",
            "--force-window=no",
            "--audio-display=no",
            "--keep-open=no",
            "--autoload-files=no",
            "--ao=null",
            "--vo=null",
            "--",
            str(generated_wav),
        ]
    )

    result = subprocess.run(cmd, env=env, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode()


@pytest.fixture
def silent_mpv(monkeypatch):
    if is_lin:
        _resolved_mpv_command(["mpv"])
    monkeypatch.setattr(
        MpvManager, "default_argv", MpvManager.default_argv + ["--ao=null", "--vo=null"]
    )


def test_mpvmanager_can_play_generated_wav(
    monkeypatch, qapp, silent_mpv, tmp_path: Path, generated_wav: Path
) -> None:
    window = SimpleNamespace(weakref=lambda: None)
    window.taskman = TaskManager(window)
    monkeypatch.setattr(aqt, "mw", window)
    loop = QEventLoop()
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    completions = []

    def finished() -> None:
        completions.append(threading.current_thread())
        loop.quit()

    manager = MpvManager(str(tmp_path), str(tmp_path))
    try:
        # A late event must use the original dispatcher, even if the global
        # main window has already gone away.
        monkeypatch.setattr(aqt, "mw", None)
        for attempt in range(2):
            if attempt:
                # The event reader must also handle a replacement mpv process.
                manager._stop_process()
            manager.play(SoundOrVideoTag(filename=generated_wav.name), finished)
            timeout.start(5_000)
            loop.exec()
            assert completions == [threading.main_thread()] * (attempt + 1)
    finally:
        timeout.stop()
        manager.shutdown()
        window.taskman._no_collection_executor.shutdown()
        window.taskman._collection_executor.shutdown()
        qapp.processEvents()
    assert not manager.is_running()
    assert not manager._thread.is_alive()
    assert not manager._event_thread.is_alive()


def test_mpv_discards_completions_queued_before_shutdown(
    silent_mpv, tmp_path: Path, generated_wav: Path
) -> None:
    posted: Queue[Callable[[], None]] = Queue()
    taskman = MagicMock()
    taskman.run_on_main.side_effect = posted.put
    taskman.run_in_background.side_effect = lambda task, *args, **kwargs: task()
    manager = MpvManager(str(tmp_path), str(tmp_path), taskman=taskman)
    finished = MagicMock()
    try:
        tag = SoundOrVideoTag(filename=generated_wav.name)
        manager.play(tag, finished)
        first = posted.get(timeout=5)
        first()
        manager.play(tag, finished)
        first()  # a duplicate notification for the first file
        second = posted.get(timeout=5)
    finally:
        manager.shutdown()
    second()
    finished.assert_called_once_with()


def test_delayed_registration_cannot_restart_a_closed_player(
    silent_mpv, tmp_path: Path
) -> None:
    taskman = MagicMock()
    manager = MpvManager(str(tmp_path), str(tmp_path), taskman=taskman)
    register = taskman.run_in_background.call_args.args[0]
    manager.shutdown()
    manager.shutdown()
    register()
    assert not manager.is_running()
    assert not manager._event_thread.is_alive()


def test_collecting_closed_mpv_does_not_wait_again(silent_mpv, tmp_path):
    taskman = SimpleNamespace(run_in_background=lambda *args, **kwargs: None)
    manager = MpvManager(str(tmp_path), str(tmp_path), taskman=taskman)
    player = weakref.ref(manager)
    process = manager._proc
    manager.shutdown()
    assert process.poll() is not None
    # Add-ons like HyperTTS instrument Popen.wait(), even for an exited child.
    process.wait = MagicMock(wraps=process.wait)
    del manager
    gc.collect()
    assert player() is None
    process.wait.assert_not_called()


def test_failed_mpv_connection_reaps_child_immediately(
    monkeypatch, silent_mpv, tmp_path
):
    processes = []

    def fail_connect(manager):
        processes.append(manager._proc)
        raise aqt.mpv.MPVProcessError("connection failed")

    monkeypatch.setattr(MpvManager, "_start_socket", fail_connect)
    with pytest.raises(aqt.mpv.MPVProcessError, match="connection failed"):
        MpvManager(str(tmp_path), str(tmp_path), taskman=MagicMock())
    assert processes[0].poll() is not None


def test_unresponsive_mpv_is_killed_and_reaped():
    process = MagicMock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("mpv", 1), -9]
    aqt.mpv._terminate_process(process)
    process.kill.assert_called_once()
    assert process.wait.call_count == 2


def test_previous_profile_completion_cannot_interrupt_new_audio() -> None:
    audio = AVPlayer()
    first = MagicMock()
    second = MagicMock()
    audio.players = [first]
    audio.play_file_with_caller("first.wav", "old caller")
    finish_previous = first.play.call_args.args[1]
    audio.shutdown()
    assert audio.current_caller is None
    assert audio.current_player is None
    audio.players.append(second)
    audio.play_file_with_caller("second.wav", "new caller")
    finish_previous()
    assert audio.current_player is second
    assert audio.current_caller == "new caller"
