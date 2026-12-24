// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import { expect, test } from "vitest";
import { nearestPoint, projectWorkload } from "./workload";

function day<T>(day: number, value: T) {
    return {
        day,
        done: value,
        due: value,
        new: value,
        lapses: value,
        seconds: value,
        recall: value,
        memorized: value,
    };
}

test("Instant ranks each day for shading but sums each path before taking the total range", () => {
    const scenario_daily = [day(0, [8, 3, 10, 4, 6]), day(1, [1, 7, 2, 8, 9])];
    const result = projectWorkload({ paths: 5, days: 2, daily: [], scenario_daily }, "done");
    expect(result.points[0].center).toBe(10);
    expect(result.points[0].ranges).toEqual([[3, 10], [4, 8]]);
    expect(result.summary).toBe(12);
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
    expect(result.summary).toBe(1);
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
    expect(result.summary).toBe(55);
    expect(result.range).toEqual([30, 120]);
});

test("Curve reviews due end with the mean remaining backlog", () => {
    const bands = (mean: number) => ({ mean, p1: 0, p5: 0, p50: 0, p95: 0, p99: 0 });
    const daily = [
        { ...day(0, bands(50)), done: bands(20) },
        { ...day(1, bands(45)), done: bands(20) },
    ];
    expect(projectWorkload({ paths: 7, days: 2, daily }, "due").summary).toBe(25);
});

test("average recall weights days by reviews and skips days without any", () => {
    const recall = [[0.7, 0.8, 0.9], [null, null, null], [0.8, 0.9, null]];
    const done = [[10, 30, 10], [0, 0, 0], [30, 10, 0]];
    const scenario_daily = recall.map((recall, index) => ({ ...day(index, done[index]), recall }));
    const result = projectWorkload({ paths: 3, days: 3, daily: [], scenario_daily }, "recall");
    expect(result.points.map((point) => point.day)).toEqual([0, 2]);
    expect(result.points[0].ranges).toEqual([[0.7, 0.9]]);
    // One path had no review on the last day, so its range is unknown.
    expect(result.points[1].ranges).toEqual([]);
    expect(result.summary).toBeCloseTo(0.825);
    expect(result.range?.[0]).toBeCloseTo(0.775);
    expect(result.range?.[1]).toBeCloseTo(0.9);
    expect([0, 1.4, 5].map((day) => nearestPoint(result.points, day))).toEqual([0, 1, 1]);
});

test("a period without reviews has no recall", () => {
    const scenario_daily = [{ ...day(0, [0, 0, 0]), recall: [null, null, null] }];
    const result = projectWorkload({ paths: 3, days: 1, daily: [], scenario_daily }, "recall");
    expect(result).toEqual({ points: [], summary: undefined, range: undefined });
    const daily = [{ ...day(0, { mean: 0, p1: 0, p5: 0, p50: 0, p95: 0, p99: 0 }), recall: null }];
    expect(projectWorkload({ paths: 3, days: 1, daily }, "recall").points).toEqual([]);
});

test("memorized cards show each path's change instead of a total", () => {
    const scenario_daily = [day(0, [100, 101, 102]), day(1, [90, 95, 99]), day(2, [95, 111, 122])];
    const result = projectWorkload({ paths: 3, days: 3, daily: [], scenario_daily }, "memorized");
    expect(result.points[2].center).toBe(111);
    expect(result.summary).toBe(10);
    expect(result.range).toEqual([-5, 20]);
});
