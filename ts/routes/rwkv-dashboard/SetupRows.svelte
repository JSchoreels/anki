<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import * as tr from "@generated/ftl";

    import RevertButton, { type Reverts } from "./RevertButton.svelte";
    import SetupList, { type ListState } from "./SetupList.svelte";

    export let reverts: Reverts;
    export let optional = false;
    export let rows: {
        key: string;
        label: string;
        current: string;
        target: string;
        reason: string;
        affected?: { state: ListState; items: string[] };
    }[];
    export let apply: (key: string) => void;
    $: indicator = optional ? "ⓘ" : "→";
    $: explanation = optional
        ? tr.statisticsRwkvSetupInfo()
        : tr.statisticsRwkvSetupWarning();
</script>

{#each rows as row}
    {@const match = row.current === row.target}
    <div class="setting" class:expandable={row.affected}>
        <span
            class:info={!match}
            role="img"
            aria-label={match ? tr.statisticsRwkvSetupMatch() : explanation}
        >
            {match ? "✓" : indicator}
        </span>
        <div>
            {row.label}
            {#if row.affected}
                <SetupList
                    {...row.affected}
                    label={row.current +
                        " → " +
                        row.target +
                        " · " +
                        tr.statisticsRwkvSetupAffected()}
                />
            {:else}
                <small>{row.current}{match ? "" : " → " + row.target}</small>
            {/if}
            {#if !match}<small class:info={optional}>{row.reason}</small>{/if}
        </div>
        {#if !match}
            <button
                aria-label={tr.statisticsRwkvSetupSet() + " " + row.label}
                on:click={() => apply(row.key)}
            >
                {tr.statisticsRwkvSetupSet()}
            </button>
        {/if}
        <RevertButton {reverts} name={row.key} label={row.label} />
    </div>
{/each}

<style>
    .setting {
        display: flex;
        align-items: center;
        gap: 0.75rem;
        padding: 0.6rem 0;
        border-bottom: 1px solid var(--border-subtle);
    }
    .setting div {
        flex: 1;
        min-width: 0;
        overflow-wrap: anywhere;
    }
    .expandable {
        align-items: flex-start;
    }
    small {
        display: block;
        color: var(--setup-muted);
        line-height: 1.45;
    }
    span {
        color: var(--rwkv-positive);
        font-weight: 700;
        width: 1.2em;
        text-align: center;
    }
    .info {
        color: var(--rwkv-blue);
    }
</style>
