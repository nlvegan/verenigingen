#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Coverage tests for verenigingen_payments/services/balance_transaction_processor.py

Targets the BalanceTransactionProcessor *service* directly (the sibling
test_balance_transaction_processing.py exercises the API wrappers). Focus areas:

- _build_transaction_description: every branch (payment desc / type fallback,
  payment id, settlement id, fee line, gross-vs-net detail).
- _process_single_transaction:
    * the three multi-field idempotency strategies (reference_number by tx id,
      reference_number by payment id, transaction_id field) asserted against
      REAL Bank Transaction rows.
    * the config-error early return (config boundary).
    * the SUCCESS path for both a regular payment (gross amount, deposit
      direction) and a settlement (net amount after fees) - asserting the REAL
      Bank Transaction that gets written has the correct amount/direction/refs.
- process_balance_transactions: aggregation of mixed success / already-processed
  / error results, and the outer client-failure branch.

Seaming the ONE external (Mollie) boundary:
    The processor's only external dependency is the Mollie SDK client
    (BalancesClient). We inject a hand-written fake client onto the processor
    instance (constructor-style injection: `processor.balances_client = fake`)
    that returns REAL BalanceTransaction model objects we fabricate - no Mollie
    HTTP, no frappe.db mocking. For the success path we additionally point the
    BankTransactionCreator config boundary at a REAL Bank Account we create
    (patching get_mollie_bank_account_config, a config/environment seam, exactly
    as the sibling API test does), so creator.create() writes a real BT.
