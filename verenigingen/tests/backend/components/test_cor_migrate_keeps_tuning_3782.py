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

from verenigingen.patches.v2_2.remove_cor_alert_on_execution_1652 import DEAD_COLUMNS
from verenigingen.patches.v2_2.remove_cor_alert_on_execution_1652 import execute as remove_cor_execute
from verenigingen.setup import critical_operation_rules_setup as cor_setup
from verenigingen.setup.critical_operation_rules_setup import (
    restore_site_critical_operation_rules,
    snapshot_critical_operation_rules,
)
from verenigingen.tests.backend.components.test_setup_critical_operation_rules import (
    _load_all_fixture_rules,
)

PROBE = "_generic_api_fallback"
SIBLING = "validate_email"
TUNED = 3
TABLE = "Critical Operation Rule"


def _column_exists_4081(column):
    # Straight from the server: frappe.db.has_column() answers from a cache that DDL does not refresh.
    return bool(frappe.db.sql(f"SHOW COLUMNS FROM `tab{TABLE}` LIKE %s", column))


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


class TestRestoreSurvivesDroppedColumn(FrappeTestCase):
    """#4081: a patch that drops a COR column between before_migrate and after_migrate.

    Runs the real sequence in one process: the snapshot hook, then the real #1652 patch (DDL), then
    the restore hook. The legacy columns are added back by hand first to stand in for a site that
    predates #1652 (a probe shortcut: no full migrate). DDL commits implicitly, so the schema cannot
    be rolled back; every path ends with the columns dropped, the state of a migrated site.
    """

    def setUp(self):
        super().setUp()
        cor_setup.setup_critical_operation_rules()
        remove_cor_execute()  # clear whatever a previous migrate left, so the ADD below cannot collide
        self._create_legacy_columns_4081()
        self.addCleanup(remove_cor_execute)
        self.row = frappe.db.get_value(TABLE, PROBE, ["name", "rate_limit_calls"], as_dict=True)
        self.assertTrue(self.row, "arrange: the probe rule exists")

    def _create_legacy_columns_4081(self):
        frappe.db.sql_ddl(f"ALTER TABLE `tab{TABLE}` ADD COLUMN `alert_on_execution` tinyint(1) NOT NULL DEFAULT 0")
        frappe.db.sql_ddl(f"ALTER TABLE `tab{TABLE}` ADD COLUMN `notification_recipients` text")

    def test_restore_does_not_write_a_column_dropped_since_the_snapshot(self):
        snapshot_critical_operation_rules()
        snapshot = getattr(frappe.local.flags, cor_setup._SNAPSHOT_FLAG)
        self.assertIn("alert_on_execution", snapshot[self.row["name"]], "control: the snapshot saw the column")
        remove_cor_execute()
        self.assertFalse(_column_exists_4081("alert_on_execution"), "control: the patch dropped the column")

        self.assertEqual(restore_site_critical_operation_rules(), 0)  # develop: Unknown column

    def test_restore_still_puts_back_a_tuned_value_in_a_surviving_column(self):
        snapshot_critical_operation_rules()
        frappe.db.set_value(TABLE, self.row["name"], "rate_limit_calls", self.row["rate_limit_calls"] + 7)
        remove_cor_execute()

        self.assertEqual(restore_site_critical_operation_rules(), 1)

        self.assertEqual(
            frappe.db.get_value(TABLE, self.row["name"], "rate_limit_calls"), self.row["rate_limit_calls"]
        )
