// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

export type Metric = "due" | "done" | "new" | "lapses" | "seconds" | "recall" | "memorized";
export type Bands = Record<"mean" | "p1" | "p5" | "p50" | "p95" | "p99", number>;
type Day<T> = { day: number } & Record<Metric, T>;

export interface Forecast {
    days: number;
    paths: number;
    // Recall is null on days without reviews.
    daily: Day<Bands | null>[];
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

/**
 * Daily counts add up, except reviews due: they include the previous days'
 * backlog, so a waiting card would count once per day. Recall is averaged and
 * memorized cards are compared.
 */
export function summaryKind(metric: Metric): "total" | "average" | "change" | "backlog" {
    switch (metric) {
        case "due":
            return "backlog";
        case "recall":
            return "average";
        case "memorized":
            return "change";
        default:
            return "total";
    }
}

/** Summarize one path, weighting recall by that day's number of reviews. */
function summarize(
    metric: Metric,
    values: (number | null | undefined)[],
    reviews: (number | null | undefined)[],
): number | undefined {
    const known = values.flatMap((value, index) => value == null ? [] : [{ value, weight: reviews[index] ?? 0 }]);
    if (!known.length) {
        return undefined;
    }
    switch (summaryKind(metric)) {
        case "average": {
            const weight = known.reduce((sum, day) => sum + day.weight, 0);
            return weight
                ? known.reduce((sum, day) => sum + day.value * day.weight, 0) / weight
                : undefined;
        }
        case "change":
            return known[known.length - 1].value - known[0].value;
        case "backlog": {
            const last = known[known.length - 1];
            return last.value - last.weight;
        }
        case "total":
            return known.reduce((sum, day) => sum + day.value, 0);
    }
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
    const points: WorkloadPoint[] = [];
    let summary: number | undefined;
    let range: [number, number] | undefined;
    if (result.scenario_daily) {
        const rows = result.scenario_daily;
        for (const row of rows) {
            const values = row[metric];
            const center = values[middle];
            if (center == null) {
                continue;
            }
            const samples = values.flatMap((value) => value === null ? [] : [value * scale]);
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
        const summaries = Array.from({ length: result.paths }, (_, path) =>
            summarize(
                metric,
                rows.map((row) => row[metric][path]),
                rows.map((row) => row.done?.[path]),
            ));
        const known = summaries.flatMap((value) => value === undefined ? [] : [value * scale]);
        summary = summaries[middle] === undefined ? undefined : summaries[middle] * scale;
        if (!result.partial && known.length) {
            range = [Math.min(...known), Math.max(...known)];
        }
    } else {
        for (const row of result.daily) {
            const bands = row[metric];
            if (!bands) {
                continue;
            }
            const [low, high] = result.paths === 3 ? estimatedRange(bands) : [bands.p5, bands.p95];
            points.push({
                day: row.day,
                center: bands.mean * scale,
                ranges: [[low * scale, high * scale]],
                samples: [],
                median: result.paths === 3 ? undefined : bands.p50 * scale,
            });
        }
        const mean = summarize(
            metric,
            result.daily.map((row) => row[metric]?.mean),
            result.daily.map((row) => row.done?.mean),
        );
        summary = mean === undefined ? undefined : mean * scale;
    }
    return { points, summary, range };
}

/** Index of the point closest to a day. Days without reviews have no recall. */
export function nearestPoint(points: WorkloadPoint[], day: number): number {
    let nearest = 0;
    points.forEach((point, index) => {
        if (Math.abs(point.day - day) < Math.abs(points[nearest].day - day)) {
            nearest = index;
        }
    });
    return nearest;
}
