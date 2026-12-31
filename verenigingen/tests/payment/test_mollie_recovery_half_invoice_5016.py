"""#5016: the recovery of a Mollie dues payment must not leave a submitted Sales Invoice without ledger rows.

The runs go through ``complete_partial_payments(dry_run=False)``, the function behind the staff page. Only the
Mollie client is stubbed. The failure is a real one: the dues income account is disabled, which ERPNext refuses
while it writes the ledger rows, i.e. after the submit has set docstatus 1.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.support.mollie_settings import pin_verenigingen_settings
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_creation_unit import (
    DuesCreationTestBase,
    FakeMolliePayment,
)
from verenigingen.verenigingen_payments.services import mollie_payment_orchestrator as orchestrator_module
from verenigingen.verenigingen_payments.utils import payment_processing_recovery as recovery

AMOUNT = 22.5
LOST_CONNECTION = 2006


class TestMollieRecoveryHalfInvoice5016(NoWorkerDispatch, DuesCreationTestBase):
    def setUp(self):
        super().setUp()
        self.member = self._member_with_customer()
        mollie_customer = f"cst_{frappe.generate_hash(length=10)}"
        frappe.db.set_value("Member", self.member.name, "mollie_customer_id", mollie_customer)
        membership_type = self.create_test_membership_type(amount=AMOUNT)
        pin_verenigingen_settings(self, default_membership_type=membership_type.name)

        self.payment = FakeMolliePayment(
            id=f"tr_{frappe.generate_hash(length=20)}", value=f"{AMOUNT:.2f}", customer_id=mollie_customer
        )
        # Mock justified: the Mollie client is the outside boundary (needs a key, talks to Mollie)
        with patch(
            "verenigingen.verenigingen_payments.mollie.core.client.MollieClient._get_api_key",
            return_value="test_dummy_key_for_tests",
        ):
            self.orchestrator = orchestrator_module.MolliePaymentOrchestrator()
        self.orchestrator.mollie_client = SimpleNamespace(
            sdk_client=SimpleNamespace(payments=SimpleNamespace(get=lambda payment_id: self.payment))
        )
        shared = patch.object(orchestrator_module, "get_payment_orchestrator", return_value=self.orchestrator)
        shared.start()
        self.addCleanup(shared.stop)

    def _recover(self):
        outcome = recovery.complete_partial_payments(payment_ids=[self.payment.id], dry_run=False)
        self.assertEqual(len(outcome["results"]), 1)
        return outcome, outcome["results"][0]

    def _income_account_disabled(self, disabled):
        frappe.db.set_value("Account", self.income_account, "disabled", int(disabled))
        frappe.clear_document_cache("Account", self.income_account)

    def _invoices(self):
        return frappe.get_all(
            "Sales Invoice", {"customer": self.member.customer}, ["name", "docstatus", "outstanding_amount"]
        )

    def _payment_entries(self):
        return frappe.get_all("Payment Entry", {"reference_no": self.payment.id}, ["name", "docstatus"])

    def _ledger_rows(self, invoice):
        return frappe.db.count("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": invoice})

    def _half_done_invoice(self):
        """What the recovery left behind before this fix: submitted, open amount, no ledger rows."""
        name = self.orchestrator.dues_processor._get_or_create_historical_invoice(
            self.member.name, getdate(self.payment.paid_at[:10]), AMOUNT
        )
        self.assertTrue(name)
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(ledger, {"voucher_type": "Sales Invoice", "voucher_no": name})
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", name, ["docstatus", "outstanding_amount"]), (1, AMOUNT)
        )
        return name

    # -- the control ---------------------------------------------------------------------------------

    def test_control_the_recovery_books_invoice_and_payment(self):
        outcome, row = self._recover()

        self.assertEqual((outcome["completed"], outcome["errors"], row["status"]), (1, 0, "completed"), row)
        self.assertTrue(self._ledger_rows(row["sales_invoice"]))
        self.assertEqual(frappe.db.get_value("Sales Invoice", row["sales_invoice"], "outstanding_amount"), 0)

    # -- a submit that fails -------------------------------------------------------------------------

    def test_a_failed_submit_leaves_no_invoice_and_staff_see_why(self):
        self.expectErrorLog("Sales Invoice Creation Error")
        self._income_account_disabled(True)

        outcome, row = self._recover()

        self.assertEqual(self._invoices(), [], "nothing half-done may stay")
        self.assertEqual(self._payment_entries(), [])
        self.assertIsNone(row["sales_invoice"])
        self.assertIn(self.income_account, row["error"], "the reason itself, not only the failed step")
        self.assertNotIn("<", row["error"], "the page shows the text as it is")
        self.assertEqual((outcome["completed"], outcome["skipped"], outcome["errors"]), (0, 0, 1))

    def test_the_failing_invoice_is_tried_once(self):
        self.expectErrorLog("Sales Invoice Creation Error")
        self._income_account_disabled(True)
        title = "Sales Invoice Creation Error"
        before = frappe.db.count("Error Log", {"method": title})

        self._recover()

        self.assertEqual(frappe.db.count("Error Log", {"method": title}) - before, 1)

    def test_a_second_run_books_the_payment_once_the_cause_is_gone(self):
        self.expectErrorLog("Sales Invoice Creation Error")
        self._income_account_disabled(True)
        self._recover()
        self._income_account_disabled(False)

        outcome, row = self._recover()

        self.assertEqual((outcome["completed"], row["status"]), (1, "completed"), row)
        self.assertEqual([i.docstatus for i in self._invoices()], [1])
        self.assertTrue(self._ledger_rows(row["sales_invoice"]))
        self.assertEqual([p.docstatus for p in self._payment_entries()], [1])

    def test_a_missing_income_account_or_membership_type_is_named(self):
        with self.subTest("income account"):
            frappe.db.set_single_value("Verenigingen Payments Settings", "dues_income_account", None)
            company_account = frappe.db.get_value("Company", self.company, "default_income_account")
            frappe.db.set_value("Company", self.company, "default_income_account", None)
            frappe.clear_document_cache("Company", self.company)
            try:
                _outcome, row = self._recover()
            finally:
                frappe.db.set_value("Company", self.company, "default_income_account", company_account)
                frappe.clear_document_cache("Company", self.company)
                frappe.db.set_single_value(
                    "Verenigingen Payments Settings", "dues_income_account", self.income_account
                )
            self.assertIn("income account", row["error"])
        with self.subTest("membership type"):
            frappe.db.set_single_value("Verenigingen Settings", "default_membership_type", None)
            self.orchestrator.dues_processor._default_membership_type = None
            _outcome, row = self._recover()
            self.assertIn("membership type", row["error"])

    # -- lock errors and a lost connection -----------------------------------------------------------

    def test_a_lock_error_or_lost_connection_in_the_submit_reaches_the_caller(self):
        self.expectErrorLog("Savepoint rollback skipped")
        cases = (
            (1213, frappe.QueryDeadlockError),
            (1205, frappe.QueryTimeoutError),
            (LOST_CONNECTION, frappe.db.OperationalError),
        )
        for code, error in cases:
            with self.subTest(code=code):
                frappe.db.savepoint("before_case_5016")
                with driver_fault(code, frames={"make_gl_entries"}, write_only=True) as fired:
                    with self.assertRaises(error) as raised:
                        self._recover()
                self.assertTrue(fired, "the fault never fired")
                if code == LOST_CONNECTION:
                    self.assertEqual(raised.exception.args[0], LOST_CONNECTION)
                # The fault is injected, so the server itself undid nothing
                frappe.db.rollback(save_point="before_case_5016")

    # -- an invoice that is already half-done --------------------------------------------------------

    def test_a_half_done_invoice_is_named_with_the_repair(self):
        self.expectErrorLog("Mollie Payment Orchestrator Error", "Payment Entry Unexpected Error")
        half_done = self._half_done_invoice()

        outcome, row = self._recover()

        self.assertEqual((row["status"], outcome["errors"]), ("error", 1), row)
        self.assertIn(half_done, row["error"])
        self.assertIn("repair_invoices_missing_gl_entries", row["error"])
        self.assertNotIn("fully paid", row["error"])
        self.assertEqual(self._payment_entries(), [])

    def test_after_the_named_repair_the_recovery_books_the_payment(self):
        self.expectErrorLog("Mollie Payment Orchestrator Error", "Payment Entry Unexpected Error")
        half_done = self._half_done_invoice()
        self._recover()

        repaired = recovery.repair_invoices_missing_gl_entries([half_done], dry_run=False)
        self.assertEqual(repaired["repaired"], 1, repaired)
        outcome, row = self._recover()

        self.assertEqual((outcome["completed"], row["status"]), (1, "completed"), row)
        self.assertEqual(row["sales_invoice"], half_done)

    def test_control_a_payment_refused_for_another_reason_keeps_its_own_message(self):
        """An invoice that has its ledger rows is not sent to the repair."""
        self.expectErrorLog("Mollie Payment Orchestrator Error", "Payment Entry Unexpected Error")
        self.orchestrator.dues_processor._get_or_create_historical_invoice(
            self.member.name, getdate(self.payment.paid_at[:10]), AMOUNT
        )
        service = "verenigingen.verenigingen_payments.mollie.services.dues_payment_processor.payment_entry_service"
        # Mock justified: any refusal of the Payment Entry will do; the subject is which message comes out
        with patch(
            f"{service}.create_payment_entry_from_invoice", side_effect=frappe.ValidationError("other reason")
        ):
            _outcome, row = self._recover()

        self.assertEqual(row["error"], "other reason")
