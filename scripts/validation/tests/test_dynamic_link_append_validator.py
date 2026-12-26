#!/usr/bin/env python3
"""Unit tests for scripts/validation/dynamic_link_append_validator.py.

Pure-Python (no bench/site needed). Every positive case pairs with a negative
control, per this repo's testing convention -- a detector that flags everything
and one that flags nothing both pass a one-sided test.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from snippet_parse_guard import write_py_snippet
except ImportError:  # run by dotted name: python -m unittest scripts.validation.tests.<module>
    from .snippet_parse_guard import write_py_snippet

_MOD_PATH = Path(__file__).resolve().parents[1] / "dynamic_link_append_validator.py"
_spec = importlib.util.spec_from_file_location("dynamic_link_append_validator", _MOD_PATH)
validator = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = validator
_spec.loader.exec_module(validator)


def _write_doctype_json(root: Path, name: str, fields: list[dict]):
    d = root / name.lower().replace(" ", "_")
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name.lower().replace(' ', '_')}.json").write_text(
        json.dumps({"doctype": "DocType", "name": name, "fields": fields})
    )


CHILD_DOCTYPE_FIELDS = [
    {"fieldname": "widget", "fieldtype": "Dynamic Link", "options": "widget_doctype"},
    {"fieldname": "widget_doctype", "fieldtype": "Data"},
]

PARENT_DOCTYPE_FIELDS = [
    {"fieldname": "widgets", "fieldtype": "Table", "options": "Widget Link"},
]

OFFENDING_SOURCE = (
    "def link(parent, widget_name):\n"
    "    parent.append('widgets', {'widget': widget_name, 'is_current': 1})\n"
)

INNOCENT_SOURCE = (
    "def link(parent, widget_name):\n"
    "    parent.append(\n"
    "        'widgets',\n"
    "        {'widget': widget_name, 'widget_doctype': 'Widget', 'is_current': 1},\n"
    "    )\n"
)

SPREAD_SOURCE = (
    "def link(parent, widget_name, extra):\n"
    "    parent.append('widgets', {'widget': widget_name, **extra})\n"
)

COMPANION_LITERAL_NONE_SOURCE = (
    "def link(parent, widget_name):\n"
    "    parent.append(\n"
    "        'widgets',\n"
    "        {'widget': widget_name, 'widget_doctype': None, 'is_current': 1},\n"
    "    )\n"
)

DYNLINK_LITERAL_NONE_SOURCE = (
    "def link(parent):\n"
    "    parent.append('widgets', {'widget': None, 'is_current': 1})\n"
)

DYNLINK_ABSENT_SOURCE = (
    "def link(parent):\n"
    "    parent.append('widgets', {'is_current': 1})\n"
)

NON_DICT_SOURCE = (
    "def link(parent, entry):\n"
    "    parent.append('widgets', entry)\n"
)

UNRELATED_APPEND_SOURCE = (
    "def collect(results):\n"
    "    results.append('some string')\n"
)

# Document.extend(key, value) (frappe/model/base_document.py) is implemented as
# `for v in value: self.append(key, v)` -- identical runtime shape to a loop of
# `.append()` calls, so a literal list of literal dicts must be checked the same way.
EXTEND_OFFENDING_SOURCE = (
    "def link(parent, widget_name):\n"
    "    parent.extend('widgets', [{'widget': widget_name, 'is_current': 1}])\n"
)

EXTEND_INNOCENT_SOURCE = (
    "def link(parent, widget_name):\n"
    "    parent.extend(\n"
    "        'widgets',\n"
    "        [{'widget': widget_name, 'widget_doctype': 'Widget', 'is_current': 1}],\n"
    "    )\n"
)

EXTEND_NON_LITERAL_LIST_SOURCE = (
    "def link(parent, rows):\n"
    "    parent.extend('widgets', rows)\n"
)


class TestBuildSchemaMaps(unittest.TestCase):
    def test_maps_table_field_and_dynamic_link(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _write_doctype_json(root, "Widget Link", CHILD_DOCTYPE_FIELDS)
            _write_doctype_json(root, "Widget Parent", PARENT_DOCTYPE_FIELDS)
            table_fields, dynlink_fields = validator.build_schema_maps(root)
            self.assertEqual(table_fields.get("widgets"), {"Widget Link"})
            self.assertEqual(dynlink_fields.get("Widget Link"), [("widget", "widget_doctype")])

    def test_ambiguous_table_field_maps_to_multiple_doctypes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _write_doctype_json(root, "Widget Link", CHILD_DOCTYPE_FIELDS)
            _write_doctype_json(root, "Widget Parent", PARENT_DOCTYPE_FIELDS)
            _write_doctype_json(
                root,
                "Other Parent",
                [{"fieldname": "widgets", "fieldtype": "Table", "options": "Other Widget Link"}],
            )
            table_fields, _ = validator.build_schema_maps(root)
            self.assertEqual(table_fields.get("widgets"), {"Widget Link", "Other Widget Link"})


class TestFindOffendingAppends(unittest.TestCase):
    def setUp(self):
        self.table_fields = {"widgets": {"Widget Link"}}
        self.dynlink_fields = {"Widget Link": [("widget", "widget_doctype")]}

    def _findings(self, source: str):
        with tempfile.TemporaryDirectory() as d:
            py_path = Path(d) / "site.py"
            write_py_snippet(py_path, source)
            return validator.find_offending_appends(py_path, self.table_fields, self.dynlink_fields)

    def test_flags_dynamic_link_value_without_companion(self):
        findings = self._findings(OFFENDING_SOURCE)
        self.assertEqual(len(findings), 1)
        lineno, child_doctype, dynlink_field, companion_field = findings[0]
        self.assertEqual(child_doctype, "Widget Link")
        self.assertEqual(dynlink_field, "widget")
        self.assertEqual(companion_field, "widget_doctype")

    def test_does_not_flag_when_companion_is_set(self):
        self.assertEqual(self._findings(INNOCENT_SOURCE), [])

    def test_does_not_flag_a_spread_dict(self):
        # Cannot verify statically whether the companion is inside `extra` --
        # a false negative here is the deliberate tradeoff, not a bug.
        self.assertEqual(self._findings(SPREAD_SOURCE), [])

    def test_does_not_flag_a_non_dict_argument(self):
        self.assertEqual(self._findings(NON_DICT_SOURCE), [])

    def test_does_not_flag_unrelated_append_calls(self):
        self.assertEqual(self._findings(UNRELATED_APPEND_SOURCE), [])

    def test_does_not_flag_ambiguous_table_fieldname(self):
        table_fields = {"widgets": {"Widget Link", "Other Widget Link"}}
        with tempfile.TemporaryDirectory() as d:
            py_path = Path(d) / "site.py"
            write_py_snippet(py_path, OFFENDING_SOURCE)
            findings = validator.find_offending_appends(py_path, table_fields, self.dynlink_fields)
        self.assertEqual(findings, [])

    def test_flags_companion_set_to_literal_none(self):
        # A companion explicitly set to None persists as SQL NULL exactly like
        # an absent key -- both must be caught.
        findings = self._findings(COMPANION_LITERAL_NONE_SOURCE)
        self.assertEqual(len(findings), 1)

    def test_does_not_flag_dynamic_link_set_to_literal_none(self):
        # _validate_links() skips a falsy Dynamic Link value entirely, so a
        # missing companion is irrelevant when the link itself is None.
        self.assertEqual(self._findings(DYNLINK_LITERAL_NONE_SOURCE), [])

    def test_does_not_flag_dynamic_link_field_absent(self):
        self.assertEqual(self._findings(DYNLINK_ABSENT_SOURCE), [])

    def test_flags_dynamic_link_value_without_companion_via_extend(self):
        # #667's class, reached via .extend() instead of .append() -- same
        # db_update()-only persistence path, same silent-NULL companion.
        findings = self._findings(EXTEND_OFFENDING_SOURCE)
        self.assertEqual(len(findings), 1)
        lineno, child_doctype, dynlink_field, companion_field = findings[0]
        self.assertEqual(child_doctype, "Widget Link")
        self.assertEqual(dynlink_field, "widget")
        self.assertEqual(companion_field, "widget_doctype")

    def test_does_not_flag_extend_when_companion_is_set(self):
        self.assertEqual(self._findings(EXTEND_INNOCENT_SOURCE), [])

    def test_does_not_flag_extend_with_non_literal_list(self):
        # Document.extend() also accepts a variable list -- cannot verify
        # statically, so (like a non-dict .append() argument) this is a
        # deliberate false negative, not a bug.
        self.assertEqual(self._findings(EXTEND_NON_LITERAL_LIST_SOURCE), [])


def _companion_fields_4655(companion: dict | None) -> list[dict]:
    fields = [{"fieldname": "widget", "fieldtype": "Dynamic Link", "options": "widget_doctype"}]
    return fields + ([{"fieldname": "widget_doctype", **companion}] if companion else [])


class TestDynamicLinkDefinitions4655(unittest.TestCase):
    """The companion must be a Link to DocType or a Select (Frappe's check_dynamic_link_options)."""

    def _findings(self, companion: dict | None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _write_doctype_json(root, "Widget Link", _companion_fields_4655(companion))
            return [f[1:] for f in validator.find_bad_dynamic_link_definitions([root])]

    def test_flags_a_data_companion(self):
        self.assertEqual(
            self._findings({"fieldtype": "Data"}), [("Widget Link", "widget", "widget_doctype", "a Data field")]
        )

    def test_flags_a_link_to_another_doctype(self):
        self.assertEqual(
            self._findings({"fieldtype": "Link", "options": "Widget"}),
            [("Widget Link", "widget", "widget_doctype", "a Link to 'Widget'")],
        )

    def test_flags_a_missing_companion(self):
        self.assertEqual(self._findings(None), [("Widget Link", "widget", "widget_doctype", "not a field")])

    def test_accepts_a_link_to_doctype_and_a_select(self):
        self.assertEqual(self._findings({"fieldtype": "Link", "options": "DocType"}), [])
        self.assertEqual(self._findings({"fieldtype": "Select", "options": "User\nTeam"}), [])

    def test_main_fails_on_a_bad_doctype_json_and_passes_on_a_good_one(self):
        """The file-argument path the pre-commit hook uses."""
        for companion, expected in (({"fieldtype": "Data"}, 1), ({"fieldtype": "Link", "options": "DocType"}, 0)):
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
                _write_doctype_json(Path(d), "Widget Link", _companion_fields_4655(companion))
                exit_code = validator.main([str(Path(d) / "widget_link" / "widget_link.json")])
            self.assertEqual(exit_code, expected, out.getvalue())

    def test_main_without_arguments_checks_the_whole_tree(self):
        """The no-argument run CI uses."""
        for companion, expected in (({"fieldtype": "Data"}, 1), ({"fieldtype": "Link", "options": "DocType"}, 0)):
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
                _write_doctype_json(Path(d), "Widget Link", _companion_fields_4655(companion))
                with mock.patch.object(validator, "SCAN_ROOT", Path(d)):
                    exit_code = validator.main([])
            self.assertEqual(exit_code, expected, out.getvalue())

    def test_the_shipped_doctypes_are_clean_and_were_read(self):
        """The tree itself; the first assertion shows that the sweep reads the shipped definitions."""
        _, dynlink_fields = validator.build_schema_maps(validator.SCAN_ROOT)
        self.assertIn("Member Payment History", dynlink_fields)
        self.assertEqual(validator.find_bad_dynamic_link_definitions([validator.SCAN_ROOT]), [])


class TestIsTestPath(unittest.TestCase):
    def test_flags_tests_directory(self):
        self.assertTrue(validator._is_test_path(Path("verenigingen/tests/sepa/test_foo.py")))

    def test_flags_test_prefixed_filename(self):
        self.assertTrue(
            validator._is_test_path(Path("verenigingen/doctype/member/test_member.py"))
        )

    def test_does_not_flag_production_file(self):
        self.assertFalse(
            validator._is_test_path(Path("verenigingen/services/payment/sepa_mandate_manager.py"))
        )


if __name__ == "__main__":
    unittest.main()
