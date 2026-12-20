<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import {
        axisTicks,
        type ChartKind,
        chartXDomain,
        chartYDomain,
        dailyTickIndices,
        differenceDomain,
        linearScale,
        nearestPointIndex,
        type Point,
        recallDifference,
        segmentPath,
        seriesSegments,
    } from "./chart";

    export let kind: ChartKind;
    export let points: Point[];
    export let selected: number;
    export let gapOnly = false;
    export let xLabel = "";
    export let yLabel = "";
    export let pointUnit = "pt";
    export let onSelect: (index: number) => void = () => {};

    let width = 600;
    let svg: SVGSVGElement;
    const height = 274;
    const top = 14;
    const bottom = 242;
    const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });

    $: left = width < 400 ? 52 : 60;
    $: right = Math.max(left + 1, width - 18);
    $: plotWidth = right - left;
    $: xDomain = chartXDomain(points, kind);
    $: yDomain = chartYDomain(points, kind);
    $: x = linearScale(xDomain, [left, right]);
    $: y = linearScale(yDomain, [kind === "daily" ? 147 : bottom, top]);
    $: deltaTop = gapOnly ? top : 181;
    $: deltaDomain = differenceDomain(points);
    $: deltaY = linearScale(deltaDomain, [bottom, deltaTop]);
    $: zero = kind === "daily" ? deltaY(0) : y(0);
    $: firstSegments = seriesSegments(points, "first", kind, x, y);
    $: secondSegments = seriesSegments(points, "second", kind, x, y);
    $: rateTicks = axisTicks(yDomain);
    $: deltaTicks = axisTicks(deltaDomain, gapOnly ? 4 : 2);
    $: xTicks =
        kind === "daily"
            ? dailyTickIndices(points.length, plotWidth).map((index) => ({
                  value: points[index].x,
                  label: points[index].label ?? number.format(points[index].x),
              }))
            : axisTicks(xDomain, width < 400 ? 2 : 4).map((value) => ({
                  value,
                  label: number.format(value) + (kind === "calibration" ? "%" : ""),
              }));
    $: selectedPoint = points[selected];
    $: barWidth = Math.min(20, (plotWidth / Math.max(points.length, 1)) * 0.6);
    $: maxVolume = Math.max(1, ...points.map((point) => point.volume ?? 0));

    function anchor(index: number, length: number): string {
        if (length === 1) {
            return "middle";
        }
        if (index === 0) {
            return "start";
        }
        return index === length - 1 ? "end" : "middle";
    }

    function select(event: PointerEvent): void {
        if (!points.length) {
            return;
        }
        const bounds = svg.getBoundingClientRect();
        const coordinate = linearScale(
            [left, right],
            xDomain,
        )(event.clientX - bounds.left);
        const index = nearestPointIndex(points, coordinate);
        if (index >= 0 && index !== selected) {
            onSelect(index);
        }
    }
</script>

