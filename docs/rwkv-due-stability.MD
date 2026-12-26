# Do RWKV-Instant due counts stay stable?

Build 125 shipped models that read the time since the last answer. Due counts jumped by thousands after one answer, then fell while Anki was idle ([#40](https://github.com/JSchoreels/anki/issues/40)). Average accuracy scores didn't show it, because each recorded review is scored only once, at the moment it happened.

This check scores every card several times from the same history. Run it on candidate models before a release.

## Run it

Copy a backup first, then run from the repository:

```sh
RELEASE=1 just rwkv-due-stability /private/tmp/history.colpkg --models sm99 sm242io sm243io
```

It extracts the archive into a temporary directory and never opens a profile. An optimized build takes about ten seconds per Small model on 11,000 review cards. The command exits with status 1 if a model exceeds a limit. `--output` saves a JSON file with aggregate figures only: no card IDs, deck names or content. `--models` takes the keys of `RWKV_MODEL_FILES`; without it, the check covers the shipped Instant-Only models.

Run a candidate and the shipped models on the same backup. The effect of an answer depends on the collection, so compare them as well as reading the limits.

## What it measures

The history is replayed to six moments spread over the last 30 days. At each one:

- **Waiting:** every review card is scored 0, 2, 5, 10, 30, 60, 300 and 600 seconds after the last answer, with nothing else changed.
- **One answer:** a new card, then the review closest to its target, is answered Again and Good. Each time, the other cards are scored before and after at the same moment, and the answer is undone.
- **Ten answers:** the same with ten new cards. **Grade Now** logs 0 ms, so each case runs with the usual answer time and with 0 ms.

A card counts as due when its predicted recall is at or below its deck's desired retention, or `--target`. Dynamic retention targets, daily limits and learning steps are ignored, so the counts differ from the deck list. Models are checked one at a time. Tiny's default pair mixes two models, so check both.

## Limits

They apply to the worst of the six moments.

| Change | Limit | Shipped models | Build 125 models |
| --- | ---: | ---: | ---: |
| Mean recall while waiting | 0.5 points | 0.00–0.01 | 15.5–22.2 |
| Due cards while waiting | 1% of cards | 0.02–0.08% | 44–50% |
| Mean recall after one answer | 4 points | 1.7–3.0 | 16–22 |
| Due cards after one answer | 15% of cards | 7–12% | 45–50% |

Measured on December 25, 2026 on one collection with 11,000 review cards. The shipped models at the time were `sm99`, `sm113` and `sm130io` (Instant-Only) and `legacy`, `sm118` and `sm130th` (two-head). The build 125 models are `sm188`, `sm205sio` and `sm217tio`.

- **Waiting** should change almost nothing in ten minutes, so its limits are far below the failures and well above the shipped models.
- **One answer** legitimately moves other cards, because RWKV shares state between them. These limits only leave about a quarter more room than the worst shipped model, `sm130th`.

Mean predictions over the six moments, by seconds since the last answer:

| Model | 0 | 2 | 5 | 10 | 30 | 60 | 300 | 600 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `sm113`, recall | 83.3% | 83.3% | 83.3% | 83.3% | 83.3% | 83.3% | 83.3% | 83.3% |
| `sm113`, due | 5,519 | 5,520 | 5,520 | 5,520 | 5,519 | 5,519 | 5,520 | 5,520 |
| `sm205sio`, recall | 84.4% | 76.1% | 68.4% | 68.7% | 72.3% | 74.3% | 77.3% | 78.2% |
| `sm205sio`, due | 5,151 | 8,264 | 9,610 | 9,767 | 9,351 | 8,942 | 8,036 | 7,716 |

## Small's model since December 25, 2026

`sm242io` replaced `sm113` after both ran on 22 donated histories with 8,000 to 20,000 reviewed cards each. The table gives the median and mean over histories of the worst of the six moments.

| Change | `sm242io` | `sm113` | Mean difference [95% interval] |
| --- | ---: | ---: | ---: |
| Mean recall while waiting (points) | 0.01, 0.01 | 0.01, 0.01 | 0.00 [0.00, 0.00] |
| Due cards while waiting (% of cards) | 0.05, 0.06 | 0.06, 0.09 | -0.03 [-0.06, 0.00] |
| Mean recall after one answer (points) | 2.0, 4.6 | 1.8, 4.0 | +0.6 [-0.1, +1.5] |
| Due cards after one answer (% of cards) | 7.6, 13.3 | 7.2, 13.9 | -0.6 [-2.7, +1.5] |

Neither model exceeded a waiting limit. The limits after one answer come from a single collection and are too tight for some others: `sm113` exceeded the recall limit on 6 of the 22 histories and `sm242io` on 7. Compare a candidate with the model it replaces on several histories.

## Tiny's model since December 26, 2026

`sm243io` replaced `sm130io` after the same check on the same 22 histories.

| Change | `sm243io` | `sm130io` | Mean difference [95% interval] |
| --- | ---: | ---: | ---: |
| Mean recall while waiting (points) | 0.01, 0.01 | 0.01, 0.01 | 0.00 [0.00, 0.00] |
| Due cards while waiting (% of cards) | 0.04, 0.05 | 0.04, 0.05 | 0.00 [-0.02, +0.01] |
| Mean recall after one answer (points) | 2.0, 3.8 | 2.1, 3.9 | -0.1 [-1.0, +0.9] |
| Due cards after one answer (% of cards) | 7.2, 13.8 | 8.4, 13.2 | +0.6 [-1.8, +3.0] |
| Due cards after ten timed answers (% of cards) | 13.2, 18.8 | 11.7, 17.3 | +1.5 [+0.3, +2.9] |

Neither model exceeded a waiting limit. After ten answers in a row, `sm243io` moves slightly more due cards. That was accepted for its better predictions.

## Grade Now has no limit yet

Before replay semantics version 8, ten **Grade Now** answers moved due counts far more than ten timed ones ([#45](https://github.com/JSchoreels/anki/issues/45)). At the worst moment, they changed 45–56% of cards with the shipped models, against 10–18% for timed answers. RWKV now treats 0 ms as an unknown answer time, so both should be close. The check reports them as `grade_now_batch` and `timed_batch`. A limit on their difference can be added once it has been measured on all shipped models.
