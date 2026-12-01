# Session inputs in the Rust feature builder (SM179) — 2026-11-30

The next model family is trained with six session inputs (`SM179_INPUTS=session` in the training code, `rwkv/extra_inputs.py`). They gave -0.45% to -0.62% instant LogLoss in every size (Tiny SM183, Small SM185, Big SM187). This change teaches the Rust engine to build them, so a model trained with them can run in Anki. No released model uses them, and every released model behaves exactly as before.

## The six inputs

Every timestamp is a show time in Unix milliseconds: the revlog id minus the revlog `time` (the answer duration, which Anki caps at the preset's maximum answer seconds) for a review that happened, and the moment the card is shown for a query. The answer time is the show time plus the duration. For review `k`, counted over the reviews the feature state has stored (the replayed history, in answer order, as in training), only the reviews before it are used:

| Index | Column | Raw value | Mean, std |
| ---: | --- | --- | --- |
| 24 | `sm179_gap` | `ln(1 + s)`, `s` = max(0, show(k) - answer(k-1)) / 1000 seconds; 0 on the first review | 0.5174, 1.6065 |
| 25 | `sm179_n10` | `ln(1 + n)`, `n` = earlier reviews whose running maximum answer time is at least show(k) - 10 minutes | 3.3827, 1.2234 |
| 26 | `sm179_n60` | the same with 60 minutes | 4.1561, 1.3916 |
| 27 | `sm179_sess_min` | `ln(1 + m)`, `m` = max(0, show(k) - show of the session's first review) / 60000 | 2.9301, 1.3054 |
| 28 | `sm179_sess_pos` | `ln(1 + p)`, `p` = earlier reviews in this session | 4.2047, 1.5089 |
| 29 | `sm179_sess_again` | Again share of the last min(p, 10) reviews of this session; 0 when p = 0 (no log) | 0.1575, 0.2165 |

A session starts at the first review and at every review whose gap is at least 30 minutes. Each value is z-scored with the mean and standard deviation above (the training code's constants) in f64 and sent as f32. A query row and the update row of the same review carry the same six values; only the update row advances the state. The six columns sit at input indices 24..29, after the 24 deterministic features; the entity codes and calendar encodings move to 30..97.

Code: `rslib/src/rwkv/session_inputs.rs` (the state: one counter, the previous answer time, the running maximum, the answers of the last four hours, the session start and ten Again bits); `FeatureState` in `engine.rs` holds it only for a model with session inputs.

## How the fork decides whether a model uses them

- **The weights.** The engine reads the input width from `features2card.0.weight`: 92 inputs = no session inputs (every model so far), 98 = session inputs. Any other width is refused.
- **The model key.** `ModelKind::session_inputs()` says which model keys were trained with them (none yet; the match is exhaustive, so a new key must decide). `RwkvRuntime` refuses weights whose width disagrees with their key.
- **The package metadata.** `architecture.json` of a session model says `card_features` 98 and `extra_inputs` "session" (anki-rwkv `docs/SMALL_MODEL_INTEGRATION.md` 6.9). A test checks that every bundled package says 92, has no `extra_inputs`, and has 92-wide weights.
- **The runtime cache.** A model with session inputs writes its cache under the magic `ARWKVPROCSTATE5` (the session state follows the features); every other model keeps writing `ARWKVPROCSTATE4` with the same bytes as before. A cache of the other kind is refused (the state is rebuilt).

`ReviewInput` has a new field, `show_millis`. Models without session inputs never read it. A model with session inputs that gets an input without a show time uses six zeros (the training mean) and does not advance its session state.

## What Anki knows at prediction time (mismatches with training)

- **History replay.** The replayed history is the revlog in id order with the dataset builder's filters (Again to Easy, types 0 to 5 without filtered-deck reviews that did not reschedule, from each card's last Learning start), so the show time `id - time` and the order are the training ones. One difference: the training data keeps the reviews of deleted cards, the fork's replay does not (it joins the cards table). The counts, the session position and the Again share then miss those reviews, as the existing review counters already do.
- **The card being shown.** RWKV-Instant predicts before the answer: the query uses the moment of asking as its show time, and every review answered earlier in the session is already in the state (each answer is stored as it happens, and undo restores the state). The card's own answer is never used, as in training.
- **Estimated versus true show time.** Training estimates the show time as answer minus the capped duration. When an answer takes longer than the cap (60 s by default), training's show time is later than the true moment, while Anki asks at the true moment: the gap and the session minutes are then slightly smaller in Anki than training would have computed for that review.
- **Queue scoring.** Queue ordering, the Session Preview and stats score many cards at one moment, each as if shown now. Training gives each card its own show time. Only the next card is scored exactly; later cards get the inputs of the current moment, and their scores are refreshed after each answer (the prediction memo is cleared when the state changes).
- **Simulations.** Workload simulations and forecasts build future reviews without clock times, so a session model gets neutral (zero) session inputs there.
- **Clock jumps.** Answers that go back in time are handled with the running maximum, as in training. Only a show more than 3 hours before an earlier answer can miss answers the state has dropped (the 60-minute count would then be too low).

## Not wired yet

The Python scheduler builds the review inputs and sends them to Rust (`pylib/rsbridge`, the packed formats `ARWKVWU2` and `ARWKVPR2`); it does not send show times yet, so `show_millis` is `None` from Python today. Before a session model ships: add the show time to `RwkvReviewInput` (history rows: review id minus `time`; queries: now; answers: answer time minus `time`), to the packed formats (new magics) and to `rsbridge`, and add the model's key with `session_inputs() = true`. The Python tests run on the Mac.

## Tests and parity

Synthetic histories only (no dataset row): `rslib/src/rwkv/testdata/session-inputs-vectors.json.gz`, 4,620 reviews in 7 histories (first review; gaps of 29 min, 30 min - 1 ms, 30 min, 30 min + 1 ms, 31 min; 10- and 60-minute window edges to the millisecond; Again streaks across a session start; gaps of days to a year; shows before the previous answer and zero durations; 40 and 400 cards interleaved), generated by anki-rwkv `artifacts/fork/session-inputs/make_session_vectors.py` with the training code itself (training tree commit cd220759).

- `session_inputs::tests`: counts and positions exact, raw values within 1e-9, inputs within 2.4e-7 of the training code (limit 1e-6); cache round trip.
- `session_inputs_tests`: the feature builder with session inputs matches the training code on query and update rows, and every other input equals the builder without them bit for bit, through what-if answers that are undone and a cache round trip; a session-width copy of the release model with zero session weights predicts what the release model predicts (bulk replay, per-review replay and batched queries); the runtime refuses a width that disagrees with the model key; every bundled model has 92 inputs.
- The existing suites pass unchanged: `cargo test -p anki --lib` 1,743 passed before (fork main 3083f288f) and 1,750 after (the same 1,743 plus the 7 new tests), with default features and with `--no-default-features`; clippy (1.97.1) and `cargo +nightly fmt --check` are clean.
- The session-width copy of the release model predicted the 1,540 checked values bit for bit on both engines (maximum difference 0).

## Speed

Release test binaries, a synthetic collection of 1,000,000 reviews over 20,000 cards (sessions of about 100 reviews), one rayon thread, `rwkv_session_inputs_bench` (ignored test). Before = fork main 3083f288f with only the bench file added; after = this branch. Three rounds in alternating order, five samples each; medians of the round medians. The machine was not quiet: a GPU training ran beside it (CPU load 44% to 60%), so differences below about 3% are noise.

| Per review | Before | After, model without session inputs | After, model with session inputs |
| --- | ---: | ---: | ---: |
| Feature builder (query row + update row + store), wall | 800 ns | 794 ns | 891 ns |
| Feature builder, CPU | 797 ns | 797 ns | 891 ns |
| Replay of the primary engine's model (20,000 reviews, with predictions), wall | 89.7 µs | 90.3 µs | 90.2 µs |

The session inputs add about 90 ns of CPU per review to the feature builder (+11% of the builder), about 0.1% of a review's replay time; models without them are unchanged. Log: anki-rwkv `artifacts/fork/session-inputs/timing.log`.
