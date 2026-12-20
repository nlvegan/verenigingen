#!/usr/bin/env python3
"""Regression guard for #1113: server-tests.yml must trigger on the
scripts/ files verenigingen's own test suite imports.

Pure-Python (no bench, no site, no PyYAML) -- runs in the Code Validation
workflow's stdlib-only job alongside its siblings. Run with:
    python -m unittest scripts.validation.tests.test_workflow_path_filter
or plain:
    python scripts/validation/tests/test_workflow_path_filter.py

The coverage assertions below do NOT hardcode the files verenigingen/tests/
imports from scripts/ -- an earlier version of this guard did, and a
reviewer correctly flagged that a hardcoded list only closes today's 3
instances, not the class: a future `from scripts.<new_module> import x`
added under verenigingen/tests/ would (a) not be in the workflow filter --
today's bug again -- and (b) not be caught by a guard that only checks the
names it already knows. `_scripts_files_imported_under_tests` instead
AST-walks every file under `verenigingen/tests/` for `from scripts...`/
`import scripts...` and resolves each to the `.py` file(s) it actually
names, so a new import shows up here automatically the next time this test
runs.

#1550: a dotted `from scripts... import x` / `import scripts...` is not the
only way a test reaches `scripts/` -- `scripts/` is not an importable
package from `verenigingen/tests/`, so the established idiom for reaching
it (`test_doctype_name_ratchet.py`, `test_except_order_validator.py`, the
Zabbix churn test, ...) is `sys.path.insert(0, <dir under scripts/>)`
followed by a BARE `import <name>` (or `from <name> import ...`), which
spells neither shape above -- there is no AST node whose module string
contains "scripts" at all. A second idiom loads a `scripts/` file by path
with `importlib.util.spec_from_file_location(name, <path under scripts/>)`
and never has an `ast.Import`/`ast.ImportFrom` node to find in the first
place. Both are now detected.

`_scripts_targets_from_syspath_hacks` does NOT pair a `sys.path.insert`/
`.append` call with only "the very next statement" -- an earlier version of
this scan did, and that is wrong for real code: `verenigingen/tests/
test_runner.py` puts the sys.path call and its `try: from X import * /
except ImportError:` two constructs apart, and a stdlib import (or any
other unrelated statement) between the call and the real one is completely
ordinary. Instead, for each scope (the module body, and independently the
body of every function/method in the file), the scope's statements are
flattened in source order -- recursing into `if`/`try`/`with`/`for`/`while`
bodies (including `orelse`/`finalbody`/except handlers) but NOT into a
nested function/class body, which is a separate, deferred scope scanned on
its own. Every bare import found ANYWHERE after a scripts-targeting
sys.path call in that flattened scope is a resolution candidate; a name
that resolves (as `<name>.py` or `<name>/__init__.py`) under the targeted
directory is a real dependency, one that does not (stdlib, third-party) is
silently ignored -- so a stdlib import sitting between the sys.path call
and the real one, or several statements of unrelated code, never breaks
detection. The scan fails LOUD only when the targeted directory exists on
disk and NOT ONE subsequent candidate resolves under it -- a scripts/
sys.path hack whose sys.path insertion serves no reachable import is
suspicious by construction, and this must never look identical to "no
scripts/ dependency at all". If the targeted directory does not exist on
disk at all (`test_runner.py`'s `scripts/testing/runners/`, deleted or
never created), the scan stays quiet, matching the plain "the file it names
does not exist" convention `_scripts_targets_from_spec_from_file_location`
already uses below.

A same-file `NAME = <expr>` alias is resolved to the assignment NEAREST
BEFORE (by source position) the point where `NAME` is actually used, never
"the last assignment anywhere in the file" -- a later, unrelated
reassignment of the same variable name (for something else entirely) must
not silently steal the dependency out from under an earlier sys.path call
that already captured the name's value at that point in the program.

`_scripts_targets_from_spec_from_file_location` resolves the file-location
call's path argument the same way and adds it if the target file exists on
disk (quietly skipped if it does not, e.g. `field_validator.py` in
`verenigingen/tests/backend/validation/test_validation_regression.py`,
which has never existed -- see #1561).

Both detectors are deliberately narrow: they do not try to model arbitrary
path arithmetic (`frappe.get_app_path(...)`, `Path(__file__).resolve()
.parents[N]`, `os.path.join`'s dynamic leading arguments are all treated as
an opaque, ignored prefix) -- only the LITERAL string segments in the
expression are read, and a match requires one of them to equal "scripts"
exactly (never a substring match against arbitrary file text, which would
flag e.g. a docstring merely *mentioning* "scripts").

Scoped to `verenigingen/tests/`, not all of `verenigingen/`: any import in a
file under `verenigingen/tests/` -- module-level or inside a test method --
is reachable by `bench run-parallel-tests` merely by that file/method being
collected and run, so a break in the imported `scripts/` code is guaranteed
to surface there. `verenigingen/commands/workspace.py`'s import of
`scripts/workspace_debugging_toolkit.py` (the fourth `scripts/` import in
the app, found while investigating #1113) is deliberately outside that
scope: it is a deferred import inside a bench CLI command body that no test
calls, so including `scripts/workspace_debugging_toolkit.py` in the
workflow filter would run the suite on a change to it and verify nothing.
That is a judgment call this scan cannot make for a future case either --
if `verenigingen/`'s non-test code grows a new `scripts/` import that IS
reachable by some test indirectly (without the test file itself naming
`scripts` in an import statement), this scan will not see it. It catches
the class of bug #1113 was actually filed for: a test file that itself
imports scripts/ code.
"""
import ast
import importlib.util
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "workflow_path_filter.py"
_spec = importlib.util.spec_from_file_location("workflow_path_filter", _MOD_PATH)
wpf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = wpf
_spec.loader.exec_module(wpf)

