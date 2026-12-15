"""
#2355: ``UnifiedIdempotencyManager`` must see a reversal that is ALREADY booked.

Reversals are booked as Journal Entries (``cheque_no``) or Payment Entries
(``reference_no``) under ``build_reversal_key`` = ``{payment}_{type}_{id}``. The manager
used to look for Payment Entries ``reference_no LIKE 'chb_%'`` (chargebacks) and for
Payment Entries only (refunds), so a booked JE reversal was reported pending forever
and re-fed to the booker on every check.

Real booking (``_book_dues_reversals`` / ``_process_pending_refunds``), real discovery;
only the Mollie HTTP client is the shared fake. Assertions read the manager's result.

Run:
    PYTHONPATH=<worktree> bench --site test_site_3 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_unified_idempotency_sees_booked_reversals
"""

from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mollie_dues_reversal_booking import _DuesReversalFixture
from verenigingen.tests.payment.test_mollie_reversal_discovery_status_date import (
    _chargeback_row_for_1806,
    _refund_row_for_1806,
)
from verenigingen.tests.payment.test_mollie_reversal_single_booking import (
    _ensure_mollie_named_bank_account,
)
from verenigingen.tests.payment.test_unified_idempotency_manager import (
    _FakeMollieClient,
    _FakePayment,
)
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    COMPANY,
    _RefundFixtureMixin,
)
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_mollie_settings_bank_account,
    pin_verenigingen_settings,
)
from verenigingen.verenigingen_payments.mollie.services.unified_idempotency_manager import (
    UnifiedIdempotencyManager,
)
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)
from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import (
    build_reversal_key,
    find_booked_reversal,
)
from verenigingen.verenigingen_payments.mollie.utils.unified_payment_entry_creator import (
    create_refund_payment_entry,
)

CLIENT = "verenigingen.verenigingen_payments.mollie.core.client.MollieClient"


def _check(payment_id, refunds=(), chargebacks=()):
    with patch(CLIENT, return_value=_FakeMollieClient(payment=_FakePayment(refunds, chargebacks))):
        return UnifiedIdempotencyManager().check_payment_processing_state(
            payment_id, include_mollie_api=True
        )


class TestManagerSeesJournalEntryReversals(_DuesReversalFixture):
    """Dues reversals are booked as Journal Entries."""

    def _book(self, refunds=(), chargebacks=()):
        payment = {"amountRefunded": {"value": "1.00", "currency": "EUR"}}
        with patch(CLIENT, return_value=_FakeMollieClient(payment=_FakePayment(refunds, chargebacks))):
            result = UnifiedWebhookWrapperService()._book_dues_reversals(
                self.payment_id, payment, {"status": "success"}
            )
        self.assertEqual(result["status"], "success", result)

    def test_a_booked_chargeback_is_processed_not_pending(self):
        chb_id = f"chb_{frappe.generate_hash(length=8)}"
        rows = [_chargeback_row_for_1806(chb_id)]

        before = _check(self.payment_id, chargebacks=rows)
        self.assertEqual([c["chargeback_id"] for c in before.pending_chargebacks], [chb_id])

        self._book(chargebacks=rows)
        booked = find_booked_reversal(build_reversal_key(self.payment_id, "chargeback", chb_id), None)
        self.assertEqual(booked[0], "Journal Entry", "fixture problem: expected a JE booking")

        after = _check(self.payment_id, chargebacks=rows)
        self.assertEqual(after.pending_chargebacks, [], "a booked chargeback is still pending")
        self.assertEqual([c["chargeback_id"] for c in after.chargebacks_processed], [chb_id])
        self.assertEqual(after.chargebacks_processed[0]["payment_entry"], booked[1])

    def test_a_booked_refund_is_processed_not_pending(self):
        re_id = f"re_{frappe.generate_hash(length=8)}"
        rows = [_refund_row_for_1806(re_id, "refunded")]

        before = _check(self.payment_id, refunds=rows)
        self.assertEqual([r["refund_id"] for r in before.pending_refunds], [re_id])

        self._book(refunds=rows)
        after = _check(self.payment_id, refunds=rows)
        self.assertEqual(after.pending_refunds, [], "a booked refund is still pending")
        self.assertEqual(after.refunds_processed, [re_id])

    def test_only_the_booked_reversal_leaves_pending(self):
        """Control: an unbooked sibling of a booked reversal must stay pending."""
        tag = frappe.generate_hash(length=6)
        booked_chb, open_chb = f"chb_a_{tag}", f"chb_b_{tag}"
        booked_re, open_re = f"re_a_{tag}", f"re_b_{tag}"
        self._book(
            refunds=[_refund_row_for_1806(booked_re, "refunded")],
            chargebacks=[_chargeback_row_for_1806(booked_chb)],
        )
        state = _check(
            self.payment_id,
            refunds=[_refund_row_for_1806(r, "refunded") for r in (booked_re, open_re)],
            chargebacks=[_chargeback_row_for_1806(c) for c in (booked_chb, open_chb)],
        )
        self.assertEqual([r["refund_id"] for r in state.pending_refunds], [open_re])
        self.assertEqual([c["chargeback_id"] for c in state.pending_chargebacks], [open_chb])

    def test_a_cancelled_booking_frees_the_reversal(self):
        """Same predicate as the booker (docstatus != 2): a cancelled JE is not a booking."""
        chb_id = f"chb_{frappe.generate_hash(length=8)}"
        rows = [_chargeback_row_for_1806(chb_id)]
        self._book(chargebacks=rows)
        _, je = find_booked_reversal(build_reversal_key(self.payment_id, "chargeback", chb_id), None)
        frappe.get_doc("Journal Entry", je).cancel()

        state = _check(self.payment_id, chargebacks=rows)
        self.assertEqual([c["chargeback_id"] for c in state.pending_chargebacks], [chb_id])
        self.assertEqual(state.chargebacks_processed, [])


