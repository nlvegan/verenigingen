#!/usr/bin/env python3
"""Unit tests for scripts/validation/admin_label_tier_validator.py (#2774). Stdlib only."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "admin_label_tier_validator.py"
_spec = importlib.util.spec_from_file_location("admin_label_tier_validator", _MOD_PATH)
alt = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = alt
_spec.loader.exec_module(alt)

PLAIN = """
import frappe
from x import high_security_api, OperationType

@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def clear_things():
    pass

@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def read_member():
    pass
"""


def _keys(src, rel="verenigingen/m.py"):
    return alt.scan_source(src, rel)


class ScanTest(unittest.TestCase):
    def test_plain_site_is_found_and_control_is_not(self):
        self.assertEqual(_keys(PLAIN), {"verenigingen/m.py::clear_things::high_security_api(ADMIN)"})

    def test_aliased_decorator_and_enum_are_caught(self):
        src = (
            "from x import high_security_api as hs, OperationType as OT\n"
            "@hs(operation_type=OT.ADMIN)\ndef f():\n    pass\n"
        )
        self.assertEqual(_keys(src), {"verenigingen/m.py::f::high_security_api(ADMIN)"})

    def test_module_attribute_decorator_and_positional_op_are_caught(self):
        src = "import x\n@x.high_security_api(x.OperationType.ADMIN)\ndef f():\n    pass\n"
        self.assertEqual(len(_keys(src)), 1)

    def test_module_constant_operation_type_is_caught(self):
        src = (
            "from x import high_security_api, OperationType\nOP = OperationType.ADMIN\n"
            "@high_security_api(operation_type=OP)\ndef f():\n    pass\n"
        )
        self.assertEqual(len(_keys(src)), 1)

    def test_direct_framework_form_is_caught_only_at_high(self):
        high = "@api_security_framework(security_level=SecurityLevel.HIGH, operation_type=OperationType.ADMIN)\ndef f():\n    pass\n"
        crit = high.replace("HIGH", "CRITICAL")
        self.assertEqual(_keys(high), {"verenigingen/m.py::f::api_security_framework(HIGH,ADMIN)"})
        self.assertEqual(_keys(crit), set())  # control: the CRITICAL tier is what the label wants

    def test_critical_api_admin_is_not_flagged(self):
        src = "@critical_api(operation_type=OperationType.ADMIN)\ndef f():\n    pass\n"
        self.assertEqual(_keys(src), set())

    def test_class_method_is_keyed_by_qualified_name(self):
        src = "class C:\n    @high_security_api(operation_type=OperationType.ADMIN)\n    def m(self):\n        pass\n"
        self.assertEqual(_keys(src), {"verenigingen/m.py::C.m::high_security_api(ADMIN)"})

    def test_key_has_no_line_number(self):
        shifted = "\n\n\n# padding\n" + PLAIN
        self.assertEqual(_keys(shifted), _keys(PLAIN))


class RatchetTest(unittest.TestCase):
    def test_new_site_fails_and_baseline_passes(self):
        baseline = _keys(PLAIN)
        self.assertEqual(alt.compare(_keys(PLAIN), baseline), ([], []))
        grown = PLAIN + "\n@high_security_api(operation_type=OperationType.ADMIN)\ndef another():\n    pass\n"
        new, gone = alt.compare(_keys(grown), baseline)
        self.assertEqual(new, ["verenigingen/m.py::another::high_security_api(ADMIN)"])
        self.assertEqual(gone, [])

    def test_removing_a_site_shrinks_without_failing(self):
        baseline = _keys(PLAIN)
        fixed = PLAIN.replace("high_security_api(operation_type=OperationType.ADMIN)", "critical_api(operation_type=OperationType.ADMIN)")
        new, gone = alt.compare(_keys(fixed), baseline)
        self.assertEqual(new, [])
        self.assertEqual(gone, sorted(baseline))

    def test_committed_baseline_matches_the_tree(self):
        """The committed baseline is not stale and the tree scan is not vacuous."""
        found = alt.scan_tree()
        self.assertGreater(len(found), 100)
        new, _gone = alt.compare(found, alt.read_baseline())
        self.assertEqual(new, [])

    def test_scan_tree_skips_tests_and_unparseable_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "verenigingen" / "tests").mkdir(parents=True)
            (root / "verenigingen" / "tests" / "t.py").write_text(PLAIN)
            (root / "verenigingen" / "bad.py").write_text("def (:\n")
            (root / "verenigingen" / "ok.py").write_text(PLAIN)
            self.assertEqual(alt.scan_tree(root), {"verenigingen/ok.py::clear_things::high_security_api(ADMIN)"})


class MainExitCodeTest(unittest.TestCase):
    """main() is what CI runs: its exit code is the gate (a bare compare() test cannot see it)."""

    def _admin_label_main_rc(self, tree_src, baseline_keys):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "verenigingen").mkdir()
            (root / "verenigingen" / "m.py").write_text(tree_src)
            baseline = root / "baseline.txt"
            baseline.write_text("# header\n" + "\n".join(sorted(baseline_keys)) + "\n")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = alt.main(["--root", str(root), "--baseline", str(baseline)])
            return rc, out.getvalue()

    def test_main_returns_1_for_a_site_not_in_the_baseline(self):
        grown = PLAIN + "\n@high_security_api(operation_type=OperationType.ADMIN)\ndef another():\n    pass\n"
        rc, out = self._admin_label_main_rc(grown, _keys(PLAIN))
        self.assertEqual(rc, 1)
        self.assertIn("verenigingen/m.py::another::high_security_api(ADMIN)", out)

    def test_main_returns_0_on_a_shrink_and_names_the_stale_entry(self):
        fixed = PLAIN.replace(
            "high_security_api(operation_type=OperationType.ADMIN)",
            "critical_api(operation_type=OperationType.ADMIN)",
        )
        rc, out = self._admin_label_main_rc(fixed, _keys(PLAIN))
        self.assertEqual(rc, 0)
        self.assertIn("baseline entry no longer present", out)

    def test_main_returns_0_when_tree_equals_baseline(self):
        rc, _out = self._admin_label_main_rc(PLAIN, _keys(PLAIN))
        self.assertEqual(rc, 0)

    def test_update_baseline_takes_a_path_and_round_trips(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "verenigingen").mkdir()
            (root / "verenigingen" / "m.py").write_text(PLAIN)
            target = root / "out.txt"
            self.assertEqual(alt.main(["--root", str(root), "--update-baseline", str(target)]), 0)
            self.assertEqual(alt.read_baseline(target), _keys(PLAIN))


if __name__ == "__main__":
    unittest.main()
