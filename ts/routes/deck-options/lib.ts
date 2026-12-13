// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import type { PlainMessage } from "@bufbuild/protobuf";
import { OpChanges } from "@generated/anki/collection_pb";
import type { DeckConfigsForUpdate, DeckConfigsForUpdate_CurrentDeck } from "@generated/anki/deck_config_pb";
import {
    DeckConfig,
    DeckConfig_Config,
    DeckConfig_Config_FsrsVersion,
    DeckConfigsForUpdate_CurrentDeck_Limits,
    RwkvProfileSettings,
    UpdateDeckConfigsMode,
    UpdateDeckConfigsRequest,
} from "@generated/anki/deck_config_pb";
import { Empty } from "@generated/anki/generic_pb";
import { updateDeckConfigs } from "@generated/backend";
import { postProto } from "@generated/post";
import { localeCompare } from "@tslib/i18n";
import { promiseWithResolver } from "@tslib/promise";
import { cloneDeep, isEqual, isEqualWith } from "lodash-es";
import { tick } from "svelte";
import type { Readable, Writable } from "svelte/store";
import { get, readable, writable } from "svelte/store";

import type { DynamicSvelteComponent } from "$lib/sveltelib/dynamicComponent";

import { type ScheduleCopyOptions, withCopiedSchedule, withCopiedScheduleAuxData } from "./apply-schedule";
import { fsrsParamDiagnostics } from "./fsrs-param-diagnostics";

export type DeckOptionsId = bigint;

const saveActions = {
    build: "updateDeckConfigsAndBuildRwkvStateCache",
    calibrate: "updateDeckConfigsAndPrepareRwkvCalibration",
    reschedule: "updateDeckConfigsAndRescheduleRwkvCards",
} as const;
export type RwkvSaveAction = keyof typeof saveActions;

/** RWKV model sizes, stored in the profile's model key (qt/aqt/rwkv_model.py). */
export const RWKV_MODEL_BIG = "legacy";
export const RWKV_MODEL_SMALL = "sm72e25";
export const RWKV_MODEL_TINY = "tiny";
// The profile's default stored state precision, as
// RWKV_STATE_PRECISION_DEFAULT in qt/aqt/rwkv_precision.py (the backend always
// sends the profile's value; this is only the fallback).
export const RWKV_DEFAULT_STATE_PRECISION = "compact_lowrank";
/** Older small models (and the default small model (SM63) by its own value):
 * still run until a save, which stores Small instead. */
export const RWKV_OLDER_SMALL_MODELS = ["sm40", "sm36", "sm55", "sm56", "sm72", "sm72e20", "sm63"];

export interface ConfigWithCount {
    config: DeckConfig;
    useCount: number;
}

export interface RwkvSchedulerUsage {
    curve: boolean;
    instant: boolean;
}

/** Info for showing the top selector */
export interface ConfigListEntry {
    idx: number;
    name: string;
    useCount: number;
    current: boolean;
}

async function updateDeckConfigsAndClose(
    input: PlainMessage<UpdateDeckConfigsRequest>,
): Promise<void> {
    await postProto(
        "updateDeckConfigsAndClose",
        new UpdateDeckConfigsRequest(input),
        OpChanges,
    );
}

type AllConfigs =
    & Required<
        Pick<
            PlainMessage<UpdateDeckConfigsRequest>,
            | "configs"
            | "cardStateCustomizer"
            | "limits"
            | "newCardsIgnoreReviewLimit"
            | "loadBalancerEnabled"
            | "fsrsShortTermWithStepsEnabled"
            | "fsrsLearningQueuesDisabled"
            | "applyAllParentLimits"
            | "fsrs"
            | "fsrsReschedule"
            | "reviewFuzzEnabled"
            | "reviewFuzzBase"
            | "reviewFuzzFactorShort"
            | "reviewFuzzFactorMid"
            | "reviewFuzzFactorLong"
        >
    >
    & {
        currentConfig: DeckConfig_Config;
        rwkvProfileSettings: RwkvProfileSettings;
        rwkvRespectSubdeckMinimums: boolean;
        rwkvApplyRespectSubdeckMinimumsToChildren: boolean;
    };

