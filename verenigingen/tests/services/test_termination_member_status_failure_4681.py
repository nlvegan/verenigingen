"""A termination request reads Executed only when the member really was terminated (#4681).

Driven through the real flow: a Pending request is approved with ``approve_request`` and then
run with ``execute_termination`` (``TerminationExecutionService.execute_from_api``), the same
calls the desk makes. The execution service's own savepoint is NOT patched out, so what is
asserted after a failure is what the database really holds.

Two members are used. One pays by SEPA Direct Debit and has a blank account holder name, which
the Member validation refuses on a save: a termination must still go through. The other has a
holder but a birth date below the minimum membership age, which the Member validation also
refuses on a save, for a reason that has nothing to do with payment: the status update then
really fails, and the request must not read Executed.
"""

import frappe
import MySQLdb
from frappe.utils import add_years, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

STATUS_FOR_TYPE = {"Administrative": "Quit", "Deceased": "Deceased"}


class TestTerminationMemberStatusFailure4681(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # Error Log rows the refused member save writes on purpose (secure_operations).
        self.expectErrorLog("Member Termination Security", "Secure Operation Failed")

    # ---- fixtures -------------------------------------------------------------------------

    def _loaded_sepa_member(self, holder=""):
        """A SEPA Direct Debit member with every record the termination touches.

        The holder is blanked with ``db.set_value`` AFTER creation (the factory path refuses a
        blank one), which stands in for a record that predates that validation.
        """
        member = self.create_test_member(
            payment_method="SEPA Direct Debit",
            iban="NL91ABNA0417164300",
            bank_account_name="Holder Before Blanking",
        )
        self.membership = self.create_test_membership(member_name=member.name)
        self.mandate = self.create_test_sepa_mandate(member_name=member.name)
        self.schedule = self.create_test_dues_schedule(member=member.name)
        self.invoice = self.create_test_sales_invoice(member.customer)
        self.invoice.submit()
        # The member's own dues: a termination leaves every other open invoice alone (#4648).
        # Written directly because the factory returns a submitted invoice.
        self.invoice.db_set("membership_dues_schedule_display", self.schedule.name)
        frappe.db.set_value("Member", member.name, "bank_account_name", holder)
        return member

    def _approved_request(self, member_name, termination_type="Administrative"):
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member_name,
                "termination_type": termination_type,
                "termination_reason": "Test termination",
                "termination_date": today(),
                "requested_by": frappe.session.user,
                "request_date": today(),
                "status": "Pending",
                # Explicit, so the invoice step runs whatever the default of this flag is.
                "cancel_outstanding_invoices": 1,
            }
        )
        request.insert()
        self.track_doc("Membership Termination Request", request.name)
        request.approve_request("approved", "ok")
        request.reload()
        self.assertEqual(request.status, "Approved", "precondition: the real approval ran")
        return request

    def _snapshot(self, member_name):
        """Everything the termination's earlier steps write, as the database holds it."""
        return {
            "member": frappe.db.get_value(
                "Member", member_name, ["status", "member_end_date", "notes", "next_invoice_date"], as_dict=True
            ),
            "membership": frappe.db.get_value(
                "Membership", self.membership.name, ["docstatus", "status"], as_dict=True
            ),
            "mandate": frappe.db.get_value("SEPA Mandate", self.mandate.name, ["status", "is_active"], as_dict=True),
            "schedule": frappe.db.get_value("Membership Dues Schedule", self.schedule.name, "status"),
            "invoice": frappe.db.get_value("Sales Invoice", self.invoice.name, ["docstatus", "status"], as_dict=True),
        }

    def _audit(self, request, action):
        request.reload()
        return [row.details for row in request.audit_trail if row.action == action]

    def _sub_minimum_age(self, member_name):
        """A real, payment-unrelated Member validation failure: below the minimum age (#4032)."""
        frappe.db.set_value("Member", member_name, "birth_date", add_years(today(), -3))

    # ---- the termination is not vetoed by an unrelated member validation -----------------------

    def test_a_blank_holder_sepa_member_is_terminated_for_each_status_4681(self):
        for termination_type, expected in STATUS_FOR_TYPE.items():
            with self.subTest(termination_type):
                member = self._loaded_sepa_member()
                request = self._approved_request(member.name, termination_type)

                request.execute_termination()

                request.reload()
                self.assertEqual(request.status, "Executed")
                self.assertEqual(frappe.db.get_value("Member", member.name, "status"), expected)
                self.assertEqual(self._audit(request, "System Update Error"), [])
                self.assertEqual(frappe.db.get_value("SEPA Mandate", self.mandate.name, "status"), "Cancelled")
                self.assertEqual(frappe.db.get_value("Membership", self.membership.name, "status"), "Cancelled")
                self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice.name, "docstatus"), 2)

    def test_control_a_member_with_a_holder_is_terminated_as_before_4681(self):
        member = self._loaded_sepa_member(holder="Holder Present")
        request = self._approved_request(member.name)

        request.execute_termination()

        request.reload()
        self.assertEqual(request.status, "Executed")
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")
        self.assertEqual(frappe.db.get_value("Member", member.name, "bank_account_name"), "Holder Present")
        self.assertEqual(self._audit(request, "System Update Error"), [])

    def test_the_status_only_write_does_not_launder_a_payment_edit_4681(self):
        """CONTROL for the skip: it is tied to the termination's own write. An ordinary save of a
        blank-holder SEPA member (no termination in progress) is still refused."""
        member = self._loaded_sepa_member()
        doc = frappe.get_doc("Member", member.name)
        with self.assertRaises(frappe.ValidationError) as caught:
            doc.save()
        self.assertIn("Account Holder Name is required", str(caught.exception))

    # ---- a status update that still fails fails the whole termination ----------------------

    def test_a_refused_status_update_leaves_the_request_approved_and_nothing_persisted_4681(self):
        member = self._loaded_sepa_member(holder="Holder Present")
        self._sub_minimum_age(member.name)
        request = self._approved_request(member.name)
        before = self._snapshot(member.name)

        with self.assertRaises(frappe.ValidationError) as caught:
            request.execute_termination()

        self.assertIn("Failed to update member status", str(caught.exception))
        request.reload()
        self.assertEqual(request.status, "Approved", "a failed termination must stay retryable")
        self.assertFalse(request.execution_date)
        self.assertEqual(self._snapshot(member.name), before, "an earlier step's write survived the failure")
        failed = self._audit(request, "Execution Failed")
        self.assertEqual(len(failed), 1, failed)
        self.assertIn("current age: 3", failed[0], "the audit row does not say why the member save failed")
        self.assertEqual(self._audit(request, "Termination Executed"), [])

    def test_control_the_same_member_is_terminated_once_the_cause_is_gone_4681(self):
        """The failure is the member data, not the request: fix it and the retry executes."""
        member = self._loaded_sepa_member(holder="Holder Present")
        self._sub_minimum_age(member.name)
        request = self._approved_request(member.name)
        with self.assertRaises(frappe.ValidationError):
            request.execute_termination()
        frappe.db.set_value("Member", member.name, "birth_date", add_years(today(), -30))
        request.reload()

        request.execute_termination()

        request.reload()
        self.assertEqual(request.status, "Executed")
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")

    # ---- lock errors still leave the frame as themselves ------------------------------------

    def test_a_lock_error_on_the_status_write_propagates_untouched_4681(self):
        for code, error in ((1205, frappe.QueryTimeoutError), (1213, frappe.QueryDeadlockError)):
            with self.subTest(code):
                member = self._loaded_sepa_member(holder="Holder Present")
                request = self._approved_request(member.name)
                before = self._snapshot(member.name)

                with driver_fault(code, frames={"update_member_status_safe"}, write_only=True) as fired:
                    with self.assertRaises(error):
                        request.execute_termination()

                self.assertTrue(fired, "the lock fault never fired")
                request.reload()
                self.assertNotEqual(request.status, "Executed")
                if code == 1205:  # a 1213 discards the transaction, fixtures included
                    self.assertEqual(self._snapshot(member.name), before)

    # ---- where the failure reason is persisted ---------------------------------------------

    def test_the_failure_reason_survives_a_caller_that_commits_but_not_a_request_rollback_4681(self):
        """Frappe's request layer rolls the whole transaction back when the request raises
        (``frappe/app.py``: ``db.rollback(chain=True)`` in the exception path), so the
        ``Execution Failed`` audit row written before the throw is durable only for a caller that
        catches the error and commits (the MijnRood sync route), not for a desk or API call."""
        member = self._loaded_sepa_member(holder="Holder Present")
        self._sub_minimum_age(member.name)
        request = self._approved_request(member.name)

        frappe.db.savepoint("request_layer_4681")  # stands for the request's own transaction
        with self.assertRaises(frappe.ValidationError):
            request.execute_termination()
        self.assertEqual(len(self._audit(request, "Execution Failed")), 1, "a committing caller keeps it")

        frappe.db.rollback(save_point="request_layer_4681")  # what the request layer does on the raise
        self.assertEqual(self._audit(request, "Execution Failed"), [])
        self.assertEqual(request.status, "Approved")
