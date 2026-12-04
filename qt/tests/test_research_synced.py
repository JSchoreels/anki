# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Randomized reviews across devices, with real syncs against Anki's open-source sync server: pending assignments
travel with their cards and end at the next review on any client, cancellation, the settings, and the history files
in the media folder (merged, surviving the loss of a device, deleted everywhere)."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

from anki.collection import Collection  # isort: skip (import before anki.cards)
from anki.cards import CardId
from aqt.research import adapters, assignment, history, hooks, synced
from aqt.research import policy as pol
from aqt.research.store import CONSENT_VERSION, ResearchStore, Settings
from tests.test_research import answer, due_again, instant_preset, review_card


@pytest.fixture(autouse=True)
def _clean_hooks(monkeypatch):
    monkeypatch.setattr(hooks, "_mw", None)
    yield
    hooks.close_store()


@pytest.fixture
def sync_server(tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = dict(
        os.environ,
        SYNC_USER1="u:p",
        SYNC_BASE=str(tmp_path / "server"),
        SYNC_PORT=str(port),
        SYNC_HOST="127.0.0.1",
        RUST_LOG="error",
    )
    proc = subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.skip("sync server did not start")
    yield f"http://127.0.0.1:{port}/"
    proc.terminate()
    proc.wait()


class Device:
    """A profile on one device. With a store, it runs this feature's sync steps: the history files before each sync
    (sync_will_start), the collection's settings after it (sync_did_finish). Without one it is a stock client or a
    device not taking part."""

    def __init__(self, root, name: str, endpoint: str) -> None:
        from anki.sync_pb2 import SyncCollectionResponse

        self.kinds = SyncCollectionResponse
        self.root = root / name
        os.makedirs(self.root)
        self.col = Collection(str(self.root / "collection.anki2"))
        self.col.set_config("fsrs", True)
        self.auth = self.col.sync_login("u", "p", endpoint)
        self.store: ResearchStore | None = None

    def take_part(self, **kw) -> ResearchStore:
        self.store = ResearchStore(str(self.root / "randomized-reviews.sqlite"))
        settings = Settings(enabled=True, consent_version=CONSENT_VERSION, **kw)
        synced.change(self.col, self.store, settings)
        self.store.settings.q = (
            1.0  # beyond MAX_RATE, for the test only: every eligible answer
        )
        return self.store

    def sync(self, media: bool = True) -> None:
        if self.store is not None:
            # what sync_will_start does; each sync here stands for one on a later day
            history.update(self.col, self.store, force=True)
        out = self.col.sync_collection(self.auth, False)
        k = self.kinds
        if out.required in (k.FULL_SYNC, k.FULL_UPLOAD, k.FULL_DOWNLOAD):
            upload = out.required == k.FULL_UPLOAD or (
                out.required == k.FULL_SYNC and self.col.card_count() > 0
            )
            self.col.close_for_full_sync()
            self.col.full_upload_or_download(
                auth=self.auth, server_usn=out.server_media_usn, upload=upload
            )
            self.col.reopen(after_full_sync=True)
        if media:
            self.col.sync_media(self.auth)
            deadline = time.time() + 30
            time.sleep(0.05)
            while self.col.media_sync_status().active and time.time() < deadline:
                time.sleep(0.05)
        if self.store is not None:
            hooks.follow(self.col, self.store)
            q = self.store.settings.q
            self.store.settings.q = 1.0 if q else q

    def pending(self) -> dict[int, assignment.Assignment]:
        return assignment.pending_of(self.col, assignment.cards_with_field(self.col))

    def files(self) -> list[str]:
        return sorted(
            n for n in os.listdir(self.col.media.dir()) if n.startswith(history.PREFIX)
        )


def two_devices(tmp_path, endpoint: str, cards: int = 2):
    a = Device(tmp_path, "A", endpoint)
    cids = [review_card(a.col, ivl=30) for _ in range(cards)]
    a.sync()
    b = Device(tmp_path, "B", endpoint)
    b.sync()
    return a, b, cids


def test_a_pending_assignment_applies_and_ends_on_every_device(tmp_path, sync_server):
    """Made on A, the assignment reaches B with its card: B's RWKV-Instant scores the card with the changed target.
    B's next answer ends it on both. A's history reaches B through the media."""
    a, b, (cid, _) = two_devices(tmp_path, sync_server)
    instant_preset(a.col)
    st = a.take_part()
    _, _, made = answer(a.col, st, cid)
    assert made is not None
    a.sync()
    b.sync()
    assert b.pending() == {cid: assignment.Assignment.decode(made.encode())}
    hooks.refresh(b.col, scan=True)
    assert hooks.on_target_retentions({cid: 0.9})[cid] == pytest.approx(
        pol.instant_target(0.9, made.m), abs=1e-6
    )
    (rec,) = history.records(b.col, None)
    assert (rec.cid, rec.base_ivl, rec.assigned_ivl) == (
        cid,
        made.base_ivl,
        made.assigned_ivl,
    )
    due_again(b.col, cid)
    answer(b.col, None, cid)  # this feature, not taking part: also drops the key
    hooks.refresh(b.col, scan=False)
    assert b.pending() == {} and hooks.pending_ids() == []
    assert assignment.KEY not in b.col.get_card(CardId(cid)).custom_data
    b.sync()
    a.sync()
    assert a.pending() == {}
    (e,) = history.entries(a.col, st)
    assert e.outcome.status == "completed" and e.outcome.grade == 3


def test_a_stock_client_ends_the_assignment_and_keeps_the_field(tmp_path, sync_server):
    a, stock, (cid, _) = two_devices(tmp_path, sync_server)
    st = a.take_part()
    answer(a.col, st, cid)
    a.sync()
    stock.sync()
    due_again(stock.col, cid)
    answer(
        stock.col, None, cid, hook=False
    )  # custom data unchanged, as stock clients do
    stock.sync()
    a.sync()
    assert assignment.read(a.col.get_card(CardId(cid)).custom_data) is not None
    assert a.pending() == {}
    assert history.entries(a.col, st)[0].outcome.status == "completed"


def test_cancelling_on_another_device(tmp_path, sync_server):
    a, b, (cid, other) = two_devices(tmp_path, sync_server)
    st = a.take_part()
    _, _, made = answer(a.col, st, cid)
    answer(a.col, st, other)
    a.sync()
    b.sync()
    sb = b.store = ResearchStore(str(b.root / "randomized-reviews.sqlite"))
    hooks.follow(b.col, sb)  # B follows the collection's settings
    assert sb.settings.enabled
    n, _ = adapters.cancel(b.col, sb, [cid], 5)
    assert n == 1
    b.sync()
    a.sync()
    card = a.col.get_card(CardId(cid))
    assert card.ivl == made.base_ivl and assignment.KEY not in card.custom_data
    assert set(a.pending()) == {other}
    # B's cancellation reaches A through B's history file
    recs = {r.cid: r for r in history.records(a.col, st)}
    assert recs[cid].cancelled_ms == 5 and recs[cid].restored
    assert recs[other].cancelled_ms is None


def test_history_outlives_the_device_that_made_it(tmp_path, sync_server):
    a, _, cids = two_devices(tmp_path, sync_server)
    st = a.take_part()
    made = [answer(a.col, st, c)[2] for c in cids]
    a.sync()
    # A is lost; a new device downloads the collection and its media, and takes part automatically
    new = Device(tmp_path, "A2", sync_server)
    new.sync()
    assert synced.wants_store(new.col)
    new.store = ResearchStore(str(new.root / "randomized-reviews.sqlite"))
    hooks.follow(new.col, new.store)
    assert new.store.settings.enabled and new.store.device != st.device
    recs = history.records(new.col, new.store)
    assert [(r.cid, r.m) for r in recs] == [
        (c, pytest.approx(m.m)) for c, m in zip(cids, made)
    ]
    # without media sync the history is not there, but pending assignments are: they travel with their cards
    off = Device(tmp_path, "C", sync_server)
    off.sync(media=False)
    assert history.records(off.col, None) == [] and set(off.pending()) == set(cids)


def test_two_copies_of_one_profile_keep_both_histories(tmp_path, sync_server):
    """A profile folder copied to a second machine shares the device id: both copies' files meet in the media
    folder, and neither copy removes or replaces any."""
    a, b, cids = two_devices(tmp_path, sync_server, cards=3)
    st = a.take_part()
    answer(a.col, st, cids[0])
    a.sync()
    b.sync()
    a.store.close()
    shutil.copy(
        a.root / "randomized-reviews.sqlite", b.root / "randomized-reviews.sqlite"
    )
    a.store = ResearchStore(str(a.root / "randomized-reviews.sqlite"))
    b.store = ResearchStore(str(b.root / "randomized-reviews.sqlite"))
    a.store.settings.q = b.store.settings.q = 1.0
    assert a.store.device == b.store.device
    answer(a.col, a.store, cids[1])
    answer(b.col, b.store, cids[2])
    first = a.files()
    a.sync()
    b.sync()
    a.sync()
    b.sync()
    for d in (a, b):
        assert {r.cid for r in history.records(d.col, None)} == set(cids)
        # the first file, and one more from each copy
        assert len(d.files()) == 3 and set(first) <= set(d.files())


def test_leaving_with_deletion_reaches_every_device(tmp_path, sync_server):
    a, b, (one, two) = two_devices(tmp_path, sync_server)
    sa = a.take_part()
    answer(a.col, sa, one)
    a.sync()
    b.sync()
    sb = b.store = ResearchStore(str(b.root / "randomized-reviews.sqlite"))
    hooks.follow(b.col, sb)
    sb.settings.q = 1.0
    answer(b.col, sb, two)
    b.sync()
    a.sync()
    assert len(a.files()) == 2 and len(history.records(a.col, sa)) == 2
    time.sleep(0.01)
    hooks.leave(a.col, sa, delete=True)
    assert a.files() == [] and sa.rows() == [] and a.pending() == {}
    a.sync()
    b.sync()  # B uploads its file once more before it sees the deletion; then removes it
    assert not sb.settings.enabled and sb.settings.deleted_ms == sa.settings.deleted_ms
    assert sb.rows() == [] and history.records(b.col, sb) == []
    b.sync()
    a.sync()
    assert a.files() == b.files() == []
    assert history.records(a.col, sa) == []
    # taking part again later starts a new history
    synced.change(
        a.col,
        sa,
        Settings(
            **{
                **sa.settings.__dict__,
                "enabled": True,
                "consent_version": CONSENT_VERSION,
            }
        ),
    )
    sa.settings.q = 1.0
    due_again(a.col, one)
    answer(a.col, sa, one)
    assert len(history.records(a.col, sa)) == 1


def test_a_late_media_sync_delivers_the_history_later(tmp_path, sync_server):
    """Card data and settings sync first; the history follows whenever media sync runs, and nothing is lost in
    between (the files are written again only if no file holds their lines)."""
    a, b, (cid, _) = two_devices(tmp_path, sync_server)
    st = a.take_part()
    answer(a.col, st, cid)
    a.sync(media=False)
    b.sync()
    assert set(b.pending()) == {cid} and history.records(b.col, None) == []
    a.sync(media=False)  # nothing new: no second file
    assert len(a.files()) == 1
    a.sync()
    b.sync()
    assert [r.cid for r in history.records(b.col, None)] == [cid]