"""

from decimal import Decimal
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_bank_scope import pin_mollie_bank_account
from verenigingen.verenigingen_payments.core.models.balance import BalanceTransaction
from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import build_reversal_key
from verenigingen.verenigingen_payments.services.balance_transaction_processor import (
    BalanceTransactionProcessor,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_reference_key import SYSTEM_ISSUED_FIELDNAME


def _make_balance_transaction(
    tx_id="baltr_TESTXYZ",
    tx_type="payment",
    initial_value="10.00",
    result_value="9.71",
    currency="EUR",
    created_at="2024-06-01T10:00:00+00:00",
    context=None,
    deductions=None,
):
    """Build a REAL BalanceTransaction model object from API-shaped dict."""
    data = {
        "resource": "balance_transaction",
        "id": tx_id,
        "type": tx_type,
        "initialAmount": {"value": initial_value, "currency": currency},
        "resultAmount": {"value": result_value, "currency": currency},
        "createdAt": created_at,
        "context": context or {},
    }
    if deductions is not None:
        data["deductions"] = deductions
    return BalanceTransaction(data)


class _FakeBalancesClient:
    """Minimal hand-written stand-in for the Mollie BalancesClient SDK.

    Records the args it is called with and returns pre-seeded model objects.
    This is the external-API seam - NOT a frappe.db mock.
    """

    def __init__(self, transactions=None, raise_on_list=None):
        self._transactions = transactions or []
        self._raise_on_list = raise_on_list
        self.list_calls = []

    def list_balance_transactions(self, balance_id, from_date=None, until_date=None, limit=250):
        self.list_calls.append(
            {"balance_id": balance_id, "from_date": from_date, "until_date": until_date, "limit": limit}
        )
        if self._raise_on_list:
            raise self._raise_on_list
        return list(self._transactions)


class TestBuildTransactionDescription(EnhancedTestCase):
    """Pure-helper tests for _build_transaction_description (no DB writes)."""

    def setUp(self):
        super().setUp()
        self.processor = BalanceTransactionProcessor()
        # Replace the real Mollie client with a fake so __init__'s client is inert.
        self.processor.balances_client = _FakeBalancesClient()

    def test_uses_payment_description_when_present(self):
        desc = self.processor._build_transaction_description(
            transaction_type="payment",
            payment_id=None,
            settlement_id=None,
            initial_amount=10.0,
            result_amount=10.0,
            deductions=0.0,
            payment_description="Lidmaatschap 2024",
        )
        self.assertTrue(desc.startswith("Lidmaatschap 2024"))

    def test_falls_back_to_titlecased_type_when_no_payment_description(self):
        desc = self.processor._build_transaction_description(
            transaction_type="outgoing-transfer",
            payment_id=None,
            settlement_id=None,
            initial_amount=5.0,
            result_amount=5.0,
            deductions=0.0,
            payment_description=None,
        )
        # 'outgoing-transfer' -> 'Outgoing Transfer'
        self.assertEqual(desc, "Mollie Outgoing Transfer")

    def test_appends_payment_id_reference(self):
        desc = self.processor._build_transaction_description(
            "payment", "tr_PAYID123", None, 10.0, 10.0, 0.0, "Donation"
        )
        self.assertIn("| tr_PAYID123", desc)

    def test_appends_settlement_reference(self):
        desc = self.processor._build_transaction_description(
            "settlement", None, "stl_SET999", 100.0, 97.0, 3.0, None
        )
        self.assertIn("Settlement: stl_SET999", desc)

    def test_appends_fee_line_when_deductions_present(self):
        desc = self.processor._build_transaction_description(
            "settlement", None, "stl_X", 100.0, 97.0, -3.50, None
        )
        # abs() of fee, two decimals
        self.assertIn("Fees: EUR 3.50", desc)

    def test_no_fee_line_when_deductions_negligible(self):
        desc = self.processor._build_transaction_description(
            "payment", "tr_X", None, 10.0, 10.0, 0.0, "Pay"
        )
        self.assertNotIn("Fees:", desc)

    def test_appends_gross_net_detail_when_they_differ(self):
        desc = self.processor._build_transaction_description(
            "settlement", None, "stl_Y", 100.0, 97.0, -3.0, None
        )
        self.assertIn("Gross: EUR 100.00", desc)
        self.assertIn("Net: EUR 97.00", desc)

    def test_no_gross_net_detail_when_equal(self):
        desc = self.processor._build_transaction_description(
            "payment", "tr_Z", None, 10.0, 10.0, 0.0, "Pay"
        )
        self.assertNotIn("Gross:", desc)


class TestProcessSingleTransactionIdempotency(EnhancedTestCase):
    """Idempotency strategies against REAL Bank Transaction rows."""

    def setUp(self):
        super().setUp()
        self.processor = BalanceTransactionProcessor()
        self.processor.balances_client = _FakeBalancesClient()
        # Idempotency lookups are scoped to the Mollie bank account (#2620).
        self._mollie = pin_mollie_bank_account(self)

    def _make_bank_transaction(self, reference_number=None, transaction_id=None,
                               deposit=10.0, description="Existing BT"):
        bt = frappe.new_doc("Bank Transaction")
        bt.bank_account = self._mollie["bank_account"]
        bt.company = self._mollie["company"]
        bt.date = frappe.utils.today()
        bt.deposit = deposit
        bt.withdrawal = 0.0
        bt.currency = "EUR"
        if reference_number:
            bt.reference_number = reference_number
        if transaction_id:
            bt.transaction_id = transaction_id
        bt.description = description
        bt.insert(ignore_permissions=True)
        self._track_test_document("Bank Transaction", bt.name)
        return bt

    def test_strategy1_existing_by_balance_tx_reference(self):
        """A balance tx whose ID is already a reference_number is already_processed."""
        ref = "baltr_S1_001"
        bt = self._make_bank_transaction(reference_number=ref, transaction_id=ref)
        tx = _make_balance_transaction(tx_id=ref, context={})
        result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "already_processed")
        self.assertEqual(result["bank_transaction"], bt.name)
        self.assertIn("reference_number", result["message"])

    def test_strategy2_existing_by_payment_id_reference(self):
        """A new balance tx whose payment_id already maps to a BT (created by the
        dues processor) is detected via reference_number=payment_id and NOT
        duplicated."""
        payment_id = "tr_S2_PAY"
        bt = self._make_bank_transaction(reference_number=payment_id)
        tx = _make_balance_transaction(
            tx_id="baltr_S2_NEW", context={"paymentId": payment_id}
        )
        result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "already_processed")
        self.assertEqual(result["bank_transaction"], bt.name)
        self.assertIn(payment_id, result["message"])

    def test_strategy3_existing_by_transaction_id_field(self):
        """The unique transaction_id field is also consulted (payment_id priority)."""
        payment_id = "tr_S3_PAY"
        # No matching reference_number, but the transaction_id field carries payment_id.
        bt = self._make_bank_transaction(
            reference_number="some-other-ref-s3", transaction_id=payment_id
        )
        tx = _make_balance_transaction(
            tx_id="baltr_S3_NEW", context={"payment_id": payment_id}
        )
        result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "already_processed")
        self.assertEqual(result["bank_transaction"], bt.name)
        self.assertIn("transaction_id field", result["message"])

    def test_config_error_returns_error_status(self):
        """With Mollie GL config unavailable, a brand-new tx returns a config error
        and creates NO Bank Transaction."""
        tx = _make_balance_transaction(tx_id="baltr_CFGERR", context={})
        with patch(
            "verenigingen.verenigingen_payments.services.bank_transaction_creator."
            "BankTransactionCreator.get_mollie_bank_account_config",
            return_value={"error": "Configuration validation failed: clearing account not set"},
        ):
            result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "error")
        self.assertIn("Configuration", result["error"])
        self.assertFalse(frappe.db.exists("Bank Transaction", {"reference_number": "baltr_CFGERR"}))


class TestProcessSingleTransactionSuccess(EnhancedTestCase):
    """Success path: a real Bank Transaction is created with the right
    amount/direction/reference. Points the config boundary at a real Bank Account.
    """

    def setUp(self):
        super().setUp()
        self.processor = BalanceTransactionProcessor()
        self.processor.balances_client = _FakeBalancesClient()
        self.company = frappe.get_list("Company", limit=1)[0].name
        self.bank_account = self._ensure_bank_account()
        self._config = {"bank_account": self.bank_account, "company": self.company}
        self._cleanup_bank_transactions()

    def tearDown(self):
        self._cleanup_bank_transactions()
        super().tearDown()

    def _ensure_bank_account(self):
        from verenigingen.verenigingen_payments.utils.bank_utils import get_or_create_unknown_bank

        bank = get_or_create_unknown_bank()
        iban = "NL44RABO0123456789"
        # Own row keyed on its own autoname (account_name + bank; `uid` is per-test), not
        # on the IBAN: any other suite's Bank Account carrying this IBAN used to be
        # adopted, with its own company/bank (#875, #308).
        account_name = f"BalTx Test Account {self.uid}"
        existing = frappe.db.get_value("Bank Account", {"account_name": account_name, "bank": bank}, "name")
        if existing:
            return existing
        ba = frappe.new_doc("Bank Account")
        ba.account_name = account_name
        ba.bank = bank
        ba.company = self.company
        ba.bank_account_no = iban
        ba.iban = iban
        ba.insert(ignore_permissions=True)
        self.created_records.append(("Bank Account", ba.name))
        return ba.name

    def _cleanup_bank_transactions(self):
        """The creator's secure-operation audit logger commits, so BTs survive
        rollback; scrub ours so counts stay deterministic across tests."""
        for bt in frappe.get_all(
            "Bank Transaction", filters={"bank_account": self.bank_account}, fields=["name"]
        ):
            doc = frappe.get_doc("Bank Transaction", bt.name)
            if doc.docstatus == 1:
                doc.cancel()
            doc.delete(ignore_permissions=True)
        frappe.db.commit()

    def _config_patch(self):
        return patch(
            "verenigingen.verenigingen_payments.services.bank_transaction_creator."
            "BankTransactionCreator.get_mollie_bank_account_config",
            return_value=dict(self._config),
        )

    def test_ensure_bank_account_owns_its_row_not_any_row_with_its_iban(self):
        """A foreign Bank Account (other bank, other name) carrying the same IBAN must not
        be adopted (#875); a second call returns the row this helper created."""
        foreign_bank = f"Foreign Bank {self.uid}"
        frappe.get_doc({"doctype": "Bank", "bank_name": foreign_bank}).insert(ignore_permissions=True)
        self.created_records.append(("Bank", foreign_bank))
        foreign = frappe.get_doc(
            {
                "doctype": "Bank Account",
                "account_name": f"Foreign IBAN Holder {self.uid}",
                "bank": foreign_bank,
                "bank_account_no": "NL44RABO0123456789",
                "iban": "NL44RABO0123456789",
            }
        ).insert(ignore_permissions=True)
        self.created_records.append(("Bank Account", foreign.name))

        # setUp built ours BEFORE the foreign row existed; build again with it present.
        owned = self.bank_account
        self.assertNotEqual(owned, foreign.name)
        self.assertEqual(self._ensure_bank_account(), owned)
        self.assertEqual(
            frappe.db.count("Bank Account", {"account_name": f"BalTx Test Account {self.uid}"}), 1
        )

    def test_regular_payment_records_gross_amount_as_deposit(self):
        """A non-settlement payment records the GROSS (initial) amount as a deposit.

        initial=12.00 (gross), result=11.65 (net after per-payment fee). For a
        regular payment the BT is recorded at the gross 12.00, not the net.
        """
        ref = "baltr_OK_PAY"
        tx = _make_balance_transaction(
            tx_id=ref,
            tx_type="payment",
            initial_value="12.00",
            result_value="11.65",
            context={"paymentId": "tr_OKPAY", "paymentDescription": "Member dues"},
        )
        with self._config_patch():
            result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "success", result.get("error"))
        bt = frappe.get_doc("Bank Transaction", result["bank_transaction"])
        # Gross amount recorded, deposit direction (positive initial).
        self.assertEqual(float(bt.deposit), 12.00)
        self.assertEqual(float(bt.withdrawal), 0.0)
        # Payment transactions key off payment_id for cross-API idempotency.
        self.assertEqual(bt.reference_number, "tr_OKPAY")
        self.assertEqual(bt.transaction_id, "tr_OKPAY")
        self.assertEqual(result["amount"], 12.00)

    def test_settlement_records_net_amount_after_fees(self):
        """A settlement (settlementId in context) records the NET (result) amount,
        because that's what actually hits the real bank account, and surfaces fees.

        initial=100.00 gross, result=97.00 net, deductions total -3.00.
        """
        ref = "baltr_OK_SET"
        tx = _make_balance_transaction(
            tx_id=ref,
            tx_type="settlement",
            initial_value="100.00",
            result_value="97.00",
            context={"settlementId": "stl_OK999"},
            deductions=[{"amount": {"value": "-3.00", "currency": "EUR"}}],
        )
        with self._config_patch():
            result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "success", result.get("error"))
        bt = frappe.get_doc("Bank Transaction", result["bank_transaction"])
        # NET amount recorded (97.00), not gross (100.00).
        self.assertEqual(float(bt.deposit), 97.00)
        self.assertEqual(result["amount"], 97.00)
        # Settlement keys off settlement_id.
        self.assertEqual(bt.reference_number, "stl_OK999")
        self.assertEqual(bt.transaction_id, "stl_OK999")
        # Fees surfaced for settlements.
        self.assertEqual(result["fees"], -3.00)
        self.assertIn("Fees: EUR 3.00", bt.description)

    def test_negative_initial_payment_records_as_withdrawal(self):
        """A regular payment with a negative gross amount (e.g. refund/chargeback)
        is recorded as a withdrawal."""
        ref = "baltr_OK_NEG"
        tx = _make_balance_transaction(
            tx_id=ref,
            tx_type="refund",
            initial_value="-8.00",
            result_value="-8.00",
            context={"paymentId": "tr_NEG"},
        )
        with self._config_patch():
            result = self.processor._process_single_transaction(tx)
        self.assertEqual(result["status"], "success", result.get("error"))
        bt = frappe.get_doc("Bank Transaction", result["bank_transaction"])
        self.assertEqual(float(bt.withdrawal), 8.00)
        self.assertEqual(float(bt.deposit), 0.0)


