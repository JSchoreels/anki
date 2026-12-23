// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

export type Metric = "due" | "done" | "new" | "lapses" | "seconds";
export type Bands = Record<"mean" | "p1" | "p5" | "p50" | "p95" | "p99", number>;
type Day<T> = { day: number } & Record<Metric, T>;

export interface Forecast {
    days: number;
    paths: number;
    daily: Day<Bands>[];
    scenario_daily?: Day<(number | null)[]>[];
    scenario_calibration?: "insufficient_history";
    partial?: boolean;
}

export interface WorkloadUpdate {
    phase: "idle" | "running" | "complete" | "failed" | "missing";
    current?: number;
    total?: number;
    error?: string;
    result?: Forecast;
}

export interface WorkloadPoint {
    day: number;
    center: number;
    // Sorted bounds for the shaded bands, outermost first.
    ranges: [number, number][];
    samples: number[];
    median?: number;
}

// Match Search Stats Extended's three-path estimate. Undo linear percentile
// interpolation to recover the extremes, then clip mean ± sample SD to them.
function estimatedRange(bands: Bands): [number, number] {
    const { p1, p50, p99, mean } = bands;
    const min = Math.max(0, (p1 - 0.02 * p50) / 0.98);
    const max = Math.max(min, (p99 - 0.02 * p50) / 0.98);
    const sd = Math.hypot(min - mean, p50 - mean, max - mean) / Math.SQRT2;
    return [Math.max(min, mean - sd), Math.min(max, mean + sd)];
}

export function projectWorkload(result: Forecast, metric: Metric) {
    const scale = metric === "seconds" ? 1 / 60 : 1;
    const middle = (result.paths - 1) / 2;
    // Reviews due include the previous days' backlog, so adding up the days
    // would count a waiting card once per day. Report what is left instead.
    const backlog = metric === "due";
    const totals = Array<number>(result.paths).fill(0);
    const points: WorkloadPoint[] = [];
    let total = 0;
    if (result.scenario_daily) {
        for (const row of result.scenario_daily) {
            const values = row[metric];
            const center = values[middle];
            if (backlog) {
                totals.fill(0);
            }
            if (center == null) {
                continue;
            }
            const samples: number[] = [];
            values.forEach((value, index) => {
                if (value !== null) {
                    samples.push(value * scale);
                    totals[index] += value * scale - (backlog ? row.done[index] ?? 0 : 0);
                }
            });
            // Rank within a day only. The central scenario need not be the
            // median, and a different path may be the busiest each day.
            const ranges: [number, number][] = [];
            if (samples.length === result.paths) {
                samples.sort((a, b) => a - b);
                for (let i = 0; i < middle; i++) {
                    ranges.push([samples[i], samples[samples.length - 1 - i]]);
                }
            }
            points.push({ day: row.day, center: center * scale, ranges, samples });
        }
        total = totals[middle];
    } else {
        for (const row of result.daily) {
            const bands = row[metric];
            const [low, high] = result.paths === 3 ? estimatedRange(bands) : [bands.p5, bands.p95];
            const center = bands.mean * scale;
            total = backlog ? center - row.done.mean : total + center;
            points.push({
                day: row.day,
                center,
                ranges: [[low * scale, high * scale]],
                samples: [],
                median: result.paths === 3 ? undefined : bands.p50 * scale,
            });
        }
    }
    const range = result.scenario_daily && !result.partial
        ? [Math.min(...totals), Math.max(...totals)]
        : undefined;
    return { points, total, range };
}
