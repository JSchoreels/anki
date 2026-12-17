// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use anki_i18n::I18n;
use anki_proto::collection::progress::Value;
use anki_proto::collection::OpenCollectionRequest;

use super::*;
use crate::services::BackendCollectionService;
use crate::services::BackendSchedulerService;

fn calibration_test_backend() -> Result<(Backend, tempfile::TempDir)> {
    let dir = tempfile::tempdir()?;
    let backend = Backend::new(I18n::template_only(), false);
    backend.open_collection(OpenCollectionRequest {
        collection_path: dir.path().join("collection.anki2").to_str().unwrap().into(),
        media_folder_path: dir.path().join("media").to_str().unwrap().into(),
        media_db_path: dir.path().join("media.db").to_str().unwrap().into(),
    })?;
    Ok((backend, dir))
}

#[test]
fn calibration_rebuild_reports_only_presets_assigned_to_decks() -> Result<()> {
    let (backend, _dir) = calibration_test_backend()?;
    backend.with_col(|col| {
        let first = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        let mut second = first.clone();
        second.id = DeckConfigId(0);
        second.name = "Second preset".into();
        col.add_or_update_deck_config(&mut second)?;
        let mut deck = col.get_or_create_normal_deck("Second deck")?;
        deck.normal_mut().unwrap().config_id = second.id.0;
        col.add_or_update_deck(&mut deck)?;
        let mut unused = first;
        unused.id = DeckConfigId(0);
        unused.name = "Unused preset".into();
        col.add_or_update_deck_config(&mut unused)?;
        Ok(())
    })?;

    let _ = backend.rebuild_fsrs_review_retrievability_cache()?;
    let Some(Value::ComputeParams(progress)) = backend.latest_progress()?.value else {
        panic!("expected calibration progress");
    };
    assert_eq!((progress.current_preset, progress.total_presets), (2, 2));
    Ok(())
}

#[test]
fn single_calibration_and_fsrs6_comparison_report_one_preset() -> Result<()> {
    let (backend, _dir) = calibration_test_backend()?;

    let _ = backend.compute_fsrs_review_retrievability_calibration(Default::default())?;
    let Some(Value::ComputeParams(progress)) = backend.latest_progress()?.value else {
        panic!("expected calibration progress");
    };
    assert_eq!((progress.current_preset, progress.total_presets), (1, 1));

    let _ = backend.compute_fsrs_six_comparison(scheduler::ComputeFsrs6ComparisonRequest {
        params: fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec(),
        include_validation_folds: true,
        ..Default::default()
    })?;
    let Some(Value::ComputeParams(progress)) = backend.latest_progress()?.value else {
        panic!("expected FSRS6 comparison progress");
    };
    assert_eq!((progress.current_preset, progress.total_presets), (1, 1));
    Ok(())
}

#[test]
fn new_preset_resets_progress_and_honors_cancellation() -> Result<()> {
    let backend = Backend::new(I18n::template_only(), false);
    let mut progress = backend.new_progress_handler();
    start_fsrs_calibration_preset(&mut progress, 1, 2)?;
    progress.update(false, |p| {
        p.current_iteration = 4000;
        p.total_iterations = 5000;
        p.reviews = 80;
        p.long_term_reviews = 60;
        p.short_term_reviews = 20;
    })?;

    start_fsrs_calibration_preset(&mut progress, 2, 2)?;
    let Some(Value::ComputeParams(current)) = backend.latest_progress()?.value else {
        panic!("expected calibration progress");
    };
    assert_eq!((current.current_preset, current.total_presets), (2, 2));
    assert_eq!((current.current, current.total), (0, 0));
    assert_eq!(current.reviews, 0);
    assert_eq!(current.long_term_reviews, 0);
    assert_eq!(current.short_term_reviews, 0);

    backend.set_wants_abort()?;
    assert!(matches!(
        start_fsrs_calibration_preset(&mut progress, 2, 2),
        Err(AnkiError::Interrupted)
    ));
    Ok(())
}
