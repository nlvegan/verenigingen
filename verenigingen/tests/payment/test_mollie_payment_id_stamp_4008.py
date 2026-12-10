"""One place stamps `custom_mollie_payment_id` on a Mollie-booked Payment Entry (#4008).

The settlement import dedupes on that field; the webhook writers set `reference_no` only. The
dues writer is driven through the real webhook in `test_mollie_sales_invoice_payment_2244`.
Here: the hook's scope (forward `tr_` Receive entries that debit the Mollie CLEARING account,
never a reversal, a foreign reference or an entry booked straight to the bank), that it is
registered, that a real insert persists it, the backfill patch, and the settlement A/B (a stamped
clearing entry closes; a bank-booked one does not, and books no payout).

Probe shortcuts (stated): the backfill and settlement tests move `paid_to` / blank the field with
raw SQL to put an entry in the state under test (the harness factory cannot choose `paid_to`).
Only the SettlementsClient is stubbed in the settlement test.
"""

from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    is_forward_mollie_payment_reference,
    set_payment_entry_mollie_payment_id,
)

HOOK = (
    "verenigingen.verenigingen_payments.utils.mollie_idempotency_key.set_payment_entry_mollie_payment_id"
)
PATCH = "verenigingen.patches.v2_2.backfill_mollie_payment_id_on_webhook_entries_4008"


def _pe_4008(reference_no, payment_type="Receive", **extra):
    return frappe.get_doc(
        {"doctype": "Payment Entry", "reference_no": reference_no, "payment_type": payment_type, **extra}
    )


def _set_paid_to_4008(pe, account, blank_id=True):
    """Probe shortcut: book a Payment Entry to `account` (and optionally unstamp it) in the DB."""
    frappe.db.sql(
        "UPDATE `tabPayment Entry` SET paid_to = %s, custom_mollie_payment_id = NULL WHERE name = %s",
        (account, pe.name),
    )


