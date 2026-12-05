#!/usr/bin/env python3
"""#1062: three production/ validators must resolve the app from their own location.

``template_field_validator`` (a pre-commit hook), ``doctype_field_analyzer`` and
``field_reference_validator`` (manual stage) hardcoded ``/home/frappe/frappe-bench/apps/
verenigingen``, which exists on no bench here or in CI. They loaded 0 DocTypes and flagged
nothing (the template validator printed "No JavaScript issues found" for a field that does
not exist). The two manual ones also could not import ``doctype_loader`` at all (wrong
sys.path), so they crashed before reaching the path. Same defect class as #2955.

Each test runs the real script as a subprocess from an unrelated cwd against a seeded file
(inside the checkout) naming a field that does not exist, plus a control file naming a real
field that must NOT be reported.

Run with:
    python -m unittest scripts.validation.tests.test_production_validators_resolve_own_app_1062
"""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_PROD = _REPO / "scripts" / "validation" / "production"
_TEMPLATE = _PROD / "template_field_validator.py"
_ANALYZER = _PROD / "doctype_field_analyzer.py"
_REFERENCE = _PROD / "field_reference_validator.py"
_BOGUS = "no_such_field_1062"
# A name with a close real neighbour (Member.status) is reported as HIGH confidence, the only tier
# field_reference_validator prints per finding; a name with no neighbour is silently demoted to low.
_BOGUS_REF = "newsletter_status_1062"
_MIN_DOCTYPES = 100  # far below the real ~1200, far above the 0 the hardcoded path gave

_JS = """frappe.call({
	method: 'frappe.client.get_list',
	args: {doctype: 'Chapter Board Member', fields: ['parent', '%s']},
});
"""
_ATTR_PY = """import frappe


def attr_case(name):
    chapter = frappe.get_doc("Chapter", name)
    return chapter.%s
"""
_FILTER_PY = """import frappe


def filter_case():
    return frappe.get_all(
        "Member",
        filters={"%s": ["in", ["a", "b"]]},
        fields=["name"],
    )
"""
_RUN_KW_1062 = dict(cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=600)


def _run_validator_1062(script, *args):
    return subprocess.run([sys.executable, str(script), *map(str, args)], **_RUN_KW_1062)


def _doctypes_loaded_1062(case, output):
    match = re.search(r"[Ll]oaded (\d+) doctypes", output)
    case.assertIsNotNone(match, f"no 'loaded N doctypes' line in: {output[:500]}")
    return int(match.group(1))


class TestProductionValidatorsResolveOwnApp1062(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Inside the checkout (the validators scan the app root); no dot prefix, which some skip.
        cls._tmp = tempfile.TemporaryDirectory(dir=_REPO, prefix="seed1062_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.dir = Path(cls._tmp.name)

    def _write_seed_1062(self, name, text):
        path = self.dir / name
        path.write_text(text)
        return path

    def test_template_validator_flags_unknown_field_and_spares_real_one(self):
        bad = self._write_seed_1062("bad.js", _JS % _BOGUS)
        good = self._write_seed_1062("good.js", _JS % "chapter_role")
        out = _run_validator_1062(_TEMPLATE, bad).stdout
        self.assertGreaterEqual(_doctypes_loaded_1062(self, out), _MIN_DOCTYPES, out[:500])
        self.assertIn(_BOGUS, out)
        out = _run_validator_1062(_TEMPLATE, good).stdout
        self.assertGreaterEqual(_doctypes_loaded_1062(self, out), _MIN_DOCTYPES, out[:500])
        self.assertNotIn("not found in", out)

    def test_doctype_field_analyzer_flags_unknown_field_and_spares_real_one(self):
        bad = self._write_seed_1062("bad_attr.py", _ATTR_PY % _BOGUS)
        good = self._write_seed_1062("good_attr.py", _ATTR_PY % "region")
        rel = lambda p: p.relative_to(_REPO)  # noqa: E731  (the analyzer takes app-relative paths)
        out = _run_validator_1062(_ANALYZER, rel(bad)).stdout
        self.assertGreaterEqual(_doctypes_loaded_1062(self, out), _MIN_DOCTYPES, out[:500])
        self.assertIn(f"{_BOGUS} not in Chapter", out)
        out = _run_validator_1062(_ANALYZER, rel(good)).stdout
        self.assertIn("No field reference issues found", out)

    def test_field_reference_validator_flags_unknown_field_and_spares_real_one(self):
        self._write_seed_1062("bad_filter.py", _FILTER_PY % _BOGUS_REF)
        self._write_seed_1062("good_filter.py", _FILTER_PY % "first_name")
        result = _run_validator_1062(_REFERENCE)  # whole-tree, takes no file arguments
        out = result.stdout
        self.assertGreaterEqual(_doctypes_loaded_1062(self, out), _MIN_DOCTYPES, out[:500])
        self.assertIn(f"Field '{_BOGUS_REF}' in filter dictionary does not exist in 'Member'", out)
        self.assertNotIn("good_filter.py", out)

    def test_no_hardcoded_home_frappe_path_remains(self):
        for script in (_TEMPLATE, _ANALYZER, _REFERENCE):
            self.assertNotIn("/home/frappe/", script.read_text(), script.name)


if __name__ == "__main__":
    unittest.main()