class TestReversalBalanceTransactionKeyedByOwnIdentity4009(EnhancedTestCase):
    """A refund / chargeback balance transaction is keyed by ITS OWN identity (#4009, Q28-04).

    It used to be keyed by ``context.paymentId`` like a payment, so a refund of a payment that
    already had a Bank Transaction was skipped as ``already_processed`` and no withdrawal was
    booked. Everything runs through ``_process_single_transaction`` against a real Bank Account;
    only the Mollie bank-account CONFIG seam is pinned (this site has no Mollie settings) and
    the balance transactions are fabricated model objects (no Mollie HTTP).
    """

    def setUp(self):
        super().setUp()
        self.processor = BalanceTransactionProcessor()
        self.processor.balances_client = _FakeBalancesClient()
        self._mollie = pin_mollie_bank_account(self)
        self.payment_id = f"tr_{frappe.generate_hash(length=10)}"
        self.refund_id = f"re_{frappe.generate_hash(length=10)}"

    def _balance_id(self):
        return f"baltr_{frappe.generate_hash(length=10)}"

    def _book_baltr_4009(self, tx_type, amount, context):
        tx = _make_balance_transaction(
            tx_id=self._balance_id(), tx_type=tx_type, initial_value=amount, result_value=amount,
            context=context,
        )
        result = self.processor._process_single_transaction(tx)
        if result.get("bank_transaction"):
            self._track_test_document("Bank Transaction", result["bank_transaction"])
        return result

    def _book_payment_baltr_4009(self):
        return self._book_baltr_4009("payment", "12.00", {"paymentId": self.payment_id})

    def _bt(self, result):
        return frappe.db.get_value(
            "Bank Transaction", result["bank_transaction"],
            ["deposit", "withdrawal", "reference_number", "transaction_id"], as_dict=True,
        )

    def _live_rows(self, reference):
        return frappe.get_all(
            "Bank Transaction",
            filters={"reference_number": reference, "docstatus": ["!=", 2],
                     "bank_account": self._mollie["bank_account"]},
            pluck="name",
        )

    def test_refund_of_an_already_booked_payment_books_a_withdrawal(self):
        payment = self._book_payment_baltr_4009()
        self.assertEqual(payment["status"], "success", payment.get("error"))

        refund = self._book_baltr_4009("refund", "-8.00", {"paymentId": self.payment_id, "refundId": self.refund_id})

        self.assertEqual(refund["status"], "success", refund.get("message") or refund.get("error"))
        self.assertNotEqual(refund["bank_transaction"], payment["bank_transaction"])
        row = self._bt(refund)
        self.assertEqual(float(row.withdrawal), 8.00)
        self.assertEqual(float(row.deposit), 0.0)
        # Same key the webhook reversal path writes, so the two routes agree on one row.
        key = build_reversal_key(self.payment_id, "refund", self.refund_id)
        self.assertEqual(row.reference_number, key)
        self.assertEqual(row.transaction_id, key)
        # The DB unique key (#1267) only applies to rows the writer marks system-issued.
        self.assertEqual(
            frappe.db.get_value("Bank Transaction", refund["bank_transaction"], SYSTEM_ISSUED_FIELDNAME), 1
        )
        # The payment's own row is untouched.
        self.assertEqual(self._bt(payment).reference_number, self.payment_id)
        self.assertEqual(float(self._bt(payment).deposit), 12.00)

    def test_payment_imported_after_its_refund_is_not_dropped(self):
        refund = self._book_baltr_4009("refund", "-8.00", {"paymentId": self.payment_id, "refundId": self.refund_id})
        self.assertEqual(refund["status"], "success", refund.get("message") or refund.get("error"))

        payment = self._book_payment_baltr_4009()

        self.assertEqual(payment["status"], "success", payment.get("message") or payment.get("error"))
        self.assertEqual(float(self._bt(payment).deposit), 12.00)

    def test_the_same_refund_imported_twice_books_once(self):
        context = {"paymentId": self.payment_id, "refundId": self.refund_id}
        tx = _make_balance_transaction(
            tx_id=self._balance_id(), tx_type="refund", initial_value="-8.00", result_value="-8.00",
            context=context,
        )
        first = self.processor._process_single_transaction(tx)
        self._track_test_document("Bank Transaction", first["bank_transaction"])
        again = self.processor._process_single_transaction(tx)

        self.assertEqual(first["status"], "success", first.get("error"))
        self.assertEqual(again["status"], "already_processed")
        self.assertEqual(again["bank_transaction"], first["bank_transaction"])
        key = build_reversal_key(self.payment_id, "refund", self.refund_id)
        self.assertEqual(len(self._live_rows(key)), 1)

    def test_two_partial_refunds_of_one_payment_book_two_withdrawals(self):
        self._book_payment_baltr_4009()
        other_refund_id = f"re_{frappe.generate_hash(length=10)}"
        first = self._book_baltr_4009("refund", "-3.00", {"paymentId": self.payment_id, "refundId": self.refund_id})
        second = self._book_baltr_4009("refund", "-4.00", {"paymentId": self.payment_id, "refundId": other_refund_id})

        self.assertEqual(first["status"], "success", first.get("message") or first.get("error"))
        self.assertEqual(second["status"], "success", second.get("message") or second.get("error"))
        self.assertEqual(
            sorted(float(self._bt(r).withdrawal) for r in (first, second)), [3.00, 4.00]
        )

    def test_a_refund_the_webhook_already_booked_is_not_booked_again(self):
        # The webhook reversal path writes reference_number = build_reversal_key(...). Seed that
        # row through the real creator, then import the same refund as a balance transaction.
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            get_bank_transaction_creator,
        )

        key = build_reversal_key(self.payment_id, "refund", self.refund_id)
        webhook_bt = get_bank_transaction_creator().create_from_dict(
            transaction_data={
                "date": frappe.utils.today(), "amount": -8.0, "currency": "EUR",
                "reference_number": key, "description": "webhook-booked refund",
            },
            bank_account=self._mollie["bank_account"],
            company=self._mollie["company"],
        )
        self._track_test_document("Bank Transaction", webhook_bt)

        refund = self._book_baltr_4009("refund", "-8.00", {"paymentId": self.payment_id, "refundId": self.refund_id})

        self.assertEqual(refund["status"], "already_processed")
        self.assertEqual(refund["bank_transaction"], webhook_bt)

    def test_snake_case_context_produces_the_same_key_and_books_once(self):
        # The processor accepts snake_case payment_id; the own id must be read in both spellings.
        self._book_payment_baltr_4009()
        context = {"payment_id": self.payment_id, "refund_id": self.refund_id}
        first = self._book_baltr_4009("refund", "-8.00", context)
        again = self._book_baltr_4009("refund", "-8.00", context)

        self.assertEqual(first["status"], "success", first.get("message") or first.get("error"))
        self.assertEqual(
            self._bt(first).reference_number,
            build_reversal_key(self.payment_id, "refund", self.refund_id),
        )
        self.assertEqual(again["status"], "already_processed")

    def test_chargeback_of_an_already_booked_payment_books_a_withdrawal(self):
        self._book_payment_baltr_4009()
        chargeback_id = f"chb_{frappe.generate_hash(length=10)}"

        result = self._book_baltr_4009(
            "chargeback", "-12.00", {"paymentId": self.payment_id, "chargebackId": chargeback_id}
        )

        self.assertEqual(result["status"], "success", result.get("message") or result.get("error"))
        row = self._bt(result)
        self.assertEqual(float(row.withdrawal), 12.00)
        self.assertEqual(row.reference_number, build_reversal_key(self.payment_id, "chargeback", chargeback_id))

    def test_chargeback_reversal_books_a_deposit_under_the_webhook_counter_key(self):
        self._book_payment_baltr_4009()
        chargeback_id = f"chb_{frappe.generate_hash(length=10)}"
        self._book_baltr_4009("chargeback", "-12.00", {"paymentId": self.payment_id, "chargebackId": chargeback_id})

        result = self._book_baltr_4009(
            "chargeback-reversal", "12.00", {"paymentId": self.payment_id, "chargebackId": chargeback_id}
        )

        self.assertEqual(result["status"], "success", result.get("message") or result.get("error"))
        row = self._bt(result)
        self.assertEqual(float(row.deposit), 12.00)
        self.assertEqual(
            row.reference_number,
            build_reversal_key(self.payment_id, "chargeback", f"{chargeback_id}_reversed"),
        )

    def test_a_refund_without_its_own_id_is_keyed_by_the_balance_transaction(self):
        self._book_payment_baltr_4009()
        balance_id = self._balance_id()
        tx = _make_balance_transaction(
            tx_id=balance_id, tx_type="refund", initial_value="-8.00", result_value="-8.00",
            context={"paymentId": self.payment_id},
        )
        result = self.processor._process_single_transaction(tx)
        self._track_test_document("Bank Transaction", result.get("bank_transaction"))

        self.assertEqual(result["status"], "success", result.get("message") or result.get("error"))
        self.assertEqual(
            self._bt(result).reference_number, build_reversal_key(self.payment_id, "refund", balance_id)
        )

    def test_control_a_second_payment_balance_transaction_is_still_swallowed(self):
        # The payment key is the cross-API idempotency contract with DuesPaymentProcessor: only
        # refund/chargeback leave it. A repeat payment (new balance tx id, same paymentId) must
        # still be 'already_processed', or every payment would book twice.
        first = self._book_payment_baltr_4009()
        again = self._book_payment_baltr_4009()

        self.assertEqual(first["status"], "success", first.get("error"))
        self.assertEqual(again["status"], "already_processed")
        self.assertEqual(again["bank_transaction"], first["bank_transaction"])
        self.assertEqual(len(self._live_rows(self.payment_id)), 1)


