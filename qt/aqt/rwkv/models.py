# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Select, configure and identify inference models and replay settings."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

from aqt.rwkv import backend_access, constants, presets, runtime_state, settings
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import RwkvFirstReviewElapsedSource
from aqt.rwkv_model import RwkvRuntimeModels
from aqt.rwkv_types import RwkvReviewerBackend


def configure_reviewer_backend_from_environment() -> bool:
    import aqt

    with runtime_state._reviewer_backend_state_lock:
        pending = getattr(aqt.mw, "_rwkv_model_change_pending", None) is not None
        if pending or runtime_state._reviewer_backend is not None:
            return not pending and runtime_state._reviewer_backend is not None
        assignment_generation = runtime_state._reviewer_backend_assignment_generation

    def install_backend(backend: RwkvReviewerBackend) -> bool:
        with runtime_state._reviewer_backend_state_lock:
            if getattr(aqt.mw, "_rwkv_model_change_pending", None) is not None:
                return False
            if (
                assignment_generation
                != runtime_state._reviewer_backend_assignment_generation
            ):
                return runtime_state._reviewer_backend is not None
            backend_access.set_reviewer_backend(backend)
            return True

    start = time.monotonic()
    benchmark_path = os.environ.get("ANKI_RWKV_BENCHMARK_PATH")
    model_path = os.environ.get("ANKI_RWKV_MODEL_PATH")
    device = os.environ.get("ANKI_RWKV_DEVICE", "cpu")
    dtype = os.environ.get("ANKI_RWKV_DTYPE", "float")
    logger.debug(
        "RWKV scheduler backend configure started: benchmark_path=%s model_path=%s "
        "device=%s dtype=%s",
        bool(benchmark_path),
        str(model_path or embedded_rwkv_model_path()),
        device,
        dtype,
    )

    if benchmark_path and not model_path:
        logger.warning(
            "RWKV scheduler requires ANKI_RWKV_MODEL_PATH when ANKI_RWKV_BENCHMARK_PATH is set"
        )
        return False

    try:
        if benchmark_path:
            from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

            benchmark_backend = SrsBenchmarkRwkvReviewerBackend(
                benchmark_path=benchmark_path,
                model_path=model_path,
                device=device,
                dtype=dtype,
            )
            if not install_backend(benchmark_backend):
                return False
            logger.debug(
                "RWKV scheduler backend configured: backend=%s elapsed_ms=%.1f",
                type(runtime_state._reviewer_backend).__name__,
                (time.monotonic() - start) * 1000,
            )
            return True

        resolved_model_path = _current_embedded_rwkv_model_path()
        if resolved_model_path is None:
            return False

        from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

        runtime_models = _rwkv_runtime_models()
        instant_model_path = (
            _embedded_rwkv_model_file(runtime_models.instant_model)
            if runtime_models.instant_model is not None
            else None
        )
        if runtime_models.instant_model is not None and instant_model_path is None:
            logger.warning(
                "RWKV instant model %s is missing; RWKV-Instant uses %s",
                runtime_models.instant_model,
                runtime_models.model,
            )
        state_precision = settings._rwkv_state_precision()
        if instant_model_path is None or runtime_models.instant_model is None:
            # A single-model profile creates its backend exactly as before.
            backend = EmbeddedRwkvReviewerBackend(
                model_path=resolved_model_path,
                device=device,
                dtype=dtype,
                state_precision=state_precision,
                model=runtime_models.model,
            )
        else:
            backend = EmbeddedRwkvReviewerBackend(
                model_path=resolved_model_path,
                device=device,
                dtype=dtype,
                state_precision=state_precision,
                model=runtime_models.model,
                instant_model_path=instant_model_path,
                instant_model=runtime_models.instant_model,
            )
        if not install_backend(backend):
            return False
        logger.debug(
            "RWKV scheduler backend configured: backend=%s elapsed_ms=%.1f",
            type(runtime_state._reviewer_backend).__name__,
            (time.monotonic() - start) * 1000,
        )
        return True
    except ModuleNotFoundError as exc:
        if exc.name == "torch":
            logger.debug("RWKV scheduler backend unavailable: PyTorch is not installed")
            return False

        logger.exception("failed to configure RWKV scheduler backend")
        return False
    except Exception:
        logger.exception("failed to configure RWKV scheduler backend")
        return False


def embedded_rwkv_model_path() -> Path | None:
    return _embedded_rwkv_model_file(_rwkv_model())


def _embedded_rwkv_model_file(model: str) -> Path | None:
    from aqt.rwkv_model import RWKV_MODEL_FILES

    path = Path(__file__).parents[1] / "rwkv_inference" / RWKV_MODEL_FILES[model]
    return path if path.exists() else None


def _current_embedded_rwkv_model_path() -> Path | None:
    if os.environ.get("ANKI_RWKV_BENCHMARK_PATH"):
        return None

    model_path = os.environ.get("ANKI_RWKV_MODEL_PATH")
    return Path(model_path) if model_path else embedded_rwkv_model_path()


