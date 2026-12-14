# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Generation-checked ownership of the resident reviewer state."""

from __future__ import annotations

import threading

from aqt.rwkv_types import RwkvResidentStateIdentity

_Key = tuple[int, int]  # backend ID, collection ID
_Candidate = tuple[int, RwkvResidentStateIdentity]


class ResidentStateLifecycle:
    """Serialize state transitions across review, replay and temporary operations.

    Take the execution lock before the state lock when both are needed. Callers
    can hold the state lock across a backend check and a transition. Never wait
    for execution, call the model, access the collection or notify Qt here.
    A warm key with no identity is usable for predictions after a live change,
    but cannot be reused as a validated history fingerprint.
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.execution_lock = threading.RLock()
        self._states: dict[_Key, RwkvResidentStateIdentity | None] = {}
        self._generations: dict[_Key, int] = {}
        self._pending: dict[_Key, int] = {}
        self._deferred: dict[_Key, int] = {}
        self._candidates: dict[_Key, _Candidate] = {}
        self._restarts: dict[_Key, dict[int, int]] = {}
        self._history: dict[_Key, _Candidate] = {}
        self._temporary: set[_Key] = set()

    def _keys(self) -> set[_Key]:
        return set[_Key]().union(
            self._states,
            self._generations,
            self._pending,
            self._deferred,
            self._candidates,
            self._history,
            self._restarts,
            self._temporary,
        )

    def reset(self) -> int:
        """Retire outstanding claims on backend replacement or profile close."""
        with self.lock:
            keys = self._keys()
            for key in keys:
                self._generations[key] = self._generations.get(key, 0) + 1
            self._states.clear()
            self._candidates.clear()
            self._pending.clear()
            self._deferred.clear()
            self._restarts.clear()
            self._history.clear()
            # Only the borrower can release a temporary hold, even after reset.
            return len(keys)

    def generation(self, key: _Key) -> int:
        with self.lock:
            return self._generations.get(key, 0)

    def observe_generation(self, key: _Key) -> int:
        """Register even a cold key so reset invalidates an in-flight lookup."""
        with self.lock:
            return self._generations.setdefault(key, 0)

    def is_ready(self, key: _Key) -> bool:
        with self.lock:
            return key in self._states and key not in self._pending

    def ready_identity(self, key: _Key) -> RwkvResidentStateIdentity | None:
        with self.lock:
            return None if key in self._pending else self._states.get(key)

    def is_pending(self, key: _Key) -> bool:
        with self.lock:
            return key in self._pending

    def backend_busy(self, backend: object) -> bool:
        with self.lock:
            return any(key[0] == id(backend) for key in self._pending)

    def begin(self, key: _Key, generation: int) -> None:
        """The caller has chosen the current generation under the state lock."""
        with self.lock:
            if key in self._pending or self.generation(key) != generation:
                raise RuntimeError("stale or duplicate RWKV warm-up claim")
            self._pending[key] = generation

    def owns_claim(self, key: _Key, generation: int) -> bool:
        with self.lock:
            return (
                self._pending.get(key) == generation
                and self.generation(key) == generation
            )

    def finish(self, key: _Key, generation: int) -> bool:
        with self.lock:
            # Even an invalidated worker must remove its own pending marker.
            if self._pending.get(key) != generation:
                return False
            del self._pending[key]
            return True

    def defer(self, key: _Key, *, claim: int | None = None) -> None:
        with self.lock:
            if claim is None or self.owns_claim(key, claim):
                self._deferred[key] = self.generation(key)

    def is_deferred(self, key: _Key) -> bool:
        with self.lock:
            return self._deferred.get(key) == self.generation(key)

    def publish(
        self,
        key: _Key,
        generation: int,
        identity: RwkvResidentStateIdentity,
        restarts: dict[int, int],
    ) -> bool:
        with self.lock:
            if self.generation(key) != generation:
                return False
            self._states[key] = identity
            self._restarts[key] = restarts
            self._candidates.pop(key, None)
            self._deferred.pop(key, None)
            self._history[key] = (generation, identity)
            return True

    def prepared_restart(self, key: _Key, card_id: int) -> int | None:
        with self.lock:
            return self._restarts.get(key, {}).get(card_id)

    def _advance(self, key: _Key, *, preserve_deferred: bool) -> int:
        deferred = preserve_deferred and self.is_deferred(key)
        generation = self.generation(key) + 1
        self._generations[key] = generation
        self._history.pop(key, None)
        if deferred:
            self._deferred[key] = generation
        else:
            self._deferred.pop(key, None)
        return generation

    def invalidate(
        self,
        key: _Key,
        *,
        preserve_deferred: bool = False,
        keep_candidate: bool = False,
    ) -> tuple[bool, int]:
        """Retire predictions. A known identity may be revalidated against history."""
        with self.lock:
            was_warm = key in self._states
            identity = self._states.pop(key, None)
            candidate = self._candidates.pop(key, None)
            self._restarts.pop(key, None)
            generation = self._advance(key, preserve_deferred=preserve_deferred)
            if keep_candidate:
                if not was_warm and candidate is not None:
                    identity = candidate[1]
                if identity is not None:
                    self._candidates[key] = (generation, identity)
            return was_warm, generation

    def clear_identity(self, key: _Key, *, preserve_deferred: bool = True) -> int:
        """Keep live state usable after a change that invalidates its history hash."""
        with self.lock:
            if key in self._states:
                self._states[key] = None
            self._candidates.pop(key, None)
            return self._advance(key, preserve_deferred=preserve_deferred)

    def invalidate_backend(self, backend: object, *, retain_state: bool) -> int:
        with self.lock:
            keys = [key for key in self._keys() if key[0] == id(backend)]
            for key in keys:
                if retain_state:
                    self.clear_identity(key, preserve_deferred=False)
                else:
                    self.invalidate(key)
            return len(keys)

    def candidate(self, key: _Key) -> _Candidate | None:
        with self.lock:
            return self._candidates.get(key)

    def drop_candidate(
        self, key: _Key, *, through_generation: int | None = None
    ) -> None:
        with self.lock:
            current = self._candidates.get(key)
            if current is not None and (
                through_generation is None or current[0] <= through_generation
            ):
                del self._candidates[key]

    def drop_backend_candidates(self, backend: object) -> None:
        with self.lock:
            for key in list(self._candidates):
                if key[0] == id(backend):
                    del self._candidates[key]

    def history_snapshot(
        self, key: _Key
    ) -> tuple[int, RwkvResidentStateIdentity | None]:
        with self.lock:
            generation = self.observe_generation(key)
            cached = self._history.get(key)
            if cached is not None and cached[0] == generation:
                return generation, cached[1]
            self._history.pop(key, None)
            return generation, None

    def remember_history(
        self, key: _Key, generation: int, identity: RwkvResidentStateIdentity
    ) -> None:
        with self.lock:
            if self.generation(key) == generation:
                self._history[key] = (generation, identity)

    def withdraw(self, key: _Key) -> tuple[bool, RwkvResidentStateIdentity | None]:
        """Hide the state during a retrievability rebuild or temporary replay."""
        with self.lock:
            present = key in self._states
            self._history.pop(key, None)
            return present, self._states.pop(key, None)

    def borrow(self, key: _Key) -> tuple[bool, RwkvResidentStateIdentity | None]:
        with self.lock:
            self._temporary.add(key)
            return self.withdraw(key)

    def restore_borrowed(
        self, key: _Key, generation: int, identity: RwkvResidentStateIdentity | None
    ) -> None:
        with self.lock:
            if self.owns_claim(key, generation):
                self._states[key] = identity
                if identity is not None:
                    self._history[key] = (generation, identity)
                else:
                    self._history.pop(key, None)

    def is_borrowed(self, key: _Key) -> bool:
        with self.lock:
            return key in self._temporary

    def release(self, key: _Key) -> None:
        with self.lock:
            self._temporary.discard(key)
