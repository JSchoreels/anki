// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Session inputs (SM179): six causal per-review inputs about the study
//! session, for models trained with them (`SM179_INPUTS=session` in the
//! training code, `rwkv/extra_inputs.py`).
//!
//! A model uses them when its first layer (`features2card.0.weight`) takes
//! [`super::CARD_FEATURES`] + [`SESSION_FEATURES`] inputs; its
//! `architecture.json` then says `card_features` 98 and
//! `extra_inputs: "session"`, and its `ModelKind` must say so too. The six
//! columns sit at input indices 24..30, right after the 24 deterministic
//! features; the entity codes and calendar encodings move to 30..98. Models
//! with 92 inputs never see them, and their features are unchanged.
//!
//! Timestamps are show times in Unix milliseconds: the review id minus the
//! revlog `time` (answer duration) for a review that happened, the moment the
//! card is shown for a query. The answer time is the show time plus the
//! duration. For review `k` (counted over the reviews this state has stored,
//! in answer order), using only the reviews `j < k`:
//!
//! | # | Column | Raw value |
//! |---|---|---|
//! | 24 | `sm179_gap` | `ln(1 + s)`, `s` = max(0, show(k) - answer(k-1)) / 1000; 0 on the first review |
//! | 25 | `sm179_n10` | `ln(1 + n)`, `n` = reviews `j < k` with max(answer(0..=j)) >= show(k) - 10 min |
//! | 26 | `sm179_n60` | the same with 60 min |
//! | 27 | `sm179_sess_min` | `ln(1 + m)`, `m` = max(0, show(k) - show(session start)) / 60000 |
//! | 28 | `sm179_sess_pos` | `ln(1 + p)`, `p` = earlier reviews in this session |
//! | 29 | `sm179_sess_again` | Again share of the last min(p, 10) reviews of this session; 0 when p = 0 |
//!
//! A session starts at the first review and at every review whose gap (in
//! ms) is at least 30 minutes. Every column is then z-scored with
//! [`SESSION_SCALE`]. A query row and the update row of the same review get
//! the same values (the moment the card is shown); only the update row
//! advances the state. An input without a show time gets six zeros (the
//! training mean) and leaves the session state unchanged.

use std::collections::VecDeque;
use std::io;

/// Number of session input columns.
pub(crate) const SESSION_FEATURES: usize = 6;
/// Index of the first session column in a session model's inputs.
pub(crate) const SESSION_FEATURE_OFFSET: usize = 24;

const SESSION_GAP_MILLIS: i64 = 1_800_000;
const AGAIN_WINDOW: i64 = 10;
const AGAIN_WINDOW_MASK: u16 = (1 << AGAIN_WINDOW) - 1;
const WINDOW_10_MILLIS: i64 = 600_000;
const WINDOW_60_MILLIS: i64 = 3_600_000;
/// Answers older than this before the latest answer are dropped. While
/// reviews arrive in answer order, a show comes at most one answer duration
/// before the latest answer, and Anki caps the duration at 9,999 s (2.8
/// hours), so the 60-minute count stays exact; only a show more than 3 hours
/// before an earlier answer (a clock jump, or an imported duration above the
/// cap) can miss dropped answers.
const RETAIN_MILLIS: i64 = WINDOW_60_MILLIS + 3 * 3_600_000;

/// (mean, std) of each raw transformed column, from the training code
/// (`SCALE` in `rwkv/extra_inputs.py`: the 944 training users of the screen,
/// update rows).
pub(crate) const SESSION_SCALE: [(f64, f64); SESSION_FEATURES] = [
    (0.5174, 1.6065),
    (3.3827, 1.2234),
    (4.1561, 1.3916),
    (2.9301, 1.3054),
    (4.2047, 1.5089),
    (0.1575, 0.2165),
];

/// The session values of one review before the log transform and scaling.
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) struct SessionRaw {
    pub gap_seconds: f64,
    pub n10: i64,
    pub n60: i64,
    pub minutes: f64,
    pub position: i64,
    pub again_share: f64,
}

