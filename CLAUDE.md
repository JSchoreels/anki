# Claude Code Configuration

> **Note:** Every command you need — building, running, testing, linting,
> formatting — is defined as a recipe in the project `justfile`. Run
> `just --list` to see them. Do not invoke `./ninja`, `./run`, or scripts
> under `./tools` directly — use the `just` recipes instead.

## Project Overview

Anki is a spaced repetition flashcard program with a multi-layered architecture. Main components:

- Web frontend: Svelte/TypeScript in ts/
- PyQt GUI, which embeds the web components in aqt/
- Python library which wraps our rust Layer (pylib/, with Rust module in pylib/rsbridge)
- Core Rust layer in rslib/
- Protobuf definitions in proto/ that are used by the different layers to
  talk to each other.

## Running Anki

To build and run Anki in development mode:

```
just run
```

This builds pylib and qt, then launches Anki with debugging enabled. Web
views are served at http://localhost:40000/_anki/pages/ (e.g.,
deckconfig.html). Use `just run-optimized` for a release-optimized build.
For live-reloading during web development, run `just web-watch` in a
separate terminal — it monitors ts/, sass/, and qt/aqt/data/web/ and
auto-rebuilds on changes (`just rebuild-web` triggers a one-off rebuild).

## Building/checking

1. **While editing.** Run focused tests for the behavior you changed. Use
   `just test-py-target` with specific Python test paths or case IDs.
2. **Before committing.** Run `just check-local`. It runs the main build,
   formatting, lint, and test checks with two Cargo jobs and two Rust test
   workers, and skips the installer tests.
3. **Before pushing or updating the installed app.** Run `just check` on
   the commit you intend to push or install. It includes the installer tests.
   When updating the app, build from that commit and verify that the installed
   build matches it.

Run `just` (or `just --list`) to see all available commands.

## Release notes

When developing a user-visible feature, update `RELEASE.md` in the same
change, even if the feature has not been released yet. Add it to the existing
unreleased section so the release notes remain current throughout development.

## Releases

Run `just check` before preparing a draft or public release. Push the exact
release commit and run the full CI matrix (`just ci --branch main` on main).
Use `just release::draft`. Only unsigned desktop drafts may defer the Mac Intel
pair when the release checks confirm a hosted runner outage. Require all other
checks including both RWKV jobs. Build and test failures still block release.
See `docs/releasing.md` for the exact conditions and Intel completion procedure.

## Quick iteration

During development, you can build/check subsections of our code:

- Rust: `cargo check -j 2 -p anki` for compiler feedback on the core crate.
- Python/Qt: `just test-py-target` with the test cases you changed or depend on.
- TypeScript/Svelte: `just test-ts` for the frontend unit suite.

Use `just test-rust` and `just test-py` for the full Rust and Python suites.
Use `just lint` for lint and type checks, and `just wheels` for wheel packaging.
Use `just fmt` and `just fix-fmt` for formatting and `just fix-lint` to auto-fix
lint issues.

TypeScript/Svelte browser e2e tests live in `ts/tests/e2e/` and run with
`just test-e2e`. The harness launches a temporary Anki instance and drives
mediasrv pages with Playwright's Chromium.

When a bug involves UI state, focus, event timing, shortcut/click routing,
embedded webviews, or async reviewer transitions, do not rely on unit tests
alone if the behavior remains uncertain. Add or run a targeted runtime/UI
smoke test using the existing harness where possible, such as Playwright e2e,
an offscreen temporary Anki reviewer session, or another small mock UI flow
that exercises the user interaction end to end.

## Testing with the user's collection

By default, when a test needs data from the user's Anki collection, use an
existing backup from
`/Users/jschoreels/Library/Application Support/Anki2/Main Profile/backups/`.
Choose a suitable backup (normally the most recent), copy it to a dedicated
temporary directory under `/private/tmp` or the workspace, and extract or use
the copy there as needed. Never extract, open, or modify the backup in place,
and never point test or analysis tools at the live profile database.

An existing backup may be used without asking the user to quit Anki. If the
test requires collection state newer than the available backups, or requires
modifying or restoring the active profile, ask the user first and follow the
Anki SQLite safety workflow.

Be mindful that some changes (such as modifications to .proto files) may
need a full build with `just check` first.

## Testing guidance

Before adding or changing unit or component tests, read and follow the
[Writing Unit Tests for Anki](docs-site/developers/unit-testing.mdx).

When changing deck-specific overrides in Deck Options, test with different
values for **This deck** and **Preset**. Select **Preset** to clear the
override, switch between layouts, then save and reopen Deck Options. Verify
after each step that **Preset** stays selected and the control shows the
current preset's value.

## Build tooling

`just` recipes wrap our build system (implemented in build/), which takes
care of downloading required deps and invoking our build steps. See the
project `justfile` for the full set of recipes.

## Translations

ftl/ contains our Fluent translation files. We have scripts in rslib/i18n
to auto-generate an API for Rust, TypeScript and Python so that our code can
access the translations in a type-safe manner. Changes should be made to
ftl/core or ftl/qt. Except for features specific to our Qt interface, prefer
the core module. When adding new strings, confirm the appropriate ftl file
first, and try to match the existing style.

## Protobuf and IPC

Our build scripts use the .proto files to define our Rust library's
non-Rust API. pylib/rsbridge exposes that API, and \_backend.py exposes
snake_case methods for each protobuf RPC that call into the API.
Similar tooling creates a @generated/backend TypeScript module for
communicating with the Rust backend (which happens over POST requests).

## Fixing errors

When dealing with build errors or failing tests, rerun the relevant quick
iteration command after each fix. Use the failing check to locate other
instances of the problem.

## Ignores

The files in out/ are auto-generated. Mostly you should ignore that folder,
though you may sometimes find it useful to view out/{pylib/anki,qt/\_aqt,ts/lib/generated} when dealing with cross-language communication or our other generated sourcecode.

## Installer

The code for our Briefcase-based installer is in qt/installer, with
separate templates for each platform (mac-template/, linux-template/,
windows-template/).

## Rust dependencies

Prefer adding to the root workspace, and using dep.workspace = true in the individual Rust project.

## Rust utilities

rslib/{process,io} contain some helpers for file and process operations,
which provide better error messages/context and some ergonomics. Use them
when possible.

## Rust error handling

in rslib, use error/mod.rs's AnkiError/Result and snafu. In our other Rust modules, prefer anyhow + additional context where appropriate. Unwrapping
in build scripts/tests is fine.

## Individual preferences

See @.claude/user.md
