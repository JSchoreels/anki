<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import * as tr from "@generated/ftl";
    import { bridgeCommand } from "@tslib/bridgecommand";
    import Chart from "./Chart.svelte";
    import { type ChartKind, recallDifference } from "./chart";
    import {
        type Bin,
        calibrationGroups,
        calibrationPoints,
        type Comparison,
        dailyPoints,
        type Day,
        formatDay,
        score,
        total,
        umPoints,
    } from "./metrics";

    export let kind: ChartKind;
    export let daily: Day[];
    export let comparison: Comparison;
    export let reviewWindow: number;

    let filtered = true;
    let gapOnly = false;
    let rolling = reviewWindow > 0;
    let reviews = reviewWindow || 1000;
    let selected = 0;

    const percent = new Intl.NumberFormat(undefined, {
        style: "percent",
        minimumFractionDigits: 1,
        maximumFractionDigits: 1,
    });
    const signed = new Intl.NumberFormat(undefined, {
        signDisplay: "exceptZero",
        maximumFractionDigits: 1,
        minimumFractionDigits: 1,
    });
    const unit = tr.statisticsRwkvPoints();
    function delta(value: number | null): string {
        return value === null ? "—" : signed.format(value) + " " + unit;
    }
    function calibrationLabel(bin: Bin): string {
        return (
            percent.format(bin.first) +
            " → " +
            percent.format(bin.second) +
            " (" +
            bin.count.toLocaleString() +
            ")"
        );
    }
    function modelScore(data: Comparison, model: "rwkv" | "fsrs", um: boolean): string {
        if (um) {
            return score(data.um, (bin) =>
                model === "rwkv" ? bin.first : bin.second,
            ).toLocaleString(undefined, {
                minimumFractionDigits: 4,
                maximumFractionDigits: 4,
            });
        }
        return percent.format(score(data[model], (bin) => bin.first - bin.second));
    }

    $: valid = Number.isSafeInteger(reviews) && reviews >= 1 && reviews <= 9999999999;
    $: if ((!rolling || valid) && reviewWindow !== (rolling ? reviews : 0)) {
        reviewWindow = rolling ? reviews : 0;
        bridgeCommand("rwkv:window:" + reviewWindow);
    }
    $: bins = comparison.um.filter((bin) => !filtered || bin.count >= 200);
    $: count = total(comparison.um);
    $: groups = calibrationGroups(comparison);
    $: points = {
        daily: dailyPoints(daily),
        um: umPoints(bins),
        calibration: calibrationPoints(groups),
    }[kind];
    $: labels = {
        daily: ["", ""],
        um: [tr.statisticsRwkvDisagreement(), tr.statisticsRwkvError()],
        calibration: [tr.statisticsRwkvProbability(), tr.statisticsRwkvRecall()],
    }[kind];
    // Filling in forecasts asynchronously must not move the selected date.
    $: pointCount = points.length;
    $: selected =
        kind === "um"
            ? bins.reduce(
                  (best, bin, index) => (bin.count > bins[best].count ? index : best),
                  0,
              )
            : Math.max(0, pointCount - 1);
    $: row = daily[selected];
    $: point = points[selected];
    $: gap = point ? recallDifference(point) : null;
    $: group = groups[selected];
</script>

