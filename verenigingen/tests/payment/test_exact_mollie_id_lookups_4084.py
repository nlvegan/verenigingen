"""
#4084: Mollie payment-id "already booked?" lookups must match the id EXACTLY.

The id columns are ``utf8mb4_unicode_ci``, so ``'tr_x' = 'TR_X '`` is 1 in SQL: a Payment
Entry booked for ``tr_AbC`` was reported as the booking of ``TR_ABC`` and of ``tr_AbC ``
(and the reverse), so a payment could be skipped as "already processed" or handed another
payment's row. Every test here stores a REAL submitted Payment Entry under one id and asks
the real lookup about a variant that differs only in case or trailing space.

Probe shortcut, declared: none. Rows are inserted and submitted through the doctype.
The refund-handler test stubs only ``_create_refund_entry`` (the booking sink) to observe
whether the handler reached it.

Run:
    PYTHONPATH=<worktree> bench --site test_site_13 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_exact_mollie_id_lookups_4084
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    COMPANY,
    _RefundFixtureMixin,
)
from verenigingen.verenigingen_payments.mollie.services.handlers.refund_handler import RefundHandler
from verenigingen.verenigingen_payments.mollie.services.shared.payment_entry_factory import (
    PaymentEntryFactory,
)
from verenigingen.verenigingen_payments.mollie.services.unified_idempotency_manager import (
    PaymentIdempotencyCheckResult,
    UnifiedIdempotencyManager,
)
from verenigingen.verenigingen_payments.utils.exact_mollie_id_lookup import (
    find_by_exact_mollie_id,
    get_name_by_exact_mollie_id,
)


def _variants(stored_id):
    """Ids the SQL collation reads as equal to ``stored_id`` but that are different ids."""
    return [stored_id.swapcase(), stored_id + " ", stored_id.upper() + "  "]


class _ExactIdFixture(_RefundFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.clearing_account = self._ensure_clearing_account()
        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )
        donor = self._make_donor()
        self.customer = frappe.get_doc("Donor", donor).get_or_create_customer()
        if not frappe.db.exists("Mode of Payment", "Mollie Refund"):
            mop = frappe.new_doc("Mode of Payment")
            mop.mode_of_payment = "Mollie Refund"
            mop.insert(ignore_permissions=True)
        uid = frappe.generate_hash(length=8)
        # Mixed case on purpose: swapcase() must differ from the stored id.
        self.payment_id = f"tr_Ab{uid}Cd"
        self.refund_id = f"re_Ab{uid}Cd"

    def _book_pe(self, reference_no, payment_type):
        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = payment_type
        pe.posting_date = frappe.utils.today()
        pe.company = COMPANY
        pe.party_type = "Customer"
        pe.party = self.customer
        pe.paid_amount = 10.0
        pe.received_amount = 10.0
        pe.reference_no = reference_no
        pe.reference_date = frappe.utils.today()
        if payment_type == "Pay":
            pe.paid_from, pe.paid_to = self.clearing_account, self.receivable
            pe.mode_of_payment = "Mollie Refund"
        else:
            pe.paid_from, pe.paid_to = self.receivable, self.clearing_account
        pe.insert()
        pe.submit()
        self.track_test_record("Payment Entry", pe.name)
        return pe.name


class TestExactMollieIdHelper(_ExactIdFixture):
    def test_sql_collation_reads_the_variants_as_equal(self):
        """Premise: the plain SQL filter DOES match the variants, so the helper has work to do."""
        name = self._book_pe(self.payment_id, "Receive")
        for variant in _variants(self.payment_id):
            self.assertEqual(
                frappe.db.get_value("Payment Entry", {"reference_no": variant, "docstatus": 1}, "name"),
                name,
                f"premise: SQL equality should match {variant!r}",
            )

    def test_exact_id_matches_and_variants_do_not(self):
        name = self._book_pe(self.payment_id, "Receive")
        filters = {"docstatus": 1, "payment_type": "Receive"}
        self.assertEqual(
            get_name_by_exact_mollie_id("Payment Entry", "reference_no", self.payment_id, filters), name
        )
        for variant in _variants(self.payment_id):
            self.assertIsNone(
                get_name_by_exact_mollie_id("Payment Entry", "reference_no", variant, filters), repr(variant)
            )

    def test_exact_row_wins_when_a_variant_row_also_exists(self):
        """Control with a real competing row: the variant row is older, the exact row must still win."""
        variant_pe = self._book_pe(self.payment_id.swapcase(), "Receive")
        exact_pe = self._book_pe(self.payment_id, "Receive")
        row = find_by_exact_mollie_id(
            "Payment Entry", "reference_no", self.payment_id, {"docstatus": 1}, fields=["paid_amount"]
        )
        self.assertEqual(row.name, exact_pe)
        self.assertNotEqual(row.name, variant_pe)
        self.assertEqual(row.paid_amount, 10.0)

    def test_oldest_of_two_exact_rows_wins(self):
        """Ordering is pinned by `creation`, not by insertion order or name.

        The first-inserted row is given the LATER creation, so a newest-first (or
        name-ordered) helper returns it and this test reddens.
        """
        # Receive and Pay: the idempotency key is (reference_no, payment_type, party), so two
        # same-direction rows for one party would collide on its unique index.
        later = self._book_pe(self.payment_id, "Receive")
        earlier = self._book_pe(self.payment_id, "Pay")
        frappe.db.set_value(
            "Payment Entry", later, "creation", frappe.utils.add_days(frappe.utils.now_datetime(), 1),
            update_modified=False,
        )
        frappe.db.set_value(
            "Payment Entry", earlier, "creation", frappe.utils.add_days(frappe.utils.now_datetime(), -1),
            update_modified=False,
        )
        self.assertEqual(
            get_name_by_exact_mollie_id("Payment Entry", "reference_no", self.payment_id, {"docstatus": 1}),
            earlier,
        )

    def test_empty_id_matches_nothing(self):
        self._book_pe(self.payment_id, "Receive")
        self.assertIsNone(find_by_exact_mollie_id("Payment Entry", "reference_no", "", {"docstatus": 1}))
        self.assertIsNone(find_by_exact_mollie_id("Payment Entry", "reference_no", None, {"docstatus": 1}))


class TestIdempotencyManagerExactLookups(_ExactIdFixture):
    def setUp(self):
        super().setUp()
        self.mgr = UnifiedIdempotencyManager()

    def test_payment_entry_exists_is_exact(self):
        name = self._book_pe(self.payment_id, "Receive")
        self.assertEqual(self.mgr.payment_entry_exists(self.payment_id), name)  # control
        for variant in _variants(self.payment_id):
            self.assertIsNone(self.mgr.payment_entry_exists(variant), repr(variant))

    def test_payment_entry_exists_for_a_refund_key_is_exact(self):
        name = self._book_pe(self.refund_id, "Pay")
        self.assertEqual(self.mgr.payment_entry_exists(self.refund_id, "Pay"), name)  # control
        for variant in _variants(self.refund_id):
            self.assertIsNone(self.mgr.payment_entry_exists(variant, "Pay"), repr(variant))

    def test_check_refund_idempotency_is_exact(self):
        name = self._book_pe(self.refund_id, "Pay")
        self.assertEqual(self.mgr.check_refund_idempotency(self.refund_id), name)  # control
        for variant in _variants(self.refund_id):
            self.assertIsNone(self.mgr.check_refund_idempotency(variant), repr(variant))

    def test_payment_entry_state_is_exact(self):
        name = self._book_pe(self.payment_id, "Receive")
        result = PaymentIdempotencyCheckResult(self.payment_id)
        self.mgr._check_payment_entry_state(self.payment_id, result)
        self.assertEqual(result.payment_entry_name, name)  # control

        for variant in _variants(self.payment_id):
            other = PaymentIdempotencyCheckResult(variant)
            self.mgr._check_payment_entry_state(variant, other)
            self.assertFalse(other.payment_entry_exists, repr(variant))
            self.assertIsNone(other.payment_entry_name, repr(variant))


class TestPaymentEntryFactoryExactLookup(_ExactIdFixture):
    def test_payment_entry_exists_is_exact(self):
        self._book_pe(self.payment_id, "Receive")
        factory = PaymentEntryFactory()
        self.assertTrue(factory._payment_entry_exists(self.payment_id))  # control
        for variant in _variants(self.payment_id):
            self.assertFalse(factory._payment_entry_exists(variant), repr(variant))


class TestRefundHandlerExactLookup(_ExactIdFixture):
    def _process(self, refund_id):
        handler = RefundHandler(mollie_client=SimpleNamespace())
        refund = SimpleNamespace(id=refund_id, status="refunded")
        sink = "verenigingen.verenigingen_payments.mollie.services.handlers.refund_handler.RefundHandler._create_refund_entry"
        with patch(sink, return_value={"booked": refund_id}) as booked:
            result = handler._process_single_refund("tr_unrelated", refund)
        return result, booked

    def test_a_refund_id_variant_is_not_skipped_as_already_processed(self):
        self._book_pe(self.refund_id, "Pay")
        result, booked = self._process(self.refund_id)  # control: the exact id IS skipped
        self.assertIsNone(result)
        booked.assert_not_called()

        for variant in _variants(self.refund_id):
            result, booked = self._process(variant)
            self.assertEqual(result, {"booked": variant}, repr(variant))
            booked.assert_called_once()
