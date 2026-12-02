// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashMap;

use anki_proto::import_export::campaign_review_counts::Group;
use anki_proto::import_export::CampaignNotetypeSelection;
use anki_proto::import_export::CampaignReviewCounts;
use anki_proto::import_export::ExportCampaignPackageRequest;
use serde_json::Map;
use serde_json::Value;

use super::gather::ExchangeData;
use crate::notes::field_checksum;
use crate::prelude::*;
use crate::text::strip_html_preserving_media_filenames;

fn sharing_key(id: Option<i64>, name: &str) -> String {
    match id {
        Some(id) => format!("id:{id}:{name}"),
        None => format!("name:{name}"),
    }
}

/// Replace user-written deck text. Each name component becomes `Deck <id>` of
/// the deck at that level, so the hierarchy survives without the names.
fn anonymize_decks(decks: &mut [Deck]) -> Result<()> {
    let ids: HashMap<String, DeckId> = decks
        .iter()
        .map(|d| (d.name.as_native_str().to_owned(), d.id))
        .collect();
    for deck in decks {
        let mut prefix = String::new();
        let mut components = Vec::new();
        for (level, component) in deck.name.components().enumerate() {
            if level > 0 {
                prefix.push('\x1f');
            }
            prefix.push_str(component);
            components.push(match ids.get(&prefix) {
                Some(id) => format!("Deck {}", id.0),
                None => format!("Deck {}-{level}", deck.id.0),
            });
        }
        deck.name = NativeDeckName::from_native_str(components.join("\x1f"));
        let respect_subdeck_minimums = deck.rwkv_respect_subdeck_minimums();
        deck.common.other.clear();
        deck.set_rwkv_respect_subdeck_minimums(respect_subdeck_minimums)?;
        match &mut deck.kind {
            DeckKind::Normal(normal) => normal.description.clear(),
            DeckKind::Filtered(filtered) => {
                for term in &mut filtered.search_terms {
                    term.search.clear();
                }
            }
        }
    }
    Ok(())
}

/// Keep only the scheduling flags read straight from a preset's `other` JSON.
/// The fork fields also stored there are restored into `inner` on load and
/// written back on save, so they need no copy here.
fn preset_scheduling_other(other: &[u8]) -> Vec<u8> {
    let Ok(Value::Object(source)) = serde_json::from_slice(other) else {
        return vec![];
    };
    let mut kept: Map<String, Value> = [
        "fsrs7IncludeSameDayOptimize",
        "fsrs7IncludeSameDayEvaluate",
        "fsrs7EnableSchedulingPenalties",
    ]
    .into_iter()
    .filter_map(|key| {
        Some((
            key.into(),
            source.get(key).filter(|v| v.is_boolean())?.clone(),
        ))
    })
    .collect();
    let options: Map<String, Value> = ["intraday_learning_mix", "intraday_learning_before_reviews"]
        .into_iter()
        .filter_map(|key| {
            let value = source.get("jschoreels.deckoptions")?.get(key)?;
            (value.is_number() || value.is_boolean()).then(|| (key.into(), value.clone()))
        })
        .collect();
    if !options.is_empty() {
        kept.insert("jschoreels.deckoptions".into(), options.into());
    }
    if kept.is_empty() {
        vec![]
    } else {
        serde_json::to_vec(&kept).unwrap_or_default()
    }
}

// Filtered study does not change a card's home deck.
const CAMPAIGN_CARDS: &str = "select c.id as cid, c.nid, n.mid,
    case when c.odid != 0 then c.odid else c.did end as home_deck_id
    from cards c join notes n on n.id = c.nid";

