// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

mod addupdate;
mod counts;
mod current;
pub mod filtered;
pub(crate) mod limits;
mod name;
mod remove;
mod reparent;
mod schema11;
mod service;
mod stats;
pub mod tree;
pub(crate) mod undo;

use std::sync::Arc;

pub use anki_proto::decks::deck::filtered::search_term::Order as FilteredSearchOrder;
pub use anki_proto::decks::deck::filtered::SearchTerm as FilteredSearchTerm;
pub use anki_proto::decks::deck::kind_container::Kind as DeckKind;
pub use anki_proto::decks::deck::normal::DayLimit as NormalDeckDayLimit;
pub use anki_proto::decks::deck::Common as DeckCommon;
pub use anki_proto::decks::deck::Filtered as FilteredDeck;
pub use anki_proto::decks::deck::KindContainer as DeckKindContainer;
pub use anki_proto::decks::deck::Normal as NormalDeck;
pub use anki_proto::decks::Deck as DeckProto;
pub(crate) use counts::DueCounts;
pub(crate) use name::immediate_parent_name;
pub use name::NativeDeckName;
pub use schema11::DeckSchema11;

use crate::deckconfig::DeckConfig;
use crate::define_newtype;
use crate::error::FilteredDeckError;
use crate::markdown::render_markdown;
use crate::prelude::*;
use crate::text::sanitize_html_no_images;

define_newtype!(DeckId, i64);

const RWKV_RESPECT_SUBDECK_MINIMUMS_KEY: &str = "jschoreels.rwkv.respect_subdeck_minimums";
const RWKV_REVIEW_MINIMUM_KEY: &str = "jschoreels.rwkv.minimum_reviews_per_day";
const RWKV_REVIEW_MINIMUM_TODAY_KEY: &str = "jschoreels.rwkv.minimum_reviews_today";
/// Today's net Custom study change to the deck's review limit, stored as
/// `{"day": <day>, "reviews": <delta>}`. Custom study changes the limit by
/// lowering the deck's studied count, which the RWKV daily minimum also reads.
const RWKV_REVIEW_LIMIT_EXTENSION_KEY: &str = "jschoreels.rwkv.review_limit_extension";

