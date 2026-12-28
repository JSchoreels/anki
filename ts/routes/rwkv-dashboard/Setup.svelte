<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script context="module" lang="ts">
    interface Preset {
        id: string;
        name: string;
        decks: number;
        instant: boolean;
        scheduler: string;
        fsrsScheduler: string;
        order: number;
        learning: number[];
        relearning: number[];
        reviews: number;
        seconds: number;
        precompute: boolean;
        maximum: number;
        minimum: number;
        retention: number;
        ignoreRepeats: boolean;
        refresh: number;
        approximate: boolean;
    }
    const numericGroups: Record<string, (keyof Values)[]> = {
        limits: ["maximum", "minimum"],
        spacing: ["reviews", "seconds"],
        retention: ["retention"],
        refresh: ["refresh"],
    };
    const numericFields = Object.values(numericGroups).flat();
    type Values = Record<
        "maximum" | "minimum" | "reviews" | "seconds" | "retention" | "refresh",
        number | undefined
    >;
    type Draft = Partial<Values>;
    export type SetupDrafts = Map<string, Draft>;

    interface Change {
        id: string;
        scope: string;
        action: string;
        kind?: string;
        shared?: boolean;
        affected?: Record<string, string[]>;
    }

    // Only retire conflicting edits once the backend confirms success.
    export function reconcileDrafts(drafts: SetupDrafts, data: SetupData) {
        const change = data.undone ?? data.applied;
        if (!change) {
            return;
        }
        for (const [id, draft] of drafts) {
            const rows = data.settings.presets
                .filter((p) => inScope(id, p))
                .flatMap((p) => change.affected?.[p.id] ?? []);
            for (const row of rows) {
                for (const field of numericGroups[row] ?? []) {
                    delete draft[field];
                }
            }
            if (!Object.keys(draft).length) {
                drafts.delete(id);
            }
        }
    }

    function inScope(scope: string, p: Preset) {
        return scope === "all" || (scope === "used" && p.decks > 0) || scope === p.id;
    }

    export interface SetupData {
        original: SetupData["settings"];
        overrides: Record<string, { name: string; maximum: number; today: boolean }[]>;
        applied?: Change;
        undone?: Change;
        settings: {
            presets: Preset[];
            machineLearning: boolean;
            skip: boolean;
            sameDay: boolean;
            ignoreNew: boolean;
            ahead: number;
            intervals: boolean;
            remaining: boolean;
        };
        suggestions: Record<string, number>;
        reverts: Record<string, string[]>;
        excluded: Record<string, string[]>;
        revision: string | null;
        undo: Change | null;
    }
</script>

