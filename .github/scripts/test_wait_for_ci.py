# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import json
from subprocess import CompletedProcess

import pytest
from mac_intel import INTEL_BUILD, INTEL_CHECK, NO_RUNNER, defer_intel_build
from wait_for_ci import (
    RELEASE_CHECKS,
    resolve_commit,
    run_has_failed,
    run_has_passed,
    select_ci_run,
    wait_for_ci,
)


def test_full_commit_sha_does_not_require_resolution() -> None:
    commit = "a" * 40

    assert resolve_commit(None, commit.upper()) == commit


def test_resolves_remote_ref_to_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    commit = "b" * 40

    def run(command: list[str], **kwargs: object) -> CompletedProcess[str]:
        assert command == [
            "gh",
            "api",
            "repos/JSchoreels/anki/commits/main",
            "--jq",
            ".sha",
        ]
        assert kwargs == {"check": True, "stdout": -1, "text": True}
        return CompletedProcess(command, 0, stdout=f"{commit}\n")

    monkeypatch.setattr("wait_for_ci.subprocess.run", run)

    assert resolve_commit("JSchoreels/anki", "main") == commit


def test_encodes_remote_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    commit = "c" * 40

    def run(command: list[str], **_kwargs: object) -> CompletedProcess[str]:
        assert command[2] == "repos/JSchoreels/anki/commits/release%2F26.05"
        return CompletedProcess(command, 0, stdout=f"{commit}\n")

    monkeypatch.setattr("wait_for_ci.subprocess.run", run)

    assert resolve_commit("JSchoreels/anki", "release/26.05") == commit


def test_remote_ref_requires_repo() -> None:
    with pytest.raises(ValueError, match="--repo is required"):
        resolve_commit(None, "main")


def test_selects_push_or_dispatch_run() -> None:
    run = select_ci_run(
        [
            {"event": "pull_request", "status": "completed", "conclusion": "success"},
            {
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
            },
        ]
    )

    assert run == {
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
    }


def test_ignores_missing_ci_run() -> None:
    assert select_ci_run([{"event": "pull_request"}]) is None


@pytest.mark.parametrize("full_run_available", [False, True])
def test_draft_requires_all_platform_checks(
    monkeypatch: pytest.MonkeyPatch, full_run_available: bool
) -> None:
    runs = [
        {
            "databaseId": 2,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
        }
    ]
    if full_run_available:
        runs.append(
            {
                "databaseId": 1,
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
            }
        )

    def jobs(_repo: str | None, run_id: int) -> list[dict[str, str]]:
        return [
            {
                "name": name,
                "conclusion": (
                    "skipped"
                    if run_id == 2 and name == "check (windows-arm)"
                    else "success"
                ),
            }
            for name in sorted(RELEASE_CHECKS)
        ]

    monkeypatch.setattr("wait_for_ci.fetch_ci_runs", lambda *_: runs)
    monkeypatch.setattr("wait_for_ci.fetch_ci_jobs", jobs)

    assert wait_for_ci(None, "ci.yml", "a" * 40, 0, 0)
    assert (
        bool(wait_for_ci(None, "ci.yml", "a" * 40, 0, 0, full_matrix=True))
        is full_run_available
    )


@pytest.fixture
def failed_intel(mocker):
    run = dict(databaseId=42, event="push", status="completed", conclusion="failure")
    jobs = {name: dict(name=name, conclusion="success") for name in RELEASE_CHECKS}
    jobs[INTEL_CHECK].update(databaseId=92, steps=[], conclusion="cancelled")
    mocker.patch("wait_for_ci.fetch_ci_runs", return_value=[run])
    mocker.patch("wait_for_ci.fetch_ci_jobs", return_value=list(jobs.values()))
    mocker.patch(
        "mac_intel.subprocess.check_output",
        return_value=json.dumps([{"message": NO_RUNNER}]),
    )
    return jobs


def draft_check(allow=True):
    return wait_for_ci(
        "owner/repo",
        "ci.yml",
        "a" * 40,
        0,
        0,
        full_matrix=True,
        allow_intel_infra=allow,
    )


def test_only_unsigned_draft_can_defer_unassigned_intel(failed_intel):
    assert not draft_check(allow=False)
    assert draft_check() == "defer-intel"


@pytest.mark.parametrize("name", sorted(RELEASE_CHECKS - {INTEL_CHECK}))
@pytest.mark.parametrize("result", ["skipped", "failure", "cancelled"])
def test_intel_outage_cannot_hide_other_checks(failed_intel, name, result):
    failed_intel[name]["conclusion"] = result
    assert not draft_check()


def test_cancelled_intel_needs_runner_evidence(failed_intel, mocker):
    mocker.patch("mac_intel.subprocess.check_output", return_value="[]")
    assert not draft_check()


def test_intel_setup_dns_failure_is_distinct_from_test_failure(failed_intel, mocker):
    step = dict(name="Setup build environment", conclusion="failure")
    failed_intel[INTEL_CHECK].update(conclusion="failure", steps=[step])
    logs = mocker.patch(
        "mac_intel.subprocess.check_output", return_value="error: setup failed"
    )
    assert not draft_check()
    logs.return_value = "2026-12-30 error: could not download file from 'https://static.rust-lang.org/dist/channel.toml': dns error: failed to lookup address information"
    assert draft_check() == "defer-intel"
    logs.return_value += "\n2026-12-30 error: invalid toolchain"
    assert not draft_check()
    step["name"] = "Lint and test"
    assert not draft_check()


def test_packaging_must_confirm_outage_before_omitting_downloads(failed_intel):
    job = failed_intel[INTEL_CHECK] | {"name": INTEL_BUILD}
    assert defer_intel_build("owner/repo", [job])
    job.update(conclusion="success")
    assert not defer_intel_build("owner/repo", [job])
    job.update(
        conclusion="failure", steps=[dict(name="Build installer", conclusion="failure")]
    )
    with pytest.raises(ValueError, match="packaging failed"):
        defer_intel_build("owner/repo", [job])


def test_success_requires_completed_successful_run() -> None:
    assert run_has_passed(
        {"event": "push", "status": "completed", "conclusion": "success"}
    )
    assert not run_has_passed(
        {"event": "push", "status": "in_progress", "conclusion": ""}
    )


def test_failure_requires_completed_unsuccessful_run() -> None:
    assert run_has_failed(
        {"event": "push", "status": "completed", "conclusion": "failure"}
    )
    assert not run_has_failed(
        {"event": "push", "status": "in_progress", "conclusion": ""}
    )
    assert not run_has_failed(None)
