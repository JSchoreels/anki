// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Evaluate FSRS parameters on held-out reviews or chronological folds.

use fsrs::compute_parameters;
use fsrs::evaluate_with_time_series_splits;
use fsrs::ComputeParametersInput;
use fsrs::ComputeParametersVersion;
use fsrs::FSRSItem;
use fsrs::ModelEvaluation;
use fsrs::FSRS;
use itertools::Itertools;

use super::compact::compact_fsrs_items_for_training;
use super::fsrs_items_for_training;
use super::include_same_day_training_entries;
use super::model_version_for_params;
use super::scheduling_penalties_enabled;
use super::time_series_split_ranges;
use super::ComputeParamsProgress;
use super::Params;
use super::TrainingItemsForFsrs;
use crate::prelude::*;
use crate::revlog::RevlogEntry;
use crate::scheduler::fsrs::legacy_fsrs_params;
use crate::search::SortMode;

pub(super) fn training_search<'a>(
    search: &'a str,
    search_for_training: Option<&'a str>,
) -> &'a str {
    match search_for_training.map(str::trim) {
        Some(non_empty) if !non_empty.is_empty() => non_empty,
        _ => search,
    }
}

pub(super) fn uses_external_evaluation(training_search: &str, evaluation_search: &str) -> bool {
    training_search != evaluation_search
}

fn time_series_split_items(
    sorted_items: TrainingItemsForFsrs,
    n_splits: usize,
) -> Vec<(TrainingItemsForFsrs, TrainingItemsForFsrs)> {
    time_series_split_ranges(sorted_items.items.len(), n_splits)
        .map(|test| {
            (
                sorted_items.slice(0, test.start),
                sorted_items.slice(test.start, test.end),
            )
        })
        .collect()
}

fn evaluate_with_time_series_splits_for_targets<F>(
    ComputeParametersInput {
        training_config,
        train_set,
        card_ids,
        enable_short_term,
        enable_sched_penalties,
        model_version,
        num_relearning_steps,
        ..
    }: ComputeParametersInput,
    include_target: impl Fn(&FSRSItem) -> bool,
    mut progress: F,
) -> Result<ModelEvaluation>
where
    F: FnMut(fsrs::ItemProgress) -> bool,
{
    if train_set.is_empty() {
        return Err(fsrs::FSRSError::NotEnoughData.into());
    }
    let splits = time_series_split_items(
        TrainingItemsForFsrs {
            items: train_set,
            card_ids,
            revlog_ids: None,
        },
        5,
    );
    if splits.is_empty() {
        return Err(fsrs::FSRSError::NotEnoughData.into());
    }
    let mut progress_info = fsrs::ItemProgress {
        current: 0,
        total: splits.len(),
    };
    let mut total_eval_items = 0usize;
    let mut weighted_log_loss = 0.0f64;
    let mut weighted_rmse_bins = 0.0f64;

    for (train_items, test_items) in splits {
        let parameters = compute_parameters(ComputeParametersInput {
            training_config,
            train_set: train_items.items,
            card_ids: train_items.card_ids,
            progress: None,
            enable_short_term,
            enable_sched_penalties,
            model_version,
            num_relearning_steps,
        })?;
        let eval_items = test_items
            .items
            .into_iter()
            .filter(|item| include_target(item))
            .collect_vec();
        if !eval_items.is_empty() {
            let fold_eval = FSRS::new(&parameters)?.evaluate(eval_items.clone(), |_| true)?;
            let fold_size = eval_items.len() as f64;
            weighted_log_loss += fold_eval.log_loss as f64 * fold_size;
            weighted_rmse_bins += fold_eval.rmse_bins as f64 * fold_size;
            total_eval_items += eval_items.len();
        }

        progress_info.current += 1;
        if !progress(progress_info) {
            return Err(fsrs::FSRSError::Interrupted.into());
        }
    }

    if total_eval_items == 0 {
        return Err(fsrs::FSRSError::NotEnoughData.into());
    }

    Ok(ModelEvaluation {
        log_loss: (weighted_log_loss / total_eval_items as f64) as f32,
        rmse_bins: (weighted_rmse_bins / total_eval_items as f64) as f32,
    })
}

pub(super) fn evaluate_from_training_to_external_targets(
    ComputeParametersInput {
        training_config,
        train_set,
        card_ids,
        enable_short_term,
        enable_sched_penalties,
        model_version,
        num_relearning_steps,
        ..
    }: ComputeParametersInput,
    evaluation_set: Vec<FSRSItem>,
) -> Result<ModelEvaluation> {
    if train_set.is_empty() || evaluation_set.is_empty() {
        return Err(fsrs::FSRSError::NotEnoughData.into());
    }
    let parameters = compute_parameters(ComputeParametersInput {
        training_config,
        train_set,
        card_ids,
        progress: None,
        enable_short_term,
        enable_sched_penalties,
        model_version,
        num_relearning_steps,
    })?;
    Ok(FSRS::new(&parameters)?.evaluate(evaluation_set, |_| true)?)
}

