// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import { expect, test } from "vitest";

import {
    readFsrs7SchedulingPenaltySettings,
    withFsrs7SchedulingPenaltySettings,
} from "./fsrs-scheduling-penalty-settings";

test("readFsrs7SchedulingPenaltySettings defaults to enabled", () => {
    expect(readFsrs7SchedulingPenaltySettings({})).toStrictEqual({
        enableSchedulingPenalties: true,
    });
});

test("readFsrs7SchedulingPenaltySettings reads a stored opt-out", () => {
    expect(
        readFsrs7SchedulingPenaltySettings({
            fsrs7EnableSchedulingPenalties: false,
        }),
    ).toStrictEqual({
        enableSchedulingPenalties: false,
    });
});

test("withFsrs7SchedulingPenaltySettings stores an opt-out", () => {
    expect(
        withFsrs7SchedulingPenaltySettings(
            {
                unrelated: "keep",
            },
            {
                enableSchedulingPenalties: false,
            },
        ),
    ).toStrictEqual({
        unrelated: "keep",
        fsrs7EnableSchedulingPenalties: false,
    });
});

test("withFsrs7SchedulingPenaltySettings is a no-op when value is unchanged", () => {
    expect(
        withFsrs7SchedulingPenaltySettings(
            {
                fsrs7EnableSchedulingPenalties: true,
            },
            {
                enableSchedulingPenalties: true,
            },
        ),
    ).toBeUndefined();
});

test("withFsrs7SchedulingPenaltySettings does not persist the default", () => {
    expect(
        withFsrs7SchedulingPenaltySettings(
            {},
            {
                enableSchedulingPenalties: true,
            },
        ),
    ).toBeUndefined();
});