export class DeckOptionsState {
    readonly currentConfig: Writable<DeckConfig_Config>;
    readonly rwkvProfileSettings: Writable<RwkvProfileSettings>;
    readonly rwkvCollectionCounts: { cards: number; notes: number } | undefined;
    readonly rwkvSchedulerUsage: Writable<RwkvSchedulerUsage> = writable({ curve: false, instant: false });
    readonly currentAuxData: Writable<Record<string, unknown>>;
    readonly configList: Readable<ConfigListEntry[]>;
    readonly cardStateCustomizer: Writable<string>;
    readonly currentDeck: DeckConfigsForUpdate_CurrentDeck;
    readonly fieldNames: string[];
    readonly deckLimits: Writable<DeckConfigsForUpdate_CurrentDeck_Limits>;
    readonly rwkvRespectSubdeckMinimums: Writable<boolean>;
    readonly rwkvApplyRespectSubdeckMinimumsToChildren: Writable<boolean> = writable(false);
    readonly defaults: DeckConfig_Config;
    readonly addonComponents: Writable<DynamicSvelteComponent[]>;
    readonly newCardsIgnoreReviewLimit: Writable<boolean>;
    readonly loadBalancerEnabled: Writable<boolean>;
    readonly applyAllParentLimits: Writable<boolean>;
    readonly fsrs: Writable<boolean>;
    readonly fsrsShortTermWithStepsEnabled: Writable<boolean>;
    readonly fsrsLearningQueuesDisabled: Writable<boolean>;
    readonly fsrsReschedule: Writable<boolean> = writable(false);
    readonly fsrsHealthCheck: Writable<boolean>;
    readonly reviewFuzzEnabled: Writable<boolean>;
    readonly reviewFuzzBase: Writable<number>;
    readonly reviewFuzzFactorShort: Writable<number>;
    readonly reviewFuzzFactorMid: Writable<number>;
    readonly reviewFuzzFactorLong: Writable<number>;
    readonly legacyEvaluate: boolean;
    readonly daysSinceLastOptimization: Writable<number>;
    readonly currentPresetName: Writable<string>;
    /** Used to detect if there are any pending changes */
    readonly originalConfigsPromise: Promise<AllConfigs>;
    readonly originalConfigsResolve: (value: AllConfigs) => void;

    private targetDeckId: DeckOptionsId;
    private configs: ConfigWithCount[];
    private selectedIdx: number;
    private configListSetter!: (val: ConfigListEntry[]) => void;
    private modifiedConfigs: Set<DeckOptionsId> = new Set();
    private removedConfigs: DeckOptionsId[] = [];
    private schemaModified: boolean;
    private _presetAssignmentsChanged = false;
    // tracks presets that have already been
    // selected/loaded once, via their ids.
    // needed for proper change detection
    private loadedPresets: Set<DeckConfig["id"]> = new Set();