{#if kind === "daily"}
    <div class="controls">
        <label>
            <input type="radio" bind:group={rolling} value={false} />
            {tr.statisticsRwkvByDay()}
        </label>
        <label>
            <input type="radio" bind:group={rolling} value={true} />
            {tr.statisticsRwkvLast()}
        </label>
        <input
            type="number"
            min="1"
            max="9999999999"
            step="1"
            aria-label={tr.statisticsRwkvWindow()}
            aria-invalid={!valid}
            bind:value={reviews}
            on:focus={() => (rolling = true)}
        />
        {tr.statisticsRwkvReviews()}
        <label class="end">
            <input type="checkbox" bind:checked={gapOnly} />
            {tr.statisticsRwkvOnly()}
        </label>
    </div>
    {#if rolling && !valid}
        <p role="alert">{tr.statisticsRwkvInvalid()}</p>
    {/if}
{:else if count}
    <div class="row-info">
        <b>{tr.statisticsRwkvPaired({ count })}</b>
        <span class="end">{tr.statisticsRwkvLower()}</span>
    </div>
    <div class="legend">
        {#each ["rwkv", "fsrs"] as model}
            <span class:gold={model === "fsrs"} class="key">{model.toUpperCase()}</span>
            <b>
                {kind === "calibration" ? "RMSE " : ""}{modelScore(
                    comparison,
                    model === "rwkv" ? "rwkv" : "fsrs",
                    kind === "um",
                )}
            </b>
        {/each}
        {#if kind === "calibration"}
            <span class="key ideal">{tr.statisticsRwkvIdeal()}</span>
        {:else}
            <span class="key volume">{tr.statisticsRwkvReviews()}</span>
        {/if}
    </div>
{/if}

{#if !points.length}
    <p class="empty">
        {#if kind === "daily"}
            {tr.statisticsRwkvNoDays()}
        {:else}
            {count ? tr.statisticsRwkvAllHidden() : tr.statisticsRwkvNoPairs()}
        {/if}
    </p>
{:else}
    <div class="row-info" class:detail={kind !== "daily"}>
        <div class="arrows">
            <button
                disabled={selected <= 0}
                aria-label={tr.statisticsRwkvPrevious()}
                on:click={() => selected--}
            >
                ‹
            </button>
            <button
                disabled={selected >= points.length - 1}
                aria-label={tr.statisticsRwkvNext()}
                on:click={() => selected++}
            >
                ›
            </button>
        </div>
        {#if kind === "daily"}
            <b>
                {row.start !== row.date ? formatDay(row.start) + " – " : ""}{formatDay(
                    row.date,
                )}
            </b>
            <span>
                {row.count
                    ? tr.statisticsReviews({ reviews: row.count })
                    : tr.statisticsRwkvSkipped()}
            </span>
            {#if !row.count && row.predictions}
                <span>· {tr.statisticsRwkvSimulated({ count: row.predictions })}</span>
            {:else if row.count !== row.predictions}
                <span>
                    · {tr.statisticsRwkvPredictions({ count: row.predictions })}
                </span>
            {/if}
        {:else if kind === "calibration"}
            <span class="key">RWKV</span>
            <b>{group.rwkv ? calibrationLabel(group.rwkv) : "—"}</b>
            <span class="key gold">FSRS</span>
            <b>{group.fsrs ? calibrationLabel(group.fsrs) : "—"}</b>
        {:else}
            <b>
                {delta(point.x)} · {tr.statisticsReviews({
                    reviews: bins[selected].count,
                })}
            </b>
            <span class="key">RWKV</span>
            <b>{delta(point.first)}</b>
            <span class="key gold">FSRS</span>
            <b>{delta(point.second)}</b>
        {/if}
    </div>
    {#if kind === "daily"}
        <div class="values">
            {#if !gapOnly}
                <div>
                    <span class="key">{tr.statisticsRwkvRecall()}</span>
                    <b>
                        {row.count ? percent.format(row.remembered / row.count) : "—"}
                    </b>
                </div>
                <div>
                    <span class="key prediction">{tr.statisticsRwkvPredicted()}</span>
                    <b>{row.forecast === null ? "—" : percent.format(row.forecast)}</b>
                </div>
            {/if}
            <div>
                <span class="key gap">{tr.statisticsRwkvGap()}</span>
                <b
                    class:positive={gap !== null && gap > 0}
                    class:negative={gap !== null && gap < 0}
                >
                    {delta(gap)}
                </b>
            </div>
        </div>
        {#if !daily.some((item) => item.predictions)}
            <p>{tr.statisticsRwkvNoPredictions()}</p>
        {/if}
    {/if}
    <Chart
        {kind}
        {points}
        {selected}
        gapOnly={gapOnly && kind === "daily"}
        xLabel={labels[0]}
        yLabel={labels[1]}
        pointUnit={unit}
        onSelect={(index) => (selected = index)}
    />
    {#if kind === "daily" && !gapOnly && daily.some((item) => !item.count)}
        <div class="legend detail">
            <span class="key skipped">{tr.statisticsRwkvSkipped()}</span>
            {#if daily.some((item) => item.pending)}
                <span role="status">{tr.statisticsRwkvSimulating()}</span>
            {/if}
        </div>
    {/if}
{/if}
{#if kind === "um" && count}
    <div class="controls filter">
        <label>
            <input type="checkbox" bind:checked={filtered} />
            {tr.statisticsRwkvFilter()}
        </label>
        <span class="end">
            {tr.statisticsRwkvHidden({ count: count - total(bins) })}
        </span>
    </div>
{/if}

<style>
    .row-info,
    .legend,
    .controls,
    label,
    .key,
    .values,
    .arrows {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.55rem;
    }
    .controls {
        padding-bottom: 0.95rem;
        border-bottom: 1px solid var(--border-subtle);
    }
    .filter {
        border: 0;
        border-top: 1px solid var(--border-subtle);
        margin-top: 1rem;
        padding: 1rem 0 0;
    }
    .controls label:first-child {
        margin-inline-end: 1rem;
    }
    label {
        cursor: pointer;
        margin-bottom: 0;
    }
    input {
        accent-color: var(--rwkv-blue);
    }
    input[type="number"] {
        background: var(--canvas-inset);
        border: 1px solid var(--border);
        padding: 0.2rem 0.45rem;
        border-radius: 0.3rem;
        width: 6rem;
    }
    .end {
        margin-inline-start: auto;
    }
    .row-info,
    .legend,
    .values,
    .filter span,
    .empty {
        color: var(--fg-subtle);
        font-size: 0.93rem;
    }
    .row-info {
        margin: 0.8rem 0;
    }
    .row-info:first-child {
        margin-top: 0;
    }
    .detail {
        justify-content: center;
        margin: 1rem 0;
    }
    .legend {
        gap: 0.65rem;
    }
    .legend b {
        font-size: 1.08rem;
        margin-inline-end: 0.9rem;
    }
    .arrows {
        gap: 0.2rem;
    }
    .arrows button {
        font-size: 1.35rem;
        padding: 0 0.45rem;
        line-height: 1.2;
    }
    b {
        color: var(--fg);
        font-weight: 600;
    }
    .key::before {
        content: "";
        width: 1.25rem;
        border-top: 3px solid var(--rwkv-blue);
    }
    .gold::before {
        border-color: var(--rwkv-gold);
    }
    .prediction::before {
        border-color: var(--rwkv-prediction);
    }
    .skipped::before {
        border-top-style: dotted;
    }
    .ideal::before {
        border-top-style: dashed;
        border-top-width: 2px;
    }
    .ideal::before,
    .volume::before {
        border-color: var(--fg-subtle);
    }
    .volume::before {
        border-top-width: 0.75rem;
        width: 0.8rem;
        opacity: 0.55;
    }
    .gap::before {
        width: 0.5rem;
        border: 0;
        height: 0.5rem;
        margin-inline-end: 0.5rem;
        background: var(--rwkv-negative);
        box-shadow: 0.5rem -0.3rem var(--rwkv-positive);
    }
    .values {
        margin: 1.25rem 0 0.6rem;
    }
    .values > div {
        flex: 1;
    }
    .values > div + div {
        padding-inline-start: 1.3rem;
        border-inline-start: 1px solid var(--border-subtle);
    }
    .values b {
        display: block;
        font-size: 1.75rem;
        line-height: 1.3;
    }
    .positive {
        color: var(--rwkv-positive);
    }
    .negative,
    [role="alert"] {
        color: var(--rwkv-negative);
    }
    .empty {
        margin: 5rem auto;
        text-align: center;
    }
</style>