impl Collection {
    pub(super) fn campaign_review_counts(&self) -> Result<CampaignReviewCounts> {
        // The campaign counts graded answers. Scheduling-only entries travel
        // with the matching card's history but do not count as reviews.
        let groups = self
            .storage
            .db
            .prepare(&format!(
                "select home_deck_id, mid, count(*) from ({CAMPAIGN_CARDS}) c
             join revlog r on r.cid = c.cid
             where r.ease between 1 and 4 and r.type in (0,1,2,3)
             group by home_deck_id, mid"
            ))?
            .query_map([], |row| {
                Ok(Group {
                    home_deck_id: row.get(0)?,
                    notetype_id: row.get(1)?,
                    reviews: row.get(2)?,
                })
            })?
            .collect::<rusqlite::Result<_>>()?;
        Ok(CampaignReviewCounts { groups })
    }

    /// Build a fresh database so excluded text cannot survive in sort caches,
    /// unused SQLite pages, or unrelated profile/add-on configuration.
    pub(super) fn write_campaign_package(
        &mut self,
        request: ExportCampaignPackageRequest,
    ) -> Result<()> {
        let directory = tempfile::tempdir()?;
        let mut snapshot = Self::new_minimal(directory.path().join("collection.anki2"))?;
        // The snapshot is discarded if the export fails, so it needs no
        // crash safety. Skipping it roughly halves the time the export holds
        // the user's collection.
        snapshot
            .storage
            .db
            .pragma_update(None, "journal_mode", "memory")?;
        snapshot
            .storage
            .db
            .pragma_update(None, "synchronous", "off")?;
        let choices: HashMap<_, _> = request
            .selections
            .into_iter()
            .map(|s| (NotetypeId(s.notetype_id), s))
            .collect();
        self.storage.with_searched_cards_table(false, || {
            self.storage.db.execute(
                &format!("insert into search_cids select cid from ({CAMPAIGN_CARDS})
                    where home_deck_id in (select value from json_each(?1))
                    and mid in (select value from json_each(?2))"),
                [
                    serde_json::to_string(&request.home_deck_ids)?,
                    serde_json::to_string(&choices.keys().map(|id| id.0).collect::<Vec<_>>())?,
                ],
            )?;
            self.storage.with_searched_notes_table(|| {
                self.storage.db.execute(
                    "insert into search_nids select distinct nid from cards where id in search_cids",
                    [],
                )?;
                self.copy_campaign_selection(&mut snapshot, &choices)
            })
        })?;
        snapshot.set_creation_stamp(self.storage.creation_stamp()?)?;
        snapshot.set_creation_utc_offset(self.get_creation_utc_offset())?;
        snapshot.set_config("donationCampaignCollectionId", &request.collection_id)?;
        snapshot.export_colpkg(request.out_path, false, false)
    }

    fn copy_campaign_selection(
        &self,
        snapshot: &mut Collection,
        choices: &HashMap<NotetypeId, CampaignNotetypeSelection>,
    ) -> Result<()> {
        let mut fields_by_type = HashMap::new();
        let mut notetypes = self.storage.get_notetypes_for_search_notes()?;
        for nt in &mut notetypes {
            let choice = choices.get(&nt.id).or_not_found(nt.id)?;
            let fields: Vec<bool> = nt
                .fields
                .iter()
                .map(|f| choice.fields.contains(&sharing_key(f.config.id, &f.name)))
                .collect();
            for field in &mut nt.fields {
                field.config.description.clear();
                // Add-ons keep their own data here, such as local paths.
                field.config.other.clear();
            }
            fields_by_type.insert(nt.id, (nt.config.sort_field_idx as usize, fields));
            let mut has_template = false;
            for template in &mut nt.templates {
                if choice
                    .templates
                    .contains(&sharing_key(template.config.id, &template.name))
                {
                    has_template = true;
                    template.config.other.clear();
                } else {
                    template.config = Default::default();
                }
            }
            if !has_template {
                nt.config.css.clear();
                nt.config.latex_pre.clear();
                nt.config.latex_post.clear();
            }
            nt.config.other.clear();
        }
        let mut decks = self.gather_decks(true, false)?;
        anonymize_decks(&mut decks)?;
        let mut deck_configs = self.gather_deck_configs(&decks, true)?;
        for config in &mut deck_configs {
            config.name = format!("Preset {}", config.id.0);
            // Optimizer searches usually name decks or tags.
            config.inner.param_search.clear();
            config.inner.other = preset_scheduling_other(&config.inner.other);
        }
        let data = ExchangeData {
            notetypes,
            decks,
            deck_configs,
            revlog: self
                .storage
                .get_revlog_entries_for_searched_cards_in_card_order()?,
            ..Default::default()
        };
        snapshot.insert_data(&data)?;
        drop(data);
        snapshot.transact_no_undo(|copy| {
            self.storage.for_each_note_in_search(|mut note| {
                let (sort_idx, selected) = fields_by_type
                    .get(&note.notetype_id)
                    .or_not_found(note.notetype_id)?;
                // A GUID can be any text a CSV import supplied. The note ID is
                // already exported, unique, and stable across donations.
                note.guid = note.id.0.to_string();
                for (index, value) in note.fields_mut().iter_mut().enumerate() {
                    if selected.get(index) != Some(&true) {
                        value.clear();
                    }
                }
                // Stored values were validated when written, so skip the costly
                // prepare_for_update(), but recompute the sort field and
                // checksum as it does: a stale stored cache could still hold
                // the text of a field that is not shared.
                let first = strip_html_preserving_media_filenames(&note.fields()[0]);
                note.checksum = Some(field_checksum(&first));
                note.sort_field = Some(
                    strip_html_preserving_media_filenames(
                        note.fields()
                            .get(*sort_idx)
                            .map(AsRef::as_ref)
                            .unwrap_or(""),
                    )
                    .into(),
                );
                note.tags.clear();
                copy.storage.add_or_update_note(&note)
            })?;
            self.storage.for_each_card_in_search(|mut card| {
                self.storage.populate_rwkv_history_reset(&mut card)?;
                card.custom_data.clear();
                copy.storage.add_or_update_card(&card)
            })
        })
    }
}

#[cfg(test)]
mod tests {
    use std::fs::File;