    constructor(targetDeckId: DeckOptionsId, data: DeckConfigsForUpdate) {
        this.targetDeckId = targetDeckId;
        this.currentDeck = data.currentDeck!;
        this.fieldNames = data.fieldNames;
        this.rwkvProfileSettings = writable(
            data.rwkvProfileSettings ?? new RwkvProfileSettings({
                model: RWKV_MODEL_SMALL,
                statePrecision: RWKV_DEFAULT_STATE_PRECISION,
            }),
        );
        this.rwkvCollectionCounts = data.rwkvCollectionCounts
            ? {
                cards: Number(data.rwkvCollectionCounts.cards),
                notes: Number(data.rwkvCollectionCounts.notes),
            }
            : undefined;
        this.defaults = data.defaults!.config!;
        this.configs = data.allConfig.map((config) => {
            const configInner = config.config!;

            return {
                config: configInner,
                useCount: config.useCount!,
            };
        });
        this.selectedIdx = Math.max(
            0,
            this.configs.findIndex((c) => c.config.id === this.currentDeck.configId),
        );
        this.sortConfigs();
        this.cardStateCustomizer = writable(data.cardStateCustomizer);
        this.deckLimits = writable(data.currentDeck?.limits ?? createLimits());
        this.rwkvRespectSubdeckMinimums = writable(
            data.currentDeck?.limits?.rwkvRespectSubdeckMinimums ?? false,
        );
        this.newCardsIgnoreReviewLimit = writable(data.newCardsIgnoreReviewLimit);
        this.loadBalancerEnabled = writable(data.loadBalancerEnabled);
        this.applyAllParentLimits = writable(data.applyAllParentLimits);
        this.fsrs = writable(data.fsrs);
        this.fsrsShortTermWithStepsEnabled = writable(
            data.fsrsShortTermWithStepsEnabled,
        );
        this.fsrsLearningQueuesDisabled = writable(data.fsrsLearningQueuesDisabled);
        this.fsrsHealthCheck = writable(data.fsrsHealthCheck);
        this.reviewFuzzEnabled = writable(data.reviewFuzzEnabled);
        this.reviewFuzzBase = writable(data.reviewFuzzBase);
        this.reviewFuzzFactorShort = writable(data.reviewFuzzFactorShort);
        this.reviewFuzzFactorMid = writable(data.reviewFuzzFactorMid);
        this.reviewFuzzFactorLong = writable(data.reviewFuzzFactorLong);
        this.legacyEvaluate = data.fsrsLegacyEvaluate;
        this.daysSinceLastOptimization = writable(data.daysSinceLastFsrsOptimize);

        // decrement the use count of the starting item, as we'll apply +1 to currently
        // selected one at display time
        this.configs[this.selectedIdx].useCount -= 1;
        this.currentConfig = writable(this.getCurrentConfig());
        this.currentAuxData = writable(this.getCurrentAuxData());
        this.currentPresetName = writable(this.configs[this.selectedIdx].config.name);
        this.configList = readable(this.getConfigList(), (set) => {
            this.configListSetter = set;
            return;
        });
        this.schemaModified = data.schemaModified;
        this.addonComponents = writable([]);

        // create a temporary subscription to force our setters to be set immediately,
        // so unit tests don't get stale results
        get(this.configList);

        // update our state when the current config is changed
        this.currentConfig.subscribe((val) => this.onCurrentConfigChanged(val));
        this.currentAuxData.subscribe((val) => this.onCurrentAuxDataChanged(val));

        // no need to call markCurrentPresetAsLoaded here
        // since any changes components make will be before
        // originalConfigsResolve is called on mount
        this.loadedPresets.add(this.configs[this.selectedIdx].config.id);

        // Must be resolved after all components are mounted, as some components
        // may modify the config during their initialization.
        [this.originalConfigsPromise, this.originalConfigsResolve] = promiseWithResolver<AllConfigs>();
    }

    /**
     * Patch the original config if components change it after preset select
     * `EasyDays` and `DateInput` both do this when their settings are blank
     * We only need to patch when the preset is first selected.
     */
    async markCurrentPresetAsLoaded(): Promise<void> {
        const id = this.configs[this.selectedIdx].config.id;
        const loaded = this.loadedPresets;
        // ignore new presets with an id of 0
        if (id && !loaded.has(id)) {
            // preset was loaded for the first time, patch original config
            loaded.add(id);
            const original = await this.originalConfigsPromise;
            // can't index into `original` with `this.selectedIdx` due to `sortConfigs`
            const idx = original.configs.findIndex((conf) => conf.id === id);
            // this should never be -1, since new presets are excluded, and removed presets aren't considered
            if (idx !== -1) {
                original.configs[idx] = cloneDeep(
                    this.configs[this.selectedIdx].config,
                );
            }
        }
    }

    setCurrentIndex(index: number): void {
        this.selectedIdx = index;
        this._presetAssignmentsChanged = true;
        this.updateCurrentConfig();
        // use counts have changed
        this.updateConfigList();
        // wait for components that modify config on preset select
        tick().then(() => this.markCurrentPresetAsLoaded());
    }

    getCurrentName(): string {
        return this.configs[this.selectedIdx].config.name;
    }

    getCurrentNameForSearch(): string {
        return escapeSearchText(this.getCurrentName());
    }

    getCurrentDeckNameForSearch(): string {
        return escapeSearchText(this.currentDeck.name);
    }

    getTargetDeckId(): DeckOptionsId {
        return this.targetDeckId;
    }

    getCurrentConfigId(): DeckOptionsId {
        return this.configs[this.selectedIdx].config.id;
    }

    getSubtreeConfigIds(): bigint[] {
        return this.currentDeck.subtreeConfigIds;
    }

    getConfigById(id: DeckConfig["id"]): DeckConfig | undefined {
        return this.configs.find((c) => c.config.id === id)?.config;
    }

