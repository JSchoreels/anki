// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import { expect, test } from "vitest";
import { projectWorkload } from "./workload";

function day<T>(day: number, value: T) {
    return { day, done: value, due: value, new: value, lapses: value, seconds: value };
}

test("Instant ranks each day for shading but sums each path before taking the total range", () => {
    const scenario_daily = [day(0, [8, 3, 10, 4, 6]), day(1, [1, 7, 2, 8, 9])];
    const result = projectWorkload({ paths: 5, days: 2, daily: [], scenario_daily }, "done");
    expect(result.points[0].center).toBe(10);
    expect(result.points[0].ranges).toEqual([[3, 10], [4, 8]]);
    expect(result.total).toBe(12);
    expect(result.range).toEqual([9, 15]);
});

test("incomplete Instant days show only available values in minutes, without a range", () => {
    const scenario_daily = [day(0, [60, 90, null]), day(1, [45, null, null])];
    const result = projectWorkload({ paths: 3, days: 2, daily: [], scenario_daily, partial: true }, "seconds");
    expect(result.points).toEqual([{ day: 0, center: 1.5, samples: [1, 1.5], ranges: [] }]);
    expect(result.range).toBeUndefined();
});

test("three Curve paths use sample deviation clipped to the simulated limits", () => {
    // Simulated times of 0, 0 and 180 seconds.
    const daily = [day(0, { mean: 60, p1: 0, p5: 0, p50: 0, p95: 162, p99: 176.4 })];
    const result = projectWorkload({ paths: 3, days: 1, daily }, "seconds");
    expect(result.total).toBe(1);
    expect(result.points[0].ranges[0][0]).toBe(0);
    expect(result.points[0].ranges[0][1]).toBeCloseTo(1 + Math.sqrt(3));
});

test("longer Curve runs retain the mean, median and percentile bounds", () => {
    const daily = [day(0, { mean: 12, p1: 1, p5: 2, p50: 10, p95: 20, p99: 21 })];
    const result = projectWorkload({ paths: 7, days: 1, daily }, "due");
    expect(result.points[0]).toMatchObject({ center: 12, median: 10, ranges: [[2, 20]] });
});

test("Instant reviews due end with each path's remaining backlog, not a sum of days", () => {
    const scenario_daily = [
        { ...day(0, [90, 100, 120]), done: [40, 40, 40] },
        { ...day(1, [70, 95, 160]), done: [40, 40, 40] },
    ];
    const result = projectWorkload({ paths: 3, days: 2, daily: [], scenario_daily }, "due");
    expect(result.points.map((point) => point.center)).toEqual([100, 95]);
    expect(result.total).toBe(55);
    expect(result.range).toEqual([30, 120]);
});

test("Curve reviews due end with the mean remaining backlog", () => {
    const bands = (mean: number) => ({ mean, p1: 0, p5: 0, p50: 0, p95: 0, p99: 0 });
    const daily = [
        { ...day(0, bands(50)), done: bands(20) },
        { ...day(1, bands(45)), done: bands(20) },
    ];
    expect(projectWorkload({ paths: 7, days: 2, daily }, "due").total).toBe(25);
});
