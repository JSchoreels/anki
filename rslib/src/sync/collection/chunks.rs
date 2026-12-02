// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashSet;

use itertools::Itertools;
use serde::Deserialize;
use serde::Serialize;
use serde_tuple::Serialize_tuple;
use tracing::debug;

use crate::card::Card;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::notes::Note;
use crate::prelude::*;
use crate::revlog::RevlogEntry;
use crate::serde::deserialize_int_from_number;
use crate::storage::card::data::card_data_string;
use crate::storage::card::data::CardData;
use crate::sync::collection::normal::ClientSyncState;
use crate::sync::collection::normal::NormalSyncer;
use crate::sync::collection::protocol::EmptyInput;
use crate::sync::collection::protocol::SyncProtocol;
use crate::sync::collection::start::ServerSyncState;
use crate::sync::request::IntoSyncRequest;
use crate::tags::join_tags;
use crate::tags::split_tags;

/// The objects of a remote chunk that were newer than the local ones.
#[derive(Default)]
pub(in crate::sync) struct AppliedChunk {
    pub card_ids: Vec<CardId>,
    pub note_ids: Vec<NoteId>,
    /// A card was added, or moved to another note or effective deck, which
    /// changes the identity of its reviews.
    pub card_identity_changed: bool,
    /// A card-only boundary from an earlier build needs to be sent back in
    /// collection config before an older client can strip the card field.
    pub rwkv_mirror_added: bool,
    /// Cards this chunk flagged for FSRS reconciliation after the download.
    pub fsrs_reconcile: FsrsReconcileCandidates,
}

/// Cards collected while applying downloaded chunks, for FSRS reconciliation
/// once the whole download has been merged. Chunks interleave revlog and card
/// rows, so the reschedule decision must wait until the download is complete.
#[derive(Debug, Default)]
pub(crate) struct FsrsReconcileCandidates {
    /// Locally modified cards whose incoming row differs in FSRS-relevant
    /// fields.
    pub(crate) cards: HashSet<CardId>,
    /// Cards that received at least one new rating review in this download.
    pub(crate) cards_with_new_reviews: HashSet<CardId>,
}

impl FsrsReconcileCandidates {
    /// Flagged cards that received a new review: their schedule may change.
    /// Deck moves, (un)suspend, flags or remote resets never move a schedule.
    /// Reconciliation also reschedules a flagged card whose winning row has
    /// an older `last_review_time` than its newest review (see
    /// `should_reschedule_reconciled_card`).
    pub(crate) fn cards_to_reschedule(&self) -> HashSet<CardId> {
        self.cards
            .intersection(&self.cards_with_new_reviews)
            .copied()
            .collect()
    }

    pub(in crate::sync) fn extend(&mut self, other: FsrsReconcileCandidates) {
        self.cards.extend(other.cards);
        self.cards_with_new_reviews
            .extend(other.cards_with_new_reviews);
    }
}

pub(in crate::sync) struct ChunkableIds {
    revlog: Vec<RevlogId>,
    cards: Vec<CardId>,
    notes: Vec<NoteId>,
}

#[derive(Serialize, Deserialize, Debug, Default)]
pub struct Chunk {
    #[serde(default)]
    pub done: bool,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub revlog: Vec<RevlogEntry>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub cards: Vec<CardEntry>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub notes: Vec<NoteEntry>,
}

impl Chunk {
    fn note_field_bytes(&self) -> usize {
        self.notes.iter().map(|note| note.fields.len()).sum()
    }

    fn append(&mut self, mut next: Chunk) {
        self.revlog.append(&mut next.revlog);
        self.cards.append(&mut next.cards);
        self.notes.append(&mut next.notes);
        self.done = next.done;
    }
}

#[derive(Serialize_tuple, Deserialize, Debug)]
pub struct NoteEntry {
    pub id: NoteId,
    pub guid: String,
    #[serde(rename = "mid")]
    pub ntid: NotetypeId,
    #[serde(rename = "mod")]
    pub mtime: TimestampSecs,
    pub usn: Usn,
    pub tags: String,
    pub fields: String,
    pub sfld: String, // always empty
    pub csum: String, // always empty
    pub flags: u32,
    pub data: String,
}

#[derive(Serialize_tuple, Deserialize, Debug)]
pub struct CardEntry {
    pub id: CardId,
    pub nid: NoteId,
    pub did: DeckId,
    pub ord: u16,
    #[serde(deserialize_with = "deserialize_int_from_number")]
    pub mtime: TimestampSecs,
    pub usn: Usn,
    pub ctype: CardType,
    pub queue: CardQueue,
    #[serde(deserialize_with = "deserialize_int_from_number")]
    pub due: i32,
    #[serde(deserialize_with = "deserialize_int_from_number")]
    pub ivl: u32,
    pub factor: u16,
    pub reps: u32,
    pub lapses: u32,
    pub left: u32,
    #[serde(deserialize_with = "deserialize_int_from_number")]
    pub odue: i32,
    pub odid: DeckId,
    pub flags: u8,
    pub data: String,
}

