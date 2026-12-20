#!/usr/bin/env python3
"""Unit tests for scripts/validation/docstatus_without_gl_validator.py (#382).

Pure Python, no bench/site. Run: python -m unittest discover -s scripts/validation/tests
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_VALIDATION_DIR = Path(__file__).resolve().parents[1]
_MOD_PATH = _VALIDATION_DIR / "docstatus_without_gl_validator.py"
_spec = importlib.util.spec_from_file_location("docstatus_without_gl_validator", _MOD_PATH)
dwg = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dwg
_spec.loader.exec_module(dwg)


def _findings_in_dsgl(files: dict, unscannable=None):
    """Build a temp tree under <tmp>/verenigingen and return find_findings()."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "verenigingen"
        for rel, src in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(src)
        return dwg.find_findings(root=root, unscannable=unscannable)


def _one_test_dsgl(body: str) -> str:
    return "class T:\n    def test_x(self):\n" + "".join(f"        {line}\n" for line in body.splitlines())


def _keys_dsgl(body: str, name="tests/test_a.py"):
    return [f.key() for f in _findings_in_dsgl({name: _one_test_dsgl(body)})]


class DetectionTest(unittest.TestCase):
    def test_assertEqual_attribute_on_journal_entry_is_flagged(self):
        keys = _keys_dsgl('je = frappe.get_doc("Journal Entry", n)\nself.assertEqual(je.docstatus, 1)')
        self.assertEqual(keys, ["verenigingen/tests/test_a.py::T.test_x"])

    def test_get_value_docstatus_on_payment_entry_is_flagged(self):
        keys = _keys_dsgl('self.assertEqual(frappe.db.get_value("Payment Entry", n, "docstatus"), 1)')
        self.assertEqual(len(keys), 1)

    def test_reversed_operands_and_bare_assert_are_flagged(self):
        self.assertEqual(len(_keys_dsgl('x = "Journal Entry"\nself.assertEqual(1, je.docstatus)')), 1)
        self.assertEqual(len(_keys_dsgl('x = "Journal Entry"\nassert je.docstatus == 1')), 1)
        self.assertEqual(len(_keys_dsgl('x = "Payment Entry"\nself.assertTrue(pe.docstatus == 1)')), 1)

    def test_dict_get_docstatus_on_a_journal_entry_is_flagged(self):
        # For `.get` the first argument is the KEY, not a doctype; the doctype comes from the unit.
        body = 'je = frappe.get_doc("Journal Entry", n)\nself.assertEqual(je.get("docstatus"), 1)'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_non_constant_doctype_getter_stays_in_scope(self):
        # Kills "a non-constant doctype counts as not ledger".
        body = 'x = "Journal Entry"\nself.assertEqual(frappe.db.get_value(dt_var, n, "docstatus"), 1)'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_other_constant_doctype_getter_is_not_flagged(self):
        # Kills a denylist (`!= "Bank Transaction"`): any non-ledger constant doctype drops out.
        body = 'x = "Payment Entry"\nself.assertEqual(frappe.db.get_value("Sales Invoice", n, "docstatus"), 1)'
        self.assertEqual(_keys_dsgl(body), [])

    def test_one_key_per_unit_however_many_assertions(self):
        keys = _keys_dsgl('x = "Journal Entry"\nself.assertEqual(a.docstatus, 1)\nself.assertEqual(b.docstatus, 1)')
        self.assertEqual(len(keys), 1)

    def test_nested_function_assertion_is_attributed_to_the_outer_test(self):
        keys = _keys_dsgl('x = "Journal Entry"\ndef inner():\n    assert je.docstatus == 1\ninner()')
        self.assertEqual(keys, ["verenigingen/tests/test_a.py::T.test_x"])


