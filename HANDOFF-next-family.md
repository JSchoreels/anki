# Handoff: next RWKV family in the fork (branch `next-family`)

> Historical handoff. As of 2026-12-12, the [session-input models](docs/rwkv.MD#bundled-rwkv-models) are the defaults on local `main`. The test switch and remaining integration steps below are obsolete.

Date: Thu 2026-12-03 ~23:59. Worktree `C:/Users/jonat/workspace/wt/fork-next-family`, branch `next-family` (from fork
origin/main 5804573d5), pushed to origin as a branch; NOT merged into fork `main` (Python suites not run: no `just`
build on this PC). No release build, tag, GitHub release or HF upload (all need the user's OK).
Task source: user 12-03 ~21:40 "do all adaptation to include those [six next-family models], benchmark state
building" + "check if moving some stuff from python to rust can help".

## Done (commits on `next-family`)

- `49146ff26` RWKV next family: six session-input models, show times end to end.
  - Keys (`ModelKind`, `qt/aqt/rwkv_model.py`): `sm187` Big two-head (SM187), `sm188` Big Instant-Only (SM188),
    `sm195th` Small two-head (SM185 + pass), `sm197sio` Small Instant-Only (SM185 + pass), `sm197tth` six-layer Tiny
    two-head (SM183 + pass), `sm189tio` six-layer Tiny Instant-Only (SM183 + pass); `session_inputs()` true.
  - Packages in `qt/aqt/rwkv_inference/<key>/` (Big: f32 only, like sm99), build copies + WEIGHTS-NOTICE.md.
  - Show time: Rust history builder proto field `show_millis = 15` (= review id - revlog time); packed rows v3
    (`ARWKVWU3`/`ARWKVPR3`, bit 13) from Python; v2 still parsed; live paths filled in rsbridge
    (`fill_live_show_times`: query = now, answer = now - duration); delta records derive id - duration on read
    (format and history hash unchanged); Python fallback builder sets it.
  - Tests: `rslib/src/rwkv/next_family_tests.rs` (both engines; fixtures `testdata/<key>-vectors.json.gz`,
    `<key>-lowrank-vectors.json.gz`, synthetic users only), history show-time assertion, bundled-width test,
    ignored `next_family_parity.rs` (real-user dump harness). Python tests added/updated in
    `qt/tests/test_rwkv_model.py`, `qt/tests/test_rwkv_scheduler.py` (NOT run).
  - `cargo test -p anki --lib`: 1,817 passed, both feature sets; clippy 1.97.1 no new warning; rustfmt clean.
- `2ea33def6` opt-in size switch `ANKI_RWKV_NEXT_FAMILY=1` (Python, untested) + `rwkv_model_size_benchmark`
  extended (next runtimes, `-noshow`, interleave, min/max, peak working set).
- This commit: `docs/rwkv-next-family-2026-12-03.MD` (fork report, SPEED section still a placeholder), ignored
  `rwkv_history_builder_bench` in `rslib/src/scheduler/rwkv/history.rs`, this handoff.

Toolchain on this PC: `export PATH="$HOME/.cargo/bin:$PATH"` (MSVC 1.99; the GNU toolchain lacks dlltool), worktree
has `out/extracted/protoc` (copied), `out/pyenv` (bare venv for the rsbridge build script), ftl submodules inited;
fmt `cargo +nightly-2025-03-20 fmt`, clippy `cargo +1.97.1 clippy`. Target dirs: `target/` (release bench binary in
use), `target-parity/`, `target-clippy/` (ignored via .git/info/exclude, never commit).

## RC package (local, outside both repos): `C:/Users/jonat/workspace/rc-next-family/`

- `models/<key>/` six packages (weights, architecture, neutral manifest, parity.json local-only, master.pth,
  WEIGHTS-NOTICE.md, reference/, testvectors/); `fixtures/`; `EXPORT.md` (commands, sha256, parity maxima: all
  <= 2.7e-6 fp32/int8). Export worktree `wt/next-family-export` (detached 7b7a86c7, uncommitted exporter patch
  `work/small_model_export.patch`).
- `parity/RESULT.md`: real-user parity (6 users of the 732 set, 50,350 reviews): replay inputs 0 rows differ, session
  inputs bit-identical, predictions vs NumPy reference within 3.8e-6 for all six models. Row files only in
  `parity/work/` (dataset-derived, never commit).
- `COMPARISON.md`: released vs candidate (732 set, shipped format for every size since 12-04): instant -0.60% to
  -0.81%, curve -0.02% to -0.05%; gaps: shipped format only on the 732 set (not the decisive users); no Tiny
  ensemble score yet (queued).
- `RELEASE-NOTES-draft.md` (speed filled 12-04; OPEN items marked). `logs/` (test logs). `bench/` (benchmarks, below).
- `SHA256SUMS` (added 12-04), benchmark table (in the fork report and the draft notes). `work/f6/`, `work/ahead/`,
  `work/ens/`: 12-04 scripts and outputs (rows and dumps there are dataset-derived: never commit).

## Update 2026-12-04 ~01:45 (second agent)

Done (this commit): speed sections (fork report + `RELEASE-NOTES-draft.md`; no optimisation needed: next pairs -3.5%
to 0% vs release, inside noise), history-builder timing (`rc-next-family/bench/history-builder.log`: 0.65 us/review
build + 0.06 us encode, 48.6 B/review), Python -> Rust proposal (report; gain <= ~0.2-4% speed, ~0.7 GB transient
Python memory at 3M reviews; kept a proposal), `rc-next-family/SHA256SUMS` (30 files: weights, architecture,
manifest, WEIGHTS-NOTICE of the six packages; the 22 bundled in `qt/aqt/rwkv_inference/` match), Big F6 rows in
`COMPARISON.md` (from SM198's `start-sm187` / `start-sm188` rows, no GPU: two-head instant -0.604% [-0.742, -0.490],
curve -0.020%; Instant-Only instant -0.775% [-0.948, -0.628]; own F6 cost +0.068% / +0.074% instant, +0.044% curve,
Big bar holds), Big ahead-residual measurement (report section; +0.23% curve LogLoss at F6 on the 732 set, +0.15%
decisive, both Big models; fix proposed, NOT applied), Tiny ensemble weight 0.72 for (`sm197tth`, `sm189tio`) in
`rslib/src/rwkv/runtime.rs` + tests.

### Running (detached, WMI ShowWindow=0)

- `C:/Users/jonat/workspace/rc-next-family/work/ens/launch-ens-gpu.sh` (log `work/ens/launch-ens-gpu.log`, stdout
  `.nohup`): waits for a NEW `SM199 DONE`/`SM199 STOP` line in SM199's launcher log (SM199 ETA ~05:30-07:00, 11:19 if
  its arm c runs), then one r01_queue GPU ticket (owner `rc-next-family`, cap 0.8, quiet windows respected, at most 4
  passes): both next Tiny models x the 732 fit list at T24 with the per-review dump (~25-40 min), then
  `ens_report.py report` -> `work/ens/ens-result.json`. Last log line `ENS DONE` or `ENS STOP: cause`.
  Stop: `touch C:/Users/jonat/workspace/rc-next-family/work/ens/STOP`.
- Wait (background): `L=C:/Users/jonat/workspace/rc-next-family/work/ens/launch-ens-gpu.log; until grep -qE 'ENS (DONE|STOP)' $L; do sleep 300; done; tail -5 $L`

## Update 2026-12-08: labels-only Instant-Only models (branch `instant-labels-only`)

- `sm205sio` (Small Instant-Only cooled down without the teacher, SM205; -0.067% instant vs `sm197sio` on the 732
  set) and `sm204tio` (six-layer Tiny Instant-Only, SM204 arm I; -0.048% vs `sm189tio`) replace the old keys in the
  next-family size mapping (D-1206-01 / D-1206-02); old folders stay bundled.
- Answer-time heads re-fitted (anki-rwkv run SM200LO, branch `export-instant-lo`): both pass the gate and the
  recalibration go rules (`sm204tio` 1.9039, `sm205sio` 1.8739 time LogLoss).
- Tiny ensemble (`sm197tth`, `sm204tio`): weight 0.70, 732-set go (-0.079% [-0.089, -0.069], 723 users):
  `NEXT_TINY_LO_INSTANT_ENSEMBLE_WEIGHT`. Report section: `docs/rwkv-next-family-2026-12-03.MD`.
- Pending: the Mac Python suites (`just test-py-target qt/tests/test_rwkv_model.py
  qt/tests/test_rwkv_inference_process.py`); release build / tags / HF upload need the user's OK.

## Update 2026-12-10: SM209 Tiny two-head (branch `sm209tth-export`)

- `sm209tth` (six-layer Tiny two-head with session inputs, session-aware teacher and a curve-weighted extra pass,
  SM207 arm T + SM209 arm X2, seed a) replaces `sm197tth` in the next-family size mapping (D-1209-03 / D-1210-01:
  instant -0.094%, curve -0.008% on the 732 set vs SM197's path); `sm197tth` stays bundled. Small unchanged.
- Answer-time head re-fitted (anki-rwkv run SM214, branches `sm214` / `sm214-run`): gate pass, 1.9096 time LogLoss
  (`sm197tth` 1.9123), recalibration go.
- Tiny ensemble (`sm209tth`, `sm204tio`): weight 0.66, 732-set go (-0.091% [-0.100, -0.081] vs `sm204tio` alone,
  723 users; -0.012% vs the old pair at 0.70): `NEXT_TINY_SM209_INSTANT_ENSEMBLE_WEIGHT`. Report section:
  `docs/rwkv-next-family-2026-12-03.MD`.
- Pending: the Mac Python suites (`just test-py-target qt/tests/test_rwkv_model.py
  qt/tests/test_rwkv_inference_process.py`); release build / tags / HF upload need the user's OK.

## Update 2026-12-12: SM217 recall-weighted Tiny pair (branch `sm217-export`)

- `sm217tth` (`sm209tth` + a two-head extra pass with the recall-weighted instant loss `BCE(recall) + K x CE(grade |
  pass)` at K 0.2, curve weight 2; SM217 arm thk2, seed 2026) replaces `sm209tth`, and `sm217tio` (`sm204tio` + an
  Instant-Only extra pass with the binary recall loss only, K 0; SM217 arm tk0, seed 2026) replaces `sm204tio`, in
  the next-family Tiny mapping (SM217 GO seed-checked: pair vs the shipped ensemble -0.0356% [-0.0424, -0.0290] at
  0.66, 732 set T24); `sm209tth` and `sm204tio` stay bundled. Small unchanged.
- Answer-time heads re-fitted for both (anki-rwkv run SM219, branches `sm219` / `sm219-run`): gate pass, time LogLoss
  1.9094 (`sm209tth`'s head 1.9096) and 1.9025 (`sm204tio`'s head 1.9039), recalibration go for both.
- Tiny ensemble (`sm217tth`, `sm217tio`): weight 0.68, 732-set go (-0.079% [-0.087, -0.071] vs `sm217tio` alone, 723
  users; -0.036% [-0.043, -0.029] vs the shipped pair at 0.66): `NEXT_TINY_SM217_INSTANT_ENSEMBLE_WEIGHT`. Report
  section: `docs/rwkv-next-family-2026-12-03.MD`.
- Pending: the Mac Python suites (`just test-py-target qt/tests/test_rwkv_model.py
  qt/tests/test_rwkv_inference_process.py`); release build / tags / HF upload need the user's OK.

## Remaining steps

1. **Ensemble read-out** (after `ENS DONE`; Sonnet medium is enough): read `work/ens/ens-result.json`. `valid` needs
   the rows reproduced (new 732 rows = SM197 `tth-ctl` / SM189 `b-ctl` T24 rows within 1.5e-6), dumps = rows, 715+
   users. Go (SM160 rule) = `e732.go` (D_fit <= -0.05% and CI upper < 0). Report w 0.72, D_fit with CI, oracle w,
   `logloss` (IO alone vs ensemble), `D_old_w_069`. If GO: fill the 732 number into the doc comment of
   `NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT`, the fork report section, `RELEASE-NOTES-draft.md` and `COMPARISON.md`
   (section 3 note), commit + push on `next-family`. If NO GO: remove the `(Sm197Tth, Sm189Tio)` match arm and the
   test's 0.72 assertions (expect None), restore the comment in `qt/aqt/rwkv_model.py`, same docs.
2. **Mac** (Python/TS, not runnable on this PC):
   - `git fetch && git switch next-family && git pull --ff-only && just build`
   - `just test-py-target qt/tests/test_rwkv_model.py qt/tests/test_rwkv_scheduler.py
     qt/tests/test_rwkv_inference_process.py qt/tests/test_rwkv_srs_benchmark.py && just check-local`
   - `ANKI_RWKV_NEXT_FAMILY=1 just run` on a COPY of a collection (never the live profile): each size rebuilds its
     state once per switch; check Card Info (curve, instant, no answer-time estimate expected), the reviewer, and
     switching back without the variable.
   - Only then: merge `next-family` into fork `main` (fetch + merge origin/main first; other agents push campaign work
     there), run the Rust lib tests again, push.
3. **User decisions (not the agent's):** (a) (done 12-04: answer-time heads trained in SM200 and bundled, see the
   report's "Answer-time heads" section); (b) (done: Big ahead-residual fix approved 12-09, on fork main
   `55b007114`; reported by mcgrizzz in anki-rwkv issue #5; SM213: -0.21% curve LogLoss on the 732 set, -0.12% on the
   decisive users, the app curve now equal to the published one); (c) release build / tags / GitHub release / HF
   upload.

## Decisions taken (by the agent)

- Keys/folders as above; Big ships float32 weights only (like sm99).
- Show time computed in Rust (history rows; live paths in the bridge) rather than in Python; packed v3 rows.
- The default sizes are NOT switched; `ANKI_RWKV_NEXT_FAMILY=1` is the test switch. Reason: no answer-time heads
  for the new models (Card Info answer-time estimates would disappear), no validated Tiny ensemble, Big not scored
  at F6, Python untested here.
- Work kept on branch `next-family` (pushed), not main, until the Mac Python suites pass.

## Open questions for the user

1. (answered 12-04: heads trained in SM200, all six pass; bundled on fork main with tests.)
2. (answered 12-04: Big F6 rows existed in SM198; see COMPARISON.md.)
3. (12-04: weight refit, 0.72; 732-set go check queued.)
4. (closed 12-10: yes, with a monotone rule from 1 day; done on fork main from branch `big-app-curve` (Rust
   `predict_curve`) and branch `curve-fix-align` (the PyTorch developer runners); reported by mcgrizzz in
   [anki-rwkv issue #5](https://github.com/JSchoreels/anki-rwkv/issues/5). SM213 on the benchmark reviews: the app
   curve was +0.220% / +0.224% above the published Big curve (732 set; SM91s2 / SM187), now +0.011% / +0.012%,
   statistically zero. See the fork report's ahead-residual section.)
5. Known live-path drift from SM161 (Learning cards shown on a later day get whole days) still shows in the emulated
   reviewer rule: 4.9% of queries, about +0.01% instant LogLoss.
