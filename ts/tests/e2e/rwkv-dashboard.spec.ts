// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import type { Page } from "@playwright/test";
import { expect, installBridgeStub, test } from "./fixtures";

async function send(page: Page, detail: object): Promise<void> {
    await page.evaluate((detail) => {
        window.dispatchEvent(new CustomEvent("rwkv-dashboard", { detail }));
    }, detail);
}

function calls(page: Page) {
    return page.evaluate(() => (window as any).__bridgeCalls as string[]);
}

const status = {
    state: "ready",
    message: "Context loaded",
    model: "Small Instant",
    modelLabel: "Small Instant",
    precision: "int8",
    files: [{ name: "state-v12.sqlite3", size: 1024, modified: 1797048000000 }],
};

test.beforeEach(async ({ page }) => {
    await installBridgeStub(page);
    await page.setViewportSize({ width: 740, height: 670 });
    await page.goto("/rwkv-dashboard/#night", { waitUntil: "domcontentloaded" });
    await expect.poll(() => calls(page)).toContain("rwkv:ready");
    await send(page, { status });
});

test("the dashboard explains setup only while all presets have RWKV disabled", async ({ page }) => {
    const message = "RWKV is disabled in all presets.";
    await send(page, { phase: "unavailable", status: { ...status, state: "disabled", message } });
    await expect(page.getByText(message, { exact: true })).toHaveCount(1);
    const guidance = page.getByText(/Open Setup to enable RWKV-Instant/);
    await expect(guidance).toBeVisible();
    await expect(page.getByRole("button", { name: "Open Setup" })).toBeVisible();

    await send(page, { status: { ...status, state: "loading", message: "Building" } });
    await expect(guidance).toBeHidden();
    await expect(page.getByText("Building").first()).toBeVisible();
});