    incompatibleFsrsParamPresetNames(): string[] {
        return this.configs.flatMap(({ config }) => {
            const inner = config.config;
            if (!inner || fsrsParamDiagnostics(selectedFsrsParams(inner)).valid) {
                return [];
            }

            return [config.name];
        });
    }

    clearIncompatibleFsrsParams(): number {
        let cleared = 0;
        for (const config of this.configs.map((c) => c.config)) {
            const inner = config.config;
            if (!inner || fsrsParamDiagnostics(selectedFsrsParams(inner)).valid) {
                continue;
            }

            config.config = withSelectedFsrsParams(inner, []);
            if (config.id) {
                this.modifiedConfigs.add(config.id);
            }
            cleared += 1;
        }

        if (cleared) {
            this.updateCurrentConfig();
        }

        return cleared;
    }

    applyScheduleToAllPresets(options: ScheduleCopyOptions): void {
        const source = get(this.currentConfig);
        const sourceAux = get(this.currentAuxData);
        for (const { config } of this.configs) {
            if (config === this.configs[this.selectedIdx].config) {
                continue;
            }
            const current = config.config!;
            const updated = withCopiedSchedule(current, source, options);
            if (options.settings) {
                const currentAux = bytesToObject(current.other);
                const updatedAux = withCopiedScheduleAuxData(currentAux, sourceAux);
                if (!isEqual(currentAux, updatedAux)) {
                    updated.other = new TextEncoder().encode(JSON.stringify(updatedAux));
                }
            }
            if (!isEqual(current, updated)) {
                config.config = updated;
                if (config.id) {
                    this.modifiedConfigs.add(config.id);
                    // Selecting this preset later must not treat the copied values as its original baseline.
                    this.loadedPresets.add(config.id);
                }
            }
        }
        this.updateRwkvSchedulerUsage();
    }

    setCurrentName(name: string): void {
        if (this.configs[this.selectedIdx].config.name === name) {
            return;
        }
        const uniqueName = this.ensureNewNameUnique(name);
        const config = this.configs[this.selectedIdx].config;
        config.name = uniqueName;
        if (config.id) {
            this.modifiedConfigs.add(config.id);
        }
        this.sortConfigs();
        this.updateConfigList();
    }

    /** Adds a new config, making it current. */
    addConfig(name: string): void {
        this.addConfigFrom(name, this.defaults);
    }

    /** Clone the current config, making it current. */
    cloneConfig(name: string): void {
        this.addConfigFrom(name, this.configs[this.selectedIdx].config.config!);
    }

    /** Clone the current config, making it current. */
    private addConfigFrom(name: string, source: DeckConfig_Config): void {
        const uniqueName = this.ensureNewNameUnique(name);
        const config = new DeckConfig({
            id: 0n,
            name: uniqueName,
            config: new DeckConfig_Config(cloneDeep(source)),
        });
        const configWithCount = { config, useCount: 0 };
        this.configs.push(configWithCount);
        this.selectedIdx = this.configs.length - 1;
        this._presetAssignmentsChanged = true;
        this.sortConfigs();
        this.updateCurrentConfig();
        this.updateConfigList();
    }

    removalWilLForceFullSync(): boolean {
        return !this.schemaModified && this.configs[this.selectedIdx].config.id !== 0n;
    }

    defaultConfigSelected(): boolean {
        return this.configs[this.selectedIdx].config.id === 1n;
    }

    /** Will throw if the default deck is selected. */
    removeCurrentConfig(): void {
        const currentId = this.configs[this.selectedIdx].config.id;
        if (currentId === 1n) {
            throw Error("can't remove default config");
        }
        if (currentId !== 0n) {
            this.removedConfigs.push(currentId);
            this.schemaModified = true;
        }
        this.configs.splice(this.selectedIdx, 1);
        const newIdx = Math.max(0, this.selectedIdx - 1);
        this.setCurrentIndex(newIdx);
    }

