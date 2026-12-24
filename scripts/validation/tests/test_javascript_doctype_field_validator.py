#!/usr/bin/env python3
"""Control tests for #1899: javascript_doctype_field_validator must actually load DocTypes.

It derived its bench as the bench's `apps/` dir (one `.parent` too shallow), so the loader
scanned `apps/apps`, loaded ZERO DocTypes, and every reference passed. A validator that cannot
fail is the thing under test, so these plant a bad reference and require it to be flagged.

Runs the script as the hook does (a subprocess), against a directory passed as argv[1].
    python -m unittest scripts.validation.tests.test_javascript_doctype_field_validator
"""
import contextlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "production" / "javascript_doctype_field_validator.py"
# A line of padding first: a form.on() on line 1 is not seen by the validator's look-back.
_PROBE = """// probe
frappe.ui.form.on('Member', {
    refresh(frm) {
        frm.set_value('zzz_not_a_member_field_1899', 1);
        frm.set_value('first_name', 'x');
    }
});
"""
_COPY_PROBE = """// probe
frappe.ui.form.on('Zz Probe 1899', {
    refresh(frm) {
        frm.set_value('not_in_this_copy_1899', 1);
        frm.set_value('only_in_this_copy', 1);
    }
});
"""


def _run(directory: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), directory], capture_output=True, text=True, timeout=300
    )


class TestJavascriptDoctypeFieldValidator(unittest.TestCase):
    def test_loads_doctypes_from_its_own_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = _run(tmp).stdout
        match = re.search(r"Loaded (\d+) DocTypes", out)
        self.assertIsNotNone(match, f"no 'Loaded N DocTypes' line in output: {out[:500]}")
        loaded = int(match.group(1))
        self.assertGreater(loaded, 0, "validator loaded no DocTypes, so it can flag nothing")

    def test_planted_bad_field_is_flagged_and_good_field_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "probe.js").write_text(_PROBE)
            result = _run(tmp)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("zzz_not_a_member_field_1899", result.stdout)
        self.assertNotIn("'first_name' not found", result.stdout)

    def test_reads_doctypes_from_the_checkout_it_lives_in(self):
        """A copy of the validator in a throwaway bench sees a DocType that exists only there.

        Guards against pointing the loader at a fixed path (e.g. this bench's installed app):
        that would keep the tests above green while ignoring the checkout under validation.
        """
        with tempfile.TemporaryDirectory() as tmp:
            bench = Path(tmp) / "bench"
            app = bench / "apps" / "verenigingen"
            (bench / "sites").mkdir(parents=True)
            validation = app / "scripts" / "validation"
            (validation / "production").mkdir(parents=True)
            src = _SCRIPT.parents[1]
            for name in ("doctype_loader.py", "bench_resolution.py"):
                shutil.copy(src / name, validation / name)
            shutil.copy(_SCRIPT, validation / "production" / _SCRIPT.name)
            (app / "pyproject.toml").write_text('[project]\nname = "verenigingen"\n')
            dt_dir = app / "verenigingen" / "verenigingen" / "doctype" / "zz_probe_1899"
            dt_dir.mkdir(parents=True)
            (dt_dir / "zz_probe_1899.json").write_text(json.dumps({
                "name": "Zz Probe 1899", "module": "Verenigingen",
                "fields": [{"fieldname": "only_in_this_copy", "fieldtype": "Data"}],
            }))
            js = Path(tmp) / "js"
            js.mkdir()
            (js / "probe.js").write_text(_COPY_PROBE)
            result = subprocess.run(
                [sys.executable, str(validation / "production" / _SCRIPT.name), str(js)],
                capture_output=True, text=True, timeout=300,
            )
        self.assertIn("not_in_this_copy_1899", result.stdout, result.stdout)
        self.assertNotIn("'only_in_this_copy' not found", result.stdout)


