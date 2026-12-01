// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import { readFileSync } from "node:fs";

import {
    DeckConfig_Config,
    DeckConfig_Config_ReviewCardOrder as ReviewOrder,
    StudySessionPreview_Card as Card,
    StudySessionPreview_Kind as Kind,
} from "@generated/anki/deck_config_pb";
import { FluentBundle, FluentResource, setBundles } from "@generated/ftl";
import { beforeAll, describe, expect, test } from "vitest";

import { explainCard } from "./study-preview";

beforeAll(() => {
    const bundle = new FluentBundle("en-US", { useIsolating: false });
    const strings = new URL("../../../ftl/core/deck-config.ftl", import.meta.url);
    bundle.addResource(new FluentResource(readFileSync(strings, "utf8")));
    setBundles([bundle]);
});

function explain(
    card: ConstructorParameters<typeof Card>[0],
    config: ConstructorParameters<typeof DeckConfig_Config>[0] = {},
): string {
    const draft = new DeckConfig_Config({ reviewOrder: ReviewOrder.RETRIEVABILITY_ASCENDING, ...config });
    return explainCard(new Card({ kind: Kind.REVIEW, position: 1, ...card }), draft, true, -1, true);
}

const instant = { rwkvReviewInstantOrderEnabled: true };
const fsrs7 = { fsrsRecall: 0.85, fsrsVersion: 7 };

describe("Session Preview card explanation", () => {
    test("names the RWKV-Instant and FSRS estimates and ignores the due date", () => {
        expect(explain({ recall: 0.62, due: -76, ...fsrs7 }, instant)).toBe(
            "RWKV-Instant R 62% · FSRS-7 R 85% · Due (ignored): 76 d overdue. Ordered by “Ascending retrievability”.",
        );
    });

    test("keeps the due date for orders that sort by it", () => {
        for (
            const reviewOrder of [ReviewOrder.DAY, ReviewOrder.DAY_THEN_DECK, ReviewOrder.DECK_THEN_DAY]
        ) {
            expect(explain({ recall: 0.62 }, { ...instant, reviewOrder })).toContain(
                "RWKV-Instant R 62% · Due: today. Ordered by",
            );
        }
        expect(explain({ recall: 0.62 }, { ...instant, reviewOrder: ReviewOrder.RANDOM })).toContain(
            "Due (ignored): today.",
        );
    });

    test("says when a review card has no RWKV-Instant score", () => {
        expect(explain({ position: 0, due: 6 }, instant)).toBe(
            "RWKV-Instant R unavailable · Due (ignored): in 6 d.",
        );
        expect(explain({ kind: Kind.NEW }, instant)).not.toContain("RWKV");
    });

    test("shows an existing RWKV-Curve estimate only with RWKV-Curve", () => {
        const card = { curveRecall: 0.83, fsrsRecall: 0.88, fsrsVersion: 6, due: 6 };
        expect(explain(card, { rwkvReviewEnabled: true })).toBe(
            "RWKV-Curve R 83% · FSRS-6 R 88% · Due: in 6 d. Ordered by “Due date, then random”.",
        );
        expect(explain(card)).not.toContain("RWKV");
        expect(explain({ recall: 0.5, ...card }, { rwkvReviewEnabled: true, ...instant })).toContain(
            "RWKV-Instant R 50% · RWKV-Curve R 83% · FSRS-6 R 88% · Due (ignored): in 6 d.",
        );
    });

    test("covers plain FSRS and SM-2", () => {
        expect(explain({ due: -1, ...fsrs7 })).toBe(
            "FSRS-7 R 85% · Due: 1 d overdue. Ordered by “Ascending retrievability”.",
        );
        expect(explain({ due: 2 }, { reviewOrder: ReviewOrder.DAY })).toBe(
            "Due: in 2 d. Ordered by “Due date, then random”.",
        );
    });

    test("keeps the step wording and adds the estimates after it", () => {
        expect(explain({ kind: Kind.SAME_DAY, due: 5, ...fsrs7 }, instant)).toBe(
            "Next step in 5 min. FSRS-7 R 85%.",
        );
        expect(explain({ kind: Kind.CARRIED_OVER, position: 0, due: -2 }, instant)).toBe(
            "2 d overdue.",
        );
        expect(explain({ kind: Kind.NEW, recall: 0.5 }, instant)).toBe("RWKV-Instant R 50%.");
    });
});
