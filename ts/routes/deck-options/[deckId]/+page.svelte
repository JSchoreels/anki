<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import { RwkvProfileSettings } from "@generated/anki/deck_config_pb";
    import * as tr from "@generated/ftl";
    import { get } from "svelte/store";

    import { onMount } from "svelte";
    import DeckOptionsPage from "../DeckOptionsPage.svelte";
    import { commitEditing } from "../lib";
    import type { PageData } from "./$types";
    import { deckOptionsRequireClose, deckOptionsReady } from "@generated/backend";

    export let data: PageData;
    let page: DeckOptionsPage;

    globalThis.anki ||= {};
    globalThis.anki.deckOptionsPendingChanges = async (): Promise<void> => {
        await commitEditing();
        if (
            !(await data.state.isModified()) ||
            confirm(tr.cardTemplatesDiscardChanges())
        ) {
            // Either there was no change, or the user accepted to discard the changes.
            deckOptionsRequireClose({});
        }
    };
    // If only the profile failed, reload the committed collection (including
    // newly assigned preset IDs), then restore just the unsaved local choices.
    const profileDraftKey = `deck-options-profile-${data.state.getTargetDeckId()}`;
    globalThis.anki.deckOptionsSaved = (profileSaveFailed = false): void => {
        if (profileSaveFailed) {
            sessionStorage.setItem(
                profileDraftKey,
                get(data.state.rwkvProfileSettings).toJsonString(),
            );
        }
        location.reload();
    };

    function closeRequested(): void {
        globalThis.anki.deckOptionsPendingChanges();
    }

    onMount(() => {
        globalThis.$deckOptions = new Promise((resolve, _reject) => {
            resolve(page);
        });
        data.state.resolveOriginalConfigs();
        const draft = sessionStorage.getItem(profileDraftKey);
        if (draft) {
            sessionStorage.removeItem(profileDraftKey);
            data.state.rwkvProfileSettings.set(
                RwkvProfileSettings.fromJsonString(draft),
            );
        }
        deckOptionsReady({});
    });
</script>

<DeckOptionsPage
    state={data.state}
    classic={data.classic}
    bind:this={page}
    on:close={closeRequested}
/>