class TestProcessBalanceTransactionsAggregation(EnhancedTestCase):
    """process_balance_transactions: aggregate counts and outer error branch.

    Uses the injected fake client (external seam). The 'processed' branch needs
    Mollie GL config which the bare test site lacks, so we drive a MIXED batch of
    already-processed (real BT exists) + error (config missing) transactions and
    assert the aggregation, then a separate client-failure case.
    """

    def setUp(self):
        super().setUp()
        self.processor = BalanceTransactionProcessor()
        self._mollie = pin_mollie_bank_account(self)

    def _make_bank_transaction(self, reference_number):
        bt = frappe.new_doc("Bank Transaction")
        bt.bank_account = self._mollie["bank_account"]
        bt.company = self._mollie["company"]
        bt.date = frappe.utils.today()
        bt.deposit = 5.0
        bt.withdrawal = 0.0
        bt.currency = "EUR"
        bt.reference_number = reference_number
        bt.transaction_id = reference_number
        bt.description = "Pre-existing"
        bt.insert(ignore_permissions=True)
        self._track_test_document("Bank Transaction", bt.name)
        return bt

    def test_aggregates_already_processed_and_errors(self):
        existing_ref = "baltr_AGG_DUP"
        self._make_bank_transaction(existing_ref)
        already = _make_balance_transaction(tx_id=existing_ref, context={})
        new_err = _make_balance_transaction(tx_id="baltr_AGG_NEW", context={})

        self.processor.balances_client = _FakeBalancesClient(transactions=[already, new_err])
        # The new transaction fails at creation. (A config error would now fail BOTH
        # transactions: the idempotency check needs the Mollie account to scope to, #2620.)
        with patch(
            "verenigingen.verenigingen_payments.services.bank_transaction_creator."
            "BankTransactionCreator.create",
            return_value=None,
        ):
            result = self.processor.process_balance_transactions(balance_id="bal_X", limit=10)

        self.assertEqual(result["total_transactions"], 2)
        self.assertEqual(result["already_processed"], 1)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["processed"], 0)
        self.assertEqual(len(result["results"]), 2)
        # The fake client received our balance_id.
        self.assertEqual(self.processor.balances_client.list_calls[0]["balance_id"], "bal_X")

    def test_empty_list_returns_clean_zero_counts(self):
        self.processor.balances_client = _FakeBalancesClient(transactions=[])
        result = self.processor.process_balance_transactions(balance_id="bal_EMPTY", limit=10)
        self.assertEqual(result["total_transactions"], 0)
        self.assertEqual(result["processed"], 0)
        self.assertEqual(result["already_processed"], 0)
        self.assertEqual(result["errors"], 0)
        self.assertNotIn("error", result)

    def test_client_failure_is_captured_in_outer_error(self):
        """If the Mollie client raises, the outer try/except records a top-level
        error and returns the zero-count skeleton (does not propagate)."""
        self.processor.balances_client = _FakeBalancesClient(
            raise_on_list=RuntimeError("mollie unreachable")
        )
        # The processor logs the client failure via frappe.log_error before
        # surfacing it as a structured top-level error (not raised). Register that
        # expected Error Log title so the automatic tearDown check ignores it.
        self.expectErrorLog("Balance Transaction Processing Error")
        result = self.processor.process_balance_transactions(balance_id="bal_FAIL", limit=10)
        self.assertEqual(result["total_transactions"], 0)
        self.assertEqual(result["processed"], 0)
        self.assertIn("error", result)
        self.assertIn("mollie unreachable", result["error"])


