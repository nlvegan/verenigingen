"""#5022: a failed submit must not leave a half-made document in the repair, the orphan recovery or the counter-entry.

The failure is a real one where it can be: a disabled account, which ERPNext refuses while it writes the ledger
rows, i.e. after the submit has set docstatus 1. The counter-entry's own failed submit is tested through the whole
webhook in test_mollie_gap_donation_financial_chain.
"""

from datetime import date
from functools import partial

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.payment import test_mollie_dues_reversal_booking as dues_reversal
from verenigingen.tests.payment.mollie_orphan_payment_stub import orphan_payment_stub
from verenigingen.tests.payment.test_mollie_orchestrator_coverage_b2 import OrchestratorBase
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_payments_settings,
    pin_verenigingen_settings,
)
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)
from verenigingen.verenigingen_payments.mollie.tests.fixtures.payment_entry_fixtures import (
    ensure_mollie_bank_gl_account,
)
from verenigingen.verenigingen_payments.mollie.tests.test_dues_payment_processor_creation_unit import (
    DuesCreationTestBase,
)
from verenigingen.verenigingen_payments.services import mollie_payment_orchestrator as orch_mod
from verenigingen.verenigingen_payments.utils import payment_processing_recovery as recovery
from verenigingen.verenigingen_payments.utils.payment_allocation import submitted_without_ledger_rows

AMOUNT = 22.5
LOST_CONNECTION = 2006


def set_account_disabled(account, disabled):
    frappe.db.set_value("Account", account, "disabled", int(disabled))
    frappe.clear_document_cache("Account", account)


def use_own_income_account(test):
    """An income account for one test to disable: a repair commits, so a shared one would stay disabled."""
    parent = frappe.db.get_value("Account", test.income_account, "parent_account")
    account = frappe.new_doc("Account")
    account.update(
        {
            "account_name": f"Dues {frappe.generate_hash(length=8)}",
            "company": test.company,
            "parent_account": parent,
        }
    )
    account.insert()
    pin_payments_settings(test, dues_income_account=account.name)
    return account.name


def repair_invoices(*names):
    return recovery.repair_invoices_missing_gl_entries(list(names), dry_run=False)


def assert_lock_errors_and_a_lost_connection_pass(test, call, undo=None):
    """``call`` writes ledger rows; a 1213, 1205 or 2006 there must reach its caller."""
    cases = (
        (1213, frappe.QueryDeadlockError),
        (1205, frappe.QueryTimeoutError),
        (LOST_CONNECTION, frappe.db.OperationalError),
    )
    for code, error in cases:
        with test.subTest(code=code):
            frappe.db.savepoint("before_case_5022")
            with driver_fault(code, frames={"make_gl_entries"}, write_only=True) as fired:
                with test.assertRaises(error) as raised:
                    call()
            test.assertTrue(fired, "the fault never fired")
            if code == LOST_CONNECTION:
                test.assertEqual(raised.exception.args[0], LOST_CONNECTION)
            # The fault is injected, so the server itself undid nothing
            (undo or partial(frappe.db.rollback, save_point="before_case_5022"))()


