"""A public donation whose payment step is refused keeps its row, marked failed (#3479).

Maintainer ruling on #3479: keep the Donation row and mark it failed; do not refuse before
inserting. Every test drives the real ``PublicDonationService.submit`` as Guest.

Stand-ins, stated (each one replaces only the thing the test cannot own on a CI site):
- SEPA: ``PaymentHook._get_sepa_config`` reports available (availability needs site settings).
- Mollie: ``CompletePaymentService.create_donation_payment`` raises (the form's "Mollie" path
  bypasses PaymentHook and talks to the provider; there is no provider in CI).
- Gateway crash: ``PaymentGatewayFactory.get_gateway`` raises (PaymentHook's own except branch).
- Crash: ``PaymentHook.get_available_methods`` raises (``submit``'s own except branch).
"""

from unittest.mock import patch

import frappe

from verenigingen.services.donation.public_donation_service import get_public_donation_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.tests.support.mollie_settings import pin_payments_settings
from verenigingen.utils.validation.iban_validator import generate_test_iban
from verenigingen.verenigingen_payments.hooks import PaymentHook

FAILED_FIELDS = ["payment_failed", "payment_failure_reason", "paid", "status"]


class DonationSubmitMixin3479(PortalSelfServiceTestMixin):
    def submit_donation_3479(self, method, **extra):
        email = f"failed3479.{frappe.generate_hash(length=8)}@example.com"
        payload = {
            "donor_name": "Failed Donor 3479",
            "donor_email": email,
            "amount": 12,
            "payment_method": method,
        }
        payload.update(extra)
        with self._as_user("Guest"):
            result = get_public_donation_service().submit(frappe._dict(payload))
        return result, email

    def rows_for_3479(self, email):
        donors = frappe.get_all("Donor", filters={"donor_email": email}, pluck="name")
        return frappe.get_all("Donation", filters={"donor": ["in", donors or [""]]}, fields=["name", *FAILED_FIELDS])

    def one_row_3479(self, email):
        rows = self.rows_for_3479(email)
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def assert_failed_3479(self, email, reason=None):
        row = self.one_row_3479(email)
        self.assertEqual(row.payment_failed, 1, row)
        self.assertTrue(row.payment_failure_reason, row)
        self.assertEqual(row.paid, 0)
        if reason:
            self.assertIn(reason, row.payment_failure_reason)
        return row


