// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

pub(super) mod export;
pub(super) mod import;
mod tests;

use std::path::Path;

use crate::prelude::*;

/// Fingerprint the entire archive, including the ZIP directory and checksums.
pub(crate) fn colpkg_hash(path: &Path) -> Result<String> {
    let mut hasher = blake3::Hasher::new();
    hasher.update_reader(anki_io::open_file(path)?)?;
    Ok(hasher.finalize().to_string())
}