class TestOtherPaymentIdBalanceTypesKeyedByOwnIdentity4009b(TestReversalBalanceTransactionKeyedByOwnIdentity4009):
    """Every other balance type that carries a paymentId is its OWN Bank Transaction (#4009, ruling 2).

    Only a payment (and the capture/split types that are the payment's own inflow) is keyed by
    ``paymentId``. A failed-payment, unauthorized-direct-debit, returned-refund, fee, ... shares
    the payment's id but is a separate money movement, so it used to be swallowed as
    ``already_processed`` once the payment was booked. Inherits the helpers (not the tests).
    """

    # (type, signed amount, own-id context field or None -> falls back to the balance tx id)
    MONEY_MOVING = [
        ("failed-payment", "-12.00", None),
        ("unauthorized-direct-debit", "-12.00", None),
        ("returned-refund", "8.00", "refundId"),
        ("refund-compensation", "0.25", "refundId"),
        ("returned-refund-compensation", "-0.25", "refundId"),
        ("chargeback-compensation", "-15.00", "chargebackId"),
        ("reversed-chargeback-compensation", "15.00", "chargebackId"),
    ]

    # Maintainer ruling 2026-12-09: fees are booked only by the settlement's fee entry.
    FEE_TYPES = [
        "payment-fee", "failed-payment-fee", "payment-commission", "capture-commission",
        "reimbursement-fee", "application-fee",
    ]

    # Inherited tests are re-collected on this subclass; the base class owns them.
    for _name in [n for n in dir(TestReversalBalanceTransactionKeyedByOwnIdentity4009) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def _book_typed(self, tx_type, amount, id_field):
        balance_id = self._balance_id()
        context = {"paymentId": self.payment_id}
        own_id = balance_id
        if id_field:
            own_id = f"{'re' if id_field == 'refundId' else 'chb'}_{frappe.generate_hash(length=10)}"
            context[id_field] = own_id
        tx = _make_balance_transaction(
            tx_id=balance_id, tx_type=tx_type, initial_value=amount, result_value=amount, context=context
        )
        result = self.processor._process_single_transaction(tx)
        if result.get("bank_transaction"):
            self._track_test_document("Bank Transaction", result["bank_transaction"])
        return result, own_id

    def test_each_money_moving_type_books_its_own_row_with_the_right_sign(self):
        payment = self._book_payment_baltr_4009()
        self.assertEqual(payment["status"], "success", payment.get("error"))
        for tx_type, amount, id_field in self.MONEY_MOVING:
            with self.subTest(tx_type=tx_type):
                result, own_id = self._book_typed(tx_type, amount, id_field)
                self.assertEqual(result["status"], "success", result.get("message") or result.get("error"))
                self.assertNotEqual(result["bank_transaction"], payment["bank_transaction"])
                row = self._bt(result)
                self.assertEqual(float(row.deposit), max(float(amount), 0.0))
                self.assertEqual(float(row.withdrawal), max(-float(amount), 0.0))
                self.assertEqual(
                    row.reference_number, build_reversal_key(self.payment_id, tx_type, own_id)
                )
        # The payment's own row is untouched by all of them.
        self.assertEqual(self._bt(payment).reference_number, self.payment_id)

    def test_the_same_failed_payment_imported_twice_books_once(self):
        self._book_payment_baltr_4009()
        tx = _make_balance_transaction(
            tx_id=self._balance_id(), tx_type="failed-payment", initial_value="-12.00",
            result_value="-12.00", context={"paymentId": self.payment_id},
        )
        first = self.processor._process_single_transaction(tx)
        self._track_test_document("Bank Transaction", first["bank_transaction"])
        again = self.processor._process_single_transaction(tx)

        self.assertEqual(first["status"], "success", first.get("message") or first.get("error"))
        self.assertEqual(again["status"], "already_processed")
        self.assertEqual(again["bank_transaction"], first["bank_transaction"])

    def test_returned_refund_does_not_collide_with_the_refund_it_returns(self):
        # Same paymentId AND same refundId, different type: two distinct movements.
        self._book_payment_baltr_4009()
        refund = self._book_baltr_4009("refund", "-8.00", {"paymentId": self.payment_id, "refundId": self.refund_id})
        returned = self._book_baltr_4009(
            "returned-refund", "8.00", {"paymentId": self.payment_id, "refundId": self.refund_id}
        )

        self.assertEqual(refund["status"], "success", refund.get("message") or refund.get("error"))
        self.assertEqual(returned["status"], "success", returned.get("message") or returned.get("error"))
        self.assertNotEqual(refund["bank_transaction"], returned["bank_transaction"])
        self.assertEqual(float(self._bt(returned).deposit), 8.00)

    def test_control_refund_still_uses_the_refund_key(self):
        self._book_payment_baltr_4009()
        refund = self._book_baltr_4009("refund", "-8.00", {"paymentId": self.payment_id, "refundId": self.refund_id})
        self.assertEqual(
            self._bt(refund).reference_number, build_reversal_key(self.payment_id, "refund", self.refund_id)
        )

    def test_control_payment_keyed_types_stay_keyed_by_the_payment(self):
        # capture / split-payment are the payment's own inflow, not a separate reversal: a repeat
        # of one for the same paymentId is still swallowed (unchanged behaviour, see PR body).
        for tx_type in ("capture", "split-payment"):
            with self.subTest(tx_type=tx_type):
                self.payment_id = f"tr_{frappe.generate_hash(length=10)}"
                first = self._book_baltr_4009(tx_type, "12.00", {"paymentId": self.payment_id})
                again = self._book_baltr_4009(tx_type, "12.00", {"paymentId": self.payment_id})
                self.assertEqual(first["status"], "success", first.get("message") or first.get("error"))
                self.assertEqual(self._bt(first).reference_number, self.payment_id)
                self.assertEqual(again["status"], "already_processed")

    PAYMENT_ID_LESS_FEE_TYPES = [
        "managed-fee", "returned-managed-fee", "balance-charge-fee", "bank-charged-failure-fee",
        "fee-prepayment", "platform-connected-organizations-fee",
    ]

    def _fee_rows(self):
        return frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": self._mollie["bank_account"], "docstatus": ["!=", 2],
                     "reference_number": ["like", f"%{self.payment_id}%"]},
            pluck="name",
        )

    def test_fee_and_commission_types_book_nothing_even_after_the_payment(self):
        payment = self._book_payment_baltr_4009()
        self.assertEqual(payment["status"], "success", payment.get("error"))
        for tx_type in self.FEE_TYPES:
            with self.subTest(tx_type=tx_type):
                result, _own_id = self._book_typed(tx_type, "-0.30", None)
                self.assertEqual(result["status"], "skipped_fee")
                self.assertFalse(result["bank_transaction"])
        self.assertEqual(self._fee_rows(), [payment["bank_transaction"]])
        # Control: a non-fee type of the same payment is still booked.
        failed, _own_id = self._book_typed("failed-payment", "-12.00", None)
        self.assertEqual(failed["status"], "success", failed.get("message") or failed.get("error"))

    def test_fee_on_an_unbooked_payment_books_nothing_and_the_payment_still_books(self):
        # Mollie lists newest-first and a fee shares its payment's timestamp, so the fee can arrive first.
        fee, _ = self._book_typed("payment-fee", "-0.30", None)
        second_fee, _ = self._book_typed("failed-payment-fee", "-0.30", None)
        self.assertEqual(fee["status"], "skipped_fee")
        self.assertEqual(second_fee["status"], "skipped_fee")
        self.assertEqual(self._fee_rows(), [])

        payment = self._book_payment_baltr_4009()

        self.assertEqual(payment["status"], "success", payment.get("message") or payment.get("error"))
        self.assertEqual(float(self._bt(payment).deposit), 12.00)

    def test_payment_id_less_fee_types_book_nothing(self):
        for tx_type in self.PAYMENT_ID_LESS_FEE_TYPES:
            with self.subTest(tx_type=tx_type):
                tx = _make_balance_transaction(
                    tx_id=self._balance_id(), tx_type=tx_type, initial_value="-2.00", result_value="-2.00",
                    context={},
                )
                result = self.processor._process_single_transaction(tx)
                self.assertEqual(result["status"], "skipped_fee")
                self.assertFalse(frappe.db.exists("Bank Transaction", {"reference_number": tx.id}))

    def test_zero_amount_books_nothing(self):
        for tx_type, context in (("payment", {"paymentId": self.payment_id}), ("balance-correction", {})):
            with self.subTest(tx_type=tx_type):
                tx = _make_balance_transaction(
                    tx_id=self._balance_id(), tx_type=tx_type, initial_value="0.00", result_value="0.00",
                    context=context,
                )
                result = self.processor._process_single_transaction(tx)
                self.assertEqual(result["status"], "skipped_zero_amount")
                self.assertFalse(result["bank_transaction"])
        self.assertEqual(self._fee_rows(), [])

    def test_skipped_rows_are_counted_in_the_aggregation(self):
        txs = [
            _make_balance_transaction(tx_id=self._balance_id(), tx_type="payment-fee",
                                      initial_value="-0.30", result_value="-0.30",
                                      context={"paymentId": self.payment_id}),
            _make_balance_transaction(tx_id=self._balance_id(), tx_type="balance-correction",
                                      initial_value="0.00", result_value="0.00"),
        ]
        self.processor.balances_client = _FakeBalancesClient(transactions=txs)
        out = self.processor.process_balance_transactions(balance_id="bal_x")
        self.assertEqual((out["skipped"], out["processed"], out["errors"]), (2, 0, 0))


