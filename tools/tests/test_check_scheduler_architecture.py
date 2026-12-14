# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tools.check_scheduler_architecture import check


@pytest.fixture(autouse=True)
def isolated_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def write(path: str, text: str) -> Path:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(text.encode())
    return file


@pytest.mark.parametrize(
    "path",
    [
        "rslib/src/scheduler/fsrs/params.rs",
        "rslib/src/scheduler/rwkv.rs",
        "qt/aqt/rwkv_scheduler.py",
        "qt/aqt/rwkv/cache/read.py",
        "pylib/anki/scheduler/v3.py",
        "qt/tests/test_rwkv_scheduler/test_inputs.py",
        "qt/tests/test_rwkv_history.py",
    ],
)
def test_limit_counts_last_line_even_without_a_newline(path: str) -> None:
    write(path, "\r\n" * 2_000)
    assert check(staged=False) == []
    write(path, "\r\n" * 2_000 + "# end")
    [error] = check(staged=False)
    assert path in error and "2001" in error


@pytest.mark.parametrize(
    ("path", "source", "expected"),
    [
        ("qt/aqt/rwkv/one.py", "from aqt import rwkv_scheduler as api", "facade"),
        (
            "qt/aqt/rwkv/one.py",
            "def f():\n    from ..rwkv_scheduler import foo",
            "facade",
        ),
        ("qt/aqt/rwkv/__init__.py", "import aqt.rwkv_scheduler", "facade"),
        ("pylib/anki/scheduler/v3.py", "from aqt.qt import QWidget", "Qt"),
        ("qt/aqt/rwkv_types.py", "from aqt.rwkv import models", "low-level"),
        ("qt/aqt/rwkv_native_codec.py", "import aqt.rwkv.common", "low-level"),
        (
            "qt/aqt/rwkv/cache.py",
            "from .runtime_state import _reviewer_backend_warmup_states as store",
            "lifecycle",
        ),
        (
            "qt/aqt/rwkv/cache.py",
            "def f():\n    state._rwkv_memorised_history_identity_cache.clear()",
            "lifecycle",
        ),
        (
            "qt/aqt/rwkv/cache.py",
            'getattr(state, "_reviewer_backend_warmup_generations")',
            "lifecycle",
        ),
        (
            "qt/aqt/rwkv/cache.py",
            "runtime_state.lifecycle._states.clear()",
            "lifecycle",
        ),
        ("qt/aqt/rwkv/cache.py", "lifecycle._pending[key] = 4", "lifecycle"),
        (
            "qt/aqt/rwkv/cache.py",
            "with state._reviewer_backend_execution_lock:\n    pass",
            "lifecycle",
        ),
        (
            "qt/aqt/rwkv/cache.py",
            "from .runtime_state import _reviewer_backend_state_lock as lock",
            "lifecycle",
        ),
    ],
)
def test_forbidden_dependencies_include_deferred_imports(
    path: str, source: str, expected: str
) -> None:
    write(path, source)
    [error] = check(staged=False)
    assert path in error and expected in error


def test_aliases_remain_available_to_facade_and_tests() -> None:
    write("qt/aqt/rwkv/runtime_state.py", "_reviewer_backend_warmup_states = {}")
    write("qt/aqt/rwkv/lifecycle.py", "states = self._reviewer_backend_warmup_states")
    write(
        "qt/aqt/rwkv/cache.py",
        "runtime_state.lifecycle.is_ready(key)\nother._states.clear()",
    )
    write(
        "qt/aqt/rwkv_scheduler.py",
        "from .rwkv.runtime_state import _reviewer_backend_warmup_states",
    )
    write("qt/tests/test_rwkv_scheduler/test_backend.py", "import aqt.rwkv_scheduler")
    assert check(staged=False) == []


def test_cycle_includes_relative_and_conditional_imports() -> None:
    write("qt/aqt/rwkv/first.py", "from . import second as b")
    write("qt/aqt/rwkv/second.py", "from aqt.rwkv.third import fn")
    write("qt/aqt/rwkv/third.py", "if enabled:\n    import aqt.rwkv.first")
    [error] = check(staged=False)
    assert "circular" in error
    assert all(f"aqt.rwkv.{name}" in error for name in ("first", "second", "third"))


def test_imports_that_do_not_run_at_load_time_do_not_create_cycles() -> None:
    write("qt/aqt/rwkv/first.py", "from . import second")
    write(
        "qt/aqt/rwkv/second.py",
        "if TYPE_CHECKING:\n    from . import first\n"
        "async def f():\n    import aqt.rwkv.first\n",
    )
    assert check(staged=False) == []


def test_syntax_error_cannot_skip_dependency_checks() -> None:
    write("qt/aqt/rwkv/a.py", "from . import")
    [error] = check(staged=False)
    assert "qt/aqt/rwkv/a.py" in error


def test_staged_mode_never_uses_working_files_when_index_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write("qt/aqt/rwkv/first.py", "value = 1")
    monkeypatch.setenv("GIT_DIR", str(Path.cwd() / "missing"))
    with pytest.raises(subprocess.CalledProcessError):
        check(staged=True)


def test_hook_checks_index_including_unchanged_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A test launched from a Git hook must never use the caller's index.
    local_env = subprocess.check_output(
        ["git", "rev-parse", "--local-env-vars"], text=True
    )
    for var in local_env.splitlines():
        monkeypatch.delenv(var, raising=False)
    subprocess.run(["git", "init", "--quiet"], check=True)
    write("qt/aqt/rwkv/first.py", "from . import second")
    path = "qt/aqt/rwkv/second.py"
    write(path, "value = 1")
    subprocess.run(["git", "add", "qt"], check=True)

    write(path, "from . import first")
    write("rslib/src/scheduler/large file.rs", "\n" * 2_001)
    assert check(staged=True) == []
    assert len(check(staged=False)) == 2

    subprocess.run(["git", "add", path, "rslib"], check=True)
    write(path, "value = 2")
    Path("rslib/src/scheduler/large file.rs").unlink()
    errors = check(staged=True)
    assert any("circular" in error for error in errors)
    assert any("large file.rs" in error for error in errors)
    assert check(staged=False) == []
