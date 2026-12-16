# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import argparse
import compileall
import importlib.util
import os
import platform
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Sequence

sys.path.extend(["pylib", "out/pylib"])

installer_dir = Path("qt/installer")
app_dir = installer_dir / "app"
out_dir = Path("out/installer").resolve()
portable_out_dir = Path("out/portable").resolve()

PORTABLE_FORMAL_NAME = "Anki Portable"
PORTABLE_BUNDLE = "net.ankiweb.portable"
PORTABLE_MARKER = "anki-portable"
PORTABLE_DATA_DIR = "Anki Portable Data"


def portable_update_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "portable_update", Path("qt/aqt/portable_update.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Anki disk-lang codes whose Chromium .pak filename differs from the disk lang.
_CHROMIUM_PAK_LANG_REMAP = {"tl": "fil"}

_SUPPORT_PYTHON_TAG = "3.13"

_MAC_SUPPORT_HASHES = {
    "support_package_hash": "sha256:61971e9dc3258c76033ef800412989ec92e14cf0653f2a19e006d167d5a1436c",
    "stub_binary_hash": "sha256:cfd17fdf6a7018105292c458764e2ba54f15dd2187da004eab902cea89cdbfc6",
}

# Hashes of the support packages/stub binaries pinned by support_revision and
# stub_binary_revision in pyproject.toml
_SUPPORT_HASHES: dict[tuple[str, str], dict[str, str]] = {
    ("win32", "AMD64"): {
        "support_package_hash": "sha256:0ba1ee4bfcbdc3a559d27e2e9ce76d04a7839947a23f46375872c755c0d463b8",
        "stub_binary_hash": "sha256:7a8d544123450499ce408e8bd0c7b17c664f32e3b1dcde72c4b885e33cd43bbb",
    },
    ("win32", "ARM64"): {
        "support_package_hash": "sha256:ab7392ca44f98a50cc344b6a9038ad61323ddc3850690004f2cb7690e3f24b8d",
        "stub_binary_hash": "sha256:bd57e168ccfd18add46d4e328eb7d956f26e75e5a2b6a177c3254fa89deeb643",
    },
    ("darwin", "arm64"): _MAC_SUPPORT_HASHES,
    ("darwin", "x86_64"): _MAC_SUPPORT_HASHES,
    ("linux", "x86_64"): {
        "support_package_hash": "sha256:df15fe60d3ff55bf9dcf25824b5572756bb8816ff93865a273d3301d7066a8b7",
    },
    ("linux", "aarch64"): {
        "support_package_hash": "sha256:578d9da1983463ffb0c8c98ab0da2f18177f44069328eb0af847860c1eb05c3e",
    },
}


def normalize_wheel_path(path: str | Path) -> str:
    return Path(path).absolute().as_posix()


def chromium_paks_to_keep() -> set[str]:
    from anki.lang import lang_to_disk_lang, langs

    keep = {"en-US"}
    for _name, code in langs:
        disk = lang_to_disk_lang(code)
        keep.add(_CHROMIUM_PAK_LANG_REMAP.get(disk, disk))
        if "-" in disk:
            keep.add(disk.split("-", 1)[0])
    return keep


def prune_webengine_locales(out_dir: Path) -> None:
    keep = chromium_paks_to_keep()
    for pak in out_dir.rglob("qtwebengine_locales/*.pak"):
        if pak.stem not in keep:
            pak.unlink()


def remove_visualstudio_debug_info(out_dir: Path, portable: bool = False) -> None:
    src_dir = get_briefcase_sources_path(out_dir, portable=portable)
    formal_name = PORTABLE_FORMAL_NAME if portable else "Anki"
    (src_dir / f"{formal_name}.pdb").unlink(missing_ok=True)
    (src_dir / f"{formal_name}.exe.metagen").unlink(missing_ok=True)


def get_briefcase_template_path() -> Path:
    if sys.platform == "win32":
        return installer_dir / "windows-template"
    elif sys.platform == "darwin":
        return installer_dir / "mac-template"
    else:
        return installer_dir / "linux-template"


def get_briefcase_output_format() -> list[str]:
    if sys.platform == "linux":
        return ["linux", "zip"]
    elif sys.platform == "win32":
        return ["windows", "visualstudio"]
    # Use default format for platform
    return []


def get_briefcase_sources_path(out_dir: Path, portable: bool = False) -> Path:
    """
    Get the directory where Briefcase's `app`/`app_packages` directories are written.
    Make sure to update this if output formats or templates ever change.
    """
    path: Path
    if sys.platform == "win32":
        path = (
            out_dir
            / "build"
            / "anki"
            / "windows"
            / "visualstudio"
            / ("ARM64" if platform.machine() == "ARM64" else "x64")
            / "Release"
        )
    elif sys.platform == "darwin":
        formal_name = PORTABLE_FORMAL_NAME if portable else "Anki"
        path = (
            out_dir
            / "build"
            / "anki"
            / "macos"
            / "app"
            / f"{formal_name}.app"
            / "Contents"
            / "Resources"
        )
    else:
        path = out_dir / "build" / "anki" / "linux" / "zip" / "anki"
    return path


def get_support_hash_args() -> list[str]:
    python_tag = "{}.{}".format(*sys.version_info[:2])
    if python_tag != _SUPPORT_PYTHON_TAG:
        raise RuntimeError(
            f"Support package hashes are pinned for Python {_SUPPORT_PYTHON_TAG}, "
            f"but the installer is being built with Python {python_tag}"
        )
    key = (sys.platform, platform.machine())
    try:
        hashes = _SUPPORT_HASHES[key]
    except KeyError:
        raise RuntimeError(f"No support package hashes pinned for {key}") from None
    config_args = []
    for name, value in hashes.items():
        config_args.extend(["-C", f'{name}="{value}"'])
    return config_args


def get_briefcase_config_args(
    args: argparse.Namespace, constraints_path: Path | None = None
) -> list[str]:
    version = args.version
    if aqt_wheel := getattr(args, "aqt_wheel", None):
        aqt_wheel = normalize_wheel_path(args.aqt_wheel)
    if anki_wheel := getattr(args, "anki_wheel", None):
        anki_wheel = normalize_wheel_path(args.anki_wheel)
    template_path = get_briefcase_template_path()
    config_args = [
        "-C",
        f'version="{version}"',
    ]
    if getattr(args, "portable", False):
        config_args.extend(
            [
                "-C",
                f'formal_name="{PORTABLE_FORMAL_NAME}"',
                "-C",
                f'bundle="{PORTABLE_BUNDLE}"',
                "-C",
                "document_type={}",
            ]
        )
    requires = []
    if aqt_wheel:
        requires.append(f"{aqt_wheel}[qt,audio]")
    if anki_wheel:
        requires.append(anki_wheel)
    if requires:
        config_args.extend(
            ["-C", "requires=[" + ",".join(f'"{dep}"' for dep in requires) + "]"]
        )
    if constraints_path:
        constraints = normalize_wheel_path(constraints_path)
        config_args.extend(
            [
                "-C",
                f'requirement_installer_args=["--constraints","{constraints}"]',
            ]
        )
    config_args.extend(["-C", f'template="{template_path.absolute().as_posix()}"'])
    config_args.extend(get_support_hash_args())
    if sys.platform == "win32":
        compression_level = (
            "high" if os.environ.get("RELEASE") in ("1", "2") else "none"
        )
        config_args.extend(["-C", f'compression_level="{compression_level}"'])

    return config_args


def get_uv_binary() -> Path:
    if uv_path := os.environ.get("UV_BINARY"):
        return Path(uv_path)
    name = "uv.exe" if sys.platform == "win32" else "uv"
    return Path("out/extracted/uv") / name


def export_constraints(out_dir: Path) -> Path:
    """Export the locked versions of the app's transitive dependencies."""

    constraints_path = out_dir / "constraints.txt"
    subprocess.check_call(
        [
            str(get_uv_binary()),
            "export",
            "--frozen",
            "--quiet",
            "--package",
            "aqt",
            "--package",
            "anki",
            "--extra",
            "qt",
            "--extra",
            "audio",
            "--no-dev",
            "--no-hashes",
            "--no-emit-workspace",
            "--no-header",
            "--no-annotate",
            "--output-file",
            str(constraints_path),
        ]
    )
    return constraints_path


def get_briefcase_environ() -> dict[str, str]:
    """Get environment variables to pass to Briefcase calls."""
    uv_binary = get_uv_binary().resolve()
    if not uv_binary.is_file():
        raise RuntimeError(f"uv not found at {uv_binary}")
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join(
        filter(None, [str(uv_binary.parent), env.get("PATH", "")])
    )
    return env


def compile_sources(out_dir: Path, version: str, portable: bool = False) -> bool:
    """Compile Python sources to .pyc"""

    sources_root = get_briefcase_sources_path(out_dir, portable=portable)
    for src_dir in (sources_root / "app", sources_root / "app_packages"):
        # legacy=True is needed to write .pyc to the same location as .py
        # so no __pycache__, which is not loaded with no sources
        if not compileall.compile_dir(src_dir, legacy=True, quiet=1):
            raise RuntimeError(f"Failed to compile Python sources in {src_dir}")
        for path in src_dir.rglob("*.py"):
            path.unlink()
    return True


def _find_fcitx_file(dirs: list[Path], pattern: str) -> Path | None:
    for d in dirs:
        for f in d.glob(pattern):
            if f.is_file():
                return f
    return None


def bundle_fcitx(out_dir: Path) -> None:
    if sys.platform != "linux":
        return
    sources = get_briefcase_sources_path(out_dir)
    machine = platform.machine()
    # Cover Debian/Ubuntu multiarch (apt or cmake with -DCMAKE_INSTALL_PREFIX=/usr)
    # and cmake's default /usr/local prefix.
    lib_dirs = [
        Path(f"/usr/lib/{machine}-linux-gnu"),
        Path("/usr/lib"),
        Path(f"/usr/local/lib/{machine}-linux-gnu"),
        Path("/usr/local/lib"),
    ]
    pic_dirs = [d / "qt6" / "plugins" / "platforminputcontexts" for d in lib_dirs]

    pic_plugin = _find_fcitx_file(pic_dirs, "libfcitx5platforminputcontextplugin.so")
    if pic_plugin is None:
        raise RuntimeError("fcitx5-qt6 plugin not found")

    pyqt6_qt6 = sources / "app_packages" / "PyQt6" / "Qt6"
    pic_dest = pyqt6_qt6 / "plugins" / "platforminputcontexts"
    dbus_dest = pyqt6_qt6 / "plugins" / "dbusaddons"
    dbus_dest.mkdir(exist_ok=True)

    shutil.copy2(pic_plugin, pic_dest)
    for lib_dir in lib_dirs:
        for lib in lib_dir.glob("libFcitx5Qt6DBusAddons.so*"):
            shutil.copy2(lib, dbus_dest)

    # libfcitx5core / libfcitx5utils are NOT bundled: they are resolved from the
    # system path and are only present when the user has fcitx5 installed.
    subprocess.check_call(
        [
            "patchelf",
            "--set-rpath",
            "$ORIGIN/../dbusaddons:$ORIGIN/../../lib",
            str(pic_dest / "libfcitx5platforminputcontextplugin.so"),
        ]
    )
    for lib in dbus_dest.iterdir():
        if lib.is_file():
            subprocess.check_call(
                ["patchelf", "--set-rpath", "$ORIGIN/../../lib", str(lib)]
            )


def repair_macos_anki_audio_layout(out_dir: Path, portable: bool = False) -> None:
    if sys.platform != "darwin":
        return
    audio_dir = (
        get_briefcase_sources_path(out_dir, portable=portable)
        / "app_packages"
        / "anki_audio"
    )
    lib_dir = audio_dir / "lib"
    libs_dir = audio_dir / "libs"
    # anki-audio 0.2.0 macOS wheels used lib/, but mpv is linked against libs/.
    if lib_dir.exists() and not libs_dir.exists():
        lib_dir.rename(libs_dir)


def build(args: argparse.Namespace) -> None:
    version = args.version
    output_dir = get_output_dir(args)
    shutil.copytree(app_dir, output_dir, dirs_exist_ok=True)
    constraints_path = export_constraints(output_dir)
    config_args = get_briefcase_config_args(args, constraints_path)
    shutil.copy("LICENSE", output_dir / "LICENSE")
    (output_dir / "CHANGELOG").write_text(
        "Please see https://apps.ankiweb.net/", encoding="utf-8"
    )
    # briefcase installs on top of an existing app_packages, and cleanup_paths
    # drops the RECORD files uv needs to remove what a newer wheel no longer
    # ships, so start from an empty folder.
    shutil.rmtree(
        get_briefcase_sources_path(output_dir, portable=args.portable) / "app_packages",
        ignore_errors=True,
    )
    subprocess.check_call(
        [
            sys.executable,
            "-m",
            "briefcase",
            "build",
            *get_briefcase_output_format(),
            *config_args,
            "--update",
            "--update-requirements",
            "--update-resources",
            "--update-support",
            "--log",
        ],
        cwd=output_dir,
        env=get_briefcase_environ(),
    )
    prune_webengine_locales(output_dir)
    remove_visualstudio_debug_info(output_dir, portable=args.portable)
    repair_macos_anki_audio_layout(output_dir, portable=args.portable)
    if args.portable:
        resources = get_briefcase_sources_path(output_dir, portable=True)
        (resources / PORTABLE_MARKER).touch()
        shutil.copy2(
            "qt/aqt/portable_update.py", resources / "portable-update-helper.py"
        )
    compile_sources(output_dir, version, portable=args.portable)
    if not args.skip_fcitx:
        bundle_fcitx(output_dir)  # pragma: no cover


def get_platform_suffix() -> str:
    platform_suffix = ""
    if sys.platform == "win32":
        arch = "arm64" if platform.machine() == "ARM64" else "x64"
        platform_suffix = f"-win-{arch}"
    elif sys.platform == "darwin":
        arch = "apple" if platform.machine() == "arm64" else "intel"
        platform_suffix = f"-mac-{arch}"
    elif sys.platform == "linux":
        arch = platform.machine()
        # Preserve .tar.zst suffix after file is renamed
        platform_suffix = f"-linux-{arch}.tar"
    return platform_suffix


def get_signing_args() -> list[str]:
    identity = os.environ.get("SIGN_IDENTITY")
    return ["--identity", identity] if identity else ["--adhoc-sign"]


def get_output_dir(args: argparse.Namespace) -> Path:
    return portable_out_dir if getattr(args, "portable", False) else out_dir


def get_artifact_version(app_version: str) -> str:
    return os.environ.get("ANKI_ARTIFACT_VERSION") or app_version


def get_portable_archive_path(output_dir: Path, version: str) -> Path:
    platform_suffix = get_platform_suffix()
    if sys.platform == "linux":
        extension = ".zst"
    elif sys.platform in ("darwin", "win32"):
        extension = ".zip"
    else:  # pragma: no cover
        raise RuntimeError(f"Unsupported portable platform: {sys.platform}")
    return output_dir / "dist" / f"anki-{version}-portable{platform_suffix}{extension}"


def package_portable_archive(output_dir: Path, version: str) -> Path:
    dist_dir = output_dir / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    generated_artifacts = list(dist_dir.iterdir())
    staging_dir = output_dir / "portable-package"
    distribution_dir = staging_dir / PORTABLE_FORMAL_NAME
    archive_path = get_portable_archive_path(output_dir, version)

    shutil.rmtree(staging_dir, ignore_errors=True)
    distribution_dir.mkdir(parents=True)
    sources = get_briefcase_sources_path(output_dir, portable=True)
    if not (sources / "portable-update-helper.py").is_file():
        raise RuntimeError(
            "Portable update helper missing; rebuild the portable app first."
        )
    if sys.platform == "darwin":
        app_bundle = sources.parents[1]
        shutil.copytree(
            app_bundle,
            distribution_dir / app_bundle.name,
            copy_function=shutil.copy2,
            symlinks=True,
        )
    else:
        shutil.copytree(
            sources,
            distribution_dir,
            copy_function=shutil.copy2,
            dirs_exist_ok=True,
            symlinks=True,
        )
    (distribution_dir / PORTABLE_DATA_DIR).mkdir()
    shutil.copy2(installer_dir / "portable-readme.txt", distribution_dir / "README.txt")
    shutil.copy2("LICENSE", distribution_dir / "LICENSE.txt")
    portable_update_module().write_manifest(
        distribution_dir, sys.platform, platform.machine()
    )

    for artifact in generated_artifacts:
        if artifact.is_dir():
            shutil.rmtree(artifact)
        else:
            artifact.unlink()

    try:
        if sys.platform == "darwin":
            subprocess.check_call(
                [
                    "ditto",
                    "-c",
                    "-k",
                    "--sequesterRsrc",
                    "--keepParent",
                    str(distribution_dir),
                    str(archive_path),
                ]
            )
        elif sys.platform == "win32":
            shutil.make_archive(
                str(archive_path.with_suffix("")),
                "zip",
                root_dir=staging_dir,
                base_dir=distribution_dir.name,
            )
        elif sys.platform == "linux":
            subprocess.check_call(
                [
                    "tar",
                    "-I",
                    "zstd -c --long -T0 -18",
                    "-cf",
                    str(archive_path),
                    "-C",
                    str(staging_dir),
                    distribution_dir.name,
                ]
            )
        else:  # pragma: no cover
            raise RuntimeError(f"Unsupported portable platform: {sys.platform}")
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    return archive_path


def package(args: argparse.Namespace) -> None:
    version = args.version
    artifact_version = get_artifact_version(version)
    output_dir = get_output_dir(args)
    if os.environ.get("ANKI_ARTIFACT_VERSION") or ".build." in artifact_version:
        # Windows ARM builds and packages in separate jobs. Check the actual
        # payload before discarding dist or giving an older app a new filename.
        resources = get_briefcase_sources_path(output_dir, portable=args.portable)
        metadata = runpy.run_path(str(resources / "app_packages/anki/buildinfo.pyc"))
        embedded = metadata.get("artifact_version")
        if embedded != artifact_version:
            raise RuntimeError(
                f"Embedded artifact_version {embedded!r} does not match "
                f"{artifact_version!r}. Rebuild the app before packaging."
            )
    shutil.rmtree(output_dir / "dist", ignore_errors=True)
    if args.portable and sys.platform != "darwin":
        package_portable_archive(output_dir, artifact_version)
        return

    config_args = get_briefcase_config_args(args)
    subprocess.check_call(
        [
            sys.executable,
            "-m",
            "briefcase",
            "package",
            *get_briefcase_output_format(),
            *config_args,
            "--log",
            *get_signing_args(),
        ],
        cwd=output_dir,
        env=get_briefcase_environ(),
    )
    if args.portable:
        package_portable_archive(output_dir, artifact_version)
        return

    package_path = next((output_dir / "dist").iterdir())
    package_path.rename(
        package_path.with_stem(f"anki-{artifact_version}{get_platform_suffix()}")
    )


def main(args: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="build_installer", description="Build the Briefcase installer."
    )
    parser.add_argument("--version", help="Anki version")
    parser.add_argument(
        "--portable",
        action="store_true",
        help="Build an isolated portable application archive",
    )
    subparsers = parser.add_subparsers(help="Briefcase command (build/package)")
    build_parser = subparsers.add_parser("build", help="Compile/build app")
    build_parser.add_argument("--aqt_wheel", help="Path to the aqt wheel file")
    build_parser.add_argument("--anki_wheel", help="Path to the anki wheel file")
    build_parser.add_argument(
        "--skip_fcitx", help="Skip bundling fcitx", action="store_true"
    )
    build_parser.set_defaults(func=build)
    package_parser = subparsers.add_parser("package", help="Package installer")
    package_parser.set_defaults(func=package)

    parsed = parser.parse_args(args)
    get_output_dir(parsed).mkdir(parents=True, exist_ok=True)
    parsed.func(parsed)

    return parsed


if __name__ == "__main__":  # pragma: no cover
    main()
