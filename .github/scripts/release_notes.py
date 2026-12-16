# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Extract curated release notes and pin draft links to the builds' commits."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from release_build import output
from wait_for_ci import FULL_COMMIT_SHA, resolve_commit


def extract_release_notes(changelog: str, version: str) -> str:
    sections = re.split(r"^## +(.+)$", changelog, flags=re.MULTILINE)
    by_title = {
        re.sub(r"^\[([^]]+)\].*", r"\1", title).split(" — ")[0].strip(): body.strip()
        for title, body in zip(sections[1::2], sections[2::2])
    }
    notes = by_title.get(version, by_title.get("Unreleased", ""))
    if not re.search(r"^[-*] +\S", notes, flags=re.MULTILINE):
        raise ValueError(f"No curated release notes for {version} in RELEASE.md")
    return notes + "\n"


def latest_stable_tag(repo: str) -> str | None:
    # A release drafted earlier may have been published more recently.
    releases = output(
        "gh",
        "api",
        "--paginate",
        f"repos/{repo}/releases?per_page=100",
        "--jq",
        ".[] | select(.draft == false and .prerelease == false) "
        "| [.published_at, .tag_name] | @tsv",
    )
    if not releases:
        return None
    _, tag = max(releases.splitlines()).split("\t")
    return tag


def draft_release_notes(repo: str, tag: str, source: str) -> str:
    if not FULL_COMMIT_SHA.fullmatch(source):
        raise ValueError("Draft notes require the full build commit SHA")
    curated = extract_release_notes(output("git", "show", f"{source}:RELEASE.md"), tag)
    root = f"https://github.com/{repo}"
    previous = latest_stable_tag(repo)
    fields = ["-f", f"tag_name={tag}", "-f", f"target_commitish={source}"]
    footer = ""
    if previous:
        base = resolve_commit(repo, f"refs/tags/{previous}")
        comparison = f"compare/{base}...{source}"
        verified = output(
            "gh",
            "api",
            f"repos/{repo}/{comparison}?per_page=1",
            "--jq",
            ".base_commit.sha",
        )
        if verified != base:
            raise ValueError("Could not verify the draft comparison on GitHub")
        fields.extend(["-f", f"previous_tag_name={previous}"])
        footer = f"**Full Changelog** [`{base[:9]}` → `{source[:9]}`]({root}/{comparison})"

    # Keep GitHub's PR list and credits, but its footer targets a tag that
    # does not yet exist. Generate the text before creating the draft.
    generated = output(
        "gh", "api", f"repos/{repo}/releases/generate-notes", *fields, "--jq", ".body"
    )
    header = f"**Source commit** [`{source[:9]}`]({root}/commit/{source})"
    body = re.sub(
        r"(?m)^\*\*Full Changelog\*\*[: ].*$", "", f"{curated}\n{generated}"
    ).strip()
    return "\n\n".join(filter(None, (header, body, footer)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--draft", nargs=2, metavar=("REPO", "SOURCE_SHA"))
    args = parser.parse_args()
    try:
        if args.draft:
            repo, source = args.draft
            notes = draft_release_notes(repo, args.version, source)
        else:
            notes = extract_release_notes(
                Path("RELEASE.md").read_text(encoding="utf-8"), args.version
            )
    except ValueError as error:
        parser.error(str(error))
    args.output.write_text(notes, encoding="utf-8")


if __name__ == "__main__":
    main()
