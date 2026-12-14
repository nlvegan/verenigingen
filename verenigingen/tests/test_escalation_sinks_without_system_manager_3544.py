# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#3544 review ruling (2026-12-14): inserts that relied on the creation user's System Manager rights through
`secure_document_operation` escalation are traced and fixed. A Verenigingen Treasurer passes the ADMIN tier of
these endpoints but holds none of the doctype permissions, so the write escalated to the creation user, which
can no longer hold System Manager. Each test drives the real function as a Treasurer-profile user, with the
seeded creation user (no System Manager), and asserts the row was written.
"""

import frappe

from verenigingen.api.email_template_manager import (
    _load_shipped_email_templates,
    create_comprehensive_email_templates,
)
from verenigingen.e_boekhouden.utils.eboekhouden_cost_center_fix import add_eboekhouden_id_field
from verenigingen.services.member.account.member_role_service import get_member_role_service
from verenigingen.setup.workflow_setup import create_workflow_state_masters
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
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
        self.addCleanup(self._restore_role, snapshot)
        frappe.db.delete("Role", {"name": role})

        with self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Role", "create"))
            get_member_role_service().create_verenigingen_member_role()

        self.assertTrue(frappe.db.exists("Role", role), "the missing shipped role is created")

    def _restore_role(self, snapshot):
        if frappe.db.exists("Role", snapshot.name):
            frappe.db.delete("Role", {"name": snapshot.name})
        frappe.get_doc(snapshot).insert(ignore_permissions=True, ignore_if_duplicate=True)

    def test_the_eboekhouden_cost_center_field_is_created_for_a_treasurer(self):
        """The endpoint is ADMIN-tier; a Treasurer passes it but holds no Custom Field create right."""
        field = "Cost Center-eboekhouden_id"
        if frappe.db.exists("Custom Field", field):
            with self.as_user("Administrator"):
                frappe.delete_doc("Custom Field", field, force=True)
        if frappe.db.has_column("Cost Center", "eboekhouden_id"):
            # Deleting the Custom Field leaves its column behind; the endpoint only acts without one.
            frappe.db.sql_ddl("ALTER TABLE `tabCost Center` DROP COLUMN `eboekhouden_id`")
            frappe.clear_cache(doctype="Cost Center")
        self.assertFalse(frappe.db.has_column("Cost Center", "eboekhouden_id"), "precondition: no column")
        self.assertFalse(frappe.has_permission("Custom Field", "create", user=self.treasurer.email))

        with self.as_user(self.treasurer.email):
            result = add_eboekhouden_id_field()

        self.assertEqual(result, {"success": True, "message": "Field added"})
        self.assertTrue(frappe.db.has_column("Cost Center", "eboekhouden_id"))
