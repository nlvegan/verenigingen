"""#3900 (server half): the SEPA-country rule at each entry point that creates a mandate or a
direct debit, and a non-breaking space ending up clean wherever an IBAN is stored or sent.

Probe shortcuts, said once: a stored Member's IBAN / payment method are written with
``db.set_value`` to stand in for data that predates the rule; the Mollie SDK and the Ponto HTTP
client are replaced by recorders at the external boundary, never the code under test.
"""

from unittest.mock import MagicMock

import frappe
from frappe.utils import today

from verenigingen.api import mollie_payment
from verenigingen.api.member import sepa_api
from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import hash_consent_text
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.utils.validation.iban_validator import (
    calculate_iban_checksum,
    generate_test_iban,
    validate_sepa_iban,
)

NBSP = "\u00a0"


def _valid_iban_3900e(country, bban):
    return f"{country}{calculate_iban_checksum(country, '', bban)}{bban}"


US_IBAN = _valid_iban_3900e("US", "0123456789012345678")
BR_IBAN = _valid_iban_3900e("BR", "00360305000010009795493C1")
EE_IBAN = _valid_iban_3900e("EE", "2200221020145685")


def _nbsp_iban_3900(iban):
    return NBSP.join(iban[i : i + 4] for i in range(0, len(iban), 4))


class TestMandateEntryPointsRefuseNonSepa3900(PortalSelfServiceTestMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(birth_date="1990-01-01")
        self.user = self._link_member_to_user(self.member)

    def _setup_dd_3900(self, iban):
        text = consent_module.get_mandate_consent_text()
        with self._as_user(self.user.name):
            return sepa_api.setup_sepa_direct_debit(
                iban=iban,
                account_holder_name="Test Holder",
                consent=1,
                consent_text_hash=hash_consent_text(text),
            )

    def test_setup_sepa_direct_debit_refuses_a_non_sepa_iban_and_writes_nothing(self):
        before = frappe.db.count("SEPA Mandate", {"member": self.member.name})
        result = self._setup_dd_3900(_nbsp_iban_3900(US_IBAN))
        self.assertFalse(result["success"])
        # exactly the validator's own refusal: a later layer (the mandate document) would refuse too,
        # with a different text, so this fails if the endpoint's own check is removed
        self.assertEqual(result["error"], validate_sepa_iban(US_IBAN)["message"])
        self.assertEqual(frappe.db.count("SEPA Mandate", {"member": self.member.name}), before)

    def test_setup_sepa_direct_debit_control_a_sepa_iban_creates_the_mandate(self):
        result = self._setup_dd_3900(_nbsp_iban_3900(generate_test_iban("TEST", "3333333333")))
        self.assertTrue(result["success"], result)
        stored = frappe.db.get_value("SEPA Mandate", {"member": self.member.name}, "iban")
        self.assertNotIn(NBSP, stored)

    def test_update_mollie_bank_account_refuses_a_non_sepa_iban(self):
        with self._as_user(self.user.name):
            refused = mollie_payment.update_mollie_bank_account(iban=BR_IBAN, account_holder_name="Test Holder")
            control = mollie_payment.update_mollie_bank_account(iban=EE_IBAN, account_holder_name="Test Holder")
        self.assertEqual(refused["status"], "error")
        self.assertIn("BR", refused["message"])
        # control: a SEPA IBAN passes the IBAN gate and stops later, on the missing subscription
        self.assertIn("No active Mollie subscription", control["message"])


class TestMemberDirectDebitRule3900(EnhancedTestCase):
    def _stored_member_3900(self, iban, payment_method, spaced=False):
        member = self.create_test_member(birth_date="1990-01-01")
        frappe.db.set_value(
            "Member",
            member.name,
            {
                "iban": _nbsp_iban_3900(iban).replace(NBSP, " ") if spaced else iban,
                "payment_method": payment_method,
                "bank_account_name": "Test Holder",
            },
        )
        return frappe.get_doc("Member", member.name)

    def test_switching_to_direct_debit_on_an_unchanged_non_sepa_iban_is_refused(self):
        member = self._stored_member_3900(US_IBAN, "Bank Transfer")
        member.payment_method = "SEPA Direct Debit"
        with self.assertRaises(frappe.ValidationError):
            member.save()

    def test_spacing_of_the_stored_value_does_not_decide(self):
        member = self._stored_member_3900(US_IBAN, "Bank Transfer", spaced=True)
        member.payment_method = "SEPA Direct Debit"
        with self.assertRaises(frappe.ValidationError):
            member.save()

    def test_a_member_already_on_direct_debit_with_the_same_iban_still_saves(self):
        for spaced in (False, True):
            with self.subTest(spaced=spaced):
                member = self._stored_member_3900(US_IBAN, "SEPA Direct Debit", spaced=spaced)
                member.notes = f"touched {spaced}"
                member.save()

    def test_unrelated_edit_of_a_member_on_direct_debit_with_a_stored_non_sepa_iban_saves(self):
        member = self._stored_member_3900(US_IBAN, "SEPA Direct Debit")
        member.contact_number = "0612345678"
        member.save()

    def test_a_member_on_direct_debit_with_a_stored_non_sepa_iban_can_switch_to_bank_transfer(self):
        other = frappe.db.get_value("Mode of Payment", {"name": ["!=", "SEPA Direct Debit"]}, "name")
        if not other:
            mode = frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": "Bank Transfer"}).insert()
            self.track_doc("Mode of Payment", mode.name)
            other = mode.name
        member = self._stored_member_3900(US_IBAN, "SEPA Direct Debit")
        member.payment_method = other
        member.save()

    def test_changing_the_iban_to_another_non_sepa_one_on_direct_debit_is_refused(self):
        member = self._stored_member_3900(US_IBAN, "SEPA Direct Debit")
        member.iban = BR_IBAN
        with self.assertRaises(frappe.ValidationError):
            member.save()


class TestFinalStatusMandatesAreHistory3900(EnhancedTestCase):
    def _insert_mandate_3900(self, status, iban=US_IBAN):
        member = self.create_test_member(birth_date="1990-01-01")
        doc = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "mandate_id": f"TEST-3900-{frappe.generate_hash(length=8)}",
                "member": member.name,
                "account_holder_name": member.full_name,
                "iban": iban,
                "sign_date": today(),
                "status": status,
                "mandate_type": "RCUR",
                "scheme": "SEPA",
                "used_for_memberships": 1,
            }
        )
        doc.insert()
        self.track_doc("SEPA Mandate", doc.name)
        return doc

    def test_a_cancelled_or_expired_mandate_imported_as_history_is_accepted(self):
        for status in ("Cancelled", "Expired"):
            with self.subTest(status=status):
                self.assertEqual(self._insert_mandate_3900(status).status, status)

    def test_an_active_or_draft_mandate_on_a_non_sepa_iban_is_refused(self):
        for status in ("Active", "Draft"):
            with self.subTest(status=status), self.assertRaises(frappe.ValidationError):
                self._insert_mandate_3900(status)

    def test_a_cancelled_history_mandate_cannot_be_reactivated(self):
        mandate = self._insert_mandate_3900("Cancelled")
        mandate.status = "Active"
        with self.assertRaises(frappe.ValidationError):
            mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Cancelled")

    def test_an_active_mandate_cannot_be_changed_to_a_non_sepa_iban(self):
        mandate = self._insert_mandate_3900("Active", iban=EE_IBAN)
        mandate.iban = US_IBAN
        with self.assertRaises(frappe.ValidationError):
            mandate.save()


