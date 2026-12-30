# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import json
from pathlib import Path

import local_draft
import pytest
import release_build
import yaml
from local_mac import validate_run

BASE = "26.11b1+fsrs7"
TAG = f"{BASE}.build.125"
HEAD = "a" * 40
SOURCE = "b" * 40
RUN = dict(
    path=".github/workflows/release.yml",
    event="workflow_dispatch",
    id=987,
    head_sha=HEAD,
    run_number=125,
)
DRAFT = dict(draft=True, published_at=None, target_commitish=SOURCE, tag_name=TAG)
RELEASE_FLAGS = ["DRAFT_RELEASE", "SIGN", "PUBLISH_PYPI", "PUBLISH_TESTPYPI", "SKIP_CI"]


@pytest.fixture
def prepare(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path(".version").write_text(BASE)
    for key in [*RELEASE_FLAGS, "LOCAL_MACOS"]:
        monkeypatch.setenv(key, "false")
    for key, value in {
        "GITHUB_SHA": HEAD,
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_RUN_NUMBER": "125",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "987",
        "INPUT_VERSION": BASE,
        "REBUILD_DRAFT_ID": "",
        "GITHUB_OUTPUT": "outputs",
        "GITHUB_STEP_SUMMARY": "summary",
    }.items():
        monkeypatch.setenv(key, value)

    def invoke(**flags):
        for flag, value in flags.items():
            monkeypatch.setenv(flag, value)
        release_build.main()
        return dict(
            line.split("=", 1) for line in Path("outputs").read_text().splitlines()
        )

    return invoke


@pytest.mark.parametrize(
    "flags, tag, public",
    [
        ({}, TAG, "false"),
        ({"LOCAL_MACOS": "true"}, TAG, "false"),
        ({"DRAFT_RELEASE": "true"}, TAG, "true"),
        ({"SIGN": "true", "DRAFT_RELEASE": "true"}, BASE, "true"),
        ({"PUBLISH_TESTPYPI": "true"}, BASE, "false"),
        ({"PUBLISH_PYPI": "true"}, BASE, "true"),
    ],
)
def test_build_and_draft_share_update_version(prepare, monkeypatch, flags, tag, public):
    monkeypatch.setattr(release_build, "output", lambda *args: "")
    outputs = prepare(**flags)
    assert outputs["source_sha"] == HEAD
    assert outputs["app_version"] == BASE
    assert outputs["pep440_version"] == tag
    assert outputs["public_release"] == public
    manifest = Path("macos-build.json")
    if tag == TAG:
        assert validate_run(RUN, json.loads(manifest.read_text()), HEAD, BASE) == TAG
    else:
        assert not manifest.exists()


def test_rerun_skips_taken_builds():
    assert release_build.build_tag(BASE, 125, 2, {TAG, f"{TAG}.2"}) == f"{TAG}.3"


@pytest.mark.parametrize(
    "mode", ["LOCAL_MACOS", "REBUILD_DRAFT_ID", "INTEL_RELEASE_ID"]
)
@pytest.mark.parametrize("flag", RELEASE_FLAGS)
def test_build_only_options_reject_release_flags(prepare, mode, flag):
    with pytest.raises(ValueError, match="build-only"):
        prepare(**{mode: "true" if mode == "LOCAL_MACOS" else "8", flag: "true"})


def test_rebuild_uses_original_commit_and_number(prepare, monkeypatch, mocker):
    commands = {
        ("gh", "api", "repos/owner/repo/releases/8"): json.dumps(DRAFT),
        ("git", "show", f"{SOURCE}:.version"): BASE,
        ("git", "tag", "--list", TAG): "",
        ("python3", "tools/validate_version.py", TAG, "0.0"): "true",
    }
    monkeypatch.setattr(release_build, "output", lambda *args: commands[args])
    git = mocker.patch("release_build.subprocess.run")
    result = prepare(REBUILD_DRAFT_ID="8", LOCAL_MACOS="true", GITHUB_RUN_NUMBER="126")
    git.assert_called_once_with(
        ["git", "merge-base", "--is-ancestor", SOURCE, HEAD], check=True
    )
    assert result["source_sha"] == SOURCE
    assert result["pep440_version"] == TAG
    assert result["public_release"] == "false"


@pytest.mark.parametrize("published", [False, True])
def test_missing_intel_build_keeps_original_commit_and_tag(
    prepare, monkeypatch, mocker, published
):
    release = DRAFT | dict(assets=[])
    if published:
        release.update(draft=False, published_at="2026-12-11")
    commands = {
        ("gh", "api", "repos/owner/repo/releases/8"): json.dumps(release),
        ("git", "show", f"{SOURCE}:.version"): BASE,
        ("git", "tag", "--list", TAG): "",
        ("git", "rev-parse", f"refs/tags/{TAG}^{{commit}}"): SOURCE,
        ("python3", "tools/validate_version.py", TAG, "0.0"): "true",
    }
    monkeypatch.setattr(release_build, "output", lambda *args: commands[args])
    mocker.patch("release_build.subprocess.run")
    result = prepare(INTEL_RELEASE_ID="8", GITHUB_RUN_NUMBER="126")
    assert result["source_sha"] == SOURCE
    assert result["pep440_version"] == TAG
    assert result["public_release"] == "false"
    assert not Path("macos-build.json").exists()


def test_intel_completion_rejects_moved_tag_and_existing_assets(mocker):
    release = DRAFT | dict(
        draft=False,
        published_at="2026-12-11",
        assets=[dict(name=f"anki-{TAG}-mac-intel.dmg")],
    )
    mocker.patch("release_build.subprocess.run")
    mocker.patch("release_build.output", side_effect=[BASE, HEAD, BASE, SOURCE])
    with pytest.raises(ValueError, match="pinned commit"):
        release_build.draft_source(release, HEAD, intel_only=True)
    with pytest.raises(ValueError, match="already has"):
        release_build.draft_source(release, HEAD, intel_only=True)


def test_deferred_intel_build_requires_strict_ci_on_the_original_source():
    path = Path(__file__).parents[1] / "workflows/release.yml"
    jobs = yaml.safe_load(path.read_text(encoding="utf8"))["jobs"]
    check = next(step for step in jobs["prepare"]["steps"] if step.get("id") == "ci")
    assert check["env"]["COMMIT_SHA"] == "${{ steps.validate.outputs.source_sha }}"
    assert '&& [ -z "$INTEL_RELEASE_ID" ]' in check["run"]
    for name, job in jobs.items():
        if job.get("needs") == "prepare" and name != "build-and-sign-mac-intel":
            assert "inputs['intel-release-id'] == ''" in job["if"]
    assert (
        "needs.build-and-sign-mac-intel.result == 'success'"
        in jobs["publish-testpypi"]["if"]
    )


@pytest.mark.parametrize(
    "changes",
    [dict(draft=False), dict(published_at="today"), dict(target_commitish="main")],
)
def test_rebuild_rejects_published_or_moving_targets(changes):
    with pytest.raises(ValueError):
        release_build.draft_source(DRAFT | changes, HEAD)


@pytest.mark.parametrize(
    "changes",
    [
        dict(source=SOURCE),
        dict(run_id=123),
        dict(tag=BASE),
        dict(tag=TAG + "0"),
        dict(tag="26.12+fsrs7.build.125"),
    ],
)
def test_local_mac_rejects_wrong_build(changes):
    manifest = dict(source=HEAD, tag=TAG, run_id=987)
    with pytest.raises(ValueError):
        validate_run(RUN, manifest | changes, HEAD, BASE)


def test_every_compilation_job_uses_resolved_source_and_update_version():
    path = Path(__file__).parents[1] / "workflows/release.yml"
    jobs = yaml.safe_load(path.read_text(encoding="utf8"))["jobs"]
    for name, job in jobs.items():
        if name.startswith(("build-", "package-")):
            assert (
                job["env"]["ANKI_ARTIFACT_VERSION"]
                == "${{ needs.prepare.outputs.pep440_version }}"
            ), name
            assert (
                job["steps"][0]["with"]["ref"]
                == "${{ needs.prepare.outputs.source_sha }}"
            ), name


def test_hosted_draft_uses_pinned_notes_without_an_extra_tag_comparison():
    path = Path(__file__).parents[1] / "workflows/release.yml"
    job = yaml.safe_load(path.read_text(encoding="utf8"))["jobs"]["release"]
    step = next(s for s in job["steps"] if "gh release create" in s.get("run", ""))
    assert step["env"]["RELEASE_SHA"] == "${{ needs.prepare.outputs.source_sha }}"
    assert '--draft "$GITHUB_REPOSITORY" "$RELEASE_SHA"' in step["run"]
    assert '--target "$RELEASE_SHA"' in step["run"]
    assert "--generate-notes" not in step["run"]


def completed_jobs():
    jobs = {platform.job: "success" for platform in local_draft.PLATFORMS.values()}
    jobs["build-and-sign-mac"] = "skipped"
    return jobs


@pytest.mark.parametrize(
    "job", ["build-and-sign-mac", "sign-msi-windows-arm", "build-linux-x86"]
)
def test_failed_build_cannot_be_substituted(job):
    jobs = completed_jobs() | {job: "failure"}
    with pytest.raises(ValueError):
        local_draft.remote_packages("arm64", TAG, jobs)


def test_local_draft_needs_full_matrix_on_exact_commit(mocker):
    mocker.patch("local_draft.load_run", return_value=("arm64", HEAD, TAG))
    mocker.patch("local_draft.resolve_commit", return_value=HEAD)
    ci = mocker.patch("local_draft.wait_for_ci", return_value=False)
    gh = mocker.patch("local_draft.output")
    with pytest.raises(ValueError, match="full CI matrix"):
        local_draft.create_draft("main", 987)
    ci.assert_called_once_with(
        local_draft.REPO, "ci.yml", HEAD, 0, 0, full_matrix=True, allow_intel_infra=True
    )
    gh.assert_not_called()


@pytest.mark.parametrize("optional", ["", "experimental-linux-arm-flatpak"])
@pytest.mark.parametrize("deferred", [False, True])
def test_local_draft_attaches_both_editions_for_each_platform(
    mocker, optional, deferred
):
    mocker.patch("local_draft.load_run", return_value=("arm64", HEAD, TAG))
    mocker.patch("local_draft.resolve_commit", return_value=HEAD)
    mocker.patch(
        "local_draft.wait_for_ci", return_value="defer-intel" if deferred else "passed"
    )
    mocker.patch("local_draft.check_checkout")
    jobs = [
        dict(name=name, conclusion=status) for name, status in completed_jobs().items()
    ]
    mocker.patch(
        "local_draft.output",
        side_effect=[
            json.dumps(dict(status="completed", jobs=jobs)),
            optional,
            "",
            "",
            "true",
        ],
    )
    mocker.patch(
        "local_draft.verify_packages",
        return_value=[
            Path(f"anki-{TAG}-mac-apple.dmg"),
            Path(f"anki-{TAG}-portable-mac-apple.zip"),
        ],
    )
    notes = mocker.patch("local_draft.draft_release_notes", return_value="Pinned notes")

    def fake_download(run_id, assets, work):
        assert run_id == 987
        return [work / name for name in assets.values()]

    mocker.patch("local_draft.download_packages", side_effect=fake_download)
    create = mocker.patch("local_draft.subprocess.run")
    local_draft.create_draft("main", 987)
    create.assert_called_once()
    command = create.call_args.args[0]
    assert command[:4] == ["gh", "release", "create", TAG]
    assert "--draft" in command and "--prerelease" in command
    assert command[command.index("--target") + 1] == HEAD
    assert "--generate-notes" not in command
    assert create.call_args.kwargs["input"] == "Pinned notes"
    names = {path.name for path in command if isinstance(path, Path)}
    assert len(names) == 12 - 2 * deferred + bool(optional)
    assert any("mac-intel" in name for name in names) != deferred
    assert (f"anki-{TAG}-linux-aarch64.flatpak" in names) == bool(optional)
    notes.assert_called_once_with(
        local_draft.REPO,
        TAG,
        HEAD,
        names,
        defer_intel=deferred,
    )
    assert all(name.startswith(f"anki-{TAG}-") for name in names)
    assert sum("-portable-" in name for name in names) == 6 - deferred
    assert f"anki-{TAG}-win-arm64.msi" in names
