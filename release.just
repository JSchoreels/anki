set windows-shell := ["pwsh", "-NoLogo", "-NoProfileLoadTime", "-Command"]

version := `cat .version`
python := if os() == "windows" { "python" } else { "python3" }

# Extract local notes, or preview a draft from a full source SHA using GitHub
[arg("draft-sha", long)]
notes version output draft-sha="":
    {{ python }} .github/scripts/release_notes.py --version {{ quote(version) }} --output {{ quote(output) }} {{ if draft-sha == "" { "" } else { "--draft JSchoreels/anki " + quote(draft-sha) } }}

[private]
check-draft-ci ref:
    {{ python }} .github/scripts/wait_for_ci.py --repo JSchoreels/anki --commit "{{ ref }}" --full-matrix --allow-intel-infra

# Prepare a release: validate version, check CI, and update .version on the branch
[arg("version", long)]
[arg("ref", long)]
[arg("skip-ci-check", long)]
prepare version ref skip-ci-check="false":
    gh workflow run prepare-release.yml --repo JSchoreels/anki --ref {{ ref }} \
        -f version="{{ version }}" \
        -f skip-ci-check={{ skip-ci-check }}

# Build unsigned packages, optionally leaving Apple Silicon to local-mac
[arg("ref", long)]
[arg("local-macos", long, value="true")]
build ref local-macos="false":
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ quote(ref) }} \
        -f version="{{ version }}" \
        -f local-macos={{ local-macos }} \
        -f sign=false \
        -f draft-release=false \
        -f publish-testpypi=false \
        -f publish-pypi=false

# Rebuild an existing unpublished draft's exact source and version, without uploading to it
[arg("ref", long)]
[arg("draft-id", long)]
[arg("local-macos", long, value="true")]
rebuild-draft draft-id ref="main" local-macos="false":
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ quote(ref) }} \
        -f version="{{ version }}" \
        -f rebuild-draft-id={{ quote(draft-id) }} \
        -f local-macos={{ local-macos }}

# Build the missing Intel pair for a draft or release without changing it
[arg("ref", long)]
[arg("release-id", long)]
build-intel release-id ref="main":
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ quote(ref) }} \
        -f version="{{ version }}" \
        -f intel-release-id={{ quote(release-id) }}

# Build and verify the Mac packages for a numbered unsigned release workflow run
[arg("run-id", long)]
local-mac run-id:
    {{ python }} .github/scripts/local_mac.py {{ quote(run-id) }}

# Create an unsigned draft, optionally completing a run with verified local Mac packages
[arg("ref", long)]
[arg("local-run", long)]
draft ref="main" local-run="": (check-draft-ci ref)
    {{ if local-run == "" { "just release::_draft-remote " + quote(ref) } else { python + " .github/scripts/local_draft.py " + quote(ref) + " " + quote(local-run) } }}

[private]
_draft-remote ref:
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ quote(ref) }} \
        -f version="{{ version }}" \
        -f sign=false \
        -f draft-release=true \
        -f publish-testpypi=false \
        -f publish-pypi=false

# Build and sign artifacts
[arg("ref", long)]
sign ref:
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ ref }} \
        -f version="{{ version }}" \
        -f sign=true \
        -f draft-release=false \
        -f publish-testpypi=false \
        -f publish-pypi=false

# Full public release: sign, draft, testpypi, pypi
[arg("ref", long)]
public ref:
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ ref }} \
        -f version="{{ version }}" \
        -f sign=true \
        -f draft-release=true \
        -f publish-testpypi=true \
        -f publish-pypi=true

# Publish Python packages to TestPyPI only
[arg("ref", long)]
testpypi ref:
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ ref }} \
        -f version="{{ version }}" \
        -f sign=false \
        -f draft-release=false \
        -f publish-testpypi=true \
        -f publish-pypi=false

# Publish Python packages to TestPyPI and PyPI
[arg("ref", long)]
pypi ref:
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ ref }} \
        -f version="{{ version }}" \
        -f sign=false \
        -f draft-release=false \
        -f publish-testpypi=true \
        -f publish-pypi=true

# Manual release with explicit flags
[arg("ref", long)]
[arg("sign", long)]
[arg("draft-release", long)]
[arg("publish-testpypi", long)]
[arg("publish-pypi", long)]
[arg("skip-ci-check", long)]
custom ref sign="false" draft-release="false" publish-testpypi="false" publish-pypi="false" skip-ci-check="false":
    gh workflow run release.yml --repo JSchoreels/anki --ref {{ ref }} \
        -f version="{{ version }}" \
        -f sign={{ sign }} \
        -f draft-release={{ draft-release }} \
        -f publish-testpypi={{ publish-testpypi }} \
        -f publish-pypi={{ publish-pypi }} \
        -f skip-ci-check={{ skip-ci-check }}
