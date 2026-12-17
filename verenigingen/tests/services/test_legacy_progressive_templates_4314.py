"""
#4314: a progressive dues template saved BEFORE #3944 can break the save guard.

Two gaps: (1) Membership Type edits swallowed the template's save refusal, (2) legacy
broken templates were not reported. The legacy state is unreachable through save() now, so
the tests plant it with `db.set_value` (a PROBE SHORTCUT standing in for pre-#3944 data);
the flows under test (Membership Type save, the report patch) are the real ones.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
import MySQLdb
import MySQLdb.cursors

from verenigingen.patches.v2_2.report_legacy_progressive_templates_4314 import (
    execute as report_execute,
    find_broken_progressive_templates,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


@contextmanager
def _driver_fault_on_template_4314(template_name, code):
    """Raise MariaDB error ``code`` from the driver for any query on the template table that
    names ``template_name``; every other query reaches the real execute."""
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if "tabMembership Dues Schedule" in text and template_name in f"{text} {args}":
            raise MySQLdb.OperationalError(code, "Deadlock found" if code == 1213 else "Unknown column")
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield


class TestLegacyProgressiveTemplates4314(VereningingenTestCase):
    def _membership_type_4314(self, income=3500, threshold=2200):
        role_profile = frappe.db.get_value("Role Profile", "Verenigingen Member", "name")
        if not role_profile:
            self.skipTest("Role Profile 'Verenigingen Member' (shipped fixture) is missing")
        mt = frappe.new_doc("Membership Type")
        mt.membership_type_name = f"Leg4314-{frappe.generate_hash(length=6)}"
        mt.is_active = 1
        mt.minimum_amount = 5
        mt.role_profile = role_profile
        mt.insert()
        self.track_doc("Membership Type", mt.name)
        mt.reload()
        self.track_doc("Membership Dues Schedule", mt.dues_schedule_template)
        frappe.db.set_value(
            "Membership Dues Schedule",
            mt.dues_schedule_template,
            {
                "contribution_mode": "Income-Based",
                "income_calculation_type": "Progressive",
                "progressive_reference_income": income,
                "progressive_lower_threshold": threshold,
            },
        )
        return mt

    def test_membership_type_edit_refuses_a_legacy_broken_template(self):
        mt = self._membership_type_4314(income=2000, threshold=2500)
        mt.minimum_amount = 6
        with self.assertRaises(frappe.ValidationError) as ctx:
            mt.save()
        self.assertIn(mt.dues_schedule_template, str(ctx.exception))
        self.assertIn("must be less than", str(ctx.exception))

    def test_membership_type_edit_with_valid_template_saves_and_updates_it(self):
        """Control: a healthy progressive template with no suggested amount is still defaulted."""
        mt = self._membership_type_4314()
        frappe.db.set_value("Membership Dues Schedule", mt.dues_schedule_template, "suggested_amount", 0)
        mt.minimum_amount = 6
        mt.save()
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", mt.dues_schedule_template, "suggested_amount"),
            15.0,
        )

    def test_report_lists_broken_template_and_not_healthy_one(self):
        broken = self._membership_type_4314(income=2000, threshold=2500).dues_schedule_template
        healthy = self._membership_type_4314().dues_schedule_template
        found = {name for name, _reason in find_broken_progressive_templates()}
        self.assertIn(broken, found)
        self.assertNotIn(healthy, found)

    def _new_report_rows_4314(self, before):
        return frappe.get_all(
            "Error Log",
            filters={"method": "Legacy progressive dues templates"},
            fields=["error"],
            order_by="creation desc",
            limit=frappe.db.count("Error Log", {"method": "Legacy progressive dues templates"}) - before,
        )

    def test_report_patch_logs_the_names_and_repairs_nothing(self):
        broken = self._membership_type_4314(income=2000, threshold=2500).dues_schedule_template
        healthy = self._membership_type_4314().dues_schedule_template
        self.expectErrorLog("Legacy progressive dues templates")
        before = frappe.db.count("Error Log", {"method": "Legacy progressive dues templates"})
        report_execute()
        rows = self._new_report_rows_4314(before)
        self.assertEqual(len(rows), 1)
        self.assertIn(broken, rows[0].error)
        self.assertNotIn(healthy, rows[0].error)
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", broken, "progressive_lower_threshold"), 2500
        )

    def test_report_patch_fails_open_on_a_non_validation_error(self):
        """The patch must finish (a raise would abort migrate on every site) and name the template.

        Fault injected at the DB DRIVER (MySQLdb cursor execute), only for the read that loads
        one template's row: a real non-deadlock OperationalError (1054), below all patch logic.
        """
        faulty = self._membership_type_4314().dues_schedule_template
        broken = self._membership_type_4314(income=2000, threshold=2500).dues_schedule_template
        self.expectErrorLog("Legacy progressive dues templates")
        before = frappe.db.count("Error Log", {"method": "Legacy progressive dues templates"})
        with _driver_fault_on_template_4314(faulty, 1054):
            report_execute()
        rows = self._new_report_rows_4314(before)
        self.assertEqual(len(rows), 1)
        self.assertIn(f"{faulty}: OperationalError", rows[0].error)
        self.assertIn(broken, rows[0].error)

    def test_report_patch_reraises_a_deadlock(self):
        """#3002 control: a 1213 is retryable, so it must propagate, not be reported as a broken template."""
        faulty = self._membership_type_4314().dues_schedule_template
        with _driver_fault_on_template_4314(faulty, 1213):
            with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                report_execute()
