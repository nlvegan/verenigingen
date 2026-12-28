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
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, suspend_insert_capture
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.verenigingen_payments.core.compliance.regulatory_reporter import (
    RegulatoryReporter,
    ReportFormat,
    ReportType,
)
from verenigingen.verenigingen_payments.core.security.mollie_security_manager import MollieSecurityManager
from verenigingen.verenigingen_payments.doctype.mollie_audit_log.mollie_audit_log import MollieAuditLog


class TestEscalationSinksWithoutSystemManager3544(EnhancedTestCase):
    """Several tests delete a shared master and let the code under test re-create it. That happens in the open
    transaction, so tearDown's rollback puts the site's own row back. The re-creation must run under
    suspend_insert_capture(): otherwise the captured-insert drain deletes that restored row by name and
    commits (#4729)."""

    def setUp(self):
        # Registered before super().setUp() so it runs last, after the harness drains (#4729).
        self.addCleanup(self._assert_shared_masters_unchanged, self._shared_master_rows())
        super().setUp()
        tag = frappe.generate_hash(length=8).lower()
        self.treasurer = self.create_test_user_with_roles(
            email=f"treas-sinks.{tag}@example.com", roles=["Verenigingen Treasurer"]
        )
        grant_matching_role_profiles(self.treasurer.email, "Verenigingen Treasurer")
        creation_user = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
        self.assertNotIn("System Manager", frappe.get_roles(creation_user))
        self.assertNotIn("System Manager", frappe.get_roles(self.treasurer.email))

    def _shared_master_rows(self):
        """The site's rows of every master this module deletes, including the grants of the member role."""
        masters = {
            "Workflow State": {"name": "Executed"},
            "Workflow Action Master": {"name": "Execute"},
            "Role": {"name": "Verenigingen Member"},
            "Has Role": {"role": "Verenigingen Member"},
            "Email Template": {"name": _load_shipped_email_templates()[0]["name"]},
            "Custom Field": {"name": "Cost Center-eboekhouden_id"},
        }
        return {
            doctype: frappe.get_all(doctype, filters, ["name", "creation", "modified"], order_by="name asc")
            for doctype, filters in masters.items()
        }

    def _assert_shared_masters_unchanged(self, before):
        frappe.db.rollback()  # only committed rows count: an uncommitted restore is lost with the class (#4729)
        self.assertEqual(self._shared_master_rows(), before, "a shared master did not survive the test")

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
        self.assertFalse(frappe.has_permission("Email Template", "create", user=self.treasurer.email))

        # Mock justified: Infrastructure - the seeder commits, which would make the delete above permanent.
        with (
            suspend_insert_capture(),
            patch.object(frappe.db, "commit"),
            self.as_user(self.treasurer.email),
        ):
            result = create_comprehensive_email_templates()

        self.assertTrue(result["success"], result)
        self.assertTrue(frappe.db.exists("Email Template", template), "the missing stock template is created")

    def test_the_workflow_state_masters_are_created_for_a_treasurer(self):
        state = "Executed"  # the one custom state create_workflow_state_masters owns
        self.assertTrue(frappe.db.exists("Workflow State", state), "precondition: master present")
        with self.as_user("Administrator"):
            frappe.delete_doc("Workflow State", state, force=True)
        self.assertFalse(frappe.has_permission("Workflow State", "create", user=self.treasurer.email))

        with suspend_insert_capture(), self.as_user(self.treasurer.email):
            created = create_workflow_state_masters()

        self.assertEqual(created, 1)
        self.assertTrue(frappe.db.exists("Workflow State", state))

    def test_the_member_role_is_recreated_for_a_treasurer_when_it_is_missing(self):
        """create_verenigingen_member_role runs when the shipped fixture role was deleted."""
        role = "Verenigingen Member"
        self.assertTrue(frappe.db.exists("Role", role), "precondition: the shipped role is present")
        frappe.db.delete("Role", {"name": role})

        with suspend_insert_capture(), self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Role", "create"))
            get_member_role_service().create_verenigingen_member_role()

        self.assertTrue(frappe.db.exists("Role", role), "the missing shipped role is created")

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
                if profile == "Verenigingen Staff":
                    # The Staff profile passes the staff gate; the doctype permission then declines the
                    # schema change.
                    result = add_eboekhouden_id_field()
                else:
                    # A board seat and the Treasurer profile are not staff: the staff gate refuses first.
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

        with suspend_insert_capture(), self.as_user(self.treasurer.email):
            self.assertFalse(frappe.has_permission("Workflow Action Master", "create"))
            created = create_workflow_action_masters()

        self.assertEqual(created, 1)
        self.assertTrue(frappe.db.exists("Workflow Action Master", action))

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