impl NormalSyncer<'_> {
    pub(in crate::sync) async fn process_chunks_from_server(
        &mut self,
        state: &ClientSyncState,
        fsrs_reconcile_candidates: &mut FsrsReconcileCandidates,
    ) -> Result<()> {
        loop {
            let chunk = self.server.chunk(EmptyInput::request()).await?.json()?;

            debug!(
                done = chunk.done,
                cards = chunk.cards.len(),
                notes = chunk.notes.len(),
                revlog = chunk.revlog.len(),
                "received"
            );
            self.mark_remote_collection_changed(
                !chunk.cards.is_empty() || !chunk.notes.is_empty() || !chunk.revlog.is_empty(),
            );
            for entry in &chunk.revlog {
                self.record_remote_review(entry.id);
            }

            self.progress.update(false, |p| {
                p.remote_update += chunk.cards.len() + chunk.notes.len() + chunk.revlog.len()
            })?;

            let done = chunk.done;
            let mut applied = self.col.apply_chunk(chunk, state.pending_usn)?;
            fsrs_reconcile_candidates.extend(std::mem::take(&mut applied.fsrs_reconcile));
            self.rwkv_mirrors_need_upload |= applied.rwkv_mirror_added;
            // Reviews rewrite their card's scheduling fields, which is not a
            // change to the history the reviews belong to.
            self.mark_remote_non_review_collection_changed(
                applied.card_identity_changed
                    || applied.rwkv_mirror_added
                    || !applied.note_ids.is_empty(),
            );

            self.progress.check_cancelled()?;

            if done {
                return Ok(());
            }
        }
    }

    pub(in crate::sync) async fn send_chunks_to_server(
        &mut self,
        state: &ClientSyncState,
    ) -> Result<()> {
        let mut ids = self.col.get_chunkable_ids(state.pending_usn)?;
        let mut pending = None;

        loop {
            let chunk = self.col.get_upload_chunk(
                &mut ids,
                state.server_usn,
                &mut pending,
                MAX_UPLOAD_BATCH_BYTES,
            )?;
            let done = chunk.done;

            debug!(
                done = chunk.done,
                cards = chunk.cards.len(),
                notes = chunk.notes.len(),
                revlog = chunk.revlog.len(),
                "sending"
            );

            self.progress.update(false, |p| {
                p.local_update += chunk.cards.len() + chunk.notes.len() + chunk.revlog.len()
            })?;

            self.server
                .apply_chunk(ApplyChunkRequest { chunk }.try_into_sync_request()?)
                .await?;

            self.progress.check_cancelled()?;

            if done {
                return Ok(());
            }
        }
    }
}

impl Collection {
    // Remote->local chunks
    //----------------------------------------------------------------

    /// pending_usn is used to decide whether the local objects are newer.
    /// If the provided objects are not modified locally, the USN inside
    /// the individual objects is used.
    pub(in crate::sync) fn apply_chunk(
        &mut self,
        chunk: Chunk,
        pending_usn: Usn,
    ) -> Result<AppliedChunk> {
        let cards_with_new_reviews = self.merge_revlog(chunk.revlog)?;
        let mut applied = self.merge_cards(chunk.cards, pending_usn)?;
        applied.fsrs_reconcile.cards_with_new_reviews = cards_with_new_reviews;
        applied.note_ids = self.merge_notes(chunk.notes, pending_usn)?;
        let mut changed_card_ids = std::mem::take(&mut applied.card_ids);
        changed_card_ids.extend(self.storage.card_ids_of_notes(&applied.note_ids)?);
        self.forget_fsrs_preset_overlay_card_matches(&changed_card_ids);
        applied.card_ids = changed_card_ids;
        Ok(applied)
    }

    /// Returns the cards that received a newly inserted rating review.
    fn merge_revlog(&self, entries: Vec<RevlogEntry>) -> Result<HashSet<CardId>> {
        let mut cards_with_new_reviews = HashSet::new();
        for entry in entries {
            let added = self.storage.add_revlog_entry(&entry, false)?.is_some();
            if added && entry.has_rating_and_affects_scheduling() {
                cards_with_new_reviews.insert(entry.cid);
            }
        }
        Ok(cards_with_new_reviews)
    }

    fn merge_cards(&mut self, entries: Vec<CardEntry>, pending_usn: Usn) -> Result<AppliedChunk> {
        let mut applied = AppliedChunk::default();
        for entry in entries {
            let existing_card = self.storage.get_card(entry.id)?;
            // Flag before the winner check: a stale local or remote row can
            // win, and either way the card is rebuilt from the merged log.
            if let Some(existing_card) = &existing_card {
                if !self.server
                    && existing_card.usn.is_pending_sync(pending_usn)
                    && card_needs_fsrs_reconcile(existing_card, &entry)
                {
                    applied.fsrs_reconcile.cards.insert(entry.id);
                }
            }
            let proceed = existing_card.as_ref().is_none_or(|existing_card| {
                !existing_card.usn.is_pending_sync(pending_usn) || existing_card.mtime < entry.mtime
            });
            if !proceed {
                continue;
            }
            let card: Card = entry.into();
            if !self.server && card.rwkv_history_reset_after.is_some_and(|after| after > 0) {
                let key = crate::config::rwkv_history_reset_config_key(card.id);
                if self
                    .storage
                    .get_config_value::<crate::config::RwkvHistoryResetMirror>(&key)?
                    .is_none()
                {
                    self.mirror_rwkv_card_only_reset(&card)?;
                    applied.rwkv_mirror_added = true;
                }
            }
            applied.card_identity_changed |= existing_card.is_none_or(|existing_card| {
                existing_card.note_id != card.note_id
                    || existing_card.original_or_current_deck_id()
                        != card.original_or_current_deck_id()
            });
            applied.card_ids.push(card.id);
            self.storage.add_or_update_card(&card)?;
        }
        Ok(applied)
    }

