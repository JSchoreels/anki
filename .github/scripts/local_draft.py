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
from mac_intel import defer_intel_build
from release_assets import PLATFORMS, linux_bundles
from release_build import output
from release_notes import draft_release_notes
from wait_for_ci import resolve_commit, wait_for_ci


def remote_packages(
    arch: str, tag: str, jobs: dict[str, str], *, defer_intel: bool = False
) -> dict[str, str]:
    local = "macos" if arch == "arm64" else "macos-intel"
    assets = {}
    for key, platform in PLATFORMS.items():
        job = platform.job
        if key == "macos-intel" and defer_intel:
            continue
        if key == local:
            if jobs.get(job) not in ("skipped", "cancelled"):
                raise ValueError(f"{job} must have been skipped or cancelled")
            continue
        if jobs.get(job) != "success":
            raise ValueError(f"{job} has not passed")
        assets[f"installer-{key}"], assets[f"portable-{key}"] = platform.filenames(tag)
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
    if resolve_commit(REPO, ref) != head:
        raise ValueError("Release ref does not match the build commit")
    ci = wait_for_ci(
        REPO, "ci.yml", head, 0, 0, full_matrix=True, allow_intel_infra=arch == "arm64"
    )
    if not ci:
        raise ValueError("The exact release commit needs a successful full CI matrix")
    run = json.loads(
        output(
            "gh", "run", "view", str(run_id), "--repo", REPO, "--json", "jobs,status"
        )
    )
    if run["status"] != "completed":
        raise ValueError("Wait for the release run to finish")
    jobs = {job["name"]: job["conclusion"] for job in run["jobs"]}
    defer_intel = arch == "arm64" and (
        defer_intel_build(REPO, run["jobs"]) or ci == "defer-intel"
    )
    assets = remote_packages(arch, tag, jobs, defer_intel=defer_intel)
    available = output(
        "gh",
        "api",
        "--paginate",
        f"repos/{REPO}/actions/runs/{run_id}/artifacts?per_page=100",
        "--jq",
        ".artifacts[] | select(.expired == false) | .name",
    ).splitlines()
    for bundle in linux_bundles(tag):
        if bundle.artifact in available:
            assets[bundle.artifact] = bundle.filename
    local = verify_packages(arch, tag)
    names = set(assets.values()).union(path.name for path in local)
    notes = draft_release_notes(REPO, tag, head, names, defer_intel=defer_intel)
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
