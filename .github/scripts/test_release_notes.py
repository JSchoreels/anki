# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import re

import pytest
from release_assets import PLATFORMS
from release_notes import downloads, draft_release_notes, extract_release_notes


def test_draft_notes_exclude_maintenance_and_older_releases() -> None:
    changelog = """# Release notes

## Maintenance
- Maintain the changelog.

## Unreleased

### Changed

- Browser selection is faster.
  More details on the next line.

## [26.09.3+fsrs7.build.97](https://example.com) — 2026-10-06

- A previous fix.
"""
    assert extract_release_notes(changelog, "26.09.3+fsrs7.build.98") == (
        "### Changed\n\n- Browser selection is faster.\n"
        "  More details on the next line.\n"
    )


def test_archived_release_uses_its_own_notes() -> None:
    changelog = """## Unreleased

- A later change.

## [26.09.3+fsrs7](https://example.com) — 2026-10-07

### Fixed

- The release fix.
"""
    assert extract_release_notes(changelog, "26.09.3+fsrs7") == (
        "### Fixed\n\n- The release fix.\n"
    )


@pytest.mark.parametrize(
    "changelog",
    [
        "## Maintenance\n- Keep notes current.\n",
        "## Unreleased\n\n## Old release\n- Old fix.\n",
        "## Unreleased\n\n### Fixed\n",
    ],
)
def test_missing_curated_notes_stop_release(changelog: str) -> None:
    with pytest.raises(ValueError, match="No curated release notes"):
        extract_release_notes(changelog, "26.09.3+fsrs7.build.98")


REPO = "owner/anki"
TAG = "26.11b1+fsrs7.build.125"
PREVIOUS = "26.11b1+fsrs7.build.124"
BASE = "b" * 40
HEAD = "a" * 40
LINK = f"https://github.com/{REPO}/compare/{BASE}...{HEAD}"
CHANGELOG = "## Unreleased\n\n- Review minimum for today."
DESKTOP = {name for platform in PLATFORMS.values() for name in platform.filenames(TAG)}


def test_pending_intel_has_no_dead_links():
    installer, portable = PLATFORMS["macos-intel"].filenames(TAG)
    assets = DESKTOP - {installer, portable}
    notes = downloads("root", TAG, assets, defer_intel=True)
    assert "mac-intel" not in notes
    assert "| macOS | Intel | Pending | Pending |" in notes
    assert notes.count("[Download") == 10
    with pytest.raises(ValueError, match="macos-intel"):
        downloads("root", TAG, assets)
    with pytest.raises(ValueError, match="Unexpected Mac Intel"):
        downloads("root", TAG, assets | {installer}, defer_intel=True)
    with pytest.raises(ValueError, match="macos"):
        downloads(
            "root",
            TAG,
            assets - set(PLATFORMS["macos"].filenames(TAG)),
            defer_intel=True,
        )


def test_draft_links_both_editions_for_each_processor_before_changes(mocker):
    mocker.patch("release_notes.output", side_effect=[CHANGELOG, "", ""])

    notes = draft_release_notes(REPO, TAG + ".2", HEAD)

    assert notes.index("**Source commit**") < notes.index("### Downloads")
    assert notes.index("Installer (recommended)") < notes.index("Review minimum")
    encoded = "26.11b1%2Bfsrs7.build.125.2"
    prefix = f"https://github.com/{REPO}/releases/download/{encoded}/anki-{encoded}-"
    rows = [
        line for line in notes.splitlines() if line.startswith("|") and "](" in line
    ]
    for row, (platform, cpu, installer, portable) in zip(
        rows,
        [
            ("Windows", "x64", "win-x64.msi", "win-x64.zip"),
            ("Windows", "ARM64", "win-arm64.msi", "win-arm64.zip"),
            ("macOS", "Apple Silicon", "mac-apple.dmg", "mac-apple.zip"),
            ("macOS", "Intel", "mac-intel.dmg", "mac-intel.zip"),
            ("Linux", "x86_64", "linux-x86_64.tar.zst", "linux-x86_64.tar.zst"),
            ("Linux", "ARM64", "linux-aarch64.tar.zst", "linux-aarch64.tar.zst"),
        ],
        strict=True,
    ):
        assert platform in row and cpu in row
        assert re.findall(r"\]\(([^)]+)\)", row) == [
            prefix + installer,
            prefix + "portable-" + portable,
        ]


