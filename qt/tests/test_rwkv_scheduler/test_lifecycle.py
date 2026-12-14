# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import pytest

from aqt.rwkv import backend_access, runtime_state, warmup
from aqt.rwkv.lifecycle import ResidentStateLifecycle
from aqt.rwkv.reviewer_backend import RwkvStatefulReviewerBackend

from .reviewers import _rwkv_resident_identity
from .runtimes import _CacheRuntime


def test_late_worker_cannot_discard_rearmed_candidate() -> None:
    lifecycle = runtime_state.lifecycle
    key = (1, 2)
    identity = _rwkv_resident_identity()
    assert lifecycle.publish(key, 0, identity, {})
    _, old = lifecycle.invalidate(key, keep_candidate=True)
    lifecycle.begin(key, old)
    _, new = lifecycle.invalidate(key, keep_candidate=True)

    # The second invalidation happened before the first worker read its candidate.
    assert (
        warmup._revalidate_resident_reviewer_backend_state(object(), key, old) is None
    )
    assert lifecycle.candidate(key) == (new, identity)
    assert not lifecycle.publish(key, old, identity, {})
    assert lifecycle.finish(key, old)
    lifecycle.begin(key, new)
    assert not lifecycle.finish(key, old)
    assert lifecycle.owns_claim(key, new)


def test_duplicate_and_stale_claims_leave_the_owner_intact() -> None:
    lifecycle = ResidentStateLifecycle()
    key = (1, 2)
    lifecycle.begin(key, 0)
    with pytest.raises(RuntimeError, match="duplicate"):
        lifecycle.begin(key, 0)
    assert lifecycle.owns_claim(key, 0)
    lifecycle.reset()
    with pytest.raises(RuntimeError, match="stale"):
        lifecycle.begin(key, 0)
    assert not lifecycle.is_pending(key)


def test_profile_close_retires_borrowed_state_and_cold_lookups() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    backend_access.set_reviewer_backend(backend)
    lifecycle = runtime_state.lifecycle
    key = (id(backend), 2)
    cold = (id(backend), 3)
    identity = _rwkv_resident_identity()
    assert lifecycle.publish(key, 0, identity, {42: 123})
    assert lifecycle.borrow(key) == (True, identity)
    lifecycle.begin(key, 0)
    lifecycle.defer(key, claim=0)
    observed, _ = lifecycle.history_snapshot(cold)

    backend_access.end_rwkv_profile_session()

    assert runtime_state._reviewer_backend is backend
    assert lifecycle.is_borrowed(key)
    assert not lifecycle.is_deferred(key)
    assert lifecycle.prepared_restart(key, 42) is None
    lifecycle.restore_borrowed(key, 0, identity)
    lifecycle.release(key)
    assert not lifecycle.is_borrowed(key)
    assert not lifecycle.is_ready(key)
    lifecycle.remember_history(cold, observed, identity)
    assert lifecycle.history_snapshot(cold) == (observed + 1, None)
