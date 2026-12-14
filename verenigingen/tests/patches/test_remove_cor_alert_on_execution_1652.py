"""#1652: installed sites keep the two orphan columns of the removed COR alert fields.

`bench migrate` drops a field from the DocType but never its column, so the patch must. The
columns are added back here by hand to stand in for an installed site that predates the removal
(a probe shortcut: no real migrate runs). MariaDB DDL commits implicitly, so nothing here can
roll back; the test ends with the columns gone, which is the state every site should be in.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_cor_alert_on_execution_1652 import DEAD_COLUMNS, execute

TABLE = "Critical Operation Rule"
SHIPPED_COLUMNS = ("rate_limit_calls", "security_level")  # control: live columns the patch must keep


def _column_exists_1652(column):
    # Straight from the server: frappe.db.has_column() answers from a cache that DDL does not refresh.
    return bool(frappe.db.sql(f"SHOW COLUMNS FROM `tab{TABLE}` LIKE %s", column))


class TestRemoveCorAlertOnExecution(FrappeTestCase):
    def _create_legacy_columns_1652(self):
        frappe.db.sql_ddl(f"ALTER TABLE `tab{TABLE}` ADD COLUMN `alert_on_execution` tinyint(1) NOT NULL DEFAULT 0")
        frappe.db.sql_ddl(f"ALTER TABLE `tab{TABLE}` ADD COLUMN `notification_recipients` text")

    def test_the_fields_are_gone_from_the_doctype(self):
        fieldnames = {f.fieldname for f in frappe.get_meta(TABLE).fields}
        self.assertFalse(fieldnames & set(DEAD_COLUMNS))
        self.assertTrue(fieldnames >= set(SHIPPED_COLUMNS), "control: the meta lists real fields")

    def test_the_patch_drops_the_orphan_columns_and_keeps_the_live_ones(self):
        execute()  # clears whatever a previous migrate left, so the arrange step below cannot collide
        self._create_legacy_columns_1652()
        for column in DEAD_COLUMNS:
            self.assertTrue(_column_exists_1652(column), "control: the legacy column is present")

        execute()

        for column in DEAD_COLUMNS:
            self.assertFalse(_column_exists_1652(column))
        for column in SHIPPED_COLUMNS:
            self.assertTrue(_column_exists_1652(column))

    def test_the_patch_is_idempotent(self):
        execute()
        execute()
        for column in DEAD_COLUMNS:
            self.assertFalse(_column_exists_1652(column))