    fn merge_notes(&mut self, entries: Vec<NoteEntry>, pending_usn: Usn) -> Result<Vec<NoteId>> {
        let mut applied_note_ids = vec![];
        for entry in entries {
            let note_id = entry.id;
            if self.add_or_update_note_if_newer(entry, pending_usn)? {
                applied_note_ids.push(note_id);
            }
        }
        Ok(applied_note_ids)
    }

    fn add_or_update_note_if_newer(&mut self, entry: NoteEntry, pending_usn: Usn) -> Result<bool> {
        let proceed = if let Some(existing_note) = self.storage.get_note(entry.id)? {
            !existing_note.usn.is_pending_sync(pending_usn) || existing_note.mtime < entry.mtime
        } else {
            true
        };
        if proceed {
            let mut note: Note = entry.into();
            let nt = self
                .get_notetype(note.notetype_id)?
                .or_invalid("note missing notetype")?;
            note.prepare_for_update(&nt, false)?;
            self.storage.add_or_update_note(&note)?;
        }
        Ok(proceed)
    }

    // Local->remote chunks
    //----------------------------------------------------------------

    pub(in crate::sync) fn get_chunkable_ids(&self, pending_usn: Usn) -> Result<ChunkableIds> {
        Ok(ChunkableIds {
            revlog: self.storage.objects_pending_sync("revlog", pending_usn)?,
            cards: self.storage.objects_pending_sync("cards", pending_usn)?,
            notes: self.storage.objects_pending_sync("notes", pending_usn)?,
        })
    }

    /// Combine small chunks to reduce upload round trips. An oversized original
    /// chunk is still sent on its own, preserving the existing payload
    /// behavior.
    fn get_upload_chunk(
        &self,
        ids: &mut ChunkableIds,
        server_usn: Usn,
        pending: &mut Option<Chunk>,
        max_bytes: usize,
    ) -> Result<Chunk> {
        let mut chunk = match pending.take() {
            Some(chunk) => chunk,
            None => self.get_chunk(ids, Some(server_usn))?,
        };
        if chunk.done {
            return Ok(chunk);
        }
        // JSON escaping cannot make note fields smaller. Avoid serializing a
        // large original chunk a second time when it cannot be combined.
        if chunk.note_field_bytes() >= max_bytes {
            return Ok(chunk);
        }

        // The sum of separately serialized chunks, plus the request wrapper
        // and separators, is an upper bound on their combined JSON size.
        let mut bytes = serde_json::to_vec(&chunk)?.len() + 16;
        for _ in 1..MAX_UPLOAD_BATCH_CHUNKS {
            if chunk.done || bytes >= max_bytes {
                break;
            }
            let next = self.get_chunk(ids, Some(server_usn))?;
            if next.note_field_bytes() >= max_bytes {
                *pending = Some(next);
                break;
            }
            let next_bytes = serde_json::to_vec(&next)?.len() + 3;
            if bytes.saturating_add(next_bytes) > max_bytes {
                *pending = Some(next);
                break;
            }
            bytes += next_bytes;
            chunk.append(next);
        }
        Ok(chunk)
    }

    /// Fetch a chunk of ids from `ids`, returning the referenced objects.
    pub(in crate::sync) fn get_chunk(
        &self,
        ids: &mut ChunkableIds,
        server_usn_if_client: Option<Usn>,
    ) -> Result<Chunk> {
        // get a bunch of IDs
        let mut limit = CHUNK_SIZE as i32;
        let mut revlog_ids = vec![];
        let mut card_ids = vec![];
        let mut note_ids = vec![];
        let mut chunk = Chunk::default();
        while limit > 0 {
            let last_limit = limit;
            if let Some(id) = ids.revlog.pop() {
                revlog_ids.push(id);
                limit -= 1;
            }
            if let Some(id) = ids.notes.pop() {
                note_ids.push(id);
                limit -= 1;
            }
            if let Some(id) = ids.cards.pop() {
                card_ids.push(id);
                limit -= 1;
            }
            if limit == last_limit {
                // all empty
                break;
            }
        }
        chunk.done = ids.revlog.is_empty() && ids.notes.is_empty() && ids.cards.is_empty();

        // remove pending status
        if !self.server {
            self.storage
                .maybe_update_object_usns("revlog", &revlog_ids, server_usn_if_client)?;
            self.storage
                .maybe_update_object_usns("cards", &card_ids, server_usn_if_client)?;
            self.storage
                .maybe_update_object_usns("notes", &note_ids, server_usn_if_client)?;
        }

        // the fetch associated objects, and return
        chunk.revlog = revlog_ids
            .into_iter()
            .map(|id| {
                self.storage.get_revlog_entry(id).map(|e| {
                    let mut e = e.unwrap();
                    e.usn = server_usn_if_client.unwrap_or(e.usn);
                    e
                })
            })
            .collect::<Result<_>>()?;
        chunk.cards = card_ids
            .into_iter()
            .map(|id| {
                self.storage.get_card(id).map(|e| {
                    let mut e: CardEntry = e.unwrap().into();
                    e.usn = server_usn_if_client.unwrap_or(e.usn);
                    e
                })
            })
            .collect::<Result<_>>()?;
        chunk.notes = note_ids
            .into_iter()
            .map(|id| {
                self.storage.get_note(id).map(|e| {
                    let mut e: NoteEntry = e.unwrap().into();
                    e.usn = server_usn_if_client.unwrap_or(e.usn);
                    e
                })
            })
            .collect::<Result<_>>()?;

        Ok(chunk)
    }
}

