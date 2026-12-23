# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#3544 review ruling (2026-12-14): inserts that relied on the creation user's System Manager rights through
`secure_document_operation` escalation are traced and fixed. A Verenigingen Treasurer passes the ADMIN tier of
these endpoints but holds none of the doctype permissions, so the write escalated to the creation user, which
can no longer hold System Manager. Each test drives the real function as a Treasurer-profile user, with the
seeded creation user (no System Manager), and asserts the row was written.
"""

from datetime import datetime
from unittest.mock import patch

import frappe

from verenigingen.api.email_template_manager import (
    _load_shipped_email_templates,
    create_comprehensive_email_templates,
)
from verenigingen.e_boekhouden.utils.eboekhouden_cost_center_fix import add_eboekhouden_id_field
from verenigingen.services.member.account.member_role_service import get_member_role_service
from verenigingen.setup.workflow_setup import (
    create_workflow_action_masters,
    create_workflow_state_masters,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.verenigingen_payments.core.compliance.regulatory_reporter import (
    RegulatoryReporter,
    ReportFormat,
    ReportType,
)
from verenigingen.verenigingen_payments.core.security.mollie_security_manager import MollieSecurityManager
from verenigingen.verenigingen_payments.doctype.mollie_audit_log.mollie_audit_log import MollieAuditLog


class TestEscalationSinksWithoutSystemManager3544(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        tag = frappe.generate_hash(length=8).lower()
        self.treasurer = self.create_test_user_with_roles(
            email=f"treas-sinks.{tag}@example.com", roles=["Verenigingen Treasurer"]
        )
        grant_matching_role_profiles(self.treasurer.email, "Verenigingen Treasurer")
        creation_user = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
        self.assertNotIn("System Manager", frappe.get_roles(creation_user))
        self.assertNotIn("System Manager", frappe.get_roles(self.treasurer.email))

    def test_a_mollie_audit_log_is_written_for_a_treasurer(self):
        action = f"AUDIT_3544_{frappe.generate_hash(length=8)}"

        with self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Mollie Audit Log", "create"))
            MollieAuditLog.create_audit_log(action, "success", {"probe": 1})

        rows = frappe.get_all("Mollie Audit Log", {"action": action}, ["name", "user"])
        self.assertEqual(len(rows), 1, "the audit record must be written whoever acts")
        self.assertEqual(rows[0].user, self.treasurer.email)
        self.track_doc("Mollie Audit Log", rows[0].name)

    def test_the_stock_email_templates_are_created_for_a_treasurer(self):
        template = _load_shipped_email_templates()[0]["name"]
        self.assertTrue(frappe.db.exists("Email Template", template), "precondition: stock template present")
        with self.as_user("Administrator"):
            frappe.delete_doc("Email Template", template, force=True)
        self.addCleanup(self._restore_stock_templates)
        self.assertFalse(frappe.has_permission("Email Template", "create", user=self.treasurer.email))

        with self.as_user(self.treasurer.email):
            result = create_comprehensive_email_templates()

        self.assertTrue(result["success"], result)
        self.assertTrue(frappe.db.exists("Email Template", template), "the missing stock template is created")

    def _restore_stock_templates(self):
        with self.as_user("Administrator"):
            create_comprehensive_email_templates()

    def test_the_workflow_state_masters_are_created_for_a_treasurer(self):
        state = "Executed"  # the one custom state create_workflow_state_masters owns
        self.assertTrue(frappe.db.exists("Workflow State", state), "precondition: master present")
        with self.as_user("Administrator"):
            frappe.delete_doc("Workflow State", state, force=True)
        self.addCleanup(self._restore_workflow_states)
        self.assertFalse(frappe.has_permission("Workflow State", "create", user=self.treasurer.email))

        with self.as_user(self.treasurer.email):
            created = create_workflow_state_masters()

        self.assertEqual(created, 1)
        self.assertTrue(frappe.db.exists("Workflow State", state))

    def _restore_workflow_states(self):
        with self.as_user("Administrator"):
            create_workflow_state_masters()

    def test_the_member_role_is_recreated_for_a_treasurer_when_it_is_missing(self):
        """create_verenigingen_member_role runs when the shipped fixture role was deleted. The role is a
        fixture other tests rely on, so its row is snapshotted, deleted, and put back by the cleanup."""
        role = "Verenigingen Member"
        self.assertTrue(frappe.db.exists("Role", role), "precondition: the shipped role is present")
        snapshot = frappe.get_doc("Role", role).as_dict()
        # Deleting the Role through the drain runs Role.on_trash, which removes EVERY Has Role row naming it,
        # including the shipped Role Profiles' rows. Re-inserting the Role does not bring them back, and every
        # later user built from a profile then lacks the role (merge-group red, #3982 shard 11/12). Only the
        # profile rows are put back: a User's row would be orphaned when the drain deletes that user.
        has_role_rows = frappe.get_all(
            "Has Role", filters={"role": role, "parenttype": "Role Profile"}, fields=["*"]
        )
        self.assertTrue(has_role_rows, "precondition: the shipped Role Profiles reference the shipped role")
        self.addCleanup(self._restore_role, snapshot, has_role_rows)
        frappe.db.delete("Role", {"name": role})

        with self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Role", "create"))
            get_member_role_service().create_verenigingen_member_role()

        self.assertTrue(frappe.db.exists("Role", role), "the missing shipped role is created")

    def _restore_role(self, snapshot, has_role_rows):
        if frappe.db.exists("Role", snapshot.name):
            frappe.db.delete("Role", {"name": snapshot.name})
        frappe.get_doc(snapshot).insert(ignore_permissions=True, ignore_if_duplicate=True)
        for row in has_role_rows:
            if not frappe.db.exists("Has Role", row.name):
                frappe.get_doc({"doctype": "Has Role", **row}).db_insert()
        restored = frappe.db.count("Has Role", {"role": snapshot.name, "parenttype": "Role Profile"})
        self.assertEqual(restored, len(has_role_rows), "the role's Has Role references are put back")

    def test_the_eboekhouden_cost_center_field_stays_system_manager_only(self):
        """A Custom Field is a schema change. The endpoint's ADMIN operation type is security level HIGH, which
        Staff and Chapter Board Member profiles also hold (authorization_policy), so no non-System-Manager
        caller may create the field through it (#3544 review)."""
        self.expectErrorLog("Secure Operation Failed: insert on Custom Field")
        field = "Cost Center-eboekhouden_id"
        if frappe.db.exists("Custom Field", field):
            with self.as_user("Administrator"):
                frappe.delete_doc("Custom Field", field, force=True)
        for profile in ("Verenigingen Staff", "Verenigingen Chapter Board Member", "Verenigingen Treasurer"):
            caller = self.create_test_user_with_roles(
                email=f"cf-{frappe.generate_hash(length=6).lower()}@example.com", roles=[profile]
            )
            grant_matching_role_profiles(caller.email, profile)
            # Mock justified: Infrastructure - a column left by an earlier run (deleting a Custom Field keeps
            # it, and dropping it is DDL) would make the endpoint take its "already exists" branch.
            with patch.object(frappe.db, "has_column", return_value=False), self.as_user(caller.email):
                self.assertFalse(frappe.has_permission("Custom Field", "create"), profile)
                if "Verenigingen Staff" in frappe.get_roles(caller.email):
                    # Holders of the Staff role (the Staff profile, and the Treasurer profile which carries
                    # it) pass the staff gate; the doctype permission then declines the schema change.
                    result = add_eboekhouden_id_field()
                else:
                    # A board seat is not staff: the staff gate refuses it first.
                    with self.assertRaises(frappe.PermissionError):
                        add_eboekhouden_id_field()
                    result = False
            self.assertFalse(result, profile)
            self.assertFalse(frappe.db.exists("Custom Field", field), profile)

    def test_the_workflow_action_masters_are_created_for_a_treasurer(self):
        action = "Execute"  # the one custom action create_workflow_action_masters owns
        self.assertTrue(frappe.db.exists("Workflow Action Master", action), "precondition: master present")
        with self.as_user("Administrator"):
            frappe.delete_doc("Workflow Action Master", action, force=True)
        self.addCleanup(self._restore_workflow_actions)

        with self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Workflow Action Master", "create"))
            created = create_workflow_action_masters()

        self.assertEqual(created, 1)
        self.assertTrue(frappe.db.exists("Workflow Action Master", action))

    def _restore_workflow_actions(self):
        with self.as_user("Administrator"):
            create_workflow_action_masters()

    def test_the_mollie_security_manager_audit_log_is_written_for_a_treasurer(self):
        action = f"SECMGR_3544_{frappe.generate_hash(length=8)}"
        # Bypasses __init__ (it derives an encryption key); _create_audit_log needs only the document.
        manager = MollieSecurityManager.__new__(MollieSecurityManager)

        with self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Mollie Audit Log", "create"))
            manager._create_audit_log(action, "success", {"probe": 1})

        rows = frappe.get_all("Mollie Audit Log", {"action": action}, ["name", "user"])
        self.assertEqual(len(rows), 1, "the security audit record is written whoever acts")
        self.assertEqual(rows[0].user, self.treasurer.email)
        self.track_doc("Mollie Audit Log", rows[0].name)

    def test_the_regulatory_report_audit_log_is_written_for_a_treasurer(self):
        start, end = datetime(2026, 1, 1), datetime(2026, 1, 31)

        with self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Mollie Audit Log", "create"))
            report_id = RegulatoryReporter()._store_report(
                ReportType.PCI_COMPLIANCE, {"probe": 1}, ReportFormat.JSON, start, end
            )

        rows = frappe.get_all(
            "Mollie Audit Log",
            {"action": "report_generated", "details": ["like", f"%{report_id}%"]},
            ["name", "user"],
        )
        self.assertEqual(len(rows), 1, "the report-generation audit record is written whoever acts")
        self.assertEqual(rows[0].user, self.treasurer.email)
        self.track_doc("Mollie Audit Log", rows[0].name)
