# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Check scheduler file sizes, dependency direction and import-time cycles."""

from __future__ import annotations

import argparse
import ast
import graphlib
import io
import os
import subprocess
import sys
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

MAX_LINES = 2_000
PATTERNS = (
    "rslib/src/scheduler/**/*.rs",
    "pylib/anki/scheduler/**/*.py",
    "qt/aqt/rwkv/**/*.py",
    "qt/aqt/rwkv*.py",
    "qt/tests/test_rwkv_scheduler/**/*.py",
    "qt/tests/test_rwkv*.py",
)
LOW_LEVEL = {
    "aqt.rwkv_types",
    "aqt.rwkv_backend",
    "aqt.rwkv_cache_codec",
    "aqt.rwkv_native_codec",
    "aqt.rwkv_history_rows",
}
LIFECYCLE_STATE = {
    "_reviewer_backend_state_lock",
    "_reviewer_backend_execution_lock",
    "_reviewer_backend_warmup_states",
    "_reviewer_backend_warmup_generations",
    "_reviewer_backend_warmup_pending_generations",
    "_reviewer_backend_revalidation_candidates",
    "_reviewer_backend_prepared_learning_restarts",
    "_reviewer_backend_cold_fallback_generations",
    "_reviewer_backend_temporary_operation_keys",
    "_rwkv_memorised_history_identity_cache",
}


def _working_files() -> Iterator[tuple[str, bytes]]:
    for pattern in PATTERNS:
        for path in sorted(Path().glob(pattern)):
            if path.is_symlink():
                raise ValueError(f"{path}: scheduler sources must be regular files")
            yield path.as_posix(), path.read_bytes()


def _index_files() -> Iterator[tuple[str, bytes]]:
    # Read a single snapshot, including unchanged modules needed to close cycles.
    # Object IDs also avoid Git revision syntax and quoting issues in filenames.
    listing = subprocess.check_output(
        ["git", "ls-files", "--stage", "-z", "--", *(":(glob)" + p for p in PATTERNS)]
    )
    entries = []
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, name = record.split(b"\t", 1)
        mode, oid, stage = header.split()
        path = os.fsdecode(name)
        if mode not in (b"100644", b"100755") or stage != b"0":
            raise ValueError(f"{path}: expected a regular file with no merge conflicts")
        entries.append((path, oid))

    blobs = io.BytesIO(
        subprocess.check_output(
            ["git", "cat-file", "--batch"],
            input=b"".join(oid + b"\n" for _, oid in entries),
        )
    )
    for path, oid in entries:
        blob_id, kind, size = blobs.readline().split()
        content = blobs.read(int(size))
        if blob_id != oid or kind != b"blob" or blobs.read(1) != b"\n":
            raise ValueError(f"{path}: failed to read staged source")
        yield path, content


def _module_name(path: str) -> str:
    relative = path.split("/", 1)[1].removesuffix(".py")
    return relative.replace("/", ".").removesuffix(".__init__")


def _imports(node: ast.Import | ast.ImportFrom, package: str) -> Iterator[str]:
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    else:
        base = resolve_name("." * node.level + (node.module or ""), package)
        for alias in node.names:
            yield f"{base}.{alias.name}"


def _eager_imports(node: ast.AST) -> Iterator[ast.Import | ast.ImportFrom]:
    # Function-local imports can intentionally delay expensive model loading.
    # Imports inside class bodies, try blocks and runtime conditionals are eager.
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.expr)):
        return
    elif isinstance(node, ast.If) and (
        isinstance(node.test, ast.Name)
        and node.test.id in ("TYPE_CHECKING", "_TYPE_CHECKING")
        or isinstance(node.test, ast.Attribute)
        and node.test.attr == "TYPE_CHECKING"
    ):
        for statement in node.orelse:
            yield from _eager_imports(statement)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _eager_imports(child)


def _within(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


def _forbidden(module: str, target: str) -> str | None:
    if module.startswith("anki.") and _within(target, "aqt"):
        return "the Python library must not depend on Qt"
    if module in LOW_LEVEL and _within(target, "aqt.rwkv"):
        return "low-level RWKV code must not depend on scheduler implementation modules"
    if (_within(module, "aqt.rwkv") or module in LOW_LEVEL) and _within(
        target, "aqt.rwkv_scheduler"
    ):
        return "import the owning module directly instead of the scheduler facade"
    return None


def _private_state_access(node: ast.Attribute | ast.Call) -> str | None:
    if isinstance(node, ast.Attribute):
        owner, field = node.value, node.attr
    elif (
        isinstance(node.func, ast.Name)
        and node.func.id in ("getattr", "setattr", "delattr", "hasattr")
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        owner, field = node.args[0], node.args[1].value
    else:
        return None
    if field in LIFECYCLE_STATE:
        return field
    if field.startswith("_") and (
        isinstance(owner, ast.Name)
        and owner.id == "lifecycle"
        or isinstance(owner, ast.Attribute)
        and owner.attr == "lifecycle"
    ):
        return f"lifecycle.{field}"
    return None


def _check_module(
    path: str,
    module: str,
    source: bytes,
    graph: dict[str, set[str]],
) -> Iterator[str]:
    package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
    guard_state = _within(module, "aqt.rwkv") and module not in (
        "aqt.rwkv.lifecycle",
        "aqt.rwkv.runtime_state",
    )
    tree = ast.parse(source, filename=path)
    eager = set(_eager_imports(tree))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for target in _imports(node, package):
                if reason := _forbidden(module, target):
                    yield f"{path}:{node.lineno}: {target}: {reason}"
                if guard_state and target.rpartition(".")[2] in LIFECYCLE_STATE:
                    yield f"{path}:{node.lineno}: use runtime_state.lifecycle instead of {target}"
                if node in eager:
                    # The last component of a from-import can be a symbol or a module.
                    dep = target if target in graph else target.rpartition(".")[0]
                    if dep in graph and dep != package:
                        graph[module].add(dep)
        elif guard_state and isinstance(node, (ast.Attribute, ast.Call)):
            if field := _private_state_access(node):
                yield f"{path}:{node.lineno}: use runtime_state.lifecycle instead of {field}"


def check(*, staged: bool) -> list[str]:
    files = dict(_index_files() if staged else _working_files())
    if not files:
        raise ValueError("no scheduler files found, run from the repository root")
    modules = {
        path: _module_name(path)
        for path in files
        if path.endswith(".py") and not path.startswith("qt/tests/")
    }
    graph: dict[str, set[str]] = {module: set() for module in modules.values()}
    errors = []
    for path, source in files.items():
        lines = len(source.splitlines())
        if lines > MAX_LINES:
            errors.append(f"{path}: {lines} lines exceed the limit of {MAX_LINES}")
        if path in modules:
            try:
                errors.extend(_check_module(path, modules[path], source, graph))
            except (ImportError, SyntaxError) as exc:
                errors.append(f"{path}: {exc}")

    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as exc:
        # TopologicalSorter reports prerequisite order, opposite to import order.
        cycle = " -> ".join(reversed(exc.args[1]))
        errors.append(f"circular scheduler import: {cycle}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="check the Git index")
    args = parser.parse_args()
    try:
        errors = check(staged=args.staged)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Cannot check scheduler architecture: {exc}", file=sys.stderr)
        return 1
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
