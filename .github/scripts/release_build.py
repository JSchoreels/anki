# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Resolve the source and update version once, before any platform builds."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any


def output(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def check_build_tag(tag: str, base: str, number: int | None = None) -> None:
    build = str(number) if number is not None else r"[1-9][0-9]*"
    if (
        "+" not in base
        or ".build." in base
        or not re.fullmatch(
            rf"{re.escape(base)}\.build\.{build}(?:\.[1-9][0-9]*)?", tag
        )
    ):
        raise ValueError(f"Unexpected build tag {tag!r} for {base!r}")


def draft_source(
    draft: dict[str, Any], head: str, *, intel_only: bool = False
) -> tuple[str, str, str]:
    sha = draft["target_commitish"]
    tag = draft["tag_name"]
    published = draft["draft"] is False and draft["published_at"] is not None
    if not (intel_only and published) and (
        draft["draft"] is not True or draft["published_at"] is not None
    ):
        raise ValueError("Only an unpublished draft can be rebuilt")
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("The draft must target a full commit SHA")
    subprocess.run(["git", "merge-base", "--is-ancestor", sha, head], check=True)
    base = output("git", "show", f"{sha}:.version")
    check_build_tag(tag, base)
    if published:
        if output("git", "rev-parse", f"refs/tags/{tag}^{{commit}}") != sha:
            raise ValueError("Release tag does not match the pinned commit")
    elif output("git", "tag", "--list", tag):
        raise ValueError(f"Tag {tag} already exists")
    if intel_only and any(
        asset["name"].endswith(("-mac-intel.zip", "-mac-intel.dmg"))
        for asset in draft["assets"]
    ):
        raise ValueError("Release already has Mac Intel assets")
    return sha, base, tag


def build_tag(base: str, number: int, attempt: int, taken: set[str]) -> str:
    prefix = f"{base}.build.{number}"
    check_build_tag(prefix, base, number)
    tag = prefix
    # A rerun can share its run number with an existing (even untagged) draft.
    while tag in taken:
        tag = f"{prefix}.{attempt}"
        attempt += 1
    return tag


def main() -> None:
    env = os.environ
    source = env["GITHUB_SHA"]
    base = Path(".version").read_text(encoding="utf8").strip()
    draft = env["DRAFT_RELEASE"] == "true"
    public = draft or env["PUBLISH_PYPI"] == "true"
    unsigned = not any(
        env[key] == "true" for key in ("SIGN", "PUBLISH_PYPI", "PUBLISH_TESTPYPI")
    )
    intel = env.get("INTEL_RELEASE_ID", "")
    rebuild = intel or env["REBUILD_DRAFT_ID"]
    local_mac = env["LOCAL_MACOS"] == "true"
    if intel and (env["REBUILD_DRAFT_ID"] or local_mac):
        raise ValueError(
            "Mac Intel completion cannot be combined with another build mode"
        )
    if (rebuild or local_mac) and (not unsigned or draft or env["SKIP_CI"] == "true"):
        raise ValueError(
            "Draft repair and local macOS require an unsigned build-only run"
        )
    if public and env["INPUT_VERSION"] != base:
        raise ValueError("Release version must match .version")

    tag = base
    if rebuild:
        if not re.fullmatch("[1-9][0-9]*", rebuild):
            raise ValueError("Expected a numeric draft ID")
        repo = env["GITHUB_REPOSITORY"]
        data = json.loads(output("gh", "api", f"repos/{repo}/releases/{rebuild}"))
        source, base, tag = draft_source(data, source, intel_only=bool(intel))
    elif (
        env["SIGN"] != "true"
        and env["PUBLISH_PYPI"] != "true"
        and (draft or local_mac or (unsigned and "+" in base))
    ):
        existing = output(
            "gh",
            "api",
            "--paginate",
            f"repos/{env['GITHUB_REPOSITORY']}/releases?per_page=100",
            "--jq",
            ".[].tag_name",
        )
        taken = set(existing.splitlines()).union(
            output("git", "tag", "--list").splitlines()
        )
        tag = build_tag(
            base, int(env["GITHUB_RUN_NUMBER"]), int(env["GITHUB_RUN_ATTEMPT"]), taken
        )
        if unsigned:
            Path("macos-build.json").write_text(
                json.dumps(
                    dict(source=source, tag=tag, run_id=int(env["GITHUB_RUN_ID"]))
                ),
                encoding="utf8",
            )

    prerelease = output("python3", "tools/validate_version.py", tag, "0.0")
    with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf8") as out:
        print(f"is_prerelease={prerelease}", file=out)
        print(f"source_sha={source}", file=out)
        print(f"app_version={base.partition('.build.')[0]}", file=out)
        print(f"pep440_version={tag}", file=out)
        print(f"public_release={str(public).lower()}", file=out)
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf8") as summary:
        print(
            f"### Release build\n\nSource **{source}**\n\nApp **{base}**\n\nPackages **{tag}**",
            file=summary,
        )


if __name__ == "__main__":
    main()