fn card_needs_fsrs_reconcile(existing: &Card, incoming: &CardEntry) -> bool {
    let incoming_data = CardData::from_str(&incoming.data);
    let incoming_memory_state = incoming_data.memory_state();
    let has_fsrs = incoming_memory_state.is_some()
        || incoming_data.fsrs_desired_retention.is_some()
        || incoming_data.decay.is_some()
        || existing.memory_state.is_some()
        || existing.desired_retention.is_some()
        || existing.decay.is_some();

    has_fsrs
        && (!same_public_memory_state(existing.memory_state, incoming_memory_state)
            || existing.desired_retention != incoming_data.fsrs_desired_retention
            || existing.decay != incoming_data.decay
            || existing.last_review_time != incoming_data.last_review_time
            || card_schedule_differs(existing, incoming))
}

/// Compares only the fields every client keeps. AnkiWeb and older clients
/// strip FSRS-7's internal traces, which `CardData::memory_state()` then
/// fills with defaults, so an otherwise identical row must not be flagged.
fn same_public_memory_state(a: Option<FsrsMemoryState>, b: Option<FsrsMemoryState>) -> bool {
    match (a, b) {
        (None, None) => true,
        (Some(a), Some(b)) => a.stability == b.stability && a.difficulty == b.difficulty,
        _ => false,
    }
}

fn card_schedule_differs(existing: &Card, incoming: &CardEntry) -> bool {
    existing.deck_id != incoming.did
        || existing.ctype != incoming.ctype
        || existing.queue != incoming.queue
        || existing.due != incoming.due
        || existing.interval != incoming.ivl
        || existing.original_due != incoming.odue
        || existing.original_deck_id != incoming.odid
}

impl From<CardEntry> for Card {
    fn from(e: CardEntry) -> Self {
        let data = CardData::from_str(&e.data);
        Card {
            id: e.id,
            note_id: e.nid,
            deck_id: e.did,
            template_idx: e.ord,
            mtime: e.mtime,
            usn: e.usn,
            ctype: e.ctype,
            queue: e.queue,
            due: e.due,
            interval: e.ivl,
            ease_factor: e.factor,
            reps: e.reps,
            lapses: e.lapses,
            remaining_steps: e.left,
            original_due: e.odue,
            original_deck_id: e.odid,
            flags: e.flags,
            original_position: data.original_position,
            memory_state: data.memory_state(),
            desired_retention: data.fsrs_desired_retention,
            decay: data.decay,
            last_review_time: data.last_review_time,
            review_step_secs: data.review_step_secs,
            rwkv_history_reset_after: data.rwkv_history_reset_after,
            custom_data: data.custom_data,
        }
    }
}

impl From<Card> for CardEntry {
    fn from(e: Card) -> Self {
        CardEntry {
            id: e.id,
            nid: e.note_id,
            did: e.deck_id,
            ord: e.template_idx,
            mtime: e.mtime,
            usn: e.usn,
            ctype: e.ctype,
            queue: e.queue,
            due: e.due,
            ivl: e.interval,
            factor: e.ease_factor,
            reps: e.reps,
            lapses: e.lapses,
            left: e.remaining_steps,
            odue: e.original_due,
            odid: e.original_deck_id,
            flags: e.flags,
            data: card_data_string(&e),
        }
    }
}

impl From<NoteEntry> for Note {
    fn from(e: NoteEntry) -> Self {
        let fields = e.fields.split('\x1f').map(ToString::to_string).collect();
        Note::new_from_storage(
            e.id,
            e.guid,
            e.ntid,
            e.mtime,
            e.usn,
            split_tags(&e.tags).map(ToString::to_string).collect(),
            fields,
            None,
            None,
        )
    }
}

impl From<Note> for NoteEntry {
    fn from(e: Note) -> Self {
        NoteEntry {
            id: e.id,
            fields: e.fields().iter().join("\x1f"),
            guid: e.guid,
            ntid: e.notetype_id,
            mtime: e.mtime,
            usn: e.usn,
            tags: join_tags(&e.tags),
            sfld: String::new(),
            csum: String::new(),
            flags: 0,
            data: String::new(),
        }
    }
}

pub fn server_chunk(col: &mut Collection, state: &mut ServerSyncState) -> Result<Chunk> {
    if state.server_chunk_ids.is_none() {
        state.server_chunk_ids = Some(col.get_chunkable_ids(state.client_usn)?);
    }
    col.get_chunk(state.server_chunk_ids.as_mut().unwrap(), None)
}

pub fn server_apply_chunk(
    req: ApplyChunkRequest,
    col: &mut Collection,
    state: &mut ServerSyncState,
) -> Result<()> {
    col.apply_chunk(req.chunk, state.client_usn).map(|_| ())
}

impl Usn {
    pub(crate) fn is_pending_sync(self, pending_usn: Usn) -> bool {
        if pending_usn.0 == -1 {
            self.0 == -1
        } else {
            self.0 >= pending_usn.0
        }
    }
}

pub const CHUNK_SIZE: usize = 250;
const MAX_UPLOAD_BATCH_CHUNKS: usize = 4;
const MAX_UPLOAD_BATCH_BYTES: usize = 512 * 1024;

#[derive(Serialize, Deserialize, Debug)]
pub struct ApplyChunkRequest {
    pub chunk: Chunk,
}

