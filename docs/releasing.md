<!-- DO NOT MANUALLY EDIT THIS FILE -->
<!-- This file is copied from docs-site/developers/releasing.mdx automatically -->

# Releasing

<!-- <<<<cog
from cogdocs import get_file_contents
cog.out(get_file_contents("releasing"))
>>>> -->

Releases are managed by two GitHub Actions workflows in this fork:

1. **`prepare-release.yml`** — Validates a version, checks CI and duplicate
   tags/releases, commits `.version`, and pushes the dispatching branch.

2. **`release.yml`** — Builds installers and wheels for all platforms (Linux
   x86/ARM, macOS Intel/ARM, Windows), and can optionally sign macOS/Windows
   artifacts, create a draft GitHub release, publish wheels to TestPyPI, and
   publish wheels to PyPI.

Both workflows are manually dispatched and share a `release` concurrency group,
so only one preparation/build operation runs at a time.

## Version format

Versions follow calendar versioning with PEP 440: `YY.MM` for stable releases
(e.g. `26.04`), with optional `.patch` (e.g. `26.04.1`) and pre-release
suffixes (`b1`, `rc1`, `a1`). Months must be zero-padded.

Examples: `26.05b1` (beta), `26.05rc1` (release candidate), `26.05` (stable),
`26.05.1` (patch).

Fork application versions add the local suffix `+fsrs7`, for example
`26.09b1+fsrs7`. Unsigned fork builds and drafts append
`.build.<github-actions-run-number>` to the package version, while the application
keeps the base fork version. The Actions run number is the monotonically
increasing fork build number: never reset, reuse, or manually replace it.

The release jobs pass the full tag through `ANKI_ARTIFACT_VERSION`. Python build
metadata stores it as `anki.buildinfo.artifact_version`, separately from the base
application version. Automatic and manual update checks compare this full version,
including numeric build and retry suffixes, so running a draft cannot offer an
older published build of the same application version. A matching release commit
also suppresses the prompt. Local builds without `ANKI_ARTIFACT_VERSION` use the
base application version for update comparisons.

Automatic and manual checks in both editions use GitHub's `releases/latest`
endpoint by default. **Preferences → Appearance → Updates → Include beta
releases** switches both checks to the published releases list. The prompt
uses GitHub's prerelease flag, so even a tag containing an upstream beta or
RC suffix can be a stable fork update. Drafts are excluded.

**Skip this beta** silences automatic prompts for that tag while it is a
prerelease. **Later**, Escape and closing the prompt leave it eligible for the
next automatic check. Manual checks can offer a skipped beta again. Promoting
a skipped beta to the latest full release makes it eligible for a stable
prompt with the same tag. Users who already installed that build keep it
without reinstalling.

## Local Mac fallback for unsigned builds

When GitHub cannot allocate an Apple Silicon runner, run
`just release::build --ref main --local-macos`. The workflow builds the five
other targets and records the source commit and package version in the
`macos-build` artifact. Use the **run ID** from the Actions URL, which differs
from the build number. If an unsigned workflow already prepared that artifact
and its Mac job was cancelled, continue with the same run.

1. On a Mac of the missing architecture, check out the exact run commit with a
   clean working tree. Run `just release::local-mac --run-id <id>`. This checks
   the run metadata, runs `just check` and the RWKV regression suite, then
   builds the DMG and portable ZIP. It checks both signatures, architecture,
   commit and embedded update version and prints SHA-256 digests. Nothing is
   uploaded by this command.
2. After the required checks and builds pass on that commit,
   run `just release::draft --ref main --local-run <id>` on that Mac.
   The command rechecks the local packages, downloads matching files
   and any tested Linux bundles from the same run and creates an unpublished
   draft with curated notes. Verify every listed download before publishing.
   A failed required build must be fixed
   and rebuilt. Only a skipped or cancelled Mac job can be replaced.

The fallback never replaces a CI check. Signed releases and PyPI uploads
continue to require their usual hosted jobs.

## Deferred Mac Intel packages

Keep all six platform jobs enabled. An unsigned desktop draft can proceed
without Intel only when GitHub confirms that no hosted runner acquired the
job, or Rust setup failed to resolve the download host. Both RWKV checks,
formatting, minilints and the other five platforms must pass on the same
commit. Missing evidence, manual cancellation, build errors and test failures
still block the draft. Signed and PyPI workflows have no such exception.

