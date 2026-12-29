"""#5024: the repair of an invoice without ledger entries keeps the invoice, and with it the linked payment.

It used to cancel the invoice and make an amended one, which detached every payment. Now the missing ledger rows
are written for the invoice itself. The broken invoice comes from the real cause: an insert and submit (as the
app did before #5016) while the dues income account is disabled, so docstatus 1 is written and no ledger row is.
"""

from datetime import date
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate

from verenigingen.tests.payment.test_mollie_half_documents_5022 import (
    repair_invoices,
    set_account_disabled,
)
from verenigingen.verenigingen_payments.mollie.services import dues_payment_processor
from verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_creation_unit import (
    DuesCreationTestBase,
    _make_eur_invoice,
)
from verenigingen.verenigingen_payments.utils import payment_processing_recovery as recovery

AMOUNT = 22.5
PAID = 10.0
COVERAGE = (date(2025, 1, 1), date(2025, 12, 31))


class TestInvoiceRepairKeepsPayment5024(DuesCreationTestBase):
    def setUp(self):
        super().setUp()
        self.member = frappe.get_doc("Member", self._member_with_customer().name)
        self.receivable = frappe.db.get_value("Company", self.company, "default_receivable_account")

    # -- fixtures ------------------------------------------------------------------------------------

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
        self.assertEqual(len(doc.advances), 1, "fixture: no advance found")
        doc.advances[0].allocated_amount = PAID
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

    def test_an_advance_that_was_used_since_refuses_the_repair(self):
        payment = self._payment_entry()
        invoice = self._half_done_invoice(before_submit=self._add_advance, shown_open=AMOUNT - PAID)
        other = _make_eur_invoice(
            self.company,
            self.member.customer,
            self.income_account,
            AMOUNT,
            selling_price_list=self._ensure_selling_price_list("EUR"),
        )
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
        """Another repair wrote the rows after this one had looked: no second set, and none deleted."""
        invoice = self._booked_invoice()
        before = self._ledger(invoice)

        with self.assertRaisesRegex(frappe.ValidationError, "in the meantime"):
            recovery._write_missing_ledger_entries(invoice)

        self.assertEqual(self._ledger(invoice), before)
        self.assertEqual(self._claims(invoice), [AMOUNT])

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
        free = _make_eur_invoice(
            self.company,
            self.member.customer,
            self.income_account,
            0,
            selling_price_list=self._ensure_selling_price_list("EUR"),
        ).name
        broken = self._half_done_invoice()

        found = recovery.repair_invoices_missing_gl_entries(dry_run=True)
        named = repair_invoices(free)

        names = [row["invoice"] for row in found["results"]]
        self.assertIn(broken, names)
        self.assertNotIn(free, names)
        self.assertEqual((named["skipped"], named["repaired"]), (1, 0), named)
        self.assertEqual(self._state(free), (1, 0))