impl SessionRaw {
    /// The six model inputs: log transform, then z-score, in f64, then f32.
    pub(crate) fn features(&self) -> [f32; SESSION_FEATURES] {
        let transformed = [
            self.gap_seconds.ln_1p(),
            (self.n10 as f64).ln_1p(),
            (self.n60 as f64).ln_1p(),
            self.minutes.ln_1p(),
            (self.position as f64).ln_1p(),
            self.again_share,
        ];
        let mut out = [0.0; SESSION_FEATURES];
        for ((out, value), (mean, std)) in out.iter_mut().zip(transformed).zip(SESSION_SCALE) {
            *out = ((value - mean) / std) as f32;
        }
        out
    }
}

/// The collection-wide session state: everything the six inputs of the next
/// review need from the reviews before it.
#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct SessionState {
    /// Reviews stored so far (`k` of the next review).
    reviews: i64,
    /// Answer time of the previous stored review.
    last_answer_millis: Option<i64>,
    /// Running maximum of the stored answer times.
    max_answer_millis: i64,
    /// The running maximum after each of the latest stored reviews, oldest
    /// first (non-decreasing); earlier ones are dropped (see
    /// [`RETAIN_MILLIS`]).
    answers: VecDeque<i64>,
    /// The largest dropped value of `answers`.
    dropped_max_millis: Option<i64>,
    /// `k` and show time of the current session's first review.
    session_first: i64,
    session_first_show_millis: i64,
    /// Again flags of the latest reviews, the most recent in bit 0.
    again_bits: u16,
}

impl SessionState {
    /// Whether a review shown at `show_millis` starts a new session, and its
    /// gap in milliseconds.
    fn gap(&self, show_millis: i64) -> (i64, bool) {
        match self.last_answer_millis {
            None => (0, true),
            Some(last) => {
                let gap = (show_millis - last).max(0);
                (gap, gap >= SESSION_GAP_MILLIS)
            }
        }
    }

    /// Earlier reviews whose running-maximum answer time is at least
    /// `threshold` (the training code's `searchsorted`).
    fn answered_since(&self, threshold: i64) -> i64 {
        (self.answers.len() - self.answers.partition_point(|&answer| answer < threshold)) as i64
    }

    pub(crate) fn raw(&self, show_millis: i64) -> SessionRaw {
        let (gap_millis, starts) = self.gap(show_millis);
        let (first, first_show) = if starts {
            (self.reviews, show_millis)
        } else {
            (self.session_first, self.session_first_show_millis)
        };
        let position = self.reviews - first;
        let window = position.min(AGAIN_WINDOW);
        let again_share = if window > 0 {
            (self.again_bits & ((1 << window) - 1)).count_ones() as f64 / window as f64
        } else {
            0.0
        };
        SessionRaw {
            gap_seconds: gap_millis as f64 / 1000.0,
            n10: self.answered_since(show_millis - WINDOW_10_MILLIS),
            n60: self.answered_since(show_millis - WINDOW_60_MILLIS),
            minutes: (show_millis - first_show).max(0) as f64 / 60_000.0,
            position,
            again_share,
        }
    }

    /// The six inputs of a review (or query) shown at `show_millis`; zeros
    /// without a show time.
    pub(crate) fn features(&self, show_millis: Option<i64>) -> [f32; SESSION_FEATURES] {
        show_millis.map_or([0.0; SESSION_FEATURES], |show| self.raw(show).features())
    }

    /// Adds an answered review: shown at `show_millis`, answered
    /// `duration_millis` later (negative durations count as 0, as the
    /// duration input does), Again or not.
    pub(crate) fn store(&mut self, show_millis: i64, duration_millis: i64, again: bool) {
        let (_, starts) = self.gap(show_millis);
        if starts {
            self.session_first = self.reviews;
            self.session_first_show_millis = show_millis;
        }
        let answer = show_millis.saturating_add(duration_millis.max(0));
        self.max_answer_millis = if self.reviews == 0 {
            answer
        } else {
            self.max_answer_millis.max(answer)
        };
        self.answers.push_back(self.max_answer_millis);
        let keep_from = self.max_answer_millis.saturating_sub(RETAIN_MILLIS);
        while let Some(&oldest) = self.answers.front() {
            if oldest >= keep_from {
                break;
            }
            self.dropped_max_millis = Some(oldest);
            self.answers.pop_front();
        }
        self.last_answer_millis = Some(answer);
        self.again_bits = ((self.again_bits << 1) | u16::from(again)) & AGAIN_WINDOW_MASK;
        self.reviews += 1;
    }