def _rwkv_model() -> str:
    # Keep cache identity and background jobs on the current resident backend.
    return _rwkv_runtime_models().model


def _rwkv_instant_model() -> str | None:
    """RWKV-Instant's model running beside the main model, if any."""
    return _rwkv_runtime_models().instant_model


def _rwkv_runtime_models() -> RwkvRuntimeModels:
    model = getattr(runtime_state._reviewer_backend, "model_name", None)
    if isinstance(model, str):
        instant_model = getattr(
            runtime_state._reviewer_backend, "instant_model_name", None
        )
        return RwkvRuntimeModels(
            model, instant_model if isinstance(instant_model, str) else None
        )
    from aqt import mw

    return _rwkv_runtime_models_for_profile(mw)


def _rwkv_runtime_models_for_profile(
    mw: object, *, profile: Mapping[str, object] | None = None
) -> RwkvRuntimeModels:
    """The runtime models for the open profile and the schedulers its presets use.

    Read when the backend is created. Saving a different model configuration
    can replace the backend; a preset enabling RWKV-Curve can also do so.
    """
    from aqt.rwkv_model import (
        curve_model_for_choice,
        model_for_profile,
        runtime_models,
        single_model_for_profile,
    )

    if profile is None:
        profile = getattr(getattr(mw, "pm", None), "profile", None)
    model = model_for_profile(profile)
    if os.environ.get("ANKI_RWKV_MODEL_PATH"):
        # A custom checkpoint serves both schedulers, in place of the
        # choice's full model (a size's two-head model).
        return RwkvRuntimeModels(curve_model_for_choice(model))
    config_state = settings._rwkv_collection_config_state(SimpleNamespace(mw=mw))
    return runtime_models(
        model,
        instant_used=config_state.instant_enabled,
        curve_used=config_state.curve_enabled,
        single_model=single_model_for_profile(profile),
    )


def _rwkv_runtime_has_curve() -> bool:
    """Whether the runtime has a trained curve (not an instant-only model alone).

    Without one there are no RWKV curve recall, intervals, S90 or workload
    simulations. RWKV-Instant still predicts recall, button probabilities
    and answer time. Due dates come from the presets' FSRS fallback.
    """
    return _rwkv_runtime_models().curve_model is not None


def refresh_rwkv_runtime_models_after_preset_change(mw: object) -> bool:
    """Drop an instant-only runtime once a preset uses RWKV-Curve.

    A size's Instant-Only model alone has no curve, so
    an RWKV-Curve preset (as scheduler or as RWKV-Instant's fallback) saved
    while it runs would otherwise get FSRS intervals until the next profile
    open. The next backend use creates the runtime the profile now needs
    (the pair, or the size's two-head model alone with the opt-out), whose
    replay key differs, so state rebuilds once. Other preset scheduler changes
    wait for the next profile open. Returns whether the backend was dropped.
    """
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    with runtime_state._reviewer_backend_state_lock:
        backend = runtime_state._reviewer_backend
    if not isinstance(backend, EmbeddedRwkvReviewerBackend):
        return False
    instant_model = getattr(backend, "instant_model_name", None)
    resident = RwkvRuntimeModels(
        backend.model_name,
        instant_model if isinstance(instant_model, str) else None,
    )
    if resident.curve_model is not None:
        return False
    if not settings._rwkv_collection_config_state(SimpleNamespace(mw=mw)).curve_enabled:
        return False
    if _rwkv_runtime_models_for_profile(mw).curve_model is None:
        return False
    with runtime_state._reviewer_backend_state_lock:
        if runtime_state._reviewer_backend is not backend:
            return False
        backend_access.set_reviewer_backend(None)
    logger.info(
        "RWKV runtime reopened with a curve model: a preset now uses RWKV-Curve"
    )
    return True


def _rwkv_replay_semantics_key(
    reviewer: object,
    *,
    first_review_elapsed_source: RwkvFirstReviewElapsedSource,
) -> str:
    dynamic_preset_replay = settings._rwkv_dynamic_preset_replay_enabled_for_collection(
        reviewer
    )
    runtime_models = _rwkv_runtime_models()
    payload: dict[str, object] = {
        "version": constants._RWKV_PRESET_REPLAY_SEMANTICS_VERSION,
        "statePrecision": settings._rwkv_state_precision(),
        "model": runtime_models.model,
        "firstReviewElapsedSource": first_review_elapsed_source.value,
        "dynamicPresetReplay": dynamic_preset_replay,
        "presetOverlay": (
            presets._fsrs_preset_overlay_config(reviewer)
            if dynamic_preset_replay
            else None
        ),
    }
    if runtime_models.instant_model is not None:
        # Paired states hold both models' states: never reuse single ones.
        payload["instantModel"] = runtime_models.instant_model
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf8")
    return hashlib.sha256(encoded).hexdigest()