class TestMolliePaymentIdStamp4008(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        ctx = provisioned_mollie_settings()
        self.accounts = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.clearing = self.accounts["clearing_account"]
        self.bank = self.accounts["bank_account"]

    def _point_clearing_at(self, account):
        frappe.db.set_value("Mollie Settings", "Mollie Settings", "mollie_clearing_account", account)
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
            MollieConfigurationService,
        )

        MollieConfigurationService.clear_cache()

    def test_the_hook_is_registered_on_payment_entry_validate(self):
        hooks = frappe.get_hooks("doc_events")["Payment Entry"]
        self.assertIn(HOOK, hooks["validate"])

    def test_a_forward_mollie_receive_entry_is_stamped_with_its_reference(self):
        doc = _pe_4008("tr_Abc123XyZ", paid_to=self.clearing)
        set_payment_entry_mollie_payment_id(doc)
        self.assertEqual(doc.custom_mollie_payment_id, "tr_Abc123XyZ")

    def test_a_forward_entry_booked_to_the_bank_or_to_no_account_is_not_stamped(self):
        # The settlement payout leg is Dr bank / Cr clearing: stamping an entry that already
        # debited the bank would let the settlement close and book the money twice.
        for paid_to in (self.bank, None, ""):
            with self.subTest(paid_to=paid_to):
                doc = _pe_4008("tr_Abc123XyZ", paid_to=paid_to)
                set_payment_entry_mollie_payment_id(doc)
                self.assertFalse(doc.custom_mollie_payment_id)

    def test_nothing_is_stamped_when_the_clearing_account_is_not_configured(self):
        frappe.db.set_value("Mollie Settings", "Mollie Settings", "mollie_clearing_account", None)
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
            MollieConfigurationService,
        )

        MollieConfigurationService.clear_cache()
        doc = _pe_4008("tr_Abc123XyZ", paid_to=self.clearing)
        set_payment_entry_mollie_payment_id(doc)
        self.assertFalse(doc.custom_mollie_payment_id)

    def test_no_other_reference_or_direction_is_stamped(self):
        # Each is a real shape this app writes: a refund and a chargeback (Pay, suffixed), a
        # Receive row that still carries a suffix, a refund id alone, a Pay entry on a bare
        # payment id, and references that are not Mollie's at all.
        for reference_no, payment_type in (
            ("tr_Abc123XyZ_refund_re_Q1", "Pay"),
            ("tr_Abc123XyZ_chargeback_chb_Q1", "Pay"),
            ("tr_Abc123XyZ_refund_re_Q1", "Receive"),
            ("re_Q1", "Receive"),
            ("tr_Abc123XyZ", "Pay"),
            ("BATCH-001", "Receive"),
            ("test_payment_1a2b3c4d", "Receive"),
            ("", "Receive"),
            (None, "Receive"),
        ):
            with self.subTest(reference_no=reference_no, payment_type=payment_type):
                doc = _pe_4008(reference_no, payment_type, paid_to=self.clearing)
                set_payment_entry_mollie_payment_id(doc)
                self.assertFalse(doc.custom_mollie_payment_id)

    def test_an_id_already_present_is_left_alone(self):
        doc = _pe_4008("tr_Abc123XyZ", paid_to=self.clearing, custom_mollie_payment_id="tr_Other")
        set_payment_entry_mollie_payment_id(doc)
        self.assertEqual(doc.custom_mollie_payment_id, "tr_Other")

    def test_a_real_insert_persists_the_stamp_and_a_real_refund_row_stays_clear(self):
        forward_id = f"tr_{frappe.generate_hash(length=10)}"
        # The harness cannot choose paid_to, so the clearing account is pointed at the one it books to.
        probe = self.create_test_payment_entry(reference_no=f"PROBE-{frappe.generate_hash(length=8)}")
        self._point_clearing_at(probe.paid_to)
        forward = self.create_test_payment_entry(reference_no=forward_id)
        refund = self.create_test_payment_entry(
            payment_type="Pay", reference_no=f"{forward_id}_refund_re_{frappe.generate_hash(length=6)}"
        )
        foreign = self.create_test_payment_entry(reference_no=f"INV-{frappe.generate_hash(length=8)}")

        stamped = {
            pe.name: frappe.db.get_value("Payment Entry", pe.name, "custom_mollie_payment_id")
            for pe in (forward, refund, foreign)
        }

        self.assertEqual(stamped[forward.name], forward_id)
        self.assertFalse(stamped[refund.name])
        self.assertFalse(stamped[foreign.name])

    def test_a_real_forward_entry_booked_to_the_bank_is_not_stamped(self):
        """Control: same reference, real insert, but it debits an account other than the clearing one."""
        forward = self.create_test_payment_entry(reference_no=f"tr_{frappe.generate_hash(length=10)}")
        self.assertNotEqual(forward.paid_to, self.clearing, "fixture: must book somewhere else")

        self.assertFalse(frappe.db.get_value("Payment Entry", forward.name, "custom_mollie_payment_id"))

    def test_predicate_and_the_patch_sql_agree(self):
        from verenigingen.patches.v2_2.backfill_mollie_payment_id_on_webhook_entries_4008 import (
            FORWARD_MOLLIE_REFERENCE_SQL_CONDITION,
        )

        for reference_no in (
            "tr_Abc123XyZ",
            "TR_UPPER",
            "tr_Abc123XyZ_refund_re_Q1",
            "tr_Abc123XyZ_chargeback_chb_Q1",
            "re_Q1",
            "trXnotmollie",
            "BATCH-001",
        ):
            with self.subTest(reference_no=reference_no):
                matched = frappe.db.sql(
                    f"""
                    SELECT CASE WHEN {FORWARD_MOLLIE_REFERENCE_SQL_CONDITION} THEN 1 ELSE 0 END
                    FROM (SELECT {frappe.db.escape(reference_no)} AS reference_no) AS corpus
                    """
                )[0][0]
                self.assertEqual(bool(matched), is_forward_mollie_payment_reference(reference_no, "Receive"))

    def test_the_backfill_stamps_old_submitted_forward_clearing_entries_and_nothing_else(self):
        forward_id = f"tr_{frappe.generate_hash(length=10)}"
        old_forward = self.create_test_payment_entry(reference_no=forward_id, submit=True)
        bank_booked = self.create_test_payment_entry(
            reference_no=f"tr_{frappe.generate_hash(length=10)}", submit=True
        )
        draft = self.create_test_payment_entry(reference_no=f"tr_{frappe.generate_hash(length=10)}")
        refund = self.create_test_payment_entry(
            payment_type="Pay",
            reference_no=f"{forward_id}_refund_re_{frappe.generate_hash(length=6)}",
            submit=True,
        )
        foreign = self.create_test_payment_entry(
            reference_no=f"INV-{frappe.generate_hash(length=8)}", submit=True
        )
        settled = self.create_test_payment_entry(
            reference_no=f"tr_{frappe.generate_hash(length=10)}", submit=True
        )
        # Probe shortcut: an entry booked before the fix has no stamp. Everything but `bank_booked`
        # debits the clearing account, so only the reference, direction, docstatus or an existing
        # value can keep it out; `bank_booked` is the one only `paid_to` keeps out.
        for pe in (old_forward, draft, refund, foreign, settled):
            _set_paid_to_4008(pe, self.clearing)
        _set_paid_to_4008(bank_booked, self.bank)
        frappe.db.set_value(
            "Payment Entry", settled.name, "custom_mollie_payment_id", "tr_written_by_settlement"
        )

        frappe.get_attr(f"{PATCH}.execute")()

        def value(pe):
            return frappe.db.get_value("Payment Entry", pe.name, "custom_mollie_payment_id")

        self.assertEqual(value(old_forward), forward_id)
        self.assertFalse(value(bank_booked), "a bank-booked entry must stay unstamped")
        self.assertFalse(value(draft), "a draft is not a booked payment")
        self.assertFalse(value(refund))
        self.assertFalse(value(foreign))
        self.assertEqual(value(settled), "tr_written_by_settlement")

    def test_the_patch_is_registered(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        self.assertIn(PATCH, patch_handler.get_patches_from_app("verenigingen"))


class TestSettlementScopeOfTheStamp4008(BTRBase):
    """A/B through the real `process_mollie_settlement`: only the SettlementsClient is stubbed."""

    def _settle(self, to_clearing):
        """Settle one 30.00 payment whose forward entry debits the clearing account (or the bank).

        Probe shortcut: the draft's `paid_to` is moved in the DB before the submit, which is when
        the real hook stamps (the factory cannot choose `paid_to`)."""
        payment_id = f"tr_{frappe.generate_hash(length=10)}"
        pe = self.create_test_payment_entry(
            reference_no=payment_id, paid_amount=30.0, company=self.company
        )
        settlement_id = f"stl_{frappe.generate_hash(length=8)}"
        settlement = {
            "id": settlement_id,
            "amount": {"value": "27.50"},
            "periods": {"2026": {"12": {"costs": [{"amountNet": {"value": "2.50"}}]}}},
        }
        client = MagicMock()
        # A payment that names no invoice: only the dedupe can account for it.
        client.get_payments_for_settlement.return_value = [
            {"id": payment_id, "description": "no reference here", "amount": {"value": "30.00"}}
        ]
        bt = self._make_bank_transaction(deposit=27.5)
        with provisioned_mollie_settings(company=self.company) as accounts:
            self.assertNotEqual(accounts["clearing_account"], accounts["bank_account"])
            _set_paid_to_4008(pe, accounts["clearing_account" if to_clearing else "bank_account"])
            frappe.get_doc("Payment Entry", pe.name).submit()
            with patch.object(btr, "SettlementsClient", return_value=client):
                result = btr.PaymentReconciliationManager().process_mollie_settlement(
                    bt, settlement_id, settlement
                )
        payout = frappe.db.exists(
            "Journal Entry", {"custom_mollie_settlement_id": settlement_id, "voucher_type": "Bank Entry"}
        )
        stamp = frappe.db.get_value("Payment Entry", pe.name, "custom_mollie_payment_id")
        return result, payout, stamp, payment_id

    def test_a_stamped_clearing_entry_lets_the_settlement_close_and_book_the_payout(self):
        result, payout, stamp, payment_id = self._settle(to_clearing=True)

        self.assertEqual(stamp, payment_id)
        self.assertEqual([d["status"] for d in result["details"]], ["duplicate"], result)
        self.assertTrue(result["fully_reconciled"], result)
        self.assertTrue(payout, "the payout leg must be booked once the payment is accounted for")

    def test_an_entry_booked_to_the_bank_stays_unmatched_and_books_no_payout(self):
        """Control: stamping this one would close the settlement and pay the money in twice
        (bank debited by the entry and again by the payout leg, clearing net negative)."""
        result, payout, stamp, _payment_id = self._settle(to_clearing=False)

        self.assertFalse(stamp)
        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)