<script lang="ts">
    import * as tr from "@generated/ftl";
    import { tick } from "svelte";
    import { reviewOrderChoices } from "../deck-options/choices";
    import RevertButton, { type Reverts } from "./RevertButton.svelte";
    import SetupRows from "./SetupRows.svelte";
    import SetupList, { type ListState, rememberScroll } from "./SetupList.svelte";
    import { bridgeCommand } from "@tslib/bridgecommand";

    export let data: SetupData;
    export let scope: string;
    export let showUnused: boolean;
    export let differencesOnly: boolean;
    export let showLimits: boolean;
    export let showOptional: boolean;
    export let drafts: SetupDrafts;
    export let lists: Map<string, ListState>;
    export let restoreShared: Map<string, boolean>;
    function list(key: string): ListState {
        let state = lists.get(key);
        if (!state) {
            state = { open: false, top: 0, left: 0 };
            lists.set(key, state);
        }
        return state;
    }
    const settings = data.settings;
    const presets = settings.presets;
    const used = presets.filter((p) => p.decks > 0);
    const unused = presets.filter((p) => !p.decks);
    const canFilter = used.length > 0 && unused.length > 0;
    const changedIds = new Set(Object.values(data.reverts).flat());
    const changedUnused = unused.filter((p) => changedIds.has(p.id)).length;
    const groupFor = (show: boolean) => (canFilter && !show ? "used" : "all");
    $: group = groupFor(showUnused);
    $: visible = canFilter && !showUnused ? used : presets;
    const on = tr.statisticsRwkvSetupOn();
    const off = tr.statisticsRwkvSetupOff();
    const none = tr.statisticsRwkvSetupNone();
    const other = tr.statisticsRwkvSetupOther();
    const toggle = (value: boolean) => (value ? on : off);
    const steps = (values: number[]) =>
        values.length ? values.map((v) => v + "m").join(" ") : none;
    const choices = [
        {
            key: "instant",
            reason: tr.statisticsRwkvSetupWhyInstant(),
            label: tr.deckConfigSchedulerReview(),
            target: "RWKV-Instant",
            read: (p: Preset) => (p.instant ? "RWKV-Instant" : p.scheduler),
        },
        {
            key: "ascending",
            reason: tr.statisticsRwkvSetupWhyOrder(),
            label: tr.deckConfigReviewSortOrder(),
            target: tr.deckConfigSortOrderRetrievabilityAscending(),
            read: (p: Preset) =>
                reviewOrderChoices(true).find((choice) => choice.value === p.order)
                    ?.label ?? other,
        },
        {
            key: "learning",
            reason: tr.statisticsRwkvSetupWhyLearning(),
            label: tr.deckConfigLearningSteps(),
            target: none,
            read: (p: Preset) => steps(p.learning),
        },
        {
            key: "relearning",
            reason: tr.statisticsRwkvSetupWhyRelearning(),
            label: tr.deckConfigRelearningSteps(),
            target: none,
            read: (p: Preset) => steps(p.relearning),
        },
        {
            key: "precompute",
            reason: tr.statisticsRwkvSetupWhyPrecompute(),
            label: tr.deckConfigRwkvReviewPrecomputeNextCard(),
            target: on,
            read: (p: Preset) => toggle(p.precompute),
        },
    ];
    const shared = [
        {
            key: "machineLearning",
            reason: tr.statisticsRwkvSetupWhyMachine(),
            label: tr.deckConfigSchedulerEnableFsrs(),
            current: toggle(settings.machineLearning),
            target: on,
        },
        {
            key: "skip",
            reason: tr.statisticsRwkvSetupWhySkip(),
            label: tr.deckConfigStudySkipSteps(),
            current: toggle(settings.skip),
            target: on,
        },
        {
            key: "sameDay",
            reason: tr.statisticsRwkvSetupWhySameDay(),
            label: tr.deckConfigStudyAllowSteps(),
            current: toggle(settings.sameDay),
            target: on,
        },
    ];
    const preferences = [
        {
            key: "ahead",
            reason: tr.statisticsRwkvSetupWhyAhead(),
            label: tr.preferencesLearnAheadLimit(),
            current: settings.ahead / 60 + " min",
            target: "0 min",
        },
        {
            key: "intervals",
            reason: tr.statisticsRwkvSetupWhyIntervals(),
            label: tr.preferencesShowNextReviewTimeAboveAnswer(),
            current: toggle(settings.intervals),
            target: off,
        },
    ];
    if (presets.length === 1) {
        scope = presets[0].id;
    } else if (
        !presets.some((p) => p.id === scope && (p.decks || showUnused || !canFilter))
    ) {
        scope = groupFor(showUnused);
    }
    function toggleUnused() {
        showUnused = !showUnused;
        if (
            scope === "used" ||
            scope === "all" ||
            (!showUnused && unused.some((p) => p.id === scope))
        ) {
            scope = groupFor(showUnused);
        }
    }
    async function selectPresetRow(id: string, button: HTMLButtonElement) {
        // Changing scope can add or remove warnings above the limits table.
        const top = button.getBoundingClientRect().top;
        scope = id;
        await tick();
        if (button.isConnected) {
            window.scrollBy({
                top: button.getBoundingClientRect().top - top,
                behavior: "instant",
            });
        }
    }
    $: selected = presets.filter((p) => inScope(scope, p));
    $: preset = selected.length === 1 ? selected[0] : undefined;
    $: suggestion = preset && data.suggestions[preset.id];
    $: matchesLimits = preset && matches(preset);
    function common<T>(selection: Preset[], read: (p: Preset) => T): T | undefined {
        const first = read(selection[0]);
        return selection.every((p) => read(p) === first) ? first : undefined;
    }
    function numericValues(selection: Preset[]): Values {
        const values = {} as Values;
        for (const field of numericFields) {
            values[field] = common(selection, (p) => p[field]);
        }
        return values;
    }
    // A blank mixed field is never copied from the first preset.
    $: current = numericValues(selected);
    $: inputs = { ...current, ...drafts.get(scope) };
    $: maximum = inputs.maximum;
    $: minimum = inputs.minimum;
    $: retention = inputs.retention;
    $: reviews = inputs.reviews;
    $: seconds = inputs.seconds;
    $: refresh = inputs.refresh;
    $: values = { maximum, minimum, retention, reviews, seconds, refresh };
    function remember(key: string, values: Values, current: Values): Draft {
        const edits: Draft = {};
        for (const field of numericFields) {
            if (values[field] !== current[field]) {
                edits[field] = values[field];
            }
        }
        if (Object.keys(edits).length) {
            drafts.set(key, edits);
        } else {
            drafts.delete(key);
        }
        return edits;
    }
    $: edits = remember(scope, values, current);
    const mixed = tr.statisticsRwkvSetupMixed();
    $: rows = choices.map(({ read, ...row }) => {
        const values = selected.map(read);
        if (values.every((value) => value === values[0])) {
            return { ...row, current: values[0] };
        }
        const items = values.flatMap((value, index) =>
            value === row.target ? [] : [selected[index].name + " · " + value],
        );
        return { ...row, current: mixed, affected: { state: list(row.key), items } };
    });
    $: noGap = selected.some((p) => !p.reviews && !p.seconds);
    const differs = (row: { current: string; target: string }) =>
        row.current !== row.target;
    $: deckChanges = rows.filter(differs);
    const sharedDifferences = shared.filter(differs);
    $: changes = [...deckChanges, ...sharedDifferences];
    $: options = [
        {
            key: "ignoreRepeats",
            label: tr.deckConfigSameDayReviewsIgnoreReviewLimit(),
            value: common(selected, (p) => p.ignoreRepeats),
            hint: tr.statisticsRwkvSetupRepeats(),
            shared: false,
        },
        {
            key: "approximate",
            label: tr.deckConfigRwkvReviewCandidateRefresh(),
            value: common(selected, (p) => p.approximate),
            hint: tr.statisticsRwkvSetupApproximate(),
            shared: false,
        },
        {
            key: "ignoreNew",
            label: tr.deckConfigNewCardsIgnoreReviewLimit(),
            value: settings.ignoreNew,
            hint: tr.statisticsRwkvSetupNew(),
            shared: true,
        },
        {
            key: "remaining",
            label: tr.preferencesShowRemainingCardCount(),
            value: settings.remaining,
            hint: tr.statisticsRwkvSetupCounts(),
            shared: true,
        },
    ];
    const valid = (value: number | undefined, min: number, max: number) =>
        value !== undefined && Number.isInteger(value) && value >= min && value <= max;
    const wholeNumberHint = (low: number, high: number) =>
        tr.statisticsRwkvSetupWhole({ low: String(low), high: String(high) });
    const matches = (p: Preset) =>
        p.maximum === data.suggestions[p.id] &&
        p.minimum === Math.round(data.suggestions[p.id] / 2);
    const differentLimits = (p: Preset) => data.suggestions[p.id] && !matches(p);
    $: limitChanges = selected.filter(differentLimits);
    $: canSuggest = limitChanges.length > 0;
    $: comparedPresets =
        differencesOnly && canSuggest ? visible.filter(differentLimits) : visible;
    let saving = false;
    function apply(key: string, args: (number | boolean | string | undefined)[] = []) {
        if (!saving && !args.includes(undefined)) {
            saving = true;
            bridgeCommand("rwkv:apply:" + JSON.stringify([scope, key, args]));
        }
    }
    const labelByRow: Record<string, string> = {
        recommended: tr.statisticsRwkvSetupApply(),
        spacing: tr.deckConfigRwkvRepeatSpacingTitle(),
        limits: tr.deckConfigDailyLimits(),
        suggestions: tr.deckConfigDailyLimits(),
        retention: tr.deckConfigDesiredRetention(),
        refresh: tr.deckConfigRwkvReviewRefreshInterval(),
        restore: tr.statisticsRwkvSetupRestore(),
        ignoreRepeats: tr.deckConfigSameDayReviewsIgnoreReviewLimit(),
        approximate: tr.deckConfigRwkvReviewCandidateRefresh(),
        ignoreNew: tr.deckConfigNewCardsIgnoreReviewLimit(),
        remaining: tr.preferencesShowRemainingCardCount(),
    };
    for (const row of [...choices, ...shared, ...preferences]) {
        labelByRow[row.key] = row.label;
    }
    const sharedKeys = [...shared, ...preferences]
        .map((r) => r.key)
        .concat(["ignoreNew", "remaining"]);
    const original = data.original ?? settings;
    const active = (p: Preset) => p.instant || p.scheduler === "RWKV-Curve";
    const needsMachineLearning = presets.some(active);
    const changedMachineLearning = !!data.reverts?.machineLearning;
    const originalPreset = new Map(original.presets.map((p) => [p.id, p]));
    const sharedChanges = sharedKeys.filter((key) => data.reverts?.[key]);
    const preferenceDifferences = preferences.filter(differs);
    const last = data.undone ?? data.applied ?? data.undo;
    function feedback() {
        if (data.undone) {
            return tr.statisticsRwkvSetupUndone();
        }
        if (!data.applied) {
            return tr.statisticsRwkvSetupLast();
        }
        if (data.applied.kind === "restore") {
            return tr.statisticsRwkvSetupRestored();
        }
        if (data.applied.kind === "revert") {
            return tr.statisticsRwkvSetupReverted();
        }
        return tr.statisticsRwkvSetupSaved();
    }
    function undoText(kind?: string) {
        if (kind === "restore") {
            return tr.statisticsRwkvSetupUndoRestore();
        }
        if (kind === "revert") {
            return tr.statisticsRwkvSetupUndoRevert();
        }
        return tr.statisticsRwkvSetupUndo();
    }
    function scopeName(id: string) {
        if (id === "used") {
            return tr.statisticsRwkvSetupUsed();
        }
        return id === "all"
            ? tr.statisticsRwkvSetupAll()
            : (presets.find((p) => p.id === id)?.name ?? "");
    }
    function changeLabel(change: Change) {
        const global = sharedKeys.includes(change.action);
        return [
            labelByRow[change.action],
            global ? "" : scopeName(change.scope),
            global || change.shared ? tr.statisticsRwkvSetupShared() : "",
        ]
            .filter(Boolean)
            .join(" · ");
    }
    function presetValue(row: string, old: Preset) {
        switch (row) {
            case "spacing":
                return [
                    old.reviews +
                        " " +
                        tr.statisticsRwkvSetupOtherReviews({ count: old.reviews }),
                    old.seconds +
                        " " +
                        tr.deckConfigRwkvRepeatSecondsUnit({ count: old.seconds }),
                ].join(" · ");
            case "limits":
                return old.maximum + " / " + old.minimum;
            case "retention":
                return old.retention + "%";
            case "refresh":
                return (
                    old.refresh +
                    " " +
                    tr.statisticsRwkvSetupAnswers({ count: old.refresh })
                );
            case "ignoreRepeats":
                return toggle(old.ignoreRepeats);
            case "approximate":
                return toggle(old.approximate);
        }
    }
    function originalValue(row: string, p: Preset) {
        const old = originalPreset.get(p.id) ?? p;
        if (row === "instant") {
            return old.instant ? "RWKV-Instant" : p.scheduler;
        }
        if (row === "ahead") {
            return original.ahead / 60 + " min";
        }
        const choice = choices.find((c) => c.key === row);
        if (choice) {
            return choice.read(old);
        }
        return (
            presetValue(row, old) ??
            toggle(Boolean(original[row as keyof typeof original]))
        );
    }
    function currentValues(row: string, selection: Preset[]) {
        return {
            state: list(row),
            label: tr.statisticsRwkvSetupCurrentValues(),
            items: selection.map((p) => p.name + " · " + presetValue(row, p)),
        };
    }
    function rowReverts(selection: Preset[]) {
        const reverts: Reverts = new Map();
        const revision = data.revision;
        if (!revision) {
            return reverts;
        }
        for (const [row, targets] of Object.entries(data.reverts)) {
            if (row === "machineLearning" && needsMachineLearning) {
                continue;
            }
            const affected = selection.filter(
                (p) => targets.includes("all") || targets.includes(p.id),
            );
            if (!affected.length) {
                continue;
            }
            const value = common(affected, (p) => originalValue(row, p));
            const text =
                value === undefined
                    ? tr.statisticsRwkvSetupRevertEach()
                    : tr.statisticsRwkvSetupRevertTo({ value });
            let hint = text;
            if (affected.length !== selection.length) {
                hint += ` · ${tr.statisticsRwkvSetupAffected()} (${affected.length})`;
                if (affected.length <= 3) {
                    hint += "\n" + affected.map((p) => p.name).join("\n");
                }
            }
            reverts.set(row, {
                hint,
                run: () => apply("revert", [row, revision]),
            });
        }
        return reverts;
    }
    $: reverts = rowReverts(selected);
    const allNames = presets.map((p) => p.name);
    const switches = (other: Preset[]) =>
        other
            .filter((p) => !p.instant && p.scheduler === "SM-2")
            .map((p) => p.name + " (SM-2 → " + p.fsrsScheduler + ")");
    $: otherSchedulers = switches(presets.filter((p) => !selected.includes(p)));
    $: previouslySm2 =
        changedMachineLearning &&
        selected.some(
            (p) => p.instant && originalPreset.get(p.id)?.scheduler === "SM-2",
        );
    $: excluded = Object.entries(data.excluded ?? {}).flatMap(([key, ids]) => {
        const affected = selected.filter((p) => ids.includes(p.id));
        if (ids.includes("all")) {
            return [labelByRow[key]];
        }
        return affected.map((p) => labelByRow[key] + " (" + p.name + ")");
    });
    $: includeShared =
        restoreShared.get(scope) ??
        (scope === "all" || scope === "used" || presets.length === 1);
    $: keepMachineLearning =
        changedMachineLearning &&
        presets.some((p) =>
            active(selected.includes(p) ? (originalPreset.get(p.id) ?? p) : p),
        );
    $: sharedToRestore = sharedChanges.filter(
        (k) => k !== "machineLearning" || !keepMachineLearning,
    );
    $: localChanges = Array.from(reverts.keys()).filter(
        (row) => !sharedKeys.includes(row),
    );
    $: sharedPresets = selected.filter((p) => p.decks > 1);
    $: sharedSuggestion = canSuggest
        ? limitChanges.some((p) => p.decks > 1)
        : sharedPresets.some((p) => data.suggestions[p.id]);
    $: suggestionDescription = [
        sharedSuggestion && "shared-limits",
        !preset && "suggestion-count",
    ]
        .filter(Boolean)
        .join(" ");
    $: overrides = selected.flatMap((p) => data.overrides?.[p.id] ?? []);
    function dirtyGroups(draft: Draft) {
        return Object.keys(numericGroups).filter((key) =>
            numericGroups[key].some((field) => field in draft),
        );
    }
    $: dirty = dirtyGroups(edits);
    // Keep unsaved inputs accessible even if their saved values match.
    $: visibleShared = differencesOnly ? sharedDifferences : shared;
    $: visiblePreferences = differencesOnly ? preferenceDifferences : preferences;
    $: visibleOptions = differencesOnly ? options.filter((o) => !o.value) : options;
    $: showRefresh =
        !differencesOnly || current.refresh !== 1 || dirty.includes("refresh");
    $: showSpacing = !differencesOnly || noGap || dirty.includes("spacing");
    $: showDaily = !differencesOnly || canSuggest || dirty.includes("limits");
    $: showRetention = !differencesOnly || dirty.includes("retention");
    $: showOptions = visibleOptions.length > 0 || showRefresh;
    $: hasMixed =
        rows.some((row) => row.current === mixed) ||
        visibleOptions.some((option) => option.value === undefined) ||
        (showSpacing &&
            (current.reviews === undefined || current.seconds === undefined)) ||
        (showDaily &&
            (current.maximum === undefined || current.minimum === undefined)) ||
        (showRefresh && current.refresh === undefined) ||
        (showRetention && current.retention === undefined);
    $: noDifferences =
        differencesOnly &&
        !changes.length &&
        !showSpacing &&
        !showDaily &&
        !showRetention &&
        !visiblePreferences.length &&
        !showOptions;
    function draftNames(currentScope: string, local: string[], hidingUnused: boolean) {
        const names = local.map((key) => labelByRow[key]);
        const elsewhere = Array.from(drafts.keys())
            .filter((key) => key !== currentScope)
            .map((key) => {
                const name = scopeName(key);
                const hidden = hidingUnused
                    ? unused.some((p) => inScope(key, p))
                    : key === "used";
                return hidden
                    ? name + " (" + tr.statisticsRwkvSetupHidden() + ")"
                    : name;
            })
            .filter(Boolean);
        if (names.length) {
            names.push(scopeName(currentScope));
        }
        return [...names, ...elsewhere].join(" · ");
    }
    $: unsaved = draftNames(scope, dirty, canFilter && !showUnused);
    function discard(row: string) {
        if (row === "limits") {
            maximum = current.maximum;
            minimum = current.minimum;
        }
        if (row === "spacing") {
            reviews = current.reviews;
            seconds = current.seconds;
        }
        if (row === "refresh") {
            refresh = current.refresh;
        }
        if (row === "retention") {
            retention = current.retention;
        }
    }