    use anki_proto::import_export::CampaignNotetypeSelection;
    use zip::ZipArchive;

    use super::*;
    use crate::collection::CollectionBuilder;
    use crate::revlog::RevlogEntry;

    #[test]
    fn campaign_writes_only_selected_content_and_preserves_review_history() -> Result<()> {
        let mut source = Collection::new();
        let mut nt = source.basic_notetype();
        nt.templates[0].config.q_format = "private-layout-8672 {{Front}}".into();
        nt.templates[0].config.a_format_browser = "private-browser-8672".into();
        nt.config.css = "/* private-style-8672 */".into();
        // The kept field is the sort field, the cleared one feeds the checksum.
        nt.config.sort_field_idx = 1;
        source.update_notetype(&mut nt, false)?;
        let note = NoteAdder::new(&nt)
            .fields(&["private-sort-field-8672", "shared definition"])
            .add(&mut source);
        let card = source.storage.all_cards_of_note(note.id)?.remove(0);
        let review = RevlogEntry {
            id: RevlogId(123456),
            cid: card.id,
            button_chosen: 3,
            ..Default::default()
        };
        source.storage.add_revlog_entry(&review, false)?;
        let dir = tempfile::tempdir()?;
        let package = dir.path().join("campaign.colpkg");
        let field = &nt.fields[1];
        source.write_campaign_package(ExportCampaignPackageRequest {
            out_path: package.to_str().unwrap().into(),
            collection_id: "test-donor".into(),
            home_deck_ids: vec![card.original_or_current_deck_id().0],
            selections: vec![CampaignNotetypeSelection {
                notetype_id: nt.id.0,
                fields: vec![sharing_key(field.config.id, &field.name)],
                templates: vec![],
            }],
        })?;
        let mut archive = ZipArchive::new(File::open(package)?)?;
        let bytes = zstd::decode_all(archive.by_name("collection.anki21b")?)?;
        for marker in [
            "private-sort-field-8672",
            "private-layout-8672",
            "private-browser-8672",
            "private-style-8672",
        ] {
            assert!(
                !bytes.windows(marker.len()).any(|w| w == marker.as_bytes()),
                "{marker}"
            );
        }
        let db = dir.path().join("copy.anki2");
        std::fs::write(&db, bytes)?;
        let copy = CollectionBuilder::new(db).build()?;
        assert_eq!(
            copy.storage.get_note(note.id)?.unwrap().fields(),
            &["", "shared definition"]
        );
        let copied_note = copy.storage.get_note(note.id)?.unwrap();
        assert_eq!(copied_note.sort_field.as_deref(), Some("shared definition"));
        assert_eq!(copied_note.checksum, Some(field_checksum("")));
        assert_eq!(copy.storage.all_cards_of_note(note.id)?, [card]);
        assert_eq!(
            copy.storage.get_all_revlog_entries_in_card_order()?,
            [review]
        );
        assert_eq!(source.storage.get_note(note.id)?.unwrap(), note);
        assert_eq!(source.get_notetype(nt.id)?.unwrap().templates, nt.templates);
        Ok(())
    }

