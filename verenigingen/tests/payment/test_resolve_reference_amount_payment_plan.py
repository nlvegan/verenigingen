"""The server-side amount for a Payment Plan Payment (``hooks.api._resolve_reference_amount``).

It is live: ING Checkout's ``_ing_amount_to_charge`` charges a Payment Plan Payment through it,
and the paid webhook books that row amount. Its only test used to be the guest
``initiate_payment`` suite, deleted in #2237. Real rows; the only stand-in is that the rows are
inserted with ``ignore_mandatory``/``ignore_links`` (no Payment Plan or Member is needed to read
the amount).
"""

import frappe
from frappe.utils import flt

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.hooks.api import _resolve_reference_amount
from verenigingen.verenigingen_payments.ing_checkout.api.payment import _ing_amount_to_charge

CALLER_AMOUNT = 999999.0


class TestResolveReferenceAmountPaymentPlan(EnhancedTestCase):
    def _row(self, amount):
        row = frappe.get_doc(
            {
                "doctype": "Payment Plan Payment",
                "installment_number": 1,
                "amount": amount,
                "currency": "EUR",
                "status": "Pending",
            }
        )
        row.insert(ignore_mandatory=True, ignore_links=True)
        self.track_doc("Payment Plan Payment", row.name)
        return row

    def test_the_resolved_amount_is_the_rows_own_amount(self):
        row = self._row(7.5)
        self.assertEqual(_resolve_reference_amount("Payment Plan Payment", row), flt(row.amount))
        self.assertNotEqual(flt(row.amount), CALLER_AMOUNT)  # control: the two figures differ

    def test_a_caller_supplied_amount_is_ignored_by_the_ing_charge(self):
        row = self._row(7.5)
        self.assertEqual(_ing_amount_to_charge(row, CALLER_AMOUNT), flt(row.amount))
        self.assertEqual(_ing_amount_to_charge(row, 0.01), flt(row.amount))

    def test_a_row_without_a_positive_amount_resolves_to_zero_and_is_refused(self):
        for amount in (0, -5):
            row = self._row(amount)
            with self.subTest(amount=amount):
                self.assertEqual(_resolve_reference_amount("Payment Plan Payment", row), 0.0 if amount == 0 else -5.0)
                self.assertIsNone(_ing_amount_to_charge(row, CALLER_AMOUNT))

    def test_a_doctype_with_no_amount_source_resolves_to_zero(self):
        row = self._row(7.5)  # control: the same document is positive under its own doctype
        self.assertGreater(_resolve_reference_amount("Payment Plan Payment", row), 0)
        self.assertEqual(_resolve_reference_amount("Member", row), 0.0)
