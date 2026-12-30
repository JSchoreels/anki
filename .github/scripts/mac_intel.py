# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Identify hosted Mac Intel outages before an unsigned desktop draft."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

from release_assets import PLATFORMS

INTEL_CHECK = "check (macos-intel)"
INTEL_BUILD = PLATFORMS["macos-intel"].job
NO_RUNNER = (
    "The job was not acquired by Runner of type hosted even after multiple attempts"
)


def intel_outage(repo: str, job: dict[str, Any]) -> bool:
    if job["name"] not in (INTEL_CHECK, INTEL_BUILD):
        return False
    job_id = job["databaseId"]
    steps = job["steps"]
    if job["conclusion"] == "cancelled" and not steps:
        annotations = subprocess.check_output(
            ["gh", "api", f"repos/{repo}/check-runs/{job_id}/annotations"],
            text=True,
            timeout=60,
        )
        return any(
            a["message"].rstrip(".") == NO_RUNNER for a in json.loads(annotations)
        )

    failed = [s["name"] for s in steps if s["conclusion"] == "failure"]
    if job["conclusion"] != "failure" or failed != ["Setup build environment"]:
        return False
    # Inspect the completed job directly, even while the release run is active.
    # Capture raw logs without printing their terminal escapes or any secrets.
    log = subprocess.check_output(
        [
            "gh",
            "api",
            "--allow-escape-sequences",
            f"repos/{repo}/actions/jobs/{job_id}/logs",
        ],
        text=True,
        timeout=60,
    )
    errors = [line for line in log.splitlines() if " error: " in line]
    return bool(errors) and all(
        "could not download file from 'https://static.rust-lang.org/" in line
        and "dns error: failed to lookup address information" in line
        for line in errors
    )


def defer_intel_build(repo: str, jobs: list[dict[str, Any]]) -> bool:
    (intel,) = [job for job in jobs if job["name"] == INTEL_BUILD]
    if intel["conclusion"] == "success":
        return False
    if not intel_outage(repo, intel):
        raise ValueError("Mac Intel packaging failed without a confirmed runner outage")
    return True


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    jobs = json.loads(
        subprocess.check_output(
            [
                "gh",
                "run",
                "view",
                os.environ["GITHUB_RUN_ID"],
                "--repo",
                repo,
                "--json",
                "jobs",
            ],
            text=True,
            timeout=60,
        )
    )["jobs"]
    if not defer_intel_build(repo, jobs):
        raise SystemExit("Unexpected Mac Intel build status")
    print("::warning::Mac Intel runner unavailable. Deferring both Intel downloads.")