class TestIngCheckoutMandateRule3900(EnhancedTestCase):
    def _ing_3900(self, iban, stored_iban=None):
        doc = frappe.new_doc("ING Checkout Mandate")
        doc.debtor_iban = iban
        if stored_iban is not None:
            doc.set("__islocal", 0)
            doc._doc_before_save = frappe._dict(debtor_iban=stored_iban)
        return doc

    def test_a_new_non_sepa_iban_is_refused(self):
        with self.assertRaises(frappe.ValidationError):
            self._ing_3900(US_IBAN)._validate_iban()

    def test_a_changed_non_sepa_iban_is_refused(self):
        with self.assertRaises(frappe.ValidationError):
            self._ing_3900(BR_IBAN, stored_iban=EE_IBAN)._validate_iban()

    def test_an_unchanged_stored_non_sepa_iban_still_saves(self):
        self._ing_3900(US_IBAN, stored_iban=US_IBAN)._validate_iban()

    def test_a_new_sepa_iban_is_accepted_and_stored_clean(self):
        doc = self._ing_3900(_nbsp_iban_3900(EE_IBAN))
        doc._validate_iban()
        self.assertEqual(doc.debtor_iban, EE_IBAN)


class TestNonBreakingSpaceEndsUpClean3900(EnhancedTestCase):
    """One row per path that validates an IBAN and then stores or sends the string."""

    def test_api_validator_returns_the_clean_iban(self):
        from verenigingen.utils.validation.api_validators import APIValidator

        self.assertEqual(APIValidator.validate_iban(_nbsp_iban_3900(EE_IBAN)), EE_IBAN)

    def test_sepa_batch_invoice_validation_returns_the_clean_iban(self):
        from verenigingen.verenigingen_payments.utils.sepa_input_validation import SEPAInputValidator

        invoice = {
            "invoice": "SINV-3900",
            "amount": 10,
            "iban": _nbsp_iban_3900(EE_IBAN),
            "member_name": "Test Holder",
            "mandate_reference": "MAND-3900-0001",
        }
        result = SEPAInputValidator.validate_single_invoice(invoice)
        self.assertEqual(result["cleaned_invoice"].get("iban"), EE_IBAN, result)

    def test_payment_validation_service_returns_the_clean_iban(self):
        from verenigingen.services.payment.validation_service import get_payment_validation_service

        result = get_payment_validation_service().validate_iban_with_context(_nbsp_iban_3900(EE_IBAN))
        self.assertEqual(result.data["iban_clean"], EE_IBAN)

    def test_ponto_payment_request_stores_the_clean_creditor_iban(self):
        doc = frappe.new_doc("Ponto Payment Request")
        doc.creditor_iban = _nbsp_iban_3900(EE_IBAN)
        doc.validate_iban()
        self.assertEqual(doc.creditor_iban, EE_IBAN)

    def test_ponto_payment_link_stores_the_clean_creditor_iban(self):
        doc = frappe.new_doc("Ponto Payment Link")
        doc.creditor_name = "Test Creditor"
        doc.creditor_iban = _nbsp_iban_3900(EE_IBAN)
        doc.validate_creditor()
        self.assertEqual(doc.creditor_iban, EE_IBAN)

    def test_payments_settings_store_the_clean_company_iban(self):
        doc = frappe.new_doc("Verenigingen Payments Settings")
        doc.company_iban = _nbsp_iban_3900(EE_IBAN)
        doc._validate_sepa_configuration()
        self.assertEqual(doc.company_iban, EE_IBAN)

    def test_ponto_payment_client_sends_the_clean_iban(self):
        from verenigingen.verenigingen_payments.ponto.clients.payment_client import PontoPaymentClient

        client = PontoPaymentClient.__new__(PontoPaymentClient)
        client._client = MagicMock()
        client._client.post.return_value = {"data": {}}
        try:
            client.create_payment("acc", 10.0, "EUR", "Creditor", _nbsp_iban_3900(EE_IBAN), "ref")
        except Exception:  # the fake response is too sparse to parse; the request was already sent
            pass
        payload = client._client.post.call_args.kwargs["data"]
        self.assertEqual(payload["data"]["attributes"]["creditorAccountReference"], EE_IBAN)

    def test_mollie_debug_mandate_is_created_with_the_clean_iban_and_refuses_non_sepa(self):
        from verenigingen.services.mollie_debug_service import MollieDebugService

        service = MollieDebugService.__new__(MollieDebugService)
        service.mollie_client = MagicMock()
        service.audit_trail = MagicMock()
        service.logger = MagicMock()
        customer = service.mollie_client.sdk_client.customers.get.return_value
        try:
            service.create_mandate("cst_x", "Test Holder", _nbsp_iban_3900(EE_IBAN))
        except Exception:  # the fake mandate object is not fully shaped; the create call was already made
            pass
        sent = customer.mandates.create.call_args.args[0]
        self.assertEqual(sent["consumerAccount"], EE_IBAN)
        customer.mandates.create.reset_mock()
        with self.assertRaises(ValueError):
            service.create_mandate("cst_x", "Test Holder", US_IBAN)
        customer.mandates.create.assert_not_called()

    def test_mollie_webhook_links_the_clean_iban_to_the_customer(self):
        from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import (
            DuesPaymentProcessor,
        )

        member = self.create_test_member(birth_date="1990-01-01")
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": f"Test Customer 3900 {frappe.generate_hash(length=6)}",
                "customer_type": "Individual",
            }
        ).insert()
        self.track_doc("Customer", customer.name)
        frappe.db.set_value("Member", member.name, {"customer": customer.name, "iban": ""})
        details = {"consumerName": "Test Holder", "consumerAccount": _nbsp_iban_3900(EE_IBAN)}
        payment = frappe._dict(details=details)
        DuesPaymentProcessor.__new__(DuesPaymentProcessor)._extract_and_save_consumer_bank_data(
            member.name, payment
        )
        stored = frappe.db.get_value("Bank Account", {"party": customer.name}, "iban")
        self.assertEqual(stored, EE_IBAN)

    def test_donation_mandate_setup_refuses_a_non_sepa_iban_with_the_real_message(self):
        from verenigingen.verenigingen_payments.utils.payment_gateways import SEPAGateway

        donation = frappe._dict(doctype="Donation", name="DON-3900")
        result = SEPAGateway().process_payment(donation, {"donor_iban": _nbsp_iban_3900(US_IBAN)})
        self.assertEqual(result["status"], "error")
        self.assertIn("US", result["message"])
        self.assertIn("SEPA", result["message"])