#[cfg(test)]
mod test {
    use std::collections::HashSet;

    use fsrs::FSRS;
    use serde_json::json;

    use super::*;
    use crate::card::FsrsMemoryState;
    use crate::deckconfig::FsrsVersion;
    use crate::notes::AddNoteRequest;
    use crate::revlog::RevlogReviewKind;
    use crate::scheduler::fsrs::params::tests::revlog;
    use crate::scheduler::fsrs::preset::tagged_test_overlay;
    use crate::scheduler::fsrs::preset::FsrsPresetId;
    use crate::scheduler::fsrs::preset::FSRS_PRESET_OVERLAY_CONFIG_KEY;
    use crate::tests::NoteAdder;

    #[test]
    fn upload_batches_keep_all_records_when_the_size_limit_defers_a_chunk() -> Result<()> {
        let mut col = Collection::new();
        let notetype = col.basic_notetype();
        let mut requests = (0..600)
            .map(|index| {
                let mut note = notetype.new_note();
                note.set_field(0, format!("note {index}"))?;
                Ok(AddNoteRequest {
                    note,
                    deck_id: DeckId(1),
                })
            })
            .collect::<Result<Vec<_>>>()?;
        col.add_notes(&mut requests)?;
        let expected_notes: HashSet<_> = requests.iter().map(|request| request.note.id).collect();
        let expected_cards = col.storage.get_all_card_ids()?;
        let mut sample_ids = col.get_chunkable_ids(Usn(-1))?;
        let mut tiny_ids = col.get_chunkable_ids(Usn(-1))?;
        let mut small_ids = col.get_chunkable_ids(Usn(-1))?;
        let mut large_ids = col.get_chunkable_ids(Usn(-1))?;
        let sample = col.get_chunk(&mut sample_ids, None)?;
        // One chunk fits, but looking ahead to the next one must defer it.
        let small_limit = serde_json::to_vec(&sample)?.len() + 17;
        let mut exact_boundary = ChunkableIds {
            revlog: vec![],
            cards: vec![],
            notes: sample_ids.notes[..CHUNK_SIZE].to_vec(),
        };
        let last_chunk = col.get_chunk(&mut exact_boundary, None)?;
        assert_eq!(last_chunk.notes.len(), CHUNK_SIZE);
        assert!(last_chunk.done);

        let interrupted: Result<()> = col.transact_no_undo(|col| {
            let mut ids = col.get_chunkable_ids(Usn(-1))?;
            let mut pending = None;
            col.get_upload_chunk(&mut ids, Usn(7), &mut pending, small_limit)?;
            assert!(pending.is_some());
            Err(AnkiError::Interrupted)
        });
        assert!(matches!(interrupted, Err(AnkiError::Interrupted)));
        let after_rollback = col.get_chunkable_ids(Usn(-1))?;
        assert_eq!(after_rollback.notes.len(), expected_notes.len());
        assert_eq!(after_rollback.cards.len(), expected_cards.len());

        for (ids, limit, expected_batch_sizes) in [
            (&mut tiny_ids, 1, vec![250, 250, 250, 250, 200]),
            (&mut small_ids, small_limit, vec![250, 250, 250, 250, 200]),
            (&mut large_ids, MAX_UPLOAD_BATCH_BYTES, vec![1000, 200]),
        ] {
            let mut pending = None;
            let mut batch_sizes = vec![];
            let mut notes = HashSet::new();
            let mut cards = HashSet::new();
            loop {
                let chunk = col.get_upload_chunk(ids, Usn(7), &mut pending, limit)?;
                batch_sizes.push(chunk.notes.len() + chunk.cards.len());
                for note in chunk.notes {
                    assert!(notes.insert(note.id));
                }
                for card in chunk.cards {
                    assert!(cards.insert(card.id));
                }
                if chunk.done {
                    break;
                }
                assert!(batch_sizes.len() <= 5);
            }
            assert!(pending.is_none());
            assert_eq!(batch_sizes, expected_batch_sizes);
            assert_eq!(notes, expected_notes);
            assert_eq!(cards, expected_cards);
        }
        Ok(())
    }

    #[test]
    fn card_sync_roundtrip_preserves_rwkv_history_reset_boundary() {
        let card = Card {
            rwkv_history_reset_after: Some(1_700_000_000_123),
            ..Default::default()
        };
        let entry: CardEntry = card.clone().into();
        let received = Card::from(entry);
        assert_eq!(
            received.rwkv_history_reset_after,
            card.rwkv_history_reset_after
        );
    }

    #[test]
    fn card_only_boundary_received_by_sync_is_mirrored_before_legacy_edits() -> Result<()> {
        let mut col = Collection::new();
        NoteAdder::basic(&mut col).add(&mut col);
        let mut source = col.get_first_card();
        source.mtime = source.mtime.adding_secs(1);
        source.rwkv_history_reset_after = Some(1_700_000_000_123);
        let applied = col.apply_chunk(
            Chunk {
                cards: vec![source.clone().into()],
                ..Default::default()
            },
            Usn(-1),
        )?;
        assert!(applied.rwkv_mirror_added);

        // A later client can save the same card without knowing the field.
        source.mtime = source.mtime.adding_secs(1);
        source.rwkv_history_reset_after = None;
        let applied = col.apply_chunk(
            Chunk {
                cards: vec![source.clone().into()],
                ..Default::default()
            },
            Usn(-1),
        )?;
        assert!(!applied.rwkv_mirror_added);
        assert_eq!(
            col.storage
                .get_card(source.id)?
                .unwrap()
                .rwkv_history_reset_after,
            Some(1_700_000_000_123)
        );
        Ok(())
    }