If the Intel CI check is deferred, the draft skips Intel packaging. If only
packaging hits an outage, the release job verifies the evidence before it
creates the draft. Actions can still report a failed run. Check for an
existing draft before retrying. Verify ten desktop downloads and two
**Pending** cells instead of twelve downloads.

To complete the pair, rerun failed CI jobs on the original commit until all
checks pass. Run `just release::build-intel --ref <branch> --release-id <id>`
using the numeric GitHub release ID. This builds only Intel on GitHub, using
the original source and version, even after publication. It rejects a moved
tag or an existing Intel asset. It never uploads to the release. Verify both
artifacts, their embedded version, architecture and commit. With approval,
attach the DMG and portable ZIP together and replace only the **Pending**
cells with their download links. Keep the existing notes and videos.

## Repairing packages in an existing unsigned draft

For a packaging-only repair, run
`just release::rebuild-draft --ref main --draft-id <numeric-release-id>`.
Append `--local-macos` to retain an already verified Apple Silicon pair.
The workflow reads the unpublished draft from GitHub and checks that its full
target SHA is an ancestor of the workflow ref and its tag matches the target's
`.version`. It builds that exact source and update version without changing
the draft, signing or publishing. Verify the embedded versions, commit and
digests before replacing any assets. A source change needs a new build number.

## Synchronizing an upstream Anki release

Use this process whenever this fork is aligned to a new official Anki release:

1. Confirm every developer's work is committed and pushed. Fetch `origin`,
   `upstream`, all collaborator remotes, and tags. Audit unmerged remote commits
   before changing the release branch.
2. Identify the official release tag and review its range from the previous
   upstream tag. Merge that exact tag, not `upstream/main`, so post-release
   commits are excluded:

    ```
    git merge --no-ff <official-tag>
    ```

3. Resolve conflicts by retaining the fork's user-facing behavior and accepting
   the upstream changes included in that tag. Do not merge stale collaborator
   branches whose commits are already present or superseded.
4. Set `.version` to `<official-tag>+fsrs7`; do not put the build number in this
   file. Verify the update endpoints in `rslib/src/backend/github.rs` still use
   `JSchoreels/anki`, and that both automatic and manual update checks use the
   fork's GitHub releases.
5. Update `RELEASE.md`. Link the official upstream release and summarize both
   the upstream alignment and the fork-specific changes retained in the build.
6. Run targeted tests and `just check-local`, then commit the merge. Run
   `just check` on that commit before pushing it and wait for the required CI
   checks. For `main`, dispatch the full matrix with
   `just ci --branch main`.
7. Dispatch `just release::draft --ref <branch>`. The recipe and release
   workflow both enforce the release checks, including the limited Mac Intel
   exception above. The unsigned draft uses the version
   `<version>.build.<run-number>`. Its Git tag may not exist until publication.
8. Verify the workflow, installers, draft target commit, and release assets.
   Link the official release and explain the fork changes. Keep the source
   commit and full changelog links when editing the draft.
9. When publishing for stable updates, mark the verified build as a full
   release and verify that `repos/JSchoreels/anki/releases/latest` returns its
   tag. For a public test build, mark it as a prerelease and verify that the
   endpoint still returns the previous full release. Users who opt into beta
   updates can receive the prerelease, as can some older beta-based builds
   without the preference. Keep private test builds in draft.

If the draft build fails, fix the release commit, push it, wait for CI again,
and dispatch a new draft. Do not publish the failed draft or reuse its build
number.

## Release branch workflow

All releases are cut from a `release/YY.MM` branch. The branch name uses only
the major version (`YY.MM`), not the full pre-release suffix — betas, release
candidates, and the stable release all come from the same branch.

### Standard release

1. Create a release branch from `main`:

    ```
    git checkout -b release/26.05 main
    git push origin release/26.05
    ```

2. CI runs automatically on push to `release/**` branches.

3. Prepare the release (updates `.version` on the branch):

    ```
    just release::prepare --version 26.05b1 --ref release/26.05
    ```

4. Pull the preparation commit, then verify on TestPyPI:

    ```
    git pull origin release/26.05
    just release::testpypi --ref release/26.05
    ```

5. Publish the full release:

    ```
    just release::public --ref release/26.05
    ```

