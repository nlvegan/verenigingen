"""#3379 (follow-up to #822): the remaining readers must not treat a DRAFT Bank Transaction as processed.

A draft is what #383's no-submit-permission branch leaves, and what the pre-#822 orchestrator left
beside a linked Payment Entry. Three readers still answered "processed" for it:

* ``BankTransactionCreator.check_already_processed`` (and the Mollie-scoped wrapper), whose
  ``already_processed`` flag drives ``processable`` in the bulk checker and the debug service;
* ``MolliePaymentOrchestrator.get_processing_status``, whose ``complete`` made ``process_payment``
  answer ``already_processed`` BEFORE the #822 draft guard could resubmit the row;
* ``get_payment_processing_status`` (recovery utility), the same status for the admin API.

Real flow: a real draft Bank Transaction through the document API, the real creator, real
``BulkPaymentChecker._build_payment_info``, the real ``process_payment``. Probe shortcut, stated:
the legacy "draft BT + linked submitted PE + invoice" state is built by running ``process_payment``
once and then flipping the Bank Transaction back to docstatus 0 with ``db.set_value`` (the pre-#822
orchestrator is what wrote that state; it can no longer be produced through the real flow).

Run:
    PYTHONPATH=<worktree> scripts/testing/run_without_credentials.sh test_site_11 \\
        verenigingen.tests.payment.test_draft_bank_transaction_reads_as_processed_3379
"""

from types import SimpleNamespace

import frappe
from frappe.utils import today

from verenigingen.tests.payment.test_mollie_orchestrator_coverage_b2 import OrchestratorBase
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_payments_settings,
    pin_verenigingen_settings,
)
from verenigingen.tests.utils.ledger_rows import assert_gl_entries_balance
from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentChecker
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator
from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import (
    MolliePaymentOrchestrator,
)
from verenigingen.verenigingen_payments.utils.payment_processing_recovery import (
    get_payment_processing_status,
)

AMOUNT = 25.0