def _load_validator_module():
    spec = importlib.util.spec_from_file_location("javascript_doctype_field_validator_4661", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


def _form_script(doctype: str, body: str) -> str:
    return f"frappe.ui.form.on('{doctype}', {{\n\trefresh(frm) {{\n{body}\n\t}}\n}});\n"


class TestFormScriptFieldReferences(unittest.TestCase):
    """#4661: every shape a form script names a field with, against the form it runs on."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.validator = _load_validator_module().AdvancedJavaScriptFieldValidator()

    def _findings(self, source: str) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.js"
            probe.write_text(source)
            return sorted((i.field_name, i.doctype) for i in self.validator.validate_javascript_file(str(probe)))

    def test_each_reference_shape_is_flagged_when_the_field_is_missing(self):
        shapes = {
            "doc": "if (frm.doc.zz_missing) {}",
            "doc optional": "if (frm.doc?.zz_missing) {}",
            "fields_dict": "frm.fields_dict.zz_missing.grid.refresh();",
            "fields_dict optional": "frm.fields_dict.zz_missing?.grid?.refresh();",
            "fields_dict index": "frm.fields_dict['zz_missing'].grid.refresh();",
            "set_value": "frm.set_value('zz_missing', 1);",
            "set_value over two lines": "frm.set_value(\n'zz_missing',\n1);",
            "set_query": "frm.set_query('zz_missing', () => ({}));",
            "toggle_reqd list": "frm.toggle_reqd(['first_name', 'zz_missing'], 1);",
            "set_df_property": "frm.set_df_property('zz_missing', 'hidden', 1);",
            "refresh_field": "frm.refresh_field('zz_missing');",
            "same line as a response read": "frm.set_value('zz_missing', r.message.total);",
            "after a url and a regex": "const u = 'http://x'; const q = /['\"]/; frm.set_value('zz_missing', u);",
        }
        for name, line in shapes.items():
            with self.subTest(shape=name):
                self.assertEqual(self._findings(_form_script("Member", line)), [("zz_missing", "Member")])
                # Control: the same shape with a real field is silent.
                self.assertEqual(
                    self._findings(_form_script("Member", line.replace("zz_missing", "last_name"))), []
                )

    def test_a_reference_far_below_form_on_is_still_flagged(self):
        # The old look-back stopped 20 lines up, which is why sepa_audit_log.js passed.
        body = "\n" * 40 + "frm.set_value('zz_missing', 1);"
        self.assertEqual(self._findings(_form_script("Member", body)), [("zz_missing", "Member")])

    def test_frm_add_field_is_flagged_and_excuses_nothing(self):
        # Frappe's Form has no add_field: the call throws, so the guarded field never exists.
        body = "if (!frm.fields_dict.zz_html) {\nfrm.add_field({ fieldname: 'zz_html', fieldtype: 'HTML' }, 'x');\n}"
        self.assertEqual(
            self._findings(_form_script("Member", body)), [("frm.add_field", "Member"), ("zz_html", "Member")]
        )

    def test_page_add_field_is_not_flagged_and_excuses_no_form_field(self):
        body = "frm.page.add_field({ fieldname: 'zz_filter', fieldtype: 'Data' });"
        self.assertEqual(self._findings(_form_script("Member", body)), [])
        body += "\nfrm.set_value('zz_filter', 1);"
        self.assertEqual(self._findings(_form_script("Member", body)), [("zz_filter", "Member")])

    def test_custom_fields_this_app_creates_in_python_are_known(self):
        # One per shape: create_custom_fields({dt: [..]}), create_custom_field(dt, {..}), {"dt": .., "fieldname": ..}.
        created = {
            "btw_exemption_type": "Membership",
            "procurios_membership_id": "Membership",
            "data_earliest_date": "E-Boekhouden Settings",
        }
        for field, doctype in created.items():
            with self.subTest(field=field):
                body = f"frm.toggle_display('{field}', true);"
                self.assertEqual(self._findings(_form_script(doctype, body)), [])
                # Control: known on its own DocType only.
                self.assertEqual(self._findings(_form_script("Member", body)), [(field, "Member")])

    def test_client_side_properties_and_methods_are_not_fields(self):
        body = "if (frm.doc.localname || frm.doc.__islocal || frm.doc._stash || frm.doc.hasOwnProperty('x')) {}"
        self.assertEqual(self._findings(_form_script("Member", body)), [])

    def test_text_in_a_string_is_not_code_but_a_template_expression_is(self):
        body = (
            "console.log('frm.doc.zz_quoted', \"it's frm.doc.zz_double\");\n"
            "const re = /['\"`]frm.doc.zz_regex/;\n"
            "const t = `frm.doc.zz_text ${frm.doc.zz_code ? `frm.doc.zz_nested ${frm.doc.zz_deep}` : ''} frm.doc.zz_tail`;"
        )
        self.assertEqual(
            self._findings(_form_script("Member", body)), [("zz_code", "Member"), ("zz_deep", "Member")]
        )

    def test_the_opt_out_marker_covers_one_line_and_needs_a_reason(self):
        one, two = "frm.set_value('zz_one', 1);", "frm.set_value('zz_two', 1);"
        marker = "// js-field-ok: added by a site customisation"
        cases = {
            "own line": (f"{one} {marker}", []),
            "own line, every reference on it": (f"{one} {two} {marker}", []),
            "comment line above": (f"{marker}\n{one}", []),
            "block comment line above": (f"/* {marker} */\n{one}", []),
            "own line only, not the next": (f"{one} {marker}\n{two}", ["zz_two"]),
            "comment line covers one line": (f"{marker}\n{one}\n{two}", ["zz_two"]),
            "comment line is not for the line before": (f"{one}\n{marker}\n{two}", ["zz_one"]),
            "after unrelated code above": (f"let a = 1; {marker}\n{one}", ["zz_one"]),
            "blank line between": (f"{marker}\n\n{one}", ["zz_one"]),
            "no reason": (f"{one} // js-field-ok:", ["zz_one"]),
            "no reason, code on the next line": (f"// js-field-ok:\n{one}", ["zz_one"]),
            "in a string": (f"frm.set_value('zz_one', '{marker}');", ["zz_one"]),
            "in a template line above": (f"const t = `\n{marker}\n${{{one[:-1]}}}`;", ["zz_one"]),
        }
        for name, (body, expected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self._findings(_form_script("Member", body)), [(f, "Member") for f in expected])

    def test_a_workflow_state_field_is_known_on_a_form(self):
        # Saving a Workflow adds this Custom Field to its DocType; no JSON in this app has to name it.
        body = "if (frm.doc.workflow_state === 'x') {}\nfrm.toggle_display('workflow_state', true);"
        self.assertEqual(self._findings(_form_script("Member", body)), [])
        self.assertEqual(
            self._findings(_form_script("Member", "frm.doc.workflow_status;")), [("workflow_status", "Member")]
        )

    def test_a_foreign_doctype_in_the_file_leaves_the_known_forms_checked(self):
        # The text and the "}})" in the template must not end the Member block early.
        member = _form_script("Member", "const t = `)}}) ${1}`; // )\nfrm.doc.zz_missing;")
        foreign = _form_script("Sales Invoice", "frm.doc.zz_foreign;")
        helper = "function shared(frm) { frm.doc.zz_either; }\n"
        for name, source in {"after": member + foreign + helper, "before": foreign + helper + member}.items():
            with self.subTest(foreign=name):
                self.assertEqual(self._findings(source), [("zz_missing", "Member")])
        # Control: without the foreign form, the shared helper can only be about Member.
        self.assertEqual(self._findings(member + helper), [("zz_either", "Member"), ("zz_missing", "Member")])

    def test_a_child_table_block_next_to_a_foreign_doctype_is_not_judged(self):
        # The foreign form can hold the table through a Custom Field, so `frm` is not known there.
        child = _form_script("Member SEPA Mandate Link", "frm.doc.zz_missing;")
        self.assertEqual(self._findings(child), [("zz_missing", "Member")])
        self.assertEqual(self._findings(child + _form_script("Sales Invoice", "")), [])

    def test_frm_in_a_child_table_script_is_the_parent_form(self):
        body = "frm.doc.sepa_mandates.forEach(() => {}); frm.refresh_field('is_current');"
        # sepa_mandates is Member's table; is_current is a column of the child row, not of the form.
        self.assertEqual(
            self._findings(_form_script("Member SEPA Mandate Link", body)), [("is_current", "Member")]
        )

    def test_a_grid_query_checks_the_table_on_the_form_and_the_column_on_the_row(self):
        body = (
            "frm.set_query('sepa_mandate', 'sepa_mandates', () => ({}));\n"
            "frm.set_query('zz_column', 'sepa_mandates', () => ({}));\n"
            "frm.set_query('sepa_mandate', 'zz_table', () => ({}));"
        )
        self.assertEqual(
            self._findings(_form_script("Member", body)),
            [("zz_column", "Member SEPA Mandate Link"), ("zz_table", "Member")],
        )

    def test_a_reference_in_a_comment_is_not_a_finding(self):
        call = "frm.set_value('zz_missing', 1);"
        self.assertEqual(self._findings(_form_script("Member", call)), [("zz_missing", "Member")])
        for name, body in {"line": f"// {call}", "block": f"/*\n{call}\n*/", "trailing": f"let a; // {call}"}.items():
            with self.subTest(comment=name):
                self.assertEqual(self._findings(_form_script("Member", body)), [])
                # Control: the comment ends where it ends.
                self.assertEqual(
                    self._findings(_form_script("Member", f"{body}\n{call}")), [("zz_missing", "Member")]
                )

    def test_a_commented_out_registration_does_not_add_a_form(self):
        source = "// frappe.ui.form.on('Volunteer', {});\n" + _form_script("Member", "frm.doc.volunteer_name;")
        self.assertEqual(self._findings(source), [("volunteer_name", "Member")])

    def test_another_doctype_named_nearby_does_not_change_the_form(self):
        # `volunteer_name` is on Volunteer and not on Member; `last_name` is the reverse (#1950).
        body = "frappe.call({ args: { doctype: 'Member' } });\nfrm.doc.volunteer_name;\nfrm.doc.last_name;"
        self.assertEqual(self._findings(_form_script("Volunteer", body)), [("last_name", "Volunteer")])


class TestFormScriptFieldRatchet(unittest.TestCase):
    """--ratchet over a throwaway app: what passes, what fails, and what it refuses to judge."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name) / "app"
        self.module = _load_validator_module()
        self.module.DEFAULT_BASELINE = self.baseline = Path(tmp.name) / "baseline.txt"
        self.app.mkdir()
        (self.app / "pyproject.toml").write_text('[project]\nname = "verenigingen"\n')
        self._doctype("Zz Row", [{"fieldname": "column", "fieldtype": "Data"}], istable=1)
        self.rows = {"fieldname": "rows", "fieldtype": "Table", "options": "Zz Row"}
        self._doctype("Zz Form", [self.rows])

    def _doctype(self, name, fields, **extra):
        slug = name.lower().replace(" ", "_")
        folder = self.app / "verenigingen" / "zz" / "doctype" / slug
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{slug}.json").write_text(json.dumps({"name": name, "fields": fields, **extra}))
        return folder

    def _script(self, doctype, body):
        slug = doctype.lower().replace(" ", "_")
        path = self.app / "verenigingen" / "zz" / "doctype" / slug / f"{slug}.js"
        # A line above the registration: the advisory look-back never reads a file's first line.
        path.write_text("// probe\n" + _form_script(doctype, body))
        return path

    def _ratchet(self, update=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.module.ratchet(update=update, app_root=self.app)
        return code, out.getvalue()

    def _baseline_lines(self):
        return [line for line in self.baseline.read_text().splitlines() if not line.startswith("#")]

    def test_committed_baseline_covers_the_real_tree(self):
        result = subprocess.run([sys.executable, str(_SCRIPT), "--ratchet"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_new_key_fails_and_a_recorded_one_passes(self):
        self._script("Zz Form", "frm.set_value('gone', 1);")
        code, out = self._ratchet()
        self.assertEqual(code, 1, out)
        self.assertIn("zz_form.js::gone", out)
        self.assertEqual(self._ratchet(update=True)[0], 0)
        self.assertEqual(self._ratchet()[0], 0)

    def test_a_row_write_or_field_list_is_not_judged_by_a_doctype_named_nearby(self):
        # These name no DocType the scan can be sure of; guessing one is what #1950 reported.
        near = "frappe.call({ args: { doctype: 'Zz Form' } });\n"
        bodies = {
            "row handler": near + "frappe.model.set_value(cdt, cdn, 'column', 1);",
            "added row": "const row = frm.add_child('rows');\nfrappe.model.set_value(row.doctype, row.name, 'column', 1);",
            "commented out": near + "// frappe.model.set_value(cdt, cdn, 'gone', 1);",
            "field list": near + "frappe.call({ args: { doctype: other, fields: ['column'] } });",
        }
        for name, body in bodies.items():
            with self.subTest(body=name):
                self._script("Zz Form", body)
                code, out = self._ratchet()
                self.assertEqual(code, 0, out)

    def test_the_advisory_scan_still_guesses_about_row_writes(self):
        path = self._script("Zz Row", "frappe.model.set_value(cdt, cdn, 'gone', 1);")
        issues = self.module.AdvancedJavaScriptFieldValidator(self.app).validate_javascript_file(str(path))
        self.assertEqual([(i.field_name, i.doctype) for i in issues], [("gone", "Zz Row")])

    def test_a_higher_count_on_a_known_key_fails_and_a_lower_one_passes(self):
        self._script("Zz Form", "frm.doc.gone;\nfrm.doc.gone;")
        self._ratchet(update=True)
        self.assertEqual(self._baseline_lines(), ["verenigingen/zz/doctype/zz_form/zz_form.js::gone::2"])
        self._script("Zz Form", "frm.doc.gone;\nfrm.doc.gone;\nfrm.doc.gone;")
        code, out = self._ratchet()
        self.assertEqual(code, 1, out)
        self.assertIn("3 found, 2 in the baseline", out)
        self._script("Zz Form", "frm.doc.gone;")
        self.assertEqual(self._ratchet()[0], 0)

    def test_adding_a_parent_does_not_change_a_child_scripts_keys(self):
        self._script("Zz Row", "frm.doc.gone;\nfrm.set_query('gone', 'rows', () => ({}));")
        self._ratchet(update=True)
        before = self._baseline_lines()
        self.assertEqual(len(before), 2, before)  # the form field and the grid column stay apart
        self._doctype("Zz Other Form", [self.rows])
        self.assertEqual(self._ratchet()[0], 0)
        self._ratchet(update=True)
        self.assertEqual(self._baseline_lines(), before)

    def test_an_unreadable_doctype_json_fails_and_writes_no_baseline(self):
        self._script("Zz Form", "frm.doc.gone;")
        self._ratchet(update=True)
        before = self.baseline.read_text()
        (self._doctype("Zz Broken", []) / "zz_broken.json").write_text("{ <<<<<<< HEAD")
        for update in (False, True):
            with self.subTest(update=update):
                code, out = self._ratchet(update=update)
                self.assertEqual(code, 2, out)
                self.assertIn("zz_broken.json", out)
        self.assertEqual(self.baseline.read_text(), before)

    def test_an_unreadable_form_script_fails(self):
        self._script("Zz Form", "")
        (self.app / "verenigingen" / "zz" / "doctype" / "zz_form" / "zz_form.js").write_bytes(b"\xff\xfe\x00")
        code, out = self._ratchet()
        self.assertEqual(code, 2, out)
        self.assertIn("zz_form.js", out)

    def test_zero_doctypes_fails(self):
        shutil.rmtree(self.app / "verenigingen" / "zz")
        for update in (False, True):
            with self.subTest(update=update):
                code, out = self._ratchet(update=update)
                self.assertEqual(code, 2, out)
                self.assertIn("no DocTypes", out)


if __name__ == "__main__":
    unittest.main()
