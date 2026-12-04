// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

const SMALL_MODEL: bool = !super::SMALL_MODEL;
include!("engine.rs");
#[cfg(all(test, feature = "rwkv-sm40"))]
#[path = "legacy_tests.rs"]
mod legacy_tests;
#[cfg(test)]
#[path = "next_family_parity.rs"]
mod next_family_parity;
#[cfg(test)]
#[path = "next_family_tests.rs"]
mod next_family_tests;
#[cfg(all(test, not(feature = "rwkv-sm40")))]
#[path = "sm40_tests.rs"]
mod sm40_tests;
#[cfg(test)]
#[path = "writer_tests.rs"]
mod writer_tests;