class TestRepairIsAllOrNothing5022(NoWorkerDispatch, DuesCreationTestBase):
    def setUp(self):
        super().setUp()
        self.other_income = frappe.db.get_value(
            "Account",
            {
                "company": self.company,
                "root_type": "Income",
                "is_group": 0,
                "disabled": 0,
                "name": ["!=", self.income_account],
            },
            "name",
        )
        self.assertTrue(self.other_income, "fixture: the company needs a second income account")
        self.income_account = use_own_income_account(self)

    def _half_done_invoice(self, income_account):
        """Submitted, open, without ledger rows."""
        frappe.db.set_single_value("Verenigingen Payments Settings", "dues_income_account", income_account)
        member = frappe.get_doc("Member", self._member_with_customer().name)
        name = self.processor._create_simple_invoice(
            member, "Probe Type", date(2025, 1, 1), date(2025, 12, 31), AMOUNT, date(2025, 1, 5)
        )
        self.assertTrue(name)
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(ledger, {"voucher_type": "Sales Invoice", "voucher_no": name})
        return name

    def test_a_repair_that_fails_changes_nothing_and_the_next_invoice_goes_on(self):
        self.expectErrorLog("Invoice Repair Error")
        broken = self._half_done_invoice(self.income_account)
        healthy = self._half_done_invoice(self.other_income)
        set_account_disabled(self.income_account, True)

        outcome = repair_invoices(broken, healthy)

        self.assertEqual((outcome["errors"], outcome["repaired"]), (1, 1), outcome)
        failed, repaired = outcome["results"]
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", broken, ["docstatus", "outstanding_amount"]), (1, AMOUNT)
        )
        self.assertTrue(submitted_without_ledger_rows(broken))
        self.assertIn(self.income_account, failed["error"])
        self.assertNotIn("<", failed["error"])
        self.assertFalse(
            [a for a in failed["actions"] if "Wrote" in a], "an undone step must not be reported as done"
        )
        self.assertEqual((repaired["invoice"], repaired["status"]), (healthy, "repaired"))
        self.assertFalse(submitted_without_ledger_rows(healthy))

    def test_the_repair_works_once_the_cause_is_gone(self):
        self.expectErrorLog("Invoice Repair Error")
        name = self._half_done_invoice(self.income_account)
        set_account_disabled(self.income_account, True)
        repair_invoices(name)
        set_account_disabled(self.income_account, False)

        outcome = repair_invoices(name)

        self.assertEqual(outcome["repaired"], 1, outcome)
        self.assertFalse(submitted_without_ledger_rows(name))
        self.assertEqual(frappe.db.get_value("Sales Invoice", name, "docstatus"), 1)

    def test_lock_errors_and_a_lost_connection_stop_the_repair(self):
        name = self._half_done_invoice(self.income_account)
        # The repair commits before it starts, which ends the savepoint: a full rollback goes back to there
        assert_lock_errors_and_a_lost_connection_pass(
            self, lambda: repair_invoices(name), undo=frappe.db.rollback
        )


class TestOrphanInvoice5022(OrchestratorBase):
    def setUp(self):
        super().setUp()
        self.orch = orch_mod.MolliePaymentOrchestrator()
        self.income_account = self._get_or_create_income_account(self.company)
        pin_verenigingen_settings(self, company=self.company)
        pin_mollie_clearing_account(self, ensure_mollie_bank_gl_account(self.company))
        pin_payments_settings(self, dues_income_account=self.income_account)

    def _flow(self):
        payment = orphan_payment_stub(self.pid, AMOUNT, "orphan 5022")
        return self.orch.process_orphaned_payment_with_invoice(self.pid, payment)

    def _invoices(self):
        return frappe.get_all(
            "Sales Invoice", {"remarks": ["like", f"%{self.pid}%"]}, ["name", "docstatus"]
        )

    def test_a_failed_submit_leaves_no_invoice_and_says_why(self):
        self.expectErrorLog("Orphan Invoice Creation Error")
        account = self.income_account
        set_account_disabled(account, True)

        failed = self._flow()

        self.assertEqual(self._invoices(), [])
        self.assertEqual(failed.status, "error")
        self.assertIn(account, failed.error)
        self.assertNotIn("<", failed.error)

        set_account_disabled(account, False)
        booked = self._flow()
        self.assertEqual(booked.status, "success", booked.error)
        self.assertEqual(self._invoices(), [{"name": booked.sales_invoice, "docstatus": 1}])

    def test_lock_errors_and_a_lost_connection_reach_the_caller(self):
        assert_lock_errors_and_a_lost_connection_pass(self, self._flow)


class TestCounterEntry5022(dues_reversal._DuesReversalFixture):
    def test_lock_errors_and_a_lost_connection_reach_the_caller(self):
        chargeback = f"chb_{frappe.generate_hash(length=8)}"
        _id, booked = self._reverse(20.0, reversal_type="chargeback", reversal_id=chargeback)
        self.assertEqual(booked["status"], "success", booked)

        assert_lock_errors_and_a_lost_connection_pass(
            self,
            lambda: UnifiedWebhookWrapperService().process_chargeback_reversed(
                self.payment_id, chargeback, 20.0, getdate()
            ),
        )