</script>

{#snippet fieldActions(row: string, isValid: boolean)}
    <button
        disabled={!isValid || !dirty.includes(row)}
        on:click={() =>
            apply(
                row,
                numericGroups[row].map((field) => values[field]),
            )}
    >
        {tr.statisticsRwkvSetupSet()}
    </button>
    <RevertButton {reverts} name={row} label={labelByRow[row]} />
    {#if dirty.includes(row)}
        <span class="draft-actions">
            <small class="warning">{tr.statisticsRwkvSetupUnsaved()}</small>
            <button on:click={() => discard(row)}>
                {tr.statisticsRwkvSetupDiscard()}
            </button>
        </span>
    {/if}
{/snippet}

<div class="bar">
    <h2>{tr.statisticsRwkvSetupTitle()}</h2>
    <label class="filter">
        <input type="checkbox" bind:checked={differencesOnly} disabled={saving} />
        {tr.statisticsRwkvSetupDifferences()}
    </label>
</div>
<p>
    {differencesOnly ? tr.statisticsRwkvSetupFiltered() : tr.statisticsRwkvSetupGuide()}
    {tr.statisticsRwkvSetupAuto()}
</p>
<fieldset disabled={saving}>
    <div class="bar scope">
        <label>
            {tr.statisticsRwkvSetupScope()}
            <select bind:value={scope}>
                {#if presets.length > 1}
                    <option value={group}>
                        {scopeName(group)} ({visible.length})
                    </option>
                {/if}
                {#each used as p}<option value={p.id}>{p.name}</option>{/each}
                {#if unused.length && (showUnused || !canFilter)}
                    <optgroup label={tr.statisticsRwkvSetupUnused()}>
                        {#each unused as p}<option value={p.id}>{p.name}</option>{/each}
                    </optgroup>
                {/if}
            </select>
        </label>
        {#if canFilter}
            <label class="unused">
                <input type="checkbox" checked={showUnused} on:change={toggleUnused} />
                {tr.statisticsRwkvSetupShowUnused()} ({unused.length})
                {#if changedUnused}
                    <span class="info">
                        · {tr.statisticsRwkvSetupEditedCount({ count: changedUnused })}
                    </span>
                {/if}
            </label>
        {/if}
        {#if selected.length > 1 && !noDifferences}
            <small class="warning">⚠ {tr.statisticsRwkvSetupMultiple()}</small>
        {:else if visible.length > 1 && scope !== group}
            <button on:click={() => (scope = group)}>
                {scopeName(group)} ({visible.length})
            </button>
        {/if}
    </div>
    {#if !noDifferences && (preset || hasMixed)}
        <small>
            {preset ? tr.statisticsRwkvSetupDecks() : tr.statisticsRwkvSetupPersonal()}
        </small>
    {/if}
    {#if noDifferences}
        <div class="bar recommend">
            <strong class="ok" role="status">
                ✓ {tr.statisticsRwkvSetupNoDifferences()}
            </strong>
            <button on:click={() => (differencesOnly = false)}>
                {tr.statisticsRwkvSetupShowAll()}
            </button>
        </div>
    {:else if !differencesOnly || changes.length || noGap}
        <div class="recommend">
            <div class="bar">
                {#if changes.length || noGap}
                    <button class="primary" on:click={() => apply("recommended")}>
                        {tr.statisticsRwkvSetupApply()}
                    </button>
                {:else}
                    <strong class="ok">✓ {tr.statisticsRwkvSetupComplete()}</strong>
                {/if}
            </div>
            {#if changes.length || noGap}
                <small>{tr.statisticsRwkvSetupExcludes()}</small>
            {:else if preferenceDifferences.length}
                <small class="info">
                    {tr.statisticsRwkvSetupPreferencesLeft()} · {preferenceDifferences.length}
                </small>
            {/if}
            <SetupList
                state={list("sharedChanges")}
                warning
                inlineSingle
                label={tr.statisticsRwkvSetupBulk()}
                items={sharedDifferences.map((r) => r.label)}
            />
            {#if !settings.machineLearning}
                <SetupList
                    state={list("otherSchedulers")}
                    warning
                    inlineSingle
                    label={tr.statisticsRwkvSetupSwitches()}
                    items={otherSchedulers}
                />
            {/if}
            {#if changes.some((row) => ["learning", "relearning"].includes(row.key))}
                <small class="warning">⚠ {tr.statisticsRwkvSetupSteps()}</small>
            {/if}
        </div>
    {/if}
    {#if deckChanges.length || showSpacing}
        <h3>{tr.statisticsRwkvSetupPresetSettings()}</h3>
    {/if}
    {#if previouslySm2 && !differencesOnly}
        <small class="info">{tr.statisticsRwkvSetupOriginalSm2()}</small>
    {:else if !settings.machineLearning && selected.some((p) => !p.instant)}
        <small>{tr.statisticsRwkvSetupInstant()}</small>
    {:else if !differencesOnly && changedMachineLearning && !needsMachineLearning}
        <div class="bar hint">
            <span>
                {tr.statisticsRwkvSetupBack()}
                {#if localChanges.length}
                    <small>
                        {tr.statisticsRwkvSetupStillChanged()}
                        {localChanges.map((k) => labelByRow[k]).join(", ")}
                    </small>
                {/if}
            </span>
            <button on:click={() => reverts.get("machineLearning")?.run()}>
                {tr.statisticsRwkvSetupSm2()}
            </button>
        </div>
    {/if}
    <SetupRows {reverts} rows={differencesOnly ? deckChanges : rows} {apply} />
    {#if showSpacing}
        <div class="row spacing">
            <span
                role="img"
                class:info={noGap}
                class="mark"
                aria-label={noGap
                    ? tr.statisticsRwkvSetupWarning()
                    : tr.statisticsRwkvSetupMatch()}
            >
                {noGap ? "→" : "✓"}
            </span>
            <div>
                {tr.deckConfigRwkvRepeatSpacingTitle()}
                <small>{tr.statisticsRwkvSetupSpacing()}</small>
                {#if current.reviews === undefined || current.seconds === undefined}
                    <SetupList {...currentValues("spacing", selected)} />
                {/if}
                {#if noGap}<small class="info">
                        {tr.statisticsRwkvSetupNoGap()}
                    </small>{/if}
            </div>
        </div>
        <div class="fields gap-fields">
            <label>
                <input
                    aria-label={tr.deckConfigRwkvReviewMinInterveningReviews()}
                    type="number"
                    min="0"
                    max="10000"
                    placeholder={current.reviews === undefined ? mixed : ""}
                    bind:value={reviews}
                />
                {tr.statisticsRwkvSetupOtherReviews({ count: reviews ?? 0 })}
            </label>
            <label>
                <input
                    aria-label={tr.deckConfigRwkvReviewMinElapsedSecs()}
                    type="number"
                    min="0"
                    max="86400"
                    placeholder={current.seconds === undefined ? mixed : ""}
                    bind:value={seconds}
                />
                {tr.deckConfigRwkvRepeatSecondsUnit({ count: seconds ?? 0 })}
            </label>
            {@render fieldActions(
                "spacing",
                valid(reviews, 0, 10000) && valid(seconds, 0, 86400),
            )}
        </div>

        {#if dirty.includes("spacing") && (reviews == null || seconds == null)}
            <small class="warning">{tr.statisticsRwkvSetupBoth()}</small>
        {:else if dirty.includes("spacing") && !valid(reviews, 0, 10000)}
            <small class="warning">
                {tr.deckConfigRwkvReviewMinInterveningReviews()} · {wholeNumberHint(
                    0,
                    10000,
                )}
            </small>
        {:else if dirty.includes("spacing") && !valid(seconds, 0, 86400)}
            <small class="warning">
                {tr.deckConfigRwkvReviewMinElapsedSecs()} · {wholeNumberHint(0, 86400)}
            </small>
        {/if}
    {/if}
    {#if visibleShared.length}
        <h3>{tr.statisticsRwkvSetupShared()}</h3>
        <p>{tr.statisticsRwkvSetupGlobal()}</p>
        {#if needsMachineLearning && changedMachineLearning}
            <SetupList
                state={list("dependencies")}
                inlineSingle
                label={tr.statisticsRwkvSetupDependency()}
                items={presets.filter(active).map((p) => p.name)}
            />
        {/if}
        {#if !settings.machineLearning}
            <SetupList
                state={list("schedulers")}
                warning
                inlineSingle
                label={tr.statisticsRwkvSetupSwitches()}
                items={switches(presets)}
            />
        {/if}
        <SetupRows {reverts} rows={visibleShared} {apply} />
    {/if}
    {#if showDaily}
        <div class="bar limits">
            <h3>{tr.deckConfigDailyLimits()}</h3>
            <button
                aria-expanded={showLimits}
                on:click={() => (showLimits = !showLimits)}
            >
                {showLimits
                    ? tr.statisticsRwkvSetupHideLimits()
                    : tr.statisticsRwkvSetupShowLimits()}
            </button>
        </div>
        {#if showLimits}
            <div
                class="table-wrap"
                use:rememberScroll={list("limits")}
                role="region"
                aria-label={tr.statisticsRwkvSetupShowLimits()}
            >
                <table aria-label={tr.deckConfigDailyLimits()}>
                    <thead>
                        <tr>
                            <th>{tr.statisticsRwkvSetupScope()}</th>
                            <th>{tr.statisticsRwkvSetupDeckCount()}</th>
                            <th>{tr.statisticsRwkvSetupCurrentLimits()}</th>
                            <th>{tr.statisticsRwkvSetupSuggested()}</th>
                        </tr>
                    </thead>
                    <tbody>
                        {#each comparedPresets as p}
                            {@const max = data.suggestions[p.id]}
                            <tr class:selected={scope === p.id}>
                                <th scope="row">
                                    <button
                                        title={p.name}
                                        on:click={(event) =>
                                            selectPresetRow(p.id, event.currentTarget)}
                                    >
                                        {p.name}
                                    </button>
                                </th>
                                <td>
                                    {p.decks}
                                    {#if data.overrides?.[p.id]?.length}
                                        <span
                                            class="warning"
                                            role="img"
                                            title={tr.statisticsRwkvSetupOverrides()}
                                            aria-label={tr.statisticsRwkvSetupOverrides() +
                                                " · " +
                                                data.overrides[p.id].length}
                                        >
                                            ⚠ {data.overrides[p.id].length}
                                        </span>
                                    {/if}
                                </td>
                                <td>{p.maximum} / {p.minimum}</td>
                                <td class:info={!!differentLimits(p)}>
                                    {#if max}
                                        {#if matches(p)}
                                            <span
                                                class="ok"
                                                role="img"
                                                aria-label={tr.statisticsRwkvSetupMatch()}
                                            >
                                                ✓
                                            </span>
                                        {:else}
                                            <span aria-hidden="true">→</span>
                                        {/if}
                                        {max} / {Math.round(max / 2)}
                                    {:else}
                                        <small>
                                            {tr.statisticsRwkvSetupMissingHistory()}
                                        </small>
                                    {/if}
                                </td>
                            </tr>
                        {/each}
                    </tbody>
                </table>
            </div>
        {/if}
        <p>{tr.statisticsRwkvSetupLimits()}</p>
        {#if sharedPresets.length}
            <SetupList
                state={list("shared")}
                label={tr.statisticsRwkvSetupSharedPresets()}
                items={sharedPresets.map(
                    (p) =>
                        p.name +
                        " · " +
                        tr.statisticsRwkvSetupSharedDecks({ count: p.decks }),
                )}
            />
        {/if}
        <SetupList
            state={list("overrides")}
            warning
            label={tr.statisticsRwkvSetupOverrides()}
            items={overrides.map(
                (d) =>
                    d.name +
                    " · " +
                    d.maximum +
                    (d.today ? " (" + tr.deckConfigTodayOnly() + ")" : ""),
            )}
        />
        <div class="fields">
            <label>
                {tr.schedulingMaximumReviewsday()}
                <input
                    type="number"
                    min="0"
                    max="9999"
                    placeholder={current.maximum === undefined ? mixed : ""}
                    bind:value={maximum}
                />
            </label>
            <label>
                {tr.deckConfigRwkvReviewMinimumReviewsPerDay()}
                <input
                    type="number"
                    min="0"
                    max={maximum ?? 9999}
                    placeholder={current.minimum === undefined ? mixed : ""}
                    bind:value={minimum}
                />
            </label>
            {@render fieldActions(
                "limits",
                valid(maximum, 0, 9999) && valid(minimum, 0, maximum ?? 9999),
            )}
        </div>
        {#if dirty.includes("limits") && (maximum == null || minimum == null)}
            <small class="warning">{tr.statisticsRwkvSetupBoth()}</small>
        {:else if (maximum != null && !valid(maximum, 0, 9999)) || (minimum != null && !valid(minimum, 0, 9999))}
            <small class="warning">
                {wholeNumberHint(0, 9999)}
            </small>
        {:else if minimum != null && maximum != null && minimum > maximum}
            <small class="warning">{tr.statisticsRwkvSetupInvalid()}</small>
        {:else if dirty.includes("limits") && selected.length > 1}
            <small class="warning">
                {tr.statisticsRwkvSetupCommonLimits({ count: selected.length })}
            </small>
        {/if}
        {#if suggestion || (!preset && selected.some((p) => data.suggestions[p.id]))}
            <div class="bar hint">
                {#if suggestion}
                    <span
                        class="mark"
                        role="img"
                        class:info={!matchesLimits}
                        aria-label={matchesLimits
                            ? tr.statisticsRwkvSetupMatch()
                            : tr.statisticsRwkvSetupInfo()}
                    >
                        {matchesLimits ? "✓" : "ⓘ"}
                    </span>
                {/if}
                <span>
                    {tr.statisticsRwkvSetupHistory()}
                    {#if !preset && selected.some((p) => !data.suggestions[p.id])}{tr.statisticsRwkvSetupSkipEmpty()}{/if}
                    {#if sharedSuggestion}
                        <small id="shared-limits" class:warning={canSuggest}>
                            {canSuggest ? "⚠ " : ""}{tr.statisticsRwkvSetupPerDeck()}
                        </small>
                    {/if}
                </span>
                {#if canSuggest || preset}
                    <div class="suggestion">
                        {#if !preset}
                            <small id="suggestion-count">
                                {tr.statisticsRwkvSetupSuggestionCount({
                                    count: limitChanges.length,
                                    total: selected.length,
                                })}
                            </small>
                        {/if}
                        <button
                            disabled={!canSuggest}
                            aria-describedby={suggestionDescription || undefined}
                            on:click={() => apply("suggestions")}
                        >
                            {#if suggestion}
                                {tr.statisticsRwkvSetupUse()} · {tr.statisticsRwkvSetupMaxMin(
                                    {
                                        maximum: String(suggestion),
                                        minimum: String(Math.round(suggestion / 2)),
                                    },
                                )}
                            {:else}
                                {tr.statisticsRwkvSetupApplyLimits()}
                            {/if}
                        </button>
                    </div>
                {:else}
                    <strong class="ok">✓ {tr.statisticsRwkvSetupLimitsMatch()}</strong>
                {/if}
            </div>
        {:else}
            <p>{tr.statisticsRwkvSetupNoHistory()}</p>
        {/if}
    {/if}
    {#if showRetention}
        <div class="fields retention">
            <label>
                {tr.deckConfigDesiredRetention()}
                <input
                    type="number"
                    min="10"
                    max="99"
                    placeholder={current.retention === undefined ? mixed : ""}
                    bind:value={retention}
                />
                %
            </label>
            {@render fieldActions("retention", valid(retention, 10, 99))}
        </div>
        {#if dirty.includes("retention") && !valid(retention, 10, 99)}
            <small class="warning">
                {wholeNumberHint(10, 99)}
            </small>
        {/if}
        <small>{tr.statisticsRwkvSetupRetention()}</small>
        {#if current.retention === undefined}
            <SetupList {...currentValues("retention", selected)} />
        {/if}
    {/if}
    {#if visiblePreferences.length}
        <h3>{tr.statisticsRwkvSetupPreferences()}</h3>
        <SetupRows optional {reverts} rows={visiblePreferences} {apply} />
    {/if}
    {#if showOptions}
        <details
            open={differencesOnly || showOptional}
            on:toggle={(event) => {
                if (!differencesOnly) {
                    showOptional = event.currentTarget.open;
                }
            }}
        >
            <summary>{tr.statisticsRwkvSetupOptional()}</summary>
            {#each visibleOptions as option}
                <div class="row" class:expandable={option.value === undefined}>
                    <span
                        class="mark"
                        class:info={!option.value}
                        role="img"
                        aria-label={option.value
                            ? tr.statisticsRwkvSetupMatch()
                            : tr.statisticsRwkvSetupInfo()}
                    >
                        {option.value ? "✓" : "ⓘ"}
                    </span>
                    <div>
                        {option.label}
                        {#if option.value === undefined}
                            <SetupList {...currentValues(option.key, selected)} />
                        {/if}
                        <small>
                            {option.value === undefined ? mixed : toggle(option.value)}
                            {#if !option.value}
                                → {on}{/if}
                            {#if option.shared}
                                · {tr.statisticsRwkvSetupShared()}{/if}
                        </small>
                        {#if !option.value}<small class="info">
                                {option.hint}
                            </small>{/if}
                    </div>
                    {#each [true, false] as enabled}
                        <button
                            aria-label={option.label + " · " + toggle(enabled)}
                            aria-pressed={option.value === enabled}
                            disabled={option.value === enabled}
                            on:click={() =>
                                apply(option.key, option.shared ? [] : [enabled])}
                        >
                            {toggle(enabled)}
                        </button>
                    {/each}
                    <RevertButton {reverts} name={option.key} label={option.label} />
                </div>
            {/each}
            {#if showRefresh}
                <div class="fields">
                    <span
                        class="mark"
                        class:info={current.refresh !== 1}
                        role="img"
                        aria-label={current.refresh === 1
                            ? tr.statisticsRwkvSetupMatch()
                            : tr.statisticsRwkvSetupInfo()}
                    >
                        {current.refresh === 1 ? "✓" : "ⓘ"}
                    </span>
                    <label>
                        {tr.deckConfigRwkvReviewRefreshInterval()}
                        <input
                            aria-label={tr.deckConfigRwkvReviewRefreshInterval()}
                            type="number"
                            min="1"
                            max="10000"
                            placeholder={current.refresh === undefined ? mixed : ""}
                            bind:value={refresh}
                        />
                        {tr.statisticsRwkvSetupAnswers({ count: refresh ?? 0 })}
                    </label>
                    {@render fieldActions("refresh", valid(refresh, 1, 10000))}
                </div>
                {#if dirty.includes("refresh") && !valid(refresh, 1, 10000)}
                    <small class="warning">
                        {wholeNumberHint(1, 10000)}
                    </small>
                {/if}
                <small class:info={current.refresh !== 1}>
                    {tr.statisticsRwkvSetupSpeed()}
                </small>
                {#if current.refresh === undefined}
                    <SetupList {...currentValues("refresh", selected)} />
                {/if}
            {/if}
        </details>
    {/if}
    {#if !differencesOnly && (localChanges.length || sharedToRestore.length)}
        <div class="restore">
            <div class="bar">
                <strong>{tr.statisticsRwkvSetupRestore()}</strong>
                <button
                    aria-label={tr.statisticsRwkvSetupRestore()}
                    disabled={!localChanges.length &&
                        !(includeShared && sharedToRestore.length)}
                    on:click={() =>
                        apply("restore", [includeShared, data.revision ?? undefined])}
                >
                    {tr.statisticsRwkvSetupRestoreAction()}
                </button>
            </div>
            {#if localChanges.length}
                <small>{localChanges.map((k) => labelByRow[k]).join(", ")}</small>
            {/if}
            {#if sharedToRestore.length}
                <label class="include">
                    <input
                        type="checkbox"
                        bind:checked={includeShared}
                        on:change={(event) =>
                            restoreShared.set(scope, event.currentTarget.checked)}
                    />
                    {tr.statisticsRwkvSetupInclude()} · {sharedToRestore
                        .map((k) => labelByRow[k])
                        .join(", ")}
                </label>
                {#if includeShared && presets.length > 1}
                    <SetupList
                        state={list("affected")}
                        label={tr.statisticsRwkvSetupAffected()}
                        items={allNames}
                    />
                {/if}
            {/if}
            {#if keepMachineLearning}<small>
                    {tr.statisticsRwkvSetupDependency()}
                </small>{/if}
        </div>
    {/if}
    {#if !differencesOnly}
        <SetupList
            state={list("excluded")}
            warning
            inlineSingle
            label={tr.statisticsRwkvSetupExternal()}
            items={excluded}
        />
    {/if}
</fieldset>
{#if saving || last || unsaved}
    <div class="bar undo" role="status">
        {#if saving}
            {tr.statisticsRwkvSetupSaving()}
        {:else}
            <span>
                {#if unsaved}
                    <strong class="warning">
                        {tr.statisticsRwkvSetupUnsaved()} · {unsaved}
                    </strong>
                    <small>{tr.statisticsRwkvSetupDrafts()}</small>
                {/if}
                {#if last}
                    {#if unsaved}
                        <small>
                            {tr.statisticsRwkvSetupLast()} · {changeLabel(last)}
                        </small>
                    {:else}
                        {feedback()} · {changeLabel(last)}
                    {/if}
                {/if}
            </span>
            {#if data.undo}
                <button on:click={() => apply("undo", [data.undo?.id])}>
                    {undoText(data.undo.kind)}
                </button>
            {/if}
        {/if}
    </div>
{/if}

<style>
    h2 {
        font-size: 1.25rem;
        margin: 0;
    }
    h3,
    summary {
        font-size: 1rem;
        font-weight: 600;
        margin: 1.35rem 0 0.6rem;
    }
    p,
    small,
    .hint {
        color: var(--setup-muted);
        line-height: 1.45;
    }
    small {
        display: block;
    }
    .row,
    .bar,
    .fields,
    label {
        display: flex;
        gap: 0.75rem;
        align-items: center;
    }
    .bar,
    .fields,
    label {
        flex-wrap: wrap;
        justify-content: space-between;
    }
    .row,
    .fields {
        padding: 0.6rem 0;
        border-bottom: 1px solid var(--border-subtle);
    }
    .row.spacing,
    .fields.retention {
        border-bottom: 0;
        padding-bottom: 0;
    }
    .fields.retention {
        border-top: 1px solid var(--border-subtle);
        margin-top: 0.4rem;
    }
    .fields.gap-fields {
        padding-inline-start: 1.95rem;
    }
    .row div,
    .hint span:not(.mark) {
        flex: 1;
    }
    .row.expandable {
        align-items: flex-start;
    }
    .row div {
        min-width: 0;
        overflow-wrap: anywhere;
    }
    .draft-actions {
        display: inline-flex;
        align-items: center;
        gap: 0.6rem;
    }
    .hint {
        padding: 0.7rem 0;
        font-size: 0.9rem;
    }
    .hint small {
        font-size: inherit;
        margin-top: 0.25rem;
    }
    .suggestion {
        text-align: center;
    }
    .suggestion small {
        color: var(--fg);
        margin: 0 0 0.25rem;
    }
    .hint span:not(.mark) {
        min-width: min(100%, 26rem);
    }
    .mark {
        color: var(--rwkv-positive);
        font-weight: 700;
        width: 1.2em;
        text-align: center;
    }
    .warning {
        color: var(--rwkv-gold);
    }
    .ok {
        color: var(--rwkv-positive);
    }
    .restore {
        margin-top: 1.5rem;
        border: 1px solid var(--border-subtle);
        padding: 0.6rem 0.8rem;
        border-radius: 0.5rem;
        overflow-wrap: anywhere;
    }
    .restore button {
        max-width: 100%;
        white-space: normal;
    }
    .restore small {
        margin-top: 0.25rem;
    }
    .include {
        justify-content: flex-start;
        flex-wrap: nowrap;
        margin-top: 0.5rem;
        font-size: 0.9rem;
    }
    .unused {
        margin-inline-end: auto;
    }
    .unused,
    .filter {
        gap: 0.35rem;
        font-size: 0.9rem;
        flex-wrap: nowrap;
    }
    input[type="number"] {
        width: 5.5rem;
        text-align: end;
    }
    select,
    label {
        max-width: 100%;
    }
    button.primary {
        color: var(--rwkv-blue);
    }
    summary {
        cursor: pointer;
    }
    fieldset {
        border: 0;
        padding: 0;
        margin: 0;
        min-width: 0;
    }
    /* Leave room for the sticky scope and undo bars on keyboard navigation. */
    fieldset :global(:is(input, button, select, summary)) {
        scroll-margin-block: 7rem;
    }
    .scope,
    .undo {
        position: sticky;
        background: var(--canvas);
        padding: 0.7rem 0;
        z-index: 1;
    }
    .scope {
        top: 0;
        border-bottom: 1px solid var(--border-subtle);
    }
    .undo {
        bottom: 0;
        border-top: 1px solid var(--border-subtle);
        color: var(--rwkv-positive);
        overflow-wrap: anywhere;
    }
    .recommend,
    .limits {
        margin-top: 1rem;
    }
    .recommend {
        padding: 0.8rem;
        border-inline-start: 3px solid var(--rwkv-blue);
        background: color-mix(in srgb, var(--rwkv-blue) 6%, transparent);
        border-radius: 0.25rem;
    }
    .recommend :global(summary) {
        width: fit-content;
    }
    .recommend small {
        margin-top: 0.35rem;
    }
    .limits h3 {
        margin: 0;
    }
    .table-wrap {
        scroll-margin-block: 7rem;
        overflow: auto;
        max-height: min(17rem, 35vh);
        margin-block: 0.5rem 0.8rem;
        border: 1px solid var(--border-subtle);
        border-radius: 0.4rem;
    }
    table {
        border-collapse: collapse;
        width: 100%;
        font-size: 0.9rem;
        table-layout: fixed;
        min-width: 35rem;
    }
    thead th {
        position: sticky;
        top: 0;
        background: var(--canvas);
    }
    .table-wrap button {
        max-width: 100%;
        white-space: nowrap;
        text-overflow: ellipsis;
        overflow: hidden;
        scroll-margin-block: 4rem 0.5rem;
    }
    td,
    th {
        text-align: end;
        padding: 0.5rem;
        border-bottom: 1px solid var(--border-subtle);
    }
    th:first-child {
        width: 36%;
        text-align: start;
        overflow-wrap: anywhere;
    }
    th:nth-child(2) {
        width: 14%;
    }
    .selected,
    button[aria-pressed="true"] {
        background: color-mix(in srgb, var(--rwkv-blue) 12%, transparent);
    }
    .info,
    button[aria-pressed="true"] {
        color: var(--rwkv-blue);
    }
    button[aria-pressed="true"] {
        opacity: 1;
    }
    .fields {
        justify-content: flex-start;
        gap: 0.6rem 1rem;
    }
    .fields label {
        gap: 0.45rem;
        justify-content: flex-start;
        flex-wrap: nowrap;
    }
    .scope small {
        flex: 1 1 15rem;
        text-align: end;
    }
    .scope > label:first-child {
        /* Reserve space for the group button when it replaces the warning. */
        min-height: 1.9rem;
    }
    .scope select {
        width: min(45vw, 18rem);
        text-overflow: ellipsis;
    }
    .undo span {
        flex: 1 1 12rem;
        max-height: 5rem;
        overflow: auto;
    }
</style>