impl DeckId {
    pub(crate) fn or(self, other: DeckId) -> Self {
        if self.0 == 0 {
            other
        } else {
            self
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Deck {
    pub id: DeckId,
    pub name: NativeDeckName,
    pub mtime_secs: TimestampSecs,
    pub usn: Usn,
    pub common: DeckCommon,
    pub kind: DeckKind,
}

impl Deck {
    /// None inherits the preset, while Some(0) opts out of its minimum.
    pub(crate) fn rwkv_review_minimum(&self) -> Option<u32> {
        let value = self.other_value(RWKV_REVIEW_MINIMUM_KEY)?.as_u64()?;
        (value <= 9999).then_some(value as u32)
    }

    pub(crate) fn set_rwkv_review_minimum(&mut self, minimum: Option<u32>) -> Result<()> {
        if self.rwkv_review_minimum() == minimum {
            return Ok(());
        }
        require!(
            minimum.is_none_or(|value| value <= 9999),
            "invalid review minimum"
        );
        self.set_other_value(RWKV_REVIEW_MINIMUM_KEY, minimum.map(Into::into))
    }

    pub(crate) fn rwkv_review_minimum_today(&self) -> Option<NormalDeckDayLimit> {
        let value = self.other_value(RWKV_REVIEW_MINIMUM_TODAY_KEY)?;
        serde_json::from_value::<NormalDeckDayLimit>(value)
            .ok()
            .filter(|minimum| minimum.limit <= 9999)
    }

    pub(crate) fn set_rwkv_review_minimum_today(
        &mut self,
        minimum: Option<NormalDeckDayLimit>,
    ) -> Result<()> {
        if self.rwkv_review_minimum_today() == minimum {
            return Ok(());
        }
        require!(
            minimum.is_none_or(|value| value.limit <= 9999),
            "invalid review minimum"
        );
        self.set_other_value(
            RWKV_REVIEW_MINIMUM_TODAY_KEY,
            minimum.map(serde_json::to_value).transpose()?,
        )
    }

    /// Whether this deck includes its direct subdecks' RWKV minimums.
    pub(crate) fn rwkv_respect_subdeck_minimums(&self) -> bool {
        self.other_value(RWKV_RESPECT_SUBDECK_MINIMUMS_KEY)
            .and_then(|value| value.as_bool())
            .unwrap_or(false)
    }

    /// Reviews studied in this deck today, for the RWKV daily minimum: the
    /// studied count without today's Custom study review-limit changes. A
    /// change made by a client that does not record it can only make the
    /// count negative, which counts as no reviews.
    pub(crate) fn rwkv_reviews_studied_today(&self, today: u32) -> u32 {
        let (_, studied) = self.new_rev_counts(today);
        let extension = if self.common.last_day_studied == today {
            rwkv_review_limit_extension(&self.common, today)
        } else {
            0
        };
        (i64::from(studied) + extension).clamp(0, i64::from(u32::MAX)) as u32
    }

    pub(crate) fn set_rwkv_respect_subdeck_minimums(&mut self, enabled: bool) -> Result<()> {
        if self.rwkv_respect_subdeck_minimums() == enabled {
            return Ok(());
        }
        self.set_other_value(
            RWKV_RESPECT_SUBDECK_MINIMUMS_KEY,
            enabled.then(|| true.into()),
        )
    }

    fn other_value(&self, key: &str) -> Option<serde_json::Value> {
        if self.common.other.is_empty() {
            return None;
        }
        serde_json::from_slice::<serde_json::Value>(&self.common.other)
            .ok()?
            .get_mut(key)
            .map(serde_json::Value::take)
    }

    fn set_other_value(&mut self, key: &str, value: Option<serde_json::Value>) -> Result<()> {
        let mut other: serde_json::Map<String, serde_json::Value> = if self.common.other.is_empty()
        {
            Default::default()
        } else {
            serde_json::from_slice(&self.common.other)?
        };
        if let Some(value) = value {
            other.insert(key.into(), value);
        } else {
            other.remove(key);
        }
        self.common.other = if other.is_empty() {
            vec![]
        } else {
            serde_json::to_vec(&other)?
        };
        Ok(())
    }

    pub fn new_normal() -> Deck {
        Deck {
            id: DeckId(0),
            name: NativeDeckName::from_native_str(""),
            mtime_secs: TimestampSecs(0),
            usn: Usn(0),
            common: DeckCommon {
                study_collapsed: true,
                browser_collapsed: true,
                ..Default::default()
            },
            kind: DeckKind::Normal(NormalDeck {
                config_id: 1,
                // enable in the future
                // markdown_description = true,
                ..Default::default()
            }),
        }
    }

    /// Returns deck config ID if deck is a normal deck.
    pub fn config_id(&self) -> Option<DeckConfigId> {
        if let DeckKind::Normal(ref norm) = self.kind {
            Some(DeckConfigId(norm.config_id))
        } else {
            None
        }
    }

    /// Get the effective desired retention value for a deck.
    /// Returns deck-specific desired retention if available, otherwise falls
    /// back to config default.
    pub fn effective_desired_retention(&self, config: &DeckConfig) -> f32 {
        self.normal()
            .ok()
            .and_then(|d| d.desired_retention)
            .unwrap_or(config.inner.desired_retention)
    }

    // used by tests at the moment

    #[allow(dead_code)]
    pub(crate) fn normal(&self) -> Result<&NormalDeck> {
        match &self.kind {
            DeckKind::Normal(normal) => Ok(normal),
            _ => invalid_input!("deck not normal"),
        }
    }

    #[allow(dead_code)]
    pub(crate) fn normal_mut(&mut self) -> Result<&mut NormalDeck> {
        match &mut self.kind {
            DeckKind::Normal(normal) => Ok(normal),
            _ => invalid_input!("deck not normal"),
        }
    }

    pub(crate) fn filtered(&self) -> Result<&FilteredDeck> {
        if let DeckKind::Filtered(filtered) = &self.kind {
            Ok(filtered)
        } else {
            Err(FilteredDeckError::FilteredDeckRequired.into())
        }
    }

    #[allow(dead_code)]
    pub(crate) fn filtered_mut(&mut self) -> Result<&mut FilteredDeck> {
        if let DeckKind::Filtered(filtered) = &mut self.kind {
            Ok(filtered)
        } else {
            Err(FilteredDeckError::FilteredDeckRequired.into())
        }
    }

    pub(crate) fn set_modified(&mut self, usn: Usn) {
        self.mtime_secs = TimestampSecs::now();
        self.usn = usn;
    }

    pub fn rendered_description(&self) -> String {
        if let DeckKind::Normal(normal) = &self.kind {
            if normal.markdown_description {
                let description = render_markdown(&normal.description);
                // before allowing images, we'll need to handle relative image
                // links on the various platforms
                sanitize_html_no_images(&description)
            } else {
                String::new()
            }
        } else {
            String::new()
        }
    }
}

/// Today's recorded Custom study review-limit change, or 0.
fn rwkv_review_limit_extension(common: &DeckCommon, today: u32) -> i64 {
    serde_json::from_slice::<serde_json::Value>(&common.other)
        .ok()
        .and_then(|other| {
            let extension = other.get(RWKV_REVIEW_LIMIT_EXTENSION_KEY)?;
            (extension.get("day")?.as_u64()? == u64::from(today))
                .then(|| extension.get("reviews")?.as_i64())
                .flatten()
        })
        .unwrap_or(0)
}

/// Records a Custom study review-limit change of `delta` reviews made today,
/// so the RWKV daily minimum can tell it apart from reviews. Call it with the
/// same delta that is subtracted from the studied count.
pub(crate) fn record_rwkv_review_limit_extension(common: &mut DeckCommon, today: u32, delta: i32) {
    if delta == 0 {
        return;
    }
    let mut other: serde_json::Map<String, serde_json::Value> = if common.other.is_empty() {
        Default::default()
    } else if let Ok(other) = serde_json::from_slice(&common.other) {
        other
    } else {
        return;
    };
    let reviews = rwkv_review_limit_extension(common, today) + i64::from(delta);
    other.insert(
        RWKV_REVIEW_LIMIT_EXTENSION_KEY.into(),
        serde_json::json!({ "day": today, "reviews": reviews }),
    );
    if let Ok(bytes) = serde_json::to_vec(&other) {
        common.other = bytes;
    }
}

impl Collection {
    pub fn get_or_create_normal_deck(&mut self, human_name: &str) -> Result<Deck> {
        let name = NativeDeckName::from_human_name(human_name);
        if let Some(did) = self.storage.get_deck_id(name.as_native_str())? {
            self.storage.get_deck(did).map(|opt| opt.unwrap())
        } else {
            let mut deck = Deck::new_normal();
            deck.name = name;
            self.add_or_update_deck(&mut deck)?;
            Ok(deck)
        }
    }
}

impl Collection {
    pub fn get_deck(&mut self, did: DeckId) -> Result<Option<Arc<Deck>>> {
        if let Some(deck) = self.state.deck_cache.get(&did) {
            return Ok(Some(deck.clone()));
        }
        if let Some(deck) = self.storage.get_deck(did)? {
            let deck = Arc::new(deck);
            self.state.deck_cache.insert(did, deck.clone());
            Ok(Some(deck))
        } else {
            Ok(None)
        }
    }

    pub(crate) fn default_deck_is_empty(&self) -> Result<bool> {
        self.storage.deck_is_empty(DeckId(1))
    }

    /// Get a deck based on its human name. If you have a machine name,
    /// use the method in storage instead.
    pub fn get_deck_id(&self, human_name: &str) -> Result<Option<DeckId>> {
        self.storage
            .get_deck_id(NativeDeckName::from_human_name(human_name).as_native_str())
    }
}

#[cfg(test)]
mod test {
    use super::DeckSchema11;
    use super::NormalDeckDayLimit;
    use crate::prelude::*;
    use crate::search::SortMode;

    #[test]
    fn rwkv_minimum_settings_preserve_deck_metadata() -> Result<()> {
        let mut deck = Deck::new_normal();
        deck.common.other = br#"{"addon":{"keep":true}}"#.to_vec();
        assert!(!deck.rwkv_respect_subdeck_minimums());
        assert_eq!(deck.rwkv_review_minimum(), None);
        deck.set_rwkv_respect_subdeck_minimums(true)?;
        deck.set_rwkv_review_minimum(Some(0))?;
        let temporary = Some(NormalDeckDayLimit { today: 2, limit: 8 });
        deck.set_rwkv_review_minimum_today(temporary)?;

        let legacy: DeckSchema11 = deck.clone().into();
        let restored: Deck =
            serde_json::from_slice::<DeckSchema11>(&serde_json::to_vec(&legacy)?)?.into();
        assert!(restored.rwkv_respect_subdeck_minimums());
        assert_eq!(restored.rwkv_review_minimum(), Some(0));
        assert_eq!(restored.rwkv_review_minimum_today(), temporary);
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&restored.common.other)?["addon"],
            serde_json::json!({"keep": true})
        );
        deck.set_rwkv_respect_subdeck_minimums(false)?;
        assert_eq!(deck.rwkv_review_minimum(), Some(0));
        deck.set_rwkv_review_minimum(None)?;
        deck.set_rwkv_review_minimum_today(None)?;
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&deck.common.other)?,
            serde_json::json!({"addon": {"keep": true}})
        );
        Ok(())
    }

    #[test]
    fn rwkv_reviews_studied_today_ignores_review_limit_extensions() -> Result<()> {
        const TODAY: u32 = 100;
        let mut deck = Deck::new_normal();
        deck.common.other = br#"{"addon":{"keep":true}}"#.to_vec();
        deck.common.last_day_studied = TODAY;
        deck.common.review_studied = 3;
        // Custom study: +50, then -10, as `extend_limits` applies them.
        for delta in [50, -10] {
            deck.common.review_studied -= delta;
            super::record_rwkv_review_limit_extension(&mut deck.common, TODAY, delta);
        }
        assert_eq!(deck.common.review_studied, -37);
        assert_eq!(deck.rwkv_reviews_studied_today(TODAY), 3);

        // Survives the legacy JSON used by sync.
        let legacy: DeckSchema11 = deck.clone().into();
        let restored: Deck =
            serde_json::from_slice::<DeckSchema11>(&serde_json::to_vec(&legacy)?)?.into();
        assert_eq!(restored.rwkv_reviews_studied_today(TODAY), 3);
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&restored.common.other)?["addon"],
            serde_json::json!({"keep": true})
        );

        // Yesterday's record does not apply to a new day.
        deck.common.last_day_studied = TODAY + 1;
        deck.common.review_studied = 2;
        assert_eq!(deck.rwkv_reviews_studied_today(TODAY + 1), 2);
        super::record_rwkv_review_limit_extension(&mut deck.common, TODAY + 1, 5);
        deck.common.review_studied -= 5;
        assert_eq!(deck.rwkv_reviews_studied_today(TODAY + 1), 2);

        // An unrecorded increase (another client) counts as no reviews.
        let mut other_client = Deck::new_normal();
        other_client.common.last_day_studied = TODAY;
        other_client.common.review_studied = -9_939;
        assert_eq!(other_client.rwkv_reviews_studied_today(TODAY), 0);
        Ok(())
    }

    fn sorted_names(col: &Collection) -> Vec<String> {
        col.storage
            .get_all_deck_names()
            .unwrap()
            .into_iter()
            .map(|d| d.1)
            .collect()
    }

    #[test]
    fn adding_updating() -> Result<()> {
        let mut col = Collection::new();

        let deck1 = col.get_or_create_normal_deck("foo")?;
        let deck2 = col.get_or_create_normal_deck("FOO")?;
        assert_eq!(deck1.id, deck2.id);
        assert_eq!(sorted_names(&col), vec!["Default", "foo"]);

        // missing parents should be automatically created, and case should match
        // existing parents
        let _deck3 = col.get_or_create_normal_deck("FOO::BAR::BAZ")?;
        assert_eq!(
            sorted_names(&col),
            vec!["Default", "foo", "foo::BAR", "foo::BAR::BAZ"]
        );

        Ok(())
    }

    #[test]
    fn renaming() -> Result<()> {
        let mut col = Collection::new();

        let _ = col.get_or_create_normal_deck("foo::bar::baz")?;
        let mut top_deck = col.get_or_create_normal_deck("foo")?;
        top_deck.name = NativeDeckName::from_native_str("other");
        col.add_or_update_deck(&mut top_deck)?;
        assert_eq!(
            sorted_names(&col),
            vec!["Default", "other", "other::bar", "other::bar::baz"]
        );

        // should do the right thing in the middle of the tree as well
        let mut middle = col.get_or_create_normal_deck("other::bar")?;
        middle.name = NativeDeckName::from_native_str("quux\x1ffoo");
        col.add_or_update_deck(&mut middle)?;
        assert_eq!(
            sorted_names(&col),
            vec!["Default", "other", "quux", "quux::foo", "quux::foo::baz"]
        );

        // add another child
        let _ = col.get_or_create_normal_deck("quux::foo::baz2");

        // quux::foo -> quux::foo::baz::four
        // means quux::foo::baz2 should be quux::foo::baz::four::baz2
        // and a new quux::foo should have been created
        middle.name = NativeDeckName::from_native_str("quux\x1ffoo\x1fbaz\x1ffour");
        col.add_or_update_deck(&mut middle)?;
        assert_eq!(
            sorted_names(&col),
            vec![
                "Default",
                "other",
                "quux",
                "quux::foo",
                "quux::foo::baz",
                "quux::foo::baz::four",
                "quux::foo::baz::four::baz",
                "quux::foo::baz::four::baz2"
            ]
        );

        // should handle name conflicts
        middle.name = NativeDeckName::from_native_str("other");
        col.add_or_update_deck(&mut middle)?;
        assert_eq!(middle.name.as_native_str(), "other+");

        // public function takes human name
        col.rename_deck(middle.id, "one::two")?;
        assert_eq!(
            sorted_names(&col),
            vec![
                "Default",
                "one",
                "one::two",
                "one::two::baz",
                "one::two::baz2",
                "other",
                "quux",
                "quux::foo",
                "quux::foo::baz",
            ]
        );

        Ok(())
    }

    #[test]
    fn default() -> Result<()> {
        // deleting the default deck will remove cards, but bring the deck back
        // as a top level deck
        let mut col = Collection::new();

        let mut default = col.get_or_create_normal_deck("default")?;
        default.name = NativeDeckName::from_native_str("one\x1ftwo");
        col.add_or_update_deck(&mut default)?;

        // create a non-default deck confusingly named "default"
        let _fake_default = col.get_or_create_normal_deck("default")?;

        // add a card to the real default
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note = nt.new_note();
        col.add_note(&mut note, default.id)?;
        assert_ne!(col.search_cards("", SortMode::NoOrder)?, vec![]);

        // add a subdeck
        let _ = col.get_or_create_normal_deck("one::two::three")?;

        // delete top level
        let top = col.get_or_create_normal_deck("one")?;
        col.remove_decks_and_child_decks(&[top.id])?;

        // should have come back as "Default+" due to conflict
        assert_eq!(sorted_names(&col), vec!["default", "Default+"]);

        // and the cards it contained should have been removed
        assert_eq!(col.search_cards("", SortMode::NoOrder)?, vec![]);

        Ok(())
    }
}