class TestManagerSeesDonationReversals(_RefundFixtureMixin, EnhancedTestCase):
    """Donation refunds: Journal Entry (sweep route) vs Payment Entry (refund webhook)."""

    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.ensure_mode_of_payment("Mollie Refund", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        self.mollie_account = _ensure_mollie_named_bank_account()
        # Blank the bank-account setting so the by-name "Mollie" route is the one
        # taken; a leaked value (#4307) would otherwise redirect the booking (#4308).
        pin_mollie_settings_bank_account(self, "")
        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )
        pin_verenigingen_settings(self, company=COMPANY, donation_receivable_account=self.receivable)
        pin_mollie_clearing_account(self, self.clearing_account)

        self.donor = self._make_donor()
        frappe.get_doc("Donor", self.donor).get_or_create_customer()
        self.payment_id = f"tr_idem_{frappe.generate_hash(length=8)}"
        self.refund_id = f"re_idem_{frappe.generate_hash(length=8)}"
        self.donation = self._make_donation(self.donor, 100.0)
        frappe.db.set_value("Donation", self.donation.name, "payment_id", self.payment_id)
        self.donation.payment_id = self.payment_id
        self.key = build_reversal_key(self.payment_id, "refund", self.refund_id)
        self.rows = [_refund_row_for_1806(self.refund_id, "refunded", amount="100.00")]

    def _book_journal_entry(self):
        """The sweep route's artefact: Bank Transaction + Journal Entry."""
        bt = self._make_withdrawal_bank_transaction(100.0, self.key, self.bank_account)
        je = self._build_creator().create_refund_journal_entry(
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
            donation_doc=self.donation,
            original_payment_id=self.payment_id,
            bank_transaction_name=bt,
        )
        self.assertTrue(je, "fixture problem: Journal Entry not booked")
        self.assertEqual(find_booked_reversal(self.key, None), ("Journal Entry", je))
        return je

    def _history_rows(self):
        return frappe.db.count(
            "Donation Payment", {"parent": self.donation.name, "mollie_payment_id": self.refund_id}
        )

    def test_a_journal_entry_refund_without_its_history_row_stays_pending_for_the_repair(self):
        """``payment_history_missing`` carries a Payment Entry name, so it cannot repair a
        Journal Entry's missing row; the booker's already-booked branch can. The manager
        must keep such a refund pending (and, run through the booker, the row appears)."""
        je = self._book_journal_entry()
        self.assertEqual(self._history_rows(), 0, "fixture problem: a history row already exists")

        state = _check(self.payment_id, refunds=self.rows)
        self.assertEqual([r["refund_id"] for r in state.pending_refunds], [self.refund_id])
        self.assertEqual(state.refunds_processed, [])
        self.assertEqual(state.payment_history_missing, [])

        UnifiedWebhookWrapperService()._process_pending_refunds(
            self.donation, self.payment_id, state.pending_refunds
        )
        self.assertEqual(self._history_rows(), 1, "the repair did not write the Journal Entry's row")
        self.assertEqual(find_booked_reversal(self.key, None), ("Journal Entry", je), "repair double-booked")

    def test_a_journal_entry_refund_with_its_history_row_is_processed(self):
        self._book_journal_entry()
        state = _check(self.payment_id, refunds=self.rows)
        UnifiedWebhookWrapperService()._process_pending_refunds(
            self.donation, self.payment_id, state.pending_refunds
        )
        self.assertEqual(self._history_rows(), 1, "fixture problem: no history row")

        after = _check(self.payment_id, refunds=self.rows)
        self.assertEqual(after.pending_refunds, [], "a fully booked JE refund is still pending")
        self.assertEqual(after.refunds_processed, [self.refund_id])

    def test_a_payment_entry_refund_without_history_row_is_still_history_missing(self):
        """Unchanged behaviour: a Payment Entry booking keeps its payment_history_missing route."""
        pe = create_refund_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
        )
        self.assertIsNotNone(pe, "fixture problem: refund Payment Entry not booked")
        state = _check(self.payment_id, refunds=self.rows)
        self.assertEqual(state.pending_refunds, [])
        self.assertEqual([m["payment_entry"] for m in state.payment_history_missing], [pe.name])

    # -- #2384: a refund Payment Entry whose submit fails must not claim the key ----------

    def _book_refund_pe(self):
        return create_refund_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
        )

    def _live_rows_under_key(self):
        return frappe.get_all(
            "Payment Entry", filters={"reference_no": self.key, "docstatus": ["!=", 2]}, pluck="name"
        )

    def _assert_failed_submit_frees_the_key(self):
        self.assertEqual(self._live_rows_under_key(), [], "a failed submit left a live row on the key")
        self.assertIsNone(find_booked_reversal(self.key, None), "the failed booking still claims the key")
        state = _check(self.payment_id, refunds=self.rows)
        self.assertEqual([r["refund_id"] for r in state.pending_refunds], [self.refund_id])
        self.assertEqual(state.payment_history_missing, [])
        self.assertEqual(state.refunds_processed, [])

    def _assert_a_retry_books_a_submitted_entry(self):
        pe = self._book_refund_pe()
        self.assertIsNotNone(pe, "the retry after a failed submit did not book the refund")
        self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)
        self.assertEqual(find_booked_reversal(self.key, None), ("Payment Entry", pe.name))

    def test_a_failed_submit_before_posting_leaves_no_draft_claiming_the_key(self):
        """Submit raises in validate/before_submit: the row is still a draft (docstatus 0)."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

        self.expectErrorLog("Unified Payment Entry Creation")
        with patch.object(PaymentEntry, "submit", side_effect=frappe.ValidationError("period closed")):
            self.assertIsNone(self._book_refund_pe())
        self._assert_failed_submit_frees_the_key()
        self._assert_a_retry_books_a_submitted_entry()

    def test_a_failed_submit_after_docstatus_is_written_leaves_no_live_entry_on_the_key(self):
        """Submit raises in on_submit (the GL post): docstatus 1 is already written, ledger is not."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

        self.expectErrorLog("Unified Payment Entry Creation")
        with patch.object(PaymentEntry, "on_submit", side_effect=frappe.ValidationError("bad account")):
            self.assertIsNone(self._book_refund_pe())
        self._assert_failed_submit_frees_the_key()
        self._assert_a_retry_books_a_submitted_entry()

    def test_a_refund_redelivered_after_staff_cancelled_it_is_booked_again(self):
        """Real flow: book -> staff cancel -> redeliver. The cancelled row keeps the unique
        idempotency key, which used to make the new insert collide (IntegrityError)."""
        first = self._book_refund_pe()
        self.assertIsNotNone(first, "fixture problem: refund not booked")
        frappe.get_doc("Payment Entry", first.name).cancel()
        self.assertIsNone(find_booked_reversal(self.key, None), "fixture problem: cancel did not free the key")

        second = self._book_refund_pe()
        self.assertIsNotNone(second, "the redelivered refund was not booked")
        self.assertNotEqual(second.name, first.name)
        self.assertEqual(frappe.db.get_value("Payment Entry", second.name, "docstatus"), 1)
        self.assertEqual(find_booked_reversal(self.key, None), ("Payment Entry", second.name))
        live_gl = frappe.db.count(
            "GL Entry", {"voucher_type": "Payment Entry", "voucher_no": second.name, "is_cancelled": 0}
        )
        self.assertGreater(live_gl, 0, "the new Payment Entry posted no GL rows")
        live_pes = frappe.get_all(
            "Payment Entry",
            filters={"payment_type": "Pay", "reference_no": self.key, "docstatus": 1},
            pluck="name",
        )
        self.assertEqual(live_pes, [second.name], "expected exactly one live Pay entry for the refund")
        self.assertEqual(
            frappe.db.count("GL Entry", {"voucher_no": first.name, "is_cancelled": 0}),
            0,
            "the cancelled Payment Entry still has live GL rows",
        )
        self.assertIsNone(self._book_refund_pe(), "a second redelivery must be a no-op")
        self.assertEqual(
            frappe.db.count("Payment Entry", {"payment_type": "Pay", "reference_no": self.key}),
            2,
            "the second redelivery created a new row",
        )

    def test_a_real_booking_failure_with_a_long_message_still_returns_none(self):
        """A disabled receivable account makes the booking fail for real. The handler's
        log_error was positional: a >140-char message landed in the title and raised
        CharacterLengthExceededError out of the creator instead of returning None."""
        self.expectErrorLog("Unified Payment Entry Creation")
        frappe.db.set_value("Account", self.receivable, "disabled", 1)
        self.addCleanup(frappe.db.set_value, "Account", self.receivable, "disabled", 0)
        self.assertIsNone(self._book_refund_pe())
        self._assert_failed_submit_frees_the_key()

    def test_a_stranded_draft_payment_entry_is_not_booked_2609(self):
        """A draft Payment Entry (docstatus 0) under the key is work nobody will submit, not a booking.

        Probe shortcut, stated: the draft is stranded by making the submit AND its discard fail
        (`frappe.delete_doc` patched to raise); no real cause for the discard to fail was found
        (#2609). Control: the same entry once submitted IS booked.
        """
        from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

        self.expectErrorLog("Unified Payment Entry Creation")
        self.expectErrorLog("Mollie Payment Entry Discard Failed")
        self.expectErrorLog("Mollie Payment Entry Still Claims Its Key")
        with patch.object(PaymentEntry, "submit", side_effect=frappe.ValidationError("period closed")):
            with patch("frappe.delete_doc", side_effect=frappe.ValidationError("blocked")):
                self.assertIsNone(self._book_refund_pe())
        draft = frappe.get_all(
            "Payment Entry", filters={"reference_no": self.key, "docstatus": 0}, pluck="name"
        )
        self.assertEqual(len(draft), 1, "fixture problem: no stranded draft Payment Entry")
        self.assertIsNone(find_booked_reversal(self.key, 100.0), "a draft Payment Entry counted as booked")

        frappe.get_doc("Payment Entry", draft[0]).submit()
        self.assertEqual(find_booked_reversal(self.key, 100.0), ("Payment Entry", draft[0]))

    def _make_staff_draft_under_the_key_3253(self, reversal_type):
        """A hand-made draft Pay Payment Entry on the Mollie reference, via a real ``insert()``.

        Probe shortcut, stated: its accounts are copied from a stranded Mollie draft (submit and
        discard patched to fail), which is then removed. ``reversal_type`` is what a human picks in
        the editable Reversal Type Select. Returns (staff draft, the Mollie draft's key).
        """
        from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

        from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import FIELDNAME

        self.expectErrorLog("Unified Payment Entry Creation")
        self.expectErrorLog("Mollie Payment Entry Discard Failed")
        self.expectErrorLog("Mollie Payment Entry Still Claims Its Key")
        with patch.object(PaymentEntry, "submit", side_effect=frappe.ValidationError("period closed")):
            with patch("frappe.delete_doc", side_effect=frappe.ValidationError("blocked")):
                self.assertIsNone(self._book_refund_pe())
        mollie_draft = frappe.get_all("Payment Entry", filters={"reference_no": self.key}, pluck="name")
        self.assertEqual(len(mollie_draft), 1, "fixture problem: no stranded Mollie draft")
        values = frappe.get_doc("Payment Entry", mollie_draft[0]).as_dict()
        self.assertEqual(values.custom_mollie_reversal_booker_draft, 1, "the booker did not mark its draft")
        mollie_key = values[FIELDNAME]
        self.assertTrue(mollie_key, "fixture problem: the Mollie draft carries no idempotency key")
        frappe.delete_doc("Payment Entry", mollie_draft[0], force=True)

        staff = frappe.get_doc(
            {
                field: values[field]
                for field in (
                    "payment_type", "posting_date", "party_type", "party", "paid_amount",
                    "received_amount", "reference_no", "reference_date", "company", "paid_from",
                    "paid_to", "mode_of_payment", "cost_center",
                )
            }
            | {"doctype": "Payment Entry", "custom_reversal_type": reversal_type}
        ).insert()
        self.assertEqual(staff.docstatus, 0)
        self.assertEqual(staff.custom_reversal_type or "", reversal_type)
        self.assertFalse(staff.custom_mollie_reversal_booker_draft, "fixture problem: staff draft is marked")
        self.assertEqual(
            staff.get(FIELDNAME), mollie_key, "premise: the key does not distinguish a staff draft"
        )
        return staff

    def _assert_redelivery_keeps_staff_draft_3253(self, reversal_type):
        staff = self._make_staff_draft_under_the_key_3253(reversal_type)
        # The naming series reuses a deleted draft's name, so identify the draft by its row.
        staff_creation = frappe.db.get_value("Payment Entry", staff.name, "creation")
        self.expectErrorLog("Mollie Reversal Blocked By Draft Payment Entry")

        self.assertIsNone(self._book_refund_pe(), "the colliding key cannot be booked beside a staff draft")

        self.assertEqual(
            frappe.db.get_value("Payment Entry", staff.name, ["creation", "docstatus"]),
            (staff_creation, 0),
            "the redelivery deleted a staff member's own draft Payment Entry",
        )
        return staff

    def test_a_redelivery_keeps_a_staff_draft_pay_entry_with_the_same_reference_3253(self):
        """A staff draft Pay Payment Entry for the same reference_no and party is not the reversal
        path's stranded draft, so a redelivery must not delete it (#3253). The idempotency key
        cannot tell them apart: the validate hook sets it on staff drafts too.
        Control: ``test_a_redelivery_rebooks_over_a_stranded_draft_payment_entry_2609``."""
        self._assert_redelivery_keeps_staff_draft_3253("")

    def test_a_staff_draft_with_reversal_type_refund_survives_a_redelivery_3253(self):
        """The Reversal Type Select is staff-editable and a human keying a refund picks Refund."""
        self._assert_redelivery_keeps_staff_draft_3253("Refund")

    def test_the_blocked_reversal_names_the_draft_and_books_once_it_is_gone_3253(self):
        staff = self._assert_redelivery_keeps_staff_draft_3253("Refund")
        logged = frappe.get_all(
            "Error Log",
            filters={"method": "Mollie Reversal Blocked By Draft Payment Entry"},
            pluck="error",
            order_by="creation desc",
            limit=1,
        )
        self.assertIn(staff.name, logged[0], "the Error Log row does not name the blocking draft")

        frappe.delete_doc("Payment Entry", staff.name, force=True)
        pe = self._book_refund_pe()
        self.assertIsNotNone(pe, "the reversal stayed blocked after staff deleted their draft")
        self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)

    def test_a_redelivery_rebooks_over_a_stranded_draft_payment_entry_2609(self):
        """Real redelivery over a stranded draft: the draft is discarded and the refund booked anew.

        The draft is stranded as in the test above (submit and discard both fail, a probe
        shortcut); the redelivery itself runs unpatched.
        """
        from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

        self.expectErrorLog("Unified Payment Entry Creation")
        self.expectErrorLog("Mollie Payment Entry Discard Failed")
        self.expectErrorLog("Mollie Payment Entry Still Claims Its Key")
        with patch.object(PaymentEntry, "submit", side_effect=frappe.ValidationError("period closed")):
            with patch("frappe.delete_doc", side_effect=frappe.ValidationError("blocked")):
                self.assertIsNone(self._book_refund_pe())
        stranded = frappe.get_all("Payment Entry", filters={"reference_no": self.key}, pluck="name")
        self.assertEqual(len(stranded), 1, "fixture problem: no stranded draft")
        # The naming series reuses a deleted draft's name, so identify the draft by its row.
        draft_creation = frappe.db.get_value("Payment Entry", stranded[0], "creation")

        pe = self._book_refund_pe()

        self.assertIsNotNone(pe, "the redelivery did not rebook the refund")
        self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)
        self.assertNotEqual(
            frappe.db.get_value("Payment Entry", pe.name, "creation"), draft_creation, "the stranded draft was kept"
        )
        self.assertEqual(
            frappe.get_all("Payment Entry", filters={"reference_no": self.key, "docstatus": ["!=", 2]}, pluck="name"),
            [pe.name],
        )
