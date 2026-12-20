"""#3912: stock_migration.py was deleted together with the Critical Operation Rule rows for its two
whitelisted functions. COR is excluded from the `fixtures` hook, so the patch must delete the rows
already imported on existing sites.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_stock_migration_critical_operation_rules_3912 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# A live rule whose name is NOT in the dead set: a control the patch must not touch.
CONTROL = "setup_default_payment_mappings"


class TestRemoveDeadStockMigrationRules3912(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_rule_names_are_the_deleted_functions(self):
        self.assertEqual(
            sorted(DEAD_RULES), ["migrate_stock_transactions_standalone", "test_eboekhouden_product_data"]
        )

    def test_execute_deletes_both_dead_rules_and_keeps_the_control(self):
        for name in DEAD_RULES:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name))

        execute()

        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))

    def test_execute_is_idempotent(self):
        execute()
        execute()

        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))