_WORKFLOW_PATH = wpf.REPO_ROOT / ".github" / "workflows" / "server-tests.yml"
_TESTS_DIR = wpf.REPO_ROOT / "verenigingen" / "tests"

# Known-good set as of 2026-09-21 (see module docstring). This is a CONTROL,
# not the source of truth for the coverage assertions below -- if the dynamic
# scan ever finds something different, this test fails and forces a human to
# look at *why* (a new import needing a filter entry, or a scan bug), rather
# than the coverage tests silently starting to check a different set with no
# visible diff.
#
# #1189 added the last two entries: this guard caught them for real, a few
# hours after #1184 merged -- PR #1189 added
# `verenigingen/tests/unit/test_savepoint_rollback_cannot_mask_the_error.py`
# imports of two new scripts/validation/ modules, and this test's dynamic
# scan found them where the workflow's paths filter did not cover them yet.
# That is the exact mechanism this guard exists for: a hardcoded list would
# have stayed green and let the gap through.
_KNOWN_SCRIPTS_FILES_IMPORTED_UNDER_TESTS = {
    "scripts/migration/member_import_cleanup.py",
    "scripts/migration/create_period_closing_vouchers.py",
    # #4543: tests/financial/test_nuke_financial_data_safeguards.py (required-company refusal)
    "scripts/cleanup/nuke_financial_data_fast.py",
    "scripts/migration/migrate_fee_overrides_to_dues_schedules.py",
    "scripts/validation/non_resumable_ast.py",
    "scripts/validation/ast_dotted_name.py",  # #1557: tests/security/test_log_security_event_valid_types.py
    "scripts/validation/check_all_imports.py",  # tests/security/test_guest_methods_census_1067.py (#1067)
    "scripts/validation/savepoint_rollback_validator.py",
    # #1193: imported by tests/test_no_db_clock_modified_writes.py and
    # tests/test_no_company_scan_by_currency.py
    "scripts/validation/db_clock_modified_write_validator.py",
    "scripts/validation/company_currency_scan_validator.py",
    # #1528/#1539: added by
    # verenigingen/tests/unit/test_performance_profiler_current_chapter_display.py
    "scripts/performance/performance_profiler.py",
    # #1550: the six entries below were already imported under verenigingen/tests/
    # before this scan could see the `sys.path.insert` + bare-import and
    # `importlib.util.spec_from_file_location` shapes -- they were invisible to the
    # scan, not new imports, which is why the scan being extended finds them all at
    # once rather than one at a time.
    "scripts/monitoring/zabbix_integration.py",  # tests/unit/test_zabbix_churn_metric.py (#1541)
    "scripts/validation/except_order_validator.py",  # tests/test_except_order_validator.py
    "scripts/validation/doctype_name_validator.py",  # tests/test_doctype_name_ratchet.py
    "scripts/validation/bench_resolution.py",  # tests/test_doctype_name_ratchet.py (#1085 canary)
    "scripts/validation/secure_operation_result_validator.py",  # tests/test_secure_operation_result_validator.py
    "scripts/testing/check_new_test_failures.py",  # tests/test_check_new_test_failures.py
    "scripts/validation/hooks_parser.py",  # tests/backend/validation/test_import_validation_integration.py
    "scripts/validation/test_quality_enforcer.py",  # tests/integration/test_permission_bypass_elimination_validation.py
    "scripts/api_maintenance/sepa_integration_setup.py",  # tests/payment/test_sepa_reconciliation.py (#681)
    "scripts/cleanup/cleanup_invalid_member_schedules.py",
    "scripts/cleanup/delete_cancelled_invoices.py",  # #2828: tests/test_delete_cancelled_invoices_2828.py
}


def _module_to_path(dotted: str) -> Path:
    return wpf.REPO_ROOT / Path(*dotted.split(".")).with_suffix(".py")


def _path_to_dotted(path: Path) -> str:
    rel = path.relative_to(wpf.REPO_ROOT)
    return ".".join(rel.with_suffix("").parts)


