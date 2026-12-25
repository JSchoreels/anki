# Do simulated RWKV-Instant answers match real ones?

The Instant workload forecast draws each simulated grade from the recall RWKV predicts at that moment. The grade then changes RWKV's shared state and, with it, the predicted recall of every other card. A run of simulated failures therefore lowers recall across the deck, which makes further failures more likely. In real use, the learner's own answers correct the model. In a simulation nothing does.

This backtest measures how far that takes the simulation from recorded answers, and compares other ways to draw the grades. It only reads a copy of a backup and doesn't change the forecast.

## Run it

Copy a backup first, then run from the repository. `RELEASE=1` matters: an unoptimized build is more than ten times slower.

```sh
RELEASE=1 just rwkv-forecast-backtest /private/tmp/history.colpkg 'Deck::Subdeck' --output /private/tmp/forecast-backtest.json
```

The command extracts the archive into a temporary directory, prints a progress line with the elapsed time after starting each run, and ends with a summary. The JSON file holds aggregate figures and settings only: no card IDs, deck names or content.

For a first check, add `--windows 1 --seeds 1`. The defaults replay three consecutive 14-day windows with three seeds. `--help` lists the other options.

## What it compares

Each window starts from the RWKV state that the recorded history had produced by that date. The backtest replays the window's recorded answers in the selected deck and its subdecks, then repeats it with simulated grades. Every run keeps the recorded answer times and number of answers per day, so differences come from the grades and the cards chosen.

Simulated answers take their duration from an answer with the same grade in the previous 90 days (`--duration-days`), with first answers of a day and same-day repeats kept apart. RWKV reads the duration as well as the grade. Keeping the recorded one would pair a simulated failure with the time of the pass it replaced, which lowers recall across the deck. The forecast also adapts the duration to the grade, and to the predicted recall, which the backtest ignores.

**Card choice**

- `same-cards` answers the recorded cards in the recorded order. Only the grades differ, which makes it the cleanest test of the feedback.
- `queue` picks the next card as RWKV-Instant would, from the cards at or below their target, in the preset's retrievability order. A simulated day ends early if nothing is due.

**Answer policy**

| Policy | Pass probability of a simulated review |
| --- | --- |
| `current` | Recall predicted at that moment, as in the forecast |
| `day-start` | Recall predicted before the day's first answer |
| `anchored` | Current recall, minus the average shift that simulated answers caused on up to 200 cards they never touched |
| `history-rate` | Recall before the day's first answer, shifted so that the day's cards average the deck's pass rate over the previous 30 days (`--rate-days`) |
| `user-dynamics` | As `history-rate`, but the day's average follows the pass rate projected from the learner's own ups, downs and trend |

`history-rate` removes the feedback but assumes that the recent pass rate continues. It misses real changes, such as a backlog that grows or clears.

`user-dynamics` tries to follow them. From the 90 days before a window (`--dynamics-days`), it estimates the learner's usual level, how long good and bad spells last, and any lasting improvement or decline. Noise from the number of reviews per day is separated first, so a few unlucky answers don't count as a bad spell. The projection starts from the current spell and returns to the usual level at the learner's own pace. A trend counts only as far as it exceeds its uncertainty, and it fades by 10% per day so that a short decline isn't extended for a month. The JSON reports the fitted values and the expected pass rate for each study day under `dynamics`.

Like the forecast's central scenario, every policy steers a day's passes toward their expected total. Seeds decide which cards pass. All policies share the same luck for a card's nth answer.

## Read the result

The first lines describe each recorded window. **Model** is RWKV's mean prediction on those reviews. If it already differs from the recorded pass rate, a simulation that follows the model will differ by about as much, even without feedback.

- **Pass rate**: simulated minus recorded, on each card's first review of a day. A negative value means the simulated learner forgets more than the real one did.
- **Mean due**: simulated minus recorded cards still due after a day's last answer, averaged over the window. One day's count swings with its last few answers, so the last day alone says little.
- **Daily due gap**: the average distance between the two counts, whichever is higher.

A correction is worth adopting if it brings pass rate and mean due closer to zero in both tables, in most windows and seeds. The JSON lists each window and seed separately.

## Limits

- The recorded reference replays only the selected deck, as a forecast does. Answers in other decks count up to the start of each window.
- Targets, review order and repeat spacing come from the backup's current presets, not the ones used at the time. Dynamic retention targets are ignored.
- `queue` rescores the whole deck every 10 answers (`--refresh`), not after each one. It doesn't simulate learning steps, daily minimums or sibling burying. New cards appear when they did, with their recorded first grade.
- Session-input models aren't offered, because simulated queries carry no show time.
