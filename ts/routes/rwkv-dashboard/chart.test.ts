// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import { expect, test } from "vitest";

import {
    axisTicks,
    chartXDomain,
    chartYDomain,
    dailyTickIndices,
    differenceDomain,
    linearScale,
    nearestPointIndex,
    type Point,
    recallDifference,
    seriesSegments,
} from "./chart";

test("empty and single observation domains retain finite plot space", () => {
    expect(chartXDomain([], "daily")).toEqual([0, 1]);
    expect(chartYDomain([], "daily")).toEqual([0, 100]);
    expect(chartXDomain([{ x: 4, first: 90, second: 85 }], "daily")).toEqual([3.5, 4.5]);
    expect(linearScale([3.5, 4.5], [50, 250])(4)).toBe(150);
});

test("recall and calibration domains include zero and perfect recall observations", () => {
    const points = [{ x: 0, first: 0, second: 100 }];
    expect(chartYDomain(points, "daily")).toEqual([0, 100]);
    expect(chartYDomain(points, "calibration")).toEqual([0, 100]);
    expect(chartXDomain(points, "calibration")).toEqual([0, 100]);
});

test("signed difference domains cover overestimates and underestimates", () => {
    const points = [{ x: 1, first: 88, second: 90 }, { x: 2, first: 95, second: 90 }];
    expect(recallDifference(points[0])).toBe(-2);
    expect(differenceDomain(points)).toEqual([-5, 5]);
    expect(chartYDomain([{ x: 0, first: -12, second: 3 }], "um")).toEqual([-20, 20]);
});

test("series leave gaps for missing observations and missing study days", () => {
    const points: Point[] = [
        { x: 1, first: 90, second: 89 },
        { x: 2, first: null, second: 89 },
        { x: 3, first: 85, second: 86 },
        { x: 6, first: 88, second: 90 },
    ];
    expect(seriesSegments(points, "first", "daily", (value) => value, (value) => value)).toEqual([
        [{ x: 1, y: 90 }],
        [{ x: 3, y: 85 }],
        [{ x: 6, y: 88 }],
    ]);
    expect(recallDifference(points[1])).toBeNull();
});

test("calibration positions each model at its own mean predicted probability", () => {
    const points = [
        { x: 80, secondX: 82, first: 81, second: 83 },
        { x: 84, first: 84, second: null },
        { x: 87, secondX: 88, first: 85, second: 89 },
    ];
    expect(seriesSegments(points, "second", "calibration", (value) => value, (value) => value)).toEqual([
        [{ x: 82, y: 83 }, { x: 88, y: 89 }],
    ]);
});

test("daily ticks fit narrow widths and include the first and last day", () => {
    expect(dailyTickIndices(30, 200)).toEqual([0, 29]);
    expect(dailyTickIndices(1, 200)).toEqual([0]);
    expect(dailyTickIndices(0, 200)).toEqual([]);
    expect(axisTicks([-10, 10])).toEqual([-10, -5, 0, 5, 10]);
});

test("pointer selection follows actual dates across gaps", () => {
    const points = [{ x: 1, first: 90, second: 89 }, { x: 10, first: 88, second: 89 }];
    expect(nearestPointIndex(points, 8)).toBe(1);
    expect(nearestPointIndex(points, -3)).toBe(0);
    expect(nearestPointIndex([], 8)).toBe(-1);
});

test("hovering either model's prediction selects its calibration group", () => {
    const points = [
        { x: 23, secondX: 35, first: 20, second: 30 },
        { x: 37, secondX: 39, first: 40, second: 42 },
    ];
    expect(nearestPointIndex(points, 35)).toBe(0);
    expect(nearestPointIndex(points, 37)).toBe(1);
});
