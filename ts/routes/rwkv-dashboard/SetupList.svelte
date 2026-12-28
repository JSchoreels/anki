<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script context="module" lang="ts">
    export interface ListState {
        open: boolean;
        top: number;
        left: number;
    }

    // Setup is remounted after each save. Keep list positions in the dashboard.
    export function rememberScroll(node: HTMLElement, state: ListState) {
        node.scrollTo(state.left, state.top);
        function save() {
            state.top = node.scrollTop;
            state.left = node.scrollLeft;
        }
        node.addEventListener("scroll", save);
        return { destroy: () => node.removeEventListener("scroll", save) };
    }
</script>

<script lang="ts">
    export let label: string;
    export let items: string[];
    export let state: ListState;
    export let warning = false;
    export let inlineSingle = false;
</script>

{#if items.length}
    <div class:warning>
        {#if inlineSingle && items.length === 1}
            {warning ? "⚠ " : ""}{label} · {items[0]}
        {:else}
            <details bind:open={state.open}>
                <summary>{warning ? "⚠ " : ""}{label} ({items.length})</summary>
                <ul use:rememberScroll={state}>
                    {#each items as item}
                        <li>{item}</li>
                    {/each}
                </ul>
            </details>
        {/if}
    </div>
{/if}

<style>
    div {
        margin-top: 0.4rem;
        color: var(--setup-muted);
        line-height: 1.45;
        font-size: 0.9rem;
        overflow-wrap: anywhere;
    }
    .warning {
        color: var(--rwkv-gold);
    }
    summary {
        cursor: pointer;
    }
    ul {
        max-height: min(12rem, 27vh);
        overflow: auto;
        margin: 0.3rem 0;
        padding-inline-start: 1.25rem;
        color: var(--fg);
        list-style: none;
    }
    li {
        padding: 0.25rem 0;
        border-bottom: 1px solid var(--border-subtle);
    }
</style>