class ControlTest(unittest.TestCase):
    """Each control has a real docstatus == 1 assertion on a JE; only one thing differs."""

    def test_gl_entry_query_in_same_test_clears_it(self):
        body = (
            'je = frappe.get_doc("Journal Entry", n)\n'
            "self.assertEqual(je.docstatus, 1)\n"
            'rows = frappe.get_all("GL Entry", filters={"voucher_no": n})'
        )
        self.assertEqual(_keys_dsgl(body), [])

    def test_gl_named_helper_clears_it(self):
        body = (
            'x = "Journal Entry"\nself.assertEqual(je.docstatus, 1)\nself.assert_gl_entries_balance(n)'
        )
        self.assertEqual(_keys_dsgl(body), [])

    def test_gl_check_in_a_different_test_does_not_clear_it(self):
        src = (
            "class T:\n"
            "    def test_a(self):\n"
            '        x = "Journal Entry"\n'
            "        self.assertEqual(je.docstatus, 1)\n"
            "    def test_b(self):\n"
            '        frappe.get_all("GL Entry")\n'
        )
        keys = [f.key() for f in _findings_in_dsgl({"tests/test_a.py": src})]
        self.assertEqual(keys, ["verenigingen/tests/test_a.py::T.test_a"])

    def test_docstatus_zero_or_other_doctype_or_no_doctype_is_not_flagged(self):
        self.assertEqual(_keys_dsgl('x = "Journal Entry"\nself.assertEqual(je.docstatus, 0)'), [])
        self.assertEqual(_keys_dsgl('x = "Sales Invoice"\nself.assertEqual(si.docstatus, 1)'), [])
        self.assertEqual(_keys_dsgl("self.assertEqual(doc.docstatus, 1)"), [])

    def test_the_string_GLOBAL_is_not_a_gl_check(self):
        # Kills the `"GL" in value` mutant: a real JE docstatus == 1 assertion whose unit
        # mentions "GLOBAL" (not GL Entry) must still be flagged.
        body = 'x = "Journal Entry"\nself.assertEqual(je.docstatus, 1)\nmode = "GLOBAL"'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_docstatus_of_a_bank_transaction_is_not_a_ledger_assertion(self):
        # The unit names a Payment Entry (a draft control row) but its docstatus assertion
        # targets a Bank Transaction, which has no ledger.
        body = (
            'pe = frappe.get_doc("Payment Entry", n)\n'
            'self.assertEqual(frappe.db.get_value("Bank Transaction", bt, "docstatus"), 1)'
        )
        self.assertEqual(_keys_dsgl(body), [])

    def test_bank_transaction_assertion_does_not_hide_a_payment_entry_one(self):
        # Same unit, both assertions: the Payment Entry one is still a finding.
        body = (
            'self.assertEqual(frappe.db.get_value("Bank Transaction", bt, "docstatus"), 1)\n'
            'self.assertEqual(frappe.db.get_value("Payment Entry", pe, "docstatus"), 1)'
        )
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_non_test_files_are_ignored(self):
        src = _one_test_dsgl('x = "Journal Entry"\nself.assertEqual(je.docstatus, 1)')
        self.assertEqual(_findings_in_dsgl({"utils/helper.py": src}), [])

    def test_unparsable_file_is_reported_not_skipped(self):
        bad: list = []
        _findings_in_dsgl({"tests/test_bad.py": "docstatus = (\n"}, unscannable=bad)
        self.assertEqual(len(bad), 1)


class FilterDictAndListCompShapesTest(unittest.TestCase):
    """#4368: two assertion shapes the attribute/subscript/getter forms never saw."""

    def test_filter_dict_count_on_payment_entry_is_flagged(self):
        body = 'self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": pid, "docstatus": 1}), 1)'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_filter_dict_in_filters_keyword_and_len_wrapper_is_flagged(self):
        body = 'self.assertEqual(len(frappe.get_all("Journal Entry", filters={"docstatus": 1})), 2)'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_filter_dict_count_reversed_operands_is_flagged(self):
        body = 'self.assertEqual(1, frappe.db.count("Payment Entry", {"docstatus": 1}))'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_listcomp_of_docstatus_equal_to_ones_is_flagged(self):
        body = 'x = "Payment Entry"\nself.assertEqual([p.docstatus for p in pes], [1])'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_listcomp_of_dict_docstatus_equal_to_ones_is_flagged(self):
        body = 'x = "Payment Entry"\nself.assertEqual([p["docstatus"] for p in pes], [1, 1])'
        self.assertEqual(len(_keys_dsgl(body)), 1)

    def test_filter_dict_on_a_non_ledger_doctype_is_not_flagged(self):
        # The unit names a Payment Entry, so only the call's own doctype can clear it.
        body = (
            'x = "Payment Entry"\n'
            'self.assertEqual(frappe.db.count("Bank Transaction", {"docstatus": 1}), 1)'
        )
        self.assertEqual(_keys_dsgl(body), [])

    def test_filter_dict_with_docstatus_zero_or_a_zero_count_is_not_flagged(self):
        # A count of 0 asserts there is NO submitted entry; docstatus 0 is a draft.
        self.assertEqual(
            _keys_dsgl('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": 1}), 0)'), []
        )
        self.assertEqual(
            _keys_dsgl('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": 0}), 1)'), []
        )

    def test_filter_dict_without_docstatus_is_not_flagged(self):
        body = 'self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": pid}), 1)'
        self.assertEqual(_keys_dsgl(body), [])

    def test_listcomp_that_is_not_all_ones_is_not_flagged(self):
        body = 'x = "Payment Entry"\nself.assertEqual([p.docstatus for p in pes], [0])'
        self.assertEqual(_keys_dsgl(body), [])

    def test_a_gl_check_clears_both_shapes(self):
        gl = 'frappe.get_all("GL Entry", filters={"voucher_no": n})'
        count = 'self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": 1}), 1)'
        comp = 'x = "Payment Entry"\nself.assertEqual([p.docstatus for p in pes], [1])'
        self.assertEqual(_keys_dsgl(count + "\n" + gl), [])
        self.assertEqual(_keys_dsgl(comp + "\n" + gl), [])


