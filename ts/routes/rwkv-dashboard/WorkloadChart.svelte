<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import * as tr from "@generated/ftl";
    import { area, line, pointer, scaleLinear } from "d3";
    import { nearestPoint, type WorkloadPoint } from "./workload";

    export let points: WorkloadPoint[];
    export let days: number;
    export let day: number;
    export let label: string;
    // Counts start at zero. Levels zoom in on their range so changes stay visible.
    export let level = false;
    export let percent = false;

    const bottom = 216;
    const left = 56;
    let width = 600;
    $: right = Math.max(left + 1, width - 18);
    $: x = scaleLinear([0, days - 1], [left, right]);
    $: ticks = x
        .ticks(Math.max(2, Math.floor((right - left) / 54)))
        .filter(Number.isInteger);
    $: values = points.flatMap((p) => [p.center, ...(p.ranges[0] ?? []), ...p.samples]);
    $: y = scaleLinear(domain(values, level, percent), [bottom, 12]).nice(4);
    $: percentTick = y.tickFormat(4, "%");
    $: center = line<WorkloadPoint>()
        .x((p) => x(p.day))
        .y((p) => y(p.center));
    $: bands = Array.from(
        { length: Math.max(...points.map((p) => p.ranges.length)) },
        (_, i) =>
            area<WorkloadPoint>()
                .defined((p) => !!p.ranges[i])
                .x((p) => x(p.day))
                .y0((p) => y(p.ranges[i][0]))
                .y1((p) => y(p.ranges[i][1]))(points),
    );
    $: point = points[nearestPoint(points, day)];

    function domain(
        values: number[],
        level: boolean,
        percent: boolean,
    ): [number, number] {
        const maximum = Math.max(...values);
        if (!level) {
            return [0, Math.max(1, maximum)];
        }
        const minimum = Math.min(...values);
        if (minimum < maximum) {
            return [minimum, maximum];
        }
        // A flat line still needs an axis with some height.
        const margin = percent ? 0.01 : 1;
        return [
            Math.max(0, minimum - margin),
            percent ? Math.min(1, maximum + margin) : maximum + margin,
        ];
    }

    function select(event: PointerEvent): void {
        day = points[nearestPoint(points, x.invert(pointer(event)[0]))].day;
    }
</script>

<div bind:clientWidth={width}>
    <svg
        {width}
        height={bottom + 34}
        role="img"
        aria-label={label}
        on:pointermove={select}
        on:pointerup={select}
    >
        {#each y.ticks(4) as tick}
            <line x1={left} x2={right} y1={y(tick)} y2={y(tick)} />
            <text x={left - 8} y={y(tick) + 4} text-anchor="end">
                {percent ? percentTick(tick) : tick.toLocaleString()}
            </text>
        {/each}
        {#each ticks as tick}
            <text
                x={x(tick)}
                y={bottom + 22}
                text-anchor={tick === 0 ? "start" : "middle"}
            >
                {tick === 0 ? tr.statisticsTodayTitle() : "+" + tick}
            </text>
        {/each}
        {#each bands as band}
            <path d={band} opacity="0.22" fill="var(--rwkv-blue)" />
        {/each}
        {#each points as p}
            {#if p.samples.length && !p.ranges.length}
                {#each p.samples as value}
                    <circle cx={x(p.day)} cy={y(value)} r="2" opacity="0.55" />
                {/each}
            {/if}
        {/each}
        {#if point.median !== undefined}
            <path
                class="median"
                d={line<WorkloadPoint>()
                    .x((p) => x(p.day))
                    .y((p) => y(p.median!))(points)}
            />
        {/if}
        <path class="center" d={center(points)} />
        <line class="guide" x1={x(point.day)} x2={x(point.day)} y1="12" y2={bottom} />
        <circle cx={x(point.day)} cy={y(point.center)} r="4" />
    </svg>
</div>

<style>
    svg {
        display: block;
        color: var(--fg-subtle);
        touch-action: pan-y;
        user-select: none;
    }
    text {
        font-size: 0.8rem;
        fill: currentColor;
    }
    line {
        stroke: var(--border-subtle);
    }
    .guide {
        stroke: currentColor;
        opacity: 0.55;
    }
    circle {
        fill: var(--rwkv-blue);
    }
    .center,
    .median {
        fill: none;
        stroke: var(--rwkv-blue);
        stroke-width: 2.5;
        stroke-linejoin: round;
    }
    .median {
        stroke-dasharray: 4 3;
        stroke-width: 1.5;
    }
</style>