    #[test]
    fn campaign_strips_user_text_but_keeps_deck_structure_and_presets() -> Result<()> {
        let mut source = Collection::new();
        let mut nt = source.basic_notetype();
        nt.fields[1].config.description = "private-description-8672".into();
        source.update_notetype(&mut nt, false)?;
        let mut excluded = source.basic_notetype();
        excluded.id = NotetypeId(0);
        excluded.name = "private-notetype-8672".into();
        excluded.fields[0].name = "private-fieldname-8672".into();
        excluded.templates[0].name = "private-template-8672".into();
        excluded.templates[0].config.q_format = "{{private-fieldname-8672}}".into();
        source.add_notetype(&mut excluded, false)?;

        let mut preset = DeckConfig {
            name: "private-preset-8672".into(),
            ..Default::default()
        };
        preset.inner.desired_retention = 0.83;
        preset.inner.new_per_day = 7;
        preset.inner.param_search = "private-paramsearch-8672".into();
        preset.inner.other = serde_json::to_vec(&serde_json::json!({
            "jschoreels.deckoptions": {"intraday_learning_mix": 1},
            "fsrsEvaluationSearch": "private-evalsearch-8672",
        }))?;
        source.add_or_update_deck_config(&mut preset)?;
        let preset = source.storage.get_deck_config(preset.id)?.unwrap();
        let mut child =
            source.get_or_create_normal_deck("private-parent-8672::private-child-8672")?;
        child.normal_mut()?.config_id = preset.id.0;
        child.normal_mut()?.description = "private-deckdesc-8672".into();
        child.set_rwkv_respect_subdeck_minimums(true)?;
        source.update_deck(&mut child)?;
        let parent = source.get_or_create_normal_deck("private-parent-8672")?;
        let mut filtered = Deck::new_filtered();
        filtered.name = NativeDeckName::from_human_name("private-filtered-8672");
        filtered.filtered_mut()?.search_terms[0].search = "private-search-8672".into();
        source.add_deck(&mut filtered)?;

        let mut note = NoteAdder::new(&nt)
            .fields(&["front", "back"])
            .deck(child.id)
            .add(&mut source);
        note.tags = vec!["private-tag-8672".into()];
        source.update_note(&mut note)?;
        let mut card = source.storage.all_cards_of_note(note.id)?.remove(0);
        card.original_deck_id = child.id;
        card.deck_id = filtered.id;
        card.custom_data = r#"{"x":"private-custom-8672"}"#.into();
        source.storage.update_card(&card)?;

        let dir = tempfile::tempdir()?;
        let package = dir.path().join("campaign.colpkg");
        source.write_campaign_package(ExportCampaignPackageRequest {
            out_path: package.to_str().unwrap().into(),
            collection_id: "test-donor".into(),
            home_deck_ids: vec![card.original_or_current_deck_id().0],
            selections: vec![CampaignNotetypeSelection {
                notetype_id: nt.id.0,
                fields: nt
                    .fields
                    .iter()
                    .map(|f| sharing_key(f.config.id, &f.name))
                    .collect(),
                templates: vec![],
            }],
        })?;
        let mut archive = ZipArchive::new(File::open(package)?)?;
        let bytes = zstd::decode_all(archive.by_name("collection.anki21b")?)?;
        for marker in [
            "private-description-8672",
            "private-notetype-8672",
            "private-fieldname-8672",
            "private-template-8672",
            "private-preset-8672",
            "private-paramsearch-8672",
            "private-evalsearch-8672",
            "private-parent-8672",
            "private-child-8672",
            "private-deckdesc-8672",
            "private-filtered-8672",
            "private-search-8672",
            "private-tag-8672",
            "private-custom-8672",
        ] {
            assert!(
                !bytes.windows(marker.len()).any(|w| w == marker.as_bytes()),
                "{marker}"
            );
        }
        let db = dir.path().join("copy.anki2");
        std::fs::write(&db, bytes)?;
        let mut copy = CollectionBuilder::new(db).build()?;

        let copied_child = copy.storage.get_deck(child.id)?.unwrap();
        assert_eq!(
            copied_child.human_name(),
            format!("Deck {}::Deck {}", parent.id.0, child.id.0)
        );
        assert_eq!(copied_child.config_id(), Some(preset.id));
        assert!(copied_child.rwkv_respect_subdeck_minimums());
        let copied_filtered = copy.storage.get_deck(filtered.id)?.unwrap();
        let terms = &copied_filtered.filtered()?.search_terms;
        assert_eq!(terms.len(), 2);
        assert_eq!(terms[0].limit, 100);
        assert!(terms.iter().all(|t| t.search.is_empty()));

        let copied_preset = copy.storage.get_deck_config(preset.id)?.unwrap();
        assert_eq!(copied_preset.name, format!("Preset {}", preset.id.0));
        assert_eq!(
            copied_preset.intraday_learning_mix(),
            preset.intraday_learning_mix()
        );
        assert_ne!(
            preset.intraday_learning_mix(),
            crate::deckconfig::ReviewMix::MixWithReviews
        );
        assert_eq!(
            copied_preset.inner,
            crate::deckconfig::DeckConfigInner {
                param_search: String::new(),
                other: copied_preset.inner.other.clone(),
                ..preset.inner.clone()
            }
        );

        assert!(copy.get_notetype(excluded.id)?.is_none());
        let copied_nt = copy.get_notetype(nt.id)?.unwrap();
        assert_eq!(copied_nt.name, nt.name);
        assert_eq!(copied_nt.fields[1].name, nt.fields[1].name);
        let copied_note = copy.storage.get_note(note.id)?.unwrap();
        assert!(copied_note.tags.is_empty());
        assert_eq!(copied_note.fields(), note.fields());
        let stored = source.storage.get_note(note.id)?.unwrap();
        assert_eq!(copied_note.sort_field, stored.sort_field);
        assert_eq!(copied_note.checksum, stored.checksum);
        card.custom_data.clear();
        assert_eq!(copy.storage.all_cards_of_note(note.id)?, [card]);
        assert_eq!(source.storage.get_note(note.id)?.unwrap(), note);
        Ok(())
    }

