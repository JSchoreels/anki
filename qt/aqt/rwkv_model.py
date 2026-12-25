# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

# Profile choices stay stable when the underlying models change. In particular,
# "legacy" still selects Big and "sm72e25" selects Small. RWKV_SIZE_MODELS
# maps each size to the weights for the current family.
RWKV_MODEL_BIG = "legacy"
RWKV_MODEL_SMALL = "sm72e25"
RWKV_MODEL_TINY = "tiny"
RWKV_MODEL_SIZES = (RWKV_MODEL_BIG, RWKV_MODEL_SMALL, RWKV_MODEL_TINY)
# The default small model (SM63) as an explicit profile value: it runs SM63
# alone (model key "sm72e25", see RWKV_CHOICE_MODEL_ALIASES), like the older
# small models below. No size picks SM63 since the family wiring (SM114); it
# stays bundled.
RWKV_MODEL_SM63 = "sm63"
# Every profile value the runtime accepts. Besides the three sizes: the older
# small models (SM40, SM36, SM55, SM56, SM72 cool-downs from epoch 15 and 20,
# and the default small model (SM63)) keep running alone until the next Deck
# Options save, which stores Small instead (ts/routes/deck-options/lib.ts),
# and the show-time retrain (SM92) stays a preserved advanced value: Deck
# Options shows it only to a profile that already holds it, and keeps it on
# save; it runs SM92 alone for both schedulers.
RWKV_MODELS = (
    RWKV_MODEL_BIG,
    "sm40",
    "sm36",
    "sm55",
    "sm56",
    "sm72",
    "sm72e20",
    RWKV_MODEL_SM63,
    RWKV_MODEL_SMALL,
    "sm92",
    RWKV_MODEL_TINY,
)
RWKV_MODEL_KEY = "rwkvModel"
# Profile values whose model key differs from the value.
RWKV_CHOICE_MODEL_ALIASES = {RWKV_MODEL_SM63: "sm72e25"}
# The instant-only small model (SM57): trained from the release (sm72e25) with
# the curve loss off, on normal inputs. Never a profile's model choice and no
# longer used; it stays bundled.
RWKV_INSTANT_ONLY_MODEL = "sm57"

# Build 125's session-input models remain loadable by key.
RWKV_BIG_TWO_HEAD_MODEL_SM187 = "sm187"
RWKV_BIG_INSTANT_MODEL_SM188 = "sm188"
RWKV_SMALL_TWO_HEAD_MODEL_SM195 = "sm195th"
RWKV_SMALL_INSTANT_MODEL_SM205 = "sm205sio"
RWKV_TINY_TWO_HEAD_MODEL_SM217 = "sm217tth"
RWKV_TINY_INSTANT_MODEL_SM217 = "sm217tio"

RWKV_BIG_INSTANT_MODEL_SM99 = "sm99"
RWKV_SMALL_TWO_HEAD_MODEL_SM118 = "sm118"
RWKV_SMALL_TWO_HEAD_MODEL_SM92 = "sm92"
# Instant-Only without session inputs, 20% weight on the grade loss (SM245).
RWKV_SMALL_INSTANT_MODEL_SM242 = "sm242io"
RWKV_TINY_INSTANT_MODEL_SM243 = "sm243io"
RWKV_SMALL_INSTANT_MODEL_SM113 = "sm113"
RWKV_SMALL_INSTANT_MODEL_SM98 = "sm98"
RWKV_TINY_TWO_HEAD_MODEL_SM130 = "sm130th"
RWKV_TINY_INSTANT_MODEL_SM130 = "sm130io"
RWKV_TINY_TWO_HEAD_MODEL_SM106 = "sm106"
RWKV_TINY_INSTANT_MODEL_SM115 = "sm115"
RWKV_TINY_INSTANT_MODEL_SM101 = "sm101"
# Earlier session-input candidates also remain loadable by key.
RWKV_SMALL_INSTANT_MODEL_SM197 = "sm197sio"
RWKV_TINY_INSTANT_MODEL_SM189 = "sm189tio"
RWKV_TINY_TWO_HEAD_MODEL_SM197 = "sm197tth"
RWKV_TINY_TWO_HEAD_MODEL_SM209 = "sm209tth"
RWKV_TINY_INSTANT_MODEL_SM204 = "sm204tio"