    dataForSaving(mode: UpdateDeckConfigsMode): PlainMessage<UpdateDeckConfigsRequest> {
        const modifiedConfigsExcludingCurrent = this.configs
            .map((c) => c.config)
            .filter((c, idx) => {
                return (
                    idx !== this.selectedIdx
                    && (c.id === 0n || this.modifiedConfigs.has(c.id))
                );
            });
        const configs = [
            ...modifiedConfigsExcludingCurrent,
            // current must come last, even if unmodified
            this.configs[this.selectedIdx].config,
        ];
        const rwkvProfileSettings = new RwkvProfileSettings(get(this.rwkvProfileSettings));
        if (
            mode !== UpdateDeckConfigsMode.COMPUTE_ALL_PARAMS
            && RWKV_OLDER_SMALL_MODELS.includes(rwkvProfileSettings.model)
        ) {
            rwkvProfileSettings.model = RWKV_MODEL_SMALL;
        }
        return {
            targetDeckId: this.targetDeckId,
            rwkvProfileSettings,
            removedConfigIds: this.removedConfigs,
            configs,
            mode,
            cardStateCustomizer: get(this.cardStateCustomizer),
            limits: {
                ...get(this.deckLimits),
                rwkvRespectSubdeckMinimums: get(this.rwkvRespectSubdeckMinimums),
                rwkvApplyRespectSubdeckMinimumsToChildren: mode !== UpdateDeckConfigsMode.COMPUTE_ALL_PARAMS
                    && get(this.rwkvApplyRespectSubdeckMinimumsToChildren),
            },
            newCardsIgnoreReviewLimit: get(this.newCardsIgnoreReviewLimit),
            loadBalancerEnabled: get(this.loadBalancerEnabled),
            applyAllParentLimits: get(this.applyAllParentLimits),
            fsrs: get(this.fsrs),
            fsrsShortTermWithStepsEnabled: get(this.fsrsShortTermWithStepsEnabled),
            fsrsLearningQueuesDisabled: get(this.fsrsLearningQueuesDisabled),
            fsrsReschedule: get(this.fsrsReschedule),
            fsrsHealthCheck: get(this.fsrsHealthCheck),
            reviewFuzzEnabled: get(this.reviewFuzzEnabled),
            reviewFuzzBase: get(this.reviewFuzzBase),
            reviewFuzzFactorShort: get(this.reviewFuzzFactorShort),
            reviewFuzzFactorMid: get(this.reviewFuzzFactorMid),
            reviewFuzzFactorLong: get(this.reviewFuzzFactorLong),
        };
    }

    presetAssignmentsChanged(): boolean {
        return this._presetAssignmentsChanged;
    }

    // A desktop response acknowledges submission. Qt reloads the committed
    // options on success, so all one-time choices stay in the draft until then.
    async save(mode: UpdateDeckConfigsMode, closeOnSuccess = false): Promise<void> {
        const request = this.dataForSaving(mode);
        if (closeOnSuccess) {
            await updateDeckConfigsAndClose(request);
        } else {
            await updateDeckConfigs(request);
        }
    }

    async saveAndRunRwkvAction(action: RwkvSaveAction): Promise<void> {
        const input = this.dataForSaving(UpdateDeckConfigsMode.NORMAL);
        await postProto(saveActions[action], new UpdateDeckConfigsRequest(input), Empty);
    }

    private onCurrentConfigChanged(config: DeckConfig_Config): void {
        const configOuter = this.configs[this.selectedIdx].config;
        if (!isEqual(config, configOuter.config)) {
            configOuter.config = config;
            if (configOuter.id) {
                this.modifiedConfigs.add(configOuter.id);
            }
        }
        this.updateRwkvSchedulerUsage();
    }

    private updateRwkvSchedulerUsage(): void {
        this.rwkvSchedulerUsage.set({
            curve: this.configs.some(({ config }) => config.config?.rwkvReviewEnabled),
            instant: this.configs.some(({ config }) => config.config?.rwkvReviewInstantOrderEnabled),
        });
    }

    private onCurrentAuxDataChanged(data: Record<string, unknown>): void {
        const current = this.getCurrentAuxData();
        if (!isEqual(current, data)) {
            this.currentConfig.update((config) => {
                const asBytes = new TextEncoder().encode(JSON.stringify(data));
                config.other = asBytes;
                return config;
            });
        }
    }

    private ensureNewNameUnique(name: string): string {
        const idx = this.configs.findIndex((e) => e.config.name === name);
        if (idx !== -1) {
            return name + (new Date().getTime() / 1000).toFixed(0);
        } else {
            return name;
        }
    }

