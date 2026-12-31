"""Somebody leaves while the bank may still collect their dues: the row stays, and staff get a task.

The termination is the real request flow, and the batches are real, with a real SEPA file.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, formatdate, getdate, today

from verenigingen.api.termination_api import execute_safe_termination
from verenigingen.services.termination import refund_task
from verenigingen.tests import test_terminated_members_4648 as terminated  # the module: its tests must not run here
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.support.sepa_test_configuration import (
    apply_sepa_test_configuration,
    sepa_test_field_values,
)
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen_payments.mollie.utils.held_reversals import treasurer_users
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE, ROW_RETURNED_CODE

ROW = "Direct Debit Batch Invoice"
XML_GENERATION = (
    "verenigingen.verenigingen_payments.services.sepa_xml_generation_service."
    "sepa_xml_service.generate_sepa_xml_for_batch"
)


class TestTerminationRefundTask(terminated.TerminatedMembersBase4648):
    @classmethod
    def setUpClass(cls):
        backup = CommittingSingletonBackup(*sepa_test_field_values(""))
        backup.backup()
        # Registered first, so it runs after the framework's own rollback.
        cls.addClassCleanup(backup.restore)
        super().setUpClass()
        apply_sepa_test_configuration()  # it commits, so not in setUp

    def setUp(self):
        super().setUp()
        self.treasurer = self.create_test_user(f"treasurer-{self.token}@example.org", roles=[Roles.TREASURER]).name

    # ------------------------------------------------------------------ fixtures

    def draft_refund(self, who, invoice=None):
        full_name = frappe.db.get_value("Member", who.member, "full_name")
        values = terminated.TestRound2SharedCustomerAndOutcomes4648.batch_values_4648(
            self, who, invoice or who.invoice, full_name
        )
        return frappe.get_doc(values).insert()

    def sent_refund(self, who, invoice=None):
        """A submitted batch with its real file."""
        batch = self.draft_refund(who, invoice)
        batch.submit()
        batch.reload()
        self.assertEqual((batch.docstatus, batch.sepa_file_generated), (1, 1))
        self.assertTrue(batch.sepa_file)
        return batch

    def tasks_refund(self, invoice, user=None):
        return frappe.get_all(
            "ToDo",
            filters={
                "reference_type": "Sales Invoice",
                "reference_name": invoice,
                "allocated_to": user or self.treasurer,
            },
            fields=["name", "description", "status", "priority"],
        )

    def leave_with_batch_refund(self, prefix, change=None, make=None):
        who = self.member_with_dues_invoice_4648(prefix)
        batch = (make or self.sent_refund)(who)
        if change:
            change(batch)
        self.terminate_4648(who, "Quit")
        return who, batch

    # ------------------------------------------------------------------ the task

    def test_every_kind_of_termination_makes_one_task_per_treasurer(self):
        for reaches in terminated.TERMINATIONS_4648:
            with self.subTest(reaches=reaches):
                who = self.member_with_dues_invoice_4648(f"Ref{reaches}")
                batch = self.sent_refund(who)
                request = self.terminate_4648(who, reaches)

                (task,) = self.tasks_refund(who.invoice)
                self.assertEqual((task.status, task.priority), ("Open", "High"))
                full_name = frappe.db.get_value("Member", who.member, "full_name")
                for text in (full_name, who.member, who.invoice, batch.name, "25", formatdate(batch.batch_date)):
                    self.assertIn(text, task.description)
                for text in ("Wait for the collection", "refund what the member does not owe", "nothing to do"):
                    self.assertIn(text, task.description)
                iban = frappe.db.get_value("SEPA Mandate", who.mandate, "iban").replace(" ", "")
                self.assertNotIn(iban, task.description.replace(" ", ""))
                everyone = frappe.get_all(
                    "ToDo", filters={"reference_name": who.invoice}, pluck="allocated_to"
                )
                self.assertEqual(sorted(everyone), sorted(treasurer_users()))
                self.assertIn(
                    f"Made a task for staff about invoice {who.invoice} in Direct Debit Batch {batch.name}",
                    [details for _action, details in self.audit_4648(request)],
                )

    def test_the_row_and_the_invoice_stay_and_the_request_says_why(self):
        who = self.member_with_dues_invoice_4648("RefStays")
        batch = self.sent_refund(who)
        request = self.terminate_4648(who, "Quit", cancel_outstanding_invoices=1)
        self.assertEqual(self.invoice_state_4648(who.invoice).docstatus, 1)
        self.assertEqual(frappe.get_doc("Direct Debit Batch", batch.name).invoices[0].invoice, who.invoice)
        self.assertIn(
            f"Left invoice {who.invoice} untouched: it is in Direct Debit Batch {batch.name}, and the bank may "
            "still collect it; it stays in that batch, and staff get a task about it",
            [details for _action, details in self.audit_4648(request)],
        )

    def test_a_draft_with_a_file_counts_and_one_without_does_not(self):
        def with_file(who):
            batch = self.draft_refund(who)
            batch.generate_sepa_xml()
            batch.reload()
            self.assertEqual((batch.docstatus, batch.sepa_file_generated), (0, 1))
            return batch

        who, _batch = self.leave_with_batch_refund("RefDraftFile", make=with_file)
        self.assertEqual(len(self.tasks_refund(who.invoice)), 1)
        who, _batch = self.leave_with_batch_refund("RefDraft", make=self.draft_refund)
        self.assertEqual(self.tasks_refund(who.invoice), [])

    def test_no_task_when_the_bank_does_not_collect_it(self):
        def row(**values):
            return lambda batch: frappe.db.set_value(ROW, batch.invoices[0].name, values)

        def past_and_booked(batch):
            """Stated shortcut: the date is moved back, as a batch cannot be made in the past."""
            frappe.db.set_value("Direct Debit Batch", batch.name, "batch_date", add_days(today(), -30))
            self.assertEqual(batch.mark_invoices_as_paid(), 1)

        def past_and_reconciled(batch):
            """The bank statement books it: the payment names the batch, and the row is not changed."""
            past_and_named(batch, "custom_sepa_batch")

        def past_and_marked(batch):
            past_and_named(batch, "reference_no")

        def past_and_named(batch, field):
            frappe.db.set_value("Direct Debit Batch", batch.name, "batch_date", add_days(today(), -30))
            entry = self.pay_4648(batch.invoices[0].invoice)
            frappe.db.set_value("Payment Entry", entry, field, batch.name)

        changes = {
            "left out": row(status="Failed", result_code=ROW_NOT_IN_FILE_CODE),
            "returned": row(status="Failed", result_code=ROW_RETURNED_CODE),
            "booked long ago": past_and_booked,
            "booked long ago from the bank statement": past_and_reconciled,
            "booked long ago with the batch as reference": past_and_marked,
        }
        for number, (name, change) in enumerate(changes.items()):
            with self.subTest(name=name):
                who, _batch = self.leave_with_batch_refund(f"RefNot{number}", change)
                self.assertEqual(self.tasks_refund(who.invoice), [])

    def undo_refund(self, batch, way):
        if way == "cancelled":
            batch.cancel()
        else:
            batch.db_set("status", "Rolled Back")  # as sepa_rollback_manager writes it

    def test_a_cancelled_or_rolled_back_batch_counts_when_its_file_may_be_at_the_bank(self):
        for number, way in enumerate(("cancelled", "rolled back")):
            with self.subTest(way=way):
                who, _batch = self.leave_with_batch_refund(
                    f"RefUndone{number}", lambda batch: self.undo_refund(batch, way)
                )
                (task,) = self.tasks_refund(who.invoice)
                self.assertIn("its file may already be at the bank", task.description)

    def test_no_task_for_a_cancelled_or_rolled_back_batch_without_a_file(self):
        def without_file(who):
            batch = self.draft_refund(who)
            # Mock justified: a submitted batch whose file was not made
            with patch(XML_GENERATION):
                batch.submit()
            batch.reload()
            self.assertFalse(batch.sepa_file_generated or batch.sepa_file or batch.sepa_message_id)
            return batch

        for number, way in enumerate(("cancelled", "rolled back")):
            with self.subTest(way=way):
                who, _batch = self.leave_with_batch_refund(
                    f"RefNoFile{number}", lambda batch: self.undo_refund(batch, way), without_file
                )
                self.assertEqual(self.tasks_refund(who.invoice), [])

    def test_a_task_when_it_is_booked_before_the_date_or_not_booked_after_it(self):
        def booked_early(batch):
            self.assertGreaterEqual(getdate(batch.batch_date), getdate(today()))
            self.assertEqual(batch.mark_invoices_as_paid(), 1)

        def date_passed(batch):
            frappe.db.set_value("Direct Debit Batch", batch.name, "batch_date", add_days(today(), -2))

        for number, change in enumerate((booked_early, date_passed)):
            with self.subTest(change=change.__name__):
                who, _batch = self.leave_with_batch_refund(f"RefTask{number}", change)
                self.assertEqual(len(self.tasks_refund(who.invoice)), 1)

    def test_booked_and_the_date_is_only_just_past(self):
        """The bank collects on the next business day, so after a weekend or holidays it can still come."""
        for days, tasks in ((1, 1), (refund_task.DAYS_THE_BANK_MAY_BE_LATER, 1), (refund_task.DAYS_THE_BANK_MAY_BE_LATER + 1, 0)):
            with self.subTest(days=days):

                def booked(batch, days=days):
                    frappe.db.set_value("Direct Debit Batch", batch.name, "batch_date", add_days(today(), -days))
                    self.assertEqual(batch.mark_invoices_as_paid(), 1)

                who, _batch = self.leave_with_batch_refund(f"RefDays{days}", booked)
                self.assertEqual(len(self.tasks_refund(who.invoice)), tasks)

    def test_the_booking_of_one_batch_does_not_count_for_another(self):
        """The first batch was cancelled in the app, but its file is at the bank. The second one is booked."""
        who = self.member_with_dues_invoice_4648("RefTwo")
        first = self.sent_refund(who)
        first.cancel()
        second = self.sent_refund(who)
        for batch in (first, second):
            frappe.db.set_value("Direct Debit Batch", batch.name, "batch_date", add_days(today(), -30))
        second.reload()
        self.assertEqual(second.mark_invoices_as_paid(), 1)
        self.terminate_4648(who, "Quit")
        (task,) = self.tasks_refund(who.invoice)
        self.assertIn(first.name, task.description)
        self.assertNotIn(second.name, task.description)

    def test_who_ends_the_membership_does_not_read_the_task(self):
        """A national board member may end a membership, but may not read invoices."""
        who = self.member_with_dues_invoice_4648("RefOwner")
        self.sent_refund(who)
        board = self.create_test_user(
            f"refund-board-{self.token}@example.org", roles=[Roles.NATIONAL_BOARD_MEMBER]
        ).name
        with self.as_user(board):
            result = refund_task.create_refund_tasks_safe(who.member)
            self.assertFalse(frappe.has_permission("Sales Invoice", "read", who.invoice))
        self.assertEqual((len(result["created"]), result["errors"]), (1, []))
        (task,) = self.tasks_refund(who.invoice)
        todo = frappe.get_doc("ToDo", task.name)
        self.assertFalse(todo.has_permission("read", user=board))
        self.assertTrue(todo.has_permission("read", user=self.treasurer))

    def test_a_member_who_paid_by_transfer_as_well_gets_a_task(self):
        who, _batch = self.leave_with_batch_refund(
            "RefPaid", lambda batch: self.pay_4648(batch.invoices[0].invoice)
        )
        self.assertEqual(len(self.tasks_refund(who.invoice)), 1)

    def test_only_the_dues_of_the_member_who_leaves(self):
        who = self.member_with_dues_invoice_4648("RefMine")
        other = self.member_with_dues_invoice_4648("RefOther")
        # The other member's dues on the customer of the one who leaves.
        foreign = self.dues_invoice_4648(
            frappe.get_doc("Member", other.member),
            who.customer,
            frappe.get_doc("Membership Dues Schedule", other.schedule),
        ).name
        self.sent_refund(other, foreign)
        self.terminate_4648(who, "Quit")
        self.assertEqual(self.tasks_refund(foreign), [])
        self.terminate_4648(other, "Quit")
        self.assertEqual(len(self.tasks_refund(foreign)), 1)

    def test_the_direct_call_makes_the_task_too(self):
        who = self.member_with_dues_invoice_4648("RefDirect")
        self.sent_refund(who)
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            execute_safe_termination(who.member, "Administrative")
        self.assertEqual(len(self.tasks_refund(who.invoice)), 1)

    # ------------------------------------------------------------------ who, how often, and failures

    def test_not_twice_also_after_staff_closed_it(self):
        who, _batch = self.leave_with_batch_refund("RefOnce")
        (task,) = self.tasks_refund(who.invoice)
        todo = frappe.get_doc("ToDo", task.name)
        todo.description = f"<div><p>{todo.description} done</p></div>"
        todo.status = "Closed"
        todo.save()
        self.assertEqual(refund_task.create_refund_tasks_safe(who.member), {"created": [], "errors": []})
        self.assertEqual(len(self.tasks_refund(who.invoice)), 1)

    def test_a_treasurer_who_leaves_does_not_get_the_task_about_themselves(self):
        who = self.member_with_dues_invoice_4648("RefSelf")
        self.sent_refund(who)
        frappe.db.set_value("Member", who.member, "user", self.treasurer)
        self.assertNotIn(self.treasurer, refund_task._recipients(who.member))

    def test_without_a_treasurer_the_administrators_get_it(self):
        admin = self.create_test_user(f"refund-admin-{self.token}@example.org", roles=[Roles.VERENIGINGEN_ADMIN]).name
        who = self.member_with_dues_invoice_4648("RefAdmin")
        self.sent_refund(who)
        # Mock justified: the site may hold treasurers of its own
        with patch(
            "verenigingen.verenigingen_payments.mollie.utils.held_reversals.treasurer_users", return_value=[]
        ):
            self.terminate_4648(who, "Quit")
        self.assertEqual(len(self.tasks_refund(who.invoice, admin)), 1)

    def test_a_failure_is_logged_and_does_not_stop_the_termination(self):
        self.expectErrorLog("Termination: refund task not created")
        who = self.member_with_dues_invoice_4648("RefFails")
        self.sent_refund(who)
        before = frappe.db.count("Error Log", {"method": "Termination: refund task not created"})
        with patch.object(refund_task, "_recipients", side_effect=RuntimeError("no list")):
            request = self.terminate_4648(who, "Quit")
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Termination: refund task not created"}), before + 1
        )
        self.assertEqual(self.tasks_refund(who.invoice), [])
        self.assertTrue(any("No task was made" in d and who.invoice in d for _a, d in self.audit_4648(request)))

    def test_a_lock_error_passes_on(self):
        who = self.member_with_dues_invoice_4648("RefLock")
        self.sent_refund(who)
        for match in ("tabDirect Debit Batch Invoice", "INSERT INTO `tabToDo`"):
            with self.subTest(match=match):
                with driver_fault(1205, frames={"create_refund_tasks_safe"}, match=match) as fired:
                    with self.assertRaises(frappe.QueryTimeoutError):
                        refund_task.create_refund_tasks_safe(who.member)
                self.assertTrue(fired)
