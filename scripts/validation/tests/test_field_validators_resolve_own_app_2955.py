#!/usr/bin/env python3
"""#2955: the SQL and database-field validators must resolve the app from their own location.

Both used to default the app path to ``/home/frappe/frappe-bench/apps/verenigingen``, which
does not exist on this bench (``/home/frappeuser/...``) or on a CI runner. They then loaded
1 / 0 DocTypes, and flagged nothing, so the hooks were vacuous gates. Each test runs the
real script as a subprocess from an unrelated cwd, against a temp file (inside the checkout, which the API validator requires) holding a field that
does not exist on Member, and asserts the finding is reported (RED on develop: nothing is).

Run with:
    python -m unittest scripts.validation.tests.test_field_validators_resolve_own_app_2955
"""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_SQL = _REPO / "scripts" / "validation" / "production" / "sql_field_reference_validator.py"
_API = _REPO / "scripts" / "validation" / "archived" / "database_field_reference_validator.py"
_BOGUS = "no_such_field_2955"
_SOURCE = f'''import frappe


def sql_case():
    return frappe.db.sql("""
        SELECT m.{_BOGUS}
        FROM `tabMember` m
        WHERE m.name = 'x'
    """, as_dict=True)


def get_all_case():
    return frappe.get_all("Member", fields=["name", "{_BOGUS}"])
'''
# A floor, far below the real count (~1100) but far above the 0/1 the hardcoded path gave.
_MIN_DOCTYPES = 100


class TestFieldValidatorsResolveOwnApp2955(unittest.TestCase):
    def _run(self, script, *args):
        with tempfile.TemporaryDirectory(dir=_REPO, prefix=".tmp_2955_") as tmp:
            target = Path(tmp) / "violating_module.py"
            target.write_text(_SOURCE)
            return subprocess.run(
                [sys.executable, str(script), *args, str(target)],
                cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=300,
            )

    def _loaded(self, output):
        match = re.search(r"[Ll]oaded (\d+) DocTypes", output)
        self.assertIsNotNone(match, f"no 'loaded N DocTypes' line in: {output[:500]}")
        return int(match.group(1))

    def test_sql_validator_loads_this_apps_doctypes_and_flags_unknown_field(self):
        out = self._run(_SQL).stdout
        self.assertGreaterEqual(self._loaded(out), _MIN_DOCTYPES, out[:500])
        self.assertIn(_BOGUS, out)
        # The finding's path is reported relative to the validator's app root: it is the repo
        # root only when the default app path is right (a wrong parents[N] prints it absolute).
        self.assertRegex(out, r"(?m)^\s+\.tmp_2955_\w+/violating_module\.py:\d+", out[:500])
        self.assertNotIn("No SQL field reference issues found", out)

    def test_database_field_validator_loads_this_apps_doctypes_and_flags_unknown_field(self):
        result = self._run(_API, "--level", "strict")
        out = result.stdout
        self.assertGreaterEqual(self._loaded(out), _MIN_DOCTYPES, out[:500])
        self.assertIn(f"Member.{_BOGUS}", out)
        self.assertNotIn("Skipping non-existent", out)

    def test_control_known_field_is_not_flagged(self):
        """Control: a real Member field in the same shapes must not be reported."""
        with tempfile.TemporaryDirectory(dir=_REPO, prefix=".tmp_2955_") as tmp:
            target = Path(tmp) / "clean_module.py"
            target.write_text(_SOURCE.replace(_BOGUS, "first_name"))
            for script, extra in ((_SQL, ()), (_API, ("--level", "strict"))):
                out = subprocess.run(
                    [sys.executable, str(script), *extra, str(target)],
                    cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=300,
                ).stdout
                self.assertGreaterEqual(self._loaded(out), _MIN_DOCTYPES, out[:500])
                self.assertNotIn("first_name", out, f"{script.name}: {out[:500]}")

    def test_no_hardcoded_home_frappe_path_remains(self):
        for script in (_SQL, _API):
            self.assertNotIn("/home/frappe/", script.read_text(), script.name)


if __name__ == "__main__":
    unittest.main()