    pub(crate) fn cache_state_len(&self) -> usize {
        // reviews, last answer (flag + value), maximum, count, answers,
        // dropped maximum (flag + value), session first, first show, bits
        8 + 16 + 8 + 8 + 8 * self.answers.len() + 16 + 8 + 8 + 8
    }

    /// Every value as a little-endian i64 (an option as a 0/1 flag and a
    /// value).
    pub(crate) fn write_cache_state_to(&self, out: &mut impl io::Write) -> io::Result<()> {
        let mut write = |value: i64| out.write_all(&value.to_le_bytes());
        write(self.reviews)?;
        write(i64::from(self.last_answer_millis.is_some()))?;
        write(self.last_answer_millis.unwrap_or(0))?;
        write(self.max_answer_millis)?;
        write(self.answers.len() as i64)?;
        for &answer in &self.answers {
            write(answer)?;
        }
        write(i64::from(self.dropped_max_millis.is_some()))?;
        write(self.dropped_max_millis.unwrap_or(0))?;
        write(self.session_first)?;
        write(self.session_first_show_millis)?;
        write(i64::from(self.again_bits))
    }

    pub(crate) fn read_cache_state(mut read: impl FnMut() -> io::Result<i64>) -> io::Result<Self> {
        let invalid = || io::Error::new(io::ErrorKind::InvalidData, "invalid RWKV session state");
        let option = |read: &mut dyn FnMut() -> io::Result<i64>| -> io::Result<Option<i64>> {
            let present = read()?;
            let value = read()?;
            match present {
                0 => Ok(None),
                1 => Ok(Some(value)),
                _ => Err(invalid()),
            }
        };
        let reviews = read()?;
        let last_answer_millis = option(&mut read)?;
        let max_answer_millis = read()?;
        let count = usize::try_from(read()?).map_err(|_| invalid())?;
        if reviews < 0 || count as i64 > reviews {
            return Err(invalid());
        }
        let mut answers = VecDeque::with_capacity(count);
        for _ in 0..count {
            answers.push_back(read()?);
        }
        let dropped_max_millis = option(&mut read)?;
        let session_first = read()?;
        let session_first_show_millis = read()?;
        let again_bits = u16::try_from(read()?).map_err(|_| invalid())?;
        if again_bits & !AGAIN_WINDOW_MASK != 0 || !(0..=reviews).contains(&session_first) {
            return Err(invalid());
        }
        Ok(Self {
            reviews,
            last_answer_millis,
            max_answer_millis,
            answers,
            dropped_max_millis,
            session_first,
            session_first_show_millis,
            again_bits,
        })
    }

    /// Whether the 60-minute count of a show at `show_millis` could miss a
    /// dropped answer (only after a clock jump; see [`RETAIN_MILLIS`]).
    #[cfg(test)]
    pub(crate) fn window_is_exact(&self, show_millis: i64) -> bool {
        self.dropped_max_millis
            .is_none_or(|dropped| dropped < show_millis - WINDOW_60_MILLIS)
    }

    #[cfg(test)]
    pub(crate) fn retained_answers(&self) -> usize {
        self.answers.len()
    }
}

#[cfg(test)]
mod tests {
    use std::io::Read;

    use super::*;

    #[derive(serde::Deserialize)]
    struct Vectors {
        training_tree_commit: String,
        scale: Vec<(f64, f64)>,
        session_gap_seconds: i64,
        again_window: i64,
        users: Vec<User>,
    }

    #[derive(serde::Deserialize)]
    struct User {
        name: String,
        /// card id, show ms, duration ms, rating
        reviews: Vec<(i64, i64, i64, u8)>,
        /// gap s, n10, n60, minutes, position, Again share
        raw: Vec<(f64, i64, i64, f64, i64, f64)>,
        z: Vec<[f64; SESSION_FEATURES]>,
    }

