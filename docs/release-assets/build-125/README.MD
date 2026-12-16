# Build 125 screenshots

These captures show the Anki interface in [the draft source commit](https://github.com/JSchoreels/anki/commit/7b0f2dcd39e54594483816ebce10b86f70fbc268). The example uses a temporary English profile in dark mode. It contains no personal cards, decks or review history.

## Daily Limits

The preset in this example sets the RWKV-Instant minimum to 40 reviews. The scope selector also supports **This deck** and **Today only**.

![Daily Limits in Deck Options](daily-limits.png)

## Daily recall

The line chart compares actual and predicted recall over 30 days. The bars show the difference in percentage points.

![Daily recall in the RWKV dashboard](daily-recall.png)

## Calibration

The dotted diagonal shows perfect calibration. Both models use the same set of simulated reviews. Values in these screenshots illustrate the interface and should not be used to compare model performance.

![Calibration in the RWKV dashboard](calibration.png)

## Capture and verification

Anki served the built web views to Playwright on the local Mac. The browser used the app’s webview stylesheet at twice the display resolution. The settings panel was framed during capture. All three PNGs are unedited. See [the image manifest](manifest.json) for dimensions and SHA-256 digests.