def _collect_name_assignments(tree: ast.AST) -> list[tuple[int, str, ast.AST]]:
    """`(lineno, name, assigned_expr)` for every simple `NAME = <expr>` in the
    file, in source order. A NAME used more than once (e.g. reassigned later
    for something unrelated) is resolved by the caller to whichever entry is
    NEAREST BEFORE the point of use -- see `_nearest_assignment_before` --
    never "whichever is last in this list"."""
    assignments: list[tuple[int, str, ast.AST]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            assignments.append((node.lineno, node.targets[0].id, node.value))
    return assignments


def _nearest_assignment_before(
    name: str, before_lineno: int, assignments: list[tuple[int, str, ast.AST]]
) -> ast.AST | None:
    best: tuple[int, ast.AST] | None = None
    for lineno, assigned_name, expr in assignments:
        if assigned_name != name or lineno >= before_lineno:
            continue
        if best is None or lineno > best[0]:
            best = (lineno, expr)
    return best[1] if best else None


def _literal_path_segments(node: ast.AST, assignments: list) -> list[str]:
    """Best-effort literal string components of a path-building expression.

    Handles `a / "b" / "c"` (pathlib division), `os.path.join(a, "b", "c")`,
    `Path(x)`/`str(x)` wrappers, and a same-file `NAME = <expr>` alias
    (resolved to the assignment nearest before -- by source line -- the
    `NAME` reference actually being resolved here, via `node.lineno`). Any
    other node (an f-string, a call this does not know, `__file__`,
    `frappe.get_app_path(...)`, `.resolve()`, `.parents[N]`, ...) contributes
    NO segments rather than guessing -- callers only care about the literal
    tail after a "scripts" segment, and an unresolvable *prefix* is fine to
    drop since it is never that tail.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _literal_path_segments(node.left, assignments) + _literal_path_segments(
            node.right, assignments
        )
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in ("Path", "str") and node.args:
            return _literal_path_segments(node.args[0], assignments)
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
        ):
            if func.attr == "join":
                segments: list[str] = []
                for arg in node.args:
                    segments += _literal_path_segments(arg, assignments)
                return segments
            # os.path.abspath/normpath/realpath/dirname: transparent single-arg
            # wrappers -- `os.path.abspath(os.path.join(x, "scripts", "y"))` is
            # test_permission_bypass_elimination_validation.py's shape;
            # `os.path.dirname(os.path.dirname(__file__))` (opaque prefix,
            # contributes nothing) is test_runner.py's.
            if func.attr in ("abspath", "normpath", "realpath", "dirname") and node.args:
                return _literal_path_segments(node.args[0], assignments)
        return []
    if isinstance(node, ast.Name):
        expr = _nearest_assignment_before(node.id, node.lineno, assignments)
        if expr is not None:
            return _literal_path_segments(expr, assignments)
        return []
    return []


def _scripts_subpath_after_marker(segments: list[str]) -> list[str] | None:
    """Everything after a literal `"scripts"` segment, or None if absent.

    A `".."` appearing AFTER the marker would reach above `scripts/` itself,
    which is out of scope here -- treated as unresolvable rather than guessed.
    """
    if "scripts" not in segments:
        return None
    tail = segments[segments.index("scripts") + 1 :]
    return None if ".." in tail else tail


def _is_sys_path_mutation_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("insert", "append")
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "path"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "sys"
        and bool(node.args)
    )


def _scripts_dir_from_syspath_call(call: ast.Call, assignments: list) -> Path | None:
    segments = _literal_path_segments(call.args[-1], assignments)
    tail = _scripts_subpath_after_marker(segments)
    if tail is None:
        return None
    return wpf.REPO_ROOT / "scripts" / Path(*tail) if tail else wpf.REPO_ROOT / "scripts"


def _bare_import_name(stmt: ast.AST) -> str | None:
    """The single, dot-free name a bare `import x` / `from x import y` names,
    or None if `stmt` is not that shape (a dotted/relative import is already
    handled by the existing dotted-import scan above, not this path)."""
    if isinstance(stmt, ast.Import) and len(stmt.names) == 1 and "." not in stmt.names[0].name:
        return stmt.names[0].name
    if (
        isinstance(stmt, ast.ImportFrom)
        and stmt.module
        and stmt.level == 0
        and "." not in stmt.module
    ):
        return stmt.module
    return None


def _resolve_name_under_dir(name: str, directory: Path) -> Path | None:
    """A file or PACKAGE named `name` directly under `directory`, or None."""
    module_file = directory / f"{name}.py"
    if module_file.is_file():
        return module_file
    package_init = directory / name / "__init__.py"
    if package_init.is_file():
        return package_init
    return None


def _dead_if_body_skipped(stmt: ast.AST) -> bool:
    """True for `if TYPE_CHECKING:` / `if False:` -- the `body` never runs
    (the `orelse` does). Same TYPE_CHECKING shape as `is_type_checking_guard`
    in `verenigingen/tests/utils/barrel_init_ast.py`, plus the literal
    `False` (#1570)."""
    if not isinstance(stmt, ast.If):
        return False
    test = stmt.test
    if isinstance(test, ast.Constant):
        return test.value is False
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _flatten_leaf_statements(stmts: list) -> list:
    """Every "leaf" statement in `stmts`, in source order, recursing into
    `if`/`try`/`with`/`for`/`while` bodies (`body`, `orelse`, `finalbody`,
    except handlers) so a statement several constructs away is still found in
    its true textual order -- but NOT into a nested function/class body,
    which is scanned independently as its own scope (see `_iter_scopes`)."""
    out: list = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue  # separate, deferred scope -- scanned on its own
        nested_fields = [
            f for f in ("body", "orelse", "finalbody") if isinstance(getattr(stmt, f, None), list)
        ]
        handlers = getattr(stmt, "handlers", None) or []
        if not nested_fields and not handlers:
            out.append(stmt)
            continue
        for field in ("body", "orelse"):
            if field == "body" and _dead_if_body_skipped(stmt):
                continue  # never runs; its orelse still does
            child = getattr(stmt, field, None)
            if isinstance(child, list):
                out += _flatten_leaf_statements(child)
        for handler in handlers:
            out += _flatten_leaf_statements(handler.body)
        finalbody = getattr(stmt, "finalbody", None)
        if isinstance(finalbody, list):
            out += _flatten_leaf_statements(finalbody)
    return out


def _function_bodies_in(node: ast.AST, skip: ast.AST | None = None) -> list:
    """Flattened statements of every function body under `node` (excluding
    `skip`'s own body)."""
    out: list = []
    for fn in ast.walk(node):
        if fn is not skip and isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out += _flatten_leaf_statements(fn.body)
    return out


def _iter_scopes(tree: ast.AST):
    """Every independent "scope" a sys.path hack could run in, as
    `(scope_body, bridged)`: the module body, and the body of every
    function/method in the file (however deeply nested in classes).

    `bridged` is the flattened statements of the OTHER scopes whose imports
    a hack in this scope can legitimately serve (#1570): a module-level hack
    serves every function in the file (`zabbix_integration.py`'s insert +
    `_import_monitoring_functions` import), and a method's hack (typically
    `setUpClass`) serves its sibling methods. A plain function's hack has no
    bridge. Bridged imports are order-insensitive: a sibling method may run
    before or after the hack's own method."""
    yield tree.body, _function_bodies_in(tree)
    in_class: dict = {}
    for cls in ast.walk(tree):
        if isinstance(cls, ast.ClassDef):
            for method in cls.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    in_class[method] = cls
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cls = in_class.get(node)
            yield node.body, (_function_bodies_in(cls, skip=node) if cls else [])


def _scripts_targets_from_syspath_hacks(
    py_file: Path, tree: ast.AST, assignments: list
) -> set[str]:
    """For each scripts-targeting `sys.path.insert`/`.append` call, consider
    EVERY bare import that follows it (anywhere later in its flattened scope,
    per `_flatten_leaf_statements`) as a resolution candidate. A candidate
    that resolves under the targeted directory is a real dependency; one that
    does not (stdlib, third-party) is silently ignored -- so a `import json`
    or ten unrelated statements between the sys.path call and the real import
    never breaks detection.

    Fails LOUD (raises) only when the targeted directory EXISTS on disk and
    NOT ONE subsequent candidate resolves under it -- a sys.path hack whose
    insertion serves no reachable import is suspicious by construction, and
    the whole point of #1550 is that this must never look identical to "this
    file has no scripts/ dependency". If the targeted directory does not
    exist at all (e.g. `verenigingen/tests/test_runner.py`'s
    `scripts/testing/runners/`, never created), the scan stays quiet,
    matching `_scripts_targets_from_spec_from_file_location`'s convention for
    a target that was never created.

    #1570: a module-level hack's candidates also include every function body
    in the file, and a method's hack (`setUpClass`) also includes its sibling
    methods (see `_iter_scopes`). `if TYPE_CHECKING:` / `if False:` bodies are
    never flattened (see `_flatten_leaf_statements`), so a hack or import in
    one is neither reported nor counted.
    """
    found: set[str] = set()

    for scope_body, bridged in _iter_scopes(tree):
        flat = _flatten_leaf_statements(scope_body)
        for i, stmt in enumerate(flat):
            if not (isinstance(stmt, ast.Expr) and _is_sys_path_mutation_call(stmt.value)):
                continue
            directory = _scripts_dir_from_syspath_call(stmt.value, assignments)
            if directory is None or not directory.is_dir():
                continue

            resolved_any = False
            for candidate in flat[i + 1 :] + bridged:
                name = _bare_import_name(candidate)
                if name is None:
                    continue
                resolved = _resolve_name_under_dir(name, directory)
                if resolved is not None:
                    found.add(_path_to_dotted(resolved))
                    resolved_any = True

            if not resolved_any:
                raise AssertionError(
                    f"{py_file}: sys.path hack targets {directory} (an EXISTING directory "
                    f"under scripts/), but no bare import anywhere later in this scope "
                    f"resolves under it. Either the import this was meant to reach is "
                    f"broken/renamed, or this scan's understanding of the file is wrong -- "
                    f"a human needs to look, not have this silently count as no scripts/ "
                    f"dependency."
                )

    return found


def _scripts_targets_from_spec_from_file_location(tree: ast.AST, assignments: list) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_spec_call = (isinstance(func, ast.Attribute) and func.attr == "spec_from_file_location") or (
            isinstance(func, ast.Name) and func.id == "spec_from_file_location"
        )
        if not is_spec_call:
            continue
        path_arg = node.args[1] if len(node.args) >= 2 else None
        if path_arg is None:
            for kw in node.keywords:
                if kw.arg == "location":
                    path_arg = kw.value
        if path_arg is None:
            continue
        segments = _literal_path_segments(path_arg, assignments)
        tail = _scripts_subpath_after_marker(segments)
        if not tail:
            continue
        candidate = wpf.REPO_ROOT / "scripts" / Path(*tail)
        if candidate.is_file():
            found.add(_path_to_dotted(candidate))
    return found


def _scripts_files_imported_by(py_file: Path) -> set[str]:
    """Dotted-module -> `.py` file resolution for `scripts` imports in one file.

    `from scripts.migration import member_import_cleanup` names a package
    (`scripts.migration`) and a NAME imported from it, which is ambiguous
    from syntax alone: `member_import_cleanup` could be a submodule
    (`scripts/migration/member_import_cleanup.py`) or an attribute defined
    inside `scripts/migration/__init__.py`. Resolved against the real
    filesystem rather than guessed, preferring the deeper (submodule) path
    when it exists.
    """
    tree = ast.parse(py_file.read_text(), filename=str(py_file))
    found: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module != "scripts" and not node.module.startswith("scripts."):
                continue
            for alias in node.names:
                submodule = f"{node.module}.{alias.name}"
                if _module_to_path(submodule).is_file():
                    found.add(submodule)
                elif _module_to_path(node.module).is_file():
                    found.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "scripts" or alias.name.startswith("scripts."):
                    if _module_to_path(alias.name).is_file():
                        found.add(alias.name)

    assignments = _collect_name_assignments(tree)
    found |= _scripts_targets_from_syspath_hacks(py_file, tree, assignments)
    found |= _scripts_targets_from_spec_from_file_location(tree, assignments)

    return found


def _scripts_files_imported_under_tests() -> list[str]:
    modules: set[str] = set()
    for py_file in _TESTS_DIR.rglob("*.py"):
        modules |= _scripts_files_imported_by(py_file)
    return sorted(str(_module_to_path(m).relative_to(wpf.REPO_ROOT)) for m in modules)


class TestGlobMatching(unittest.TestCase):
    """Sanity-check the matcher itself before trusting it on the real file."""

    def test_double_star_matches_zero_middle_segments(self):
        self.assertTrue(wpf.path_matches_any("verenigingen/foo.py", ["verenigingen/**/*.py"]))

    def test_double_star_matches_nested_segments(self):
        self.assertTrue(
            wpf.path_matches_any("verenigingen/a/b/foo.py", ["verenigingen/**/*.py"])
        )

    def test_trailing_double_star_matches_direct_child(self):
        self.assertTrue(
            wpf.path_matches_any(".github/actions/setup/action.yml", [".github/actions/setup/**"])
        )

    def test_control_unrelated_path_does_not_match(self):
        """A path with no relation to any pattern must NOT match -- otherwise
        the matcher could be trivially permissive and every assertion below
        would pass for the wrong reason."""
        self.assertFalse(
            wpf.path_matches_any("scripts/analysis/unrelated_scanner.py", ["verenigingen/**/*.py"])
        )

    def test_double_star_glued_to_a_suffix_raises(self):
        """`**.js` is a documented GitHub shape this module does not
        implement (see UnsupportedGlobPattern) -- it must fail loudly, not
        silently fall back to the plain, non-cross-`/` `*` rule."""
        with self.assertRaises(wpf.UnsupportedGlobPattern):
            wpf.path_matches_any("src/js/app.js", ["**.js"])


class TestExtractTriggerPaths(unittest.TestCase):
    def test_comment_lines_inside_a_paths_list_do_not_truncate_it(self):
        """A `#`-comment between two `- pattern` list items must not look
        like a dedent that ends the list -- server-tests.yml's push.paths
        has exactly this shape (a multi-line comment sits between the `.js`
        pattern and the scripts/migration/ pattern added for #1113)."""
        text = (
            "on:\n"
            "  push:\n"
            "    paths:\n"
            "      - 'verenigingen/**/*.py'\n"
            "      # a comment explaining the next line\n"
            "      - 'scripts/migration/**/*.py'\n"
            "  pull_request:\n"
            "    paths:\n"
            "      - 'verenigingen/**/*.py'\n"
        )
        self.assertEqual(
            wpf.extract_trigger_paths(text, "push"),
            ["verenigingen/**/*.py", "scripts/migration/**/*.py"],
        )

    def test_trailing_comment_on_a_quoted_item_is_stripped(self):
        """#1560: `- 'path'  # why` must resolve to `path`, not the whole
        remaining line (quotes, spaces and comment included)."""
        text = (
            "on:\n"
            "  push:\n"
            "    paths:\n"
            "      - 'scripts/validation/some_file.py'  # explains why this entry exists\n"
        )
        self.assertEqual(
            wpf.extract_trigger_paths(text, "push"),
            ["scripts/validation/some_file.py"],
        )

    def test_trailing_comment_on_a_double_quoted_item_is_stripped(self):
        text = (
            "on:\n"
            "  push:\n"
            "    paths:\n"
            '      - "scripts/validation/some_file.py"  # why\n'
        )
        self.assertEqual(
            wpf.extract_trigger_paths(text, "push"),
            ["scripts/validation/some_file.py"],
        )

    def test_trailing_comment_on_an_unquoted_item_is_stripped(self):
        text = "on:\n  push:\n    paths:\n      - scripts/x.py  # why\n"
        self.assertEqual(wpf.extract_trigger_paths(text, "push"), ["scripts/x.py"])

    def test_hash_inside_quotes_is_not_treated_as_a_comment_marker(self):
        """A literal `#` inside the quoted path itself is part of the value,
        even though a real (separate) trailing comment follows it -- both
        must be handled without the inner `#` being mistaken for the start
        of the comment."""
        text = (
            "on:\n"
            "  push:\n"
            "    paths:\n"
            "      - 'scripts/some#file.py'  # comment too\n"
        )
        self.assertEqual(wpf.extract_trigger_paths(text, "push"), ["scripts/some#file.py"])

    def test_unquoted_hash_without_preceding_space_is_part_of_the_scalar(self):
        """YAML only starts a comment when `#` is preceded by whitespace (or
        is the first character); glued to the preceding text it is ordinary
        scalar content, not a comment marker -- verified against
        `yaml.safe_load` in TestExtractTriggerPathsAgainstRealYAML below."""
        text = "on:\n  push:\n    paths:\n      - scripts/x.py#notcomment\n"
        self.assertEqual(
            wpf.extract_trigger_paths(text, "push"), ["scripts/x.py#notcomment"]
        )

    def test_hash_immediately_after_closing_quote_is_still_a_comment(self):
        """No space needed between a closing quote and `#` for YAML to treat
        it as a comment -- measured with `yaml.safe_load`, not assumed."""
        text = "on:\n  push:\n    paths:\n      - 'scripts/x.py'#notcomment\n"
        self.assertEqual(wpf.extract_trigger_paths(text, "push"), ["scripts/x.py"])


def _import_yaml_or_fail_in_ci(testcase, ci=None, importer=importlib.import_module):
    """Return the `yaml` module. Where it is missing: FAIL when running under CI
    (GitHub Actions sets `CI=true`), skip otherwise (#1585).

    The cross-check below used to `skipTest` unconditionally, and a skip reads as
    neither pass nor fail, so for as long as the Code Validation job lacked PyYAML
    the check never ran in the one place that gates merges and nobody saw it. The
    job now installs PyYAML; this makes its removal loud instead of silent. A
    contributor without PyYAML locally still gets a skip. `ci`/`importer` are
    parameters only so the guard itself can be tested."""
    ci = os.environ.get("CI") if ci is None else ci
    try:
        return importer("yaml")
    except ImportError:
        if ci:
            testcase.fail(
                "PyYAML is not installed but CI is set: the YAML cross-check would be "
                "silently skipped (#1585). Install PyYAML in the Code Validation job."
            )
        testcase.skipTest("PyYAML not installed in this environment")


class TestExtractTriggerPathsAgainstRealYAML(unittest.TestCase):
    """Cross-check against PyYAML itself rather than a reading of the YAML
    spec. The scanner itself stays stdlib-only (see the module docstring), but
    the Code Validation job installs PyYAML for this test (#1585), so this runs
    in CI; without PyYAML it skips locally and FAILS under CI=true."""

    def _assert_matches_yaml(self, item_line: str):
        yaml = _import_yaml_or_fail_in_ci(self)
        text = f"on:\n  push:\n    paths:\n      {item_line}\n"
        expected = yaml.safe_load(text)[True]["push"]["paths"]
        self.assertEqual(wpf.extract_trigger_paths(text, "push"), expected)

    def test_single_quoted_trailing_comment(self):
        self._assert_matches_yaml("- 'scripts/x.py'  # why")

    def test_double_quoted_trailing_comment(self):
        self._assert_matches_yaml('- "scripts/x.py"  # why')

    def test_unquoted_trailing_comment(self):
        self._assert_matches_yaml("- scripts/x.py  # why")

    def test_hash_inside_single_quotes(self):
        self._assert_matches_yaml("- 'scripts/some#file.py'  # comment too")

    def test_hash_inside_double_quotes(self):
        self._assert_matches_yaml('- "scripts/some#file.py"  # comment too')

    def test_hash_no_preceding_space_unquoted(self):
        self._assert_matches_yaml("- scripts/x.py#notcomment")

    def test_hash_no_preceding_space_after_quote(self):
        self._assert_matches_yaml("- 'scripts/x.py'#notcomment")

    def test_real_workflow_files_paths_match_yaml(self):
        """Scan every real `.github/workflows/*.yml`'s `on.push`/
        `on.pull_request` `paths:` and compare the scanner's output against
        `yaml.safe_load`, catching any divergence the specific cases above
        did not anticipate. `on:` parses as the boolean key `True` in
        PyYAML, not the string `"on"` -- measured, see this class's
        docstring."""
        yaml = _import_yaml_or_fail_in_ci(self)
        workflows_dir = wpf.REPO_ROOT / ".github" / "workflows"
        for wf_path in sorted(workflows_dir.glob("*.yml")):
            text = wf_path.read_text()
            data = yaml.safe_load(text)
            on = data.get(True) if isinstance(data, dict) else None
            if not isinstance(on, dict):
                continue
            for trigger in ("push", "pull_request"):
                trig = on.get(trigger)
                expected = trig.get("paths", []) if isinstance(trig, dict) else []
                with self.subTest(file=wf_path.name, trigger=trigger):
                    self.assertEqual(wpf.extract_trigger_paths(text, trigger), expected)


class TestYamlImportGuard(unittest.TestCase):
    """#1585: the missing-PyYAML guard of the cross-check class."""

    @staticmethod
    def _no_yaml(name):
        raise ImportError(name)

    def test_missing_yaml_fails_under_ci(self):
        # A SkipTest here must be a RED, not a skip: SkipTest is not a failureException,
        # so without this wrapper a guard that skips under CI would skip THIS test too.
        try:
            with self.assertRaises(self.failureException) as ctx:
                _import_yaml_or_fail_in_ci(self, ci="true", importer=self._no_yaml)
        except unittest.SkipTest:
            self.fail("guard skipped instead of failing under CI")
        self.assertIn("#1585", str(ctx.exception))

    def test_missing_yaml_skips_outside_ci(self):
        with self.assertRaises(unittest.SkipTest):
            _import_yaml_or_fail_in_ci(self, ci="", importer=self._no_yaml)

    def test_present_yaml_is_returned(self):
        sentinel = object()
        self.assertIs(_import_yaml_or_fail_in_ci(self, ci="true", importer=lambda n: sentinel), sentinel)


class TestSysPathHackAndImportlibDetection(unittest.TestCase):
    """#1550: unit-level coverage for the two new shapes `_scripts_files_imported_by`
    can now see, isolated from the real repo tree (a fake `scripts/` under a tempdir,
    with `wpf.REPO_ROOT` patched to it) so a real file moving/disappearing can never
    flip these for the wrong reason, and so the resolution TARGET is one this test
    controls rather than borrowing a real validator that could change shape."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        (self.root / "scripts" / "validation").mkdir(parents=True)
        (self.root / "scripts" / "validation" / "widget_validator.py").write_text("VALUE = 1\n")
        patcher = unittest.mock.patch.object(wpf, "REPO_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _scan(self, source: str) -> set[str]:
        probe = self.root / "probe_test.py"
        probe.write_text(source)
        return _scripts_files_imported_by(probe)

    def test_sys_path_hack_plus_bare_import_is_detected(self):
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'
            "import widget_validator  # noqa: E402\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_sys_path_hack_plus_bare_from_import_is_detected(self):
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'
            "from widget_validator import VALUE  # noqa: E402\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_if_guarded_insert_pairs_with_the_statement_after_the_if(self):
        """Mirrors verenigingen/tests/unit/test_zabbix_churn_metric.py's
        `if _DIR not in sys.path: sys.path.insert(...)` idiom, where the paired
        bare import is the `If` node's own next SIBLING, not inside its body."""
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            '_DIR = str(APP_ROOT / "scripts" / "validation")\n'
            "if _DIR not in sys.path:\n"
            "    sys.path.insert(0, _DIR)\n"
            "\n"
            "import widget_validator  # noqa: E402\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_os_path_join_and_abspath_wrapper_is_detected(self):
        """Mirrors verenigingen/tests/integration/
        test_permission_bypass_elimination_validation.py's
        `os.path.abspath(os.path.join(..., "..", "scripts", "validation"))` shape."""
        found = self._scan(
            "import os\n"
            "import sys\n"
            "validation_dir = os.path.abspath(\n"
            '    os.path.join("/some/opaque/prefix", "..", "scripts", "validation")\n'
            ")\n"
            "sys.path.append(validation_dir)\n"
            "\n"
            "from widget_validator import VALUE\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_try_except_import_error_shape_is_detected(self):
        """Mirrors verenigingen/tests/test_runner.py: the sys.path call sits at
        module level, and the real import is nested inside a `try: ... except
        ImportError: ...` TWO constructs away, not "the very next statement"."""
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'
            "\n"
            "try:\n"
            "    from widget_validator import VALUE\n"
            "except ImportError:\n"
            "    import unittest\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_two_statements_later_is_still_detected(self):
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'
            "SOME_UNRELATED_CONSTANT = 42\n"
            "another_unrelated_call = str(SOME_UNRELATED_CONSTANT)\n"
            "import widget_validator\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_stdlib_import_between_hack_and_real_import_does_not_crash(self):
        """A false-alarm CRASH is as bad as a silent miss: an ordinary stdlib
        import sitting between the sys.path call and the real one (isort
        reordering, a debug `import json`, ...) must not make the scan raise,
        and the real dependency must still be found."""
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'
            "import json\n"
            "import widget_validator\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_alias_reassigned_later_does_not_lose_the_dependency(self):
        """`DIR` is resolved to the assignment NEAREST BEFORE the sys.path call
        that uses it -- a later, unrelated reassignment of the same name (for
        something else entirely) must not steal the dependency away."""
        found = self._scan(
            "import sys\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            'DIR = APP_ROOT / "scripts" / "validation"\n'
            "sys.path.insert(0, str(DIR))\n"
            "import widget_validator\n"
            "\n"
            "# Later, unrelated reuse of the same name for something else entirely.\n"
            'DIR = APP_ROOT / "other"\n'
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_missing_target_directory_is_quiet_until_it_and_the_module_exist(self):
        """Mirrors verenigingen/tests/test_runner.py's `scripts/testing/runners/`,
        which does not exist on disk: the scan must stay quiet (no dependency,
        no raise) while the directory is missing, matching the importlib
        detector's convention for a target that was never created -- and must
        detect the dependency once that directory and module are created."""
        source = (
            "import sys\n"
            "import os\n"
            "\n"
            "scripts_path = os.path.join(\n"
            "    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),\n"
            "    'scripts', 'sub', 'runners',\n"
            ")\n"
            "if scripts_path not in sys.path:\n"
            "    sys.path.insert(0, scripts_path)\n"
            "\n"
            "try:\n"
            "    from enhanced_test_runner import *\n"
            "except ImportError:\n"
            "    import unittest\n"
        )
        self.assertEqual(self._scan(source), set())

        (self.root / "scripts" / "sub" / "runners").mkdir(parents=True)
        (self.root / "scripts" / "sub" / "runners" / "enhanced_test_runner.py").write_text(
            "VALUE = 1\n"
        )
        self.assertEqual(
            self._scan(source), {"scripts.sub.runners.enhanced_test_runner"}
        )

    def test_control_a_literal_scripts_substring_with_no_real_syspath_hack_is_not_flagged(self):
        """The plausible WRONG fix is matching the literal string "scripts" anywhere
        in the file. Here "scripts/validation" appears only inside a string constant
        (never inside a `sys.path` call), and the `sys.path.insert` call that DOES run
        targets an unrelated directory -- a substring-matching scan would wrongly flag
        `widget_validator` anyway; the structural scan must not."""
        found = self._scan(
            "import sys\n"
            'DESCRIPTION = "See scripts/validation for details."\n'
            'sys.path.insert(0, "/some/unrelated/dir")\n'
            "import widget_validator\n"
        )
        self.assertEqual(found, set())

    def test_fails_loud_when_the_paired_bare_import_does_not_resolve(self):
        """Fail-loud principle (#1550): a sys.path hack that structurally targets a
        scripts/ directory, paired with a bare import that does NOT resolve under it,
        must never silently look like "no scripts/ dependency" -- that is exactly the
        gap #1550 was filed for, one level further in."""
        with self.assertRaises(AssertionError):
            self._scan(
                "import sys\n"
                "from pathlib import Path\n"
                'APP_ROOT = Path(__file__).resolve().parents[1]\n'
                'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'
                "import totally_nonexistent_validator  # noqa: E402\n"
            )

    def test_importlib_spec_from_file_location_is_detected(self):
        found = self._scan(
            "import importlib.util\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            '_PATH = APP_ROOT / "scripts" / "validation" / "widget_validator.py"\n'
            '_spec = importlib.util.spec_from_file_location("widget_validator", _PATH)\n'
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_importlib_spec_from_file_location_for_a_missing_file_is_not_flagged(self):
        """Mirrors verenigingen/tests/backend/validation/test_validation_regression.py's
        reference to a `field_validator.py` that was never created: the path is fully
        literal and resolvable, it just does not exist on disk, matching this module's
        existing quiet-skip convention for `_module_to_path(...).is_file()`."""
        found = self._scan(
            "import importlib.util\n"
            "from pathlib import Path\n"
            'APP_ROOT = Path(__file__).resolve().parents[1]\n'
            '_PATH = APP_ROOT / "scripts" / "validation" / "does_not_exist.py"\n'
            '_spec = importlib.util.spec_from_file_location("x", _PATH)\n'
        )
        self.assertEqual(found, set())


class TestSysPathHackScopeSplitAndDeadBranches(TestSysPathHackAndImportlibDetection):
    """#1570: the two shapes the same-scope flattened scan modelled wrongly,
    each failing loud for the WRONG reason. Reuses the parent's fake
    `scripts/` tree (inherited tests are skipped via the empty-list trick
    below so they do not run twice)."""

    _HACK = (
        "import sys\n"
        "from pathlib import Path\n"
        'APP_ROOT = Path(__file__).resolve().parents[1]\n'
    )
    _INSERT = 'sys.path.insert(0, str(APP_ROOT / "scripts" / "validation"))\n'

    def test_module_level_hack_with_import_in_a_function_is_detected(self):
        found = self._scan(
            self._HACK
            + self._INSERT
            + "def _load():\n"
            "    import widget_validator\n"
            "    return widget_validator\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_setupclass_hack_with_import_in_a_sibling_method_is_detected(self):
        found = self._scan(
            self._HACK
            + "class T:\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            f"        {self._INSERT}"
            "    def test_x(self):\n"
            "        import widget_validator\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_control_module_hack_with_no_resolving_import_anywhere_still_fails_loud(self):
        with self.assertRaises(AssertionError):
            self._scan(
                self._HACK
                + self._INSERT
                + "def _load():\n"
                "    import totally_nonexistent_validator\n"
            )

    def test_control_setupclass_hack_with_no_resolving_import_still_fails_loud(self):
        with self.assertRaises(AssertionError):
            self._scan(
                self._HACK
                + "class T:\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                f"        {self._INSERT}"
                "    def test_x(self):\n"
                "        import totally_nonexistent_validator\n"
            )

    def test_every_resolving_import_after_one_hack_is_found_not_just_the_first(self):
        (self.root / "scripts" / "validation" / "second_validator.py").write_text("VALUE = 2\n")
        found = self._scan(
            self._HACK
            + self._INSERT
            + "import widget_validator\n"
            "import second_validator\n"
        )
        self.assertEqual(
            found,
            {"scripts.validation.widget_validator", "scripts.validation.second_validator"},
        )

    def test_control_setupclass_hack_does_not_borrow_another_classes_import(self):
        """Bridging is per class: class V's resolving import must not satisfy
        class U's hack (a whole-file bridge would mask the broken U)."""
        with self.assertRaises(AssertionError):
            self._scan(
                self._HACK
                + "class U:\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                f"        {self._INSERT}"
                "class V:\n"
                "    def test_x(self):\n"
                "        import widget_validator\n"
            )

    def test_control_plain_function_hack_does_not_borrow_an_unrelated_function_import(self):
        """A hack inside a free function has no bridge: another function's
        resolving import must not satisfy it (over-bridging would hide a
        broken hack)."""
        with self.assertRaises(AssertionError):
            self._scan(
                self._HACK
                + "def a():\n"
                f"    {self._INSERT}"
                "def b():\n"
                "    import widget_validator\n"
            )

    def test_hack_inside_type_checking_block_is_not_reported(self):
        found = self._scan(
            self._HACK
            + "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            f"    {self._INSERT}"
            "    import totally_nonexistent_validator\n"
        )
        self.assertEqual(found, set())

    def test_hack_inside_if_false_block_is_not_reported(self):
        found = self._scan(
            self._HACK
            + "if False:\n"
            f"    {self._INSERT}"
            "    import totally_nonexistent_validator\n"
        )
        self.assertEqual(found, set())

    def test_import_inside_dead_block_does_not_satisfy_a_live_hack(self):
        """The dead body's import must not count as a resolution candidate
        either: a live hack whose only 'resolving' import sits in
        `if TYPE_CHECKING:` serves nothing at runtime, so it fails loud."""
        with self.assertRaises(AssertionError):
            self._scan(
                self._HACK
                + "import typing\n"
                + self._INSERT
                + "if typing.TYPE_CHECKING:\n"
                "    import widget_validator\n"
            )

    def test_else_branch_of_a_dead_if_is_still_live(self):
        found = self._scan(
            self._HACK
            + "if False:\n"
            "    pass\n"
            "else:\n"
            f"    {self._INSERT}"
            "    import widget_validator\n"
        )
        self.assertEqual(found, {"scripts.validation.widget_validator"})

    def test_control_real_unresolved_hack_inside_a_live_if_still_fails_loud(self):
        with self.assertRaises(AssertionError):
            self._scan(
                self._HACK
                + "import os\n"
                "if os.name:\n"
                f"    {self._INSERT}"
                "    import totally_nonexistent_validator\n"
            )


# Do not re-run the parent's inherited tests under this subclass.
for _inherited in [n for n in dir(TestSysPathHackAndImportlibDetection) if n.startswith("test_")]:
    if _inherited not in TestSysPathHackScopeSplitAndDeadBranches.__dict__:
        setattr(TestSysPathHackScopeSplitAndDeadBranches, _inherited, None)
del _inherited


class TestServerTestsWorkflowCoversScriptsImportedByTests(unittest.TestCase):
    def setUp(self):
        self.text = _WORKFLOW_PATH.read_text()
        self.targets = _scripts_files_imported_under_tests()

    def test_control_known_import_set_has_not_silently_changed(self):
        """Guards the scan itself: if this ever fails, either a new
        scripts/ import needs a filter entry (update the known set once
        you've added it below AND to the workflow), or the AST scan broke
        and is no longer finding the real imports -- either way, a human
        needs to look, not have the coverage tests below start silently
        checking a different (possibly empty) set."""
        self.assertEqual(
            set(self.targets), _KNOWN_SCRIPTS_FILES_IMPORTED_UNDER_TESTS
        )

    # #2184 flip: server-tests.yml now has NO `paths:` on any trigger (the suite runs per
    # merge-queue batch, and a path-skipped workflow cannot report the required Test Summary).
    # An absent filter covers every file, so these pass trivially today and re-arm the moment
    # a `paths:` list comes back. Control: test_workflow_merge_group_readiness's
    # test_no_trigger_carries_a_path_filter fails if one does, so the two cannot both drift.
    def test_push_paths_cover_every_scripts_file_tests_import(self):
        paths = wpf.extract_trigger_paths(self.text, "push")
        if not paths:
            self.skipTest("server-tests.yml has no push.paths: nothing is filtered out (#2184)")
        for target in self.targets:
            with self.subTest(target=target):
                self.assertTrue(
                    wpf.path_matches_any(target, paths),
                    f"push.paths does not cover {target!r} -- a trunk push touching only "
                    f"this file would not run the server suite that tests it",
                )

    def test_pull_request_paths_cover_every_scripts_file_tests_import(self):
        paths = wpf.extract_trigger_paths(self.text, "pull_request")
        if not paths:
            self.skipTest("server-tests.yml has no pull_request.paths: every file reaches Test Summary (#2184)")
        for target in self.targets:
            with self.subTest(target=target):
                self.assertTrue(
                    wpf.path_matches_any(target, paths),
                    f"pull_request.paths does not cover {target!r}",
                )


if __name__ == "__main__":
    unittest.main()