    #[test]
    fn fsrs6_sync_preserves_the_winning_state_and_schedule_without_history() -> Result<()> {
        for locally_newer in [false, true] {
            let mut col = Collection::new();
            col.set_config_bool(BoolKey::Fsrs, true, false)?;
            col.update_default_deck_config(|config| config.fsrs_version = FsrsVersion::Six as i32);
            NoteAdder::basic(&mut col).add(&mut col);
            let mut local = col.get_first_card();
            local.ctype = CardType::Review;
            local.queue = CardQueue::Review;
            local.due = 123;
            local.interval = 30;
            local.usn = Usn(-1);
            local.mtime = TimestampSecs(if locally_newer { 30 } else { 10 });
            local.memory_state = Some(FsrsMemoryState {
                stability: 20.0,
                stability_internal: 20.0,
                difficulty: 6.0,
                stability_fast: None,
            });
            col.storage.update_card(&local)?;

            let mut remote_card = local.clone();
            remote_card.mtime = TimestampSecs(20);
            remote_card.usn = Usn(7);
            remote_card.due = 140;
            remote_card.interval = 47;
            remote_card.memory_state = Some(FsrsMemoryState {
                stability: 35.0,
                stability_internal: 35.0,
                difficulty: 5.0,
                stability_fast: None,
            });
            let mut remote: CardEntry = remote_card.clone().into();
            remote.data = json!({"s":35.0,"d":5.0}).to_string();
            let expected = if locally_newer {
                local.clone()
            } else {
                remote_card
            };
            col.apply_chunk(
                Chunk {
                    cards: vec![remote],
                    done: true,
                    ..Default::default()
                },
                Usn(-1),
            )?;

            assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
            assert_eq!(col.storage.get_card(local.id)?.unwrap(), expected);
            let pending = col
                .storage
                .objects_pending_sync::<CardId>("cards", Usn(-1))?;
            assert_eq!(
                pending,
                if locally_newer {
                    vec![local.id]
                } else {
                    vec![]
                }
            );
        }
        Ok(())
    }

    #[test]
    fn stripped_fsrs_state_is_recovered_after_later_revlog_chunks_without_uploads() -> Result<()> {
        // Each client receives the same server-shaped data, repeatedly.
        for mut col in [Collection::new(), Collection::new()] {
            col.set_config_bool(BoolKey::Fsrs, true, false)?;
            NoteAdder::basic(&mut col).add(&mut col);
            let mut card = col.get_first_card();
            card.usn = Usn(7);
            card.mtime = TimestampSecs(1_700_000_000);
            card.ctype = CardType::Review;
            card.queue = CardQueue::Review;
            card.due = 123;
            card.interval = 30;
            card.reps = 3;
            card.lapses = 1;
            col.storage.update_card(&card)?;
            let mut entries = vec![
                revlog(RevlogReviewKind::Learning, 0),
                revlog(RevlogReviewKind::Review, 0),
                revlog(RevlogReviewKind::Relearning, 0),
            ];
            for (entry, offset) in
                entries
                    .iter_mut()
                    .zip([0, 10 * 86_400_000, 10 * 86_400_000 + 300_000])
            {
                entry.id = RevlogId(1_700_000_000_000 + offset);
                entry.cid = card.id;
                entry.usn = Usn(7);
                col.storage.add_revlog_entry(entry, false)?;
            }
            let expected: FsrsMemoryState =
                col.compute_memory_state(card.id)?.state.unwrap().into();
            col.storage.db.execute("delete from revlog", [])?;
            let fsrs = FSRS::new(&col.fsrs_preset_for_card(&card)?.params)?;

            for _ in 0..2 {
                let mut incoming: CardEntry = card.clone().into();
                incoming.data =
                    json!({"s": expected.stability, "d": expected.difficulty}).to_string();
                col.apply_chunk(
                    Chunk {
                        cards: vec![incoming],
                        ..Default::default()
                    },
                    Usn(-1),
                )?;
                let incomplete = col
                    .storage
                    .get_card(card.id)?
                    .unwrap()
                    .memory_state
                    .unwrap();
                assert_eq!(incomplete.stability_internal, incomplete.stability);
                assert_eq!(incomplete.stability_fast, None);

                col.apply_chunk(
                    Chunk {
                        revlog: entries.clone(),
                        done: true,
                        ..Default::default()
                    },
                    Usn(-1),
                )?;
                let candidates = col.foreign_fsrs_repair_candidates()?;
                assert_eq!(col.repair_foreign_fsrs_memory_states_inner(candidates)?, 1);

                let repaired = col.storage.get_card(card.id)?.unwrap();
                let state = repaired.memory_state.unwrap();
                assert!((state.stability_internal - expected.stability_internal).abs() < 1e-4);
                assert!(
                    (state.stability_fast.unwrap() - expected.stability_fast.unwrap()).abs() < 1e-4
                );
                assert!((state.difficulty - expected.difficulty).abs() < 1e-3);
                for elapsed in [0.0, 0.5, 10.0, 30.0] {
                    assert!(
                        (fsrs.current_retrievability(state.into(), elapsed)
                            - fsrs.current_retrievability(expected.into(), elapsed))
                        .abs()
                            < 1e-4
                    );
                }
                assert!(
                    (fsrs.interval_at_retrievability(state.into(), 0.85)
                        - fsrs.interval_at_retrievability(expected.into(), 0.85))
                    .abs()
                        < 0.01
                );
                assert_eq!(repaired.mtime, card.mtime);
                assert_eq!(repaired.usn, Usn(7));
                assert_eq!(
                    (
                        repaired.due,
                        repaired.interval,
                        repaired.reps,
                        repaired.lapses
                    ),
                    (123, 30, 3, 1)
                );
                assert!(col
                    .storage
                    .objects_pending_sync::<CardId>("cards", Usn(-1))?
                    .is_empty());
                assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
            }

            // A genuine later card change must still be uploaded.
            col.get_and_update_card(card.id, |card| {
                card.reps += 1;
                Ok(())
            })?;
            assert_eq!(
                col.storage
                    .objects_pending_sync::<CardId>("cards", Usn(-1))?,
                vec![card.id]
            );
        }
        Ok(())
    }