# No default model uses session inputs: they made RWKV-Instant due counts
# change while idle (build 125).
RWKV_BIG_TWO_HEAD_MODEL = "legacy"
RWKV_BIG_INSTANT_MODEL = RWKV_BIG_INSTANT_MODEL_SM99
RWKV_SMALL_TWO_HEAD_MODEL = RWKV_SMALL_TWO_HEAD_MODEL_SM118
RWKV_SMALL_INSTANT_MODEL = RWKV_SMALL_INSTANT_MODEL_SM242
RWKV_TINY_TWO_HEAD_MODEL = RWKV_TINY_TWO_HEAD_MODEL_SM130
RWKV_TINY_INSTANT_MODEL = RWKV_TINY_INSTANT_MODEL_SM130

# Models whose curve head is untrained: they serve RWKV-Instant only.
RWKV_INSTANT_ONLY_MODELS = (
    RWKV_INSTANT_ONLY_MODEL,
    RWKV_SMALL_INSTANT_MODEL_SM242,
    RWKV_TINY_INSTANT_MODEL_SM243,
    RWKV_SMALL_INSTANT_MODEL_SM205,
    RWKV_TINY_INSTANT_MODEL_SM217,
    RWKV_BIG_INSTANT_MODEL_SM188,
    RWKV_SMALL_INSTANT_MODEL_SM98,
    RWKV_TINY_INSTANT_MODEL_SM101,
    RWKV_TINY_INSTANT_MODEL_SM115,
    RWKV_BIG_INSTANT_MODEL_SM99,
    RWKV_SMALL_INSTANT_MODEL_SM113,
    RWKV_TINY_INSTANT_MODEL_SM130,
    RWKV_SMALL_INSTANT_MODEL_SM197,
    RWKV_TINY_INSTANT_MODEL_SM189,
    RWKV_TINY_INSTANT_MODEL_SM204,
)


class RwkvSizeModels(NamedTuple):
    """The two models of one size of the RWKV family release."""

    two_head: str
    instant: str


# The model keys are part of the replay key. Moving to this family
# invalidates older state once without changing the saved size or format.
RWKV_SIZE_MODELS = {
    RWKV_MODEL_BIG: RwkvSizeModels(RWKV_BIG_TWO_HEAD_MODEL, RWKV_BIG_INSTANT_MODEL),
    RWKV_MODEL_SMALL: RwkvSizeModels(
        RWKV_SMALL_TWO_HEAD_MODEL, RWKV_SMALL_INSTANT_MODEL
    ),
    RWKV_MODEL_TINY: RwkvSizeModels(RWKV_TINY_TWO_HEAD_MODEL, RWKV_TINY_INSTANT_MODEL),
}

# Build 124 exposed these candidate checkpoints to add-ons and scripts.
# Keep their original identities independent of the active family.
RWKV_NEXT_BIG_TWO_HEAD_MODEL = RWKV_BIG_TWO_HEAD_MODEL_SM187
RWKV_NEXT_BIG_INSTANT_MODEL = RWKV_BIG_INSTANT_MODEL_SM188
RWKV_NEXT_SMALL_TWO_HEAD_MODEL = RWKV_SMALL_TWO_HEAD_MODEL_SM195
RWKV_NEXT_SMALL_INSTANT_MODEL = RWKV_SMALL_INSTANT_MODEL_SM197
RWKV_NEXT_TINY_TWO_HEAD_MODEL = RWKV_TINY_TWO_HEAD_MODEL_SM197
RWKV_NEXT_TINY_INSTANT_MODEL = RWKV_TINY_INSTANT_MODEL_SM189
RWKV_NEXT_FAMILY_SIZE_MODELS = {
    RWKV_MODEL_BIG: RwkvSizeModels(
        RWKV_NEXT_BIG_TWO_HEAD_MODEL, RWKV_NEXT_BIG_INSTANT_MODEL
    ),
    RWKV_MODEL_SMALL: RwkvSizeModels(
        RWKV_NEXT_SMALL_TWO_HEAD_MODEL, RWKV_NEXT_SMALL_INSTANT_MODEL
    ),
    RWKV_MODEL_TINY: RwkvSizeModels(
        RWKV_NEXT_TINY_TWO_HEAD_MODEL, RWKV_NEXT_TINY_INSTANT_MODEL
    ),
}

