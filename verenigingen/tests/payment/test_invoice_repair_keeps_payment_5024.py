"""#5024: the repair of an invoice without ledger entries keeps the invoice, and with it the linked payment.

It used to cancel the invoice and make an amended one, which detached every payment. Now the missing ledger rows
are written for the invoice itself. The broken invoice comes from the real cause: an insert and submit (as the
app did before #5016) while the dues income account is disabled, so docstatus 1 is written and no ledger row is.
"""

from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

import frappe
import frappe.database
from erpnext.accounts.utils import FiscalYearError, get_fiscal_year
from frappe.utils import add_days, getdate

from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.payment.test_mollie_half_documents_5022 import (
    repair_invoices,
    set_account_disabled,
    use_own_income_account,
)
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.verenigingen_payments.mollie.services import dues_payment_processor
from verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_creation_unit import (
    DuesCreationTestBase,
    _make_eur_invoice,
)
from verenigingen.verenigingen_payments.utils import payment_processing_recovery as recovery

AMOUNT = 22.5
PAID = 10.0
COVERAGE = (date(2025, 1, 1), date(2025, 12, 31))


class TestInvoiceRepairKeepsPayment5024(NoWorkerDispatch, DuesCreationTestBase):
    def setUp(self):
        super().setUp()
        self.member = frappe.get_doc("Member", self._member_with_customer().name)
        self.receivable = frappe.db.get_value("Company", self.company, "default_receivable_account")
        self.income_account = use_own_income_account(self)

    # -- fixtures ------------------------------------------------------------------------------------

    def _repair_while_another_session(self, action, *invoices):
        """Repair ``invoices``; during the repair of the first, another session runs ``action`` and commits."""
        write = recovery._write_missing_ledger_entries
        done = []

        def act_once_and_write(doc):
            if not done:
                done.append(True)
                with self._another_session():
                    action()
            return write(doc)

        with patch.object(recovery, "_write_missing_ledger_entries", act_once_and_write):
            outcome = repair_invoices(*invoices)
        self.assertTrue(done, "the other session never ran")
        return outcome

    def _other_invoice(self):
        """A second invoice of the same customer that lost its ledger rows."""
        name = self._unpaid_invoice(AMOUNT).name
        frappe.db.delete("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": name})
        return name

    def _unpaid_invoice(self, amount, submit=True):
        return _make_eur_invoice(
            self.company,
            self.member.customer,
            self.income_account,
            amount,
            submit=submit,
            selling_price_list=self._ensure_selling_price_list("EUR"),
        )

    @contextmanager
    def _another_session(self):
        mine = frappe.local.db
        other = frappe.database.get_db(
            socket=mine.socket,
            host=mine.host,
            user=mine.user,
            password=mine.password,
            port=mine.port,
            cur_db_name=mine.cur_db_name,
        )
        other.connect()
        frappe.local.db = other
        try:
            yield
            other.commit()
        finally:
            frappe.local.db = mine
            other.close()

    def _booked_invoice(self):
        name = self.processor._create_simple_invoice(
            self.member, "Probe Type", *COVERAGE, AMOUNT, date(2025, 1, 5)
        )
        self.assertTrue(name)
        return name

    def _half_done_invoice(self, before_submit=None, shown_open=AMOUNT):
        """The real fault: submitted while the income account is disabled, without a savepoint."""
        self.expectErrorLog("Sales Invoice Creation Error")
        made = []

        def insert_and_submit(doc):
            doc.insert()
            made.append(doc.name)
            if before_submit:
                before_submit(doc)
            doc.submit()

        set_account_disabled(self.income_account, True)
        with patch.object(dues_payment_processor, "insert_and_submit_atomically", insert_and_submit):
            self.assertIsNone(
                self.processor._create_simple_invoice(
                    self.member, "Probe Type", *COVERAGE, AMOUNT, date(2025, 1, 5)
                )
            )
        set_account_disabled(self.income_account, False)
        self.assertEqual(self._state(made[0]), (1, shown_open))
        self.assertEqual(self._ledger(made[0]), [], "fixture: the invoice must have no ledger rows")
        return made[0]

    def _add_advance(self, doc):
        doc.set_advances()
        self.assertTrue(doc.advances, "fixture: no advance found")
        for advance in doc.advances:
            advance.allocated_amount = PAID
        doc.save()

    def _payment_entry(self, invoice=None):
        payment = frappe.new_doc("Payment Entry")
        payment.update(
            {
                "payment_type": "Receive",
                "company": self.company,
                "posting_date": date(2025, 1, 6),
                "party_type": "Customer",
                "party": self.member.customer,
                "paid_from": self.receivable,
                "paid_to": self.clearing_account,
                "paid_amount": PAID,
                "received_amount": PAID,
                "reference_no": f"tr_{frappe.generate_hash(length=10)}",
                "reference_date": date(2025, 1, 6),
            }
        )
        if invoice:
            payment.append(
                "references",
                {"reference_doctype": "Sales Invoice", "reference_name": invoice, "allocated_amount": PAID},
            )
        payment.insert()
        payment.submit()
        return payment.name

    def _state(self, invoice):
        return frappe.db.get_value("Sales Invoice", invoice, ["docstatus", "outstanding_amount"])

    def _ledger(self, invoice):
        return frappe.get_all(
            "GL Entry",
            {"voucher_type": "Sales Invoice", "voucher_no": invoice},
            ["account", "debit", "credit"],
            order_by="debit desc",
        )

    def _claims(self, invoice):
        """The invoice's own rows in the Payment Ledger."""
        return frappe.get_all(
            "Payment Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice}, pluck="amount"
        )

    def _linked(self, payment):
        return frappe.get_all(
            "Payment Entry Reference", {"parent": payment}, ["reference_name", "allocated_amount"]
        )

    # -- the payment stays linked --------------------------------------------------------------------

    def test_a_linked_payment_stays_linked_and_counts(self):
        """The rows are deleted here: ERPNext refuses to link a payment to an invoice that never had them."""
        invoice = self._booked_invoice()
        payment = self._payment_entry(invoice)
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(ledger, {"voucher_type": "Sales Invoice", "voucher_no": invoice})

        outcome = repair_invoices(invoice)

        self.assertEqual(outcome["repaired"], 1, outcome)
        self.assertEqual(self._state(invoice), (1, AMOUNT - PAID))
        self.assertEqual(self._linked(payment), [{"reference_name": invoice, "allocated_amount": PAID}])
        self.assertEqual(frappe.db.get_value("Payment Entry", payment, "unallocated_amount"), 0)

    def test_an_advance_that_the_failed_submit_did_not_link_is_linked(self):
        payment = self._payment_entry()
        invoice = self._half_done_invoice(before_submit=self._add_advance, shown_open=AMOUNT - PAID)

        outcome = repair_invoices(invoice)

        self.assertEqual(outcome["repaired"], 1, outcome)
        self.assertEqual(self._state(invoice), (1, AMOUNT - PAID))
        self.assertEqual(self._linked(payment), [{"reference_name": invoice, "allocated_amount": PAID}])

    def test_an_advance_that_is_linked_already_is_not_linked_again(self):
        payment = self._payment_entry()

        def insert_and_submit(doc):
            doc.insert()
            self._add_advance(doc)
            doc.submit()

        with patch.object(dues_payment_processor, "insert_and_submit_atomically", insert_and_submit):
            invoice = self._booked_invoice()
        linked = [{"reference_name": invoice, "allocated_amount": PAID}]
        self.assertEqual(self._linked(payment), linked, "fixture: the submit must have linked the advance")
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(ledger, {"voucher_type": "Sales Invoice", "voucher_no": invoice})

        outcome = repair_invoices(invoice)

        self.assertEqual(outcome["repaired"], 1, outcome)
        self.assertEqual(self._linked(payment), linked)
        self.assertEqual(self._state(invoice), (1, AMOUNT - PAID))

    def test_a_payment_committed_after_the_first_read_counts(self):
        """Only the GL Entry is missing: with its Payment Ledger row an invoice still accepts payments."""
        invoice = self._booked_invoice()
        frappe.db.delete("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice})
        payments = []

        outcome = self._repair_while_another_session(
            lambda: payments.append(self._payment_entry(invoice)), self._other_invoice(), invoice
        )

        self.assertEqual(outcome["repaired"], 2, outcome)
        self.assertEqual(self._state(invoice), (1, AMOUNT - PAID))
        self.assertEqual(self._linked(payments[0]), [{"reference_name": invoice, "allocated_amount": PAID}])

    def _with_one_of_two_advances_linked(self, linked_amount):
        payments = [self._payment_entry(), self._payment_entry()]
        invoice = self._half_done_invoice(before_submit=self._add_advance, shown_open=AMOUNT - 2 * PAID)
        doc = frappe.get_doc("Sales Invoice", invoice)
        self.assertEqual({a.reference_name for a in doc.advances}, set(payments), "fixture")
        doc.make_gl_entries()
        doc.reload()
        doc.advances = doc.advances[:1]
        doc.advances[0].allocated_amount = linked_amount
        first = doc.advances[0].reference_name
        doc.update_against_document_in_jv()
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(ledger, {"voucher_type": "Sales Invoice", "voucher_no": invoice})
        second = next(p for p in payments if p != first)
        self.assertEqual(self._linked(first), [{"reference_name": invoice, "allocated_amount": linked_amount}])
        self.assertEqual(self._linked(second), [], "fixture")
        return invoice, first, second

    def test_the_advance_that_is_missing_is_linked_next_to_one_that_is_there(self):
        invoice, first, second = self._with_one_of_two_advances_linked(PAID)

        outcome = repair_invoices(invoice)

        self.assertEqual(outcome["repaired"], 1, outcome)
        for payment in (first, second):
            self.assertEqual(self._linked(payment), [{"reference_name": invoice, "allocated_amount": PAID}])
        self.assertEqual(self._state(invoice), (1, AMOUNT - 2 * PAID))

    def test_an_advance_linked_for_another_amount_refuses_the_repair_and_is_named(self):
        invoice, first, second = self._with_one_of_two_advances_linked(4.0)
        self.expectErrorLog("Invoice Repair Error")

        outcome = repair_invoices(invoice)

        self.assertEqual((outcome["repaired"], outcome["errors"]), (0, 1), outcome)
        self.assertIn(first, outcome["results"][0]["error"])
        self.assertEqual((self._ledger(invoice), self._linked(second)), ([], []))

    def test_an_advance_that_was_used_since_refuses_the_repair(self):
        payment = self._payment_entry()
        invoice = self._half_done_invoice(before_submit=self._add_advance, shown_open=AMOUNT - PAID)
        other = self._unpaid_invoice(AMOUNT)
        other.set_advances()
        other.advances[0].allocated_amount = PAID
        other.update_against_document_in_jv()
        used = [{"reference_name": other.name, "allocated_amount": PAID}]
        self.assertEqual(self._linked(payment), used, "fixture: the other invoice must use the payment")
        self.expectErrorLog("Invoice Repair Error")

        outcome = repair_invoices(invoice)

        self.assertEqual((outcome["repaired"], outcome["errors"]), (0, 1), outcome)
        self.assertIn("Payment Entry has been modified", outcome["results"][0]["error"])
        self.assertEqual(self._linked(payment), used)
        self.assertEqual(self._ledger(invoice), [])

    # -- the invoice itself --------------------------------------------------------------------------

    def test_the_same_invoice_gets_its_ledger_rows_once(self):
        invoice = self._half_done_invoice()

        first = repair_invoices(invoice)
        second = repair_invoices(invoice)

        self.assertEqual((first["repaired"], second["repaired"], second["skipped"]), (1, 0, 1))
        self.assertEqual(self._state(invoice), (1, AMOUNT))
        self.assertEqual(
            [(r.account, r.debit, r.credit) for r in self._ledger(invoice)],
            [(self.receivable, AMOUNT, 0), (self.income_account, 0, AMOUNT)],
        )
        self.assertEqual(self._claims(invoice), [AMOUNT])
        self.assertFalse(frappe.db.exists("Sales Invoice", {"amended_from": invoice}))

    def test_a_claim_left_by_the_failed_submit_is_not_counted_twice(self):
        """ERPNext writes the Payment Ledger row before the first GL Entry, so it can be there alone."""
        invoice = self._booked_invoice()
        frappe.db.delete("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice})
        self.assertEqual(self._claims(invoice), [AMOUNT])

        repair_invoices(invoice)

        self.assertEqual(self._claims(invoice), [AMOUNT])
        self.assertEqual(self._state(invoice), (1, AMOUNT))

    def test_a_refused_repair_leaves_the_claim_as_it_was(self):
        invoice = self._booked_invoice()
        frappe.db.delete("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice})
        self.expectErrorLog("Invoice Repair Error")
        set_account_disabled(self.income_account, True)

        outcome = repair_invoices(invoice)

        self.assertEqual((outcome["repaired"], outcome["errors"]), (0, 1), outcome)
        self.assertEqual(self._claims(invoice), [AMOUNT])
        self.assertEqual(self._ledger(invoice), [])

    def test_a_repair_that_was_overtaken_changes_nothing(self):
        """Another session repaired the invoice while this one was busy with the invoice before it."""
        invoice = self._half_done_invoice()
        theirs = []

        ours = self._repair_while_another_session(
            lambda: theirs.append(repair_invoices(invoice)), self._other_invoice(), invoice
        )

        self.assertEqual(theirs[0]["repaired"], 1, theirs)
        self.assertEqual((ours["repaired"], ours["skipped"]), (1, 1), ours)
        self.assertEqual(len(self._ledger(invoice)), 2)
        self.assertEqual(self._claims(invoice), [AMOUNT])

    def test_the_invoice_is_locked_before_anything_is_written(self):
        invoice = self._half_done_invoice()
        seen = []

        def try_to_lock():
            try:
                frappe.db.sql("SELECT name FROM `tabSales Invoice` WHERE name = %s FOR UPDATE NOWAIT", invoice)
                seen.append("free")
            except frappe.QueryTimeoutError:
                seen.append("locked")

        outcome = self._repair_while_another_session(try_to_lock, invoice)

        self.assertEqual((seen, outcome["repaired"]), (["locked"], 1), outcome)

    def test_a_refused_repair_leaves_no_new_fiscal_year(self):
        invoice = self._half_done_invoice()
        long_ago = date(1996, 5, 5)
        frappe.db.set_value("Sales Invoice", invoice, "posting_date", long_ago)
        years = {"year_start_date": ["<=", long_ago], "year_end_date": [">=", long_ago]}
        self.assertFalse(frappe.db.exists("Fiscal Year", years), "fixture")
        self.expectErrorLog("Invoice Repair Error")
        set_account_disabled(self.income_account, True)

        outcome = repair_invoices(invoice)

        self.assertEqual(outcome["errors"], 1, outcome)
        self.assertIn(self.income_account, outcome["results"][0]["error"])
        self.assertFalse(frappe.db.exists("Fiscal Year", years))
        with self.assertRaises(FiscalYearError, msg="the cache must not keep the undone year"):
            get_fiscal_year(long_ago, company=self.company)

    def test_what_the_failed_submit_skipped_is_done(self):
        """The submit hooks run after the ledger: the renewal date and the member's payment history."""
        membership = self.create_test_membership(member_name=self.member.name)
        frappe.db.set_value("Membership", membership.name, "renewal_date", date(2025, 6, 1))
        invoice = self._half_done_invoice()
        renewal = lambda: getdate(frappe.db.get_value("Membership", membership.name, "renewal_date"))
        self.assertEqual(renewal(), date(2025, 6, 1), "fixture: the failed submit moved the date")

        with patch("verenigingen.events.invoice_events._emit_invoice_event") as emitted:
            repair_invoices(invoice)

        self.assertEqual(renewal(), getdate(add_days(COVERAGE[1], 1)))
        events = [c.args for c in emitted.call_args_list if c.args[0] == "invoice_submitted"]
        self.assertEqual([event["invoice"] for _name, event in events], [invoice])

    # -- invoices without an amount ------------------------------------------------------------------

    def test_an_invoice_without_an_amount_is_left_out(self):
        free = self._unpaid_invoice(0).name
        broken = self._half_done_invoice()

        found = recovery.repair_invoices_missing_gl_entries(dry_run=True)
        named = repair_invoices(free)

        names = [row["invoice"] for row in found["results"]]
        self.assertIn(broken, names)
        self.assertNotIn(free, names)
        self.assertEqual((named["skipped"], named["repaired"]), (1, 0), named)
        self.assertEqual(self._state(free), (1, 0))

    def _fully_discounted_invoice(self, accounting):
        """Total 0. With discount accounting on, ERPNext books the discount against the income."""
        backup = CommittingSingletonBackup("Selling Settings")
        backup.backup()
        self.addCleanup(backup.restore)
        frappe.db.set_single_value("Selling Settings", "enable_discount_accounting", accounting)
        invoice = self._unpaid_invoice(AMOUNT, submit=False)
        invoice.apply_discount_on = "Grand Total"
        invoice.additional_discount_percentage = 100
        invoice.additional_discount_account = frappe.db.get_value(
            "Account", {"company": self.company, "root_type": "Expense", "is_group": 0, "disabled": 0}
        )
        invoice.save()
        invoice.submit()
        self.assertEqual(invoice.grand_total, 0, "fixture")
        return invoice.name

    def test_a_fully_discounted_invoice_gets_the_rows_of_the_discount_back(self):
        invoice = self._fully_discounted_invoice(accounting=1)
        booked = self._ledger(invoice)
        self.assertEqual(len(booked), 2, "fixture: ERPNext must have booked the discount")
        frappe.db.delete("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice})

        found = recovery.repair_invoices_missing_gl_entries(dry_run=True)
        self.assertIn((invoice, "dry_run"), [(row["invoice"], row["status"]) for row in found["results"]])
        outcome = repair_invoices(invoice)

        self.assertEqual(outcome["repaired"], 1, outcome)
        self.assertEqual(self._ledger(invoice), booked)

    def test_a_fully_discounted_invoice_without_discount_accounting_is_skipped(self):
        invoice = self._fully_discounted_invoice(accounting=0)
        self.assertEqual(self._ledger(invoice), [], "fixture")

        outcome = repair_invoices(invoice)

        self.assertEqual((outcome["skipped"], outcome["repaired"]), (1, 0), outcome)