test(
    "workload runs without cached calibration and keeps partial results while RWKV is busy",
    async ({ page }, testInfo) => {
        await send(page, { phase: "empty" });
        await page.getByRole("button", { name: "Workload" }).click();
        const deck = page.getByRole("combobox", { name: "Deck", exact: true });
        await expect(deck).toHaveValue(/^\d+$/);
        await deck.selectOption("1");
        await page.getByRole("button", { name: "Daily recall" }).click();
        await page.getByRole("button", { name: "Workload" }).click();
        await expect(deck).toHaveValue("1");
        await page.getByRole("searchbox").fill("tag:French");
        await page.getByRole("button", { name: "Run projection" }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:workload:7:3:1::tag:French");
        await expect(deck).toBeDisabled();

        const scenario_daily = [10, 25, 16, 20, 12, 14, 17].map((n, day) => ({
            day,
            done: [n + 4, n, n - 2],
            due: [n + 9, n + 5, n + 1],
            seconds: [120, 90, 60],
        }));
        const result = { paths: 3, days: 7, scenario_daily, daily: [] };
        await send(page, {
            status: { ...status, state: "loading" },
            phase: "unavailable",
            workload: {
                phase: "running",
                result: { ...result, partial: true, scenario_daily: scenario_daily.slice(0, 1) },
            },
        });
        await expect(page.getByText("Preliminary results")).toBeVisible();
        await expect(page.getByRole("img", { name: "Reviews done" })).toBeVisible();
        await expect(page.getByText(/Total over/)).toHaveCount(0);
        await send(page, { status, phase: "empty", workload: { phase: "complete", result } });
        await expect(page.getByText(/Total over/)).toContainText("114");
        await page.screenshot({ path: testInfo.outputPath("workload.png") });
        await page.getByRole("button", { name: "Next observation" }).click();
        await expect(page.getByText(/Central scenario/)).toContainText("25");
        await page.getByRole("combobox", { name: "Workload" }).selectOption("seconds");
        await expect(page.getByText(/Central scenario/)).toContainText("1.5");
        await expect(page.getByText(/Total over/)).toContainText("10.5");
        await page.getByRole("combobox", { name: "Workload" }).selectOption("due");
        await expect(page.getByText(/Still due after/)).toContainText("5 (3–5)");
        await expect(page.getByText(/Total over/)).toHaveCount(0);
        await deck.selectOption({ label: "All Decks" });
        await expect(page.getByText(/Total over/)).toHaveCount(0);
        await page.getByRole("combobox", { name: "Days" }).selectOption("14");
        await page.getByRole("button", { name: "Run projection" }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:workload:14:3:::tag:French");
        await page.getByRole("button", { name: "Cancel" }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:cancel");
    },
);

test(
    "a review limit is sent with the projection, and recall and memorized have their own scale",
    async ({ page }, testInfo) => {
        await page.getByRole("button", { name: "Workload" }).click();
        const run = page.getByRole("button", { name: "Run projection" });
        const limit = page.getByRole("spinbutton", { name: "Maximum reviews/day" });
        await expect(limit).toHaveAttribute("placeholder", "Deck limits");
        await page.getByRole("combobox", { name: "Deck", exact: true }).selectOption("1");
        await limit.fill("10000");
        await run.click();
        expect((await calls(page)).filter((call) => call.startsWith("rwkv:workload"))).toEqual([]);
        await limit.fill("150");
        await run.click();
        await expect.poll(() => calls(page)).toContain("rwkv:workload:7:3:1:150:");
        await expect(limit).toBeDisabled();

        const scenario_daily = Array.from({ length: 7 }, (_, day) => ({
            day,
            done: day === 3 ? [0, 0, 0] : [150, 150, 150],
            recall: day === 3 ? [null, null, null] : [0.86, 0.88 + day / 1000, 0.9],
            memorized: [9000 + day * 10, 9010 + day * 20, 9020 + day * 30],
        }));
        const result = { paths: 3, days: 7, scenario_daily, daily: [] };
        await send(page, { workload: { phase: "complete", result } });
        const metric = page.getByRole("combobox", { name: "Workload" });
        await metric.selectOption("recall");
        await expect(page.getByText(/Average over/)).toContainText("88.3%");
        await expect(page.getByText(/just before each review/)).toBeVisible();
        const next = page.getByRole("button", { name: "Next observation" });
        for (let i = 0; i < 3; i++) {
            await next.click();
        }
        // Day 3 has no reviews, so the next point is day 4.
        await expect(page.getByText(/Central scenario/)).toContainText("88.4%");
        await page.screenshot({ path: testInfo.outputPath("recall.png") });

        await metric.selectOption("memorized");
        await expect(page.getByText(/Central scenario/)).toContainText("9,090");
        await expect(page.getByText(/Change from the end of today/)).toContainText("+120 (+60 – +180)");
        await expect(page.getByRole("img", { name: "Total memorized" })).not.toContainText("8,000");
        await page.screenshot({ path: testInfo.outputPath("memorized.png") });
    },
);

test("a failed projection can be retried with a narrower search", async ({ page }) => {
    await page.getByRole("button", { name: "Workload" }).click();
    const run = page.getByRole("button", { name: "Run projection" });
    await run.click();
    await send(page, { workload: { phase: "failed", error: "Unsupported deck mix" } });
    await expect(page.getByRole("alert")).toHaveText("Unsupported deck mix");
    await page.getByRole("combobox", { name: "Deck", exact: true }).selectOption("1");
    await page.getByRole("combobox", { name: "Paths" }).selectOption("5");
    await run.click();
    await expect.poll(() => calls(page)).toContain("rwkv:workload:7:5:1::");
    const done = { mean: 12, p1: 2, p5: 3, p50: 10, p95: 20, p99: 21 };
    const daily = Array.from({ length: 7 }, (_, day) => ({ day, done }));
    await send(page, { workload: { phase: "complete", result: { days: 7, paths: 5, daily } } });
    await expect(page.getByText(/5th–95th percentile/)).toContainText("3–20");
    await expect(page.getByText(/Total over/)).toContainText("84");
});

test("Back returns from diagnostics without closing the dashboard", async ({ page }) => {
    await send(page, { report: "{}" });
    await page.getByRole("button", { name: "Back to dashboard" }).click();
    await expect(page.getByRole("button", { name: "Daily recall" })).toBeVisible();
    expect(await calls(page)).not.toContain("close");

    await expect(page.getByRole("button", { name: "Close", exact: true })).toHaveCount(0);
});

test("daily recall switches between days and review windows, and isolates the gap", async ({ page }) => {
    const daily = [1, 2, 3].map((n) => ({
        day: n - 3,
        date: "2026-12-0" + n,
        start: "2026-12-0" + n,
        count: 100,
        actual: (87 + n) / 100,
        predictions: 100,
        forecast: 0.88,
    }));
    await send(page, { phase: "loaded", daily });
    await expect(page.getByText("+2.0 pp")).toBeVisible();
    await expect(page.locator("path.series")).toHaveCount(2);
    await page.getByRole("button", { name: "Previous observation" }).click();
    await expect(page.getByText("+1.0 pp")).toBeVisible();
    await page.getByRole("checkbox", { name: "Gap only" }).check();
    await expect(page.locator("path.series")).toHaveCount(0);
    await expect(page.locator("rect.difference")).toHaveCount(2);
    await page.getByRole("radio", { name: "Last" }).check();
    await expect.poll(() => calls(page)).toContain("rwkv:window:1000");
    await page.getByRole("spinbutton").fill("0");
    await expect(page.getByRole("alert")).toBeVisible();
    await page.getByRole("spinbutton").fill("250");
    await expect.poll(() => calls(page)).toContain("rwkv:window:250");
    await send(page, { daily: [{ ...daily[2], count: 250, predictions: 0, actual: null, forecast: null }] });
    await expect(page.getByText(/0\u2069? of \u2068?250\u2069? reviews matched/)).toBeVisible();
    await expect(page.locator(".values b")).toHaveText(["—"]);
    await expect(page.locator("rect.difference")).toHaveCount(0);
    await page.getByRole("radio", { name: "Per day" }).check();
    await expect.poll(async () => (await calls(page)).at(-1)).toBe("rwkv:window:0");
});

test("daily recall shows the gap for matched reviews and the total reviewed", async ({ page }) => {
    const row = {
        day: 0,
        date: "2026-12-03",
        start: "2026-12-03",
        count: 62,
        predictions: 31,
        actual: 26 / 31,
        forecast: 0.845,
    };
    await send(page, { phase: "loaded", daily: [row] });
    await expect(page.getByText(/31\u2069? of \u2068?62\u2069? reviews matched/)).toBeVisible();
    await expect(page.locator(".values b")).toHaveText(["83.9%", "84.5%", "-0.6 pp"]);
    await expect(page.locator("rect.difference")).toHaveCount(1);
});

test("daily recall bridges a skipped day without inventing a recall rate or gap", async ({ page }) => {
    const daily = [1, 2, 3].map((n) => ({
        day: n - 3,
        date: "2026-12-0" + n,
        start: "2026-12-0" + n,
        count: n === 2 ? 0 : 100,
        actual: n === 2 ? null : 0.9,
        predictions: 100,
        forecast: n === 2 ? 0.82 : 0.8,
    }));
    const pending = { ...daily[1], predictions: 0, forecast: null, pending: true };
    await send(page, { phase: "loaded", daily: [daily[0], pending, daily[2]] });
    await page.locator("svg[role=img]").hover();
    await expect(page.locator(".values b")).toHaveText(["—", "—", "—"]);
    await expect(page.getByText(/Estimating recall/)).toBeVisible();
    await send(page, { daily });
    await expect(page.locator(".values b")).toHaveText(["—", "82.0%", "—"]);
    await expect(page.getByText(/cards from the next study day/)).toBeVisible();
    await expect(page.getByText(/Estimating recall/)).toBeHidden();
    await expect(page.locator("rect.difference")).toHaveCount(2);
    await expect(page.locator("path.first")).not.toHaveCSS("stroke-dasharray", "none");
    const prediction = page.locator("path.second");
    await expect(prediction).toHaveCSS("stroke-dasharray", "none");
    const color = await prediction.evaluate((line) => getComputedStyle(line).stroke);
    expect(new Set(color.match(/\d+/g)).size).toBe(1);

    await page.getByRole("radio", { name: "Last" }).check();
    await send(page, { daily: [daily[0], { ...daily[0], date: daily[1].date, day: -1 }, daily[2]] });
    await expect(page.locator("path.first")).toHaveCSS("stroke-dasharray", "none");
    await expect(prediction).toHaveCSS("stroke-dasharray", "none");
    await expect(page.locator("rect.difference")).toHaveCount(3);
});

test("hovering an FSRS point selects its group even near another RWKV point", async ({ page }) => {
    const comparison = {
        rwkv: [{ count: 10, first: 0.23, second: 0.2 }, { count: 10, first: 0.37, second: 0.4 }],
        fsrs: [{ count: 10, first: 0.35, second: 0.3 }, { count: 10, first: 0.39, second: 0.3 }],
        um: [{ count: 20, first: 0, second: 0.07 }],
    };
    await send(page, { phase: "loaded", comparison });
    await page.getByRole("button", { name: "Calibration", exact: true }).click();
    const line = page.locator("path.second");
    await expect(line).toBeAttached();
    const start = await line.evaluate((path) => path.getBoundingClientRect().toJSON());
    await page.mouse.move(start.left, start.top);
    await expect(page.getByText("35.0% → 30.0% (10)")).toBeVisible();
    await expect(page.getByText("23.0% → 20.0% (10)")).toBeVisible();
});

test("calibration lines and UM+ share matched reviews and filtering only changes the plot", async ({ page }) => {
    const rwkv = [
        { count: 199, first: 0.5, second: 0.48 },
        { count: 200, first: 0.7, second: 0.72 },
        { count: 300, first: 0.9, second: 0.88 },
    ];
    const um = [
        { count: 199, first: -0.02, second: 0.08 },
        { count: 200, first: 0.01, second: 0.01 },
        { count: 300, first: 0.02, second: -0.08 },
    ];
    const comparison = { rwkv, fsrs: rwkv.map((bin) => ({ ...bin, first: bin.first - 0.03 })), um };
    await send(page, { phase: "loaded", comparison });
    await page.getByRole("button", { name: "Calibration", exact: true }).click();
    await expect(page.locator("path.series")).toHaveCount(2);
    await expect(page.locator("line.ideal")).toHaveCount(1);
    await page.getByRole("button", { name: "UM+" }).click();
    await expect(page.locator("path.series")).toHaveCount(2);
    await expect(page.locator("rect.volume")).toHaveCount(2);
    // Fluent isolates the interpolated number for bidirectional text.
    await expect(page.getByText(/199\u2069? reviews hidden/)).toBeVisible();
    const scores = await page.locator(".legend").innerText();
    await page.getByRole("checkbox").uncheck();
    await expect(page.locator("rect.volume")).toHaveCount(3);
    expect(await page.locator(".legend").innerText()).toBe(scores);
    await page.getByRole("checkbox").check();
    await send(page, { comparison: { ...comparison, um: [um[0]] } });
    await expect(page.getByText(/No groups have 200 reviews/)).toBeVisible();
    await page.getByRole("checkbox").uncheck();
    await expect(page.locator("rect.volume")).toHaveCount(1);
});

test("state failure, recovery and diagnostic export remain available without chart data", async ({ page }) => {
    await send(page, { phase: "unavailable", status: { ...status, state: "error", message: "Missing" } });
    await page.getByRole("button", { name: "Rebuild state" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:build");
    await send(page, { status: { ...status, state: "loading", message: "Building" } });
    await expect(page.getByRole("button", { name: "Rebuild state" })).toHaveCount(0);
    await send(page, { phase: "empty", status });
    await page.getByRole("button", { name: "Prepare calibration data" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:prepare");
    await page.getByRole("button", { name: "State files" }).click();
    await expect(page.getByText("1 KiB")).toBeVisible();
    await page.getByRole("button", { name: "Export diagnostics…" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:diagnostics");
    await send(page, { report: "{\"state\":\"ready\"}" });
    await page.getByRole("button", { name: "Copy diagnostics" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:copy");
});

function setupFixture() {
    const preset = {
        id: "1",
        name: "Default",
        decks: 2,
        instant: false,
        scheduler: "SM-2",
        fsrsScheduler: "FSRS-7",
        order: 0,
        learning: [1, 10],
        relearning: [10],
        reviews: 5,
        seconds: 30,
        precompute: false,
        maximum: 200,
        minimum: 0,
        retention: 90,
        ignoreRepeats: false,
        refresh: 1,
        approximate: false,
    };
    const setup = {
        settings: {
            presets: [preset, { ...preset, id: "2", name: "French", decks: 1, instant: true }],
            machineLearning: false,
            skip: false,
            sameDay: true,
            ignoreNew: false,
            ahead: 1200,
            intervals: true,
            remaining: true,
        },
        suggestions: { "1": 171 },
    };
    return {
        ...setup,
        original: { ...setup.settings, presets: setup.settings.presets.map(preset => ({ ...preset })) },
        overrides: { "1": [{ name: "Spanish", maximum: 25, today: true }] },
        reverts: {},
    };
}

test("setup preserves edited groups across saves, navigation and stale settings", async ({ page }) => {
    const setup = setupFixture();
    await send(page, { showSetup: true });
    await send(page, { setup });
    await page.getByRole("combobox").selectOption("1");
    const maximum = page.getByLabel("Maximum reviews/day");
    const minimum = page.getByLabel("Minimum reviews per day");
    const retention = page.getByLabel(/Desired retention/);
    await maximum.fill("171");
    await minimum.fill("86");
    await retention.fill("88");
    await retention.locator("../..").getByRole("button", { name: "Set", exact: true }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"retention\",[88]]");
    setup.settings.presets[0].retention = 88;
    await send(page, { setup });
    await expect(maximum).toHaveValue("171");
    await expect(minimum).toHaveValue("86");
    await page.getByRole("combobox").selectOption("2");
    await expect(maximum).toHaveValue("200");
    await maximum.fill("101");
    await page.getByRole("button", { name: "Daily recall" }).click();
    await page.getByRole("button", { name: "Setup", exact: true }).click();
    setup.settings.presets[0].retention = 87;
    await send(page, { setup });
    await expect(maximum).toHaveValue("101");
    await page.getByRole("combobox").selectOption("1");
    await expect(retention).toHaveValue("87");
    await expect(maximum).toHaveValue("171");
    await expect(page.getByRole("button", { name: /Apply suggestion/ })).toHaveAccessibleDescription(
        /Each deck inherits the full suggested limits/,
    );
    await minimum.fill("73");
    await maximum.locator("../..").getByRole("button", { name: "Set", exact: true }).click();
    // A conflicting save reloads the actual values without accepting this edit.
    await send(page, { setup });
    await expect(minimum).toHaveValue("73");
    await send(page, { report: "Example" });
    await page.getByRole("button", { name: "Back to dashboard" }).click();
    await expect(minimum).toHaveValue("73");
});

test(
    "setup compares saved limits and applies suggestions without a confirmation screen",
    async ({ page }, testInfo) => {
        const setup = setupFixture();
        await send(page, { showSetup: true });
        await send(page, { setup });
        await expect(page.getByRole("combobox")).toHaveValue("all");
        await page.getByRole("button", { name: "Show limits by preset" }).click();
        const table = page.getByRole("table");
        await expect(table.getByRole("row")).toHaveCount(3);
        await expect(table.getByRole("row", { name: /Default/ })).toContainText("200 / 0");
        await expect(table.getByRole("row", { name: /Default/ })).toContainText("171 / 86");
        await expect(table.getByRole("row", { name: /French/ })).toContainText("No history");
        await table.getByRole("button", { name: "French" }).click();
        await expect(page.getByRole("combobox")).toHaveValue("2");
        await expect(page.getByText(/No answers in the last/)).toBeVisible();
        await expect(page.getByText(/full suggested limits/)).toBeHidden();
        await page.getByRole("button", { name: /All presets/ }).click();
        await expect(page.getByText(/changes multiple presets/)).toBeVisible();
        await expect(page.getByRole("combobox")).toHaveValue("all");
        await expect(page.getByText(/Presets without history/)).toBeVisible();
        const changeCount = page.getByText(/Updates\D+1\D+of\D+2\D+presets/);
        const applySuggestions = page.getByRole("button", { name: /Apply each preset/ });
        await expect(changeCount).toBeVisible();
        await expect(applySuggestions).toHaveAccessibleDescription(/Updates\D+1\D+of\D+2\D+presets/);
        const countBounds = (await changeCount.boundingBox())!;
        expect(countBounds.y + countBounds.height).toBeLessThanOrEqual((await applySuggestions.boundingBox())!.y);
        await expect(page.getByRole("button", { name: /Apply each preset/ })).toHaveAccessibleDescription(
            /Each deck inherits the full suggested limits/,
        );
        await expect(page.getByText(/full suggested limits/)).toHaveClass(/warning/);
        await page.getByRole("button", { name: /Apply each preset/ }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"suggestions\",[]]");
        Object.assign(setup.settings.presets[0], { maximum: 171, minimum: 86 });
        const saved = { id: "token", scope: "all", action: "suggestions", affected: { "1": ["limits"] } };
        await send(page, { setup: { ...setup, undo: saved, applied: saved } });
        await expect(page.getByText(/full suggested limits/)).not.toHaveClass(/warning/);
        await expect(page.getByText(/All available suggestions match/)).toBeVisible();
        await expect(table.getByRole("img", { name: "Matches recommendation" })).toHaveCount(1);
        await expect(table.getByRole("img", { name: /Decks with their own maximum/ })).toContainText("1");
        await expect(page.getByText(/Spanish · 25/)).toBeHidden();
        await page.locator("summary").filter({ hasText: /Decks with their own maximum/ }).click();
        await expect(page.getByText(/Spanish · 25/)).toBeVisible();
        await table.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
        await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-table.png") });
        await expect(table).toBeVisible();
        const maximum = page.getByLabel("Maximum reviews/day");
        const minimum = page.getByLabel("Minimum reviews per day");
        await expect(maximum).toHaveValue("");
        await expect(maximum).toHaveAttribute("placeholder", "Mixed");
        await maximum.fill("123");
        await expect(page.getByText(/Enter both values/)).toBeVisible();
        await expect(maximum.locator("../..").getByRole("button", { name: "Set", exact: true })).toBeDisabled();
        await minimum.fill("62");
        await expect(page.getByText(/Set applies these limits to all\D+2\D+selected presets/)).toBeVisible();
        await expect(maximum.locator("../..").getByRole("button", { name: "Set", exact: true })).toBeEnabled();
        await expect(page.getByText(/changes multiple presets/)).toBeInViewport();
        await maximum.focus();
        await page.keyboard.press("Tab");
        await expect(minimum).toBeFocused();
        await expect.poll(() =>
            minimum.evaluate((field) => {
                const bar = document.querySelector(".undo")!;
                return field.getBoundingClientRect().bottom <= bar.getBoundingClientRect().top;
            })
        ).toBe(true);
        await expect(page.locator(".undo")).toContainText("Unsaved");
        await expect(page.locator(".undo")).not.toContainText("Saved");
        await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-limits.png") });
        await page.getByRole("button", { name: "Undo last change" }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"undo\",[\"token\"]]");
        await send(page, { setup: { ...setupFixture(), undone: saved } });
        await expect(page.getByRole("button", { name: "Undo last change" })).toBeHidden();
        await expect(maximum).toHaveValue("200");
        await expect(minimum).toHaveValue("0");
        await expect(page.locator(".undo")).toContainText("Undone");
        await maximum.fill("123");
        await minimum.fill("62");
        await maximum.locator("../..").getByRole("button", { name: "Set", exact: true }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"limits\",[123,62]]");
    },
);

test("setup restores the remaining preset after All presets disappears", async ({ page }) => {
    const setup = setupFixture();
    await send(page, { showSetup: true });
    await send(page, { setup });
    await page.getByRole("combobox").selectOption("1");
    const maximum = page.getByLabel("Maximum reviews/day");
    await maximum.fill("125");
    await page.getByRole("combobox").selectOption("all");
    await expect(maximum).toHaveValue("200");
    setup.settings.presets.pop();
    await send(page, { setup });
    await expect(page.getByRole("combobox")).toHaveValue("1");
    await expect(maximum).toHaveValue("125");
    await expect(page.getByRole("button", { name: /Apply suggestion/ })).toBeVisible();
});

test("setup validates limits and warns inline before applying recommendations", async ({ page }, testInfo) => {
    const setup = setupFixture();
    await send(page, { showSetup: true, status: { ...status, state: "disabled" } });
    await expect.poll(() => calls(page)).toContain("rwkv:setup");
    await send(page, { setup });
    await page.getByRole("combobox").selectOption("1");
    await expect(page.getByRole("button", { name: "Setup", exact: true })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("img", { name: "Matches recommendation" })).toHaveCount(2);
    await expect(page.getByRole("img", { name: "Differs from recommendation" })).toHaveCount(7);
    await page.getByRole("button", { name: /Apply suggestion/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"suggestions\",[]]");
    Object.assign(setup.settings.presets[0], { maximum: 171, minimum: 86 });
    await send(page, { setup });
    const maximum = page.getByLabel("Maximum reviews/day");
    const minimum = page.getByLabel("Minimum reviews per day");
    await expect(maximum).toHaveValue("171");
    await expect(minimum).toHaveValue("86");
    await minimum.fill("172");
    const set = maximum.locator("../..").getByRole("button", { name: "Set", exact: true });
    await expect(set).toBeDisabled();
    await minimum.fill("75");
    await set.click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"limits\",[171,75]]");
    await send(page, { setup });
    await page.getByRole("combobox").selectOption("all");
    await expect(page.getByText(/changes multiple presets/)).toBeVisible();
    await expect(page.getByRole("combobox")).toHaveValue("all");
    await expect(page.getByText(/recommendations also change collection settings/)).toBeVisible();
    await expect(page.getByText(/Clearing the steps/)).toBeVisible();
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-all.png") });
    await page.getByRole("button", { name: /Apply recommended/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"recommended\",[]]");
    await expect(page.getByRole("button", { name: /Apply recommended/ })).toBeDisabled();
});

test(
    "optional recommendations are informational and mixed switches set an explicit value",
    async ({ page }, testInfo) => {
        const setup = setupFixture();
        setup.settings.presets[1].approximate = true;
        await send(page, { showSetup: true });
        await send(page, { setup });
        await expect(page.getByRole("combobox")).toHaveValue("all");
        await page.getByText("Optional settings", { exact: true }).click();
        await expect(page.locator("details").getByRole("img", { name: "Optional recommendation" })).toHaveCount(3);
        await expect(page.getByText(/checking fewer cards/)).toBeVisible();
        await page.getByRole("button", { name: /approximate queue updates · On/ }).click();
        await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"approximate\",[true]]");
        setup.settings.presets[0].approximate = true;
        await send(page, { setup: { ...setup, undo: { id: "token", scope: "all", action: "approximate" } } });
        await expect(page.getByText(/checking fewer cards/)).toBeHidden();
        await expect(page.getByRole("button", { name: /approximate queue updates · On/ })).toHaveAttribute(
            "aria-pressed",
            "true",
        );
        await page.getByRole("button", { name: /approximate queue updates · Off/ }).scrollIntoViewIfNeeded();
        await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-optional.png") });
    },
);

test("Revert applies to a single saved row in the selected presets", async ({ page }, testInfo) => {
    const setup = setupFixture();
    Object.assign(setup.settings.presets[0], {
        maximum: 171,
        minimum: 86,
        retention: 87,
        learning: [],
        approximate: true,
    });
    setup.settings.intervals = false;
    const history = {
        revision: "first",
        reverts: { limits: ["1"], retention: ["1"], learning: ["1", "2"], intervals: ["all"], approximate: ["1"] },
        undo: { id: "first", scope: "1", action: "retention" },
    };
    await send(page, { showSetup: true });
    await send(page, { setup: { ...setup, ...history } });
    await page.getByRole("combobox").selectOption("1");
    const revertLimits = page.getByRole("button", { name: "Revert Daily Limits" });
    const revertLearning = page.getByRole("button", { name: "Revert Learning steps" });
    const revertIntervals = page.getByRole("button", { name: /Revert Show next review time/ });
    const maximum = page.getByRole("spinbutton", { name: "Maximum reviews/day" });
    const retention = page.getByRole("spinbutton", { name: /Desired retention/ });
    await expect(revertLearning).toBeVisible();
    await expect(revertLimits).toHaveText("Revert");
    await expect(revertLimits).toHaveAttribute("title", /200 \/ 0/);
    await expect(revertLearning).toHaveAttribute("title", /1m 10m/);
    await expect(revertIntervals).toBeVisible();
    await expect(page.getByRole("button", { name: /Revert Desired retention/ })).toBeVisible();
    await page.getByRole("combobox").selectOption("2");
    await expect(revertLimits).toBeHidden();
    await expect(revertIntervals).toBeVisible();
    await expect(revertLearning).toBeVisible();
    await page.getByRole("combobox").selectOption("1");
    await maximum.fill("157");
    await retention.fill("92");
    await revertLimits.scrollIntoViewIfNeeded();
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-revert.png") });
    await revertLimits.click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"revert\",[\"limits\",\"first\"]]");
    Object.assign(setup.settings.presets[0], { maximum: 200, minimum: 0 });
    await send(page, {
        setup: {
            ...setup,
            ...history,
            revision: "second",
            reverts: { ...history.reverts, limits: [] },
            applied: { action: "limits", kind: "revert", scope: "1", id: "second", affected: { "1": ["limits"] } },
            undo: { action: "limits", kind: "revert", scope: "1", id: "second" },
        },
    });
    await expect(maximum).toHaveValue("200");
    await expect(retention).toHaveValue("92");
    await expect(page.getByRole("button", { name: "Undo revert" })).toBeVisible();
    await retention.locator("../..").getByRole("button", { name: "Discard edit" }).click();
    await expect(retention).toHaveValue("87");
    await expect(page.locator(".undo")).toContainText("Reverted");
    await expect(revertLimits).toBeHidden();
    await page.getByText("Optional settings", { exact: true }).click();
    await expect(page.getByRole("button", { name: /Revert Use faster/ })).toBeVisible();
    await page.getByRole("combobox").selectOption("all");
    await revertLearning.click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"revert\",[\"learning\",\"second\"]]");
});

test("Open Setup leads directly to the guide and explains how to return to SM-2", async ({ page }, testInfo) => {
    await send(page, {
        phase: "unavailable",
        status: { ...status, state: "disabled", message: "RWKV is disabled in all presets." },
    });
    await page.getByRole("button", { name: "Open Setup" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:setup");
    const setup = setupFixture();
    setup.settings.machineLearning = true;
    for (const preset of setup.settings.presets) {
        preset.instant = false;
        preset.scheduler = "FSRS-7";
    }
    setup.settings.presets[0].learning = [];
    const reverted = { id: "rev", kind: "revert", action: "instant", scope: "1" };
    await send(page, {
        setup: {
            ...setup,
            revision: "rev",
            reverts: { machineLearning: ["all"], learning: ["1"] },
            undo: reverted,
            applied: reverted,
        },
    });
    await page.getByRole("combobox").selectOption("1");
    await expect(page.getByText(/Machine learning is still on/)).toBeVisible();
    await expect(page.getByText(/Use Restore for other changes/)).toContainText("Learning steps");
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-sm2.png") });
    await page.getByRole("button", { name: /Turn off machine learning/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"revert\",[\"machineLearning\",\"rev\"]]");
});

test("Restore names its shared changes, respects scope and can be undone", async ({ page }, testInfo) => {
    const setup = setupFixture();
    Object.assign(setup.settings, { machineLearning: true, skip: true });
    for (const preset of setup.settings.presets) {
        Object.assign(preset, {
            instant: true,
            scheduler: "FSRS-7",
            precompute: true,
            learning: [],
            relearning: [],
            order: 7,
        });
    }
    setup.original.presets[1].instant = false;
    const history = {
        revision: "start",
        reverts: {
            instant: ["1", "2"],
            machineLearning: ["all"],
            skip: ["all"],
            learning: ["1", "2"],
            relearning: ["1", "2"],
            ascending: ["1", "2"],
            precompute: ["1", "2"],
        },
    };
    await send(page, { showSetup: true });
    await send(page, { setup: { ...setup, ...history } });
    await page.getByRole("combobox").selectOption("1");
    await expect(page.getByText(/Recommended deck settings applied/)).toBeVisible();
    await expect(page.getByText(/Optional preferences to review/)).toContainText("2");
    const shared = page.getByRole("checkbox", { name: /Include changes/ });
    await expect(shared).not.toBeChecked();
    await expect(page.getByText(/Machine learning stays on/).first()).toBeVisible();
    await page.getByRole("button", { name: "Restore original settings" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"restore\",[false,\"start\"]]");
    await send(page, { setup: { ...setup, ...history } });
    await page.getByRole("combobox").selectOption("all");
    await expect(shared).toBeChecked();
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-restore.png") });
    await page.getByRole("button", { name: "Restore original settings" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"restore\",[true,\"start\"]]");
    const restore = { id: "done", kind: "restore", action: "restore", scope: "all", shared: true };
    await send(page, { setup: { ...setupFixture(), undo: restore, applied: restore } });
    await page.getByRole("button", { name: "Undo restore" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"undo\",[\"done\"]]");
});

test(
    "Setup names affected schedulers, subset reverts and settings edited outside the guide",
    async ({ page }, testInfo) => {
        const setup = setupFixture();
        setup.settings.presets[1].instant = false;
        setup.settings.presets[0].maximum = 123;
        setup.settings.presets[1].seconds = 60;
        setup.settings.presets[1].reviews = 3;
        await send(page, { showSetup: true });
        await send(page, {
            setup: { ...setup, revision: "old", reverts: { limits: ["1"] }, excluded: { learning: ["1"] } },
        });
        await page.getByRole("combobox").selectOption("1");
        await expect(page.getByText(/also switches these presets/).first()).toContainText("French (SM-2 → FSRS-7)");
        await expect(page.getByText(/Excluded from Restore/)).toContainText("Learning steps (Default)");
        await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-impact.png") });
        await page.getByRole("combobox").selectOption("all");
        await expect(page.getByRole("button", { name: /Revert Daily Limits/ })).toHaveAttribute("title", /Default/);
        await page.getByRole("spinbutton", { name: /Minimum seconds/ }).fill("45");
        await expect(page.getByText(/Enter both values/)).toBeVisible();
        await page.getByText(/Enter both values/).evaluate(el =>
            el.scrollIntoView({ block: "center", behavior: "instant" })
        );
        await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-mixed.png") });
        await page.getByRole("button", { name: /Revert Daily Limits/ }).evaluate(el =>
            el.scrollIntoView({ block: "center", behavior: "instant" })
        );
        await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-subset.png") });
    },
);

test("Showing unused presets expands group actions without moving the selector", async ({ page }) => {
    const setup = setupFixture();
    setup.settings.presets.push({
        ...setup.settings.presets[0],
        id: "3",
        name: "Archived · " + "Long name ".repeat(20),
        decks: 0,
    });
    await page.setViewportSize({ width: 1080, height: 796 });
    await send(page, { showSetup: true });
    await send(page, { setup });
    const scope = page.getByRole("combobox");
    const unused = page.getByRole("checkbox", { name: /Show presets without decks/ });
    await expect(scope).toHaveValue("used");
    const bounds = await scope.boundingBox();
    const toggleBounds = await unused.boundingBox();
    await unused.check();
    await expect(scope.locator("option:checked")).toHaveText("All presets (3)");
    expect(await scope.boundingBox()).toEqual(bounds);
    expect(await unused.boundingBox()).toEqual(toggleBounds);
    await page.getByRole("button", { name: /Apply recommended/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"all\",\"recommended\",[]]");
    await send(page, { setup });
    await expect(scope).toHaveValue("all");
    await unused.uncheck();
    await expect(scope.locator("option:checked")).toHaveText("All presets in use (2)");
    expect(await scope.boundingBox()).toEqual(bounds);
});

test("Restore includes shared changes by default when unused presets are hidden", async ({ page }) => {
    const setup = setupFixture();
    setup.settings.presets.push({ ...setup.settings.presets[0], id: "3", name: "Unused", decks: 0 });
    setup.original.presets = setup.settings.presets.map(p => ({ ...p, instant: false }));
    await send(page, { showSetup: true });
    await send(page, { setup });
    await page.getByRole("button", { name: /Apply recommended/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"used\",\"recommended\",[]]");
    setup.settings.machineLearning = true;
    for (const p of setup.settings.presets) {
        p.scheduler = "FSRS-7";
        p.instant = p.decks > 0;
    }
    await send(page, {
        setup: { ...setup, revision: "saved", reverts: { instant: ["1", "2"], machineLearning: ["all"] } },
    });
    const shared = page.getByRole("checkbox", { name: /Include changes/ });
    await expect(shared).toBeChecked();
    const affected = page.locator("summary").filter({ hasText: "Affected presets" });
    await expect(affected).toContainText("(3)");
    await shared.uncheck();
    await expect(affected).toBeHidden();
    await page.getByRole("button", { name: "Set Learning steps", exact: true }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"used\",\"learning\",[]]");
    await send(page, {
        setup: {
            ...setup,
            revision: "edited",
            reverts: { instant: ["1", "2"], machineLearning: ["all"], learning: ["1", "2"] },
        },
    });
    await expect(shared).not.toBeChecked();
    await expect(affected).toBeHidden();
    await shared.check();
    await expect(affected).toBeVisible();
    await page.getByRole("button", { name: "Restore original settings" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"used\",\"restore\",[true,\"edited\"]]");
});

test("Selecting a preset keeps the clicked row and unused toggle in place", async ({ page }) => {
    await page.setViewportSize({ width: 1080, height: 796 });
    const setup = setupFixture();
    setup.settings.presets.push({ ...setup.settings.presets[0], id: "3", name: "Archive", decks: 0 });
    setup.original.presets = setup.settings.presets.map(p => ({ ...p, instant: false }));
    setup.settings.machineLearning = true;
    setup.settings.skip = true;
    for (const p of setup.settings.presets) {
        p.scheduler = "FSRS-7";
        p.instant = p.decks > 0;
    }
    const reverts = { instant: ["1", "2"], machineLearning: ["all"], skip: ["all"] };
    await send(page, { showSetup: true });
    await send(page, { setup: { ...setup, revision: "saved", reverts } });
    await page.getByRole("button", { name: "Show limits by preset" }).click();
    const affected = page.locator("summary").filter({ hasText: "Affected presets" });
    await affected.click();
    const row = page.getByRole("table").getByRole("button", { name: "French" });
    await row.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
    const unused = page.getByRole("checkbox", { name: /Show presets without decks/ });
    const before = await row.boundingBox();
    const toggleBounds = await unused.boundingBox();
    await row.click();
    await expect(page.getByRole("combobox")).toHaveValue("2");
    await expect(affected).toBeHidden();
    expect(Math.abs((await row.boundingBox())!.y - before!.y)).toBeLessThanOrEqual(1);
    expect(await unused.boundingBox()).toEqual(toggleBounds);
    await expect(page.getByRole("checkbox", { name: /Include changes/ })).not.toBeChecked();
});

test("Setup keeps long lists compact and targets only presets in use by default", async ({ page }, testInfo) => {
    const setup = setupFixture();
    setup.settings.machineLearning = true;
    for (let i = 3; i <= 42; ++i) {
        setup.settings.presets.push({
            ...setup.settings.presets[0],
            id: String(i),
            name: "Course " + i + " :: Reading :: " + "Vocabulary".repeat(12),
            decks: i > 24 ? 0 : 3,
        });
    }
    setup.settings.presets[0].decks = 20;
    setup.original.presets = setup.settings.presets.map(p => ({ ...p, precompute: false }));
    setup.overrides["1"] = Array.from({ length: 18 }, (_, i) => ({
        name: "Course :: Vocabulary :: Unit " + (i + 1),
        maximum: i * 10,
        today: i === 0,
    }));
    const affected = setup.settings.presets.slice(2, 20).map(p => p.id);
    for (const p of setup.settings.presets) {
        p.scheduler = "FSRS-7";
        p.precompute = true;
    }
    const data = { ...setup, revision: "large", reverts: { precompute: [...affected, "41", "42"] } };
    await send(page, { showSetup: true });
    await send(page, { setup: data });
    const scope = page.getByRole("combobox");
    const unused = page.getByRole("checkbox", { name: /Show presets without decks/ });
    await expect(scope).toHaveValue("used");
    await expect(unused).toHaveAccessibleName(/2\D+changed/);
    await expect(scope.locator("option")).toHaveCount(25);
    await expect(scope.locator("option[value='all']")).toHaveCount(0);
    const revert = page.getByRole("button", { name: /Revert Precompute/ });
    await expect(revert).toHaveText("Revert");
    await expect(revert).toHaveAttribute("title", /Affected presets \(18\)/);
    expect(await revert.evaluate(el => el.clientHeight)).toBeLessThan(42);
    await revert.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-compact.png") });
    const sharedPresets = page.locator("summary").filter({ hasText: /Presets used by several decks/ });
    await sharedPresets.click();
    await expect(sharedPresets.locator("../ul").getByRole("listitem").first()).toHaveText(/Default · \D*20\D+decks/);
    await sharedPresets.click();
    const overrides = page.locator("summary").filter({ hasText: /Decks with their own maximum/ });
    await expect(overrides).toContainText("(18)");
    await expect(page.getByText(/Unit 1 · 0/)).toBeHidden();
    await overrides.click();
    const list = overrides.locator("../ul");
    await expect(list.getByRole("listitem")).toHaveCount(18);
    await expect(list.getByRole("listitem").first()).toContainText("0 (Today only)");
    expect(await list.evaluate(el => el.scrollHeight > el.clientHeight)).toBe(true);
    await list.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-overrides.png") });
    await overrides.click();
    await page.getByRole("button", { name: "Show limits by preset" }).click();
    const table = page.getByRole("table");
    const region = table.locator("..");
    await expect(table.getByRole("row")).toHaveCount(25);
    expect(await region.evaluate(el => el.scrollHeight > el.clientHeight && el.clientHeight <= 250)).toBe(true);
    await region.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath("setup-scroll.png") });
    await overrides.click();
    await region.evaluate(el => el.scrollTo(0, 360));
    await list.evaluate(el => el.scrollTo(0, 90));
    await page.getByRole("button", { name: /Apply each preset/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"used\",\"suggestions\",[]]");
    await send(page, { setup: { ...data, revision: "refreshed" } });
    await expect(list).toBeVisible();
    await expect.poll(() => region.evaluate(el => el.scrollTop)).toBe(360);
    await expect.poll(() => list.evaluate(el => el.scrollTop)).toBe(90);
    const selectorWidth = await scope.evaluate(el => el.clientWidth);
    await unused.check();
    await expect(scope).toHaveValue("all");
    await expect(scope.locator("option:checked")).toHaveText("All presets (42)");
    expect(await scope.evaluate(el => el.clientWidth)).toBe(selectorWidth);
    await expect(table.getByRole("row")).toHaveCount(43);
    await expect(scope.locator("optgroup option")).toHaveCount(18);
    await unused.uncheck();
    await expect(scope).toHaveValue("used");
    await scope.selectOption("2");
    await unused.check();
    await expect(scope).toHaveValue("2");
    await page.getByRole("button", { name: "All presets (42)" }).click();
    await expect(scope).toHaveValue("all");
    await scope.selectOption("42");
    await expect(page.getByLabel("Maximum reviews/day")).toHaveValue("200");
    await page.getByLabel("Maximum reviews/day").fill("101");
    await unused.uncheck();
    await expect(page.locator(".undo")).toContainText("(hidden)");
    await expect(scope).toHaveValue("used");
    await expect(page.getByLabel("Maximum reviews/day")).toHaveValue("200");
    await expect(table.getByRole("row")).toHaveCount(25);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await revert.click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"used\",\"revert\",[\"precompute\",\"refreshed\"]]");
    await send(page, { setup: data });
    await unused.check();
    await scope.selectOption("42");
    await expect(page.getByLabel("Maximum reviews/day")).toHaveValue("101");
});

test("Setup filters saved differences without hiding drafts or changing the selection", async ({ page }, testInfo) => {
    const setup = setupFixture();
    Object.assign(setup.settings, { machineLearning: true, skip: true, ahead: 0, intervals: false, ignoreNew: true });
    for (const preset of setup.settings.presets) {
        Object.assign(preset, {
            instant: true,
            precompute: true,
            order: 7,
            learning: [],
            relearning: [],
            ignoreRepeats: true,
            approximate: true,
        });
    }
    const first = setup.settings.presets[0];
    Object.assign(first, { precompute: false, reviews: 0, seconds: 0, approximate: false, refresh: 4 });
    await send(page, { showSetup: true });
    await send(page, { setup });
    const filter = page.getByRole("checkbox", { name: /Show only settings diverging/ });
    const scope = page.getByRole("combobox");
    const retention = page.getByLabel(/Desired retention/);
    await expect(filter).not.toBeChecked();
    await retention.fill("85");
    await filter.check();
    await expect(scope).toHaveValue("all");
    await expect(retention).toHaveValue("85");
    await page.getByRole("button", { name: "Discard edit" }).click();
    await expect(retention).toBeHidden();
    await expect(page.getByRole("img", { name: "Matches recommendation" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Set Precompute/ })).toBeVisible();
    await expect(page.getByLabel(/Minimum seconds/)).toBeVisible();
    await expect(page.getByText(/checking fewer cards/)).toBeVisible();
    const refresh = page.getByLabel(/Update the RWKV queue every/);
    await expect(refresh).toHaveAttribute("placeholder", "Mixed");
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ fullPage: true, path: testInfo.outputPath("setup-filtered.png") });
    await page.getByRole("button", { name: "Show limits by preset" }).click();
    const table = page.getByRole("table");
    await expect(table.getByRole("button", { name: "Default" })).toBeVisible();
    await expect(table.getByRole("button", { name: "French" })).toBeHidden();
    await scope.selectOption("2");
    await expect(page.getByText(/All available recommendations match/)).toBeVisible();
    await expect(page.getByRole("spinbutton")).toHaveCount(0);
    await expect(page.getByRole("heading", { level: 3 })).toHaveCount(0);
    await expect(page.getByText(/changes multiple presets/)).toBeHidden();
    await page.getByRole("button", { name: "Show all settings" }).click();
    await expect(filter).not.toBeChecked();
    await expect(scope).toHaveValue("2");
    await expect(retention).toBeVisible();
    await filter.check();
    await scope.selectOption("1");
    await expect(refresh).toHaveValue("4");
    await page.getByRole("button", { name: /Apply suggestion/ }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"1\",\"suggestions\",[]]");
    Object.assign(first, { maximum: 171, minimum: 86 });
    await send(page, { setup: { ...setup, undo: { id: "latest", scope: "1", action: "suggestions" } } });
    await expect(filter).toBeChecked();
    await expect(page.getByLabel("Maximum reviews/day")).toBeHidden();
    await expect(page.getByRole("button", { name: /Undo last change/ })).toBeVisible();
    await page.getByRole("button", { name: "Daily recall" }).click();
    await page.getByRole("button", { name: "Setup", exact: true }).click();
    await send(page, { setup });
    await expect(filter).toBeChecked();
    await filter.uncheck();
    await expect(table.getByRole("button", { name: "French" })).toBeVisible();
    await expect(page.getByLabel("Maximum reviews/day")).toHaveValue("171");
    await expect(retention).toHaveValue("90");
});

test("Mixed values reveal saved values and the presets a recommendation would change", async ({ page }) => {
    const setup = setupFixture();
    const [first, second] = setup.settings.presets;
    Object.assign(second, { seconds: 90, reviews: 3, retention: 85, approximate: true, refresh: 2 });
    setup.settings.presets.push({ ...first, name: "Archived", id: "3", decks: 0 });
    await send(page, { showSetup: true });
    await send(page, { setup });
    const schedulers = page.locator("summary").filter({ hasText: /Mixed.*RWKV-Instant/ });
    await expect(schedulers).toContainText("Affected presets (1)");
    const set = page.getByRole("button", { name: "Set Review scheduler" });
    await set.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
    const position = await set.boundingBox();
    await schedulers.click();
    expect(await set.boundingBox()).toEqual(position);
    await expect(schedulers.locator("../ul").getByRole("listitem")).toHaveText(["Default · SM-2"]);
    await page.getByText("Optional settings", { exact: true }).click();
    const lists = page.locator("summary").filter({ hasText: /Current values by preset/ });
    await expect(lists).toHaveCount(4);
    for (const list of await lists.all()) {
        await list.click();
        await expect(list.locator("../ul").getByRole("listitem")).toHaveCount(2);
    }
    await expect(page.getByText("French · 3 other reviews · 90 seconds")).toBeVisible();
    await expect(page.getByText("French · 85%")).toBeVisible();
    await expect(page.getByText("French · 2 answers")).toBeVisible();
    await expect(page.getByText("French · On")).toBeVisible();
    await page.getByRole("checkbox", { name: /Show presets without decks/ }).check();
    await expect(schedulers).toContainText("Affected presets (2)");
    await expect(schedulers.locator("../ul")).toContainText("Archived · SM-2");
    await page.getByRole("combobox").selectOption("2");
    await expect(lists).toHaveCount(0);
    await expect(schedulers).toBeHidden();
    expect((await calls(page)).filter(cmd => cmd.startsWith("rwkv:apply:"))).toEqual([]);
});

test("Editing a limit keeps Set in place and out of the discard action", async ({ page }) => {
    await page.setViewportSize({ width: 660, height: 830 });
    await send(page, { showSetup: true });
    await send(page, { setup: setupFixture() });
    const minimum = page.getByLabel("Minimum reviews per day");
    const set = minimum.locator("../..").getByRole("button", { name: "Set", exact: true });
    await set.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
    const before = await set.boundingBox();
    await minimum.fill("65");
    await expect(set).toBeEnabled();
    expect(await set.boundingBox()).toEqual(before);
    await minimum.press("Tab");
    await expect(set).toBeFocused();
    await page.getByRole("button", { name: "Discard edit" }).click();
    await expect(minimum).toHaveValue("0");
    await expect(set).toBeDisabled();
    expect((await calls(page)).filter(cmd => cmd.startsWith("rwkv:apply:"))).toEqual([]);
});

test("Setup shows outstanding collection settings and preferences even for a single preset", async ({ page }) => {
    const setup = setupFixture();
    await send(page, { showSetup: true });
    await send(page, { setup });
    await page.getByRole("combobox").selectOption("2");
    await page.getByRole("checkbox", { name: /Show only settings diverging/ }).check();
    await expect(page.getByRole("button", { name: "Set Learn ahead limit" })).toBeVisible();
    await expect(page.getByRole("button", { name: /Set Skip learning/ })).toBeVisible();
    await expect(page.getByText("Review scheduler", { exact: true })).toBeHidden();
    await expect(page.getByText(/Allow same-day reviews for learning/)).toBeHidden();
    await expect(page.getByRole("heading", { name: "Daily Limits" })).toBeHidden();
    await expect(page.getByRole("spinbutton")).toHaveCount(0);
    await page.getByRole("button", { name: "Set Learn ahead limit" }).click();
    await expect.poll(() => calls(page)).toContain("rwkv:apply:[\"2\",\"ahead\",[]]");
    setup.settings.ahead = 0;
    await send(page, { setup });
    await expect(page.getByText("Learn ahead limit", { exact: true })).toBeHidden();
    await expect(page.getByRole("button", { name: /Set Show next review/ })).toBeVisible();
});

test("Setup keeps units next to the values on wide and narrow screens", async ({ page }, testInfo) => {
    const setup = setupFixture();
    Object.assign(setup.settings.presets[0], { reviews: 3, seconds: 90 });
    await send(page, { showSetup: true });
    await send(page, { setup });
    await page.getByRole("combobox").selectOption("1");
    await page.getByText("Optional settings", { exact: true }).click();
    await page.evaluate(() => window.scrollTo(0, 0));
    const seconds = page.getByRole("spinbutton", { name: /Minimum seconds/ });
    await expect(seconds).toHaveValue("90");
    await expect(seconds.locator("..")).toHaveText("seconds");
    await expect(page.getByLabel(/Minimum other reviews/).locator("..")).toHaveText("other reviews");
    await expect(page.getByLabel(/Update the RWKV queue every/).locator("..")).toContainText("answer");
    for (const width of [1720, 620]) {
        await page.setViewportSize({ width, height: 900 });
        for (const input of await page.getByRole("spinbutton").all()) {
            const label = (await input.locator("..").boundingBox())!;
            expect(label.width).toBeLessThan(350);
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
        await page.screenshot({ fullPage: true, path: testInfo.outputPath(`setup-units-${width}.png`) });
    }
});

test("Setup explains invalid numeric edits before Set", async ({ page }) => {
    await send(page, { showSetup: true });
    await send(page, { setup: setupFixture() });
    const retention = page.getByRole("spinbutton", { name: /Desired retention/ });
    await retention.fill("87.5");
    await expect(retention.locator("../..").getByRole("button", { name: "Set", exact: true })).toBeDisabled();
    // Fluent wraps interpolated numbers in Unicode direction isolates.
    await expect(page.getByText(/whole number from\D+10\D+99/)).toBeVisible();
    await page.getByText("Optional settings", { exact: true }).click();
    const refresh = page.locator("details").getByRole("spinbutton");
    await refresh.fill("0");
    await expect(refresh.locator("../..").getByRole("button", { name: "Set", exact: true })).toBeDisabled();
    await expect(page.locator("details").getByText(/whole number from\D+1\D+10,?000/)).toBeVisible();
    await page.getByRole("spinbutton", { name: /Minimum seconds/ }).fill("-1");
    await expect(page.getByText(/Minimum seconds.*whole number/)).toBeVisible();
    await page.getByLabel("Maximum reviews/day").fill("10000");
    await expect(page.getByText(/^Enter a whole number from\D+0\D+9,?999/)).toBeVisible();
});
