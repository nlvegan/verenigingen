#!/usr/bin/env python3
"""Unit tests for scripts/validation/critical_operation_rule_orphan_validator.py.

Pure-Python (no bench/site needed): each case builds a throwaway fake "repo
root" containing its own verenigingen/fixtures/*.json and a handful of .py
files, then runs find_orphans() against it. Run with:
    python -m pytest scripts/validation/tests/test_critical_operation_rule_orphan_validator.py
or plain:
    python scripts/validation/tests/test_critical_operation_rule_orphan_validator.py
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "critical_operation_rule_orphan_validator.py"
_spec = importlib.util.spec_from_file_location("critical_operation_rule_orphan_validator", _MOD_PATH)
corov = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = corov
_spec.loader.exec_module(corov)


def _build_fake_repo(tmp_dir: Path, fixture_rows: dict, py_files: dict) -> Path:
    """fixture_rows: {fixture_filename: [operation_name, ...]}
    py_files: {relative_path: source_text} -- relative to `tmp_dir` itself, so
        a path must include its scan-root prefix, e.g. "verenigingen/api/foo.py"
        or "scripts/database/create_sepa_indexes.py".
    """
    fixtures_dir = tmp_dir / "verenigingen" / "fixtures"
    fixtures_dir.mkdir(parents=True)
    for fname, op_names in fixture_rows.items():
        rows = [{"doctype": "Critical Operation Rule", "name": op, "operation_name": op} for op in op_names]
        (fixtures_dir / fname).write_text(json.dumps(rows))

    for rel_path, source in py_files.items():
        full = tmp_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(source)

    return tmp_dir


class FindOrphansTest(unittest.TestCase):
    """The validator must flag a rule whose operation_name has no matching def,
    and must NOT flag one that does (or that is on the allowlist)."""

    def test_operation_name_with_no_matching_def_is_orphaned(self):
        with tempfile.TemporaryDirectory() as d:
            root = _build_fake_repo(
                Path(d),
                fixture_rows={"critical_operation_rule.json": ["deleted_long_ago_function"]},
                py_files={"verenigingen/api/foo.py": "def some_other_function():\n    pass\n"},
            )
            orphans = corov.find_orphans(root)
            self.assertEqual(
                orphans,
                {"critical_operation_rule.json::deleted_long_ago_function": "deleted_long_ago_function"},
            )

    def test_operation_name_matching_a_live_def_is_not_orphaned(self):
        with tempfile.TemporaryDirectory() as d:
            root = _build_fake_repo(
                Path(d),
                fixture_rows={"critical_operation_rule.json": ["submit_sepa_batch"]},
                py_files={
                    "verenigingen/api/sepa.py": (
                        "@frappe.whitelist()\n"
                        "@critical_api()\n"
                        "def submit_sepa_batch(batch_id):\n"
                        "    pass\n"
                    )
                },
            )
            orphans = corov.find_orphans(root)
            self.assertEqual(orphans, {})

    def test_generic_api_fallback_is_allowlisted_despite_no_def(self):
        with tempfile.TemporaryDirectory() as d:
            root = _build_fake_repo(
                Path(d),
                fixture_rows={"critical_operation_rule.json": ["_generic_api_fallback"]},
                py_files={"verenigingen/api/foo.py": "def unrelated():\n    pass\n"},
            )
            orphans = corov.find_orphans(root)
            self.assertEqual(orphans, {})

    def test_orphan_in_a_sibling_fixture_file_is_also_found(self):
        """The gap #1033 itself flagged: three sibling fixture files exist besides
        critical_operation_rule.json, and a census that only reads the main file
        misses orphans living in the other three."""
        with tempfile.TemporaryDirectory() as d:
            root = _build_fake_repo(
                Path(d),
                fixture_rows={
                    "critical_operation_rule.json": [],
                    "critical_operation_rule_ponto_debug.json": ["renamed_away_ponto_helper"],
                },
                py_files={"verenigingen/api/foo.py": "def some_other_function():\n    pass\n"},
            )
            orphans = corov.find_orphans(root)
            self.assertEqual(
                orphans,
                {
                    "critical_operation_rule_ponto_debug.json::renamed_away_ponto_helper": (
                        "renamed_away_ponto_helper"
                    )
                },
            )

    def test_def_under_scripts_root_is_not_orphaned(self):
        """Regression: `scripts/` is a real importable package at the app root
        (its own __init__.py; `import scripts` resolves from <bench>/sites)
        holding whitelisted, security-decorated endpoints of its own
        (e.g. scripts.database.create_sepa_indexes). A validator that only
        scanned verenigingen/ mislabelled 122 such live functions as orphans
        (11% of the baseline) -- caught by a skeptical review before merge.
        """
        with tempfile.TemporaryDirectory() as d:
            root = _build_fake_repo(
                Path(d),
                fixture_rows={"critical_operation_rule.json": ["create_sepa_indexes_api"]},
                py_files={
                    "scripts/database/create_sepa_indexes.py": (
                        "@frappe.whitelist()\n"
                        "@critical_api()\n"
                        "def create_sepa_indexes_api():\n"
                        "    pass\n"
                    )
                },
            )
            orphans = corov.find_orphans(root)
            self.assertEqual(orphans, {})

    def test_matching_is_by_bare_name_not_qualified_path(self):
        """rate_limit_engine.py:96 keys off operation_key.split('.')[-1] -- the
        BARE function name -- so a def nested arbitrarily deep still counts as a
        match, matching the runtime behaviour exactly."""
        with tempfile.TemporaryDirectory() as d:
            root = _build_fake_repo(
                Path(d),
                fixture_rows={"critical_operation_rule.json": ["get_dashboard_stats"]},
                py_files={
                    "verenigingen/deep/nested/module.py": (
                        "class Foo:\n" "    def get_dashboard_stats(self):\n" "        pass\n"
                    )
                },
            )
            orphans = corov.find_orphans(root)
            self.assertEqual(orphans, {})


def _string_literals_in_app_code(root: Path) -> set:
    """Every str constant in .py under <root>/verenigingen, skipping tests and
    patches: both merely mention a row by name (a patch seeds/prunes it) without
    reading it, so they would keep the control green after the reader is gone."""
    import ast

    found = set()
    for path in (root / "verenigingen").rglob("*.py"):
        if {"tests", "patches"} & set(path.relative_to(root).parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        found.update(
            n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
        )
    return found


def _tick_key_names_in_app_code(root: Path) -> set:
    """Names the engine is actually TICKED under: the trailing segment of an
    f"{__name__}.<name>" key that reaches ``check_rate_limit`` (directly, or via a
    local variable in the same function). Same skips as the literal scan.

    A bare string constant is not enough for an allowlist reader (#3276): the
    fail-closed ``frappe.db.exists`` guard or any stray literal carries the name
    too, and renaming only the tick key would drop the limit to
    ``_generic_api_fallback`` while a literal scan stayed green."""
    import ast

    def key_name(node):
        # f"{__name__}.<name>" -> "<name>"
        if not (isinstance(node, ast.JoinedStr) and len(node.values) == 2):
            return None
        head, tail = node.values
        if not (
            isinstance(head, ast.FormattedValue)
            and isinstance(head.value, ast.Name)
            and head.value.id == "__name__"
            and isinstance(tail, ast.Constant)
            and isinstance(tail.value, str)
            and tail.value.startswith(".")
        ):
            return None
        return tail.value[1:]

    found = set()
    for path in (root / "verenigingen").rglob("*.py"):
        if {"tests", "patches"} & set(path.relative_to(root).parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            bound = {}
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and key_name(n.value):
                    for t in n.targets:
                        if isinstance(t, ast.Name):
                            bound[t.id] = key_name(n.value)
            for n in ast.walk(fn):
                if not (isinstance(n, ast.Call) and n.args):
                    continue
                f = n.func
                if (getattr(f, "attr", None) or getattr(f, "id", None)) != "check_rate_limit":
                    continue
                arg = n.args[0]
                name = key_name(arg) or (bound.get(arg.id) if isinstance(arg, ast.Name) else None)
                if name:
                    found.add(name)
    return found


class AllowlistReadersExistTest(unittest.TestCase):
    def test_every_allowlisted_name_other_than_the_fallback_is_a_rate_limit_tick_key(self):
        keys = _tick_key_names_in_app_code(corov.REPO_ROOT)
        for name in sorted(corov.ALLOWLIST - {"_generic_api_fallback"}):
            # assertTrue, not assertIn: a failing assertIn dumps the whole set.
            self.assertTrue(name in keys, f"ALLOWLIST entry {name!r} is not ticked via check_rate_limit")

    def _scan_tick_keys_3276(self, source: str) -> set:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "verenigingen").mkdir()
            (root / "verenigingen" / "a.py").write_text(source)
            return _tick_key_names_in_app_code(root)

    def test_control_tick_key_via_variable_is_found(self):
        src = 'def f(e):\n    key = f"{__name__}.the_name"\n    return e.check_rate_limit(key)\n'
        self.assertTrue("the_name" in self._scan_tick_keys_3276(src))

    def test_control_renamed_tick_key_with_the_other_literal_left_is_not_found(self):
        # The #3276 mutant: only the key renamed; the db.exists literal remains.
        src = (
            "def f(e, frappe):\n"
            '    frappe.db.exists("Critical Operation Rule", {"operation_name": "the_name"})\n'
            '    key = f"{__name__}.renamed"\n'
            "    return e.check_rate_limit(key)\n"
        )
        keys = self._scan_tick_keys_3276(src)
        self.assertTrue("renamed" in keys)
        self.assertFalse("the_name" in keys)

    def test_control_stray_fstring_not_reaching_check_rate_limit_is_not_found(self):
        src = 'def f():\n    key = f"{__name__}.the_name"\n    return key\n'
        self.assertFalse("the_name" in self._scan_tick_keys_3276(src))


class NewFindingsTest(unittest.TestCase):
    """The baseline comparison itself: a key not in the baseline is 'new'."""

    def test_orphan_already_in_baseline_is_not_new(self):
        orphans = {"critical_operation_rule.json::old_orphan": "old_orphan"}
        baseline = {"critical_operation_rule.json::old_orphan": 1}
        self.assertEqual(corov.new_findings(orphans, baseline), {})

    def test_orphan_not_in_baseline_is_new(self):
        orphans = {"critical_operation_rule.json::fresh_orphan": "fresh_orphan"}
        baseline = {}
        self.assertEqual(
            corov.new_findings(orphans, baseline),
            {"critical_operation_rule.json::fresh_orphan": "fresh_orphan"},
        )


if __name__ == "__main__":
    unittest.main()
