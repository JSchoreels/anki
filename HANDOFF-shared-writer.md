# Handoff: shared-bottleneck write-back in the Rust RWKV engine (branch `shared-writer`)

Date: Fri 2026-12-04 ~11:00. Worktree `C:/Users/jonat/workspace/wt/fork-writer`, branch `shared-writer` (from
`next-family` `d7d8f8c0f`), pushed as a branch; NOT merged into fork `main` (not a release decision). CPU only, no GPU
used. Task: user 12-04, implement the shared writer (SM199; suggested by Logic, Anki RWKV Discord), measure its speed
cost and reduce it as much as possible.

## What is in the branch

- `rslib/src/rwkv/writer.rs`: the writer (load, fused heads, `compute_into`, `apply_write`). Weights: optional
  `writer.` tensors (the training repository's `SharedBottleneckWriters` names) + `writer.source` = [4, 0]; a model
  without them loads and runs exactly as before (all 603 rwkv tests pass with both engines as primary).
- `engine.rs` `layer_steps`: per-review path. Order per answer: stock update (the answer's output uses the float
  update), then the write on the float state, then the rounding (REF: int8 rows at compaction; T24: the low-rank
  solve with basis span(previous factors, v, v_write), the scorer's `encode_with_write`). Deck is float in both.
- `lowrank.rs` / `precision.rs`: second value vector in the basis (`LayerWrite.v2`, `round_written_matrix_with_write`,
  `MAX_BASIS` 9 -> 10). Old writes unchanged (`v2: None`, the frozen-codec tests still pass bit for bit).
- `writer_replay.rs` (bulk entry for writer models, state-only replays): rows in order up to the source, steps after
  it (deck:1) layer at a time; deferred + batched rounding of written card/note matrices; with 2+ threads a front
  thread (card:0 and deck:0's projections, card rounding) and the chain (rest of deck:0, note:0, preset:0, user:0,
  writer). Query-lane replays (`record_predictions`) take `writer::replay` = the per-review path.
- Tests (`writer_tests.rs`, synthetic fixture `testdata/sm199c25-writer-vectors.json.gz` from the PyTorch online
  reference, model `testdata/sm199c25/weights.int8.bin` = SM199 arm c seed 2025 at int8): loading, online parity
  (fp32 / REF / T24), replay == per-review bit for bit (1 and 4 threads, chunked, both query modes), workload
  simulation replay == per-review. Ignored helpers: profile, per-step costs, dump of runtime predictions.
- `model_size_bench.rs`: runtimes `tiny-writer`, `tiny-writer-off` (same trunk, writer removed), `-pair` (the model
  twice, next Tiny pair kinds); packages from `ANKI_RWKV_WRITER_BENCH_DIR`; `ANKI_RWKV_SIZE_BENCH_CHUNK` (desktop
  16,384-answer calls).

Local files (outside the repos): `C:/Users/jonat/workspace/rc-next-family/writer/`: `export_writer.py` (package +
writer tensors), packages `sm199c25/`, `sm199c25-off/`, `sm199b25/`, `make_writer_vectors.py` (PyTorch online /
Picard reference, run from `wt/sm199-run`), `kcheck_ana.py`, `matrix_table.py`, `bench.sh`, `run_matrix.sh`, `bin/`
(test binaries: `anki-baseline.exe` = next-family, `anki-naive.exe`, `anki-final.exe`), `bench/` logs, `work/kcheck/`
(real-user rows: dataset-derived, never commit).

## Results

Parity (runtime = exact one-row-at-a-time recurrence):
- Synthetic fixture (2 users x 250 reviews, 925 rows, 5 outputs): fp32 max |dp| 4.2e-7 vs the online reference;
  REF max 8.0e-4 (mean 4.3e-5), T24 max 1.19e-3 (mean 5.1e-5) - state-rounding flips; instant LogLoss per user
  within 2.3e-5. Reference Picard K=3 vs online: fp32 max 9.1e-3 (mean 6.8e-4); K=8 max 3.0e-7.
- 20 users of the 732 set (SM199's K-check list), REF w8+s8hx8, 394,755 rows, 175,545 labelled query rows:
  runtime vs PyTorch K=8 instant LogLoss +0.0001% (per row mean |dp| 5.6e-5, max 3.7e-3); vs K=3 -0.0054%;
  K=8 vs K=3 -0.0056% (SM199 read-out: about 0.005%). This pipeline's K=3 reproduces the SM199 scorer rows within
  2.9e-6 LogLoss per user.

Sizes: model file +75,135 bytes f32 (755,481 -> 830,616), +25,352 int8 (239,353 -> 264,705), 18,424 parameters.
State bytes per card and note: identical with and without the writer (it writes into existing matrices; the
low-rank rank follows the answer count only). Deck states unchanged (float).

Speed, quick benchmark (4,000 cards x 8 rounds = 32,000 answers, T24, one call, reviews/s, with the GPU jobs' CPU
workers running: runs differ by up to ~10%):

| version | 1 thread | 4 threads | pair, 4 threads |
| --- | ---: | ---: | ---: |
| writer off (same trunk) | 36.6k-38.3k | 78k-84k | 43k-47k |
| on, naive (per-review path) | 19.9k | 19.8k | 14.2k |
| on, row sweep (no per-row heads / state serialisation) | 22.0k | 21.9k | 16.4k |
| + fused writer heads, allocation-free writer, deferred batched rounding | 23.1k | 24.7k | 16.6k |
| + front / chain pipeline (2 threads per model) | ~22.5k | 27.3k | 22.3k |
| + batched pipeline messages | ~22k | 29.6k | 21.5k |

Why it cannot reach "off": the deck's next answer is usually the next row, so deck:0 at row t needs the write of row
t-1, which needs h_sup(t-1) = the whole trunk to user:0. The steps deck:0 -> note:0 -> preset:0 -> user:0 -> writer
are one chain from row to row (per-row cost measured: 4.0-4.8 us per layer step on the per-review code, writer
2.9 us, one write 0.27 us). The bulk path's cross-row parallelism and blocked matrix products are impossible for
those steps; only card:0, deck:0's projections, the rounding and deck:1 come off the chain. Show-time scoring is not
affected (queries never write).

## RUNNING (detached, WMI ShowWindow=0): full benchmark matrix

`C:/Users/jonat/workspace/rc-next-family/writer/run_matrix.sh`, started 10:55:45, progress
`rc-next-family/writer/bench/MATRIX.log` (last line `MATRIX DONE ...`). Expected ~1.5-2 h. It runs `anki-final.exe`
(this branch) interleaved: off / on, single and pair, T24 and REF (3M: T24 only), 1 and 4 threads, 100k / 1M / 3M
answers in 16,384-answer calls; `anki-naive.exe` (before optimising) at 100k / 1M T24; then peak working set per
runtime alone at 1M T24 (`mem-m-*.log`).

Wait (background): `until grep -q "MATRIX DONE" /c/Users/jonat/workspace/rc-next-family/writer/bench/MATRIX.log; do
sleep 300; done`

## Next steps

1. (Sonnet medium) After `MATRIX DONE`: `python -I C:/Users/jonat/workspace/rc-next-family/writer/matrix_table.py`;
   paste the tables into this file (replace the RUNNING section), give the rebuild times (1M / 3M at 1 and 4
   threads, off vs on) and the RAM answer (mem-m-* peaks, off vs on); commit + push this branch (identity Jonathan
   Schoreels, fetch first). The 20 MB answer: the state file does not change (same bytes per card and note);
   confirm from the state-bytes table, RAM from the mem lines.
2. Further optimisation not done (the matrix was running): an allocation-free per-row time mixer / channel mixer for
   the chain (the per-review code allocates ~15 vectors per step); note-state rounding off the chain (it is on the
   chain when sibling cards are answered back to back, as in the benchmark); the deck:0 / note:0 projections can
   not leave the chain (their input depends on the previous step). Not worth it: skipping near-zero gates (never
   exact: sigmoid gates), sharing LayerNorm statistics (different inputs or 64 operations).
3. The five-layer arm (a: deck:1 removed) would run the same code (deck:1 is the only step after the source today;
   with no step after it the bulk part is empty) and would be ~1 layer step faster per row; not tested (no package).
4. Untested: the macOS/ARM64 paths compile the same code (no platform-specific writer kernel), not run on the Mac.
5. Python side of the fork (rsbridge / `qt/aqt`): nothing changed; a writer model needs a `ModelKind` and package
   before the app can select it.