    private updateCurrentConfig(): void {
        this.currentConfig.set(this.getCurrentConfig());
        this.currentAuxData.set(this.getCurrentAuxData());
    }

    private updateConfigList(): void {
        this.configListSetter?.(this.getConfigList());
        this.currentPresetName.set(this.configs[this.selectedIdx].config.name);
    }

    /** Returns a copy of the currently selected config. */
    private getCurrentConfig(): DeckConfig_Config {
        return cloneDeep(this.configs[this.selectedIdx].config.config!);
    }

    /** Extra data associated with current config (for add-ons) */
    private getCurrentAuxData(): Record<string, unknown> {
        const conf = this.configs[this.selectedIdx].config.config!;
        return bytesToObject(conf.other);
    }

    private sortConfigs() {
        const currentConfigName = this.configs[this.selectedIdx].config.name;
        this.configs.sort((a, b) => localeCompare(a.config.name, b.config.name, { sensitivity: "base" }));
        this.selectedIdx = this.configs.findIndex(
            (c) => c.config.name == currentConfigName,
        );
    }

    private getConfigList(): ConfigListEntry[] {
        const list: ConfigListEntry[] = this.configs.map((c, idx) => {
            const useCount = c.useCount + (idx === this.selectedIdx ? 1 : 0);
            return {
                name: c.config.name,
                current: idx === this.selectedIdx,
                idx,
                useCount,
            };
        });
        return list;
    }

    private getAllConfigs(): AllConfigs {
        return cloneDeep({
            configs: this.configs.map((c) => c.config),
            cardStateCustomizer: get(this.cardStateCustomizer),
            limits: get(this.deckLimits),
            newCardsIgnoreReviewLimit: get(this.newCardsIgnoreReviewLimit),
            loadBalancerEnabled: get(this.loadBalancerEnabled),
            applyAllParentLimits: get(this.applyAllParentLimits),
            fsrs: get(this.fsrs),
            fsrsShortTermWithStepsEnabled: get(this.fsrsShortTermWithStepsEnabled),
            fsrsLearningQueuesDisabled: get(this.fsrsLearningQueuesDisabled),
            fsrsReschedule: get(this.fsrsReschedule),
            reviewFuzzEnabled: get(this.reviewFuzzEnabled),
            reviewFuzzBase: get(this.reviewFuzzBase),
            reviewFuzzFactorShort: get(this.reviewFuzzFactorShort),
            reviewFuzzFactorMid: get(this.reviewFuzzFactorMid),
            reviewFuzzFactorLong: get(this.reviewFuzzFactorLong),
            currentConfig: get(this.currentConfig),
            rwkvProfileSettings: get(this.rwkvProfileSettings),
            rwkvRespectSubdeckMinimums: get(this.rwkvRespectSubdeckMinimums),
            rwkvApplyRespectSubdeckMinimumsToChildren: get(this.rwkvApplyRespectSubdeckMinimumsToChildren),
        });
    }

    async isModified(): Promise<boolean> {
        const original = await this.originalConfigsPromise;
        const current = this.getAllConfigs();
        return !isEqualWith(original, current, (lhs, rhs) => {
            if (typeof lhs === "number" && typeof rhs === "number") {
                // rslib hands us 32-bit floats (f32), while ts uses 64-bit floats
                // SpinBox and ParamsInput both round their values as f64 on blur
                // while the original config's corresponding value remains an f32
                // so we convert both to f32 before checking for equality
                return Math.fround(lhs) === Math.fround(rhs);
            }
            // undefined means fallback to isEqual
        });
    }

    resolveOriginalConfigs(): void {
        this.originalConfigsResolve(this.getAllConfigs());
    }
}

function bytesToObject(bytes: Uint8Array): Record<string, unknown> {
    if (!bytes.length) {
        return {};
    }

    let obj: Record<string, unknown>;

    try {
        obj = JSON.parse(new TextDecoder().decode(bytes));
    } catch (err) {
        console.log(`invalid json in deck config`);
        return {};
    }

    if (obj.constructor !== Object) {
        console.log(`invalid object in deck config`);
        return {};
    }

    return obj;
}

export function createLimits(): DeckConfigsForUpdate_CurrentDeck_Limits {
    return new DeckConfigsForUpdate_CurrentDeck_Limits({});
}

