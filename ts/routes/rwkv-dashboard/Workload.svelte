<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import type { DeckNameId } from "@generated/anki/decks_pb";
    import { getCurrentDeck, getDeckNames } from "@generated/backend";
    import * as tr from "@generated/ftl";
    import { onMount } from "svelte";
    import { bridgeCommand } from "@tslib/bridgecommand";
    import { type Metric, projectWorkload, type WorkloadUpdate } from "./workload";
    import WorkloadChart from "./WorkloadChart.svelte";

    export let workload: WorkloadUpdate;
    export let busy: boolean;

    const metrics: Record<Metric, string> = {
        done: tr.statisticsRwkvDone(),
        due: tr.statisticsRwkvDue(),
        new: tr.schedulingNewCards(),
        lapses: tr.schedulingLapses(),
        seconds: tr.statisticsRwkvMinutes(),
    };
    let decks: DeckNameId[] = [];
    let deck = "";
    let loadingDecks = true;
    let search = "";
    let days = 7;
    let paths = 3;
    let metric: Metric = "done";
    let selected = 0;
    $: running = workload.phase === "running";
    $: result = workload.result;
    $: projection = result && projectWorkload(result, metric);
    $: point = projection?.points[selected];
    $: instant = !!result?.scenario_daily;
    $: curveRange =
        result?.paths === 3
            ? tr.statisticsRwkvEstimate()
            : tr.statisticsRwkvPercentiles();
    $: format = new Intl.NumberFormat(undefined, {
        maximumFractionDigits: metric === "seconds" ? 1 : 0,
    });

    onMount(async () => {
        try {
            const [names, current] = await Promise.all([
                getDeckNames(
                    { skipEmptyDefault: false, includeFiltered: false },
                    { alertOnError: false },
                ),
                getCurrentDeck({}, { alertOnError: false }),
            ]);
            decks = names.entries;
            deck = decks.find((entry) => entry.id === current.id)?.id.toString() ?? "";
        } catch (error) {
            workload = { phase: "failed", error: String(error) };
        } finally {
            loadingDecks = false;
        }
    });

    function run(): void {
        selected = 0;
        workload = { phase: "running" };
        bridgeCommand(`rwkv:workload:${days}:${paths}:${deck}:${search.trim()}`);
    }

    function reset(): void {
        workload = { phase: "idle" };
    }
</script>

<form on:submit|preventDefault={run} on:input={reset}>
    <select
        class="deck"
        aria-label={tr.decksDeck()}
        bind:value={deck}
        disabled={loadingDecks || running}
    >
        <option value="">{tr.exportingAllDecks()}</option>
        {#each decks as entry}
            <option value={entry.id.toString()}>{entry.name}</option>
        {/each}
    </select>
    <input
        type="search"
        bind:value={search}
        disabled={running}
        aria-label={tr.actionsSearch()}
        placeholder={tr.actionsSearch()}
    />
    <label>
        {tr.statisticsRwkvHorizon()}
        <select bind:value={days} disabled={running}>
            {#each [7, 14, 30, 60, 90, 180, 365] as choice}
                <option value={choice}>{choice}</option>
            {/each}
        </select>
    </label>
    <label>
        {tr.statisticsRwkvPaths()}
        <select bind:value={paths} disabled={running}>
            {#each [3, 5, 7] as choice}
                <option value={choice}>{choice}</option>
            {/each}
        </select>
    </label>
    {#if running}
        <button type="button" on:click={() => bridgeCommand("rwkv:cancel")}>
            {tr.actionsCancel()}
        </button>
    {:else}
        <button type="submit" disabled={busy || loadingDecks}>
            {tr.statisticsRwkvProject()}
        </button>
    {/if}
</form>

{#if running}
    <div class="row" role="status">
        {result?.partial ? tr.statisticsRwkvPartial() : tr.statisticsRwkvProjecting()}
        <progress
            value={workload.total ? workload.current : undefined}
            max={workload.total || 1}
        ></progress>
        {#if workload.total}
            {Math.round((100 * (workload.current ?? 0)) / workload.total)}%
        {/if}
    </div>
{:else if workload.phase === "failed" || workload.phase === "missing"}
    <p role="alert">{workload.error || tr.statisticsRwkvProjectionFailed()}</p>
{/if}

{#if result && projection && point}
    <div class="row">
        <select aria-label={tr.statisticsRwkvWorkload()} bind:value={metric}>
            {#each Object.entries(metrics) as [key, title]}
                <option value={key}>{title}</option>
            {/each}
        </select>
        {#if !result.partial}
            <span class="total">
                {metric === "due"
                    ? tr.statisticsRwkvBacklog({ days: result.days })
                    : tr.statisticsRwkvTotal({ days: result.days })} ·
                <b>{format.format(projection.total)}</b>
                {#if projection.range}
                    ({format.format(projection.range[0])}–{format.format(
                        projection.range[1],
                    )})
                {/if}
            </span>
        {/if}
    </div>
    <WorkloadChart
        points={projection.points}
        days={result.days}
        label={metrics[metric]}
        bind:selected
    />
    <div class="row">
        <button
            aria-label={tr.statisticsRwkvPrevious()}
            disabled={!selected}
            on:click={() => selected--}
        >
            ‹
        </button>
        <b>{tr.statisticsInDaysSingle({ days: point.day })}</b>
        <button
            aria-label={tr.statisticsRwkvNext()}
            disabled={selected === projection.points.length - 1}
            on:click={() => selected++}
        >
            ›
        </button>
        <span class="center">
            {instant ? tr.statisticsRwkvCentral() : tr.statisticsRwkvMean()}
            <b>{format.format(point.center)}</b>
        </span>
        {#if point.ranges.length}
            <span>
                {instant ? tr.statisticsRwkvRange() : curveRange}
                <b>
                    {format.format(point.ranges[0][0])}–{format.format(
                        point.ranges[0][1],
                    )}
                </b>
            </span>
        {/if}
    </div>
    <p>
        {instant ? tr.statisticsRwkvInstantHelp() : tr.statisticsRwkvCurveHelp()}
        {#if result.scenario_calibration}
            {tr.statisticsRwkvInsufficient()}
        {/if}
    </p>
{:else if result && !result.partial}
    <p role="status">{tr.statisticsRwkvNoCards()}</p>
{:else if !running}
    <p>{tr.statisticsRwkvProjectionHelp()}</p>
{/if}

<style>
    form,
    .row {
        display: flex;
        flex-wrap: wrap;
        gap: 0.7rem;
        align-items: center;
        margin-bottom: 1rem;
    }
    input,
    progress {
        flex: 1;
        min-width: 8rem;
    }
    .deck {
        flex: 1 1 12rem;
        min-width: 0;
        max-width: 100%;
    }
    input {
        color: var(--fg);
        background: var(--canvas-inset);
        padding: 0.35rem 0.5rem;
        border: 1px solid var(--border);
        border-radius: 0.3rem;
    }
    .total {
        margin-inline-start: auto;
    }
    b {
        font-size: 1.05rem;
    }
    .center {
        color: var(--rwkv-blue);
    }
    p {
        color: var(--fg-subtle);
        line-height: 1.5;
    }
    [role="alert"] {
        color: var(--rwkv-negative);
        overflow-wrap: anywhere;
    }
</style>