class TestMissingOrUnparseableAmountIsRefusedNotZero4212(EnhancedTestCase):
    """A missing / unparseable ``initialAmount`` is an ERROR, never a skipped zero (#4212).

    Maintainer ruling 2026-12-11 (#4224): a Mollie payment with a missing amount is refused.
    Real processor, real Bank Account (only the Mollie config seam is pinned); the payloads are
    fabricated API-shaped dicts, which is where the fault is injected (the amount key is removed
    or garbled in the payload, exactly as a changed Mollie response would arrive).
    """

    ERROR_TITLE = "Balance Transaction Amount Invalid"

    def setUp(self):
        super().setUp()
        self.processor = BalanceTransactionProcessor()
        self.processor.balances_client = _FakeBalancesClient()
        self._mollie = pin_mollie_bank_account(self)
        self.pay_id_4212 = f"tr_{frappe.generate_hash(length=10)}"

    def _payload_4212(self, tx_type="payment", context=None, **overrides):
        data = {
            "resource": "balance_transaction",
            "id": f"baltr_{frappe.generate_hash(length=10)}",
            "type": tx_type,
            "initialAmount": {"value": "10.00", "currency": "EUR"},
            "resultAmount": {"value": "9.71", "currency": "EUR"},
            "createdAt": "2024-06-01T10:00:00+00:00",
            "context": context if context is not None else {"paymentId": self.pay_id_4212},
        }
        for key, value in overrides.items():
            if value is _GONE_4212:
                data.pop(key, None)
            else:
                data[key] = value
        return data

    def _bt_rows_4212(self):
        return frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": self._mollie["bank_account"], "docstatus": ["!=", 2],
                     "reference_number": ["like", f"%{self.pay_id_4212}%"]},
            pluck="name",
        )

    def _error_log_rows_4212(self, tx_id):
        return frappe.get_all(
            "Error Log", filters={"method": self.ERROR_TITLE, "error": ["like", f"%{tx_id}%"]}, pluck="name"
        )

    def _assert_refused_4212(self, data):
        self.expectErrorLog(self.ERROR_TITLE)
        result = self.processor._process_single_transaction(BalanceTransaction(data))
        self.assertEqual(result["status"], "error", result)
        self.assertFalse(result.get("bank_transaction"))
        self.assertEqual(self._bt_rows_4212(), [])
        self.assertEqual(len(self._error_log_rows_4212(data["id"])), 1)

    def test_missing_initial_amount_is_an_error_not_a_skipped_zero(self):
        self._assert_refused_4212(self._payload_4212(initialAmount=_GONE_4212))

    def test_unparseable_initial_amount_is_an_error_not_a_skipped_zero(self):
        for bad in ("abc", "", "NaN", "Infinity", None, 10):
            with self.subTest(value=bad):
                self._assert_refused_4212(
                    self._payload_4212(initialAmount={"value": bad, "currency": "EUR"})
                )

    def test_the_same_bad_transaction_retried_writes_one_error_log_row(self):
        data = self._payload_4212(initialAmount=_GONE_4212)
        self.expectErrorLog(self.ERROR_TITLE)
        for run in (1, 2):
            result = self.processor._process_single_transaction(BalanceTransaction(data))
            # Still refused and unprocessed on every run; only the Error Log row is deduplicated.
            self.assertEqual(result["status"], "error", f"run {run}: {result}")
            self.assertEqual(self._bt_rows_4212(), [])
        self.assertEqual(len(self._error_log_rows_4212(data["id"])), 1)

    def test_different_bad_transactions_each_get_their_own_error_log_row(self):
        # The LONGER id is logged first and the first id is its prefix: a loose LIKE would fold them.
        first = self._payload_4212(initialAmount=_GONE_4212)
        second = self._payload_4212(initialAmount=_GONE_4212, id=first["id"] + "9")
        self.expectErrorLog(self.ERROR_TITLE)
        for data in (second, first):
            self.processor._process_single_transaction(BalanceTransaction(data))
        self.assertEqual(len(self._error_log_rows_4212(first["id"] + " ")), 1)
        self.assertEqual(len(self._error_log_rows_4212(second["id"])), 1)

    def test_missing_result_amount_on_a_settlement_is_an_error(self):
        data = self._payload_4212(
            tx_type="outgoing-transfer", context={"settlementId": f"stl_{frappe.generate_hash(length=8)}"},
            resultAmount=_GONE_4212,
        )
        self.expectErrorLog(self.ERROR_TITLE)
        result = self.processor._process_single_transaction(BalanceTransaction(data))
        self.assertEqual(result["status"], "error", result)
        self.assertFalse(result.get("bank_transaction"))

    def test_aggregation_counts_it_as_an_error_and_not_as_skipped(self):
        data = self._payload_4212(initialAmount=_GONE_4212)
        self.expectErrorLog(self.ERROR_TITLE)
        self.processor.balances_client = _FakeBalancesClient(transactions=[BalanceTransaction(data)])
        out = self.processor.process_balance_transactions(balance_id="bal_x")
        self.assertEqual((out["errors"], out["skipped"], out["processed"]), (1, 0, 0))

    def test_missing_result_amount_on_a_plain_payment_still_books_the_gross_amount(self):
        # Control: only the amount that is BOOKED is strict; resultAmount just feeds the description.
        data = self._payload_4212(resultAmount=_GONE_4212)
        result = self.processor._process_single_transaction(BalanceTransaction(data))
        self.assertEqual(result["status"], "success", result.get("error"))
        self._track_test_document("Bank Transaction", result["bank_transaction"])

    def test_present_zero_is_still_skipped_with_no_error_row(self):
        data = self._payload_4212(
            initialAmount={"value": "0.00", "currency": "EUR"},
            resultAmount={"value": "0.00", "currency": "EUR"},
        )
        result = self.processor._process_single_transaction(BalanceTransaction(data))
        self.assertEqual(result["status"], "skipped_zero_amount")
        self.assertEqual(self._error_log_rows_4212(data["id"]), [])

    def test_a_real_amount_still_books(self):
        data = self._payload_4212()
        result = self.processor._process_single_transaction(BalanceTransaction(data))
        self.assertEqual(result["status"], "success", result.get("error"))
        self._track_test_document("Bank Transaction", result["bank_transaction"])
        self.assertEqual(float(frappe.db.get_value("Bank Transaction", result["bank_transaction"], "deposit")), 10.0)


_GONE_4212 = object()
