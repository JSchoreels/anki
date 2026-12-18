# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build unsigned Mac packages for a specific GitHub Actions release run."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from release_assets import PLATFORMS
from release_build import check_build_tag, output

REPO = "JSchoreels/anki"


def validate_run(
    run: dict[str, Any], manifest: dict[str, Any], head: str, base: str
) -> str:
    if (
        run["path"] != ".github/workflows/release.yml"
        or run["event"] != "workflow_dispatch"
        or run["id"] != manifest["run_id"]
        or run["head_sha"] != head
        or manifest["source"] != head
    ):
        raise ValueError("The release run, build manifest and checkout must match")
    tag = manifest["tag"]
    check_build_tag(tag, base, run["run_number"])
    return tag


def check_checkout(head: str) -> None:
    if output("git", "rev-parse", "HEAD") != head or output(
        "git", "status", "--porcelain"
    ):
        raise ValueError(f"Expected a clean checkout of {head}")


def verify_bundle(bundle: Path, arch: str, head: str, tag: str) -> None:
    subprocess.run(["codesign", "--verify", "--deep", "--strict", bundle], check=True)
    package = bundle / "Contents/Resources/app_packages/anki"
    (bridge,) = package.glob("_rsbridge*.so")
    subprocess.run(["lipo", bridge, "-verify_arch", arch], check=True)
    # Use the same Python as Briefcase for the compiled metadata.
    subprocess.run(
        [
            "out/pyenv/bin/python",
            "-c",
            "import runpy, sys\n"
            "info = runpy.run_path(sys.argv[1])\n"
            "if (info['artifact_version'], info['buildhash']) != tuple(sys.argv[2:]):\n"
            "    sys.exit('Packaged update version or commit mismatch')",
            package / "buildinfo.pyc",
            tag,
            head,
        ],
        check=True,
    )


def verify_packages(arch: str, tag: str) -> tuple[Path, Path]:
    target = PLATFORMS["macos" if arch == "arm64" else "macos-intel"]
    installer, portable = target.filenames(tag)
    dmg = Path("out/installer/dist") / installer
    archive = Path("out/portable/dist") / portable
    short_sha = output("git", "rev-parse", "--short=8", "HEAD")
    with tempfile.TemporaryDirectory() as work:
        mount = Path(work) / "image"
        mount.mkdir()
        subprocess.run(
            ["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, dmg],
            check=True,
        )
        try:
            verify_bundle(mount / "Anki.app", arch, short_sha, tag)
        finally:
            subprocess.run(["hdiutil", "detach", mount], check=True)
        subprocess.run(["ditto", "-x", "-k", archive, work], check=True)
        verify_bundle(
            Path(work) / "Anki Portable/Anki Portable.app", arch, short_sha, tag
        )
    subprocess.run(["shasum", "-a", "256", dmg, archive], check=True)
    return dmg, archive


def load_run(run_id: int) -> tuple[str, str, str]:
    arch = platform.machine()
    if platform.system() != "Darwin" or arch not in ("arm64", "x86_64"):
        raise ValueError("Use a Mac with the target architecture")
    run = json.loads(output("gh", "api", f"repos/{REPO}/actions/runs/{run_id}"))
    head = run["head_sha"]
    check_checkout(head)
    with tempfile.TemporaryDirectory() as work:
        subprocess.run(
            [
                "gh",
                "run",
                "download",
                str(run_id),
                "--repo",
                REPO,
                "--name",
                "macos-build",
                "--dir",
                work,
            ],
            check=True,
        )
        manifest = json.loads((Path(work) / "macos-build.json").read_text())
    tag = validate_run(run, manifest, head, Path(".version").read_text().strip())
    return arch, head, tag


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=int)
    args = parser.parse_args()
    arch, head, tag = load_run(args.run_id)
    env = os.environ.copy()
    for key in ("ANKI_ARTIFACT_VERSION", "OFFLINE_BUILD", "SIGN_IDENTITY"):
        env.pop(key, None)
    env["QT_QPA_PLATFORM"] = "offscreen"
    for recipe in ("check", "test-rwkv-regressions"):
        subprocess.run(["just", recipe], check=True, env=env)
    check_checkout(head)
    env.update(ANKI_ARTIFACT_VERSION=tag, SIGN_IDENTITY="", RELEASE="2")
    for recipe in ("macos-installer", "portable"):
        subprocess.run(["just", recipe], check=True, env=env)
    check_checkout(head)
    verify_packages(arch, tag)


if __name__ == "__main__":
    main()