    #[test]
    fn applied_remote_notes_refresh_preset_overlay_matches() -> Result<()> {
        let mut col = Collection::new();
        let note = NoteAdder::basic(&mut col).add(&mut col);
        let card = col.get_first_card();
        col.set_config(
            FSRS_PRESET_OVERLAY_CONFIG_KEY,
            &tagged_test_overlay("medical"),
        )?;
        assert_ne!(
            col.fsrs_preset_for_card(&card)?.id,
            FsrsPresetId::Addon("addon:test:tagged".into())
        );

        let mut remote_note = col.storage.get_note(note.id)?.unwrap();
        remote_note.tags.push("medical".into());
        remote_note.set_modified_with_mtime(Usn(5), TimestampSecs(remote_note.mtime.0 + 1));
        let applied = col.apply_chunk(
            Chunk {
                notes: vec![remote_note.into()],
                ..Default::default()
            },
            Usn(-1),
        )?;

        assert_eq!(applied.note_ids, vec![note.id]);
        assert_eq!(applied.card_ids, vec![card.id]);
        assert!(!applied.card_identity_changed);
        assert_eq!(
            col.fsrs_preset_for_card(&card)?.id,
            FsrsPresetId::Addon("addon:test:tagged".into())
        );
        Ok(())
    }

    #[test]
    fn applied_remote_cards_report_identity_changes() -> Result<()> {
        let mut col = Collection::new();
        NoteAdder::basic(&mut col).add(&mut col);
        let card = col.get_first_card();
        let remote_entry = |col: &Collection, update: fn(&mut Card)| {
            let mut remote = col.storage.get_card(card.id).unwrap().unwrap();
            update(&mut remote);
            remote.usn = Usn(5);
            remote.mtime = TimestampSecs(remote.mtime.0 + 1);
            Chunk {
                cards: vec![remote.into()],
                ..Default::default()
            }
        };

        let rescheduled = remote_entry(&col, |card| card.interval = 10);
        let applied = col.apply_chunk(rescheduled, Usn(-1))?;
        assert_eq!(applied.card_ids, vec![card.id]);
        assert!(!applied.card_identity_changed);

        let filtered = remote_entry(&col, |card| {
            card.original_deck_id = card.deck_id;
            card.deck_id = DeckId(50);
        });
        assert!(!col.apply_chunk(filtered, Usn(-1))?.card_identity_changed);

        let moved = remote_entry(&col, |card| {
            card.deck_id = DeckId(60);
            card.original_deck_id = DeckId(0);
        });
        assert!(col.apply_chunk(moved, Usn(-1))?.card_identity_changed);
        Ok(())
    }

    const PENDING: Usn = Usn(-1);

    fn memory_state(stability: f32) -> Option<FsrsMemoryState> {
        Some(FsrsMemoryState {
            stability,
            stability_internal: stability * 1.5,
            difficulty: 5.0,
            stability_fast: Some(stability / 2.0),
        })
    }

    /// A collection holding one review card with FSRS data. The stored card is
    /// modified locally (usn -1) unless the caller changes that.
    fn col_with_fsrs_card() -> (Collection, Card) {
        let mut col = Collection::new();
        NoteAdder::basic(&mut col).add(&mut col);
        let mut card = col.get_first_card();
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        card.due = 100;
        card.interval = 10;
        card.memory_state = memory_state(10.0);
        card.desired_retention = Some(0.9);
        card.decay = Some(0.2);
        card.last_review_time = Some(TimestampSecs(1_000_000));
        card.usn = PENDING;
        col.storage.update_card(&card).unwrap();
        (col, card)
    }

    /// Applies one incoming card row and returns the cards flagged for FSRS
    /// reconciliation.
    fn apply(col: &mut Collection, entry: CardEntry, pending_usn: Usn) -> HashSet<CardId> {
        col.merge_cards(vec![entry], pending_usn)
            .unwrap()
            .fsrs_reconcile
            .cards
    }

    fn revlog_entry(
        review_kind: RevlogReviewKind,
        button_chosen: u8,
        ease_factor: u32,
    ) -> RevlogEntry {
        RevlogEntry {
            id: RevlogId(1_000_000_000),
            cid: CardId(1),
            usn: Usn(5),
            button_chosen,
            interval: 10,
            last_interval: 5,
            ease_factor,
            taken_millis: 1000,
            review_kind,
        }
    }

