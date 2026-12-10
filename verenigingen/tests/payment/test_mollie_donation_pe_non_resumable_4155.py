"""
#4155 (slice: create_payment_entry_for_donation): a 1213/1205 must not read as "not booked" (None).

``payment_webhook.create_payment_entry_for_donation`` ended in ``except Exception`` -> log -> None,
so a deadlock or lock wait timeout from the submit looked the same as a refusal. It now lets
``NON_RESUMABLE_DB_ERRORS`` escape (same shape as #4123).

Real writers and a real Payment Entry. The ONLY injected fault is at the submit seam on
``PaymentEntry``: ``submit`` raises (row stays a draft) or ``on_submit`` raises AFTER docstatus 1
was written and before the GL post. A mock cannot make the server roll back, so the transaction
owner is modelled by a savepoint rollback (``_owner_rolls_back``); after it, no submitted Payment
Entry and no live GL Entry may remain for the payment.

Run:
    PYTHONPATH=<worktree> bench --site test_site_6 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_donation_pe_non_resumable_4155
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
from verenigingen.verenigingen_payments.mollie.api.payment_webhook import create_payment_entry_for_donation

SEAMS = ("before_posting", "on_submit")
LOCK_ERRORS = (
    ("1213", frappe.QueryDeadlockError, "Deadlock found when trying to get lock"),
    ("1205", frappe.QueryTimeoutError, "Lock wait timeout exceeded"),
)


class TestDonationPaymentEntryNonResumable(_RefundFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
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
        self.payment_id = f"tr_np4155_{frappe.generate_hash(length=8)}"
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

        A faked 1213/1205 cannot make the server do that, and insert_and_submit_atomically
        deliberately does not roll back on one. Without this a subtest's leftover row would be
        adopted by the next subtest as "already exists".
        """
        savepoint = f"np4155_{frappe.generate_hash(length=8)}"
        frappe.db.savepoint(savepoint)
        try:
            yield
        finally:
            rollback_to_savepoint(savepoint)

    def _book(self):
        return create_payment_entry_for_donation(
            self.donation, {"payment_id": self.payment_id, "method": "ideal"}
        )

    def _rows(self):
        return frappe.get_all(
            "Payment Entry",
            filters={"reference_no": self.payment_id, "payment_type": "Receive"},
            fields=["name", "docstatus"],
        )

    def _assert_nothing_posted(self):
        self.assertEqual(
            [r for r in self._rows() if r.docstatus == 1],
            [],
            "a submitted Payment Entry survived the failed booking",
        )
        names = [r.name for r in self._rows()]
        self.assertEqual(
            frappe.db.count(
                "GL Entry",
                {"voucher_type": "Payment Entry", "voucher_no": ["in", names or [""]], "is_cancelled": 0},
            ),
            0,
            "the failed booking left live GL entries",
        )

    # -- the red: a lock error escapes, on both seams ---------------------------------------

    def test_lock_error_propagates_and_owner_rollback_leaves_nothing_posted(self):
        for label, error_class, message in LOCK_ERRORS:
            for seam in SEAMS:
                with self.subTest(error=label, seam=seam):
                    with self._owner_rolls_back():
                        with self._inject(seam, error_class, message), self.assertRaises(error_class):
                            self._book()
                        if seam == "on_submit":
                            # insert_and_submit_atomically does not roll back on a lock error (a 1213
                            # already did it server-side; after a 1205 the transaction is live), so
                            # the docstatus-1 row with no GL exists until the OWNER rolls back.
                            # Pinned so "propagates" is not read as "cleaned up".
                            self.assertEqual([r.docstatus for r in self._rows()], [1])
                    self._assert_nothing_posted()
                    self.assertEqual(self._rows(), [], "the owner's rollback left a row claiming the key")

    def test_a_retry_after_a_lock_error_books_once(self):
        with self._owner_rolls_back():
            with self._inject("on_submit", frappe.QueryTimeoutError, "Lock wait timeout exceeded"):
                with self.assertRaises(frappe.QueryTimeoutError):
                    self._book()
        pe = self._book()
        self.assertIsNotNone(pe, "the retry after a lock error did not book")
        self.assertEqual([r.name for r in self._rows() if r.docstatus == 1], [pe.name])

    # -- controls: an ordinary failure is unchanged, and a clean booking works ---------------

    def test_ordinary_submit_error_still_returns_none_and_is_logged(self):
        for seam in SEAMS:
            with self.subTest(seam=seam), self._owner_rolls_back():
                self.expectErrorLog("Payment Entry Creation")
                log_filters = {"method": ["like", f"%{self.donation.name}%period closed%"]}
                before = frappe.db.count("Error Log", log_filters)
                with self._inject(seam, frappe.ValidationError, "period closed"):
                    self.assertIsNone(self._book())
                self.assertEqual(
                    frappe.db.count("Error Log", log_filters), before + 1, "the ordinary failure was not logged"
                )
                self._assert_nothing_posted()

    def test_clean_booking_still_works(self):
        pe = self._book()
        self.assertIsNotNone(pe)
        self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)
        self.assertGreater(
            frappe.db.count(
                "GL Entry", {"voucher_type": "Payment Entry", "voucher_no": pe.name, "is_cancelled": 0}
            ),
            0,
        )
