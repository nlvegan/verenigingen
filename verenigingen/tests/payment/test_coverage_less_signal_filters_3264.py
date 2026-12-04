"""
The coverage-less invoice signal (#2543) names an invoice in a Comment on the Bank
Transaction only if it is a SUBMITTED, OPEN MEMBERSHIP invoice with no coverage dates and
the payment's amount. The positive case is covered in
test_provider_webhook_urls_guest_reachable; the three status/kind filters were not (#3264):
dropping any of them told staff to reconcile by hand against a settled, cancelled or
non-dues invoice, and every test stayed green.

Each case holds TWO coverage-less, same-amount invoices of the member: the fixture
invoice, put into the state the filter must exclude, and a second one that really is
open. The Comment must name the open one (positive control: the signal fires, so an
absent Comment is not just "nothing ran") and must not name the excluded one.

Real Guest dispatch, real documents; only Mollie's fetch is stubbed (as in the module the
fixtures come from). Probe shortcut: coverage dates and the ``is_membership_invoice``
flag are written with ``frappe.db.set_value``; the cancel and the payment are real.
"""

import frappe

from verenigingen.tests.payment import test_provider_webhook_urls_guest_reachable as dues_webhook


class TestCoverageLessSignalFilters(dues_webhook.TestSubscriptionWebhookBooksTheDuesPayment):
    """Inherits the dues fixture (member, invoice, Mollie settings, dispatch helpers).
    The inherited tests are blanked below: they belong to, and run in, their own module."""

    def _deliver_and_read_the_signal(self):
        payment_id = f"tr_{frappe.generate_hash(length=10)}"
        self._post_mollie_notification(self._paid_dues_payment(payment_id, float(self.invoice_total)))
        books = self._allocation_state(payment_id)
        self.assertEqual((len(books["bts"]), books["pes"]), (1, []), "fixture: a plain unallocated BT")
        return "\n".join(c.content for c in self._coverage_less_comments(payment_id))

    def _an_open_coverage_less_invoice(self):
        name, total = self._unpaid_dues_invoice(coverage=None)
        self.assertEqual(float(total), float(self.invoice_total), "fixture: same amount")
        return name

    def _assert_names_only_the_open_invoice(self, open_invoice):
        signal = self._deliver_and_read_the_signal()
        self.assertIn(open_invoice, signal, "the open coverage-less invoice must be named")
        self.assertNotIn(self.invoice_name, signal)

    def test_a_paid_coverage_less_invoice_is_not_named(self):
        from decimal import Decimal

        from frappe.utils import getdate

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        self._strip_coverage()
        self.ensure_mode_of_payment("Mollie", "Bank")
        pe = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=self.invoice_name,
            amount=Decimal(str(self.invoice_total)),
            posting_date=getdate(),
            reference_no=f"manual_{frappe.generate_hash(length=8)}",
            reference_date=getdate(),
            mode_of_payment="Mollie",
            bank_account=self.clearing_account,
        )
        self.track_test_record("Payment Entry", pe.name)
        self.assertEqual(self._invoice_outstanding(), 0.0, "fixture: the invoice must be settled")
        open_invoice = self._an_open_coverage_less_invoice()

        self._assert_names_only_the_open_invoice(open_invoice)

    def test_a_cancelled_coverage_less_invoice_is_not_named(self):
        self._strip_coverage()
        frappe.get_doc("Sales Invoice", self.invoice_name).cancel()
        self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice_name, "docstatus"), 2)
        open_invoice = self._an_open_coverage_less_invoice()

        self._assert_names_only_the_open_invoice(open_invoice)

    def test_a_non_membership_coverage_less_invoice_is_not_named(self):
        self._strip_coverage(
            custom_coverage_start_date=None, custom_coverage_end_date=None, is_membership_invoice=0
        )
        self.assertEqual(self._invoice_outstanding(), float(self.invoice_total), "fixture: still open")
        open_invoice = self._an_open_coverage_less_invoice()

        self._assert_names_only_the_open_invoice(open_invoice)


# unittest skips non-callable attributes, so the base class's tests do not re-run here.
for _name in dir(dues_webhook.TestSubscriptionWebhookBooksTheDuesPayment):
    if _name.startswith("test_") and _name not in TestCoverageLessSignalFilters.__dict__:
        setattr(TestCoverageLessSignalFilters, _name, None)