    pub(crate) fn session_vectors() -> Vec<u8> {
        let mut data = Vec::new();
        flate2::read::GzDecoder::new(
            &include_bytes!("testdata/session-inputs-vectors.json.gz")[..],
        )
        .read_to_end(&mut data)
        .unwrap();
        data
    }

    /// The session state alone against the training code (synthetic
    /// histories, `make_session_vectors.py`): counts and positions exact, raw
    /// values within 1e-9, the f32 inputs within 1e-6 of the f64 training
    /// values.
    #[test]
    fn rwkv_session_inputs_match_training_code() {
        let vectors: Vectors = serde_json::from_slice(&session_vectors()).unwrap();
        assert_eq!(vectors.scale, SESSION_SCALE.to_vec());
        assert_eq!(vectors.session_gap_seconds * 1000, SESSION_GAP_MILLIS);
        assert_eq!(vectors.again_window, AGAIN_WINDOW);
        let (mut rows, mut maximum) = (0, 0.0_f64);
        for user in &vectors.users {
            let mut state = SessionState::default();
            for (index, &(_card, show, duration, rating)) in user.reviews.iter().enumerate() {
                let raw = state.raw(show);
                let (gap, n10, n60, minutes, position, again) = user.raw[index];
                let context = format!("{} review {index}", user.name);
                assert!(state.window_is_exact(show), "{context}");
                assert_eq!(
                    (raw.n10, raw.n60, raw.position),
                    (n10, n60, position),
                    "{context}"
                );
                assert!((raw.gap_seconds - gap).abs() <= 1e-9, "{context}");
                assert!((raw.minutes - minutes).abs() <= 1e-9, "{context}");
                assert!((raw.again_share - again).abs() <= 1e-12, "{context}");
                for (column, (&actual, &expected)) in state
                    .features(Some(show))
                    .iter()
                    .zip(&user.z[index])
                    .enumerate()
                {
                    let error = (actual as f64 - expected).abs();
                    maximum = maximum.max(error);
                    assert!(
                        error <= 1e-6,
                        "{context} column {column}: {actual} != {expected}"
                    );
                }
                state.store(show, duration, rating == 1);
                rows += 1;
            }
        }
        assert!(rows > 4_000);
        println!(
            "session inputs: {rows} reviews, maximum absolute error {maximum:e}, training tree {}",
            vectors.training_tree_commit
        );
    }

    #[test]
    fn rwkv_session_state_cache_round_trips() {
        let vectors: Vectors = serde_json::from_slice(&session_vectors()).unwrap();
        let user = vectors
            .users
            .iter()
            .max_by_key(|user| user.reviews.len())
            .unwrap();
        let mut state = SessionState::default();
        for (index, &(_card, show, duration, rating)) in user.reviews.iter().enumerate() {
            if index % 97 == 0 {
                let mut bytes = Vec::new();
                state.write_cache_state_to(&mut bytes).unwrap();
                assert_eq!(bytes.len(), state.cache_state_len());
                let mut words = bytes
                    .chunks_exact(8)
                    .map(|chunk| i64::from_le_bytes(chunk.try_into().unwrap()));
                let restored =
                    SessionState::read_cache_state(|| Ok(words.next().unwrap())).unwrap();
                assert!(words.next().is_none());
                assert_eq!(restored, state);
            }
            state.store(show, duration, rating == 1);
        }
        assert!(state.retained_answers() < user.reviews.len());
    }

    #[test]
    fn rwkv_session_inputs_without_show_time_are_zero() {
        let mut state = SessionState::default();
        state.store(1_000_000, 5_000, true);
        assert_eq!(state.features(None), [0.0; SESSION_FEATURES]);
        let first = SessionState::default().features(Some(0));
        let expected = SessionRaw {
            gap_seconds: 0.0,
            n10: 0,
            n60: 0,
            minutes: 0.0,
            position: 0,
            again_share: 0.0,
        }
        .features();
        assert_eq!(first, expected);
    }
}
