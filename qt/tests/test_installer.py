# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import argparse
import os
import py_compile
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from tools.build_installer import (
    PORTABLE_BUNDLE,
    PORTABLE_DATA_DIR,
    PORTABLE_FORMAL_NAME,
    PORTABLE_MARKER,
    _find_fcitx_file,
    build,
    bundle_fcitx,
    export_constraints,
    get_artifact_version,
    get_briefcase_config_args,
    get_briefcase_environ,
    get_briefcase_output_format,
    get_briefcase_sources_path,
    get_briefcase_template_path,
    get_platform_suffix,
    get_portable_archive_path,
    get_signing_args,
    get_support_hash_args,
    get_uv_binary,
    installer_dir,
    main,
    normalize_wheel_path,
    package,
    package_portable_archive,
    remove_visualstudio_debug_info,
    repair_macos_anki_audio_layout,
)

support_dir = Path(__file__).parent / "support"
dummy_wheel_path = support_dir / "dummy_package-0.1.0-py3-none-any.whl"


@pytest.fixture
def out_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("tools.build_installer.out_dir", tmp_path)
    monkeypatch.setattr("tools.build_installer.portable_out_dir", tmp_path / "portable")
    shutil.copy(dummy_wheel_path, tmp_path / dummy_wheel_path.name)
    return tmp_path


@pytest.fixture
def wheel_path(out_dir: Path) -> Path:
    return out_dir / dummy_wheel_path.name


def build_args(wheel_path: Path) -> dict[str, Any]:
    return dict(aqt_wheel=wheel_path, anki_wheel=wheel_path, skip_fcitx=True)


@pytest.fixture
def cmd_args(wheel_path: Path) -> argparse.Namespace:
    version = "0.0.1"
    return argparse.Namespace(version=version, portable=False, **build_args(wheel_path))


@pytest.fixture
def bundle_dir_with_fcitx(
    monkeypatch, mocker, tmp_path: Path
) -> tuple[Path, MagicMock]:
    sources = tmp_path / "sources"
    pyqt6_qt6 = sources / "app_packages" / "PyQt6" / "Qt6"
    pic_dest = pyqt6_qt6 / "plugins" / "platforminputcontexts"
    pic_dest.mkdir(parents=True)

    fake_plugin = tmp_path / "libfcitx5platforminputcontextplugin.so"
    fake_plugin.touch()
    fake_dbus = tmp_path / "libFcitx5Qt6DBusAddons.so.1"
    fake_dbus.touch()

    monkeypatch.setattr("sys.platform", "linux")
    mocker.patch(
        "tools.build_installer.get_briefcase_sources_path", return_value=sources
    )
    mocker.patch("tools.build_installer._find_fcitx_file", return_value=fake_plugin)

    def mock_copy2(src: Path, dst: Path) -> None:
        dst = Path(dst)
        if dst.is_dir():
            (dst / Path(src).name).touch()

    mocker.patch("tools.build_installer.shutil.copy2", side_effect=mock_copy2)

    def intercept_glob(_, pattern: str):
        if "libFcitx5Qt6DBusAddons" in pattern:
            return iter([fake_dbus])
        return iter([])

    mocker.patch.object(Path, "glob", intercept_glob)
    mock_patchelf = mocker.patch("subprocess.check_call")
    return (tmp_path, mock_patchelf)


@pytest.mark.parametrize(
    "platform, template",
    [
        ("win32", "windows-template"),
        ("darwin", "mac-template"),
        ("linux", "linux-template"),
    ],
)
def test_template_path(monkeypatch, platform: str, template: str) -> None:
    monkeypatch.setattr("sys.platform", platform)
    assert get_briefcase_template_path() == (installer_dir / template)


@pytest.mark.parametrize(
    "platform, root",
    [
        ("win32", "Release"),
        ("darwin", "Resources"),
        ("linux", "anki"),
    ],
)
def test_sources_path(monkeypatch, tmp_path: Path, platform: str, root: str) -> None:
    monkeypatch.setattr("sys.platform", platform)
    sources_path = get_briefcase_sources_path(tmp_path)
    assert sources_path.name == root