def test_draft_links_only_linux_bundles_available_for_this_build(mocker):
    mocker.patch("release_notes.output", side_effect=[CHANGELOG, "", ""])
    assets = {
        f"anki-{TAG}-linux-x86_64.AppImage",
        f"anki-{TAG}-linux-aarch64.flatpak",
        f"anki-{PREVIOUS}-linux-x86_64.flatpak",
    }

    notes = draft_release_notes(REPO, TAG, HEAD, DESKTOP | assets)

    assert "[AppImage (x86_64)]" in notes
    assert "[Flatpak (aarch64)]" in notes
    assert "anki-26.11b1%2Bfsrs7.build.125-linux-aarch64.flatpak)" in notes
    assert "[Flatpak (x86_64)]" not in notes
    assert "[AppImage (aarch64)]" not in notes


def test_draft_pins_links_and_preserves_generated_credits(mocker):
    credits = "## New Contributors\n* @alice in https://github.com/owner/anki/pull/42"
    generated = (
        f"{credits}\n\n**Full Changelog**: "
        f"https://github.com/{REPO}/compare/{PREVIOUS}...{TAG}"
    )
    stable = f"2026-12-01T12:00:00Z\tolder\n2026-12-08T12:00:00Z\t{PREVIOUS}"
    output = mocker.patch(
        "release_notes.output", side_effect=[CHANGELOG, stable, BASE, generated]
    )
    resolve = mocker.patch("release_notes.resolve_commit", return_value=BASE)

    notes = draft_release_notes(REPO, TAG, HEAD)

    source = f"https://github.com/{REPO}/commit/{HEAD}"
    assert notes.startswith(f"**Source commit** [`{HEAD[:9]}`]({source})")
    assert "- Review minimum for today." in notes
    assert credits in notes
    assert notes.count("/compare/") == 1
    assert notes.endswith(f"]({LINK})")
    resolve.assert_called_once_with(REPO, f"refs/tags/{PREVIOUS}")
    output.assert_any_call("git", "show", f"{HEAD}:RELEASE.md")
    assert f"previous_tag_name={PREVIOUS}" in output.call_args.args
    assert f"target_commitish={HEAD}" in output.call_args.args


def test_draft_replaces_an_archived_comparison_even_without_generated_notes(mocker):
    archived = (
        CHANGELOG
        + "\n\n**Full Changelog**: https://github.com/owner/anki/compare/v1...v2"
    )
    mocker.patch("release_notes.resolve_commit", return_value=BASE)
    mocker.patch(
        "release_notes.output",
        side_effect=[archived, f"2026-12-08T12:00:00Z\t{PREVIOUS}", BASE, ""],
    )
    notes = draft_release_notes(REPO, TAG, HEAD)
    assert notes.count("/compare/") == 1
    assert notes.endswith(f"]({LINK})")


def test_first_stable_release_has_source_without_inventing_a_base(mocker):
    output = mocker.patch(
        "release_notes.output",
        side_effect=[
            CHANGELOG,
            "",
            "**Full Changelog**: https://github.com/owner/anki/compare/beta...draft",
        ],
    )
    notes = draft_release_notes(REPO, TAG, HEAD)
    assert f"/commit/{HEAD}" in notes
    assert "/compare/" not in notes
    assert not any(
        arg.startswith("previous_tag_name=") for arg in output.call_args.args
    )


def test_draft_refuses_an_unverified_comparison(mocker):
    mocker.patch("release_notes.resolve_commit", return_value=BASE)
    mocker.patch(
        "release_notes.output",
        side_effect=[CHANGELOG, f"2026-12-08T12:00:00Z\t{PREVIOUS}", "unexpected"],
    )
    with pytest.raises(ValueError, match="verify the draft comparison"):
        draft_release_notes(REPO, TAG, HEAD)


@pytest.mark.parametrize("source", ["main", HEAD[:9], TAG])
def test_draft_requires_exact_build_commit(source):
    with pytest.raises(ValueError, match="full build commit"):
        draft_release_notes(REPO, TAG, source)
