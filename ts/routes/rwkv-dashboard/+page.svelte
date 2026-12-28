<!--
Copyright: Anki Software, LLC and contributors
License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
-->
<script lang="ts">
    import * as tr from "@generated/ftl";
    import { onMount } from "svelte";
    import { bridgeCommand, bridgeCommandsAvailable } from "@tslib/bridgecommand";
    import type { ChartKind } from "./chart";
    import type { Comparison, Day } from "./metrics";
    import Metrics from "./Metrics.svelte";
    import Setup, {
        reconcileDrafts,
        type SetupData,
        type SetupDrafts,
    } from "./Setup.svelte";
    import type { ListState } from "./SetupList.svelte";
    import type { WorkloadUpdate } from "./workload";
    import Workload from "./Workload.svelte";

    type Tab = ChartKind | "setup" | "files" | "workload";
    type Phase =
        "reading" | "preparing" | "unavailable" | "failed" | "empty" | "loaded";
    interface Status {
        state: "disabled" | "loading" | "error" | "ready";
        message: string;
        model: string;
        modelLabel: string;
        precision: string;
        files: { name: string; size: number | null; modified: number | null }[];
    }
    interface Update {
        showSetup?: boolean;
        setup?: SetupData;
        setupFailed?: boolean;
        status?: Status;
        phase?: Phase;
        progress?: { label: string; value: number; maximum: number };
        report?: string;
        copied?: boolean;
        comparison?: Comparison;
        daily?: Day[];
        workload?: WorkloadUpdate;
    }

    const tabs: [Tab, string][] = [
        ["daily", tr.statisticsRwkvDaily()],
        ["workload", tr.statisticsRwkvWorkload()],
        ["calibration", tr.statisticsRwkvCalibration()],
        ["um", "UM+"],
        ["files", tr.statisticsRwkvFiles()],
        ["setup", tr.statisticsRwkvSetupTab()],
    ];
    let tab: Tab = "daily";
    let setup: SetupData | undefined;
    let setupFailed = false;
    let scope = "";
    let showUnused = false;
    let differencesOnly = false;
    let showLimits = false;
    let showOptional = false;
    const drafts: SetupDrafts = new Map();
    const lists = new Map<string, ListState>();
    const restoreShared = new Map<string, boolean>();
    function selectTab(next: Tab): void {
        tab = next;
        if (next === "setup") {
            setup = undefined;
            setupFailed = false;
            bridgeCommand("rwkv:setup");
        }
    }
    let status: Status | undefined;
    let phase: Phase = "reading";
    let progress: Update["progress"];
    let report = "";
    let copied = false;
    let comparison: Comparison = { rwkv: [], fsrs: [], um: [] };
    let daily: Day[] = [];
    let reviewWindow = 0;
    let workload: WorkloadUpdate = { phase: "idle" };
    let workloadOpened = false;
    $: projecting = workload.phase === "running";
    $: showWorkload = tab === "workload" && (status?.state === "ready" || projecting);
    // Load the deck list on first use and preserve the selection across tabs.
    $: if (showWorkload) {
        workloadOpened = true;
    }
    $: busy = status?.state === "loading" || phase === "preparing";
    $: canPrepare =
        status?.state === "ready" &&
        (phase === "empty" ||
            phase === "failed" ||
            (phase === "loaded" && !comparison.um.length));

    const dateTime = new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "medium",
    });
    function fileSize(bytes: number): string {
        const unit = Math.min(
            3,
            Math.floor(Math.log(Math.max(bytes, 1)) / Math.log(1024)),
        );
        return (
            (bytes / 1024 ** unit).toLocaleString(undefined, {
                maximumFractionDigits: 1,
            }) +
            " " +
            ["B", "KiB", "MiB", "GiB"][unit]
        );
    }

    function receive(event: Event): void {
        const update = (event as CustomEvent<Update>).detail;
        if (update.showSetup) {
            selectTab("setup");
        }
        if (update.setup || update.setupFailed) {
            if (update.setup) {
                reconcileDrafts(drafts, update.setup);
            }
            setup = update.setup;
            setupFailed = !!update.setupFailed;
        }
        if (update.status) {
            status = update.status;
            if (status.state !== "loading") {
                progress = undefined;
            }
        }
        if (update.phase) {
            phase = update.phase;
        }
        if (update.workload) {
            workload = update.workload;
        }
        if (update.progress) {
            progress = update.progress;
        }
        if (update.daily) {
            daily = update.daily;
        }
        if (update.comparison) {
            comparison = update.comparison;
        }
        if (update.report) {
            report = update.report;
            copied = false;
        }
        if (update.copied) {
            copied = true;
        }
    }

    onMount(() => {
        window.addEventListener("rwkv-dashboard", receive);
        if (bridgeCommandsAvailable()) {
            bridgeCommand("rwkv:ready");
        }
        return () => window.removeEventListener("rwkv-dashboard", receive);
    });