    #[test]
    fn campaign_replaces_guid_and_recomputes_stale_sort_field_and_checksum() -> Result<()> {
        let mut source = Collection::new();
        let mut nt = source.basic_notetype();
        nt.config.sort_field_idx = 1;
        source.update_notetype(&mut nt, false)?;
        let note = NoteAdder::new(&nt)
            .fields(&["<b>front</b>", "back"])
            .add(&mut source);
        // A CSV import can supply any GUID, and an add-on writing the table
        // directly can leave a stale sort field, even for shared fields.
        let mut stored = source.storage.get_note(note.id)?.unwrap();
        stored.guid = "private-guid-8672".into();
        stored.sort_field = Some("private-stale-sort-8672".into());
        stored.checksum = Some(8672);
        source.storage.update_note(&stored)?;
        let card = source.storage.all_cards_of_note(note.id)?.remove(0);

        let dir = tempfile::tempdir()?;
        let package = dir.path().join("campaign.colpkg");
        source.write_campaign_package(ExportCampaignPackageRequest {
            out_path: package.to_str().unwrap().into(),
            collection_id: "test-donor".into(),
            home_deck_ids: vec![card.original_or_current_deck_id().0],
            selections: vec![CampaignNotetypeSelection {
                notetype_id: nt.id.0,
                fields: nt
                    .fields
                    .iter()
                    .map(|f| sharing_key(f.config.id, &f.name))
                    .collect(),
                templates: vec![],
            }],
        })?;
        let mut archive = ZipArchive::new(File::open(package)?)?;
        let bytes = zstd::decode_all(archive.by_name("collection.anki21b")?)?;
        for marker in ["private-guid-8672", "private-stale-sort-8672"] {
            assert!(
                !bytes.windows(marker.len()).any(|w| w == marker.as_bytes()),
                "{marker}"
            );
        }
        let db = dir.path().join("copy.anki2");
        std::fs::write(&db, bytes)?;
        let copy = CollectionBuilder::new(db).build()?;
        let copied_note = copy.storage.get_note(note.id)?.unwrap();
        assert_eq!(copied_note.guid, note.id.0.to_string());
        assert_eq!(copied_note.fields(), note.fields());
        assert_eq!(copied_note.sort_field.as_deref(), Some("back"));
        assert_eq!(copied_note.checksum, Some(field_checksum("front")));
        Ok(())
    }