6. For subsequent pre-releases or the stable release from the same cycle,
   repeat steps 3-5 with the new version (e.g. `26.05b2`, `26.05rc1`, `26.05`).

    The release-sync automation in steps 7-10 runs only in `ankitects/anki`;
    fork releases use their own release workflow and do not update upstream
    Flathub or website resources.

7. Merge the release branch back to `main`. When a stable release is published,
   `.github/workflows/sync-release.yml` opens a PR from `release/26.05` to
   `main`, which brings in the `.version` bump, the translation updates, and any
   cherry-picked fixes. Review the PR and merge it.

8. Delete the release branch after the merge PR is merged.

9. Submit the Flathub update. When a stable release is published,
   `.github/workflows/sync-release.yml` makes a patch that moves
   [flathub/net.ankiweb.Anki](https://github.com/flathub/net.ankiweb.Anki)
   to the new version. The workflow uploads the patch as an artifact, and
   comments on the release PR with a report and the commands to open the
   Flathub PR. Fix the problems in the report's "Needs attention" section, if
   there are any. See
   [updating-anki.md](https://github.com/flathub/net.ankiweb.Anki/blob/master/updating-anki.md)
   for the manual steps.

10. Approve the website update. When a stable release is published, the
    `update-website` job in `.github/workflows/sync-release.yml` sets the
    download version in
    [ankitects/anki-landing-page](https://github.com/ankitects/anki-landing-page)
    to the new version, then pushes the change. This job uses the `release`
    environment, so a reviewer must approve it before it runs.

### Security and hotfix releases

For security fixes, an admin should first create a
[security advisory](https://github.com/ankitects/anki/security/advisories)
with a temporary private fork. Work on the fix in the private fork via the
normal PR workflow. Do not open a public PR or publish the advisory until
the fix is ready for release.

Once the fix is ready:

1. Create a release branch from the latest release tag:

    ```
    git checkout -b release/26.05 26.05
    ```

2. Cherry-pick the fix onto the release branch.

3. Push the branch and wait for CI:

    ```
    git push origin release/26.05
    ```

4. Prepare and publish:

    ```
    just release::prepare --version 26.05.1
    just release::public --ref release/26.05
    ```

5. Merge the release branch back to `main`.

6. For security patches, publish the advisory and credit the reporter if
   applicable.

## Release process overview

```{mermaid}
flowchart LR
    A["<b>prepare-release.yml</b><br/>validate version<br/>check CI<br/>check duplicate tag<br/>update .version<br/>push to branch"] --> B["<b>CI (ci.yml)</b><br/>runs automatically<br/>on release/** branches"]
    B --> C["<b>release.yml</b><br/>build all platforms<br/>optionally sign macOS/Windows<br/>optionally create draft GitHub release<br/>optionally publish to TestPyPI/PyPI"]

    style A fill:#2d333b,stroke:#539bf5,color:#adbac7
    style B fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style C fill:#2d333b,stroke:#7ee787,color:#adbac7
```

## Release workflow jobs

```{mermaid}
flowchart TD
    prepare[prepare<br/><i>validate version,<br/>check CI, check duplicates</i>]

    prepare --> mac["build-and-sign-mac<br/>ARM"]
    prepare --> macint["build-and-sign-mac-intel<br/>Intel"]
    prepare --> win["build-and-sign-windows"]
    prepare --> lin[build-linux-x86<br/><i>installer + wheels</i>]
    prepare --> linarmw[build-linux-arm-wheels]
    prepare --> linarmi[build-linux-arm-installer]

    mac --> release
    macint --> release
    win --> release
    lin --> release
    linarmw --> release
    linarmi --> release

    release["release<br/>draft GitHub release<br/><i>if draft-release</i>"]

    mac --> testpypi
    macint --> testpypi
    win --> testpypi
    lin --> testpypi
    linarmw --> testpypi
    linarmi --> testpypi

    testpypi["publish-testpypi<br/>TestPyPI<br/><i>if publish-testpypi or publish-pypi</i>"]

    release --> pypi
    testpypi --> pypi

    pypi["publish-pypi<br/>PyPI<br/><i>if publish-pypi</i>"]

    style prepare fill:#2d333b,stroke:#539bf5,color:#adbac7
    style mac fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style macint fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style win fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style lin fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style linarmw fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style linarmi fill:#2d333b,stroke:#e5c07b,color:#adbac7
    style release fill:#2d333b,stroke:#7ee787,color:#adbac7
    style testpypi fill:#2d333b,stroke:#7ee787,color:#adbac7
    style pypi fill:#2d333b,stroke:#7ee787,color:#adbac7
```

## Inputs

**prepare-release:** takes a `version`, the workflow ref, and an optional
`skip-ci-check` flag.

**release:** takes a `version` (must match `.version` for public release
operations) and the following options:

- `sign` signs macOS and Windows artifacts.
- `draft-release` creates the draft GitHub release.
- `publish-testpypi` publishes wheels to TestPyPI.
- `publish-pypi` publishes wheels to PyPI.
- `skip-ci-check` skips the CI status check for release runs that create no draft.
- `local-macos` skips the Apple Silicon job for an unsigned build-only run.
- `rebuild-draft-id` selects an existing unpublished draft for an unsigned rebuild.
- `intel-release-id` selects an unsigned release for an Intel-only build.

All booleans default to `false`. Non-release runs use the `.version`
already in the repo, so builds work without a prepare step.

For a normal public release, enable the first four booleans: `sign=true`,
`draft-release=true`, `publish-testpypi=true`, and `publish-pypi=true`.

## Environment gates

The release workflow uses GitHub
[environments](https://docs.github.com/en/actions/deployment/targeting-different-environments/using-environments-for-deployment)
as manual approval gates. Jobs that access signing credentials or publish
artifacts require a reviewer to approve the deployment before they run:

- **`release`** — Required when `sign`, `draft-release`, `publish-testpypi`, or
  `publish-pypi` is enabled. Protects code-signing secrets, the release token,
  and PyPI/TestPyPI trusted publishing/OIDC. The `update-website` job in
  `sync-release.yml` also uses it, to protect the landing page deploy key.

When `sign` is disabled, the macOS and Windows build jobs run without the
`release` environment so they do not require approval and cannot access signing
secrets.

## Workflow input behavior

The `release.yml` workflow uses the following inputs to control what gets
signed and published:

| Input              | Effect                                                                                                                                                                                                                                            |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sign`             | Signs macOS and Windows artifacts. Requires the `release` environment. When false, those jobs upload unsigned artifacts and do not access signing secrets.                                                                                        |
| `draft-release`    | Creates a draft with the release checks above, a unique tag and release, and `version` matching `.version`. Unsigned fork drafts receive an automatic build suffix.                                                                               |
| `intel-release-id` | Builds the missing Intel packages for an unsigned draft or published release. Requires full CI on its original commit.                                                                                                                            |
| `local-macos`      | Leaves Apple Silicon packaging to a local Mac. Only available on unsigned build-only runs.                                                                                                                                                        |
| `rebuild-draft-id` | Rebuilds an unpublished draft from its pinned source and tag. Only available on unsigned build-only runs.                                                                                                                                         |
| `publish-testpypi` | Publishes wheels to TestPyPI. Requires the `release` environment.                                                                                                                                                                                 |
| `publish-pypi`     | Publishes wheels to PyPI. Requires the `release` environment, passing CI (unless skipped), and `version` matching `.version`. It also runs and waits for the TestPyPI publish job first. It does not require signing unless `draft-release=true`. |
| `skip-ci-check`    | Skips the CI status check for release runs that create no draft.                                                                                                                                                                                  |
| `version`          | For `draft-release` or `publish-pypi`: must match `.version`. For build-only, signed-only, or TestPyPI-only runs: ignored (`.version` from the branch is used automatically).                                                                     |

## Running releases with just

The `release` module in `release.just` wraps both workflow dispatches. Release
recipes take an explicit `--ref` pointing at the commit or branch to build.

Before drafting, run `just check` on the release commit and verify the required
checks on that commit. Use `just ci --branch <branch>` when
the push-triggered CI run omits some platforms.

Run `just --list --list-submodules` to see all available recipes and their
arguments.

## Draft downloads and commit links

Hosted drafts and the local Mac fallback use the same release notes generator.
It reads `RELEASE.md` from the exact build commit and puts a link to that
commit above the notes. The **Downloads** table follows the source link and
lists the installer and portable package for each platform and processor.
The links use the full release tag and filenames from
`.github/scripts/release_assets.py`. Check the filenames against the draft's
assets before publishing. The public download links may only work
after publication.

The fork's release workflow also packages experimental AppImage and Flatpak
downloads for both Linux architectures. Only bundles that pass the native
launch, deck rendering and player checks appear in the draft. A failed bundle
does not block the desktop downloads. The standalone **Experimental
Linux bundles** workflow tests the latest published release and only produces
Actions artifacts. It never uploads files to a release. Both formats update
manually through GitHub Releases.

The generator keeps GitHub's generated pull requests and credits.
The **Full Changelog** link compares the latest published stable release's
commit with the build commit using their full SHAs. This works before the
draft tag exists and stays valid when the branch moves.

The generator verifies the comparison with GitHub before creating the draft.
If the stable tag cannot be resolved or the comparison fails, fix the
reference or access error and retry. A repository with no stable release yet
gets the source link and downloads without a comparison.

To preview the notes without creating a release, run
`just release::notes <version> <output> --draft-sha <full-commit-sha>` with
the commit available locally and GitHub CLI authenticated. Omit
`--draft-sha` to extract just the curated changelog from the working tree
offline. After editing a draft, verify the source and comparison links again
and confirm that the target and assets match.

## Testing the release workflow from a feature branch

`release.yml` can be dispatched from any branch for testing. The release guards
only apply when `draft-release` or `publish-pypi` is enabled. To run a test
build:

1. Dispatch `release.yml` from your branch with all boolean inputs left false:
    ```
    just release::build --ref <your-branch>
    ```
2. The workflow reads the base version from the branch and numbers unsigned
   fork packages using the run number. No prepare step is needed.
3. The workflow avoids existing build numbers without requiring a release CI run.
4. Artifacts are uploaded to the workflow run but nothing is published or tagged.

### Testing with code signing

To test the signing flow from a feature branch:

1. In the repo's Settings → Environments → `release`, temporarily add your
   branch to the allowed deployment branches.
2. Dispatch the workflow:
    ```
    just release::sign --ref <your-branch>
    ```
3. Approve the environment deployment when prompted.
4. After testing, remove your branch from the environment's allowed branches.

> **Note:** `workflow_dispatch` workflows only appear in the GitHub Actions UI
> if the workflow file exists on the default branch. If `release.yml` is new or
> modified on your branch, use `gh workflow run` to trigger it — the UI
> dropdown won't show it until it's merged to main.

## Important notes

- Except for repairs of an existing draft, the workflow builds the exact
  commit at `github.sha`. Only the prepare script commits changes to
  `.version`. If you dispatch release
  before the prepare commit has been pushed, the build will use whatever
  `.version` was HEAD at dispatch time.
- `just release::draft` intentionally creates unsigned fork builds. It assigns
  the GitHub Actions run number as the build number and keeps that build number
  in the release tag rather than the application version.
- When `publish-pypi=true`, wheels are published to TestPyPI first, then to
  PyPI after the TestPyPI job succeeds. If `draft-release=true` is also set,
  PyPI publishing waits for the draft GitHub release to succeed too.
- Pre-release versions (e.g. `26.05b1`) are automatically marked as
  pre-releases on the GitHub draft release.

## Announcements

- Once a GitHub release draft is created, modify the generated changelog if necessary then click **Publish release**.
- Create a forum topic on the [Beta Testing](https://forums.ankiweb.net/c/anki/beta-testing/13) category. For stable releases, lock the topic and ask users to report issues on a new topic.

## Audio package

Audio playback and recording is handled by the `anki-audio` package under **`qt/audio`**, which bundles mpv and lame for Windows and macOS. To update:

1. Update the archive links in **`build/configure/src/audio.rs`** if you're updating the Windows pre-built binaries to new versions, then run `./tools/ninja audio_wheel` to test.
2. On macOS, mpv, lame and all their libraries are built from source. Update the pinned versions and checksums in **`qt/audio/macos/versions.env`**, then test locally by running **`qt/audio/build.sh`** and **`qt/audio/macos/test-in-vm.sh`**.
3. Bump the version at **`qt/audio/.version`**.
4. Submit a PR with the changes.
5. Once the PR is merged to main, run the **`.github/workflows/publish-audio-package.yml`** workflow to publish the package to PyPI:
    ```
    gh workflow run publish-audio-package.yml -f sign-macos=true -f publish-testpypi=true -f publish-pypi=true
    ```
6. Once the package is published, update the pinned `anki-audio` version in **`qt/pyproject.toml`** to the new version.

<!-- <<<<end>>>> -->
