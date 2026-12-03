# Handoff: next RWKV family in the fork (branch `next-family`)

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
- `COMPARISON.md`: released vs candidate (732 set, shipped format for Small/Tiny, REF for Big): instant -0.61% to
  -0.81%, curve -0.02% to -0.05%; gaps: Big never scored at F6; Small/Tiny shipped format only on the 732 set; no
  Tiny ensemble score.
- `RELEASE-NOTES-draft.md` (SPEED placeholder). `logs/` (test logs). `bench/` (benchmarks, below).
- Still to add: `SHA256SUMS` of the six packages (`cd models && sha256sum */weights.*.bin */architecture.json
  */manifest.json > ../SHA256SUMS`), benchmark table.

## Running now (detached, WMI ShowWindow=0)

- Benchmark chain `C:/Users/jonat/workspace/rc-next-family/bench/run_all.sh` (bash pid 19432 at launch; test binary
  `anki-090f13cc68d39931.exe`, pid 42680 at start, ~2-3 GB), started 23:57:41:
  1. `bench/t4-480k.log`: 4 rayon threads, 480,000 answers (20,000 cards x 24 rounds), 3 samples + 1 warm-up,
     interleaved, `compact_lowrank` (profile default), 15 runtimes (release vs next pairs, instant-alone, and
     `-noshow` next pairs = session-input overhead). ETA ~40-60 min.
  2. `bench/t1-32k.log`: 1 thread, 32,000 answers, 5 samples, same runtimes. ETA ~20-30 min after (1).
  3. `bench/ALL-DONE` written at the end. Results print only at the end of each log (lines `<runtime>:
     warm_up_ms=... reviews_per_s=... min/max ... per_card_and_note=...` and `peak_working_set_mib`).
- SM199 (GPU) and its CPU workers run beside it: CPU ~25% busy at launch; the interleaving spreads that noise.
- Wait one-liner (background): `until [ -f /c/Users/jonat/workspace/rc-next-family/bench/ALL-DONE ]; do sleep 30; done`

## Remaining steps

1. **Benchmark read-out** (after ALL-DONE): table per size: reviews/s release vs next (pair and instant alone),
   spread (min/max), session overhead (`*-next-pair` vs `*-next-pair-noshow`), state bytes per card+note, peak
   working set; extrapolate total rebuild time for 100k / 1M / 3M reviews from the 4-thread reviews/s (replay is
   linear in reviews; optionally confirm one size at 1M: `run_size_bench.sh t4-1m 4 40000 25 2 small-pair,small-next-pair`).
   Optimize ONLY if a next runtime is >10% slower than its release runtime (expected: ~same; the SM179 builder cost
   was +90 ns/review). Fill SPEED in `docs/rwkv-next-family-2026-12-03.MD` and `RELEASE-NOTES-draft.md`.
2. **History builder timing** (Python -> Rust): `cargo test --release -j 8 -p anki --lib rwkv_history_builder_bench
   -- --ignored --nocapture` with `CARGO_TARGET_DIR=$PWD/target-parity` (after the benchmark, so it does not
   disturb it): Rust build + proto encode us/review for 1M reviews.
3. **Python -> Rust write-up** (report section). Measured (emulation with protobuf 7.36 upb and the exact packing
   code, `rc-next-family/bench/pyoverhead/measure.py`, `memory2.py`): per replayed review Python spends 0.09 us
   proto decode + 0.10 us `review_ids` list + 0.59 us packing v3 rows (+0.04 us for the show time vs v2) = ~0.8 us,
   and holds ~252 B/review during the replay (62 MiB serialized + 139 MiB parsed + 39 MiB ids per 1M reviews, so
   ~0.7 GiB transient at 3M). Crossings in state building: `RwkvHistoricalReviewInputs` (1 per rebuild, all rows,
   Rust -> Python proto), Python pack loop (per review), `warm_up_reviews_packed` (per 16,384-row chunk), optional
   per-review prediction recorder (Build Cache / calibration: Python callback + SQLite), snapshot written by Rust
   (`append_warm_up_snapshot_binary`). Show time is already computed in Rust (no Python logic). Proposal (not done,
   large: checkpoints, progress, cancellation, calibration recorder, Python fallback all live in Python): a runtime
   method that runs the history builder and feeds the engine in Rust chunks, returning only review ids/metadata;
   saves ~0.8 us/review CPU plus the Rust encode, and ~250 B/review peak Python memory. Compare with the engine
   us/review from the benchmark to state the % gain.
4. **Mac** (Python/TS, not runnable here): `git fetch && git switch next-family && just build && just
   test-py-target qt/tests/test_rwkv_model.py qt/tests/test_rwkv_scheduler.py qt/tests/test_rwkv_inference_process.py
   qt/tests/test_rwkv_srs_benchmark.py && just check-local`; then try `ANKI_RWKV_NEXT_FAMILY=1 just run` on a
   collection copy (state rebuild once per switch). Only after that: merge `next-family` into fork main
   (fetch + merge origin/main first; other agents push campaign work there) and push.
5. **RC package**: add SHA256SUMS + benchmark table; final report.

## Decisions taken (by the agent)

- Keys/folders as above; Big ships float32 weights only (like sm99).
- Show time computed in Rust (history rows; live paths in the bridge) rather than in Python; packed v3 rows.
- The default sizes are NOT switched; `ANKI_RWKV_NEXT_FAMILY=1` is the test switch. Reason: no answer-time heads
  for the new models (Card Info answer-time estimates would disappear), no validated Tiny ensemble, Big not scored
  at F6, Python untested here.
- Work kept on branch `next-family` (pushed), not main, until the Mac Python suites pass.

## Open questions for the user

1. Answer-time heads for the six new models (GPU training, like SM119/SM138) before release, or ship without
   answer-time estimates?
2. Score Big two-head (SM187) and Big Instant-Only (SM188) at F6 on the 732 set (GPU, ~1 h) before release?
3. Tiny instant ensemble for the new pair: fit a weight (like SM160/SM169) or ship the Instant-Only model alone?
4. The Big curve in the runtime leaves out the "ahead" logit residual (as for the released Big model); the scorer
   includes it, and on real users the curves differ by up to 0.48. Measure its LogLoss cost?
5. Known live-path drift from SM161 (Learning cards shown on a later day get whole days) still shows in the emulated
   reviewer rule: 4.9% of queries, about +0.01% instant LogLoss.