</script>

<main aria-label="RWKV">
    {#if status}
        <header>
            <strong class={status.state} role="status">{status.message}</strong>
            <span class="model" title={status.model}>
                {status.modelLabel} · {status.precision.replaceAll("_", " ")}
            </span>
        </header>
    {/if}
    {#if report}
        <section class="report">
            <h2>{tr.statisticsRwkvReport()}</h2>
            <textarea
                readonly
                aria-label={tr.statisticsRwkvReport()}
                value={report}
            ></textarea>
        </section>
        <footer>
            <button on:click={() => (report = "")}>{tr.statisticsRwkvBack()}</button>
            <button on:click={() => bridgeCommand("rwkv:copy")}>
                {copied ? tr.statisticsRwkvCopied() : tr.statisticsRwkvCopy()}
            </button>
        </footer>
    {:else}
        <nav>
            {#each tabs as [key, title]}
                <button
                    class="btn"
                    aria-pressed={tab === key}
                    on:click={() => selectTab(key)}
                >
                    {title}
                </button>
            {/each}
        </nav>
        {#if status?.state === "error"}
            <div class="action">
                <button on:click={() => bridgeCommand("rwkv:build")}>
                    {tr.statisticsRwkvBuild()}
                </button>
            </div>
        {:else if busy && progress}
            <div class="action">
                {progress.label}
                <progress value={progress.value} max={progress.maximum || 1}></progress>
            </div>
        {/if}
        {#if tab === "setup"}
            <section class="setup-panel">
                {#if setupFailed}
                    <button on:click={() => selectTab("setup")}>
                        {tr.statisticsRwkvSetupRetry()}
                    </button>
                {:else if setup}
                    {#key setup}
                        <Setup
                            data={setup}
                            bind:scope
                            bind:showUnused
                            bind:differencesOnly
                            bind:showLimits
                            bind:showOptional
                            {drafts}
                            {lists}
                            {restoreShared}
                        />
                    {/key}
                {:else}
                    {tr.statisticsRwkvSetupLoading()}
                {/if}
            </section>
        {:else if tab === "files" && status}
            <section>
                <table>
                    <thead>
                        <tr>
                            <th>{tr.statisticsRwkvFiles()}</th>
                            <th>{tr.statisticsRwkvSize()}</th>
                            <th>{tr.statisticsRwkvModified()}</th>
                        </tr>
                    </thead>
                    <tbody>
                        {#each status.files as file}
                            <tr>
                                <td>{file.name}</td>
                                {#if file.size === null || file.modified === null}
                                    <td class="error" colspan="2">
                                        {tr.statisticsRwkvUnavailable()}
                                    </td>
                                {:else}
                                    <td>{fileSize(file.size)}</td>
                                    <td>{dateTime.format(file.modified)}</td>
                                {/if}
                            </tr>
                        {/each}
                    </tbody>
                </table>
            </section>
        {:else if !showWorkload && phase !== "loaded"}
            <section class="notice" role="status">
                {#if status?.state === "disabled"}
                    <span class="setup">{tr.statisticsRwkvSetup()}</span>
                    <button on:click={() => selectTab("setup")}>
                        {tr.statisticsRwkvSetupOpen()}
                    </button>
                {:else if phase === "unavailable"}
                    {status?.message}
                {:else if phase === "failed"}
                    {tr.statisticsRwkvReadFailed()}
                {:else if phase === "empty"}
                    {tr.statisticsRwkvEmpty()}
                {:else}
                    {phase === "preparing"
                        ? tr.statisticsRwkvPreparing()
                        : tr.statisticsRwkvReading()}
                {/if}
            </section>
        {/if}
        {#if phase === "loaded" && tab !== "workload" && tab !== "setup"}
            <section hidden={tab === "files"}>
                <Metrics
                    kind={tab === "files" ? "daily" : tab}
                    {daily}
                    {comparison}
                    bind:reviewWindow
                />
            </section>
        {/if}
        {#if canPrepare && !projecting && tab !== "setup" && tab !== "files" && tab !== "workload"}
            <div class="action">
                <button on:click={() => bridgeCommand("rwkv:prepare")}>
                    {tr.statisticsRwkvPrepare()}
                </button>
            </div>
        {/if}
    {/if}
    {#if workloadOpened}
        <section hidden={!!report || !showWorkload}>
            <Workload bind:workload {busy} />
        </section>
    {/if}
    {#if !report}
        <footer>
            <span>{tr.statisticsRwkvCache()}</span>
            <button on:click={() => bridgeCommand("rwkv:diagnostics")}>
                {tr.statisticsRwkvExport()}
            </button>
        </footer>
    {/if}
</main>

<style>
    main {
        --rwkv-blue: #176ac4;
        --rwkv-prediction: #767676;
        --rwkv-gold: #a96300;
        --rwkv-positive: #07805b;
        --rwkv-negative: #bf3744;
        --pad: clamp(12px, 3.5vw, 26px);
        display: flex;
        flex-direction: column;
        min-height: 100vh;
        color: var(--fg);
        font-variant-numeric: tabular-nums;
    }

    :global(.night-mode) main {
        --rwkv-blue: #73b5ff;
        --rwkv-prediction: #ababab;
        --rwkv-gold: #ffbe63;
        --rwkv-positive: #57d8ad;
        --rwkv-negative: #ff8782;
    }

    header,
    nav,
    footer,
    .action {
        display: flex;
        align-items: center;
        flex-wrap: wrap;
        padding: 0.9rem var(--pad);
        gap: 0.8rem;
    }

    header {
        padding-bottom: 0.4rem;
    }
    h2 {
        font-size: 1.1rem;
    }
    .model {
        margin-inline-start: auto;
        overflow-wrap: anywhere;
    }
    strong {
        padding: 0.25rem 0.6rem;
        border-radius: 0.9rem;
        background: color-mix(in srgb, currentColor 9%, transparent);
        font-size: 0.86rem;
    }
    .ready {
        color: var(--rwkv-positive);
    }
    .error {
        color: var(--rwkv-negative);
    }
    .loading {
        color: var(--rwkv-gold);
    }
    .model,
    footer,
    .disabled,
    th,
    .notice {
        color: var(--fg-subtle);
    }
    nav,
    footer {
        justify-content: space-between;
    }
    nav {
        padding-block: 0;
        border-bottom: 1px solid var(--border-subtle);
    }
    nav button {
        border: 0;
        background: none;
        color: var(--fg-subtle);
        padding: 0.9rem 0.2rem;
        box-shadow: none;
        border-radius: 0;
        border-bottom: 2px solid transparent;
    }
    nav button[aria-pressed="true"],
    nav button:hover {
        color: var(--rwkv-blue);
        border-bottom-color: currentColor;
    }
    section {
        flex: 1;
        padding: 1.1rem var(--pad);
    }
    .action,
    .notice {
        justify-content: center;
    }
    .notice {
        display: grid;
        place-content: center;
        text-align: center;
    }
    .setup {
        max-width: 52ch;
        white-space: pre-line;
    }
    .setup-panel {
        box-sizing: border-box;
        width: min(100%, 74rem);
        margin-inline: auto;
        --setup-muted: color-mix(in srgb, var(--fg) 72%, var(--canvas));
    }
    :global(html:not(.night-mode)) .setup-panel {
        --rwkv-gold: #884b00;
        --rwkv-blue: #115caa;
        --rwkv-positive: #056d4d;
    }
    table {
        width: 100%;
    }
    th,
    td {
        padding: 0.85rem 0.3rem;
        border-bottom: 1px solid var(--border-subtle);
        text-align: end;
    }
    td:first-child,
    th:first-child {
        text-align: start;
        overflow-wrap: anywhere;
    }
    td:first-child,
    textarea {
        font-family: monospace;
    }
    .report {
        display: flex;
        flex-direction: column;
    }
    textarea {
        flex: 1;
        width: 100%;
        min-height: 18rem;
        color: var(--fg);
    }
    footer {
        font-size: 0.9rem;
        border-top: 1px solid var(--border-subtle);
        background: var(--canvas-inset);
    }
</style>
