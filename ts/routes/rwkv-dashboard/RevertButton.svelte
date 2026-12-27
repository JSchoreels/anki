<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script context="module" lang="ts">
    export type Reverts = Map<string, { text: string; run: () => void }>;
</script>

<script lang="ts">
    import * as tr from "@generated/ftl";

    export let reverts: Reverts;
    export let name: string;
    export let label: string;
    $: revert = reverts.get(name);
</script>

{#if revert}
    <button
        aria-label={tr.statisticsRwkvSetupRevert() + " " + label + " · " + revert.text}
        on:click={revert.run}
    >
        {revert.text}
    </button>
{/if}

<style>
    button {
        max-width: 13rem;
        white-space: normal;
        overflow-wrap: anywhere;
    }
</style>
