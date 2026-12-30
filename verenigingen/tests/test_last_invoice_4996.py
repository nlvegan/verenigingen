"""#4996: an open invoice that runs past the last day of a membership is replaced by a smaller one, or staff get
a task when it may not be touched.

The end is set by the real approval of a termination request, and the batches are real.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, formatdate, getdate, today
from freezegun import freeze_time

from verenigingen.api.manual_invoice_generation import generate_manual_invoice
from verenigingen.services.billing import last_invoice
from verenigingen.services.billing.last_period import days_in, last_day_of_membership, whole_period
from verenigingen.tests import test_terminated_members_4648 as terminated  # the module: its tests must not run here
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.support.sepa_test_configuration import (
    apply_sepa_test_configuration,
    sepa_test_field_values,
)
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen_payments.api.dd_batch_optimizer import get_eligible_invoices_for_batching
from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor
from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor

XML_GENERATION = (
    "verenigingen.verenigingen_payments.services.sepa_xml_generation_service."
    "sepa_xml_service.generate_sepa_xml_for_batch"
)
DUES = 100.00
READ_ONLY = ("_check_period_anchor", "_validate_sepa_mandate")
FIELDS = [
    "name",
    "docstatus",
    "grand_total",
    "outstanding_amount",
    "custom_coverage_start_date",
    "custom_coverage_end_date",
    "custom_full_period_start",
    "custom_full_period_end",
]


class LastInvoiceCase4996(terminated.TerminatedMembersBase4648):
    @classmethod
    def setUpClass(cls):
        backup = CommittingSingletonBackup(*sepa_test_field_values(""))
        backup.backup()
        cls.addClassCleanup(backup.restore)
        super().setUpClass()
        apply_sepa_test_configuration()

    def setUp(self):
        super().setUp()
        # The generator needs an income account of the company that the SEPA test configuration sets
        company = frappe.db.get_single_value("Verenigingen Settings", "company")
        income = frappe.db.get_value("Company", company, "default_income_account") or frappe.db.get_value(
            "Account", {"company": company, "root_type": "Income", "is_group": 0}
        )
        frappe.db.set_single_value("Verenigingen Payments Settings", "dues_income_account", income)
        self.treasurer = self.create_test_user(f"last-{self.token}@example.org", roles=[Roles.TREASURER]).name

    def member_4996(self, prefix, submit=True):
        """A monthly member with one open invoice of 100 euros, for the period that began today."""
        who = self.member_with_dues_invoice_4648(prefix, overdue=False)
        frappe.get_doc("Sales Invoice", who.invoice).cancel()
        # Stated shortcuts: the fixture makes a yearly schedule, and a membership that cannot be left for a year
        frappe.db.set_value("Membership", {"member": who.member}, "commitment_end_date", None)
        frappe.db.set_value(
            "Membership Dues Schedule", who.schedule, {"billing_frequency": "Monthly", "dues_rate": DUES}
        )
        schedule = frappe.get_doc("Membership Dues Schedule", who.schedule)
        who.start = getdate(today())
        who.end = whole_period(schedule, who.start).end
        who.invoice = self.dues_invoice_4648(
            frappe.get_doc("Member", who.member),
            who.customer,
            schedule,
            amount=DUES,
            overdue=False,
            submit=submit,
            custom_coverage_start_date=who.start,
            custom_coverage_end_date=who.end,
            is_membership_invoice=1,
        ).name
        return who

    def approve_4996(self, who, last_day):
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": who.member,
                "termination_type": "Voluntary",
                "termination_reason": "Test reason 4996",
                "termination_date": last_day,
            }
        ).insert()
        request.approve_request("approved")
        request.reload()
        self.assertEqual(request.status, "Approved")
        return request

    def draft_batch_4996(self, *members):
        values = None
        for who in members:
            full_name = frappe.db.get_value("Member", who.member, "full_name")
            one = terminated.TestRound2SharedCustomerAndOutcomes4648.batch_values_4648(
                self, who, who.invoice, full_name
            )
            one["invoices"][0]["amount"] = DUES
            if values:
                values["invoices"] += one["invoices"]
            else:
                values = one
        return frappe.get_doc(values).insert()

    def invoice_4996(self, name):
        return frappe.db.get_value("Sales Invoice", name, FIELDS, as_dict=True)

    def open_4996(self, who):
        """The invoices with dues that are not cancelled."""
        return frappe.get_all(
            "Sales Invoice",
            {"member": who.member, "docstatus": ["<", 2]},
            FIELDS,
            order_by="custom_coverage_start_date asc",
        )

    def tasks_4996(self, who, reference=None):
        return frappe.get_all(
            "ToDo",
            {"reference_name": reference or who.invoice, "allocated_to": self.treasurer},
            pluck="description",
        )

    def part_4996(self, who, last_day, rate=DUES):
        return flt(rate * days_in(who.start, last_day) / days_in(who.start, who.end) + 1e-9, 2)

    def assert_replaced_4996(self, who, last_day):
        self.assertEqual(self.invoice_4996(who.invoice).docstatus, 2)
        (new,) = self.open_4996(who)
        self.assertEqual(
            (getdate(new.custom_coverage_start_date), getdate(new.custom_coverage_end_date)), (who.start, last_day)
        )
        self.assertEqual(
            (getdate(new.custom_full_period_start), getdate(new.custom_full_period_end)), (who.start, who.end)
        )
        self.assertEqual(flt(new.grand_total, 2), self.part_4996(who, last_day))
        self.assertEqual(self.tasks_4996(who), [])
        return new

    def assert_left_4996(self, who, last_day, *texts):
        """The invoice is as it was, and there is one task with the difference and these texts."""
        invoice = self.invoice_4996(who.invoice)
        self.assertEqual((invoice.docstatus, flt(invoice.grand_total, 2)), (1, DUES))
        self.assertEqual([row.name for row in self.open_4996(who)], [who.invoice])
        (task,) = self.tasks_4996(who)
        owed = self.part_4996(who, last_day)
        for text in (who.member, who.invoice, formatdate(last_day), f"{owed:.2f}", f"{DUES - owed:.2f}", *texts):
            self.assertIn(text.replace(".", ","), task.replace(".", ","))
        return task


class TestTheOpenInvoiceIsReplaced4996(LastInvoiceCase4996):
    def test_an_invoice_nobody_touched_is_replaced(self):
        who = self.member_4996("Rep")
        last_day = add_days(who.start, 14)
        request = self.approve_4996(who, last_day)
        new = self.assert_replaced_4996(who, last_day)
        self.assertEqual(new.docstatus, 1)
        item = frappe.get_doc("Sales Invoice", new.name).items[0]
        self.assertIn(f"15 of {days_in(who.start, who.end)} days", item.description)
        comments = frappe.get_all(
            "Comment", {"reference_name": request.name, "comment_type": "Comment"}, pluck="content"
        )
        self.assertTrue([c for c in comments if who.invoice in c and new.name in c], comments)

    def test_the_borders(self):
        """1 to 3 days are free, the 4th is billed, and an invoice up to the last day is not touched."""
        for days, billed in ((1, False), (3, False), (4, True)):
            with self.subTest(days=days):
                who = self.member_4996(f"Bord{days}")
                last_day = add_days(who.start, days - 1)
                self.approve_4996(who, last_day)
                if billed:
                    self.assert_replaced_4996(who, last_day)
                else:
                    self.assertEqual(self.open_4996(who), [])
                    self.assertEqual(self.tasks_4996(who), [])
        who = self.member_4996("BordOne")
        self.approve_4996(who, add_days(who.end, -1))
        self.assert_replaced_4996(who, add_days(who.end, -1))
        for days in (0, 1):
            with self.subTest(after_the_end=days):
                who = self.member_4996(f"BordEnd{days}")
                self.approve_4996(who, add_days(who.end, days))
                self.assertEqual([row.name for row in self.open_4996(who)], [who.invoice])
                self.assertEqual(self.tasks_4996(who), [])

    def test_the_part_is_of_what_the_invoice_asked(self):
        """New dues count from the next period on."""
        who = self.member_4996("Rate")
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "dues_rate", 2 * DUES)
        self.approve_4996(who, add_days(who.start, 14))
        self.assert_replaced_4996(who, add_days(who.start, 14))

    def test_the_termination_keeps_an_invoice_for_one_day(self):
        """The end is the first day of the period. Its invoices for later periods go, this one does not."""
        who = self.member_4996("OneDay")
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "billing_frequency", "Weekly")
        frappe.db.set_value("Sales Invoice", who.invoice, "custom_coverage_end_date", add_days(who.start, 6))
        request = self.approve_4996(who, who.start)
        (new,) = self.open_4996(who)
        self.assertEqual(getdate(new.custom_coverage_end_date), who.start)
        self.assertEqual(flt(new.grand_total, 2), flt(DUES / 7, 2))
        request.cancel_outstanding_invoices = 0
        with patch("frappe.db.begin"), patch("frappe.db.commit"):
            request.execute_termination()
        self.assertEqual(self.open_4996(who), [new])

    def test_every_part_follows_from_the_first_full_amount(self):
        """€ 100 for the period, whatever the dues become and however often the date moves."""
        who = self.member_4996("Orig")
        request = self.approve_4996(who, add_days(who.start, 19))
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "dues_rate", 4 * DUES)
        schedule = lambda: frappe.get_doc("Membership Dues Schedule", who.schedule)

        def move(day):
            request.reload()
            request.termination_date = add_days(who.start, day - 1)
            request.save()

        def total(day):
            rows = self.open_4996(who)
            self.assertEqual(getdate(rows[-1].custom_coverage_end_date), add_days(who.start, day - 1))
            self.assertEqual(flt(sum(row.grand_total for row in rows), 2), self.part_4996(who, add_days(who.start, day - 1)))
            self.assertLessEqual(sum(row.grand_total for row in rows), DUES)

        total(20)
        for day, bill in ((15, False), (10, False), (25, True), (14, False), (8, False), (27, True)):
            with self.subTest(day=day):
                move(day)
                if bill:  # later: the next invoice bills the rest
                    self.assertTrue(schedule().generate_invoice())
                total(day)
        request.reload()
        request.status = "Cancelled"
        request.save()
        rest = schedule().generate_invoice()
        self.assertEqual(getdate(rest.custom_coverage_end_date), who.end)
        self.assertEqual(flt(sum(row.grand_total for row in self.open_4996(who)), 2), DUES)
        following = schedule().generate_invoice()
        self.assertEqual(flt(following.grand_total, 2), 4 * DUES, "the new dues count from the next period")

    def test_nothing_is_billed_after_the_last_day_even_when_forced(self):
        who = self.member_4996("Forced")
        last_day = add_days(who.start, 14)
        self.approve_4996(who, last_day)
        before = self.open_4996(who)
        self.assertIsNone(frappe.get_doc("Membership Dues Schedule", who.schedule).generate_invoice(force=True))
        by_hand = generate_manual_invoice(who.member)
        self.assertFalse(by_hand["success"])
        self.assertIn(formatdate(last_day), str(by_hand))
        schedule = frappe.get_doc("Membership Dues Schedule", who.schedule)
        self.assertIsNone(SEPABatchProcessor().create_dues_invoice(schedule, today()))
        self.assertEqual(self.open_4996(who), before)

    def test_a_cancellation_date_is_a_cancellation(self):
        """Whatever `renewal_date` says: only somebody who cancels writes the date on a running membership."""
        who = self.member_4996("NoType")
        membership = frappe.db.get_value("Membership", {"member": who.member})
        self.assertEqual(frappe.db.get_value("Membership", membership, "cancellation_type"), "Immediate", "a default")
        frappe.db.set_value("Membership", membership, "cancellation_date", add_days(who.start, -30))
        self.assertEqual(last_day_of_membership(who.member), add_days(who.start, -30))
        self.assertFalse(frappe.get_doc("Membership Dues Schedule", who.schedule).generate_invoice(force=True))
        frappe.db.set_value("Membership", membership, "status", "Cancelled")
        self.assertEqual(last_day_of_membership(who.member), add_days(who.start, -30), "an imported old one")

    def test_a_draft_invoice_is_replaced(self):
        who = self.member_4996("Dra", submit=False)
        last_day = add_days(who.start, 14)
        self.approve_4996(who, last_day)
        self.assertEqual(self.tasks_4996(who), [])
        # Its number is free again and may be used for the new one, so look at what is there
        (new,) = self.open_4996(who)
        self.assertEqual(flt(new.grand_total, 2), self.part_4996(who, last_day))

    def test_an_earlier_date_replaces_it_again_and_a_later_one_does_not(self):
        who = self.member_4996("Again")
        request = self.approve_4996(who, add_days(who.start, 19))
        request.termination_date = add_days(who.start, 9)
        request.save()
        self.assert_replaced_4996(who, add_days(who.start, 9))
        (part,) = self.open_4996(who)

        request.termination_date = add_days(who.start, 14)
        request.save()
        self.assertEqual(self.open_4996(who), [part])
        # The rest of the same period follows with the next invoice, and together they are the part up to then.
        rest = frappe.get_doc("Membership Dues Schedule", who.schedule).generate_invoice()
        self.assertEqual(getdate(rest.custom_coverage_start_date), add_days(who.start, 10))
        self.assertEqual(getdate(rest.custom_coverage_end_date), add_days(who.start, 14))
        self.assertEqual(
            flt(part.grand_total + rest.grand_total, 2), self.part_4996(who, add_days(who.start, 14))
        )

    def test_a_withdrawn_request_bills_the_rest_of_the_period(self):
        who = self.member_4996("Back")
        request = self.approve_4996(who, add_days(who.start, 14))
        (part,) = self.open_4996(who)
        request.status = "Cancelled"
        request.save()
        self.assertIsNone(last_day_of_membership(who.member))
        schedule = frappe.get_doc("Membership Dues Schedule", who.schedule)
        rest = schedule.generate_invoice()
        self.assertEqual(getdate(rest.custom_coverage_end_date), who.end)
        self.assertEqual(flt(part.grand_total + rest.grand_total, 2), DUES)
        schedule.reload()
        start, end = schedule.calculate_next_coverage_period()
        self.assertEqual(getdate(start), add_days(who.end, 1))
        self.assertEqual(getdate(end), whole_period(schedule, start).end)

    def test_an_invoice_of_somebody_else_on_the_same_customer_stays(self):
        who, other = self.member_4996("Mine"), self.member_4996("Other")
        frappe.db.set_value("Sales Invoice", other.invoice, "customer", who.customer)  # stated shortcut
        self.approve_4996(who, add_days(who.start, 14))
        self.assertEqual(self.invoice_4996(other.invoice).docstatus, 1)
        self.assertEqual(self.tasks_4996(other), [])
        self.assertEqual(self.invoice_4996(who.invoice).docstatus, 2, "control")

    def test_a_pending_request_changes_nothing(self):
        who = self.member_4996("Pend")
        frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": who.member,
                "termination_type": "Voluntary",
                "termination_reason": "Test reason 4996",
                "termination_date": add_days(who.start, 14),
            }
        ).insert()
        self.assertIsNone(last_day_of_membership(who.member))
        self.assertEqual([row.name for row in self.open_4996(who)], [who.invoice])


class TestDirectDebitBatches4996(LastInvoiceCase4996):
    def without_file_4996(self, batch):
        # Mock justified: a submitted batch whose file was not made
        with patch(XML_GENERATION):
            batch.submit()
        batch.reload()
        self.assertFalse(batch.sepa_file_generated or batch.sepa_file or batch.sepa_message_id)
        return batch

    def test_proof_a_submitted_batch_refuses_another_invoice_in_a_row(self):
        who = self.member_4996("Proof")
        batch = self.without_file_4996(self.draft_batch_4996(who))
        batch.invoices[0].amount = 12
        with self.assertRaises(frappe.UpdateAfterSubmitError):
            batch.save()

    def test_a_draft_batch_gets_the_smaller_invoice(self):
        who = self.member_4996("DraftB")
        batch = self.draft_batch_4996(who)
        last_day = add_days(who.start, 14)
        self.approve_4996(who, last_day)
        new = self.assert_replaced_4996(who, last_day)
        batch.reload()
        self.assertEqual([(row.invoice, flt(row.amount, 2)) for row in batch.invoices], [(new.name, new.grand_total)])
        self.assertEqual(flt(batch.total_amount, 2), flt(new.grand_total, 2))
        self.assertIn(new.name, batch.batch_log)

    def test_a_free_period_leaves_the_draft_batch(self):
        who, other = self.member_4996("FreeB"), self.member_4996("StaysB")
        batch = self.draft_batch_4996(who, other)
        self.approve_4996(who, add_days(who.start, 1))
        batch.reload()
        self.assertEqual([row.invoice for row in batch.invoices], [other.invoice])
        self.assertEqual((flt(batch.total_amount), batch.entry_count), (DUES, 1))
        self.assertEqual(self.open_4996(who), [])

    def test_a_batch_of_after_the_last_day_takes_it_until_the_termination_is_executed(self):
        who = self.member_4996("LateB")
        request = self.approve_4996(who, add_days(who.start, 14))
        (new,) = self.open_4996(who)
        with freeze_time(add_days(who.start, 16)):
            self.assertIn(new.name, [row.invoice for row in get_eligible_invoices_for_batching()])
            request.cancel_outstanding_invoices = 0
            with patch("frappe.db.begin"), patch("frappe.db.commit"):
                request.execute_termination()
            self.assertEqual(self.invoice_4996(new.name).docstatus, 1)
            self.assertNotIn(new.name, [row.invoice for row in get_eligible_invoices_for_batching()])

    def test_the_only_row_of_a_batch_cannot_go_so_the_invoice_stays(self):
        who = self.member_4996("OnlyB")
        batch = self.draft_batch_4996(who)
        self.approve_4996(who, add_days(who.start, 1))
        self.assertEqual(self.invoice_4996(who.invoice).docstatus, 1)
        batch.reload()
        self.assertEqual([row.invoice for row in batch.invoices], [who.invoice])
        (task,) = self.tasks_4996(who)
        self.assertIn("by hand", task)

    def test_a_submitted_batch_stays_with_and_without_a_file(self):
        for name in ("with a file", "without a file"):
            with self.subTest(name=name):
                who = self.member_4996("SubW" if name == "with a file" else "SubWo")
                batch = self.draft_batch_4996(who)
                if name == "with a file":
                    batch.submit()
                    batch.reload()
                    self.assertTrue(batch.sepa_file_generated)
                else:
                    self.without_file_4996(batch)
                last_day = add_days(who.start, 14)
                request = self.approve_4996(who, last_day)
                self.assert_left_4996(who, last_day, batch.name, "may still collect it", "Wait for the collection")
                self.assertEqual(frappe.get_doc("Direct Debit Batch", batch.name).invoices[0].invoice, who.invoice)
                # The termination itself makes a task for such a batch too: not a second one
                with patch("frappe.db.begin"), patch("frappe.db.commit"):
                    request.execute_termination()
                self.assertEqual(len(self.tasks_4996(who)), 1)


class TestAnInvoiceInUseStays4996(LastInvoiceCase4996):
    def test_every_payment_that_is_under_way(self):
        def ponto(who):
            self.link_4996(who, "Pending Authorization")

        def mollie(who):
            frappe.db.set_value("Sales Invoice", who.invoice, "payment_id", "tr_4996")

        def retry(who):
            frappe.get_doc(
                {
                    "doctype": "SEPA Payment Retry",
                    "invoice": who.invoice,
                    "member": who.member,
                    "membership": frappe.db.get_value("Membership", {"member": who.member}),
                    "original_amount": DUES,
                    "status": "Scheduled",
                }
            ).insert()

        def plan(who):
            doc = frappe.get_doc({"doctype": "Payment Plan", "member": who.member, "status": "Active"})
            doc.name = f"PLAN-{who.member}"
            doc.db_insert()  # stated shortcut: only the row is looked at

        def request(who):
            doc = frappe.get_doc(
                {
                    "doctype": "Payment Request",
                    "reference_doctype": "Sales Invoice",
                    "reference_name": who.invoice,
                    "docstatus": 1,
                    "status": "Requested",
                }
            )
            doc.name = f"PREQ-{who.member}"
            doc.db_insert()  # stated shortcut: only the row is looked at

        for number, (change, text) in enumerate(
            ((request, "payment request"), (ponto, "Ponto"), (mollie, "Mollie payment"), (retry, "tried again"), (plan, "payment plan"))
        ):
            with self.subTest(change=change.__name__):
                who = self.member_4996(f"Use{number}")
                change(who)
                last_day = add_days(who.start, 14)
                self.approve_4996(who, last_day)
                self.assert_left_4996(who, last_day, text, "by hand")

    def link_4996(self, who, status):
        doc = frappe.get_doc(
            {"doctype": "Ponto Payment Link", "sales_invoice": who.invoice, "amount": DUES, "status": status}
        )
        doc.name = f"LINK-{who.invoice}"
        doc.db_insert()  # stated shortcut: only the row is looked at

    def test_a_link_that_ended_does_not_keep_the_invoice(self):
        who = self.member_4996("Expired")
        self.link_4996(who, "Expired")
        last_day = add_days(who.start, 14)
        self.approve_4996(who, last_day)
        self.assert_replaced_4996(who, last_day)

    def test_a_partly_paid_invoice_stays_and_a_paid_one_gives_no_task(self):
        who = self.member_4996("Partly")
        self.pay_4648(who.invoice, 5)
        self.approve_4996(who, add_days(who.start, 14))
        self.assert_left_4996(who, add_days(who.start, 14), "partly paid")

        who = self.member_4996("Paid")
        self.pay_4648(who.invoice)
        self.approve_4996(who, add_days(who.start, 14))
        self.assertEqual([row.name for row in self.open_4996(who)], [who.invoice])
        self.assertEqual(self.tasks_4996(who), [])

    def test_a_swallowed_deadlock_is_raised_all_the_same(self):
        """The server has undone the approval too, so it may not end as if it were approved."""
        who = self.member_4996("Swal")

        def swallowed(*args):
            frappe.db.rollback()  # what a 1213 does; the code that swallows it then carries on
            return None

        # Mock justified: fault injection. The rows of this test are gone after it, so nothing else is checked.
        with patch.object(last_invoice, "_replace", swallowed):
            with self.assertRaises(frappe.QueryDeadlockError):
                last_invoice.bill_only_up_to_the_last_day(self.leaving_4996(who))

    def leaving_4996(self, who):
        frappe.db.set_value(
            "Membership",
            {"member": who.member},
            {"cancellation_date": add_days(who.start, 14), "renewal_date": add_days(who.start, 15)},
        )
        return who.member

    def test_a_check_that_fails_gives_a_task(self):
        who = self.member_4996("Check")
        self.leaving_4996(who)
        # Mock justified: fault injection, before an invoice is looked at
        with patch.object(last_invoice, "_handle", side_effect=ValueError("boom 4996")):
            (sentence,) = last_invoice.bill_only_up_to_the_last_day(who.member)
        self.assertIn("could not be checked", sentence)
        self.assertEqual(len(self.tasks_4996(who, who.member)), 1)

    def test_a_failure_halfway_leaves_the_old_invoice(self):
        who = self.member_4996("Half")
        batch = self.draft_batch_4996(who)
        last_day = add_days(who.start, 14)
        # Mock justified: fault injection after the old invoice is cancelled and the new one is made
        with patch.object(last_invoice, "_change_row", side_effect=frappe.ValidationError("boom 4996")):
            self.approve_4996(who, last_day)
        self.assert_left_4996(who, last_day, "boom 4996")
        batch.reload()
        self.assertEqual(batch.invoices[0].invoice, who.invoice)

    def test_a_lock_error_goes_up_as_itself(self):
        for code, error in ((1205, frappe.QueryTimeoutError), (1213, frappe.QueryDeadlockError)):
            for function in (
                "_replace",
                "_check_period_anchor",
                "_validate_sepa_mandate",
                "_build_invoice_document",
                "on_submit",
            ):
                with self.subTest(code=code, function=function):
                    who = self.member_4996(f"Lock{code}{function[:3]}")
                    request = frappe.get_doc(
                        {
                            "doctype": "Membership Termination Request",
                            "member": who.member,
                            "termination_type": "Voluntary",
                            "termination_reason": "Test reason 4996",
                            "termination_date": add_days(who.start, 14),
                        }
                    ).insert()
                    with driver_fault(code, frames={function}, write_only=function not in READ_ONLY, persistent=True) as fired:
                        with self.assertRaises(error):
                            request.approve_request("approved")
                    self.assertTrue(fired, "the fault did not fire")


class TestMollie4996(LastInvoiceCase4996):
    def payment_4996(self, amount):
        paid = frappe.utils.now_datetime() + timedelta(minutes=-1)
        return SimpleNamespace(
            id=f"tr_{frappe.generate_hash(length=8)}",
            amount={"value": f"{amount:.2f}", "currency": "EUR"},
            paid_at=paid.isoformat(),
            status="paid",
        )

    def test_proof_where_a_full_payment_goes_when_the_invoice_is_smaller(self):
        """Mollie is not contacted: the payment is a stub. In the last period it pays the smaller invoice, and what
        is too much stays on the account of the member. After the last day no invoice is found for it."""
        who = self.member_4996("Molly")
        # Mock justified: no client may be made
        processor = DuesPaymentProcessor.__new__(DuesPaymentProcessor)
        self.assertEqual(
            processor._match_open_dues_invoice(who.member, self.payment_4996(DUES)), who.invoice, "control"
        )
        self.approve_4996(who, add_days(who.start, 14))
        (new,) = self.open_4996(who)
        payment = self.payment_4996(DUES)
        self.assertEqual(processor._match_open_dues_invoice(who.member, payment), new.name)
        with provisioned_mollie_settings(commits=False):
            entry = frappe.get_doc(
                "Payment Entry",
                processor._create_payment_entry_for_dues(who.member, payment, invoice_name=new.name),
            )
        self.assertEqual(flt(entry.paid_amount, 2), DUES)
        self.assertEqual([(row.reference_name, row.allocated_amount) for row in entry.references], [(new.name, new.grand_total)])
        self.assertEqual(flt(entry.unallocated_amount, 2), flt(DUES - new.grand_total, 2))

        who = self.member_4996("Late")
        self.approve_4996(who, add_days(who.start, 14))
        late = self.payment_4996(DUES)
        late.paid_at = f"{add_days(who.start, 20)}T10:00:00+00:00"
        self.assertIsNone(processor._match_open_dues_invoice(who.member, late))

    def test_staff_hear_once_that_the_subscription_goes_on(self):
        who = self.member_4996("Sub")
        frappe.db.set_value("Member", who.member, "mollie_subscription_id", "sub_4996")
        last_day = add_days(who.start, 14)
        self.approve_4996(who, last_day)
        (task,) = self.tasks_4996(who, who.member)
        for text in ("Mollie collects the full dues", formatdate(last_day)):
            self.assertIn(text, task)
        last_invoice.bill_only_up_to_the_last_day(who.member)
        self.assertEqual(len(self.tasks_4996(who, who.member)), 1)
