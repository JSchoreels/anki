# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Randomized review policies (no Anki imports).

The draw depends only on (per-device salt, card id, id of the card's previous graded answer), never on a memory
model's prediction, and is applied after the user has chosen a grade, so the answer buttons never depend on it.

One multiplier m per eligible answer belongs to the card's next review. It sets the chosen grade's stored interval
b to t = log_round(m * b). On RWKV-Instant it also moves the target retention the card is scored with (in memory,
until the card's next answer on any device) to `instant_target(target, m)`: the target the reference forgetting
curve reaches at m times the time it takes to reach the usual one.

Populations, each behind its own opt-in and rate, decided by the card's state before the answer and by b, so they
never overlap:
- E2: review passes with b >= 4 days. m is log-uniform on [1/a, a], a = min(2, 1 + 180 / b, max_ivl / b, b / min_ivl):
  the range shrinks symmetrically to stay inside the interval bounds.
- E2S: review passes with b = 1-3 days. E2L: graduation of a new or learning card. E2R: graduation after a lapse.
  A symmetric range would vanish at short intervals, so these keep the upper limit and cut only the lower one at the
  minimum interval ("floor cut"). Graduations take part from b = 2. On RWKV-Instant, which shows a card when its
  predicted recall reaches the target whatever the stored interval, they also take part from b = 1 with a symmetric
  range; the stored interval is then clamped at its minimum (recorded as `fallback_note`).

The draws are checked against reference vectors from an independent implementation
(qt/tests/support/research/policy-*.tsv).
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass

A_MIN = 1.1
DEFAULT_RATE = 0.02
MAX_RATE = 0.10
# Reference curve shape for the target mapping: the steepest FSRS-6 decay (lower bound of w20). Fixed, so the
# mapping is model-independent; on any power curve with decay >= 0.1 the time ratio stays within [1/m, m].
REFERENCE_DECAY = 0.1
# RR01's own safety range for research targets (not a scheduler limit). A target resolved outside it is never moved.
TARGET_BOUNDS = (0.5, 0.99)
_BANDS = ((None, 2.0),)


@dataclass(frozen=True)
class Policy:
    name: str
    version: int
    bands: tuple[tuple[int | None, float], ...] = _BANDS
    extension_cap_days: float = 180.0
    min_base_days: int = 4
    max_base_days: int | None = None
    # cut the range only at the minimum interval instead of shrinking it symmetrically
    floor_cut: bool = False
    # the shortest base interval taking part when the draw is applied through RWKV-Instant's target filter, which
    # also makes the range symmetric
    instant_min_base_days: int | None = None


E2_V4 = Policy("E2", 4)
E2S_V3 = Policy("E2S", 3, min_base_days=1, max_base_days=3, floor_cut=True)
E2L_V4 = Policy("E2L", 4, min_base_days=2, floor_cut=True, instant_min_base_days=1)
E2R_V4 = Policy("E2R", 4, min_base_days=2, floor_cut=True, instant_min_base_days=1)

POPULATIONS = ("review", "learn", "relearn")
# The policies each opt-in uses; the first whose interval range contains b applies.
ACTIVE: dict[str, tuple[Policy, ...]] = {
    "review": (E2_V4, E2S_V3),
    "learn": (E2L_V4,),
    "relearn": (E2R_V4,),
}


def instant_support(policy: Policy, instant: bool) -> bool:
    """Whether a draw uses the RWKV-Instant graduation rule: `instant` (the answering device applies the draw
    through RWKV-Instant's target filter) and a policy that has one."""
    return instant and policy.instant_min_base_days is not None


def min_base_days(policy: Policy, instant: bool = False) -> int:
    if instant_support(policy, instant):
        return policy.instant_min_base_days  # type: ignore[return-value]
    return policy.min_base_days


def policy_for(population: str, base: int, instant: bool = False) -> Policy | None:
    """The current policy whose interval range contains `base` (before the minimum and maximum interval apply)."""
    for p in ACTIVE.get(population, ()):
        if base >= min_base_days(p, instant) and (
            p.max_base_days is None or base <= p.max_base_days
        ):
            return p
    return None


def draw_bits(salt: str, cid: int, prev_rid: int, stream: str) -> int:
    h = hashlib.sha256(
        f"rr01|{salt}|{int(cid)}|{int(prev_rid)}|{stream}".encode()
    ).digest()
    return int.from_bytes(h[:8], "big")


def draw(salt: str, cid: int, prev_rid: int, stream: str) -> float:
    return draw_bits(salt, cid, prev_rid, stream) / 2.0**64


def band_factor(policy: Policy, base: int) -> float:
    for max_base, a in policy.bands:
        if max_base is None or base <= max_base:
            return float(a)
    return 1.0


def _upper(policy: Policy, base: int, max_ivl: int) -> float:
    return min(
        band_factor(policy, base), 1 + policy.extension_cap_days / base, max_ivl / base
    )


def m_range(
    policy: Policy,
    base: int,
    max_ivl: int = 36500,
    min_ivl: int = 1,
    instant: bool = False,
) -> tuple[float, float]:
    """The multiplier's support [lo, hi]: [1/a, a] for E2; with a floor cut, the upper limit without the
    minimum-interval term and the lower one cut at min_ivl / base, except under the RWKV-Instant graduation rule,
    where it is symmetric (the stored interval is clamped instead)."""
    hi = _upper(policy, base, max_ivl)
    if instant_support(policy, instant):
        return 1 / hi, hi
    if not policy.floor_cut:
        a = min(hi, base / max(1, min_ivl))
        return 1 / a, a
    return max(1 / hi, max(1, min_ivl) / base), hi


def is_opportunity(
    policy: Policy,
    base: int,
    max_ivl: int = 36500,
    min_ivl: int = 1,
    instant: bool = False,
) -> bool:
    if base < max(min_base_days(policy, instant), min_ivl) or base > max_ivl:
        return False
    if policy.max_base_days is not None and base > policy.max_base_days:
        return False
    lo, hi = m_range(policy, base, max_ivl, min_ivl, instant)
    if instant_support(policy, instant):
        return hi >= A_MIN
    if policy.floor_cut:
        return hi >= A_MIN and hi / lo >= A_MIN
    return hi >= A_MIN and base >= hi


def _multiplier(policy: Policy, u: float, lo: float, hi: float) -> float:
    if not policy.floor_cut:  # E2's formula, kept so its draws stay bit-identical
        return math.exp((2 * u - 1) * math.log(hi))
    return math.exp(math.log(lo) + u * (math.log(hi) - math.log(lo)))


def log_round(x: float, u: float) -> int:
    """Log-stochastic rounding: floor(x) or floor(x) + 1, so that E[ln t] = ln x."""
    lo = math.floor(x)
    if x <= lo or lo < 1:
        return max(1, lo)
    p_hi = math.log(x / lo) / math.log((lo + 1) / lo)
    return lo + 1 if u < p_hi else lo


@dataclass
class Draw:
    u_select: float
    u_m: float
    u_round: float
    p_select: float
    base_ivl: int
    opportunity: bool
    arm: int = 0
    a_eff: float = 1.0  # upper end of the multiplier's support
    m_lo: float = 1.0  # lower end
    m: float = 1.0
    counterfactual_ivl: int = 0
    assigned_ivl: int = 0
    instant: bool = False  # drawn under the RWKV-Instant graduation rule
    # the stored interval clamped at its minimum: "unchanged" (it stayed at the base interval) or "clamped"
    fallback_note: str | None = None


def assign(
    policy: Policy,
    q: float,
    salt: str,
    cid: int,
    prev_rid: int,
    base: int,
    max_ivl: int,
    min_ivl: int = 1,
    instant: bool = False,
) -> Draw:
    d = Draw(
        draw(salt, cid, prev_rid, "select"),
        draw(salt, cid, prev_rid, "m"),
        draw(salt, cid, prev_rid, "round"),
        q,
        int(base),
        is_opportunity(policy, base, max_ivl, min_ivl, instant),
        instant=instant_support(policy, instant),
    )
    d.counterfactual_ivl = d.assigned_ivl = int(base)
    if not d.opportunity:
        return d
    lo, hi = m_range(policy, base, max_ivl, min_ivl, instant)
    m = _multiplier(policy, d.u_m, lo, hi)
    t = max(1, min_ivl, min(log_round(m * base, d.u_round), max_ivl))
    d.arm, d.a_eff, d.m_lo, d.m, d.counterfactual_ivl = (
        int(d.u_select < q),
        hi,
        lo,
        m,
        t,
    )
    if m * base < max(1, min_ivl):
        d.fallback_note = "unchanged" if t == base else "clamped"
    d.assigned_ivl = t if d.arm == 1 else int(base)
    return d


def _x(r: float) -> float:
    return r ** (-1.0 / REFERENCE_DECAY) - 1.0


def _reference(target: float, m: float) -> float:
    """The target the reference curve R(t) = (1 + f t / S) ** -decay reaches at m times the time it takes to reach
    `target` (independent of S, so of the card's memory state)."""
    return (1.0 + m * _x(target)) ** (-REFERENCE_DECAY)


def instant_target(target: float, m: float) -> float:
    """The reference-curve target for m, not rounded (it is never saved as the card's target), clamped into
    TARGET_BOUNDS on the side m would cross, so a target on a bound still moves the other way. A target outside
    TARGET_BOUNDS is left as it is."""
    lo, hi = TARGET_BOUNDS
    if not lo <= target <= hi:
        return target
    return min(max(_reference(target, m), lo), hi)


def instant_target_note(target: float, m: float) -> str | None:
    """Why instant_target(target, m) is not simply the reference-curve target: "outside" (left as it is),
    "clamped" (limited at a bound), "unchanged" (clamped back to where it was), or None."""
    lo, hi = TARGET_BOUNDS
    if not lo <= target <= hi:
        return "outside"
    r = _reference(target, m)
    if lo <= r <= hi:
        return None
    return "unchanged" if min(max(r, lo), hi) == target else "clamped"