class MoreShapesTest(unittest.TestCase):
    """#4416: inequality counts, alternate filter spellings, set comps and variable-held filters/rows."""

    def _flag(self, body):
        self.assertEqual(len(_keys_dsgl(body)), 1, body)

    def _clear(self, body):
        self.assertEqual(_keys_dsgl(body), [], body)

    COUNT = 'frappe.db.count("Payment Entry", {"docstatus": 1})'

    def test_inequality_counts_are_flagged(self):
        self._flag(f"self.assertTrue({self.COUNT} >= 1)")
        self._flag(f"self.assertTrue({self.COUNT} > 0)")
        self._flag(f"assert {self.COUNT} >= 1")
        self._flag(f"self.assertGreater({self.COUNT}, 0)")
        self._flag(f"self.assertGreaterEqual({self.COUNT}, 1)")
        self._flag(f"self.assertLess(0, {self.COUNT})")
        self._flag(f"self.assertLessEqual(1, {self.COUNT})")
        self._flag(f"self.assertNotEqual({self.COUNT}, 0)")
        self._flag(f"self.assertTrue(0 < {self.COUNT})")

    def test_inequalities_that_do_not_assert_a_submitted_row_are_not_flagged(self):
        # Each has a real docstatus 1 count on a PE; only the bound differs.
        self._clear(f"self.assertTrue({self.COUNT} >= 0)")
        self._clear(f"self.assertGreaterEqual({self.COUNT}, 0)")
        self._clear(f"self.assertLess({self.COUNT}, 1)")
        self._clear(f"self.assertLessEqual({self.COUNT}, 3)")
        self._clear(f"self.assertGreater(0, {self.COUNT})")
        self._clear(f"self.assertNotEqual({self.COUNT}, 1)")
        self._clear(f"self.assertEqual({self.COUNT}, 0)")

    def test_in_filter_is_flagged_only_when_it_includes_docstatus_one(self):
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": ["in", [1, 2]]}), 1)')
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": ("in", (1,))}), 1)')
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": ["=", 1]}), 1)')
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": ["in", [0, 2]]}), 1)')
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", {"docstatus": ["!=", 1]}), 1)')

    def test_list_form_filters_are_flagged(self):
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", [["docstatus", "=", 1]]), 1)')
        self._flag('self.assertEqual(frappe.db.count("Journal Entry", [["docstatus", "=", 1], ["x", "=", 2]]), 1)')
        self._flag('self.assertEqual(len(frappe.get_all("Journal Entry", filters=[["docstatus", "in", [1]]])), 1)')
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", [["docstatus", 1]]), 1)')
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", [["Payment Entry", "docstatus", "=", 1]]), 1)')
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", [["docstatus", "=", 0]]), 1)')
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", [["status", "=", 1]]), 1)')

    def test_keyword_dict_filter_is_flagged(self):
        self._flag('self.assertEqual(frappe.db.count("Payment Entry", dict(docstatus=1, x=2)), 1)')
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", dict(docstatus=0)), 1)')
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", dict(status=1)), 1)')

    def test_set_comprehension_of_docstatus_is_flagged(self):
        self._flag('x = "Payment Entry"\nself.assertEqual({p.docstatus for p in pes}, {1})')
        self._flag('x = "Payment Entry"\nself.assertEqual({1}, {p["docstatus"] for p in pes})')
        self._flag('x = "Payment Entry"\nassert {p.docstatus for p in pes} == {1}')
        self._clear('x = "Payment Entry"\nself.assertEqual({p.docstatus for p in pes}, {0})')
        self._clear('x = "Payment Entry"\nself.assertEqual({p.status for p in pes}, {1})')

    def test_filter_dict_held_in_a_variable_is_flagged(self):
        self._flag('f = {"docstatus": 1}\nself.assertEqual(frappe.db.count("Payment Entry", f), 1)')
        self._flag('f = dict(docstatus=1)\nself.assertEqual(frappe.db.count("Payment Entry", filters=f), 1)')
        self._clear('f = {"docstatus": 0}\nself.assertEqual(frappe.db.count("Payment Entry", f), 1)')

    def test_rows_or_count_held_in_a_variable_are_flagged(self):
        rows = 'jes = frappe.get_all("Journal Entry", filters={"x": 1, "docstatus": 1}, pluck="name")\n'
        self._flag(rows + "self.assertEqual(len(jes), 1)")
        self._flag(rows + "assert len(jes) >= 1")
        n = 'n = frappe.db.count("Payment Entry", {"docstatus": 1})\n'
        self._flag(n + "self.assertEqual(n, 1)")
        self._flag(n + "self.assertGreater(n, 0)")
        lst = 'pes = frappe.get_list("Payment Entry", [["docstatus", "=", 1]])\n'
        self._flag(lst + "self.assertEqual(len(pes), 2)")

    def test_variable_shapes_that_are_not_a_submitted_row_count_are_not_flagged(self):
        rows = 'jes = frappe.get_all("Journal Entry", filters={"docstatus": 1}, pluck="name")\n'
        # Real docstatus 1 rows are held, but the assertion is not a count of them.
        self._clear(rows + "self.assertEqual(len(jes), 0)")
        self._clear(rows + 'self.assertEqual(jes[0], "JV-1")')
        self._clear(rows + "self.assertEqual(jes.total, 1)")
        # A name assigned twice is not followed (no general data flow).
        self._clear('jes = frappe.get_all("Journal Entry")\n' + rows + "self.assertEqual(len(jes), 1)")
        # A name bound to something that is not a query call is not followed.
        self._clear('n = helper("Payment Entry", {"docstatus": 1})\nself.assertEqual(n, 1)')
        # Other doctype / draft filter.
        self._clear('x = "Payment Entry"\nn = frappe.db.count("Sales Invoice", {"docstatus": 1})\nself.assertEqual(n, 1)')
        self._clear('n = frappe.db.count("Payment Entry", {"docstatus": 0})\nself.assertEqual(n, 1)')

    def test_new_shapes_are_cleared_by_a_gl_check(self):
        gl = '\nrows = frappe.get_all("GL Entry", filters={"voucher_no": n})'
        self._clear(f"self.assertGreaterEqual({self.COUNT}, 1)" + gl)
        self._clear('self.assertEqual(frappe.db.count("Payment Entry", [["docstatus", "=", 1]]), 1)' + gl)
        self._clear('x = "Payment Entry"\nself.assertEqual({p.docstatus for p in pes}, {1})' + gl)
        self._clear(
            'jes = frappe.get_all("Journal Entry", filters={"docstatus": 1})\nself.assertEqual(len(jes), 1)' + gl
        )


