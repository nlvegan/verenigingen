#!/usr/bin/env python3
"""#3844: wired validator hooks must resolve the app from their own location.

``method_resolution_validator`` (pre-commit fast-method-validator + pre-push
method-resolution-validator), ``frappe_api_confidence_validator`` (pre-commit) and
``unified_validation_engine`` (manual) hardcoded ``/home/frappe/frappe-bench/apps/verenigingen``,
which exists on no bench here or in CI: 0 DocTypes loaded and nothing flagged. The engine also
crashed on import (``doctype_loader`` is in scripts/validation, not framework/). Same class as
#2955 and #1062.

The exact-root tests capture the app path each script hands on, so parents[N+-1] mutants go red
(a subprocess run alone cannot tell the checkout root from a neighbouring directory). The
behavioural tests run the real script on a seeded file (given by absolute path: the scripts
cannot report on a relative one, which is a separate defect).

Run with:
    python -m unittest scripts.validation.tests.test_wired_validators_resolve_own_app_3844
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_VAL = _REPO / "scripts" / "validation"
_METHOD = _VAL / "archived" / "method_resolution_validator.py"
_API = _VAL / "archived" / "frappe_api_confidence_validator.py"
_ENGINE = _VAL / "framework" / "unified_validation_engine.py"
_BOGUS_3844 = "no_such_field_3844"
_MIN_DOCTYPES_3844 = 100  # far below the real ~1200, far above the 0 the hardcoded path gave

_SEED_3844 = """import frappe


def seeded_case():
    frappe.get_docs("Member")
    return frappe.get_all("Member", fields=["name", "%s"])
""" % _BOGUS_3844


def _run_script_3844(script, *args):
    return subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=600,
    )


class _Stop3844(Exception):
    pass


class TestWiredValidatorsResolveOwnApp3844(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=_REPO, prefix="seed3844_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.seed = Path(cls._tmp.name) / "seeded.py"
        cls.seed.write_text(_SEED_3844)

    def _captured_app_path_3844(self, script, class_name):
        spec = importlib.util.spec_from_file_location(f"{script.stem}_3844", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        def _capture(app_path, *args, **kwargs):
            raise _Stop3844(app_path)

        setattr(module, class_name, _capture)
        old_argv = sys.argv
        sys.argv = [str(script)]
        try:
            with self.assertRaises(_Stop3844) as caught:
                module.main()
        finally:
            sys.argv = old_argv
        return Path(caught.exception.args[0])

    def test_method_validator_builds_on_the_checkout_root(self):
        self.assertEqual(self._captured_app_path_3844(_METHOD, "MethodResolutionValidator"), _REPO)

    def test_api_confidence_validator_builds_on_the_checkout_root(self):
        self.assertEqual(self._captured_app_path_3844(_API, "FrappeAPIConfidenceValidator"), _REPO)

    def test_engine_imports_and_builds_on_the_checkout_root(self):
        self.assertEqual(self._captured_app_path_3844(_ENGINE, "SpecializedPatternValidator"), _REPO)

    def test_method_validator_flags_the_seeded_deprecated_call(self):
        out = _run_script_3844(_METHOD, self.seed).stdout
        self.assertIn("frappe.get_docs", out)
        self.assertIn("seeded.py:5", out)

    def test_api_confidence_validator_loads_doctypes_and_flags_the_seeded_field(self):
        result = _run_script_3844(_API, self.seed)
        out = result.stdout + result.stderr
        loaded = int(out.split("Loaded ")[1].split(" ")[0])
        self.assertGreaterEqual(loaded, _MIN_DOCTYPES_3844, out[:500])
        self.assertIn(f"Field '{_BOGUS_3844}' not found in Member", out)

    def test_no_hardcoded_home_frappe_path_remains(self):
        for script in (_METHOD, _API, _ENGINE):
            self.assertNotIn("/home/frappe/", script.read_text(), script.name)


if __name__ == "__main__":
    unittest.main()
