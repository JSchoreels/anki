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
    const numericFields = [
        "maximum",
        "minimum",
        "reviews",
        "seconds",
        "retention",
        "refresh",
    ] as const;
    type Values = Record<(typeof numericFields)[number], number | undefined>;
    type Draft = Partial<Values>;
    export type SetupDrafts = Map<string, Draft>;

    export interface SetupData {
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
        revision: string | null;
        undo: { id: string; scope: string; action: string } | null;
    }
</script>

<script lang="ts">
    import * as tr from "@generated/ftl";
    import { reviewOrderChoices } from "../deck-options/choices";
    import RevertButton from "./RevertButton.svelte";
    import SetupRows from "./SetupRows.svelte";
    import { bridgeCommand } from "@tslib/bridgecommand";

    export let data: SetupData;
    export let scope: string;
    export let showLimits: boolean;
    export let showOptional: boolean;
    export let drafts: SetupDrafts;
    const settings = data.settings;
    const presets = settings.presets;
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
            label: tr.deckConfigSchedulerReview(),
            target: "RWKV-Instant",
            read: (p: Preset) => (p.instant ? "RWKV-Instant" : p.scheduler),
        },
        {
            key: "ascending",
            label: tr.deckConfigReviewSortOrder(),
            target: tr.deckConfigSortOrderRetrievabilityAscending(),
            read: (p: Preset) =>
                reviewOrderChoices(true).find((choice) => choice.value === p.order)
                    ?.label ?? other,
        },
        {
            key: "learning",
            label: tr.deckConfigLearningSteps(),
            target: none,
            read: (p: Preset) => steps(p.learning),
        },
        {
            key: "relearning",
            label: tr.deckConfigRelearningSteps(),
            target: none,
            read: (p: Preset) => steps(p.relearning),
        },
        {
            key: "precompute",
            label: tr.deckConfigRwkvReviewPrecomputeNextCard(),
            target: on,
            read: (p: Preset) => toggle(p.precompute),
        },
    ];
    const shared = [
        {
            key: "machineLearning",
            label: tr.deckConfigSchedulerEnableFsrs(),
            current: toggle(settings.machineLearning),
            target: on,
        },
        {
            key: "skip",
            label: tr.deckConfigStudySkipSteps(),
            current: toggle(settings.skip),
            target: on,
        },
        {
            key: "sameDay",
            label: tr.deckConfigStudyAllowSteps(),
            current: toggle(settings.sameDay),
            target: on,
        },
    ];
    const preferences = [
        {
            key: "ahead",
            label: tr.preferencesLearnAheadLimit(),
            current: settings.ahead / 60 + " min",
            target: "0 min",
        },
        {
            key: "intervals",
            label: tr.preferencesShowNextReviewTimeAboveAnswer(),
            current: toggle(settings.intervals),
            target: off,
        },
    ];
    if (
        presets.length === 1 ||
        (scope !== "all" && !presets.some((p) => p.id === scope))
    ) {
        scope = presets[0].id;
    }
    $: selected = presets.filter((p) => scope === "all" || p.id === scope);
    $: preset = selected.length === 1 ? selected[0] : undefined;
    $: suggestion = data.suggestions[scope];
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
    $: rows = choices.map(({ key, label, target, read }) => ({
        key,
        label,
        target,
        current: common(selected, read) ?? tr.statisticsRwkvSetupMixed(),
    }));
    $: noGap = selected.some((p) => !p.reviews && !p.seconds);
    $: changes = [...rows, ...shared].filter((row) => row.current !== row.target);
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
    const mixed = tr.statisticsRwkvSetupMixed();
    const matches = (p: Preset) =>
        p.maximum === data.suggestions[p.id] &&
        p.minimum === Math.round(data.suggestions[p.id] / 2);
    const canSuggest = presets.some((p) => data.suggestions[p.id] && !matches(p));
    let saving = false;
    function apply(key: string, args: (number | boolean | string | undefined)[] = []) {
        if (!saving && !args.includes(undefined)) {
            saving = true;
            bridgeCommand("rwkv:apply:" + JSON.stringify([scope, key, args]));
        }
    }
    function rowReverts(scope: string) {
        const reverts = new Map<string, () => void>();
        const revision = data.revision;
        if (revision) {
            for (const [row, targets] of Object.entries(data.reverts)) {
                if (
                    scope === "all" ||
                    targets.includes("all") ||
                    targets.includes(scope)
                ) {
                    reverts.set(row, () => {
                        // Drop only this row's draft so it cannot hide the restored values.
                        if (row === "limits") {
                            maximum = current.maximum;
                            minimum = current.minimum;
                        } else if (row === "spacing") {
                            reviews = current.reviews;
                            seconds = current.seconds;
                        } else if (row === "refresh") {
                            refresh = current.refresh;
                        } else if (row === "retention") {
                            retention = current.retention;
                        }
                        apply("revert", [row, revision]);
                    });
                }
            }
        }
        return reverts;
    }
    $: reverts = rowReverts(scope);
    function undoLabel(
        action: string,
        scope: string,
        options: { key: string; label: string }[],
    ) {
        const labels: Record<string, string> = {
            recommended: tr.statisticsRwkvSetupApply(),
            spacing: tr.deckConfigRwkvRepeatSpacingTitle(),
            limits: tr.deckConfigDailyLimits(),
            suggestions: tr.deckConfigDailyLimits(),
            retention: tr.deckConfigDesiredRetention(),
            refresh: tr.deckConfigRwkvReviewRefreshInterval(),
        };
        const label =
            [...choices, ...shared, ...preferences, ...options].find(
                (r) => r.key === action,
            )?.label ?? labels[action];
        const global =
            [...shared, ...preferences].some((row) => row.key === action) ||
            ["remaining", "ignoreNew"].includes(action);
        const name =
            scope === "all"
                ? tr.statisticsRwkvSetupAll()
                : presets.find((p) => p.id === scope)?.name;
        return [label, global ? tr.statisticsRwkvSetupShared() : name]
            .filter(Boolean)
            .join(" · ");
    }