class BaselineShrinkTest(unittest.TestCase):
    def _run_dsgl(self, tree: dict, baseline_lines: list):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "verenigingen"
            for rel, src in tree.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(src)
            base = Path(d) / "baseline.txt"
            base.write_text("\n".join(baseline_lines) + "\n")
            code = (
                "import sys; sys.path.insert(0, %r); import docstatus_without_gl_validator as m; "
                "from pathlib import Path; "
                "m.SCAN_ROOT = Path(%r); sys.argv = ['x', '--baseline', %r]; sys.exit(m.main())"
            ) % (str(_VALIDATION_DIR), str(root), str(base))
            return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    BAD = _one_test_dsgl('x = "Journal Entry"\nself.assertEqual(je.docstatus, 1)')
    KEY = "verenigingen/tests/test_a.py::T.test_x"

    def test_baselined_finding_passes(self):
        r = self._run_dsgl({"tests/test_a.py": self.BAD}, [f"{self.KEY}  # docstatus-without-gl"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_new_finding_fails(self):
        r = self._run_dsgl({"tests/test_a.py": self.BAD}, [])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("NEW", r.stdout)

    def test_fixed_unit_with_stale_baseline_entry_fails_so_baseline_shrinks(self):
        fixed = _one_test_dsgl(
            'x = "Journal Entry"\nself.assertEqual(je.docstatus, 1)\nfrappe.get_all("GL Entry")'
        )
        r = self._run_dsgl({"tests/test_a.py": fixed}, [f"{self.KEY}  # docstatus-without-gl"])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no longer match", r.stdout)


if __name__ == "__main__":
    unittest.main()
