"""
#3741: ``reconcile_bank_transaction_with_journal_entry`` swallowed a deadlock (1213) / lock timeout (1205).

The helper's broad ``except Exception`` logged and returned, so a lock error at the reconcile write
never reached the webhook: the delivery reported success, Mollie did not redeliver, and the Bank
Transaction stayed Unreconciled (#3002 ruling: NON_RESUMABLE_DB_ERRORS must propagate). Its three
creator callers each had their own ``except Exception: return None`` around the call, which would
swallow the re-raise again, so they are covered here too.

Fault injection, stated: ``Cursor.execute`` raises ``OperationalError(code)`` on the INSERT of the
Bank Transaction's payment-entry child row -- the real write the helper's ``bt.save()`` makes. Frappe
itself maps 1213/1205 to QueryDeadlockError/QueryTimeoutError. Everything else runs the real flow.

Run:
    scripts/testing/run_without_credentials.sh test_site_7 \\
        verenigingen.tests.payment.test_reconcile_helper_lock_errors_3741
"""

from unittest.mock import patch

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mollie_dues_reversal_booking import _DuesReversalFixture
from verenigingen.tests.services.test_donation_journal_entry_creator_coverage import (
    _DonationJEFixtureMixin,
)
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    _RefundFixtureMixin,
)
from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import find_booked_reversal
from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
    reconcile_bank_transaction_with_journal_entry,
)

LOCK_CODES_3741 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_3741 = 1064
RECONCILE_FAILED_LOG_3741 = "Mollie Bank Transaction Reconciliation Failed"


def inject_at_the_reconcile_write_3741(code):
    """``Cursor.execute`` raises OperationalError(code) on the payment-entry child INSERT. -> (patcher, hits)."""
    hits = []
    cursor_cls = frappe.db._cursor.__class__
    real_execute = cursor_cls.execute

    def execute(cursor, query, *args, **kwargs):
        if (
            isinstance(query, str)
            and query.lstrip().upper().startswith("INSERT")
            and "`tabBank Transaction Payments`" in query
        ):
            hits.append(query)
            raise frappe.db.OperationalError(code, "injected at the driver")
        return real_execute(cursor, query, *args, **kwargs)

    # Mock justified: fault injection at the driver; calls through for every other statement
    return patch.object(cursor_cls, "execute", execute), hits


def linked_journal_entries_3741(bank_transaction_name):
    return frappe.get_all(
        "Bank Transaction Payments", filters={"parent": bank_transaction_name}, pluck="payment_entry"
    )


