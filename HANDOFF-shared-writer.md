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

## Full speed and size matrix (MATRIX DONE, 12-04)

Synthetic collections, x86_64, GPU jobs' CPU workers running (about 10% noise). Reviews/s during the full state rebuild; scoring = show-time scoring of all review cards.

| size | format | threads | shape | off | naive on | optimised on | on/off | spread (min-max ms, on) | scoring ms off / on |
|---|---|---|---|---:|---:|---:|---:|---|---|
| 100k | T24 | 1 | Instant-Only | 27,316 | 20,019 | 20,144 | 0.74 | 4892-5417 | 773 / 720 |
| 100k | T24 | 1 | pair | 14,539 | 9,924 | 9,867 | 0.68 | 9876-10215 | 1452 / 1470 |
| 100k | T24 | 4 | Instant-Only | 61,915 | 19,915 | 31,460 | 0.51 | 3150-3522 | 207 / 204 |
| 100k | T24 | 4 | pair | 42,734 | 19,244 | 27,097 | 0.63 | 3433-3714 | 400 / 410 |
| 100k | REF | 1 | Instant-Only | 26,324 | - | 20,263 | 0.77 | 4740-5010 | 719 / 767 |
| 100k | REF | 1 | pair | 13,015 | - | 10,028 | 0.77 | 9881-10095 | 1471 / 1459 |
| 100k | REF | 4 | Instant-Only | 57,566 | - | 29,180 | 0.51 | 3220-3524 | 209 / 214 |
| 100k | REF | 4 | pair | 37,334 | - | 28,400 | 0.76 | 3514-3869 | 407 / 411 |
| 1M | T24 | 1 | Instant-Only | 27,190 | 18,327 | 18,772 | 0.69 | 53083-53456 | 1805 / 1757 |
| 1M | T24 | 1 | pair | 13,487 | 9,163 | 9,300 | 0.69 | 106545-108507 | 3714 / 3493 |
| 1M | T24 | 4 | Instant-Only | 61,033 | 18,095 | 28,123 | 0.46 | 34442-36673 | 509 / 598 |
| 1M | T24 | 4 | pair | 38,939 | 17,998 | 26,222 | 0.67 | 37844-38428 | 1027 / 955 |
| 1M | REF | 1 | Instant-Only | 27,038 | - | 21,047 | 0.78 | 47421-47605 | 1753 / 1765 |
| 1M | REF | 1 | pair | 13,824 | - | 10,451 | 0.76 | 95627-95748 | 3556 / 3532 |
| 1M | REF | 4 | Instant-Only | 57,492 | - | 31,865 | 0.55 | 30961-31804 | 505 / 505 |
| 1M | REF | 4 | pair | 40,359 | - | 28,762 | 0.71 | 34515-35022 | 936 / 947 |
| 3M | T24 | 1 | Instant-Only | 25,921 | - | 18,041 | 0.70 | 166287-166287 | 3407 / 3621 |
| 3M | T24 | 1 | pair | 12,686 | - | 8,896 | 0.70 | 337225-337225 | 7034 / 7238 |
| 3M | T24 | 4 | Instant-Only | 55,688 | - | 27,321 | 0.49 | 109807-109807 | 1063 / 1096 |
| 3M | T24 | 4 | pair | 37,176 | - | 24,842 | 0.67 | 120764-120764 | 2065 / 1840 |

| size | format | shape | card state bytes off / on | note state bytes off / on | per card and note |
|---|---|---|---|---|---|
| 100k | T24 | Instant-Only | 9,060,000 / 9,060,000 | 4,530,000 / 4,530,000 | 906 / 906 |
| 100k | T24 | pair | 18,500,000 / 18,500,000 | 9,250,000 / 9,250,000 | 1,850 / 1,850 |
| 100k | REF | Instant-Only | 26,300,000 / 26,300,000 | 13,150,000 / 13,150,000 | 2,630 / 2,630 |
| 100k | REF | pair | 52,980,000 / 52,980,000 | 26,490,000 / 26,490,000 | 5,298 / 5,298 |
| 1M | T24 | Instant-Only | 37,050,000 / 37,050,000 | 18,525,000 / 18,525,000 | 1,482 / 1,482 |
| 1M | T24 | pair | 75,050,000 / 75,050,000 | 37,525,000 / 37,525,000 | 3,002 / 3,002 |
| 1M | REF | Instant-Only | 65,750,000 / 65,750,000 | 32,875,000 / 32,875,000 | 2,630 / 2,630 |
| 1M | REF | pair | 132,450,000 / 132,450,000 | 66,225,000 / 66,225,000 | 5,298 / 5,298 |
| 3M | T24 | Instant-Only | 74,100,000 / 74,100,000 | 37,050,000 / 37,050,000 | 1,482 / 1,482 |
| 3M | T24 | pair | 150,100,000 / 150,100,000 | 75,050,000 / 75,050,000 | 3,002 / 3,002 |

mem-m-tiny-writer-off-pair.log: peak working set 1126 MiB
mem-m-tiny-writer-off.log: peak working set 762 MiB
mem-m-tiny-writer-pair.log: peak working set 1094 MiB
mem-m-tiny-writer.log: peak working set 750 MiB