# Profile opt-out (default off): with both schedulers, the size's two-head
# model alone for both instead of the pair, about half the memory with
# slightly worse RWKV-Instant predictions. Only matters when presets use both
# RWKV-Instant and RWKV-Curve.
RWKV_SINGLE_MODEL_KEY = "rwkvSingleModel"
# The former opt-in toggle (until 2026-11-10), whose values meant the
# opposite; ignored, and dropped from the profile on the next save.
RWKV_OLD_SPECIALIZED_INSTANT_MODEL_KEY = "rwkvSpecializedInstantModel"
RWKV_MODEL_FILES = {
    RWKV_BIG_TWO_HEAD_MODEL: Path("RWKV_trained_on_5000_10000.bin"),
    "sm40": Path("sm40v2/weights.f32.bin"),
    "sm36": Path("sm36/weights.f32.bin"),
    "sm55": Path("sm55/weights.f32.bin"),
    "sm56": Path("sm56/weights.f32.bin"),
    "sm72": Path("sm72/weights.f32.bin"),
    "sm72e20": Path("sm72e20/weights.f32.bin"),
    "sm72e25": Path("sm72e25/weights.f32.bin"),
    RWKV_SMALL_TWO_HEAD_MODEL_SM118: Path("sm118/weights.f32.bin"),
    RWKV_SMALL_TWO_HEAD_MODEL_SM92: Path("sm92/weights.f32.bin"),
    RWKV_INSTANT_ONLY_MODEL: Path("sm57/weights.f32.bin"),
    RWKV_SMALL_INSTANT_MODEL_SM242: Path("sm242io/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM243: Path("sm243io/weights.f32.bin"),
    RWKV_SMALL_INSTANT_MODEL_SM113: Path("sm113/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM130: Path("sm130io/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM115: Path("sm115/weights.f32.bin"),
    RWKV_SMALL_INSTANT_MODEL_SM98: Path("sm98/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM101: Path("sm101/weights.f32.bin"),
    RWKV_BIG_INSTANT_MODEL_SM99: Path("sm99/weights.f32.bin"),
    RWKV_TINY_TWO_HEAD_MODEL_SM130: Path("sm130th/weights.f32.bin"),
    RWKV_TINY_TWO_HEAD_MODEL_SM106: Path("sm106/weights.f32.bin"),
    RWKV_BIG_TWO_HEAD_MODEL_SM187: Path("sm187/weights.f32.bin"),
    RWKV_BIG_INSTANT_MODEL_SM188: Path("sm188/weights.f32.bin"),
    RWKV_SMALL_TWO_HEAD_MODEL_SM195: Path("sm195th/weights.f32.bin"),
    RWKV_SMALL_INSTANT_MODEL_SM205: Path("sm205sio/weights.f32.bin"),
    RWKV_TINY_TWO_HEAD_MODEL_SM217: Path("sm217tth/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM217: Path("sm217tio/weights.f32.bin"),
    RWKV_SMALL_INSTANT_MODEL_SM197: Path("sm197sio/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM189: Path("sm189tio/weights.f32.bin"),
    RWKV_TINY_TWO_HEAD_MODEL_SM197: Path("sm197tth/weights.f32.bin"),
    RWKV_TINY_TWO_HEAD_MODEL_SM209: Path("sm209tth/weights.f32.bin"),
    RWKV_TINY_INSTANT_MODEL_SM204: Path("sm204tio/weights.f32.bin"),
}


def model_for_profile(profile: Mapping[str, object] | None) -> str:
    """The profile's model choice (a value of RWKV_MODELS, not always a model
    key: the sizes and "sm63" are resolved by runtime_models())."""
    # Profiles without an explicit choice, or with a value this build does
    # not know, use Small.
    value = profile.get(RWKV_MODEL_KEY) if profile else None
    return (
        value if isinstance(value, str) and value in RWKV_MODELS else RWKV_MODEL_SMALL
    )


def curve_model_for_choice(model: str) -> str:
    """The one full model behind a profile choice: a size's two-head model,
    or the model the choice names. It keeps RWKV-Curve, and a custom
    checkpoint path replaces it."""
    size_models = RWKV_SIZE_MODELS.get(model)
    if size_models is not None:
        return size_models.two_head
    return RWKV_CHOICE_MODEL_ALIASES.get(model, model)


def single_model_for_profile(profile: Mapping[str, object] | None) -> bool:
    # Off by default: with both schedulers, RWKV-Instant runs on the size's
    # Instant-Only model beside its two-head model.
    value = profile.get(RWKV_SINGLE_MODEL_KEY) if profile else None
    return value is True


class RwkvRuntimeModels(NamedTuple):
    """The models the native runtime loads for one profile.

    `model` is the runtime's main model. `instant_model`, when set, runs
    beside it and provides instant recall and button probabilities, while
    `model` keeps the curve, intervals and S90. Tiny combines the two instant
    heads in the native runtime. A pair uses the Instant-Only model's answer-time
    head when available. An Instant-Only model on its own has no curve.
    Both keys are part of the replay key (`instantModel` only for a pair),
    so switching between sizes, single models and pairs rebuilds the
    state once and never reuses another layout's state.
    """

    model: str
    instant_model: str | None = None

    @property
    def curve_model(self) -> str | None:
        """The model whose state serves RWKV-Curve, or None without a curve."""
        return None if self.model in RWKV_INSTANT_ONLY_MODELS else self.model

    @property
    def instant_scheduler_model(self) -> str:
        """The model whose state serves RWKV-Instant."""
        return self.instant_model or self.model


def runtime_models(
    model: str,
    *,
    instant_used: bool,
    curve_used: bool,
    single_model: bool,
) -> RwkvRuntimeModels:
    """Pick the runtime models for a profile model and the schedulers in use.

    `curve_used` is true when any preset uses RWKV-Curve, as its scheduler or
    as RWKV-Instant's due-date fallback (both set `rwkv_review_enabled`).

    A size runs only its own models from RWKV_SIZE_MODELS.
      - RWKV-Instant and RWKV-Curve, by default: the Instant-Only model beside
        the two-head model (two model states). The Instant-Only model gives
        RWKV-Instant's recall and button probabilities (Tiny combines both
        heads). The two-head model keeps the curve, intervals and S90.
        The answer time comes from the Instant-Only model's head when it
        has one, else from the two-head model's.
      - RWKV-Instant and RWKV-Curve with the `single_model` opt-out: the
        two-head model alone for both (one model state).
      - RWKV-Instant without RWKV-Curve, with or without the opt-out: the
        Instant-Only model alone, an instant-only runtime. It gives
        RWKV-Instant's recall and button probabilities, and the answer time
        from its own head when it has one: no curve recall, intervals or S90,
        and no RWKV workload simulation. Due dates and memory states come
        from the presets' FSRS fallback.
      - RWKV-Curve only, or neither: the two-head model alone, the same
        runtime (and state) as the opt-out.
    Every other choice (SM92, SM63, the older small models) runs its one model
    alone for both schedulers.
    """
    size_models = RWKV_SIZE_MODELS.get(model)
    if size_models is None:
        return RwkvRuntimeModels(curve_model_for_choice(model))
    if not instant_used:
        return RwkvRuntimeModels(size_models.two_head)
    if not curve_used:
        return RwkvRuntimeModels(size_models.instant)
    if single_model:
        return RwkvRuntimeModels(size_models.two_head)
    return RwkvRuntimeModels(size_models.two_head, size_models.instant)
