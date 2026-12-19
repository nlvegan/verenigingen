"""#4460: a SUBMITTED Bank Transaction settled by the daily pool's Mollie-settlement branch must end
reconciled everywhere, not only carry the app's marker.

Real flow: ``reconcile_bank_transactions`` (the daily pool) -> ``match_mollie_settlement`` ->
``create_reconciliation`` -> the real ``process_mollie_settlement`` (Payment Entry through the
clearing account, payout leg, fee Journal Entry). The only stub is ``SettlementsClient``, the Mollie
HTTP boundary (both the settlement window listing and the settlement's payments). Mollie Settings
are provisioned coherently (clearing != bank) through ``provisioned_mollie_settings``.

Run:
    PYTHONPATH=<worktree> bench --site test_site_5 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_settled_submitted_bt_4460
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import flt, today

from verenigingen.tests.fixtures.mollie_account_fixtures import (
    ensure_bank_account_record,
    ensure_mollie_gl_accounts,
    provisioned_mollie_settings,
)
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr
from verenigingen.verenigingen_payments.utils import bank_transaction_status as bts

GROSS = 30.0
FEE = 2.5
PAYOUT = GROSS - FEE


class TestMollieSettledSubmittedBankTransaction4460(NoWorkerDispatch, BTRBase):
    def setUp(self):
        super().setUp()
        self.settlement_id = f"stl_4460_{frappe.generate_hash(length=6)}"
        self.reference = f"4460{frappe.generate_hash(length=6)}.2612.01".upper()

    stated_fee = True

    def _settlement(self):
        settlement = {
            "id": self.settlement_id,
            "reference": self.reference,
            "amount": {"value": f"{PAYOUT:.2f}"},
        }
        if self.stated_fee:
            settlement["periods"] = {"2026": {"12": {"costs": [{"amountNet": {"value": f"{FEE:.2f}"}}]}}}
        return settlement

    def _run_pool_with_settlement(self, accounts, payments):
        client = MagicMock()
        client.get_settlements_by_date_range.return_value = [self._settlement()]
        client.get_payments_for_settlement.return_value = payments
        with patch.object(btr, "SettlementsClient", return_value=client):
            return self.mgr.reconcile_bank_transactions(
                bank_account=accounts["bank_account_doc"], from_date=today(), to_date=today()
            )

    def _settled_bt(self, accounts, submit):
        it = self._make_member_with_invoice(first_name="S4460", grand_total=GROSS)
        bt = self._make_bank_transaction(
            deposit=PAYOUT,
            description=f"REF {self.reference} Mollie betalingen",
            date=today(),
            bank_account=accounts["bank_account_doc"],
            submit=submit,
        )
        payments = [
            {
                "id": f"tr_4460_{frappe.generate_hash(length=6)}",
                "metadata": {"invoice_id": it["invoice"].name},
                "amount": {"value": f"{GROSS:.2f}"},
            }
        ]
        return it, bt, payments

    def _summary(self):
        return btr.get_reconciliation_summary(from_date=today(), to_date=today())

    def _row(self, bt):
        return frappe.db.get_value(
            "Bank Transaction",
            bt.name,
            ["docstatus", "status", "allocated_amount", "unallocated_amount", bts.FIELD],
            as_dict=True,
        )

    def test_a_settled_submitted_row_is_reconciled_in_erpnext_and_in_the_summary(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            it, bt, payments = self._settled_bt(accounts, submit=True)
            self.assertEqual(bt.docstatus, 1)
            self._run_pool_with_settlement(accounts, payments)

            row = self._row(bt)
            payout = frappe.get_all(
                "Journal Entry",
                filters={
                    "custom_mollie_settlement_id": self.settlement_id,
                    "voucher_type": "Bank Entry",
                    "docstatus": 1,
                },
                pluck="name",
            )
            self.assertEqual(len(payout), 1, "premise: the real settlement booked its payout leg")
            self.assertEqual(row[bts.FIELD], "Mollie Settlement Processed")
            self.assertEqual(row.status, "Reconciled", msg=row)
            self.assertEqual(flt(row.allocated_amount), PAYOUT)
            summary = self._summary()
            self.assertEqual((summary["reconciled"], summary["unmatched"]), (1, 0))

    def test_a_settled_submitted_row_is_reconciled_when_clearing_is_the_bank_account(self):
        """Clearing == bank (veg11's configuration): no payout leg exists, so the gross Payment
        Entry (+30.00) and the fee Journal Entry (-2.50) are both linked and net to the deposit
        (maintainer ruling 2026-12-19, option A)."""
        base = ensure_mollie_gl_accounts(self._company)
        with provisioned_mollie_settings(
            company=self._company, commits=False, mollie_bank_account=base["clearing_account"]
        ) as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            it, bt, payments = self._settled_bt(accounts, submit=True)
            self.assertEqual(bt.docstatus, 1)
            self._run_pool_with_settlement(accounts, payments)

            row = self._row(bt)
            self.assertEqual(
                frappe.get_all(
                    "Journal Entry",
                    filters={"custom_mollie_settlement_id": self.settlement_id, "voucher_type": "Bank Entry"},
                ),
                [],
                "premise: this configuration has no payout leg",
            )
            linked = {
                (r.payment_document, r.payment_entry): flt(r.allocated_amount)
                for r in frappe.get_all(
                    "Bank Transaction Payments",
                    filters={"parent": bt.name},
                    fields=["payment_document", "payment_entry", "allocated_amount"],
                )
            }
            pe = frappe.get_all(
                "Payment Entry",
                filters={"custom_mollie_settlement_id": self.settlement_id, "docstatus": 1},
                pluck="name",
            )
            fee = frappe.get_all(
                "Journal Entry",
                filters={"custom_mollie_settlement_id": self.settlement_id, "docstatus": 1},
                pluck="name",
            )
            self.assertEqual((len(pe), len(fee)), (1, 1), "premise: gross PE and fee JE were booked")
            self.assertEqual(
                linked, {("Payment Entry", pe[0]): GROSS, ("Journal Entry", fee[0]): -FEE}, msg=linked
            )
            self.assertEqual(row[bts.FIELD], "Mollie Settlement Processed")
            self.assertEqual(row.status, "Reconciled", msg=row)
            self.assertEqual((flt(row.allocated_amount), flt(row.unallocated_amount)), (PAYOUT, 0.0))
            summary = self._summary()
            self.assertEqual((summary["reconciled"], summary["unmatched"]), (1, 0))

    def _single_account(self):
        base = ensure_mollie_gl_accounts(self._company)
        ctx = provisioned_mollie_settings(
            company=self._company, commits=False, mollie_bank_account=base["clearing_account"]
        )
        return base, ctx

    def _decline_comments(self, bt):
        return frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
            pluck="content",
        )

    def _links(self, bt):
        return frappe.get_all(
            "Bank Transaction Payments",
            filters={"parent": bt.name},
            fields=["payment_document", "payment_entry", "allocated_amount"],
        )

    def test_a_second_bank_transaction_for_the_same_settlement_takes_none_of_the_vouchers(self):
        """A re-imported bank line carrying the same settlement reference must not be linked to
        the vouchers the first line already holds (explicit non-zero allocations bypass ERPNext's
        own over-allocation check)."""
        base, ctx = self._single_account()
        with ctx as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            it, bt, payments = self._settled_bt(accounts, submit=True)
            self._run_pool_with_settlement(accounts, payments)
            self.assertEqual(self._row(bt).status, "Reconciled", "premise: BT1 holds the vouchers")

            bt2 = self._make_bank_transaction(
                deposit=PAYOUT,
                description=f"REF {self.reference} Mollie betalingen",
                date=today(),
                bank_account=accounts["bank_account_doc"],
                submit=True,
            )
            self._run_pool_with_settlement(accounts, payments)

            self.assertEqual(self._links(bt2), [])
            self.assertEqual(self._row(bt2).status, "Unreconciled")
            self.assertEqual(len(self._links(bt)), 2, "BT1 keeps its links")

    def test_a_webhook_booked_payment_entry_is_linked_with_the_fee_entry(self):
        """The payment was already booked by the webhook (the settlement skips it as a
        duplicate): its Payment Entry carries the payment id but not the settlement id."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        base, ctx = self._single_account()
        with ctx as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            it, bt, payments = self._settled_bt(accounts, submit=True)
            pe = get_payment_entry("Sales Invoice", it["invoice"].name, party_amount=GROSS)
            pe.paid_to = base["clearing_account"]
            pe.reference_no = payments[0]["id"]
            pe.reference_date = today()
            pe.custom_mollie_payment_id = payments[0]["id"]
            pe.insert()
            pe.submit()
            self._run_pool_with_settlement(accounts, payments)

            row = self._row(bt)
            fee = frappe.get_all(
                "Journal Entry", filters={"custom_mollie_settlement_id": self.settlement_id}, pluck="name"
            )
            self.assertEqual(len(fee), 1, "premise: the fee entry was booked by the settlement")
            self.assertEqual(
                {(r.payment_entry, flt(r.allocated_amount)) for r in self._links(bt)},
                {(pe.name, GROSS), (fee[0], -FEE)},
            )
            self.assertEqual((row.status, flt(row.unallocated_amount)), ("Reconciled", 0.0), msg=row)

    def test_nothing_is_linked_when_the_settlement_states_no_fee(self):
        """No fee entry: the gross Payment Entry alone (30.00) would over-allocate the 27.50
        deposit, and ERPNext would call that Reconciled."""
        self.stated_fee = False
        base, ctx = self._single_account()
        with ctx as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            it, bt, payments = self._settled_bt(accounts, submit=True)
            self._run_pool_with_settlement(accounts, payments)

            self.assertEqual(
                len(frappe.get_all("Payment Entry", filters={"custom_mollie_settlement_id": self.settlement_id})),
                1,
                "premise: the Payment Entry was booked",
            )
            self.assertEqual(self._links(bt), [])
            self.assertEqual(self._row(bt).status, "Unreconciled")
            self.assertTrue(any("do not net to the deposit" in c for c in self._decline_comments(bt)))

    def test_a_voucher_already_held_by_another_bank_transaction_is_not_linked_again(self):
        """A second settlement reporting the SAME payment (so it resolves to the Payment Entry
        BT1 already holds) plus its own fresh fee entry nets to the deposit too, so only the
        held-elsewhere check keeps BT2 from stealing the voucher."""
        base, ctx = self._single_account()
        with ctx as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            it, bt, payments = self._settled_bt(accounts, submit=True)
            self._run_pool_with_settlement(accounts, payments)
            self.assertEqual(self._row(bt).status, "Reconciled", "premise: BT1 holds the Payment Entry")

            self.settlement_id = f"stl_4460_{frappe.generate_hash(length=6)}"
            self.reference = f"4460{frappe.generate_hash(length=6)}.2612.02".upper()
            self.mgr._settlement_window_cache.clear()  # the manager caches the settlement window
            bt2 = self._make_bank_transaction(
                deposit=PAYOUT,
                description=f"REF {self.reference} Mollie betalingen",
                date=today(),
                bank_account=accounts["bank_account_doc"],
                submit=True,
            )
            self._run_pool_with_settlement(accounts, payments)

            self.assertEqual(
                len(frappe.get_all("Journal Entry", filters={"custom_mollie_settlement_id": self.settlement_id})),
                1,
                "premise: the second settlement booked its own fee entry (full path)",
            )
            self.assertEqual(self._links(bt2), [])
            self.assertEqual(self._row(bt2).status, "Unreconciled")
            self.assertTrue(any("another Bank Transaction" in c for c in self._decline_comments(bt2)))

    def _book_webhook_pe(self, invoice, payment_id, paid_to, amount=GROSS):
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        pe = get_payment_entry("Sales Invoice", invoice.name, party_amount=amount)
        pe.paid_to = paid_to
        pe.reference_no = payment_id
        pe.reference_date = today()
        pe.custom_mollie_payment_id = payment_id
        pe.insert()
        pe.submit()
        return pe

    def test_the_payment_entry_is_chosen_by_payment_id_not_by_amount(self):
        """Unrelated Payment Entries of the same amount (one booked before, one after the
        settlement's own) sit in the same account: only the payment id picks the right one,
        whichever order a by-amount lookup would return them in."""
        base, ctx = self._single_account()
        with ctx as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            clearing = base["clearing_account"]
            other_before = self._make_member_with_invoice(first_name="B4460a", grand_total=GROSS)
            it, bt, payments = self._settled_bt(accounts, submit=True)
            other_after = self._make_member_with_invoice(first_name="B4460b", grand_total=GROSS)
            before = self._book_webhook_pe(other_before["invoice"], "tr_other_before", clearing)
            own = self._book_webhook_pe(it["invoice"], payments[0]["id"], clearing)
            after = self._book_webhook_pe(other_after["invoice"], "tr_other_after", clearing)
            self._run_pool_with_settlement(accounts, payments)

            linked = {r.payment_entry for r in self._links(bt)}
            self.assertIn(own.name, linked)
            self.assertNotIn(before.name, linked)
            self.assertNotIn(after.name, linked)
            self.assertEqual(self._row(bt).status, "Reconciled")

    def test_a_payment_entry_booked_to_another_account_is_not_linked(self):
        """The settlement's payment was booked into a different account than the configured
        bank account, so it has no effect on the deposit's account: nothing is linked."""
        base, ctx = self._single_account()
        with ctx as accounts:
            accounts = {
                **accounts,
                "bank_account_doc": ensure_bank_account_record(self._company, base["clearing_account"]),
            }
            self.assertNotEqual(base["bank_account"], base["clearing_account"])
            it, bt, payments = self._settled_bt(accounts, submit=True)
            self._book_webhook_pe(it["invoice"], payments[0]["id"], base["bank_account"])
            self._run_pool_with_settlement(accounts, payments)

            self.assertEqual(self._links(bt), [])
            self.assertEqual(self._row(bt).status, "Unreconciled")
            self.assertTrue(any("no submitted Payment Entry" in c for c in self._decline_comments(bt)))
