<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import * as tr from "@generated/ftl";

    import RevertButton from "./RevertButton.svelte";

    export let reverts: Map<string, () => void>;
    export let rows: { key: string; label: string; current: string; target: string }[];
    export let apply: (key: string) => void;
</script>

{#each rows as row}
    {@const match = row.current === row.target}
    <div class="setting">
        <span
            class:warning={!match}
            role="img"
            aria-label={match
                ? tr.statisticsRwkvSetupMatch()
                : tr.statisticsRwkvSetupWarning()}
        >
            {match ? "✓" : "⚠"}
        </span>
        <div>
            {row.label}
            <small>{row.current}{match ? "" : " → " + row.target}</small>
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
    }
    small {
        display: block;
        color: var(--fg-subtle);
    }
    span {
        color: var(--rwkv-positive);
        font-weight: 700;
        width: 1.2em;
        text-align: center;
    }
    .warning {
        color: var(--rwkv-gold);
    }
</style>