@pytest.mark.parametrize("machine, arch", [("AMD64", "x64"), ("ARM64", "ARM64")])
@pytest.mark.parametrize("portable", [False, True])
def test_windows_package_excludes_debug_files(
    monkeypatch, tmp_path: Path, machine: str, arch: str, portable: bool
) -> None:
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: machine)
    sources = (
        tmp_path / "build" / "anki" / "windows" / "visualstudio" / arch / "Release"
    )
    assert get_briefcase_sources_path(tmp_path, portable=portable) == sources
    sources.mkdir(parents=True)
    name = PORTABLE_FORMAL_NAME if portable else "Anki"
    for suffix in [".exe", ".pdb", ".exe.metagen"]:
        (sources / f"{name}{suffix}").touch()

    remove_visualstudio_debug_info(tmp_path, portable=portable)

    assert sorted(path.name for path in sources.iterdir()) == [f"{name}.exe"]


def test_portable_sources_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.platform", "darwin")
    sources_path = get_briefcase_sources_path(tmp_path, portable=True)
    assert sources_path == (
        tmp_path
        / "build"
        / "anki"
        / "macos"
        / "app"
        / f"{PORTABLE_FORMAL_NAME}.app"
        / "Contents"
        / "Resources"
    )


@pytest.mark.parametrize(
    "platform, output_format",
    [("linux", ["linux", "zip"]), ("win32", ["windows", "visualstudio"])],
)
def test_output_format(monkeypatch, platform: str, output_format: list[str]) -> None:
    monkeypatch.setattr("sys.platform", platform)
    assert get_briefcase_output_format() == output_format


def test_briefcase_config(out_dir: Path, cmd_args: argparse.Namespace) -> None:
    config = get_briefcase_config_args(cmd_args)
    assert f'version="{cmd_args.version}"' in config
    assert (
        f'requires=["{normalize_wheel_path(cmd_args.aqt_wheel)}[qt,audio]","{normalize_wheel_path(cmd_args.anki_wheel)}"]'
        in config
    )
    assert any(s.startswith("template=") for s in config)
    assert any(s.startswith('support_package_hash="sha256:') for s in config)
    assert not any(s.startswith("requirement_installer_args=") for s in config)


def test_briefcase_config_constraints(
    out_dir: Path, cmd_args: argparse.Namespace
) -> None:
    constraints_path = out_dir / "constraints.txt"
    config = get_briefcase_config_args(cmd_args, constraints_path)
    assert (
        f'requirement_installer_args=["--constraints","{normalize_wheel_path(constraints_path)}"]'
        in config
    )


