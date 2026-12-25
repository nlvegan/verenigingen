"""What a database conflict on the audit row means for the work it reports on (#4846).

A deadlock (1213) undoes the whole transaction: work that was not committed is gone, so the caller must
get the error. Work that was committed is safe, so an error would only invite a repeat, and for a debit
at the bank a repeat takes the money twice. A lock wait (1205) undoes one statement and is only logged.

Only the Pay.nl client is stubbed. The fixture is committed, because the injected deadlock does a real
ROLLBACK, and a new connection is opened, as each web request has its own.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.utils.security.audit_logging import AuditEventType, get_audit_logger
from verenigingen.verenigingen_payments.ing_checkout.api import mandate as mandate_api
from verenigingen.verenigingen_payments.ing_checkout.api import payment as payment_api
from verenigingen.verenigingen_payments.ing_checkout.services import mandate_service
from verenigingen.verenigingen_payments.ing_checkout.tests import test_mandate_service_invoice_pairing as _ing
from verenigingen.verenigingen_payments.ing_checkout.tests.test_payment_amount_3023 import _Fake3023Mixin

API_ROW_4846 = "INSERT INTO `tabAPI Audit Log`"
SEPA_ROW_4846 = "INSERT INTO `tabSEPA Audit Log`"


class AuditRowConflict4846Base(_Fake3023Mixin, _ing.EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # Mock justified: the live worker would run the jobs of the committed fixture
        no_jobs = patch("rq.Queue.enqueue_call")
        no_jobs.start()
        self.addCleanup(no_jobs.stop)
        self.expectErrorLog("")

    def _create_committed_4846(self):
        frappe.db.commit()
        self.addCleanup(frappe.db.commit)
        frappe.db.close()

    def _conflict_4846(self, row, code=1213):
        return driver_fault(code, match=row, rollback_sql="ROLLBACK")

    def _errors_4846(self, text):
        return frappe.db.count("Error Log", {"error": ["like", f"%{text}%"]})


class TestMoneyIsAskedForOnce4846(AuditRowConflict4846Base):
    _pairing_2819_give_customer = _ing.TestExecuteDebitInvoicePairing._pairing_2819_give_customer
    _pairing_2819_mandate = _ing.TestExecuteDebitInvoicePairing._pairing_2819_mandate
    _pairing_2819_invoice = _ing.TestExecuteDebitInvoicePairing._pairing_2819_invoice

    def setUp(self):
        super().setUp()
        self.company = _ing.get_eur_test_company()
        self.sepa = _ing.SEPATestDataFactory(seed=4846, use_faker=True)
        self.member = self.create_test_member(first_name="Audit4846")
        self.mandate = self._pairing_2819_mandate(self.member.name)
        self.invoice = self._pairing_2819_invoice(self._pairing_2819_give_customer(self.member))
        self._create_committed_4846()

    def _assert_finished_4846(self, call):
        with self._conflict_4846(API_ROW_4846) as fired:
            result = call()
        self.assertTrue(fired, "the fault never fired")
        self.assertTrue(result["success"], result)
        frappe.db.rollback()
        rows = frappe.get_all(
            "ING Checkout Transaction",
            {"reference_doctype": "Sales Invoice", "reference_name": self.invoice.name},
            pluck="transaction_id",
        )
        self.assertEqual(len(rows), 1, "the local row of what the bank was asked is not committed")
        return result, rows[0]

    def test_a_debit_the_bank_took_is_not_reported_as_failed(self):
        client = MagicMock()
        client.create_direct_debit.return_value = {"referenceId": f"DD-{frappe.generate_hash(length=8)}"}
        with patch(_ing.GET_CLIENT, return_value=client):
            result, row = self._assert_finished_4846(
                lambda: mandate_api.execute_debit_for_invoice(self.mandate.name, self.invoice.name)
            )
        client.create_direct_debit.assert_called_once()
        self.assertEqual(result["reference_id"], row)
        collected = frappe.db.get_value("ING Checkout Mandate", self.mandate.name, "last_collection_date")
        self.assertEqual(str(collected), _ing.today())

    def test_a_mandate_with_its_first_collection_is_not_reported_as_failed(self):
        self.create_test_sepa_mandate(member_name=self.member.name)
        self._create_committed_4846()
        code = f"IO-{frappe.generate_hash(length=8)}"
        service = mandate_service.MandateService()
        service._client = MagicMock()
        service._settings = SimpleNamespace(service_id="SL-TEST", terms_and_conditions_url=None)
        service._client.create_mandate.return_value = {"code": code}
        with patch.object(mandate_service, "get_mandate_service", return_value=service):
            with self._conflict_4846(API_ROW_4846) as fired:
                result = mandate_api.create_mandate_for_member(self.member.name, amount=10)
        self.assertTrue(fired, "the fault never fired")
        self.assertTrue(result["success"], result)
        service._client.create_mandate.assert_called_once()
        frappe.db.rollback()
        self.assertTrue(frappe.db.exists("ING Checkout Mandate", {"mandate_id": code, "sepa_mandate": ["is", "set"]}))

    def test_an_ideal_payment_that_exists_is_not_reported_as_failed(self):
        self._ing3023_fake_pay_nl()
        result, row = self._assert_finished_4846(
            lambda: payment_api.create_ideal_payment("Sales Invoice", self.invoice.name, 42.0, "probe")
        )
        self.ing3023_client.create_order.assert_called_once()
        self.assertEqual(result["transaction_id"], row)
        self.assertTrue(result["redirect_url"])


class TestAuditRowConflict4846(AuditRowConflict4846Base):
    def setUp(self):
        super().setUp()
        self._create_committed_4846()
        self.description = f"audit row {frappe.generate_hash(length=8)}"

    def _write_4846(self):
        frappe.get_doc({"doctype": "ToDo", "description": self.description}).insert()

    def _kept_4846(self):
        return frappe.db.count("ToDo", {"description": self.description})

    def _log_4846(self, event="api_call_success"):
        return get_audit_logger().log_event(event, "info", details={"probe": self.description})

    def _assert_the_caller_gets_the_error_4846(self):
        with self._conflict_4846(API_ROW_4846) as fired, self.assertRaises(frappe.QueryDeadlockError):
            self._log_4846()
        self.assertTrue(fired, "the fault never fired")

    def test_work_that_was_not_committed_is_an_error(self):
        self._write_4846()
        self._assert_the_caller_gets_the_error_4846()
        self.assertEqual(self._kept_4846(), 0, "control: the deadlock undid the work")

    def test_so_is_work_from_before_a_savepoint(self):
        """Frappe counts 0 writes after a ROLLBACK TO SAVEPOINT, while the earlier work is still open."""
        self._write_4846()
        frappe.db.savepoint("probe_4846")
        self._write_4846()
        frappe.db.rollback(save_point="probe_4846")
        self.assertEqual(frappe.db.transaction_writes, 0, "control")
        self._assert_the_caller_gets_the_error_4846()

    def test_committed_work_is_not_an_error(self):
        self._write_4846()
        self._create_committed_4846()
        with self._conflict_4846(API_ROW_4846) as fired:
            self._log_4846()
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._kept_4846(), 1)
        self.assertEqual(self._errors_4846(self.description), 1, "the lost audit row is not logged")

    def test_a_lock_wait_is_only_logged_and_the_work_is_kept(self):
        sepa_event = AuditEventType.SEPA_BATCH_CREATED.value
        for row, event in ((API_ROW_4846, "api_call_success"), (SEPA_ROW_4846, sepa_event)):
            with self.subTest(row):
                self._write_4846()
                logged = self._errors_4846(self.description)
                with self._conflict_4846(row, code=1205) as fired:
                    self._log_4846(event)
                self.assertTrue(fired, "the fault never fired")
                self.assertGreater(self._kept_4846(), 0)
                self.assertEqual(self._errors_4846(self.description), logged + 1)
                frappe.db.rollback()
