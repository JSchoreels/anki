<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import * as tr from "@generated/ftl";

    export let reverts: Map<string, () => void>;
    export let name: string;
    export let label: string;
    $: revert = reverts.get(name);
</script>

{#if revert}
    <button aria-label={tr.statisticsRwkvSetupRevert() + " " + label} on:click={revert}>
        {tr.statisticsRwkvSetupRevert()}
    </button>
{/if}