export function escapeSearchText(text: string): string {
    return text.replace(/([\\"])/g, "\\$1");
}

export class ValueTab {
    readonly title: string;
    value: number | null;
    private setter: (value: number | null) => void;
    private disabledValue: number | null;
    private startValue: number | null;
    private initialValue: number | null;

    constructor(
        title: string,
        value: number | null,
        setter: (value: number | null) => void,
        disabledValue: number | null,
        startValue: number | null,
    ) {
        this.title = title;
        this.value = this.initialValue = value;
        this.setter = setter;
        this.disabledValue = disabledValue;
        this.startValue = startValue;
    }

    reset(): void {
        this.setter(this.initialValue);
    }

    disable(): void {
        // A remounted TabbedValue infers the active tab from non-null values.
        // Remember the last edit only for an explicit switch back to this tab.
        this.startValue = this.value ?? this.startValue;
        this.value = null;
        this.setter(this.disabledValue);
    }

    enable(fallbackValue: number): void {
        this.value = this.value ?? this.startValue ?? fallbackValue;
        this.setter(this.value);
    }

    setValue(value: number): void {
        this.value = value;
        this.setter(value);
    }
}

/** Ensure blur handler has fired so changes get committed. */
export async function commitEditing(): Promise<void> {
    if (document.activeElement instanceof HTMLElement) {
        document.activeElement.blur();
    }
    await tick();
}

function fsrsParamsUsable(params: number[] | undefined): params is number[] {
    if (!params || params.length === 0) {
        return false;
    }
    if (![17, 19, 21, 34].includes(params.length)) {
        return false;
    }
    return params.every((w) => Number.isFinite(w));
}

function selectedFsrsParams(config: DeckConfig_Config): number[] {
    switch (config.fsrsVersion) {
        case DeckConfig_Config_FsrsVersion.SIX:
            return config.fsrsParams6;
        case DeckConfig_Config_FsrsVersion.FIVE:
            return config.fsrsParams5;
        case DeckConfig_Config_FsrsVersion.FOUR:
            return config.fsrsParams4;
        default:
            return config.fsrsParams7;
    }
}

export function fsrsParamsForEvaluation(
    config: DeckConfig_Config,
    defaults: DeckConfig_Config,
): number[] {
    const params = selectedFsrsParams(config);
    // The legacy evaluation API preserves empty arrays as FSRS-6 defaults;
    // resolve FSRS-7 defaults explicitly when that version is selected.
    return config.fsrsVersion === DeckConfig_Config_FsrsVersion.SEVEN && params.length === 0
        ? defaults.fsrsParams7
        : params;
}

export function withSelectedFsrsParams(
    config: DeckConfig_Config,
    params: number[],
): DeckConfig_Config {
    const updated = new DeckConfig_Config(config);
    switch (updated.fsrsVersion) {
        case DeckConfig_Config_FsrsVersion.SIX:
            updated.fsrsParams6 = [...params];
            break;
        case DeckConfig_Config_FsrsVersion.FIVE:
            updated.fsrsParams5 = [...params];
            break;
        case DeckConfig_Config_FsrsVersion.FOUR:
            updated.fsrsParams4 = [...params];
            break;
        default:
            updated.fsrsParams7 = [...params];
            break;
    }
    return updated;
}

export function fsrsParams(
    config: DeckConfig_Config,
    defaults?: DeckConfig_Config,
): number[] {
    const selected = selectedFsrsParams(config);
    if (config.fsrsVersion === DeckConfig_Config_FsrsVersion.SEVEN) {
        if (selected.length === 34 && fsrsParamsUsable(selected)) {
            return selected;
        }
        const defaultParams = defaults?.fsrsParams7;
        return defaultParams?.length === 34 && fsrsParamsUsable(defaultParams)
            ? defaultParams
            : [];
    } else if (fsrsParamsUsable(selected)) {
        return selected;
    } else if (fsrsParamsUsable(config.fsrsParams7)) {
        return config.fsrsParams7;
    } else if (fsrsParamsUsable(config.fsrsParams6)) {
        return config.fsrsParams6;
    } else if (fsrsParamsUsable(config.fsrsParams5)) {
        return config.fsrsParams5;
    } else if (fsrsParamsUsable(config.fsrsParams4)) {
        return config.fsrsParams4;
    } else {
        return [];
    }
}