class TestReconcileHelperAndDuesChain3741(_DuesReversalFixture):
    def _strand_a_draft_3741(self):
        """First delivery with the Journal Entry submit refused: a draft entry, a withdrawn bank line.

        SHORTCUT, stated: the draft comes from ERPNext's own before_submit refusing once (as #2608's tests).
        """
        from erpnext.accounts.doctype.journal_entry.journal_entry import JournalEntry

        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import build_reversal_key

        reversal_id = f"re_dues_{frappe.generate_hash(length=8)}"
        self.expectErrorLog(
            "Secure Operation Failed", "Mollie Journal Entry", "financial_entry_error", "Mollie Reversal Booking Failed"
        )
        with patch.object(JournalEntry, "before_submit", side_effect=frappe.ValidationError("period refused")):
            self._reverse(self.INVOICE_AMOUNT, reversal_id=reversal_id)
        self.assertEqual(self._bank_transactions_for(reversal_id), [], "precondition: no live bank line")
        return reversal_id, build_reversal_key(self.payment_id, "refund", reversal_id)

    def _ensure_a_treasurer_3741(self):
        from verenigingen.utils.constants import Roles

        if not frappe.db.exists("Role", Roles.TREASURER):
            frappe.get_doc({"doctype": "Role", "role_name": Roles.TREASURER}).insert(ignore_permissions=True)
        frappe.get_doc(
            {
                "doctype": "User",
                "email": f"treasurer-3741-{frappe.generate_hash(length=6)}@example.com",
                "first_name": "Treasurer",
                "send_welcome_email": 0,
                "user_type": "System User",
                "roles": [{"role": Roles.TREASURER}],
            }
        ).insert(ignore_permissions=True)

    def _unreconciled_line_and_entry_3741(self):
        """A real booked reversal whose bank line staff unreconciled: the helper has real work to do."""
        from erpnext.accounts.doctype.bank_transaction.bank_transaction import unreconcile_transaction

        reversal_id, _result = self._reverse(self.INVOICE_AMOUNT)
        (bt_name,) = self._bank_transactions_for(reversal_id)
        (je_name,) = self._journal_entries_for(reversal_id)
        unreconcile_transaction(bt_name)
        self.assertEqual(linked_journal_entries_3741(bt_name), [], "precondition: unreconciled")
        return bt_name, je_name

    def test_the_helper_raises_a_lock_error_at_the_reconcile_write(self):
        bt_name, je_name = self._unreconciled_line_and_entry_3741()
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    reconcile_bank_transaction_with_journal_entry(bt_name, je_name, self.INVOICE_AMOUNT)
                self.assertTrue(hits, "the injection must have hit the real reconcile write")

    def test_control_the_helper_still_swallows_an_ordinary_error_and_reports_it(self):
        bt_name, je_name = self._unreconciled_line_and_entry_3741()
        self.expectErrorLog(RECONCILE_FAILED_LOG_3741)
        inject, hits = inject_at_the_reconcile_write_3741(ORDINARY_CODE_3741)
        with inject:
            result = reconcile_bank_transaction_with_journal_entry(bt_name, je_name, self.INVOICE_AMOUNT)
        self.assertIsNone(result)
        self.assertTrue(hits, "the injection must have hit the real reconcile write")
        self.assertEqual(linked_journal_entries_3741(bt_name), [])

    def test_control_the_helper_reconciles_when_nothing_fails(self):
        bt_name, je_name = self._unreconciled_line_and_entry_3741()
        reconcile_bank_transaction_with_journal_entry(bt_name, je_name, self.INVOICE_AMOUNT)
        self.assertEqual(linked_journal_entries_3741(bt_name), [je_name])

    def _rebuilt_line_chain_3741(self, code, error):
        _reversal_id, key = self._strand_a_draft_3741()
        inject, hits = inject_at_the_reconcile_write_3741(code)
        with inject, self.assertRaises(error):
            find_booked_reversal(key, self.INVOICE_AMOUNT)
        self.assertTrue(hits, "the injection must have hit the real reconcile write")

    def test_a_deadlock_reconciling_a_rebuilt_reversal_line_propagates_from_discovery(self):
        """#2608's ensure_reversal_bank_transaction already re-raises; before the fix the helper hid it."""
        self._rebuilt_line_chain_3741(*LOCK_CODES_3741[0])

    def test_a_lock_timeout_reconciling_a_rebuilt_reversal_line_propagates_from_discovery(self):
        self._rebuilt_line_chain_3741(*LOCK_CODES_3741[1])

    def _webhook_chain_3741(self, code):
        reversal_id, _key = self._strand_a_draft_3741()
        inject, hits = inject_at_the_reconcile_write_3741(code)
        with inject:
            _id, result = self._reverse(self.INVOICE_AMOUNT, reversal_id=reversal_id)
        self.assertTrue(hits)
        self.assertEqual(result.get("status"), "error", result)

    def test_the_webhook_does_not_report_success_when_the_rebuilt_line_deadlocks(self):
        """Boundary, stated: process_reversal_webhook's blanket ``except Exception`` (#2235) turns the
        propagated lock error into status "error", so Mollie is not told the booking succeeded. It
        cannot re-raise it until that wrapper is fixed (its file is held by open PRs)."""
        self._webhook_chain_3741(LOCK_CODES_3741[0][0])

    def test_the_webhook_does_not_report_success_when_the_rebuilt_line_times_out(self):
        self._webhook_chain_3741(LOCK_CODES_3741[1][0])

    def test_control_an_ordinary_error_reconciling_a_rebuilt_line_raises_a_staff_alert_not_an_exception(self):
        reversal_id, key = self._strand_a_draft_3741()
        self._ensure_a_treasurer_3741()
        self.expectErrorLog(RECONCILE_FAILED_LOG_3741, "Mollie Reversal Bank Transaction Rebuild Failed")
        inject, hits = inject_at_the_reconcile_write_3741(ORDINARY_CODE_3741)
        with inject:
            find_booked_reversal(key, self.INVOICE_AMOUNT)
        self.assertTrue(hits)

    def test_a_lock_error_reconciling_a_first_booking_propagates_from_the_dues_creator(self):
        """The dues creator's own ``except Exception: return None`` must not swallow it again."""
        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import build_reversal_key
        from verenigingen.verenigingen_payments.services.dues_reversal_journal_entry_creator import (
            get_dues_reversal_journal_entry_creator,
        )

        creator = get_dues_reversal_journal_entry_creator()
        legs = creator.build_legs(self.forward_pe, self.INVOICE_AMOUNT)
        self.assertFalse(legs.get("error"), legs)
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                reversal_id = f"re_dues_{frappe.generate_hash(length=8)}"
                bt_name = self._make_withdrawal_bank_transaction(
                    self.INVOICE_AMOUNT,
                    build_reversal_key(self.payment_id, "refund", reversal_id),
                    self.bank_account,
                )
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    creator.create_reversal_journal_entry(
                        legs=legs,
                        reversal_id=reversal_id,
                        amount=self.INVOICE_AMOUNT,
                        posting_date=getdate(),
                        forward_payment_entry=self.forward_pe,
                        original_payment_id=self.payment_id,
                        bank_transaction_name=bt_name,
                    )
                self.assertTrue(hits)

    def test_a_lock_error_reconciling_a_redelivered_dues_reversal_fails_the_delivery(self):
        """Existing-entry branch of the dues creator (idempotent re-call with a bank line to link)."""
        from verenigingen.verenigingen_payments.services.dues_reversal_journal_entry_creator import (
            get_dues_reversal_journal_entry_creator,
        )

        creator = get_dues_reversal_journal_entry_creator()
        legs = creator.build_legs(self.forward_pe, self.INVOICE_AMOUNT)  # before the invoice is reversed
        self.assertFalse(legs.get("error"), legs)
        bt_name, je_name = self._unreconciled_line_and_entry_3741()
        reversal_id = frappe.db.get_value("Journal Entry", je_name, "cheque_no").split("_refund_")[1]
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    creator.create_reversal_journal_entry(
                        legs=legs,
                        reversal_id=reversal_id,
                        amount=self.INVOICE_AMOUNT,
                        posting_date=getdate(),
                        forward_payment_entry=self.forward_pe,
                        original_payment_id=self.payment_id,
                        bank_transaction_name=bt_name,
                    )
                self.assertTrue(hits)

    def test_control_an_ordinary_error_reconciling_a_first_delivery_keeps_the_booking(self):
        self.expectErrorLog(RECONCILE_FAILED_LOG_3741)
        inject, hits = inject_at_the_reconcile_write_3741(ORDINARY_CODE_3741)
        with inject:
            reversal_id, _result = self._reverse(self.INVOICE_AMOUNT)
        self.assertTrue(hits)
        self.assertEqual(len(self._journal_entries_for(reversal_id)), 1, "the posted entry must stay")


