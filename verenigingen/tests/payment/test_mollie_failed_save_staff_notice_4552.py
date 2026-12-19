"""#4552: a Mollie settlement run that posted its vouchers and then failed to save the Bank
Transaction stays terminal ("Reconciliation Failed") -- maintainer ruling 2026-12-19, NO automatic
retry -- and must tell staff what to link: a Comment on the Bank Transaction naming the posted
vouchers, plus one staff alert.

Real flow: ``reconcile_bank_transactions`` (the daily pool) -> ``create_reconciliation`` -> the real
``process_mollie_settlement`` (payment entry, payout leg, fee Journal Entry). Stubs: ``SettlementsClient``
(the Mollie HTTP boundary) and ``get_email_service`` (the outgoing-mail boundary; recipients resolve
against a real Email Configuration row and a real User).

Injected fault (stated, not a business-method mock): the cached Meta of the Bank Transaction field
``custom_processing_status`` is flipped to ``allow_on_submit = 0``, the real path #4460's review used
to make the submitted row's save raise after the vouchers were posted (see
``test_4369_4003_submitted_bank_transactions``). The terminal marker is a direct ``db_set``, so it still lands.

Run:
    PYTHONPATH=<worktree> bench --site test_site_5 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_failed_save_staff_notice_4552
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.field_state_faults import field_refused_after_submit
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.payment.test_sepa_literal_recipients import (
    _put_key_row,
    _restore_rows,
    _snapshot_rows,
)
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen_payments.utils import (
    bank_transaction_reconciliation as btr,
    bank_transaction_status as bts,
)

GROSS = 30.0
FEE = 2.5
PAYOUT = GROSS - FEE
ALERT_KEY_4552 = "payment_alert_reconciliation"
NOTICE_MARKER_4552 = "posted but NOT linked"
LIST_UNAVAILABLE_4552 = "payment list could not be read"


class TestMollieFailedSaveStaffNotice4552(NoWorkerDispatch, BTRBase):
    def setUp(self):
        super().setUp()
        rows = _snapshot_rows()
        self.addCleanup(_restore_rows, rows)
        self.finance_4552 = f"fm-4552-{frappe.generate_hash(length=6)}@example.org"
        self.create_test_user(self.finance_4552, roles=[Roles.FINANCIAL_MANAGER])
        _put_key_row(ALERT_KEY_4552, "Role-Based", recipient_roles=Roles.FINANCIAL_MANAGER)
        self.settlement_id = f"stl_4552_{frappe.generate_hash(length=6)}"
        self.reference = f"4552{frappe.generate_hash(length=6)}.2612.01".upper()

    def _settlement_4552(self):
        return {
            "id": self.settlement_id,
            "reference": self.reference,
            "amount": {"value": f"{PAYOUT:.2f}"},
            "periods": {"2026": {"12": {"costs": [{"amountNet": {"value": f"{FEE:.2f}"}}]}}},
        }

    def _fixture_4552(self, accounts):
        it = self._make_member_with_invoice(first_name="S4552", grand_total=GROSS)
        bt = self._make_bank_transaction(
            deposit=PAYOUT,
            description=f"REF {self.reference} Mollie betalingen",
            date=today(),
            bank_account=accounts["bank_account_doc"],
            submit=True,
        )
        payments = [
            {
                "id": f"tr_4552_{frappe.generate_hash(length=6)}",
                "metadata": {"invoice_id": it["invoice"].name},
                "amount": {"value": f"{GROSS:.2f}"},
            }
        ]
        return bt, payments

    def _run_pool_4552(self, accounts, payments, payments_error=None):
        """One daily pool run; returns the staff mails sent."""
        client = MagicMock()
        client.get_settlements_by_date_range.return_value = [self._settlement_4552()]
        if payments_error:
            client.get_payments_for_settlement.side_effect = payments_error
        else:
            client.get_payments_for_settlement.return_value = payments
        self.mgr._settlement_window_cache.clear()
        # Mock justified: EmailService is the outgoing-mail boundary; recipients resolve for real.
        with patch.object(btr, "SettlementsClient", return_value=client), patch(
            "verenigingen.services.communication.email_service.get_email_service"
        ) as get_service:
            get_service.return_value = MagicMock()
            get_service.return_value.send_simple_email.return_value = MagicMock(success=True, skip_reason=None)
            self.mgr.reconcile_bank_transactions(
                bank_account=accounts["bank_account_doc"], from_date=today(), to_date=today()
            )
        return get_service.return_value.send_simple_email.call_args_list

    def _posted_vouchers_4552(self):
        pe = frappe.get_all(
            "Payment Entry", filters={"custom_mollie_settlement_id": self.settlement_id, "docstatus": 1}, pluck="name"
        )
        je = frappe.get_all(
            "Journal Entry",
            filters={"custom_mollie_settlement_id": self.settlement_id, "docstatus": 1},
            pluck="name",
        )
        return pe, je

    def _notices_4552(self, bt):
        return [
            c
            for c in frappe.get_all(
                "Comment",
                filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
                pluck="content",
            )
            if NOTICE_MARKER_4552 in c
        ]

    def test_a_failed_save_after_posting_names_the_vouchers_and_alerts_staff_once(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            bt, payments = self._fixture_4552(accounts)
            with field_refused_after_submit("Bank Transaction", bts.FIELD):
                mails = self._run_pool_4552(accounts, payments)
                second_run_mails = self._run_pool_4552(accounts, payments)

            pe, je = self._posted_vouchers_4552()
            self.assertEqual((len(pe), len(je)), (1, 2), "premise: payment entry, payout leg and fee entry posted")
            self.assertEqual(frappe.db.get_value("Bank Transaction", bt.name, bts.FIELD), bts.FAILED)

            notices = self._notices_4552(bt)
            self.assertEqual(len(notices), 1, notices)
            for name in pe + je:
                self.assertIn(name, notices[0])

            self.assertEqual(len(mails), 1, "one staff alert")
            self.assertIn(self.finance_4552, mails[0].kwargs["recipients"])
            self.assertEqual(mails[0].kwargs["notification_key"], ALERT_KEY_4552)
            self.assertIn(bt.name, mails[0].kwargs["subject"] + mails[0].kwargs["message"])
            for name in pe + je:
                self.assertIn(name, mails[0].kwargs["message"])
            self.assertNotIn(LIST_UNAVAILABLE_4552, notices[0])
            self.assertNotIn(LIST_UNAVAILABLE_4552, mails[0].kwargs["message"])
            self.assertEqual(second_run_mails, [], "terminal row is out of the pool: no second alert")
            self.assertEqual(len(self._notices_4552(bt)), 1, "still one comment after the second run")

    def test_control_a_successful_settlement_adds_no_notice_and_no_alert(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            bt, payments = self._fixture_4552(accounts)
            mails = self._run_pool_4552(accounts, payments)

            pe, je = self._posted_vouchers_4552()
            self.assertEqual((len(pe), len(je)), (1, 2), "premise: the settlement really posted")
            self.assertEqual(frappe.db.get_value("Bank Transaction", bt.name, bts.FIELD), "Mollie Settlement Processed")
            self.assertEqual(self._notices_4552(bt), [])
            self.assertEqual(mails, [])

    def test_control_a_failure_before_any_voucher_claims_none_and_stays_retryable(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            bt, payments = self._fixture_4552(accounts)
            self.expectErrorLog("Mollie")
            mails = self._run_pool_4552(accounts, payments, payments_error=RuntimeError("Mollie API down"))

            self.assertEqual(self._posted_vouchers_4552(), ([], []), "premise: nothing was posted")
            self.assertNotEqual(frappe.db.get_value("Bank Transaction", bt.name, bts.FIELD), bts.FAILED)
            self.assertEqual(self._notices_4552(bt), [])
            self.assertEqual(mails, [])

    def test_the_alert_does_not_claim_terminal_when_the_marker_was_not_written(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            bt, payments = self._fixture_4552(accounts)
            # Mock justified (as #4341's twin test): stands in for _mark_transaction_unreconciled's
            # swallowed failure (it logs and returns), which a real fixture cannot provoke here.
            with field_refused_after_submit("Bank Transaction", bts.FIELD), patch.object(
                self.mgr, "_mark_transaction_unreconciled"
            ):
                mails = self._run_pool_4552(accounts, payments)

            self.assertEqual(len(mails), 1)
            self.assertIn("could NOT be marked", mails[0].kwargs["message"])

    def test_a_webhook_booked_payment_entry_is_named_too(self):
        """The payment was booked by the webhook BEFORE the settlement ran: its Payment Entry carries
        the payment id but not the settlement id, so only the payment-id resolution finds it. Staff
        must link it as well, so the notice and the alert must name it."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            it = self._make_member_with_invoice(first_name="W4552", grand_total=GROSS)
            bt = self._make_bank_transaction(
                deposit=PAYOUT,
                description=f"REF {self.reference} Mollie betalingen",
                date=today(),
                bank_account=accounts["bank_account_doc"],
                submit=True,
            )
            payments = [
                {
                    "id": f"tr_4552_{frappe.generate_hash(length=6)}",
                    "metadata": {"invoice_id": it["invoice"].name},
                    "amount": {"value": f"{GROSS:.2f}"},
                }
            ]
            pe = get_payment_entry("Sales Invoice", it["invoice"].name, party_amount=GROSS)
            pe.paid_to = accounts["clearing_account"]
            pe.reference_no = payments[0]["id"]
            pe.reference_date = today()
            pe.custom_mollie_payment_id = payments[0]["id"]
            pe.insert()
            pe.submit()
            # Control: a webhook-booked Payment Entry of ANOTHER payment is not this settlement's.
            other = self._make_member_with_invoice(first_name="X4552", grand_total=GROSS)
            unrelated = get_payment_entry("Sales Invoice", other["invoice"].name, party_amount=GROSS)
            unrelated.paid_to = accounts["clearing_account"]
            unrelated.reference_no = "tr_4552_other"
            unrelated.reference_date = today()
            unrelated.custom_mollie_payment_id = "tr_4552_other"
            unrelated.insert()
            unrelated.submit()
            with field_refused_after_submit("Bank Transaction", bts.FIELD):
                mails = self._run_pool_4552(accounts, payments)

            stamped_pe, je = self._posted_vouchers_4552()
            self.assertEqual((stamped_pe, len(je)), ([], 2), "premise: the settlement stamped no Payment Entry")
            notices = self._notices_4552(bt)
            self.assertEqual(len(notices), 1, notices)
            self.assertEqual(len(mails), 1)
            for name in [pe.name] + je:
                self.assertIn(name, notices[0])
                self.assertIn(name, mails[0].kwargs["message"])
            self.assertNotIn(unrelated.name, notices[0])

    def test_when_the_payment_list_cannot_be_read_stamped_vouchers_are_named_and_the_gap_is_said(self):
        """The payment-id lookup needs the settlement's payment list; if fetching it fails, only the
        vouchers stamped with the settlement id can be found, and the notice must say webhook-booked
        Payment Entries may be missing. A stamped Payment Entry (left by an earlier run) is the voucher."""
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            bt, payments = self._fixture_4552(accounts)
            it = self._make_member_with_invoice(first_name="L4552", grand_total=GROSS)
            pe = get_payment_entry("Sales Invoice", it["invoice"].name, party_amount=GROSS)
            pe.paid_to = accounts["clearing_account"]
            pe.reference_no = "tr_4552_earlier"
            pe.reference_date = today()
            pe.custom_mollie_payment_id = "tr_4552_earlier"
            pe.custom_mollie_settlement_id = self.settlement_id
            pe.insert()
            pe.submit()
            self.expectErrorLog("Mollie")
            mails = self._run_pool_4552(accounts, payments, payments_error=RuntimeError("Mollie API down"))

            notices = self._notices_4552(bt)
            self.assertEqual(len(notices), 1, notices)
            self.assertIn(pe.name, notices[0])
            self.assertIn(LIST_UNAVAILABLE_4552, notices[0])
            self.assertEqual(len(mails), 1)
            self.assertIn(pe.name, mails[0].kwargs["message"])
            self.assertIn(LIST_UNAVAILABLE_4552, mails[0].kwargs["message"])
