"""
#4123: ``create_unified_payment_entry`` must not turn a 1213/1205 into "not booked" (None).

A lock error is not a business refusal. The outer ``except Exception`` logged it and returned
None, so a caller could not tell "the server threw the transaction away" from "a staff draft holds
the key". The creator now lets ``NON_RESUMABLE_DB_ERRORS`` escape.

Real writers and a real Payment Entry. The ONLY injected fault is at the submit seam on
``PaymentEntry`` (the same two seams as test_mollie_forward_pe_failed_submit):

* ``before_posting``: ``PaymentEntry.submit`` raises, so the row stays a draft;
* ``on_submit``: ``PaymentEntry.on_submit`` raises AFTER docstatus 1 was written, GL never posted.

A mock cannot make the server roll back, so a faked 1213/1205 leaves the row exactly where the
failure hit. What is asserted is therefore what the creator itself leaves behind: no submitted
Payment Entry and no LIVE GL Entry (is_cancelled=0) for the key afterwards. A cancelled
row's reversed GL pair is the discard's audit trail, not a posting.

Run:
    PYTHONPATH=<worktree> bench --site test_site_6 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_unified_pe_non_resumable_4123
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mollie_reversal_single_booking import (
    _ensure_mollie_named_bank_account,
)
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    COMPANY,
    _RefundFixtureMixin,
)
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_verenigingen_settings,
)
from verenigingen.utils.transaction_errors import rollback_to_savepoint
from verenigingen.verenigingen_payments.mollie.utils.unified_payment_entry_creator import (
    create_refund_payment_entry,
    create_unified_payment_entry,
)

SEAMS = ("before_posting", "on_submit")
LOCK_ERRORS = (
    ("1213", frappe.QueryDeadlockError, "Deadlock found when trying to get lock"),
    ("1205", frappe.QueryTimeoutError, "Lock wait timeout exceeded"),
)


class TestUnifiedPaymentEntryNonResumable(_RefundFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.ensure_mode_of_payment("Mollie Refund", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        _ensure_mollie_named_bank_account()
        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )
        pin_verenigingen_settings(self, company=COMPANY, donation_receivable_account=self.receivable)
        pin_mollie_clearing_account(self, self.clearing_account)
        self.donor = self._make_donor()
        self.customer = frappe.get_doc("Donor", self.donor).get_or_create_customer()
        self.payment_id = f"tr_np4123_{frappe.generate_hash(length=8)}"
        self.refund_id = f"re_np4123_{frappe.generate_hash(length=8)}"
        self.donation = self._make_donation(self.donor, 100.0)
        frappe.db.set_value("Donation", self.donation.name, "payment_id", self.payment_id)
        self.donation.payment_id = self.payment_id

    # -- helpers ---------------------------------------------------------------------------

    def _inject(self, seam, error_class, message):
        error = error_class(message)
        if seam == "before_posting":
            return patch.object(PaymentEntry, "submit", side_effect=error)
        return patch.object(PaymentEntry, "on_submit", side_effect=error)

    @contextmanager
    def _owner_rolls_back(self):
        """Model the transaction owner a propagated lock error reaches: it rolls the unit of work back.

        A faked 1213/1205 cannot make the server do that, and the Receive path deliberately does
        not roll back on one (insert_and_submit_atomically leaves it to the owner). Without this a
        subtest's leftover draft would be adopted by the next subtest as "already exists".
        """
        savepoint = f"np4123_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(savepoint)
        try:
            yield
        finally:
            rollback_to_savepoint(savepoint)

    def _book_receive(self):
        return create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )

    def _book_refund(self):
        return create_refund_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            refund_id=self.refund_id,
            refund_amount=100.0,
        )

    def _pe_rows_np4123(self, payment_type):
        return frappe.get_all(
            "Payment Entry",
            filters={"party": self.customer, "payment_type": payment_type},
            fields=["name", "docstatus", "reference_no"],
        )

    def _assert_nothing_posted(self, payment_type):
        self.assertEqual(
            [r for r in self._pe_rows_np4123(payment_type) if r.docstatus == 1],
            [],
            "a submitted Payment Entry survived the failed booking",
        )
        names = [r.name for r in self._pe_rows_np4123(payment_type)]
        self.assertEqual(
            frappe.db.count(
                "GL Entry",
                {"voucher_type": "Payment Entry", "voucher_no": ["in", names or [""]], "is_cancelled": 0},
            ),
            0,
            "the failed booking left live GL entries",
        )

    # -- the red: a lock error escapes, on both directions and both seams -------------------

    def test_receive_lock_error_propagates_and_posts_nothing(self):
        for label, error_class, message in LOCK_ERRORS:
            for seam in SEAMS:
                with self.subTest(error=label, seam=seam):
                    with self._owner_rolls_back():
                        with self._inject(seam, error_class, message), self.assertRaises(error_class):
                            self._book_receive()
                        if seam == "before_posting":
                            self._assert_nothing_posted("Receive")
                        else:
                            # insert_and_submit_atomically does not roll back on a lock error (a 1213
                            # already did it server-side; after a 1205 the transaction is live), so the
                            # docstatus-1 row exists until the OWNER rolls back. Pinned so nobody reads
                            # "propagates" as "cleaned up": the owner's rollback is what removes it.
                            rows = self._pe_rows_np4123("Receive")
                            self.assertEqual([r.docstatus for r in rows], [1])
                    self._assert_nothing_posted("Receive")

    def test_pay_lock_error_propagates_and_posts_nothing(self):
        for label, error_class, message in LOCK_ERRORS:
            for seam in SEAMS:
                with self.subTest(error=label, seam=seam), self._owner_rolls_back():
                    with self._inject(seam, error_class, message), self.assertRaises(error_class):
                        self._book_refund()
                    self._assert_nothing_posted("Pay")
                    # The Pay path's discard still frees the unique key: nothing live claims it.
                    self.assertEqual([r for r in self._pe_rows_np4123("Pay") if r.docstatus != 2], [])

    # -- controls: an ordinary failure is unchanged, and a clean booking works ---------------

    def test_ordinary_submit_error_still_returns_none_and_is_logged(self):
        for seam in SEAMS:
            for direction, book in (("Receive", self._book_receive), ("Pay", self._book_refund)):
                with self.subTest(seam=seam, direction=direction), self._owner_rolls_back():
                    self.expectErrorLog("Unified Payment Entry Creation")
                    before = frappe.db.count(
                        "Error Log", {"method": "Unified Payment Entry Creation", "error": ["like", "%period closed%"]}
                    )
                    with self._inject(seam, frappe.ValidationError, "period closed"):
                        self.assertIsNone(book())
                    after = frappe.db.count(
                        "Error Log", {"method": "Unified Payment Entry Creation", "error": ["like", "%period closed%"]}
                    )
                    self.assertEqual(after, before + 1, "the ordinary failure was not logged")
                    self._assert_nothing_posted(direction)

    def test_clean_booking_still_works_in_both_directions(self):
        receive = self._book_receive()
        self.assertIsNotNone(receive)
        self.assertEqual(frappe.db.get_value("Payment Entry", receive.name, "docstatus"), 1)
        self.assertGreater(
            frappe.db.count("GL Entry", {"voucher_type": "Payment Entry", "voucher_no": receive.name}), 0
        )
        refund = self._book_refund()
        self.assertIsNotNone(refund)
        self.assertEqual(frappe.db.get_value("Payment Entry", refund.name, "docstatus"), 1)

    def test_a_retry_after_a_lock_error_books_once(self):
        with self._owner_rolls_back():
            with self._inject("before_posting", frappe.QueryTimeoutError, "Lock wait timeout exceeded"):
                with self.assertRaises(frappe.QueryTimeoutError):
                    self._book_refund()
        refund = self._book_refund()
        self.assertIsNotNone(refund, "the retry after a lock error did not book")
        self.assertEqual([r.name for r in self._pe_rows_np4123("Pay") if r.docstatus == 1], [refund.name])
