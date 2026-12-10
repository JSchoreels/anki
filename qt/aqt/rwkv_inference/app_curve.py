# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""The Big app curve in PyTorch, for the developer runners.

The Big two-head model (128 ahead logits next to the 128-curve mixture) has
scheduled on its trained ahead residual since 2026-12-09, kept from rising
after 1 day (anki-rwkv issue #5, reported by mcgrizzz). The definition is
anki-rwkv `release/package/big/reference/app_curve.py`; the app's Rust
`predict_curve` (rslib/src/rwkv/engine.rs) implements it, and this file
repeats the same steps for the PyTorch runners (`RwkvInferenceProcess` and the
srs-benchmark bridge). All three are tested against the synthetic vectors in
rslib/src/rwkv/testdata/big-app-curve-vectors.json.gz.

With t the elapsed seconds (at least 1 s), L(t) the mixture's logit and r(t)
the ahead residual (the training code's `interp`, the time clamped at the top
knot, about 41.8 years):

- at or below 1 day the curve is sigmoid(L(t) + r(t)), the curve the scorer
  reports;
- above 1 day, on the grid g_0 = 1 day, g_1.. = the knots above 1 day (68
  points), cell i = (g_i, g_(i+1)] (the last cell is everything above the top
  knot), left[i] = the residual at the left end of cell i,
  floor[0] = L(1 day) + r(1 day),
  floor[i + 1] = min(floor[i], L(g_(i+1)) + min(left[i], r(g_(i+1)))),
  and the curve is sigmoid(min(floor[i], L(t) + min(left[i], r(t)))) for t in
  cell i: it never rises after 1 day.
"""

from __future__ import annotations

import math
from collections.abc import Callable

import torch  # type: ignore[import-not-found]

DAY_SECONDS = 86_400.0
_EPS = 1e-5
_NUM_POINTS = 128
_POINT_SPREAD = 18.5
_MAX_E = 21.0
_POINT_MIN = 0.5


def ahead_knots(device: torch.device | None = None) -> torch.Tensor:
    """The 128 residual knots in seconds, as the training code's `interp`."""
    raw = torch.exp(
        torch.linspace(
            0, _POINT_SPREAD, _NUM_POINTS, dtype=torch.float32, device=device
        )
    )
    return _POINT_MIN + (raw - 1) * (math.e ** (_MAX_E - _POINT_SPREAD))


def app_curve_grid(
    device: torch.device | None = None,
) -> tuple[torch.Tensor, int]:
    """(the rule's grid: 1 day, then the knots above 1 day; the index of the
    first knot above 1 day)."""
    knots = ahead_knots(device)
    first_knot = int(
        torch.searchsorted(
            knots, torch.tensor(DAY_SECONDS, device=device), right=True
        ).item()
    )
    day = torch.tensor([DAY_SECONDS], dtype=torch.float32, device=device)
    return torch.cat([day, knots[first_knot:]]), first_knot


def ahead_residual_logit(
    ahead_logits: torch.Tensor, seconds: torch.Tensor
) -> torch.Tensor:
    """r(t) for one curve: `ahead_logits` [128], `seconds` [G] (>= 1) -> [G]."""
    knots = ahead_knots(ahead_logits.device)
    t = torch.minimum(seconds.to(torch.float32), knots[-1])
    right = torch.clamp(torch.searchsorted(knots, t.contiguous()), 1, _NUM_POINTS - 1)
    left = right - 1
    yl, yr = ahead_logits[left], ahead_logits[right]
    # The training code's operation order.
    return _EPS + (1 - 2 * _EPS) * (
        yl + (yr - yl) * (t - knots[left]) / (knots[right] - knots[left])
    )


def big_app_curve_probability(
    forgetting_curve: Callable[[torch.Tensor, torch.Tensor], torch.Tensor],
    weights: torch.Tensor,
    ahead_logits: torch.Tensor,
    elapsed_seconds: int | float,
) -> torch.Tensor:
    """The Big app curve at `elapsed_seconds`, shape [1].

    `forgetting_curve(weights, seconds)` is the model's mixture (the training
    code's `forgetting_curve`; `seconds` [G, 1] -> [G]); `weights` and
    `ahead_logits` are one curve's heads ([1, 128] or [128]).
    """
    ahead = ahead_logits.reshape(-1).to(torch.float32)
    device = ahead.device
    # The mixture at the query time sees the time as given (int64 for whole
    # seconds), as before the rule.
    query = torch.tensor(elapsed_seconds, device=device).view(1, 1)
    base_logit = _logit(forgetting_curve(weights, query).reshape(-1))
    seconds = max(float(elapsed_seconds), 1.0)
    t = torch.tensor([seconds], dtype=torch.float32, device=device)
    residual = ahead_residual_logit(ahead, t)
    if seconds <= DAY_SECONDS:
        return torch.sigmoid(base_logit + residual)

    grid, first_knot = app_curve_grid(device)
    base_grid = _logit(forgetting_curve(weights, grid.view(-1, 1)).reshape(-1))
    residual_grid = ahead_residual_logit(ahead, grid)
    left = torch.cat([residual_grid[:1], _EPS + (1 - 2 * _EPS) * ahead[first_knot:]])
    candidates = base_grid[1:] + torch.minimum(left[:-1], residual_grid[1:])
    floor = torch.cummin(
        torch.cat([base_grid[:1] + residual_grid[:1], candidates]), dim=0
    ).values
    cell = torch.searchsorted(grid, t) - 1
    logit = torch.minimum(floor[cell], base_logit + torch.minimum(left[cell], residual))
    return torch.sigmoid(logit)


def _logit(probability: torch.Tensor) -> torch.Tensor:
    probability = probability.to(torch.float32)
    return torch.log(probability / (1 - probability))