impl Collection {
    #[allow(clippy::too_many_arguments)]
    pub fn evaluate_params(
        &mut self,
        search: &str,
        search_for_training: Option<&str>,
        ignore_revlogs_before: TimestampMillis,
        num_of_relearning_steps: usize,
        model_version: ComputeParametersVersion,
        include_same_day_reviews: Option<bool>,
        include_same_day_reviews_for_training: Option<bool>,
        enable_scheduling_penalties: Option<bool>,
    ) -> Result<ModelEvaluation> {
        let enable_scheduling_penalties =
            scheduling_penalties_enabled(model_version, enable_scheduling_penalties);
        let timing = self.timing_today()?;
        let training_search = training_search(search, search_for_training);
        let training_revlogs = self.revlog_for_srs(training_search)?;
        let evaluation_revlogs = if training_search == search {
            training_revlogs.clone()
        } else {
            self.revlog_for_srs(search)?
        };
        let include_same_day_reviews_for_training =
            include_same_day_training_entries(model_version, include_same_day_reviews_for_training);
        let include_same_day_reviews =
            include_same_day_training_entries(model_version, include_same_day_reviews);
        let training_items = fsrs_items_for_training(
            training_revlogs,
            timing.next_day_at,
            ignore_revlogs_before,
            include_same_day_reviews_for_training,
        );
        let evaluation_base_items = fsrs_items_for_training(
            evaluation_revlogs,
            timing.next_day_at,
            ignore_revlogs_before,
            include_same_day_reviews,
        );
        let evaluation_items = if include_same_day_reviews {
            evaluation_base_items
        } else {
            evaluation_base_items.filter_non_same_day_evaluation_targets()
        };
        let target_counts = evaluation_items.target_counts();
        let mut anki_progress = self.new_progress_handler::<ComputeParamsProgress>();
        anki_progress.state.reviews = target_counts.total_targets as u32;
        anki_progress.state.long_term_reviews = target_counts.long_term_targets as u32;
        anki_progress.state.short_term_reviews = target_counts.short_term_targets as u32;
        // Ensure UI receives review counts even in paths that don't emit per-fold
        // progress.
        let _ = anki_progress.update(false, |_| {});

        let eval = if uses_external_evaluation(training_search, search) {
            evaluate_from_training_to_external_targets(
                ComputeParametersInput {
                    training_config: None,
                    train_set: training_items.items,
                    card_ids: training_items.card_ids,
                    progress: None,
                    enable_short_term: true,
                    enable_sched_penalties: enable_scheduling_penalties,
                    model_version,
                    num_relearning_steps: Some(num_of_relearning_steps),
                },
                evaluation_items.items,
            )?
        } else if include_same_day_reviews == include_same_day_reviews_for_training {
            evaluate_with_time_series_splits(
                ComputeParametersInput {
                    training_config: None,
                    train_set: evaluation_items.items,
                    card_ids: evaluation_items.card_ids,
                    progress: None,
                    enable_short_term: true,
                    enable_sched_penalties: enable_scheduling_penalties,
                    model_version,
                    num_relearning_steps: Some(num_of_relearning_steps),
                },
                |ip| {
                    anki_progress
                        .update(false, |p| {
                            p.total_iterations = ip.total as u32;
                            p.current_iteration = ip.current as u32;
                        })
                        .is_ok()
                },
            )?
        } else {
            evaluate_with_time_series_splits_for_targets(
                ComputeParametersInput {
                    training_config: None,
                    train_set: training_items.items,
                    card_ids: training_items.card_ids,
                    progress: None,
                    enable_short_term: true,
                    enable_sched_penalties: enable_scheduling_penalties,
                    model_version,
                    num_relearning_steps: Some(num_of_relearning_steps),
                },
                |item| {
                    include_same_day_reviews
                        || item
                            .reviews
                            .last()
                            .is_some_and(|review| review.delta_t >= 1.0)
                },
                |ip| {
                    anki_progress
                        .update(false, |p| {
                            p.total_iterations = ip.total as u32;
                            p.current_iteration = ip.current as u32;
                        })
                        .is_ok()
                },
            )?
        };
        Ok(eval)
    }

    pub fn evaluate_params_legacy(
        &mut self,
        params: &Params,
        search: &str,
        ignore_revlogs_before: TimestampMillis,
        include_same_day_reviews: Option<bool>,
    ) -> Result<ModelEvaluation> {
        let timing = self.timing_today()?;
        let mut anki_progress = self.new_progress_handler::<ComputeParamsProgress>();
        let guard = self.search_cards_into_table(search, SortMode::NoOrder)?;
        let revlogs: Vec<RevlogEntry> = guard
            .col
            .storage
            .get_revlog_entries_for_searched_cards_in_card_order()?;
        let model_version = model_version_for_params(params);
        let include_same_day_reviews =
            include_same_day_training_entries(model_version, include_same_day_reviews);
        let items = compact_fsrs_items_for_training(
            revlogs,
            timing.next_day_at,
            ignore_revlogs_before,
            include_same_day_reviews,
        )?;
        let items = if include_same_day_reviews {
            items
        } else {
            items.without_same_day_targets()
        };
        let target_counts = items.target_counts();
        anki_progress.state.reviews = target_counts.total_targets as u32;
        anki_progress.state.long_term_reviews = target_counts.long_term_targets as u32;
        anki_progress.state.short_term_reviews = target_counts.short_term_targets as u32;
        let fsrs = FSRS::new(legacy_fsrs_params(params))?;
        Ok(fsrs.evaluate_from_card_prefixes(&items.prefixes, |ip| {
            anki_progress
                .update(false, |p| {
                    p.total_iterations = ip.total as u32;
                    p.current_iteration = ip.current as u32;
                })
                .is_ok()
        })?)
    }
}
