# Copyright (c) 2026, Verenigingen
# License: MIT

"""
What Mollie charges for a Sales Invoice (#2225), and who may reach that (#2244).

#2225 taught ``MollieGateway`` to charge a Sales Invoice's ``outstanding_amount`` (maintainer
ruling 2026-11-07). It was gated off until #2244 gave a payment a link back to its invoice
(``Sales Invoice.payment_id``, an idempotent checkout, a webhook that books it); that fix lifted
the gate (ruling 2026-11-20). The end-to-end behaviour is tested in
``test_mollie_sales_invoice_payment_2244``; this module keeps the amount logic. (Its
checkout-driven tests went with the guest ``mollie_checkout`` page in #2237.)

* ``_amount_to_charge`` is exercised directly (partly paid -> outstanding, never grand_total;
  settled/over-credited/draft -> refuse). It takes only the document, so a client-sent amount
  cannot reach it.

Amount tests run no gateway at all.

Probe shortcut (stated): ``contact_email`` and ``outstanding_amount`` are set with ``db_set``
after submit (the factory does the latter), so the amount tests prove the logic's reading of the
field, not that a Payment Entry produces it. ``currency`` is pinned to EUR the same way (see
``_mollie_invoice``). An EUR company fixture was not used: building one is a shared-fixture
build the harness guards against.
"""

from types import SimpleNamespace

import frappe
from frappe.utils import flt

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestMollieGatewaySalesInvoiceGate(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._original_user = frappe.session.user

    def tearDown(self):
        frappe.set_user(self._original_user)
        super().tearDown()

    def _mollie_invoice(self, *, grand_total=100.0, outstanding_amount=None, draft=False):
        member = self.create_test_member(first_name="Mollie", last_name=f"Inv{frappe.generate_hash()[:6]}")
        kwargs = {"grand_total": grand_total}
        if outstanding_amount is not None:
            kwargs["outstanding_amount"] = outstanding_amount
        if draft:
            kwargs["status"] = "Draft"
        invoice = self.create_test_sales_invoice(customer=member.name, **kwargs)
        email = f"inv-owner-{frappe.generate_hash()[:8]}@example.com"
        invoice.db_set("contact_email", email)
        # The harness company's currency is site-dependent (INR on some test sites) and Mollie
        # refuses INR. Pinned to EUR so that WITHOUT the gate this invoice WOULD reach
        # payments.create; with INR a missing gate would be hidden by the currency refusal.
        invoice.db_set("currency", "EUR")
        invoice.reload()
        return invoice, email

    def _mollie_error_logs(self):
        return frappe.db.count("Error Log", {"method": ["like", "Mollie Payment%"]})

    # --- _amount_to_charge: the logic kept for when #2244 lifts the gate ---------------------

    def test_amount_to_charge_partly_paid_is_outstanding_not_grand_total(self):
        from verenigingen.verenigingen_payments.utils.payment_gateways import MollieGateway

        invoice, _email = self._mollie_invoice(grand_total=100.0, outstanding_amount=40.0)
        self.assertNotEqual(flt(invoice.outstanding_amount), flt(invoice.grand_total))
        self.assertEqual(MollieGateway._amount_to_charge(invoice), flt(invoice.outstanding_amount))

    def test_amount_to_charge_refuses_settled_overcredited_and_draft(self):
        from verenigingen.verenigingen_payments.utils.payment_gateways import MollieGateway

        settled, _e = self._mollie_invoice(grand_total=100.0, outstanding_amount=0.0)
        over, _e = self._mollie_invoice(grand_total=100.0, outstanding_amount=-20.0)
        draft, _e = self._mollie_invoice(grand_total=100.0, draft=True)
        self.assertEqual(settled.docstatus, 1)
        self.assertEqual(draft.docstatus, 0)
        self.assertGreater(flt(draft.outstanding_amount), 0, "a draft's outstanding mirrors grand_total")
        for invoice in (settled, over, draft):
            self.assertIsNone(MollieGateway._amount_to_charge(invoice), invoice.name)

    def test_amount_to_charge_leaves_a_donation_amount_alone(self):
        from verenigingen.verenigingen_payments.utils.payment_gateways import MollieGateway

        self.assertEqual(MollieGateway._amount_to_charge(SimpleNamespace(doctype="Donation", amount=20.0)), 20.0)