    #[test]
    fn card_not_in_collection_is_not_flagged_for_fsrs_reconcile() {
        let (mut col, card) = col_with_fsrs_card();
        let mut entry = CardEntry::from(card);
        entry.id = CardId(entry.id.0 + 1);

        assert!(apply(&mut col, entry, PENDING).is_empty());
    }

    #[test]
    fn locally_unmodified_card_is_not_flagged_for_fsrs_reconcile() {
        let (mut col, mut card) = col_with_fsrs_card();
        card.usn = Usn(5);
        col.storage.update_card(&card).unwrap();
        let mut incoming = card.clone();
        incoming.memory_state = memory_state(20.0);

        assert!(apply(&mut col, incoming.into(), PENDING).is_empty());
    }

    #[test]
    fn card_without_fsrs_data_on_either_side_is_not_flagged_for_fsrs_reconcile() {
        let (mut col, mut card) = col_with_fsrs_card();
        card.memory_state = None;
        card.desired_retention = None;
        card.decay = None;
        col.storage.update_card(&card).unwrap();
        let mut incoming = card.clone();
        incoming.due += 5;
        incoming.interval += 5;

        assert!(apply(&mut col, incoming.into(), PENDING).is_empty());
    }

    #[test]
    fn identical_incoming_card_is_not_flagged_for_fsrs_reconcile() {
        let (mut col, card) = col_with_fsrs_card();

        assert!(apply(&mut col, card.into(), PENDING).is_empty());
    }

    #[test]
    fn stripped_fsrs7_traces_are_not_flagged_for_fsrs_reconcile() {
        let (mut col, card) = col_with_fsrs_card();
        let state = card.memory_state.unwrap();
        let mut incoming: CardEntry = card.clone().into();
        // AnkiWeb keeps only the public fields of an otherwise identical row.
        incoming.data = json!({
            "s": state.stability,
            "d": state.difficulty,
            "dr": card.desired_retention,
            "decay": card.decay,
            "lrt": card.last_review_time,
        })
        .to_string();
        let stripped = CardData::from_str(&incoming.data).memory_state().unwrap();
        assert_ne!(stripped, state);

        assert!(apply(&mut col, incoming, PENDING).is_empty());
    }

    #[test]
    fn memory_state_difference_is_flagged_for_fsrs_reconcile() {
        let (mut col, card) = col_with_fsrs_card();
        let mut incoming = card.clone();
        incoming.memory_state = memory_state(card.memory_state.unwrap().stability + 1.0);

        assert_eq!(
            apply(&mut col, incoming.into(), PENDING),
            HashSet::from([card.id])
        );
    }

    #[test]
    fn last_review_time_difference_is_flagged_for_fsrs_reconcile() {
        let (mut col, card) = col_with_fsrs_card();
        let mut incoming = card.clone();
        incoming.last_review_time = Some(TimestampSecs(1_000_100));

        assert_eq!(
            apply(&mut col, incoming.into(), PENDING),
            HashSet::from([card.id])
        );
    }

    #[test]
    fn due_and_interval_difference_is_flagged_for_fsrs_reconcile() {
        let (mut col, card) = col_with_fsrs_card();
        let mut incoming = card.clone();
        incoming.due += 20;
        incoming.interval += 20;

        assert_eq!(
            apply(&mut col, incoming.into(), PENDING),
            HashSet::from([card.id])
        );
    }

    #[test]
    fn losing_incoming_row_is_still_flagged_for_fsrs_reconcile() {
        let (mut col, mut card) = col_with_fsrs_card();
        card.mtime = TimestampSecs(30);
        col.storage.update_card(&card).unwrap();
        let mut incoming = card.clone();
        incoming.mtime = TimestampSecs(20);
        incoming.memory_state = memory_state(20.0);

        assert_eq!(
            apply(&mut col, incoming.into(), PENDING),
            HashSet::from([card.id])
        );
        assert_eq!(col.storage.get_card(card.id).unwrap().unwrap(), card);
    }

    #[test]
    fn new_rating_review_is_recorded_as_new_review() {
        let col = Collection::new();
        let review = revlog_entry(RevlogReviewKind::Review, 3, 2500);

        assert_eq!(
            col.merge_revlog(vec![review]).unwrap(),
            HashSet::from([CardId(1)])
        );
    }

    #[test]
    fn review_already_present_locally_is_not_recorded_as_new_review() {
        let col = Collection::new();
        let review = revlog_entry(RevlogReviewKind::Review, 3, 2500);
        col.storage.add_revlog_entry(&review, false).unwrap();

        assert!(col.merge_revlog(vec![review]).unwrap().is_empty());
    }

    #[test]
    fn new_reset_entry_is_not_recorded_as_new_review() {
        let col = Collection::new();
        let reset = revlog_entry(RevlogReviewKind::Manual, 0, 0);

        assert!(col.merge_revlog(vec![reset]).unwrap().is_empty());
    }

    #[test]
    fn new_cramming_entry_is_not_recorded_as_new_review() {
        let col = Collection::new();
        let cramming = revlog_entry(RevlogReviewKind::Filtered, 3, 0);

        assert!(col.merge_revlog(vec![cramming]).unwrap().is_empty());
    }

    #[test]
    fn only_flagged_cards_with_new_reviews_are_rescheduled() {
        let candidates = FsrsReconcileCandidates {
            cards: HashSet::from([CardId(1), CardId(2)]),
            cards_with_new_reviews: HashSet::from([CardId(2), CardId(3)]),
        };

        assert_eq!(candidates.cards_to_reschedule(), HashSet::from([CardId(2)]));
    }
}