def test_export_constraints_command(mocker, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("UV_BINARY", "uv-bin")
    check_call = mocker.patch("tools.build_installer.subprocess.check_call")
    assert export_constraints(tmp_path) == tmp_path / "constraints.txt"
    cmd = check_call.call_args.args[0]
    assert cmd[:3] == ["uv-bin", "export", "--frozen"]
    assert cmd[-2:] == ["--output-file", str(tmp_path / "constraints.txt")]
    assert "--no-emit-workspace" in cmd
    for package in ("aqt", "anki"):
        assert package in cmd[cmd.index("--package") :]


def test_export_constraints_pins_lockfile(tmp_path: Path) -> None:
    lines = export_constraints(tmp_path).read_text(encoding="utf-8").splitlines()
    assert lines
    for line in lines:
        assert "==" in line and not line.startswith(("-e", "#"))
    names = {line.split("==")[0] for line in lines}
    assert {"flask", "protobuf", "pyqt6"} <= names
    assert not {"anki", "aqt"} & names


@pytest.mark.parametrize(
    "platform, machine, has_stub",
    [
        ("win32", "AMD64", True),
        ("win32", "ARM64", True),
        ("darwin", "arm64", True),
        ("darwin", "x86_64", True),
        ("linux", "x86_64", False),
        ("linux", "aarch64", False),
    ],
)
def test_support_hash_args(
    monkeypatch, platform: str, machine: str, has_stub: bool
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr("platform.machine", lambda: machine)
    config = get_support_hash_args()
    assert config.count("-C") == len(config) // 2
    assert any(s.startswith('support_package_hash="sha256:') for s in config)
    assert any(s.startswith('stub_binary_hash="sha256:') for s in config) == has_stub


def test_support_hash_args_unknown_platform(monkeypatch) -> None:
    monkeypatch.setattr("sys.platform", "unknown")
    monkeypatch.setattr("platform.machine", lambda: "unknown")
    with pytest.raises(RuntimeError, match="No support package hashes"):
        get_support_hash_args()


def test_support_hash_args_python_mismatch(monkeypatch) -> None:
    monkeypatch.setattr("sys.version_info", (3, 99, 0))
    with pytest.raises(RuntimeError, match="pinned for Python"):
        get_support_hash_args()


def test_portable_briefcase_config(cmd_args: argparse.Namespace) -> None:
    cmd_args.portable = True
    config = get_briefcase_config_args(cmd_args)
    assert f'formal_name="{PORTABLE_FORMAL_NAME}"' in config
    assert f'bundle="{PORTABLE_BUNDLE}"' in config
    assert "document_type={}" in config


def test_compile_fails_loudly(
    mocker, out_dir: Path, cmd_args: argparse.Namespace
) -> None:
    mocker.patch("compileall.compile_dir", return_value=False)
    with pytest.raises(RuntimeError):
        build(cmd_args)


def test_signing_args(monkeypatch) -> None:
    monkeypatch.setenv("SIGN_IDENTITY", "")
    assert get_signing_args() == ["--adhoc-sign"]
    monkeypatch.setenv("SIGN_IDENTITY", "foo")
    assert get_signing_args() == ["--identity", "foo"]


def test_artifact_version_defaults_to_app_version(monkeypatch) -> None:
    monkeypatch.delenv("ANKI_ARTIFACT_VERSION", raising=False)
    assert get_artifact_version("26.09b1+fsrs7") == "26.09b1+fsrs7"


def test_artifact_version_can_include_release_build(monkeypatch) -> None:
    monkeypatch.setenv("ANKI_ARTIFACT_VERSION", "26.09b1+fsrs7.build.85")
    assert get_artifact_version("26.09b1+fsrs7") == "26.09b1+fsrs7.build.85"


@pytest.mark.parametrize(
    "platform, machine, suffix",
    [
        ("win32", "AMD64", "-win-x64"),
        ("win32", "ARM64", "-win-arm64"),
        ("darwin", "arm64", "-mac-apple"),
        ("darwin", "x86_64", "-mac-intel"),
        ("linux", "x86_64", "-linux-x86_64.tar"),
        ("linux", "aarch64", "-linux-aarch64.tar"),
        ("unknown", "unknown", ""),
    ],
)
def test_platform_suffix(monkeypatch, platform: str, machine: str, suffix: str) -> None:
    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr("platform.machine", lambda: machine)
    assert get_platform_suffix() == suffix


def _to_cmd_list(parsed: dict[str, str]) -> list[str]:
    cmd_list = []
    for k, v in parsed.items():
        print(k, v)
        if isinstance(v, bool):
            if v is True:
                cmd_list.append(f"--{k}")
        else:
            cmd_list.append(f"--{k}")
            cmd_list.append(str(v))
    return cmd_list


def test_main(mocker, wheel_path: Path) -> None:
    version_args = ["--version", "0.0.1"]

    build_mock = mocker.patch("tools.build_installer.build")
    args = main([*version_args, "build", *_to_cmd_list(build_args(wheel_path))])
    build_mock.assert_called_once_with(args)

    package_mock = mocker.patch("tools.build_installer.package")
    args = main([*version_args, "package"])
    package_mock.assert_called_once_with(args)


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_main_portable(monkeypatch, mocker, wheel_path: Path, platform: str) -> None:
    monkeypatch.setattr("sys.platform", platform)
    build_mock = mocker.patch("tools.build_installer.build")
    args = main(
        [
            "--version",
            "0.0.1",
            "--portable",
            "build",
            *_to_cmd_list(build_args(wheel_path)),
        ]
    )
    assert args.portable
    build_mock.assert_called_once_with(args)


def test_find_fcitx_file_returns_match(tmp_path: Path) -> None:
    plugin = tmp_path / "libfcitx5platforminputcontextplugin.so"
    plugin.touch()
    assert _find_fcitx_file([tmp_path], plugin.name) == plugin


def test_find_fcitx_file_returns_none_when_missing(tmp_path: Path) -> None:
    assert _find_fcitx_file([tmp_path], "nonexistent.so") is None


def test_bundle_fcitx_raises_when_plugin_missing(
    monkeypatch, mocker, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    mocker.patch(
        "tools.build_installer.get_briefcase_sources_path", return_value=tmp_path
    )
    mocker.patch("tools.build_installer._find_fcitx_file", return_value=None)
    with pytest.raises(RuntimeError, match="fcitx5-qt6 plugin not found"):
        bundle_fcitx(tmp_path)


def test_bundle_fcitx_copies_and_patches(
    bundle_dir_with_fcitx: tuple[Path, MagicMock],
) -> None:
    bundle_dir, mock_patchelf = bundle_dir_with_fcitx
    bundle_fcitx(bundle_dir)
    assert mock_patchelf.call_count == 2


@pytest.mark.parametrize(
    "platform, called", [("linux", True), ("darwin", False), ("win32", False)]
)
def test_bundle_fcitx_skipped_if_not_linux(
    monkeypatch,
    mocker,
    bundle_dir_with_fcitx: tuple[Path, MagicMock],
    platform: str,
    called: bool,
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    mock = mocker.patch("tools.build_installer.get_briefcase_sources_path")
    bundle_dir, _ = bundle_dir_with_fcitx
    bundle_fcitx(bundle_dir)
    if called:
        mock.assert_called_once()
    else:
        mock.assert_not_called()


def test_repair_macos_anki_audio_layout_renames_lib_to_libs(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "darwin")
    audio_dir = get_briefcase_sources_path(tmp_path) / "app_packages" / "anki_audio"
    lib_dir = audio_dir / "lib"
    lib_dir.mkdir(parents=True)
    (lib_dir / "libass.9.dylib").touch()

    repair_macos_anki_audio_layout(tmp_path)

    assert (audio_dir / "libs" / "libass.9.dylib").exists()
    assert not lib_dir.exists()


@pytest.mark.parametrize(
    "platform, machine, filename",
    [
        ("darwin", "arm64", "anki-0.0.1-portable-mac-apple.zip"),
        ("win32", "AMD64", "anki-0.0.1-portable-win-x64.zip"),
        ("linux", "x86_64", "anki-0.0.1-portable-linux-x86_64.tar.zst"),
    ],
)
def test_portable_archive_path(
    monkeypatch,
    tmp_path: Path,
    platform: str,
    machine: str,
    filename: str,
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr("platform.machine", lambda: machine)
    assert get_portable_archive_path(tmp_path, "0.0.1") == (
        tmp_path / "dist" / filename
    )


def test_package_portable_archive_macos(monkeypatch, mocker, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    resources = get_briefcase_sources_path(tmp_path, portable=True)
    resources.mkdir(parents=True)
    (resources / PORTABLE_MARKER).touch()
    (resources / "portable-update-helper.py").touch()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    generated_dmg = dist_dir / "generated.dmg"
    generated_dmg.touch()

    def create_archive(command: list[str]) -> None:
        Path(command[-1]).touch()

    ditto = mocker.patch("subprocess.check_call", side_effect=create_archive)
    archive = package_portable_archive(tmp_path, "0.0.1")

    assert archive == dist_dir / "anki-0.0.1-portable-mac-apple.zip"
    assert archive.exists()
    assert not generated_dmg.exists()
    assert not (tmp_path / "portable-package").exists()
    assert ditto.call_args.args[0][:5] == [
        "ditto",
        "-c",
        "-k",
        "--sequesterRsrc",
        "--keepParent",
    ]
    assert PORTABLE_DATA_DIR in (installer_dir / "portable-readme.txt").read_text()


def test_package_portable_archive_windows(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    sources = get_briefcase_sources_path(tmp_path, portable=True)
    sources.mkdir(parents=True)
    (sources / PORTABLE_MARKER).touch()
    (sources / "portable-update-helper.py").touch()
    (sources / f"{PORTABLE_FORMAL_NAME}.exe").touch()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    generated_msi = dist_dir / "generated.msi"
    generated_msi.touch()

    archive = package_portable_archive(tmp_path, "0.0.1")

    assert archive == dist_dir / "anki-0.0.1-portable-win-x64.zip"
    assert archive.exists()
    assert not generated_msi.exists()
    assert not (tmp_path / "portable-package").exists()
    with zipfile.ZipFile(archive) as portable_zip:
        names = set(portable_zip.namelist())
    assert f"{PORTABLE_FORMAL_NAME}/{PORTABLE_MARKER}" in names
    assert f"{PORTABLE_FORMAL_NAME}/{PORTABLE_DATA_DIR}/" in names
    assert f"{PORTABLE_FORMAL_NAME}/README.txt" in names


def test_package_portable_archive_linux(monkeypatch, mocker, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    sources = get_briefcase_sources_path(tmp_path, portable=True)
    sources.mkdir(parents=True)
    (sources / PORTABLE_MARKER).touch()
    (sources / "portable-update-helper.py").touch()
    (sources / "anki").touch()

    def create_archive(command: list[str]) -> None:
        distribution_dir = tmp_path / "portable-package" / PORTABLE_FORMAL_NAME
        assert (distribution_dir / PORTABLE_MARKER).exists()
        assert (distribution_dir / PORTABLE_DATA_DIR).is_dir()
        Path(command[4]).touch()

    tar = mocker.patch("subprocess.check_call", side_effect=create_archive)
    archive = package_portable_archive(tmp_path, "0.0.1")

    assert archive == (tmp_path / "dist/anki-0.0.1-portable-linux-aarch64.tar.zst")
    assert archive.exists()
    assert not (tmp_path / "portable-package").exists()
    assert tar.call_args.args[0][0] == "tar"


def test_compiled_portable_app_runs_update_helper_before_profile_setup(
    out_dir: Path, cmd_args: argparse.Namespace, monkeypatch
) -> None:
    cmd_args.portable = True
    build(cmd_args)
    resources = get_briefcase_sources_path(out_dir / "portable", portable=True)
    if sys.platform == "darwin":
        root = resources.parents[2]
        launcher = root / "Anki Portable.app/Contents/MacOS/Anki Portable"
    else:
        root = resources
        launcher = root / ("Anki Portable.exe" if sys.platform == "win32" else "anki")
    assert (resources / "portable-update-helper.py").read_bytes() == Path(
        "qt/aqt/portable_update.py"
    ).read_bytes()
    job = out_dir / "helper-smoke"
    job.mkdir()
    marker = job / "executed.txt"
    plan = job / "plan.json"
    plan.write_text("{}")
    (job / "helper.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('bundled runtime helper')\n"
    )
    env = os.environ.copy()
    env["ANKI_PORTABLE_UPDATE_PLAN"] = str(plan)

    result = subprocess.run(
        [str(launcher)], env=env, capture_output=True, timeout=30, check=False
    )

    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert marker.read_text() == "bundled runtime helper"
    assert not (root / PORTABLE_DATA_DIR).exists()


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_package_portable_skips_native_installer(
    monkeypatch, mocker, tmp_path: Path, platform: str
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr("tools.build_installer.portable_out_dir", tmp_path)
    archive = mocker.patch("tools.build_installer.package_portable_archive")
    briefcase = mocker.patch("subprocess.check_call")
    args = argparse.Namespace(version="0.0.1", portable=True)

    package(args)

    archive.assert_called_once_with(tmp_path, "0.0.1")
    briefcase.assert_not_called()


def write_packaged_buildinfo(root: Path, portable: bool, artifact: str) -> None:
    resources = get_briefcase_sources_path(root, portable=portable)
    path = resources / "app_packages/anki/buildinfo.py"
    path.parent.mkdir(parents=True)
    path.write_text(f"artifact_version = {artifact!r}\n", encoding="utf8")
    py_compile.compile(str(path), cfile=str(path.with_suffix(".pyc")), doraise=True)
    path.unlink()


@pytest.mark.parametrize("portable", [False, True])
@pytest.mark.parametrize("explicit_version", [False, True])
def test_packaging_rejects_stale_update_version(
    monkeypatch, mocker, tmp_path, portable, explicit_version
):
    monkeypatch.setattr("tools.build_installer.out_dir", tmp_path)
    monkeypatch.setattr("tools.build_installer.portable_out_dir", tmp_path)
    tag = "26.11b1+fsrs7.build.125"
    if explicit_version:
        monkeypatch.delenv("ANKI_ARTIFACT_VERSION", raising=False)
    else:
        monkeypatch.setenv("ANKI_ARTIFACT_VERSION", tag)
    write_packaged_buildinfo(tmp_path, portable, "26.11b1+fsrs7")
    args = argparse.Namespace(
        version=tag if explicit_version else "26.11b1+fsrs7", portable=portable
    )
    mocker.patch("tools.build_installer.package_portable_archive")
    mocker.patch("subprocess.check_call")

    with pytest.raises(RuntimeError, match="artifact_version"):
        package(args)


def test_package_portable_uses_artifact_version(
    monkeypatch, mocker, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("tools.build_installer.portable_out_dir", tmp_path)
    monkeypatch.setenv("ANKI_ARTIFACT_VERSION", "26.09b1+fsrs7.build.85")
    archive = mocker.patch("tools.build_installer.package_portable_archive")
    args = argparse.Namespace(version="26.09b1+fsrs7", portable=True)
    write_packaged_buildinfo(tmp_path, True, "26.09b1+fsrs7.build.85")

    package(args)

    archive.assert_called_once_with(tmp_path, "26.09b1+fsrs7.build.85")


def test_package_installer_uses_artifact_version(
    monkeypatch, mocker, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    monkeypatch.setattr("tools.build_installer.out_dir", tmp_path)
    monkeypatch.setenv("ANKI_ARTIFACT_VERSION", "26.09b1+fsrs7.build.85")
    mocker.patch("tools.build_installer.get_briefcase_environ", return_value={})

    def create_package(*_args, **_kwargs) -> None:
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "generated.dmg").touch()

    mocker.patch("subprocess.check_call", side_effect=create_package)
    args = argparse.Namespace(version="26.09b1+fsrs7", portable=False)
    write_packaged_buildinfo(tmp_path, False, "26.09b1+fsrs7.build.85")

    package(args)

    assert (tmp_path / "dist/anki-26.09b1+fsrs7.build.85-mac-apple.dmg").exists()


def test_build_and_package(out_dir: Path, cmd_args: argparse.Namespace) -> None:
    build(cmd_args)
    assert (out_dir / "LICENSE").exists()
    assert (out_dir / "CHANGELOG").exists()
    assert next(out_dir.rglob("qtwebengine_locales/*.pak"), None) is not None
    sources_root = get_briefcase_sources_path(out_dir)
    for src_dir in (sources_root / "app", sources_root / "app_packages"):
        assert src_dir.exists()
        assert next(src_dir.rglob("*.py"), None) is None
        assert next(src_dir.rglob("*.pyc"), None) is not None

    package(cmd_args)
    package_path = next((out_dir / "dist").iterdir())
    assert package_path.stem.endswith(get_platform_suffix())


def _fake_uv(uv_dir: Path) -> Path:
    uv_dir.mkdir(parents=True, exist_ok=True)
    uv = uv_dir / ("uv.exe" if sys.platform == "win32" else "uv")
    uv.touch()
    return uv


def test_uv_binary_from_env(monkeypatch, tmp_path: Path) -> None:
    uv = tmp_path / "uv"
    monkeypatch.setenv("UV_BINARY", str(uv))
    assert get_uv_binary() == uv


@pytest.mark.parametrize("platform, name", [("win32", "uv.exe"), ("linux", "uv")])
def test_uv_binary_default(monkeypatch, platform: str, name: str) -> None:
    monkeypatch.delenv("UV_BINARY", raising=False)
    monkeypatch.setattr("sys.platform", platform)
    assert get_uv_binary() == Path("out/extracted/uv") / name


def test_briefcase_environ_prepends_uv_dir(monkeypatch, tmp_path: Path) -> None:
    uv = _fake_uv(tmp_path / "uv")
    monkeypatch.setenv("UV_BINARY", str(uv))
    monkeypatch.setenv("PATH", "existing")
    monkeypatch.setenv("SOME_VAR", "kept")
    env = get_briefcase_environ()
    assert env["PATH"] == os.pathsep.join([str(uv.resolve().parent), "existing"])
    assert env["SOME_VAR"] == "kept"


def test_briefcase_environ_default_path_is_absolute(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("UV_BINARY", raising=False)
    monkeypatch.chdir(tmp_path)
    uv = _fake_uv(tmp_path / "out" / "extracted" / "uv")
    uv_dir = Path(get_briefcase_environ()["PATH"].split(os.pathsep)[0])
    assert uv_dir.is_absolute()
    assert uv_dir == uv.resolve().parent


def test_briefcase_environ_without_path(monkeypatch, tmp_path: Path) -> None:
    uv = _fake_uv(tmp_path)
    monkeypatch.setenv("UV_BINARY", str(uv))
    monkeypatch.delenv("PATH")
    assert get_briefcase_environ()["PATH"] == str(uv.resolve().parent)


def test_briefcase_environ_raises_when_uv_missing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("UV_BINARY", str(tmp_path / "uv"))
    with pytest.raises(RuntimeError, match="uv not found"):
        get_briefcase_environ()


def test_briefcase_calls_receive_environ(
    mocker, out_dir: Path, cmd_args: argparse.Namespace
) -> None:
    env = {"PATH": "uv-dir"}
    mocker.patch("tools.build_installer.get_briefcase_environ", return_value=env)
    mocker.patch("tools.build_installer.prune_webengine_locales")
    mocker.patch("tools.build_installer.compile_sources")
    check_call = mocker.patch("tools.build_installer.subprocess.check_call")

    build(cmd_args)
    assert check_call.call_args.kwargs["env"] is env

    def create_dist(*args: Any, **kwargs: Any) -> None:
        (out_dir / "dist").mkdir()
        (out_dir / "dist" / "anki.msi").touch()

    check_call.reset_mock()
    check_call.side_effect = create_dist
    package(cmd_args)
    assert check_call.call_args.kwargs["env"] is env


def test_build_discards_previously_installed_packages(
    mocker, out_dir: Path, cmd_args: argparse.Namespace
) -> None:
    mocker.patch("tools.build_installer.get_briefcase_environ")
    mocker.patch("tools.build_installer.prune_webengine_locales")
    mocker.patch("tools.build_installer.compile_sources")
    mocker.patch("tools.build_installer.subprocess.check_call")
    leftover = get_briefcase_sources_path(out_dir) / "app_packages" / "leftover.bin"
    leftover.parent.mkdir(parents=True)
    leftover.touch()

    build(cmd_args)

    assert not leftover.exists()


def test_linux_zip_format_supports_uv() -> None:
    from briefcase_plugins.platforms.linux.zip import LinuxZipMixin

    assert "uv" in LinuxZipMixin.supported_env_managers


def test_linux_zip_package_root_dir_includes_version(tmp_path: Path) -> None:
    from briefcase_plugins.platforms.linux.zip import LinuxZipMixin

    app = MagicMock()
    app.app_name = "anki"
    app.version = "25.09"

    mixin = LinuxZipMixin()
    root_folder_name = mixin.root_folder_name(app)

    assert app.app_name in root_folder_name
    assert app.version in root_folder_name
    assert "--" not in root_folder_name