</script>

<h2>{tr.statisticsRwkvSetupTitle()}</h2>
<p>{tr.statisticsRwkvSetupGuide()} {tr.statisticsRwkvSetupAuto()}</p>
<fieldset disabled={saving}>
    <div class="bar scope">
        <label>
            {tr.statisticsRwkvSetupScope()}
            <select bind:value={scope}>
                {#each presets as p}<option value={p.id}>{p.name}</option>{/each}
                {#if presets.length > 1}<option value="all">
                        {tr.statisticsRwkvSetupAll()}
                    </option>{/if}
            </select>
        </label>
        {#if scope === "all"}
            <small class="warning">⚠ {tr.statisticsRwkvSetupMultiple()}</small>
        {:else if presets.length > 1}
            <button on:click={() => (scope = "all")}>
                {tr.statisticsRwkvSetupAll()} ({presets.length})
            </button>
        {/if}
    </div>
    {#if preset}
        <small>{tr.statisticsRwkvSetupDecks()}</small>
    {:else}
        <small class="preset-names">{presets.map((p) => p.name).join(", ")}</small>
        <small>{tr.statisticsRwkvSetupPersonal()}</small>
    {/if}
    <div class="recommend">
        <button
            class="primary"
            disabled={!changes.length && !noGap}
            on:click={() => apply("recommended")}
        >
            {tr.statisticsRwkvSetupApply()}
        </button>
        {#if shared.some((r) => r.current !== r.target)}
            <small class="warning">{tr.statisticsRwkvSetupBulk()}</small>
        {/if}
        {#if changes.some((row) => ["learning", "relearning"].includes(row.key))}
            <small class="warning">{tr.statisticsRwkvSetupSteps()}</small>
        {/if}
        {#if !settings.machineLearning && selected.some((p) => !p.instant)}
            <small>{tr.statisticsRwkvSetupInstant()}</small>
        {/if}
    </div>
    {#if Object.keys(edits).length}<p class="warning" role="status">
            {tr.statisticsRwkvSetupUnsaved()}
        </p>{/if}
    <SetupRows {reverts} {rows} {apply} />
    <div class="row">
        <span
            role="img"
            class:warning={noGap}
            class="mark"
            aria-label={noGap
                ? tr.statisticsRwkvSetupWarning()
                : tr.statisticsRwkvSetupMatch()}
        >
            {noGap ? "⚠" : "✓"}
        </span>
        <div>
            {tr.deckConfigRwkvRepeatSpacingTitle()}
            <small>{tr.statisticsRwkvSetupSpacing()}</small>
        </div>
    </div>
    <div class="fields">
        <label>
            {tr.deckConfigRwkvReviewMinInterveningReviews()}
            <input
                type="number"
                min="0"
                max="10000"
                placeholder={current.reviews === undefined ? mixed : ""}
                bind:value={reviews}
            />
        </label>
        <label>
            {tr.deckConfigRwkvReviewMinElapsedSecs()}
            <input
                type="number"
                min="0"
                max="86400"
                placeholder={current.seconds === undefined ? mixed : ""}
                bind:value={seconds}
            />
        </label>
        <button
            disabled={!valid(reviews, 0, 10000) ||
                !valid(seconds, 0, 86400) ||
                !("reviews" in edits || "seconds" in edits)}
            on:click={() => apply("spacing", [reviews, seconds])}
        >
            {tr.statisticsRwkvSetupSet()}
        </button>
        <RevertButton
            {reverts}
            name="spacing"
            label={tr.deckConfigRwkvRepeatSpacingTitle()}
        />
    </div>

    <div class="bar limits">
        <h3>{tr.deckConfigDailyLimits()}</h3>
        <button aria-expanded={showLimits} on:click={() => (showLimits = !showLimits)}>
            {showLimits
                ? tr.statisticsRwkvSetupHideLimits()
                : tr.statisticsRwkvSetupShowLimits()}
        </button>
    </div>
    {#if showLimits}
        <div class="table-wrap">
            <table aria-label={tr.deckConfigDailyLimits()}>
                <thead>
                    <tr>
                        <th>{tr.statisticsRwkvSetupScope()}</th>
                        <th>{tr.statisticsRwkvSetupDeckCount()}</th>
                        <th>{tr.schedulingMaximumReviewsday()}</th>
                        <th>{tr.deckConfigRwkvReviewMinimumReviewsPerDay()}</th>
                        <th>{tr.statisticsRwkvSetupSuggested()}</th>
                    </tr>
                </thead>
                <tbody>
                    {#each presets as p}
                        {@const max = data.suggestions[p.id]}
                        <tr class:selected={scope === p.id}>
                            <th scope="row">
                                <button on:click={() => (scope = p.id)}>
                                    {p.name}
                                </button>
                            </th>
                            <td>{p.decks}</td>
                            <td>{p.maximum}</td>
                            <td>{p.minimum}</td>
                            <td>{max ? max + " / " + Math.round(max / 2) : "—"}</td>
                        </tr>
                    {/each}
                </tbody>
            </table>
        </div>
    {/if}
    <p>{tr.statisticsRwkvSetupLimits()}</p>
    {#if selected.some((p) => p.decks > 1)}
        <p class="warning">⚠ {tr.statisticsRwkvSetupPerDeck()}</p>
    {/if}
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
        <button
            disabled={!valid(maximum, 0, 9999) ||
                !valid(minimum, 0, maximum ?? 9999) ||
                !("minimum" in edits || "maximum" in edits)}
            on:click={() => apply("limits", [maximum, minimum])}
        >
            {tr.statisticsRwkvSetupSet()}
        </button>
        <RevertButton {reverts} name="limits" label={tr.deckConfigDailyLimits()} />
    </div>
    {#if (maximum !== undefined && !valid(maximum, 0, 9999)) || (minimum !== undefined && !valid(minimum, 0, maximum ?? 9999))}<p
            class="warning"
        >
            {tr.statisticsRwkvSetupInvalid()}
        </p>{/if}
    {#if suggestion}
        <div class="bar hint">
            <span
                class="mark"
                role="img"
                class:warning={!matchesLimits}
                aria-label={matchesLimits
                    ? tr.statisticsRwkvSetupMatch()
                    : tr.statisticsRwkvSetupWarning()}
            >
                {matchesLimits ? "✓" : "⚠"}
            </span>
            <span>{tr.statisticsRwkvSetupHistory()}</span>
            <button
                on:click={() => {
                    maximum = suggestion;
                    minimum = Math.round(suggestion / 2);
                }}
            >
                {tr.statisticsRwkvSetupUse()} · {suggestion} / {Math.round(
                    suggestion / 2,
                )}
            </button>
        </div>
    {:else if !preset && Object.keys(data.suggestions).length}
        <div class="bar hint">
            <span>
                {tr.statisticsRwkvSetupHistory()}
                {tr.statisticsRwkvSetupSkipEmpty()}
            </span>
            <button disabled={!canSuggest} on:click={() => apply("suggestions")}>
                {tr.statisticsRwkvSetupApplyLimits()}
            </button>
        </div>
    {:else}
        <p>{tr.statisticsRwkvSetupNoHistory()}</p>
    {/if}
    <div class="fields">
        <label>
            {tr.deckConfigDesiredRetention()} (%)
            <input
                type="number"
                min="10"
                max="99"
                placeholder={current.retention === undefined ? mixed : ""}
                bind:value={retention}
            />
        </label>
        <button
            disabled={!valid(retention, 10, 99) || !("retention" in edits)}
            on:click={() => apply("retention", [retention])}
        >
            {tr.statisticsRwkvSetupSet()}
        </button>
        <RevertButton
            {reverts}
            name="retention"
            label={tr.deckConfigDesiredRetention()}
        />
    </div>
    <p>{tr.statisticsRwkvSetupRetention()}</p>
    <h3>{tr.statisticsRwkvSetupShared()}</h3>
    <p>{tr.statisticsRwkvSetupGlobal()}</p>
    <SetupRows {reverts} rows={shared} {apply} />
    <h3>{tr.statisticsRwkvSetupPreferences()}</h3>
    <SetupRows {reverts} rows={preferences} {apply} />
    <details bind:open={showOptional}>
        <summary>{tr.statisticsRwkvSetupOptional()}</summary>
        {#each options as option}
            <div class="row">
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
                    {#if option.value === undefined}<small>{mixed}</small>{/if}
                    {#if option.shared}<small>
                            {tr.statisticsRwkvSetupShared()}
                        </small>{/if}
                    {#if !option.value}<small class="info">{option.hint}</small>{/if}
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
                    type="number"
                    min="1"
                    max="10000"
                    placeholder={current.refresh === undefined ? mixed : ""}
                    bind:value={refresh}
                />
            </label>
            <button
                disabled={!valid(refresh, 1, 10000) || !("refresh" in edits)}
                on:click={() => apply("refresh", [refresh])}
            >
                {tr.statisticsRwkvSetupSet()}
            </button>
            <RevertButton
                {reverts}
                name="refresh"
                label={tr.deckConfigRwkvReviewRefreshInterval()}
            />
        </div>
        <small class:info={current.refresh !== 1}>
            {tr.statisticsRwkvSetupSpeed()}
        </small>
    </details>
</fieldset>
{#if saving || data.undo}
    <div class="bar undo" role="status">
        {#if saving}
            {tr.statisticsRwkvSetupSaving()}
        {:else if data.undo}
            <span>
                {tr.statisticsRwkvSetupSaved()} · {undoLabel(
                    data.undo.action,
                    data.undo.scope,
                    options,
                )}
            </span>
            <button on:click={() => apply("undo", [data.undo?.id])}>
                {tr.statisticsRwkvSetupUndo()}
            </button>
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
        color: var(--fg-subtle);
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
    .row div,
    .hint span:not(.mark),
    .fields label {
        flex: 1;
    }
    .hint {
        padding: 0.7rem 0;
        font-size: 0.9rem;
    }
    .hint span:not(.mark),
    .fields label {
        min-width: min(100%, 12rem);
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
    input {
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
        scroll-margin-block: 5rem;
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
    .recommend small {
        margin-top: 0.35rem;
    }
    .limits h3 {
        margin: 0;
    }
    .table-wrap {
        overflow-x: auto;
    }
    table {
        border-collapse: collapse;
        width: 100%;
        font-size: 0.9rem;
    }
    td,
    th {
        text-align: end;
        padding: 0.5rem;
        border-bottom: 1px solid var(--border-subtle);
    }
    th:first-child {
        text-align: start;
        overflow-wrap: anywhere;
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
    .preset-names {
        max-height: 4.5em;
        overflow: auto;
        overflow-wrap: anywhere;
    }
    .fields label {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
    }
    .scope small {
        flex: 1 1 15rem;
        text-align: end;
    }
    .scope select {
        max-width: min(45vw, 22rem);
    }
    .undo span {
        flex: 1 1 12rem;
    }
</style>
