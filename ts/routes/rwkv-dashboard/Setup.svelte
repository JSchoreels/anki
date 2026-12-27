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
    type Field =
        "maximum" | "minimum" | "reviews" | "seconds" | "retention" | "refresh";
    const numericFields: Record<string, Field[]> = {
        limits: ["maximum", "minimum"],
        spacing: ["reviews", "seconds"],
        retention: ["retention"],
        refresh: ["refresh"],
    };
    type Values = Pick<Preset, Field>;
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
    }
</script>

<script lang="ts">
    import * as tr from "@generated/ftl";
    import { reviewOrderChoices } from "../deck-options/choices";
    import SetupRows from "./SetupRows.svelte";
    import { bridgeCommand } from "@tslib/bridgecommand";

    export let data: SetupData;
    export let scope: string;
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
    $: matchesLimits =
        preset &&
        preset.maximum === suggestion &&
        preset.minimum === Math.round(suggestion / 2);
    // Keep only unsaved fields. Fresh values from other edits and sync
    // must still replace every untouched field when the tab reloads.
    function remember(
        p: Preset,
        values: Values,
        confirmation: typeof pending,
    ): boolean {
        const edits: Draft = {};
        for (const [group, fields] of Object.entries(numericFields)) {
            for (const [index, field] of fields.entries()) {
                // Leaving the confirmation keeps its latest input. An explicit
                // Cancel restores the values from the original form.
                const value =
                    confirmation?.key === group
                        ? confirmation.values[index]
                        : values[field];
                if (value !== p[field]) {
                    edits[field] = value;
                }
            }
        }
        if (Object.keys(edits).length) {
            drafts.set(p.id, edits);
            return true;
        }
        drafts.delete(p.id);
        return false;
    }
    $: inputs = { ...(preset ?? presets[0]), ...drafts.get(scope) };
    $: maximum = inputs.maximum;
    $: minimum = inputs.minimum;
    $: retention = inputs.retention;
    $: reviews = inputs.reviews;
    $: seconds = inputs.seconds;
    $: refresh = inputs.refresh;
    $: values = { maximum, minimum, retention, reviews, seconds, refresh };
    $: rows = choices.map(({ key, label, target, read }) => {
        const values = new Set(selected.map(read));
        return {
            key,
            label,
            target,
            current:
                values.size === 1 ? read(selected[0]) : tr.statisticsRwkvSetupMixed(),
        };
    });
    $: noGap = selected.some((p) => !p.reviews && !p.seconds);
    $: changes = [...rows, ...shared].filter((row) => row.current !== row.target);
    $: options = [
        ...(preset
            ? [
                  {
                      key: "ignoreRepeats",
                      label: tr.deckConfigSameDayReviewsIgnoreReviewLimit(),
                      value: preset.ignoreRepeats,
                  },
                  {
                      key: "approximate",
                      label: tr.deckConfigRwkvReviewCandidateRefresh(),
                      value: preset.approximate,
                  },
              ]
            : []),
        {
            key: "ignoreNew",
            label: tr.deckConfigNewCardsIgnoreReviewLimit(),
            value: settings.ignoreNew,
        },
        {
            key: "remaining",
            label: tr.preferencesShowRemainingCardCount(),
            value: settings.remaining,
        },
    ];
    const valid = (value: number, min: number, max: number) =>
        Number.isInteger(value) && value >= min && value <= max;
    let saving = false;
    let pending:
        | {
              key: string;
              values: number[];
              lines: string[];
              global: boolean;
              local: boolean;
              clears: boolean;
          }
        | undefined;
    function propose(key: string, lines: string[], values: number[] = []) {
        window.scrollTo(0, 0);
        const bulk = key === "recommended";
        const global =
            shared.some((r) => r.key === key || (bulk && r.current !== r.target)) ||
            preferences.some((r) => r.key === key) ||
            ["remaining", "ignoreNew"].includes(key);
        if (key === "instant" && !settings.machineLearning) {
            lines.push(shared[0].label + " → " + on);
        }
        pending = {
            key,
            values,
            lines,
            global: global || (key === "instant" && !settings.machineLearning),
            local:
                !global ||
                (bulk && (noGap || rows.some((r) => r.current !== r.target))),
            clears: changes.some(
                (r) =>
                    ["learning", "relearning"].includes(r.key) &&
                    (bulk || key === r.key),
            ),
        };
    }
    const bounds: Record<string, [number, number][]> = {
        limits: [
            [0, 9999],
            [0, 9999],
        ],
        spacing: [
            [0, 10000],
            [0, 86400],
        ],
        retention: [[10, 99]],
        refresh: [[1, 10000]],
    };
    function validValues(key: string, values: number[]): boolean {
        return (
            values.every((v, i) => valid(v, ...bounds[key][i])) &&
            (key !== "limits" || values[1] <= values[0])
        );
    }
    $: dirty = preset && remember(preset, values, pending);
    $: canSave = pending && validValues(pending.key, pending.values);
    function confirm() {
        if (pending && canSave && !saving) {
            saving = true;
            bridgeCommand(
                "rwkv:apply:" + JSON.stringify([scope, pending.key, pending.values]),
            );
        }
    }
