#!/usr/bin/env python3
"""Unit tests for scripts/validation/validation_context_gate_validator.py. Stdlib only."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "validation_context_gate_validator.py"
_spec = importlib.util.spec_from_file_location("validation_context_gate_validator", _MOD_PATH)
vcg = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = vcg
_spec.loader.exec_module(vcg)

SERVICE_GATE = """
def validate(member_doc):
    if getattr(member_doc, "_skip_checks", False):
        return
"""

CONTROLLER_GATE = """
from frappe.model.document import Document

class Thing(Document):
    def validate(self):
        if getattr(self, "_skip_checks", False):
            return
        if hasattr(self, "_other"):
            return
        if self.get("_third"):
            return
"""


def _gate_keys(src, rel="verenigingen/m.py"):
    return set(vcg.scan_source(src, rel))


class ScanTest(unittest.TestCase):
    def test_a_getattr_gate_on_a_doc_like_name_is_found(self):
        self.assertEqual(_gate_keys(SERVICE_GATE), {"verenigingen/m.py::validate::getattr(_skip_checks)"})

    def test_hasattr_and_get_gates_on_a_controller_self_are_found(self):
        self.assertEqual(
            _gate_keys(CONTROLLER_GATE),
            {
                "verenigingen/m.py::Thing.validate::getattr(_skip_checks)",
                "verenigingen/m.py::Thing.validate::hasattr(_other)",
                "verenigingen/m.py::Thing.validate::get(_third)",
            },
        )

    def test_control_the_server_context_form_is_not_a_finding(self):
        src = "def validate(member_doc):\n    if in_server_context(MEMBER_CSV_IMPORT):\n        return\n"
        self.assertEqual(_gate_keys(src), set())

    def test_control_private_state_of_a_plain_helper_class_is_not_a_finding(self):
        src = "class Helper:\n    def f(self):\n        return getattr(self, '_cache', None)\n"
        self.assertEqual(_gate_keys(src), set())

    def test_control_frappe_flags_and_dunders_and_standard_keys_are_not_findings(self):
        src = (
            "def f(member_doc, frappe):\n"
            "    getattr(member_doc, '__class__')\n"
            "    getattr(member_doc, '_doc_before_save', None)\n"
            "    getattr(member_doc, '_comments', None)\n"
            "    getattr(frappe.flags, '_x', None)\n"
            "    getattr(member_doc, 'status', None)\n"
        )
        self.assertEqual(_gate_keys(src), set())

    def test_a_qualified_name_with_a_doc_suffix_is_found(self):
        src = "def f(schedule_doc):\n    return getattr(schedule_doc, '_x')\n"
        self.assertEqual(_gate_keys(src), {"verenigingen/m.py::f::getattr(_x)"})

    def test_test_files_and_test_directories_are_not_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("verenigingen/tests/test_a.py", "verenigingen/test_b.py", "verenigingen/c.py"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(SERVICE_GATE)
            self.assertEqual(set(vcg.scan_tree(root)), {"verenigingen/c.py::validate::getattr(_skip_checks)"})


class RatchetTest(unittest.TestCase):
    def _run(self, baseline_text, source=SERVICE_GATE):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "verenigingen").mkdir()
            (root / "verenigingen" / "c.py").write_text(source)
            baseline = root / "baseline.txt"
            baseline.write_text(baseline_text)
            return vcg.main(["--root", str(root), "--baseline", str(baseline)])

    def test_a_new_gate_fails_the_ratchet(self):
        """CONTROL: a planted violation that is not in the baseline makes the scan fail."""
        self.assertEqual(self._run(""), 1)

    def test_a_baselined_gate_passes_even_with_a_reason_comment(self):
        line = "verenigingen/c.py::validate::getattr(_skip_checks)  # some reason\n"
        self.assertEqual(self._run(line), 0)

    def test_a_shrunk_baseline_passes(self):
        stale = "verenigingen/gone.py::f::getattr(_x)  # gone\n"
        line = "verenigingen/c.py::validate::getattr(_skip_checks)\n"
        self.assertEqual(self._run(stale + line), 0)

    def test_recording_an_attribute_without_a_reason_is_refused(self):
        with self.assertRaises(SystemExit):
            vcg.baseline_text({"verenigingen/c.py::validate::getattr(_skip_checks)": "_skip_checks"})

    def test_the_committed_baseline_matches_the_tree(self):
        found = vcg.scan_tree(vcg.ROOT)
        self.assertEqual(vcg.read_baseline(vcg.BASELINE), set(found))

    def test_no_gate_that_was_converted_is_baselined(self):
        """The shortcuts moved to server contexts must not come back as baselined attribute reads."""
        converted = {
            "_termination_in_progress",
            "_termination_final_status",
            "_system_update",
            "_csv_import",
            "_skip_status_validation",
            "_ignore_permissions",
            "_skip_membership_validation",
            "_skip_minimum_validation",
            "_automated_processing",
            "_is_csv_import",
            "_force_apply",
        }
        self.assertEqual(converted & set(vcg.scan_tree(vcg.ROOT).values()), set())


if __name__ == "__main__":
    unittest.main()
