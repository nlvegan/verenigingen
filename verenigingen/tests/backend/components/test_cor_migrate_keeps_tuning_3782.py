# #3782: a bench migrate must only ADD missing Critical Operation Rule rows.
#
# hooks.fixtures deliberately omits COR, but that does not protect it:
# frappe.utils.fixtures.sync_fixtures (called by `bench migrate`) imports EVERY
# *.json under the app's fixtures/ directory, whatever hooks.fixtures declares,
# and import_doc overwrites a row of the same name. An admin's tuned rate limit
# therefore went back to the shipped value on every migrate.
#
# These tests run the sequence migrate runs for this path: the before_migrate
# hooks, then the fixture import, then the after_migrate hooks (only the COR ones,
# so the rest of migrate's side effects stay out of the test). The import step is
# the exact call frappe.utils.fixtures.import_fixtures makes per file
# (data_import.import_doc), on a reduced file: see _import_shipped_rules.

import json
import os
import tempfile

import frappe
from frappe.core.doctype.data_import.data_import import import_doc
from frappe.tests.utils import FrappeTestCase

from verenigingen.setup import critical_operation_rules_setup as cor_setup
from verenigingen.tests.backend.components.test_setup_critical_operation_rules import (
    _load_all_fixture_rules,
)

PROBE = "_generic_api_fallback"
SIBLING = "validate_email"
TUNED = 3


def _run_cor_hooks(hook_name):
    for fn in frappe.get_hooks(hook_name, app_name="verenigingen"):
        if "critical_operation" in fn:
            frappe.get_attr(fn)()


def _import_shipped_rules():
    """data_import.import_doc on the shipped rows, as import_fixtures does per file.

    Restricted to the two rows under test: importing all ~2100 shipped rules took 695 s
    for ONE test on a loaded bench. The rows are the shipped JSON entries, unmodified.
    """
    rows = [r for _f, r in _load_all_fixture_rules() if r.get("name") in (PROBE, SIBLING)]
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "critical_operation_rule.json")
        with open(path, "w") as fh:
            json.dump(rows, fh)
        frappe.flags.in_fixtures = True
        try:
            import_doc(path, sort=True)
        finally:
            frappe.flags.in_fixtures = False


def _migrate_cor_path():
    _run_cor_hooks("before_migrate")
    _import_shipped_rules()
    _run_cor_hooks("after_migrate")


def _calls(name):
    return frappe.db.get_value("Critical Operation Rule", name, "rate_limit_calls")


class TestMigrateKeepsCorTuning(FrappeTestCase):
    def setUp(self):
        super().setUp()
        cor_setup.setup_critical_operation_rules()
        self.shipped_rows = {
            r["name"]: r for _f, r in _load_all_fixture_rules() if r.get("name") in (PROBE, SIBLING)
        }
        self.shipped = {n: r["rate_limit_calls"] for n, r in self.shipped_rows.items()}
        self.assertEqual(sorted(self.shipped), sorted([PROBE, SIBLING]))
        self.assertNotEqual(self.shipped[PROBE], TUNED)
        self.assertNotEqual(self.shipped[SIBLING], TUNED)
        self.addCleanup(self._restore_cor_tuning_3782)

    def _restore_cor_tuning_3782(self):
        cor_setup.setup_critical_operation_rules()
        for name, value in self.shipped.items():
            row = self.shipped_rows[name]
            frappe.db.set_value(
                "Critical Operation Rule",
                name,
                {"rate_limit_calls": value, "enabled": row["enabled"], "description": row["description"]},
            )

    def test_a_tuned_value_survives_migrate(self):
        # Three field types, so a keep-step that handles one field only cannot pass:
        # Int (rate limit), Check (enabled) and Text (description). Targets are derived
        # from the shipped row so each one really differs from what the import writes.
        tuned = {}
        for name in (PROBE, SIBLING):
            shipped = self.shipped_rows[name]
            tuned[name] = {
                "rate_limit_calls": TUNED,
                "enabled": 0 if shipped["enabled"] else 1,
                "description": (shipped["description"] or "") + " (tuned by an admin)",
            }
            frappe.db.set_value("Critical Operation Rule", name, dict(tuned[name]))  # copy: set_value adds modified keys

        _migrate_cor_path()

        for name in (PROBE, SIBLING):
            got = frappe.db.get_value(
                "Critical Operation Rule", name, ["rate_limit_calls", "enabled", "description"], as_dict=True
            )
            self.assertEqual(dict(got), tuned[name], f"{name}: migrate overwrote an admin-tuned field")

    def test_an_untouched_row_keeps_its_shipped_value(self):
        # control: the keep-step must not invent values on rows nobody tuned
        frappe.db.set_value("Critical Operation Rule", SIBLING, "rate_limit_calls", TUNED)

        _migrate_cor_path()

        self.assertEqual(_calls(PROBE), self.shipped[PROBE])

    def test_a_deleted_shipped_row_is_recreated(self):
        frappe.delete_doc("Critical Operation Rule", PROBE, force=1)
        self.assertFalse(frappe.db.exists("Critical Operation Rule", PROBE))

        _migrate_cor_path()

        self.assertEqual(_calls(PROBE), self.shipped[PROBE])

    def test_a_new_shipped_row_is_created_beside_a_tuned_one(self):
        # "new" = shipped but absent on this site, while a sibling is admin-tuned
        frappe.delete_doc("Critical Operation Rule", SIBLING, force=1)
        frappe.db.set_value("Critical Operation Rule", PROBE, "rate_limit_calls", TUNED)

        _migrate_cor_path()

        self.assertEqual(_calls(SIBLING), self.shipped[SIBLING])
        self.assertEqual(_calls(PROBE), TUNED)
