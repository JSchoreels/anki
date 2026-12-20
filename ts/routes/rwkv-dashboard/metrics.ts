// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import type { Point } from "./chart";

export interface Day {
    day: number;
    date: string;
    start: string;
    count: number;
    remembered: number;
    predictions: number;
    forecast: number | null;
    pending?: boolean;
}

export interface Bin {
    count: number;
    first: number;
    second: number;
}

export interface Comparison {
    rwkv: (Bin | null)[];
    fsrs: (Bin | null)[];
    um: Bin[];
}

export function total(bins: (Bin | null)[]): number {
    return bins.reduce((sum, bin) => sum + (bin?.count ?? 0), 0);
}

export function score(bins: (Bin | null)[], error: (bin: Bin) => number): number {
    const squared = bins.reduce((sum, bin) => sum + (bin ? error(bin) ** 2 * bin.count : 0), 0);
    return Math.sqrt(squared / total(bins));
}

const shortDate = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });

export function formatDay(date: string): string {
    return shortDate.format(new Date(date + "T12:00:00"));
}

export function dailyPoints(days: Day[]): Point[] {
    return days.map((row) => ({
        x: row.day,
        first: row.count ? row.remembered / row.count * 100 : null,
        second: row.forecast === null ? null : row.forecast * 100,
        label: formatDay(row.date),
    }));
}

export function calibrationGroups(comparison: Comparison) {
    return comparison.rwkv.map((rwkv, index) => ({ rwkv, fsrs: comparison.fsrs[index] }))
        .filter(({ rwkv, fsrs }) => rwkv || fsrs);
}

export function calibrationPoints(groups: ReturnType<typeof calibrationGroups>): Point[] {
    return groups.map(({ rwkv, fsrs }) => ({
        x: (rwkv ?? fsrs)!.first * 100,
        secondX: fsrs ? fsrs.first * 100 : undefined,
        first: rwkv ? rwkv.second * 100 : null,
        second: fsrs ? fsrs.second * 100 : null,
    }));
}

export function umPoints(bins: Bin[]): Point[] {
    return bins.map(({ first, second, count }) => ({
        x: (first - second) * 100,
        first: first * 100,
        second: second * 100,
        volume: count,
    }));
}
