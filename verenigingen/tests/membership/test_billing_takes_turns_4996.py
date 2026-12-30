"""#4996: an approval and the billing of the same member at the same moment.

Two REAL sessions on their own connections run the real code, in both orders, with `innodb_snapshot_isolation` OFF
(MariaDB 10.6, CI) and ON (the default of 11.6+). What may never be left is an approved request next to a full
invoice that nobody is told about: whoever comes second must see the other's work, or be refused with a lock error.
"""

import threading
from functools import partial
from unittest import mock

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe.utils import add_days, flt, getdate, today

from verenigingen.services.billing import member_lock
from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    BulkInvoiceGenerationService,
)
from verenigingen.services.billing.last_period import days_in
from verenigingen.services.termination.termination_integration import _cancel_and_record
from verenigingen.tests.membership import test_last_period_4996 as periods  # the module: its tests must not run here
from verenigingen.tests.membership.test_member_check_then_insert_4630 import _Session4630
from verenigingen.utils.retry_utilities import execute_with_deadlock_retry
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

REQUEST = "Membership Termination Request"
WAIT = 40


class TestBillingTakesTurns4996(periods.LastPeriodCase4996):
    def setUp(self):
        super().setUp()
        self.site = frappe.local.site
        self.members = []
        # Mock justified: the rows are committed, so a real worker of this bench would run the queued jobs (the
        # account, the payment history), and lock and change the rows of this test while the sessions run.
        queue = mock.patch.object(frappe, "enqueue")
        queue.start()
        self.addCleanup(queue.stop)

    def tearDown(self):
        """The sessions commit for real, so the harness never saw what they made."""
        frappe.db.rollback()
        for member in self.members:
            invoices = frappe.get_all("Sales Invoice", {"member": member}, pluck="name")
            for name in frappe.get_all(
                "Payment Entry Reference", {"reference_name": ["in", invoices]}, pluck="parent", distinct=True
            ):
                self.track_doc("Payment Entry", name)
            for doctype in ("Sales Invoice", REQUEST):
                for name in frappe.get_all(doctype, {"member": member}, pluck="name", order_by="creation desc"):
                    self.track_doc(doctype, name)
        super().tearDown()

    def _create_committed_member_4996(self):
        """A member whose next period begins today, with a request that waits for its approval."""
        who = self.member_4996(start=add_days(today(), -40), amount=100.00)
        self.members.append(who.member)
        frappe.db.set_value("Membership", who.membership, "commitment_end_date", None)  # stated shortcut
        who.start = self.next_start_4996(who)
        who.last_day = getdate(add_days(who.start, 14))
        who.request = frappe.get_doc(
            {
                "doctype": REQUEST,
                "member": who.member,
                "termination_type": "Voluntary",
                "termination_reason": "Test reason 4996",
                "termination_date": who.last_day,
            }
        ).insert().name
        self._create_commit_4996()
        return who

    def _create_commit_4996(self):
        """The sessions must see the rows. What is committed is deleted in tearDown."""
        frappe.db.commit()

    def session_4996(self, body, mode):
        return _Session4630(self.site, body, mode)

    def modes_4996(self):
        known = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
        return ("OFF", "ON") if known else (None,)

    def last_invoice_4996(self, who):
        self._create_commit_4996()  # a new snapshot
        rows = [i for i in self.invoices_4996(who) if getdate(i.custom_coverage_start_date) == who.start]
        return rows[0] if rows else None

    def assert_part_4996(self, who):
        invoice = self.last_invoice_4996(who)
        self.assertEqual(getdate(invoice.custom_coverage_end_date), who.last_day)
        whole = days_in(invoice.custom_full_period_start, invoice.custom_full_period_end)
        self.assertEqual(flt(invoice.grand_total, 2), flt(100 * 15 / whole + 1e-9, 2))

    def approve_4996(self, who):
        frappe.get_doc(REQUEST, who.request).approve_request("approved")

    def bill_4996(self, who):
        return frappe.get_doc("Membership Dues Schedule", who.schedule).generate_invoice()

    def second_waits_for_first_4996(self, first, second, mode):
        """`second` reads (its snapshot is taken), `first` does its work, `second` starts and waits, `first`
        commits."""
        read, worked, started = threading.Event(), threading.Event(), threading.Event()

        def run_first(_session):
            assert read.wait(WAIT)
            first()
            worked.set()
            assert started.wait(WAIT)
            threading.Event().wait(1)  # the other one is at the lock by then

        def run_second(_session):
            frappe.db.sql("SELECT COUNT(*) FROM `tabSales Invoice`")
            read.set()
            assert worked.wait(WAIT)
            started.set()
            return second()

        a, b = self.session_4996(run_first, mode), self.session_4996(run_second, mode)
        a.start()
        b.start()
        for session in (a, b):
            session.join(WAIT * 2)
            self.assertFalse(session.is_alive())
        self.assertIsNone(a.error, repr(a.error))
        return b

    # ---------------------------------------------------- a payment of the invoice that is cancelled

    def pay_4996(self, invoice, submitted=None, go_on=None):
        """The money of the member arrives; `submitted` is set just before it is booked on the invoice."""
        entry = get_payment_entry("Sales Invoice", invoice)
        entry.reference_no, entry.reference_date = f"4996 {invoice}", today()
        entry.insert()
        if submitted:
            submitted.set()
            assert go_on.wait(WAIT)
        entry.submit()
        return entry.name

    def cancel_by_hand_4996(self, who, invoice):
        frappe.get_doc("Sales Invoice", invoice).cancel()

    def cancel_by_termination_4996(self, who, invoice):
        results = {"invoices_cancelled": 0, "errors": [], "left_alone": []}
        _cancel_and_record(invoice, "Test reason 4996", results)
        return results

    def assert_no_money_on_a_cancelled_invoice_4996(self, invoice):
        self._create_commit_4996()  # a new snapshot
        paid = frappe.get_all(
            "Payment Entry Reference", {"reference_name": invoice, "docstatus": 1}, pluck="allocated_amount"
        )
        if frappe.db.get_value("Sales Invoice", invoice, "docstatus") == 2:
            self.assertEqual(paid, [], "booked on the cancelled invoice")
        else:
            self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), 100 - sum(paid))
        return bool(paid)

    def every_way_to_cancel_4996(self, check):
        ways = {
            "approval": lambda who, invoice: self.approve_4996(who),
            "by hand": self.cancel_by_hand_4996,
            "termination": self.cancel_by_termination_4996,
        }
        for mode in self.modes_4996():
            for name, cancel in ways.items():
                with self.subTest(innodb_snapshot_isolation=mode, cancelled=name):
                    who = self._create_committed_member_4996()
                    invoice = self.bill_4996(who).name
                    self._create_commit_4996()
                    check(mode, name, who, invoice, partial(cancel, who, invoice))

    def test_a_payment_that_read_the_invoice_before_it_was_cancelled(self):
        """The payment is refused with a lock error, which the routes that book payments try again."""

        def check(mode, _name, _who, invoice, cancel):
            b = self.second_waits_for_first_4996(cancel, lambda: self.pay_4996(invoice), mode)
            self.assertFalse(self.assert_no_money_on_a_cancelled_invoice_4996(invoice))
            self.assertIsInstance(b.error, NON_RESUMABLE_DB_ERRORS)
            with self.assertRaises(frappe.ValidationError):  # again: now it is seen that it was cancelled
                self.pay_4996(invoice)
            frappe.db.rollback()

        self.every_way_to_cancel_4996(check)

    def test_the_second_try_of_a_payment_sees_the_cancellation(self):
        """As the Mollie sync does it: try again after a lock error, then note the error and go on."""

        def check(mode, _name, _who, invoice, cancel):
            def pay():
                try:
                    return execute_with_deadlock_retry(lambda: self.pay_4996(invoice), log_errors=False)
                except frappe.ValidationError as error:
                    return error

            b = self.second_waits_for_first_4996(cancel, pay, mode)
            self.assertIsNone(b.error)
            self.assertIsInstance(b.result, frappe.ValidationError)
            self._create_commit_4996()  # a new snapshot
            self.assertFalse(frappe.db.exists("Payment Entry Reference", {"reference_name": invoice}))

        self.every_way_to_cancel_4996(check)

    def test_a_cancellation_that_read_the_invoice_before_it_was_paid(self):
        def check(mode, name, who, invoice, cancel):
            b = self.second_waits_for_first_4996(lambda: self.pay_4996(invoice), cancel, mode)
            self.assertTrue(self.assert_no_money_on_a_cancelled_invoice_4996(invoice))
            if name == "approval":  # again: a paid invoice stays
                self.assertIsInstance(b.error, NON_RESUMABLE_DB_ERRORS)
                self.approve_4996(who)
                self.assertTrue(self.assert_no_money_on_a_cancelled_invoice_4996(invoice))
            elif name == "termination" and not b.error:  # left alone, and the request says so
                self.assertEqual([row["invoice"] for row in b.result["left_alone"]], [invoice])
            else:
                self.assertIsInstance(b.error, (frappe.TimestampMismatchError, *NON_RESUMABLE_DB_ERRORS))

        self.every_way_to_cancel_4996(check)

    def test_a_payment_halfway_when_the_invoice_is_cancelled(self):
        """The payment has checked the invoice and is a draft; then the cancellation runs, then it is booked."""

        def check(mode, _name, _who, invoice, cancel):
            submitted, go_on = threading.Event(), threading.Event()
            payment = self.session_4996(lambda _s: self.pay_4996(invoice, submitted, go_on), mode)
            cancellation = self.session_4996(lambda _s: cancel(), mode)
            payment.start()
            self.assertTrue(submitted.wait(WAIT), repr(payment.error))
            cancellation.start()
            cancellation.join(WAIT)
            cancelled_first = not cancellation.is_alive()
            go_on.set()
            for session in (cancellation, payment):
                session.join(WAIT * 2)
                self.assertFalse(session.is_alive())
            self.assertTrue(cancelled_first, "a payment that is still a draft must not hold up a cancellation")
            self.assertIsNone(cancellation.error)
            self.assertIsInstance(payment.error, NON_RESUMABLE_DB_ERRORS)
            self.assertFalse(self.assert_no_money_on_a_cancelled_invoice_4996(invoice))

        self.every_way_to_cancel_4996(check)

    def test_an_amount_allocated_later_on(self):
        """Payment Reconciliation adds the invoice to a payment that was booked before."""
        who = self._create_committed_member_4996()
        entry = self.pay_4996(self.invoices_4996(who)[0].name)
        cancelled = self.bill_4996(who).name
        self.cancel_by_hand_4996(who, cancelled)
        self._create_commit_4996()
        for name, refused in ((cancelled, True), (None, False)):
            with self.subTest(new_row=name):
                doc = frappe.get_doc("Payment Entry", entry)
                doc.load_doc_before_save()
                if name:
                    doc.append("references", {"reference_doctype": "Sales Invoice", "reference_name": name})
                else:  # stated shortcut: a payment on a cancelled invoice, from before, can still be repaired
                    frappe.db.set_value("Sales Invoice", doc.references[0].reference_name, "docstatus", 2)
                if refused:
                    with self.assertRaises(frappe.QueryDeadlockError):
                        doc.run_method("before_update_after_submit")
                else:
                    doc.run_method("before_update_after_submit")
                frappe.db.rollback()

    def test_a_payment_and_an_approval_at_once(self):
        for mode in self.modes_4996():
            for delay in (0, 0.05, 0.1, 0.2, 0.3, 0.45):
                with self.subTest(innodb_snapshot_isolation=mode, delay=delay):
                    who = self._create_committed_member_4996()
                    invoice = self.bill_4996(who).name
                    self._create_commit_4996()
                    start = threading.Barrier(2)

                    def approve(_session, who=who):
                        start.wait(WAIT)
                        self.approve_4996(who)

                    def pay(_session, invoice=invoice, delay=delay):
                        start.wait(WAIT)
                        threading.Event().wait(delay)
                        self.pay_4996(invoice)

                    sessions = [self.session_4996(approve, mode), self.session_4996(pay, mode)]
                    for session in sessions:
                        session.start()
                    for session in sessions:
                        session.join(WAIT * 2)
                        self.assertFalse(session.is_alive())
                        if session.error:
                            self.assertIsInstance(session.error, (frappe.ValidationError, *NON_RESUMABLE_DB_ERRORS))
                    self.assertFalse(all(session.error for session in sessions), "one of them must get through")
                    self.assert_no_money_on_a_cancelled_invoice_4996(invoice)

    def test_an_approval_that_waited_for_the_billing(self):
        for mode in self.modes_4996():
            with self.subTest(innodb_snapshot_isolation=mode):
                who = self._create_committed_member_4996()
                b = self.second_waits_for_first_4996(
                    lambda: self.bill_4996(who), lambda: self.approve_4996(who), mode
                )
                self.assertIsInstance(b.error, NON_RESUMABLE_DB_ERRORS)
                self.assertEqual(flt(self.last_invoice_4996(who).grand_total, 2), 100.00)
                self.assertNotEqual(frappe.db.get_value(REQUEST, who.request, "status"), "Approved")
                self.approve_4996(who)  # again, as the message asks
                self.assert_part_4996(who)

    def test_a_billing_that_waited_for_the_approval(self):
        for mode in self.modes_4996():
            with self.subTest(innodb_snapshot_isolation=mode):
                who = self._create_committed_member_4996()
                b = self.second_waits_for_first_4996(
                    lambda: self.approve_4996(who), lambda: self.bill_4996(who), mode
                )
                self.assertIsInstance(b.error, NON_RESUMABLE_DB_ERRORS)
                self.assertIsNone(self.last_invoice_4996(who))
                self.bill_4996(who)  # the next night
                self.assert_part_4996(who)

    def test_both_at_once(self):
        for mode in self.modes_4996():
            for number in range(3):
                with self.subTest(innodb_snapshot_isolation=mode, number=number):
                    who = self._create_committed_member_4996()
                    start = threading.Barrier(2)

                    def at_once(work, who=who):
                        def body(_session):
                            start.wait(WAIT)
                            work(who)

                        return self.session_4996(body, mode)

                    sessions = [at_once(self.approve_4996), at_once(self.bill_4996)]
                    for session in sessions:
                        session.start()
                    for session in sessions:
                        session.join(WAIT * 2)
                        self.assertFalse(session.is_alive())
                        if session.error:
                            self.assertIsInstance(session.error, NON_RESUMABLE_DB_ERRORS)
                    self.assertFalse(all(session.error for session in sessions), "one of them must get through")
                    invoice = self.last_invoice_4996(who)
                    if invoice and frappe.db.get_value(REQUEST, who.request, "status") == "Approved":
                        self.assert_part_4996(who)

    def test_the_daily_job_skips_a_member_who_is_busy_and_goes_on(self):
        busy, other = self._create_committed_member_4996(), self._create_committed_member_4996()
        approved, done = threading.Event(), threading.Event()

        def approve(_session):
            self.approve_4996(busy)
            approved.set()
            done.wait(4)  # longer than LOCK_WAIT below; not until the end: a neighbour's new invoice may wait

        def job(_session):
            assert approved.wait(WAIT)
            try:
                return BulkInvoiceGenerationService()._process_sequential(
                    [busy.schedule, other.schedule], add_days(today(), 60), False, BulkGenerationResult()
                )
            finally:
                done.set()

        a, b = self.session_4996(approve, None), self.session_4996(job, None)
        # Mock justified: only the waiting time is shorter
        with mock.patch.object(member_lock, "LOCK_WAIT", 1):
            a.start()
            b.start()
            b.join(WAIT * 2)
            a.join(WAIT * 2)
        self.assertIsNone(a.error, repr(a.error))
        self.assertIsNone(b.error, repr(b.error))
        self.assertEqual([row["schedule"] for row in b.result.invoices], [other.schedule], b.result.errors)
        self.assertEqual(len(b.result.errors), 1, b.result.errors)
        self.assertIn(busy.schedule, b.result.errors[0])
        self.assertIsNone(self.last_invoice_4996(busy))
        self.bill_4996(busy)
        self.assert_part_4996(busy)

    def test_an_invoice_that_somebody_is_paying_refuses_the_approval_at_once(self):
        """Holding the member, the approval may not wait: a payment locks the invoice first, then the member."""
        who = self._create_committed_member_4996()
        self.assert_refused_while_locked_4996(who, "Sales Invoice", self.bill_4996(who).name)

    def test_a_batch_that_is_being_saved_refuses_the_approval_at_once(self):
        """A batch locks itself first and then its invoices; waiting for it would be a deadlock."""
        who = self._create_committed_member_4996()
        invoice = self.bill_4996(who).name
        batch = frappe.generate_hash(length=10)
        # Probe shortcut: only the rows are looked at
        rows = (
            {"doctype": "Direct Debit Batch", "name": batch, "status": "Draft"},
            {
                "doctype": "Direct Debit Batch Invoice",
                "name": f"{batch}-1",
                "parent": batch,
                "parenttype": "Direct Debit Batch",
                "parentfield": "invoices",
                "invoice": invoice,
            },
        )
        for row in rows:
            frappe.get_doc(row).db_insert()
        self.assert_refused_while_locked_4996(who, "Direct Debit Batch", batch, approve_after=False)
        for row in rows:
            frappe.db.delete(row["doctype"], {"name": row["name"]})
        self._create_commit_4996()
        self.approve_4996(who)
        self.assert_part_4996(who)

    def assert_refused_while_locked_4996(self, who, doctype, name, approve_after=True):
        self._create_commit_4996()
        held, done = threading.Event(), threading.Event()

        def hold(_session):
            frappe.db.sql(f"SELECT name FROM `tab{doctype}` WHERE name = %s FOR UPDATE", name)
            held.set()
            assert done.wait(WAIT)

        holder = self.session_4996(hold, None)
        holder.start()
        try:
            self.assertTrue(held.wait(WAIT))
            with self.assertRaises(frappe.QueryTimeoutError):
                self.approve_4996(who)
        finally:
            done.set()
            holder.join(WAIT)
            frappe.db.rollback()
        if approve_after:
            self.approve_4996(who)
            self.assert_part_4996(who)