class TestFailedDonationRow3479(DonationSubmitMixin3479, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.iban = generate_test_iban("TEST")

    def test_bank_transfer_without_company_iban_keeps_a_failed_row(self):
        pin_payments_settings(self, company_iban="")
        result, email = self.submit_donation_3479("Bank Transfer")
        self.assertFalse(result["success"], result)
        self.assertIn("not available", result["message"])
        self.assert_failed_3479(email, "not available")

    def test_the_failure_reason_is_the_message_the_donor_was_shown(self):
        pin_payments_settings(self, company_iban="")
        result, email = self.submit_donation_3479("Bank Transfer")
        row = self.one_row_3479(email)
        self.assertEqual(row.payment_failure_reason, result["message"])

    def test_ponto_not_configured_keeps_a_failed_row(self):
        self.assertFalse(
            any(m["id"] == PaymentHook.PONTO for m in PaymentHook.get_available_methods({})),
            "precondition: Ponto must be unavailable on this site",
        )
        result, email = self.submit_donation_3479("Ponto")
        self.assertFalse(result["success"], result)
        self.assert_failed_3479(email, "not available")

    def test_sepa_without_consent_keeps_a_failed_row(self):
        with patch.object(PaymentHook, "_get_sepa_config", return_value={"available": True}):
            result, email = self.submit_donation_3479("SEPA Direct Debit", donor_iban=self.iban)
        self.assertFalse(result["success"], result)
        self.assert_failed_3479(email)

    def test_sepa_method_not_offered_keeps_a_failed_row(self):
        with patch.object(PaymentHook, "_get_sepa_config", return_value={"available": False}):
            result, email = self.submit_donation_3479("SEPA Direct Debit", donor_iban=self.iban)
        self.assertFalse(result["success"], result)
        self.assert_failed_3479(email, "not available")

    def test_invalid_iban_refused_by_the_hook_keeps_a_failed_row(self):
        with patch.object(PaymentHook, "_get_sepa_config", return_value={"available": True}):
            result, email = self.submit_donation_3479("SEPA Direct Debit", donor_iban="NL00NOPE0000000000")
        self.assertFalse(result["success"], result)
        self.assert_failed_3479(email)

    def test_a_crashing_gateway_keeps_a_failed_row(self):
        with patch(
            "verenigingen.verenigingen_payments.hooks.payment_hook.PaymentGatewayFactory.get_gateway",
            side_effect=RuntimeError("gateway down"),
        ):
            result, email = self.submit_donation_3479("Cash")
        self.assertFalse(result["success"], result)
        self.assert_failed_3479(email)

    def test_the_mollie_path_refusal_keeps_a_failed_row(self):
        from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
            CompletePaymentService,
        )

        with patch.object(CompletePaymentService, "create_donation_payment", side_effect=RuntimeError("off")):
            result, email = self.submit_donation_3479("Mollie")
        self.assertFalse(result["success"], result)
        row = self.assert_failed_3479(email)
        self.assertEqual(row.status, "Promised")

    def test_a_service_crash_after_the_insert_keeps_a_failed_row(self):
        # Stand-in, stated: the availability lookup raises outside PaymentHook's own try block.
        with patch.object(PaymentHook, "get_available_methods", side_effect=RuntimeError("boom")):
            result, email = self.submit_donation_3479("Cash")
        self.assertFalse(result["success"], result)
        self.assertTrue(result["donation_created"])
        self.assert_failed_3479(email)

    # ---- controls: an accepted payment step must not be marked ----

    def test_control_an_available_method_is_not_marked_failed(self):
        pin_payments_settings(self, company_iban="NL91ABNA0417164300")
        for method in ("Bank Transfer", "Cash"):
            with self.subTest(method=method):
                result, email = self.submit_donation_3479(method)
                self.assertTrue(result["success"], result)
                row = self.one_row_3479(email)
                self.assertEqual(row.payment_failed, 0, row)
                self.assertFalse(row.payment_failure_reason)
                self.assertEqual(row.paid, 0)

    def test_control_the_failed_row_is_the_same_row_the_response_names(self):
        pin_payments_settings(self, company_iban="")
        result, email = self.submit_donation_3479("Bank Transfer")
        self.assertEqual(self.one_row_3479(email).name, result["donation_id"])

    def test_a_paid_save_clears_a_stale_failed_mark(self):
        pin_payments_settings(self, company_iban="")
        _result, email = self.submit_donation_3479("Bank Transfer")
        doc = frappe.get_doc("Donation", self.one_row_3479(email).name)
        doc.paid = 1
        doc.save()
        row = frappe.db.get_value("Donation", doc.name, FAILED_FIELDS, as_dict=True)
        self.assertEqual((row.paid, row.payment_failed), (1, 0))
        self.assertFalse(row.payment_failure_reason)

    def test_a_successful_retry_clears_the_failed_mark(self):
        """Stand-in, stated: the provider call is patched (first to refuse, then to accept)."""
        from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
            CompletePaymentService,
        )

        service = get_public_donation_service()
        with patch.object(CompletePaymentService, "create_donation_payment", side_effect=RuntimeError("off")):
            _result, email = self.submit_donation_3479("Mollie")
        row = self.assert_failed_3479(email)
        history = frappe.db.get_value(
            "Donation History", {"donation_reference": row.name}, "payment_failed"
        )
        self.assertEqual(history, 1)  # the Donor form shows the refused row as failed
        accepted = {"status": "redirect_required", "payment_url": "https://pay.example/3479"}
        with patch.object(CompletePaymentService, "create_donation_payment", return_value=accepted):
            with self._as_user("Guest"):
                url = service.retry_payment_impl(row.name, donor_email=email)
        self.assertEqual(url, "https://pay.example/3479")
        after = frappe.db.get_value("Donation", row.name, FAILED_FIELDS, as_dict=True)
        self.assertEqual(after.payment_failed, 0)
        self.assertFalse(after.payment_failure_reason)
        # The Donor form's row stops saying "payment failed" at the retry, not only at payment.
        self.assertEqual(
            frappe.db.get_value("Donation History", {"donation_reference": row.name}, "payment_failed"), 0
        )

    def test_on_payment_authorized_clears_the_failed_mark(self):
        pin_payments_settings(self, company_iban="")
        _result, email = self.submit_donation_3479("Bank Transfer")
        doc = frappe.get_doc("Donation", self.one_row_3479(email).name)
        doc.on_payment_authorized()
        row = frappe.db.get_value("Donation", doc.name, FAILED_FIELDS, as_dict=True)
        self.assertEqual((row.paid, row.payment_failed), (1, 0))
        self.assertFalse(row.payment_failure_reason)

    def test_control_saving_an_unpaid_failed_row_keeps_the_mark(self):
        """Staff editing the notes of a still-unpaid failed row must not wipe the mark."""
        pin_payments_settings(self, company_iban="")
        result, email = self.submit_donation_3479("Bank Transfer")
        doc = frappe.get_doc("Donation", self.one_row_3479(email).name)
        doc.donation_notes = "staff follow-up note"
        doc.save()
        row = frappe.db.get_value("Donation", doc.name, FAILED_FIELDS, as_dict=True)
        self.assertEqual((row.paid, row.payment_failed), (0, 1))
        self.assertEqual(row.payment_failure_reason, result["message"])

    # ---- the thank-you job is queued only after the payment step (#3479) ----

    def confirmation_jobs_3479(self, method, **extra):
        with patch("frappe.enqueue") as enqueue:
            result, email = self.submit_donation_3479(method, **extra)
        jobs = [
            c for c in enqueue.call_args_list if str(c.args[0] if c.args else c.kwargs.get("method", "")).endswith("send_donation_confirmation_email")
        ]
        return result, email, jobs

    def test_a_refused_submit_queues_no_confirmation_job(self):
        pin_payments_settings(self, company_iban="")
        result, _email, jobs = self.confirmation_jobs_3479("Bank Transfer")
        self.assertFalse(result["success"], result)
        self.assertEqual(jobs, [])

    def test_a_successful_submit_queues_exactly_one_confirmation_job(self):
        pin_payments_settings(self, company_iban="NL91ABNA0417164300")
        for method in ("Bank Transfer", "Cash"):
            with self.subTest(method=method):
                result, _email, jobs = self.confirmation_jobs_3479(method)
                self.assertTrue(result["success"], result)
                self.assertEqual(len(jobs), 1, jobs)
                self.assertEqual(jobs[0].kwargs["donation_id"], result["donation_id"])

    def test_a_successful_mollie_submit_queues_exactly_one_confirmation_job(self):
        from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
            CompletePaymentService,
        )

        accepted = {"status": "redirect_required", "payment_url": "https://pay.example/3479"}
        with patch.object(CompletePaymentService, "create_donation_payment", return_value=accepted):
            result, _email, jobs = self.confirmation_jobs_3479("Mollie")
        self.assertTrue(result["success"], result)
        self.assertEqual(len(jobs), 1, jobs)

    def test_control_a_staff_insert_still_queues_its_confirmation_job(self):
        donor = self.create_test_donor(donor_name="Staff Donor 3479")
        with patch("frappe.enqueue") as enqueue:
            doc = frappe.get_doc(
                {
                    "doctype": "Donation",
                    "donor": donor.name,
                    "donation_date": frappe.utils.today(),
                    "amount": 5,
                    "mode_of_payment": "Cash",
                }
            ).insert()
        jobs = [c for c in enqueue.call_args_list if str(c.args[0]).endswith("send_donation_confirmation_email")]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].kwargs["donation_id"], doc.name)

    # ---- the donor is thanked when a refused row later gets paid (#3479) ----

    def retry_jobs_3479(self, row_name, email):
        from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
            CompletePaymentService,
        )

        accepted = {"status": "redirect_required", "payment_url": "https://pay.example/3479"}
        with patch.object(CompletePaymentService, "create_donation_payment", return_value=accepted):
            with patch("frappe.enqueue") as enqueue:
                with self._as_user("Guest"):
                    get_public_donation_service().retry_payment_impl(row_name, donor_email=email)
        return [
            c for c in enqueue.call_args_list if str(c.args[0] if c.args else c.kwargs.get("method", "")).endswith("send_donation_confirmation_email")
        ]

    def test_a_successful_retry_of_a_failed_row_queues_the_confirmation_job(self):
        """Stand-in, stated: the provider call is patched (first to refuse, then to accept)."""
        from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
            CompletePaymentService,
        )

        with patch.object(CompletePaymentService, "create_donation_payment", side_effect=RuntimeError("off")):
            _result, email = self.submit_donation_3479("Mollie")
        row = self.assert_failed_3479(email)
        jobs = self.retry_jobs_3479(row.name, email)
        self.assertEqual(len(jobs), 1, jobs)
        self.assertEqual(jobs[0].kwargs["donation_id"], row.name)

    def test_control_a_retry_of_a_never_failed_row_queues_no_second_mail(self):
        from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
            CompletePaymentService,
        )

        accepted = {"status": "redirect_required", "payment_url": "https://pay.example/3479"}
        with patch.object(CompletePaymentService, "create_donation_payment", return_value=accepted):
            result, email = self.submit_donation_3479("Mollie")
        self.assertTrue(result["success"], result)
        row = self.one_row_3479(email)
        self.assertEqual(row.payment_failed, 0)
        self.assertEqual(self.retry_jobs_3479(row.name, email), [])

    # ---- the Mollie return write clears the mark by itself (#3479) ----

    def test_the_mollie_paid_webhook_clears_the_failed_mark_even_if_a_later_step_fails(self):
        """Stand-ins, stated: the Mollie client is a stub payment, and on_payment_authorized (which
        also clears the mark and would mask the write under test) is made to raise."""
        from types import SimpleNamespace

        from verenigingen.verenigingen_payments.utils.payment_gateways import MollieGateway

        pin_payments_settings(self, company_iban="")
        _result, email = self.submit_donation_3479("Bank Transfer")
        name = self.assert_failed_3479(email).name
        payment = SimpleNamespace(
            id="tr_3479",
            status="paid",
            amount=SimpleNamespace(currency="EUR", value="12.00"),
            metadata={"reference_doctype": "Donation", "reference_docname": name},
            is_paid=lambda: True,
        )
        gateway = MollieGateway.__new__(MollieGateway)
        gateway.client = SimpleNamespace(payments=SimpleNamespace(get=lambda _id: payment))
        donation_class = type(frappe.get_doc("Donation", name))
        with patch.object(donation_class, "on_payment_authorized", side_effect=RuntimeError("boom")):
            gateway.handle_webhook({"id": "tr_3479"})
        row = frappe.db.get_value("Donation", name, FAILED_FIELDS, as_dict=True)
        self.assertEqual((row.paid, row.payment_failed), (1, 0), row)
        self.assertFalse(row.payment_failure_reason)
