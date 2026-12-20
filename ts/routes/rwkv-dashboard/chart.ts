// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

export interface Point {
    x: number;
    first: number | null;
    second: number | null;
    label?: string;
    volume?: number;
    secondX?: number;
}

export type ChartKind = "daily" | "calibration" | "um";
export type Domain = [number, number];
export type Position = { x: number; y: number };

export function linearScale(domain: Domain, range: Domain): (value: number) => number {
    return (value) => range[0] + (value - domain[0]) / (domain[1] - domain[0]) * (range[1] - range[0]);
}

export function chartXDomain(points: Point[], kind: ChartKind): Domain {
    if (kind === "calibration") {
        return [0, 100];
    }
    const values = points.map((point) => point.x).filter(Number.isFinite);
    if (!values.length) {
        return kind === "um" ? [-5, 5] : [0, 1];
    }
    const lower = Math.min(...values);
    const upper = Math.max(...values);
    const padding = kind === "daily" ? 0.5 : Math.max(2.5, (upper - lower) * 0.04);
    return [lower - padding, upper + padding];
}

function finiteValues(points: Point[]): number[] {
    return points.flatMap((point) => [point.first, point.second])
        .filter((value): value is number => value !== null && Number.isFinite(value));
}

export function chartYDomain(points: Point[], kind: ChartKind): Domain {
    if (kind === "calibration") {
        return [0, 100];
    }
    const values = finiteValues(points);
    if (kind === "um") {
        return signedDomain(values);
    }
    if (!values.length) {
        return [0, 100];
    }
    const lower = Math.max(0, Math.floor((Math.min(...values) - 2) / 5) * 5);
    const upper = Math.min(100, Math.ceil((Math.max(...values) + 2) / 5) * 5);
    return lower === upper ? [0, 100] : [lower, upper];
}

function signedDomain(values: number[]): Domain {
    const maximum = Math.max(1, ...values.map(Math.abs));
    const power = 10 ** Math.floor(Math.log10(maximum));
    const extent = Math.ceil(maximum / power) * power;
    return [-extent, extent];
}

export function recallDifference(point: Point): number | null {
    return point.first !== null && point.second !== null && Number.isFinite(point.first)
            && Number.isFinite(point.second)
        ? point.first - point.second
        : null;
}

export function differenceDomain(points: Point[]): Domain {
    return signedDomain(points.map(recallDifference).filter((value): value is number => value !== null));
}

export function axisTicks(domain: Domain, count = 4): number[] {
    return Array.from({ length: count + 1 }, (_, index) => domain[0] + index * (domain[1] - domain[0]) / count);
}

export function dailyTickIndices(length: number, width: number): number[] {
    const count = Math.min(length, Math.max(2, Math.floor(width / 90)));
    if (length <= 1) {
        return length ? [0] : [];
    }
    return Array.from({ length: count }, (_, index) => Math.round(index * (length - 1) / (count - 1)));
}

/** Break lines on missing days, but connect each model's populated calibration bins. */
export function seriesSegments(
    points: Point[],
    field: "first" | "second",
    kind: ChartKind,
    x: (value: number) => number,
    y: (value: number) => number,
): Position[][] {
    const segments: Position[][] = [];
    let segment: Position[] | undefined;
    let previous: number | undefined;
    for (const point of points) {
        const value = point[field];
        const coordinate = field === "second" && kind === "calibration" ? point.secondX ?? point.x : point.x;
        if (value === null || !Number.isFinite(value) || !Number.isFinite(coordinate)) {
            if (kind !== "calibration") {
                segment = undefined;
                previous = undefined;
            }
            continue;
        }
        if (!segment || (kind === "daily" && previous !== undefined && point.x - previous > 1)) {
            segment = [];
            segments.push(segment);
        }
        segment.push({ x: x(coordinate), y: y(value) });
        previous = point.x;
    }
    return segments;
}

export function segmentPath(segment: Position[]): string {
    return segment.map((point, index) => `${index ? "L" : "M"}${point.x},${point.y}`).join(" ");
}

export function nearestPointIndex(points: Point[], coordinate: number): number {
    let selected = -1;
    let distance = Infinity;
    points.forEach((point, index) => {
        const current = Math.min(
            Math.abs(point.x - coordinate),
            Math.abs((point.secondX ?? point.x) - coordinate),
        );
        if (current < distance) {
            selected = index;
            distance = current;
        }
    });
    return selected;
}