</script>

{#if pending}
    <h2>{tr.statisticsRwkvSetupConfirm()}</h2>
    {#if pending.local}
        <p class:warning={selected.length > 1}>
            {selected.length > 1
                ? "⚠ " + tr.statisticsRwkvSetupMultiple()
                : tr.statisticsRwkvSetupDecks()}
            <b>{selected.map((p) => p.name).join(", ")}</b>
        </p>
    {/if}
    {#if pending.global}
        <p class="warning">
            ⚠ {tr.statisticsRwkvSetupGlobal()}
            <b>{presets.map((p) => p.name).join(", ")}</b>
        </p>
    {/if}
    {#if pending.key === "limits" && preset && preset.decks > 1}
        <p class="warning">⚠ {tr.statisticsRwkvSetupPerDeck()}</p>
    {/if}
    {#if pending.values.length}
        <div class="fields">
            {#each pending.values as _value, index}
                <label>
                    {pending.lines[index]}
                    <input
                        type="number"
                        bind:value={pending.values[index]}
                        min={bounds[pending.key][index][0]}
                        max={bounds[pending.key][index][1]}
                    />
                </label>
            {/each}
        </div>
        {#if !canSave}<p class="warning">{tr.statisticsRwkvSetupInvalid()}</p>{/if}
    {:else}
        <ul>
            {#each pending.lines as line}<li>{line}</li>{/each}
        </ul>
    {/if}
    {#if pending.clears}<p class="warning">{tr.statisticsRwkvSetupSteps()}</p>{/if}
    <div class="bar">
        <button disabled={saving} on:click={() => (pending = undefined)}>
            {tr.actionsCancel()}
        </button>
        <button disabled={saving || !canSave} class="primary" on:click={confirm}>
            {tr.actionsSave()}
        </button>
    </div>
{:else}
    <h2>{tr.statisticsRwkvSetupTitle()}</h2>
    <p>{tr.statisticsRwkvSetupGuide()}</p>
    <div class="bar">
        <label>
            {tr.statisticsRwkvSetupScope()}
            <select bind:value={scope}>
                {#each presets as p}<option value={p.id}>{p.name}</option>{/each}
                {#if presets.length > 1}<option value="all">
                        {tr.statisticsRwkvSetupAll()}
                    </option>{/if}
            </select>
        </label>
        <button
            class="primary"
            disabled={!changes.length && !noGap}
            on:click={() =>
                propose("recommended", [
                    ...changes.map((r) => r.label + " → " + r.target),
                    ...(noGap
                        ? [
                              tr.deckConfigRwkvRepeatSpacingTitle() +
                                  " → 60s (" +
                                  selected
                                      .filter((p) => !p.reviews && !p.seconds)
                                      .map((p) => p.name)
                                      .join(", ") +
                                  ")",
                          ]
                        : []),
                ])}
        >
            {tr.statisticsRwkvSetupApply()}
        </button>
    </div>
    {#if dirty}<p class="warning" role="status">
            {tr.statisticsRwkvSetupUnsaved()}
        </p>{/if}
    <SetupRows {rows} {propose} />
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
    {#if preset}
        <div class="fields">
            <label>
                {tr.deckConfigRwkvReviewMinInterveningReviews()}
                <input type="number" min="0" max="10000" bind:value={reviews} />
            </label>
            <label>
                {tr.deckConfigRwkvReviewMinElapsedSecs()}
                <input type="number" min="0" max="86400" bind:value={seconds} />
            </label>
            <button
                disabled={!valid(reviews, 0, 10000) ||
                    !valid(seconds, 0, 86400) ||
                    (reviews === preset.reviews && seconds === preset.seconds)}
                on:click={() =>
                    propose(
                        "spacing",
                        [
                            tr.deckConfigRwkvReviewMinInterveningReviews(),
                            tr.deckConfigRwkvReviewMinElapsedSecs(),
                        ],
                        [reviews, seconds],
                    )}
            >
                {tr.statisticsRwkvSetupSet()}
            </button>
        </div>
    {/if}
    <h3>{tr.deckConfigDailyLimits()}</h3>
    {#if preset}
        <p>{tr.statisticsRwkvSetupLimits()}</p>
        {#if preset.decks > 1}
            <p class="warning">⚠ {tr.statisticsRwkvSetupPerDeck()}</p>
        {/if}
        <div class="fields">
            <label>
                {tr.schedulingMaximumReviewsday()}
                <input type="number" min="0" max="9999" bind:value={maximum} />
            </label>
            <label>
                {tr.deckConfigRwkvReviewMinimumReviewsPerDay()}
                <input type="number" min="0" max={maximum} bind:value={minimum} />
            </label>
            <button
                disabled={!valid(maximum, 0, 9999) ||
                    !valid(minimum, 0, maximum) ||
                    (minimum === preset.minimum && maximum === preset.maximum)}
                on:click={() =>
                    propose(
                        "limits",
                        [
                            tr.schedulingMaximumReviewsday(),
                            tr.deckConfigRwkvReviewMinimumReviewsPerDay(),
                        ],
                        [maximum, minimum],
                    )}
            >
                {tr.statisticsRwkvSetupSet()}
            </button>
        </div>
        {#if !valid(maximum, 0, 9999) || !valid(minimum, 0, maximum)}<p class="warning">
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
        {:else}
            <p>{tr.statisticsRwkvSetupNoHistory()}</p>
        {/if}
        <div class="fields">
            <label>
                {tr.deckConfigDesiredRetention()} (%)
                <input type="number" min="10" max="99" bind:value={retention} />
            </label>
            <button
                disabled={!valid(retention, 10, 99) || retention === preset.retention}
                on:click={() =>
                    propose(
                        "retention",
                        [tr.deckConfigDesiredRetention() + " (%)"],
                        [retention],
                    )}
            >
                {tr.statisticsRwkvSetupSet()}
            </button>
        </div>
        <p>{tr.statisticsRwkvSetupRetention()}</p>
    {:else}
        <p>{tr.statisticsRwkvSetupPersonal()}</p>
    {/if}
    <h3>{tr.statisticsRwkvSetupShared()}</h3>
    <p>{tr.statisticsRwkvSetupGlobal()}</p>
    <SetupRows rows={shared} {propose} />
    <h3>{tr.statisticsRwkvSetupPreferences()}</h3>
    <SetupRows rows={preferences} {propose} />
    <details>
        <summary>{tr.statisticsRwkvSetupOptional()}</summary>
        {#each options as option}
            <div class="row">
                <div>{option.label}</div>
                <button
                    aria-pressed={option.value}
                    on:click={() =>
                        propose(option.key, [
                            option.label + " → " + toggle(!option.value),
                        ])}
                >
                    {toggle(option.value)}
                </button>
            </div>
        {/each}
        <p>{tr.statisticsRwkvSetupCounts()}</p>
        {#if preset}
            <div class="fields">
                <label>
                    {tr.deckConfigRwkvReviewRefreshInterval()}
                    <input type="number" min="1" max="10000" bind:value={refresh} />
                </label>
                <button
                    disabled={!valid(refresh, 1, 10000) || refresh === preset.refresh}
                    on:click={() =>
                        propose(
                            "refresh",
                            [tr.deckConfigRwkvReviewRefreshInterval()],
                            [refresh],
                        )}
                >
                    {tr.statisticsRwkvSetupSet()}
                </button>
            </div>
            <p>{tr.statisticsRwkvSetupSpeed()}</p>
        {/if}
    </details>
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
    li {
        margin-bottom: 0.4rem;
    }
    b {
        overflow-wrap: anywhere;
    }
</style>
