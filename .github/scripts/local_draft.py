# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Complete a fully checked unsigned draft with one locally built Mac pair."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote

from local_mac import REPO, check_checkout, load_run, verify_packages
from release_build import output
from release_notes import extract_release_notes
from wait_for_ci import resolve_commit, wait_for_ci

# Actions artifact, final build job, installer and portable suffixes.
PLATFORMS = {
    "macos": ("build-and-sign-mac", "mac-apple.dmg", "mac-apple.zip"),
    "macos-intel": ("build-and-sign-mac-intel", "mac-intel.dmg", "mac-intel.zip"),
    "windows": ("build-and-sign-windows", "win-x64.msi", "win-x64.zip"),
    "windows-arm": ("sign-msi-windows-arm", "win-arm64.msi", "win-arm64.zip"),
    "linux-x86": ("build-linux-x86", "linux-x86_64.tar.zst", "linux-x86_64.tar.zst"),
    "linux-arm": (
        "build-linux-arm-installer",
        "linux-aarch64.tar.zst",
        "linux-aarch64.tar.zst",
    ),
}


def remote_packages(arch: str, tag: str, jobs: dict[str, str]) -> dict[str, str]:
    local = "macos" if arch == "arm64" else "macos-intel"
    assets = {}
    for platform, (job, installer, portable) in PLATFORMS.items():
        if platform == local:
            if jobs.get(job) not in ("skipped", "cancelled"):
                raise ValueError(f"{job} must have been skipped or cancelled")
            continue
        if jobs.get(job) != "success":
            raise ValueError(f"{job} has not passed")
        assets[f"installer-{platform}"] = f"anki-{tag}-{installer}"
        assets[f"portable-{platform}"] = f"anki-{tag}-portable-{portable}"
    return assets


def download_packages(run_id: int, assets: dict[str, str], work: Path) -> list[Path]:
    command = ["gh", "run", "download", str(run_id), "--repo", REPO, "--dir", str(work)]
    for name in assets:
        command.extend(["--name", name])
    subprocess.run(command, check=True)
    paths = [work / name / filename for name, filename in assets.items()]
    for path in paths:
        if not path.is_file() or path.is_symlink() or not path.stat().st_size:
            raise ValueError(f"Missing or invalid package {path.name}")
    return paths


def create_draft(ref: str, run_id: int) -> None:
    arch, head, tag = load_run(run_id)
    if resolve_commit(REPO, ref) != head or not wait_for_ci(
        REPO, "ci.yml", head, 0, 0, full_matrix=True
    ):
        raise ValueError("The exact release commit needs a successful full CI matrix")
    run = json.loads(
        output(
            "gh", "run", "view", str(run_id), "--repo", REPO, "--json", "jobs,status"
        )
    )
    if run["status"] != "completed":
        raise ValueError("Wait for the release run to finish")
    jobs = {job["name"]: job["conclusion"] for job in run["jobs"]}
    assets = remote_packages(arch, tag, jobs)
    local = verify_packages(arch, tag)
    notes = extract_release_notes(Path("RELEASE.md").read_text(encoding="utf8"), tag)
    with tempfile.TemporaryDirectory() as work:
        paths = download_packages(run_id, assets, Path(work))
        check_checkout(head)
        tags = output(
            "gh",
            "api",
            f"repos/{REPO}/git/matching-refs/tags/{quote(tag, safe='')}",
            "--jq",
            ".[].ref",
        )
        releases = output(
            "gh",
            "api",
            "--paginate",
            f"repos/{REPO}/releases?per_page=100",
            "--jq",
            ".[].tag_name",
        )
        if f"refs/tags/{tag}" in tags.splitlines() or tag in releases.splitlines():
            raise ValueError(f"Existing release or tag {tag}")
        command = [
            "gh",
            "release",
            "create",
            tag,
            "--repo",
            REPO,
            "--draft",
            "--target",
            head,
            "--title",
            tag,
            "--notes-file",
            "-",
            "--generate-notes",
        ]
        if (
            output("out/pyenv/bin/python", "tools/validate_version.py", tag, "0.0")
            == "true"
        ):
            command.append("--prerelease")
        subprocess.run([*command, *paths, *local], input=notes, text=True, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ref")
    parser.add_argument("run_id", type=int)
    args = parser.parse_args()
    create_draft(args.ref, args.run_id)
