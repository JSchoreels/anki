# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    """Build hook to copy generated files into both sdist and wheel."""

    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: Dict[str, Any]) -> None:
        """Initialize the build hook."""
        force_include = build_data.setdefault("force_include", {})

        # Pin anki==<our version>
        self._set_anki_dependency(version, build_data)

        # Look for generated files in out/qt/_aqt
        project_root = Path(self.root).parent
        generated_root = project_root / "out" / "qt" / "_aqt"

        if not os.environ.get("ANKI_WHEEL_TAG"):
            # On Windows, uv invokes this build hook during the initial uv sync,
            # when the tag has not been declared by our build script.
            return

        assert generated_root.exists(), "you should build with --wheel"
        self._add_aqt_files(force_include, generated_root)
        self._add_rwkv_weights_notices(
            force_include, project_root / "out" / "qt" / "rwkv_notices"
        )

    def _set_anki_dependency(self, version: str, build_data: Dict[str, Any]) -> None:
        # Get current dependencies and replace 'anki' with exact version
        dependencies = build_data.setdefault("dependencies", [])

        # Remove any existing anki dependency
        dependencies[:] = [dep for dep in dependencies if not dep.startswith("anki")]

        # Handle version detection
        actual_version = version
        if version == "standard":
            # Read actual version from .version file
            project_root = Path(self.root).parent
            version_file = project_root / ".version"
            if version_file.exists():
                actual_version = version_file.read_text().strip()

        # Only add exact version for real releases, not editable installs
        if actual_version != "editable":
            dependencies.append(f"anki=={actual_version}")
        else:
            # For editable installs, just add anki without version constraint
            dependencies.append("anki")

    def _add_aqt_files(self, force_include: Dict[str, str], aqt_root: Path) -> None:
        """Add _aqt files to the build."""
        for path in aqt_root.rglob("*"):
            if path.is_file() and not self._should_exclude(path):
                relative_path = path.relative_to(aqt_root)
                # Models ship from aqt/rwkv_inference/ only; ninja never removes
                # the outputs of a deleted rule, so an out/ folder built before
                # can still hold the old second copy.
                if relative_path.parts[0] == "rwkv_inference":
                    continue
                # Place files under _aqt/ in the distribution
                dist_path = "_aqt" / relative_path
                force_include[str(path)] = str(dist_path)

    def _add_rwkv_weights_notices(
        self, force_include: Dict[str, str], staging: Path
    ) -> None:
        """Put the licence notice beside every shipped RWKV weights file.

        The weights are not under the code's license. The source tree holds one
        notice at the top of aqt/rwkv_inference/; each model folder gets a copy
        in the distribution. force_include maps each source to one target, hence
        the staged copies.
        """
        inference = Path(self.root) / "aqt" / "rwkv_inference"
        notice = inference / "WEIGHTS-NOTICE.md"
        for folder in sorted({weights.parent for weights in inference.glob("*/*.bin")}):
            copy = staging / folder.name / notice.name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(notice, copy)
            force_include[str(copy)] = f"aqt/rwkv_inference/{folder.name}/{notice.name}"

    def _should_exclude(self, path: Path) -> bool:
        """Check if a file should be excluded from the wheel."""
        # Exclude __pycache__
        if "/__pycache__/" in str(path):
            return True

        if path.suffix in [".ui", ".scss", ".map", ".ts"]:
            return True
        if path.name.startswith("tsconfig"):
            return True
        return False
