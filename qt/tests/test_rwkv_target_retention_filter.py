# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""gui_hooks.rwkv_review_will_use_target_retentions: RWKV review scoring applies a registered filter after normal
target resolution (card/preset target, then a desired-retention provider), and is unchanged without one."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

pytest.importorskip("aqt.qt")

from aqt import gui_hooks  # noqa: E402
from aqt import rwkv_scheduler as rs  # noqa: E402

hook = gui_hooks.rwkv_review_will_use_target_retentions


@pytest.fixture
def provider(monkeypatch):
    """A provider owning card 1 (rule target 0.95)."""
    rules = {1: 0.95}

    def info_for_card_ids(
        *, collection, card_ids, current_desired_retentions, info_for_card_ids
    ):
        return {
            cid: SimpleNamespace(desired_retention=rules.get(cid)) for cid in card_ids
        }

    monkeypatch.setattr(
        rs, "_dynamic_desired_retention_info_for_card_ids_resolver", object
    )
    monkeypatch.setattr(
        rs, "_dynamic_desired_retention_info_for_card_ids", info_for_card_ids
    )
    monkeypatch.setattr(
        rs, "_dynamic_desired_retention_api_function", lambda name: None
    )
    monkeypatch.setattr(rs, "_collection", lambda reviewer: None)
    return rules


def resolve(current):
    return rs._dynamic_desired_retention_targets_for_current_retentions(
        SimpleNamespace(), iter(current.items())
    )


def registered(fn):
    class Ctx:
        def __enter__(self):
            hook.append(fn)

        def __exit__(self, *exc):
            hook.remove(fn)

    return Ctx()


CURRENT = {1: 0.9, 2: 0.9, 3: None}


def test_no_filter_keeps_provider_resolution(provider):
    assert hook.count() == 0
    assert resolve(CURRENT) == {1: 0.95}


def test_identity_filter_changes_nothing_and_sees_resolved_targets(provider):
    seen = []

    def identity(targets):
        seen.append(dict(targets))
        return targets

    with registered(identity):
        assert resolve(CURRENT) == {1: 0.95}
    assert seen == [
        {1: 0.95, 2: 0.9}
    ]  # after the provider; cards without a target are not offered


def test_filter_changes_apply_after_the_provider(provider):
    def halve_gap(targets):
        return {cid: 1 - (1 - t) / 2 for cid, t in targets.items()}

    with registered(halve_gap):
        out = resolve(CURRENT)
    assert out == pytest.approx({1: 0.975, 2: 0.95})


def test_invalid_or_unknown_filter_values_are_ignored(provider):
    def bad(targets):
        return {1: 1.0, 2: math.nan, 3: 0.8, 4: 0.8}

    with registered(bad):
        assert resolve(CURRENT) == {1: 0.95}


def test_failing_filter_falls_back_to_provider_resolution(provider):
    def boom(targets):
        raise RuntimeError("filter bug")

    with registered(boom):
        assert resolve(CURRENT) == {1: 0.95}


def test_filter_without_a_provider(monkeypatch):
    monkeypatch.setattr(
        rs, "_dynamic_desired_retention_info_for_card_ids_resolver", lambda: None
    )
    monkeypatch.setattr(
        rs, "_dynamic_desired_retention_info_for_cards_resolver", lambda: None
    )
    assert resolve(CURRENT) == {}
    with registered(lambda targets: {2: 0.85}):
        assert resolve(CURRENT) == {2: 0.85}


def test_target_retentions_did_change_invalidates_without_reset(monkeypatch):
    calls: list[object] = []

    def invalidate(mw: object) -> int:
        calls.append(mw)
        return 1

    monkeypatch.setattr(rs, "_invalidate_rwkv_review_input_caches", invalidate)
    mw = SimpleNamespace(reset=lambda: calls.append("reset"))
    rs.target_retentions_did_change(mw)
    assert calls == [mw]