<div class="chart" bind:clientWidth={width}>
    {#if yLabel}<div class="y-label">{yLabel}</div>{/if}
    <svg
        bind:this={svg}
        class:daily={kind === "daily"}
        {width}
        {height}
        role="img"
        aria-label={[yLabel, xLabel].filter(Boolean).join(" · ")}
        on:pointermove={select}
        on:pointerup={select}
    >
        {#if kind !== "daily" || !gapOnly}
            {#each rateTicks as value}
                <line
                    class:baseline={value === 0}
                    x1={left}
                    x2={right}
                    y1={y(value)}
                    y2={y(value)}
                />
                <text x={left - 8} y={y(value) + 4} text-anchor="end">
                    {number.format(value)}{kind === "um" ? "" : "%"}
                </text>
            {/each}
        {/if}
        {#if kind === "daily"}
            {#each deltaTicks as value}
                <line
                    class:baseline={value === 0}
                    x1={left}
                    x2={right}
                    y1={deltaY(value)}
                    y2={deltaY(value)}
                />
                <text x={left - 8} y={deltaY(value) + 4} text-anchor="end">
                    {value > 0 ? "+" : ""}{number.format(value)}
                    {value === 0 ? "" : pointUnit}
                </text>
            {/each}
            {#each points as point}
                {@const difference = recallDifference(point)}
                {#if difference !== null && difference !== 0}
                    <rect
                        class="difference"
                        class:positive={difference > 0}
                        x={x(point.x) - barWidth / 2}
                        y={Math.min(zero, deltaY(difference))}
                        width={barWidth}
                        height={Math.max(0.5, Math.abs(deltaY(difference) - zero))}
                        rx="1"
                    />
                {/if}
            {/each}
        {:else}
            {#each xTicks as tick}
                <line x1={x(tick.value)} x2={x(tick.value)} y1={top} y2={bottom} />
            {/each}
            {#if kind === "calibration"}
                <line class="ideal" x1={x(0)} x2={x(100)} y1={y(0)} y2={y(100)} />
            {:else}
                {#each points as point}
                    {@const volumeHeight =
                        (Math.max(0, point.volume ?? 0) / maxVolume) * 36}
                    <rect
                        class="volume"
                        x={x(point.x) - barWidth / 2}
                        y={bottom - volumeHeight}
                        width={barWidth}
                        height={volumeHeight}
                        rx="1"
                    />
                {/each}
            {/if}
        {/if}

        {#if selectedPoint && kind === "calibration"}
            {#if selectedPoint.first !== null}
                <circle
                    class="isolated first"
                    cx={x(selectedPoint.x)}
                    cy={y(selectedPoint.first)}
                    r="4"
                />
            {/if}
            {#if selectedPoint.second !== null}
                <circle
                    class="isolated second"
                    cx={x(selectedPoint.secondX ?? selectedPoint.x)}
                    cy={y(selectedPoint.second)}
                    r="4"
                />
            {/if}
        {:else if selectedPoint}
            <rect
                class="selection"
                x={Math.max(left, x(selectedPoint.x) - Math.max(barWidth / 2, 6))}
                y={top}
                width={Math.min(
                    Math.max(barWidth, 12),
                    right -
                        Math.max(left, x(selectedPoint.x) - Math.max(barWidth / 2, 6)),
                )}
                height={bottom - top}
                rx="2"
            />
            <line
                class="selection-line"
                x1={x(selectedPoint.x)}
                x2={x(selectedPoint.x)}
                y1={top}
                y2={bottom}
            />
        {/if}

        {#if kind !== "daily" || !gapOnly}
            {#each secondSegments as segment}
                {#if segment.length > 1}
                    <path class="series second" d={segmentPath(segment)} />
                {:else if segment.length}
                    <circle
                        class="isolated second"
                        cx={segment[0].x}
                        cy={segment[0].y}
                        r="2.5"
                    />
                {/if}
            {/each}
            {#each firstSegments as segment, index}
                {#if kind === "daily" && index > 0}
                    {@const previous = firstSegments[index - 1]}
                    <path
                        class="series first dotted"
                        d={segmentPath([previous[previous.length - 1], segment[0]])}
                    />
                {/if}
                {#if segment.length > 1}
                    <path class="series first" d={segmentPath(segment)} />
                {:else if segment.length}
                    <circle
                        class="isolated first"
                        cx={segment[0].x}
                        cy={segment[0].y}
                        r="2.5"
                    />
                {/if}
            {/each}
        {/if}
        {#each xTicks as tick, index}
            <text
                x={x(tick.value)}
                y={bottom + 24}
                text-anchor={anchor(index, xTicks.length)}
            >
                {tick.label}
            </text>
        {/each}
    </svg>
    {#if xLabel}<div class="x-label">{xLabel}</div>{/if}
</div>

<style>
    .chart {
        width: 100%;
        min-width: 0;
        color: var(--fg-subtle);
        user-select: none;
    }

    svg {
        display: block;
        max-width: 100%;
        overflow: visible;
        touch-action: pan-y;
    }

    text,
    .x-label,
    .y-label {
        font-size: 0.8rem;
        fill: currentColor;
    }

    .x-label {
        text-align: center;
        margin-top: 0.1rem;
        overflow-wrap: anywhere;
    }

    .y-label {
        margin-bottom: 0.2rem;
    }

    line {
        stroke: var(--border-subtle);
        stroke-width: 1;
    }

    .baseline {
        stroke: currentColor;
        opacity: 0.6;
    }

    .ideal {
        stroke: currentColor;
        stroke-dasharray: 5 5;
    }

    .selection {
        fill: currentColor;
        opacity: 0.07;
    }

    .selection-line {
        stroke: currentColor;
        opacity: 0.3;
    }

    .series {
        fill: none;
        stroke-width: 2.3;
        stroke-linejoin: round;
        stroke-linecap: round;
    }

    .series.first {
        stroke: var(--rwkv-blue);
    }

    .series.second {
        stroke: var(--rwkv-gold);
    }

    .dotted {
        stroke-dasharray: 0.5 5;
    }

    .isolated.first {
        fill: var(--rwkv-blue);
    }

    .isolated.second {
        fill: var(--rwkv-gold);
    }

    .daily .series.second {
        stroke: var(--rwkv-prediction);
    }

    .daily .isolated.second {
        fill: var(--rwkv-prediction);
    }

    .difference {
        fill: var(--rwkv-negative);
        opacity: 0.9;
    }

    .difference.positive {
        fill: var(--rwkv-positive);
    }

    .volume {
        fill: currentColor;
        opacity: 0.3;
    }
</style>