class TestDraftBankTransactionReadsAsProcessed3379(OrchestratorBase):
    def setUp(self):
        super().setUp()
        self.orch = MolliePaymentOrchestrator()
        clearing = frappe.db.get_value("Bank Account", self._mollie["bank_account"], "account")
        self.assertTrue(clearing, "fixture problem: Mollie bank account has no GL account")
        pin_verenigingen_settings(self, company=self.company)
        pin_mollie_clearing_account(self, clearing)
        pin_payments_settings(self, dues_income_account=self._get_or_create_income_account(self.company))
        self.member = self._make_member_with_customer(first_name="Draft3379")
        self.draft = self.insert_draft_bank_transaction_3379()
        self.creator = BankTransactionCreator()

    def insert_draft_bank_transaction_3379(self):
        draft = frappe.get_doc(
            {
                "doctype": "Bank Transaction",
                "date": today(),
                "bank_account": self._mollie["bank_account"],
                "company": self._mollie["company"],
                "deposit": AMOUNT,
                "withdrawal": 0.0,
                "currency": "EUR",
                "reference_number": self.pid,
                "description": "draft left by a caller without submit permission",
                "status": "Unreconciled",
                "unallocated_amount": AMOUNT,
                "allocated_amount": 0.0,
                "custom_reference_is_system_issued": 1,
            }
        )
        draft.insert()
        self.assertEqual(draft.docstatus, 0, "fixture problem: not a draft")
        return draft.name

    def set_docstatus_3379(self, docstatus):
        frappe.db.set_value("Bank Transaction", self.draft, "docstatus", docstatus, update_modified=False)

    def mollie_payment_3379(self):
        return SimpleNamespace(
            id=self.pid,
            status="paid",
            description="contributie",
            customer_id=None,
            subscription_id=None,
            amount={"value": f"{AMOUNT:.2f}", "currency": "EUR"},
            paid_at=f"{today()}T12:00:00+00:00",
            created_at=f"{today()}T12:00:00+00:00",
            details=None,
        )

    def checks_3379(self):
        scope = {"bank_account": self._mollie["bank_account"], "company": self._mollie["company"]}
        return {
            "unscoped": lambda: self.creator.check_already_processed(self.pid),
            "scoped": lambda: self.creator.check_already_processed(self.pid, **scope),
            "mollie": lambda: self.creator.check_mollie_payment_processed(self.pid),
            "mollie+pe": lambda: self.creator.check_mollie_payment_processed(self.pid, True),
        }

    # -- check_already_processed and its flag consumers -------------------------------------

    def test_a_draft_is_found_but_is_not_reported_processed(self):
        for name, check in self.checks_3379().items():
            with self.subTest(check=name):
                result = check()
                self.assertFalse(result["already_processed"], f"a draft is not a booking: {result}")
                self.assertEqual(result["bank_transaction"], self.draft)
                self.assertEqual(result["docstatus"], 0)
                self.assertIn("draft", result["details"].lower())

    def test_a_submitted_row_still_reads_processed(self):
        self.set_docstatus_3379(1)
        for name, check in self.checks_3379().items():
            with self.subTest(check=name):
                result = check()
                self.assertTrue(result["already_processed"], result)
                self.assertEqual(result["bank_transaction"], self.draft)
                self.assertEqual(result["docstatus"], 1)

    def test_a_cancelled_row_still_reads_unprocessed_and_unfound(self):
        self.set_docstatus_3379(2)
        for name, check in self.checks_3379().items():
            with self.subTest(check=name):
                result = check()
                self.assertFalse(result["already_processed"], result)
                self.assertIsNone(result["bank_transaction"])

    def test_the_bulk_checker_offers_a_draft_payment_for_processing(self):
        """``processable`` is what the staff UI offers; before the fix a draft was never offered."""
        payment = self.mollie_payment_3379()
        info_by_state = {}
        for state in (0, 1):
            self.set_docstatus_3379(state)
            check = self.creator.check_mollie_payment_processed(self.pid, True)
            info_by_state[state] = BulkPaymentChecker._build_payment_info(
                payment, "dues", check, f"{AMOUNT:.2f}", "EUR", None, None
            )
        self.assertTrue(info_by_state[0]["processable"], info_by_state[0])
        self.assertFalse(info_by_state[0]["already_processed"])
        self.assertEqual(info_by_state[0]["bank_transaction"], self.draft)
        self.assertFalse(info_by_state[1]["processable"], "control: a submitted row is not offered")
        self.assertTrue(info_by_state[1]["already_processed"])

    # -- orchestrator status: legacy "complete" with a draft Bank Transaction -----------------

    def build_legacy_complete_with_draft(self):
        invoice = self._make_sales_invoice(self.member.customer, today(), today(), outstanding=AMOUNT)
        first = self.orch.process_payment(
            self.pid, payment=self.mollie_payment_3379(), member_name=self.member.name, invoice_name=invoice.name
        )
        self.assertTrue(first.payment_entry and first.reconciled, f"fixture problem: {first.to_dict()}")
        self.assertEqual(frappe.db.get_value("Bank Transaction", self.draft, "docstatus"), 1)
        self.set_docstatus_3379(0)  # probe shortcut: the state the pre-#822 orchestrator left
        return invoice

    def test_status_with_a_draft_bank_transaction_is_not_complete(self):
        self.build_legacy_complete_with_draft()
        status = self.orch.get_processing_status(self.pid)
        self.assertEqual(status.bank_transaction, self.draft)
        self.assertTrue(status.has_payment_entry and status.has_sales_invoice and status.bt_pe_linked)
        self.assertFalse(status.is_complete, status.to_dict())
        self.assertTrue(any("Bank Transaction" in m for m in status.missing_documents), status.to_dict())
        recovery = get_payment_processing_status(self.pid)
        self.assertNotEqual(recovery["status"], "complete", recovery)
        self.assertTrue(any("Bank Transaction" in m for m in recovery["missing_documents"]), recovery)

    def test_process_payment_resubmits_the_draft_behind_a_linked_payment_entry(self):
        invoice = self.build_legacy_complete_with_draft()
        result = self.orch.process_payment(
            self.pid, payment=self.mollie_payment_3379(), member_name=self.member.name, invoice_name=invoice.name
        )
        self.assertEqual(
            frappe.db.get_value("Bank Transaction", self.draft, "docstatus"),
            1,
            f"the draft stayed a draft behind {result.to_dict()}",
        )
        submitted = {"reference_no": self.pid, "docstatus": 1}
        self.assertEqual(frappe.db.count("Payment Entry", submitted), 1)
        (pe_name,) = frappe.get_all("Payment Entry", filters=submitted, pluck="name")
        assert_gl_entries_balance(self, "Payment Entry", pe_name)  # #382: docstatus alone is not posted

    def test_a_complete_pair_with_a_submitted_bank_transaction_is_still_complete(self):
        """Control: the fix must not demote a genuinely complete payment."""
        invoice = self.build_legacy_complete_with_draft()
        self.set_docstatus_3379(1)
        self.assertTrue(self.orch.get_processing_status(self.pid).is_complete)
        self.assertEqual(get_payment_processing_status(self.pid)["status"], "complete")
        result = self.orch.process_payment(
            self.pid, payment=self.mollie_payment_3379(), member_name=self.member.name, invoice_name=invoice.name
        )
        self.assertEqual(result.status, "already_processed")