    /// Export `selections` from `deck`, returning the raw database bytes and a
    /// collection opened on a copy of them.
    fn export_selection(
        source: &mut Collection,
        deck: DeckId,
        selections: Vec<CampaignNotetypeSelection>,
    ) -> Result<(tempfile::TempDir, Vec<u8>, Collection)> {
        let dir = tempfile::tempdir()?;
        let package = dir.path().join("campaign.colpkg");
        source.write_campaign_package(ExportCampaignPackageRequest {
            out_path: package.to_str().unwrap().into(),
            collection_id: "test-donor".into(),
            home_deck_ids: vec![deck.0],
            selections,
        })?;
        let mut archive = ZipArchive::new(File::open(package)?)?;
        let bytes = zstd::decode_all(archive.by_name("collection.anki21b")?)?;
        let db = dir.path().join("copy.anki2");
        std::fs::write(&db, &bytes)?;
        let copy = CollectionBuilder::new(db).build()?;
        Ok((dir, bytes, copy))
    }

    fn assert_no_markers(bytes: &[u8], markers: &[&str]) {
        for marker in markers {
            assert!(
                !bytes.windows(marker.len()).any(|w| w == marker.as_bytes()),
                "{marker}"
            );
        }
    }

    #[test]
    fn campaign_clears_stale_sort_field_and_checksum_of_excluded_empty_fields() -> Result<()> {
        let mut source = Collection::new();
        let nt = source.basic_notetype();
        assert_eq!(nt.config.sort_field_idx, 0);
        let note = NoteAdder::new(&nt)
            .fields(&["front", "shared back"])
            .add(&mut source);
        // The excluded sort field is already empty, but the cached sort field
        // and checksum still hold older text.
        source.storage.db.execute(
            "update notes set flds = ?, sfld = ?, csum = ? where id = ?",
            rusqlite::params!["\x1fshared back", "private-stale-sort-8672", 12345, note.id],
        )?;
        let card = source.storage.all_cards_of_note(note.id)?.remove(0);
        let back = &nt.fields[1];

        let (_dir, bytes, copy) = export_selection(
            &mut source,
            card.original_or_current_deck_id(),
            vec![CampaignNotetypeSelection {
                notetype_id: nt.id.0,
                fields: vec![sharing_key(back.config.id, &back.name)],
                templates: vec![],
            }],
        )?;

        assert_no_markers(&bytes, &["private-stale-sort-8672"]);
        let copied_note = copy.storage.get_note(note.id)?.unwrap();
        assert_eq!(copied_note.fields(), &["", "shared back"]);
        assert_eq!(copied_note.sort_field.as_deref(), Some(""));
        assert_eq!(copied_note.checksum, Some(field_checksum("")));
        Ok(())
    }