class TestDonationCreatorsLockErrors3741(_DonationJEFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        self.creator = self._build_creator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def _book_3741(self, payment_id, bt_name, amount, donation=None):
        donation = donation or self._make_donation(self._make_donor(), amount, payment_id=payment_id)
        return self.creator.create_from_mollie_payment(
            {"id": payment_id, "amount": {"value": f"{amount:.2f}", "currency": "EUR"}},
            donation,
            bank_transaction_name=bt_name,
        )

    def test_a_lock_error_reconciling_a_new_donation_entry_propagates(self):
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                payment_id = f"tr_{frappe.generate_hash(length=12)}"
                bt_name = self._make_bank_transaction(42.5, payment_id, self.bank_account)
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    self._book_3741(payment_id, bt_name, 42.5)
                self.assertTrue(hits)

    def test_a_lock_error_reconciling_an_existing_donation_entry_propagates(self):
        payment_id = f"tr_{frappe.generate_hash(length=12)}"
        donation = self._make_donation(self._make_donor(), 42.5, payment_id=payment_id)
        je_name = self._book_3741(payment_id, None, 42.5, donation)
        self.assertTrue(je_name)
        bt_name = self._make_bank_transaction(42.5, payment_id, self.bank_account)
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    self._book_3741(payment_id, bt_name, 42.5, donation)
                self.assertTrue(hits)

    def test_control_an_ordinary_reconcile_error_keeps_the_donation_entry(self):
        self.expectErrorLog(RECONCILE_FAILED_LOG_3741)
        payment_id = f"tr_{frappe.generate_hash(length=12)}"
        bt_name = self._make_bank_transaction(42.5, payment_id, self.bank_account)
        inject, hits = inject_at_the_reconcile_write_3741(ORDINARY_CODE_3741)
        with inject:
            je_name = self._book_3741(payment_id, bt_name, 42.5)
        self.assertTrue(hits)
        self.assertTrue(je_name and frappe.db.exists("Journal Entry", je_name))


class TestDonationRefundCreatorLockErrors3741(_RefundFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        self.creator = self._build_creator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def _refund_3741(self, refund_id, payment_id, bt_name, amount, donation):
        return self.creator.create_refund_journal_entry(
            refund_id=refund_id,
            refund_amount=amount,
            refund_date=None,
            donation_doc=donation,
            original_payment_id=payment_id,
            bank_transaction_name=bt_name,
        )

    def _ids_3741(self):
        return f"re_{frappe.generate_hash(length=10)}", f"tr_{frappe.generate_hash(length=10)}"

    def test_a_lock_error_reconciling_a_new_refund_entry_propagates(self):
        amount = 35.0
        donation = self._make_donation(self._make_donor(), amount)
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                refund_id, payment_id = self._ids_3741()
                bt_name = self._make_withdrawal_bank_transaction(
                    amount, f"{payment_id}_refund_{refund_id}", self.bank_account
                )
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    self._refund_3741(refund_id, payment_id, bt_name, amount, donation)
                self.assertTrue(hits)

    def test_a_lock_error_reconciling_an_existing_refund_entry_propagates(self):
        amount = 35.0
        donation = self._make_donation(self._make_donor(), amount)
        refund_id, payment_id = self._ids_3741()
        self.assertTrue(self._refund_3741(refund_id, payment_id, None, amount, donation))
        bt_name = self._make_withdrawal_bank_transaction(
            amount, f"{payment_id}_refund_{refund_id}", self.bank_account
        )
        for code, error in LOCK_CODES_3741:
            with self.subTest(code=code):
                inject, hits = inject_at_the_reconcile_write_3741(code)
                with inject, self.assertRaises(error):
                    self._refund_3741(refund_id, payment_id, bt_name, amount, donation)
                self.assertTrue(hits)

    def test_control_an_ordinary_reconcile_error_keeps_the_refund_entry(self):
        self.expectErrorLog(RECONCILE_FAILED_LOG_3741)
        amount = 35.0
        donation = self._make_donation(self._make_donor(), amount)
        refund_id, payment_id = self._ids_3741()
        bt_name = self._make_withdrawal_bank_transaction(
            amount, f"{payment_id}_refund_{refund_id}", self.bank_account
        )
        inject, hits = inject_at_the_reconcile_write_3741(ORDINARY_CODE_3741)
        with inject:
            je_name = self._refund_3741(refund_id, payment_id, bt_name, amount, donation)
        self.assertTrue(hits)
        self.assertTrue(je_name and frappe.db.exists("Journal Entry", je_name))