    #[test]
    fn campaign_clears_addon_data_of_shared_fields_and_templates() -> Result<()> {
        let mut source = Collection::new();
        let mut nt = source.basic_notetype();
        nt.fields[1].config.other = br#"{"addon":"private-fieldother-8672"}"#.to_vec();
        nt.templates[0].config.other = br#"{"addon":"private-tmplother-8672"}"#.to_vec();
        source.update_notetype(&mut nt, false)?;
        let stored = source.get_notetype(nt.id)?.unwrap();
        assert_eq!(stored.fields[1].config.other, nt.fields[1].config.other);
        assert_eq!(
            stored.templates[0].config.other,
            nt.templates[0].config.other
        );
        let note = NoteAdder::new(&nt)
            .fields(&["front", "back"])
            .add(&mut source);
        let card = source.storage.all_cards_of_note(note.id)?.remove(0);

        let (_dir, bytes, mut copy) = export_selection(
            &mut source,
            card.original_or_current_deck_id(),
            vec![CampaignNotetypeSelection {
                notetype_id: nt.id.0,
                fields: nt
                    .fields
                    .iter()
                    .map(|f| sharing_key(f.config.id, &f.name))
                    .collect(),
                templates: nt
                    .templates
                    .iter()
                    .map(|t| sharing_key(t.config.id, &t.name))
                    .collect(),
            }],
        )?;

        assert_no_markers(
            &bytes,
            &["private-fieldother-8672", "private-tmplother-8672"],
        );
        let copied_nt = copy.get_notetype(nt.id)?.unwrap();
        assert_eq!(
            copied_nt.templates[0].config.q_format,
            nt.templates[0].config.q_format
        );
        assert_eq!(
            copy.storage.get_note(note.id)?.unwrap().fields(),
            note.fields()
        );
        Ok(())
    }

    #[test]
    fn campaign_drops_card_data_of_unknown_keys_and_wrong_types() -> Result<()> {
        let mut source = Collection::new();
        let nt = source.basic_notetype();
        let note = NoteAdder::new(&nt)
            .fields(&["front", "back"])
            .add(&mut source);
        let card = source.storage.all_cards_of_note(note.id)?.remove(0);
        source.storage.db.execute(
            "update cards set data = ? where id = ?",
            rusqlite::params![
                r#"{"pos":"private-pos-8672","lrt":"private-lrt-8672","s":2.5,"d":5,"dr":true,"decay":"private-decay-8672","x":"private-key-8672"}"#,
                card.id
            ],
        )?;

        let (_dir, bytes, copy) = export_selection(
            &mut source,
            card.original_or_current_deck_id(),
            vec![CampaignNotetypeSelection {
                notetype_id: nt.id.0,
                fields: vec![],
                templates: vec![],
            }],
        )?;

        assert_no_markers(
            &bytes,
            &[
                "private-pos-8672",
                "private-lrt-8672",
                "private-decay-8672",
                "private-key-8672",
            ],
        );
        let copied = copy.storage.get_card(card.id)?.unwrap();
        assert_eq!(copied.original_position, None);
        assert_eq!(copied.last_review_time, None);
        assert_eq!(copied.desired_retention, None);
        assert_eq!(copied.decay, None);
        let memory = copied.memory_state.unwrap();
        assert_eq!((memory.stability, memory.difficulty), (2.5, 5.0));
        let data: String =
            copy.storage
                .db
                .query_row("select data from cards where id = ?", [card.id], |row| {
                    row.get(0)
                })?;
        let data: Value = serde_json::from_str(&data)?;
        let keys: Vec<&String> = data.as_object().unwrap().keys().collect();
        assert!(
            keys.iter()
                .all(|k| ["s", "s_int", "d"].contains(&k.as_str())),
            "{data}"
        );
        Ok(())
    }
}
