"""Amount limits of the public donation form (minimum and maximum per online payment).

The limits are enforced on the server for every public entry point (one-off and recurring, per
payment) and come from Verenigingen Settings. Staff-entered donations, bank-transfer imports and the
retry of an existing donation are not limited.

Real flow: the whitelisted ``submit_donation`` as Guest. The only fake is the Mollie boundary
(a recording stand-in for the Mollie payment service), which never calls Mollie.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.donation_form_data import make_donation_form_data
from verenigingen.tests.support.recording_mollie_payment_service import (
    MOLLIE_PAYMENT_SERVICE_PATH,
    REDIRECT_URL,
    RecordingMolliePaymentService,
)

MIN_FIELD = "online_donation_minimum_amount"
MAX_FIELD = "online_donation_maximum_amount"


class TestOnlineDonationLimits(EnhancedTestCase):
    def setUp(self):
        self._original_user = frappe.session.user
        super().setUp()
        # Rolled back with the test: the limits read the stored values in this transaction
        frappe.db.set_single_value("Verenigingen Settings", MIN_FIELD, 1)
        frappe.db.set_single_value("Verenigingen Settings", MAX_FIELD, 10000)

    def tearDown(self):
        frappe.set_user(self._original_user)
        super().tearDown()

    def _submit_online_g32(self, amount, **overrides):
        from verenigingen.templates.pages.donate import submit_donation

        form = make_donation_form_data(
            label="Limit Donor", payment_key="payment_method", amount=amount, **overrides
        )
        frappe.set_user("Guest")
        try:
            result = submit_donation(**form)
        finally:
            frappe.set_user(self._original_user)
        return form, result


    def _assert_refused_g32(self, amount, expected_text, **overrides):
        donations_before = frappe.db.count("Donation")
        form, result = self._submit_online_g32(amount, **overrides)
        self.assertFalse(result.get("success"), f"{amount} was accepted: {result}")
        self.assertIn(expected_text, result.get("message", ""))
        self.assertFalse(result.get("donation_id"))
        self.assertEqual(frappe.db.count("Donor", {"donor_email": form["donor_email"]}), 0)
        self.assertEqual(frappe.db.count("Donation"), donations_before)

    def _assert_accepted_g32(self, amount, **overrides):
        form, result = self._submit_online_g32(amount, **overrides)
        self.assertTrue(result.get("success"), f"{amount} was refused: {result}")
        donation = frappe.get_doc("Donation", result["donation_id"])
        self.assertEqual(donation.amount, float(amount))
        return donation

    # ---- minimum ------------------------------------------------------

    def test_amounts_below_the_minimum_are_refused_with_the_limit_named(self):
        self._assert_refused_g32("0.01", "1.00")
        self._assert_refused_g32("0.99", "1.00")

    def test_the_minimum_itself_is_accepted(self):
        self._assert_accepted_g32("1.00")

    # ---- maximum ------------------------------------------------------

    def test_amounts_above_the_maximum_are_refused_with_the_limit_named(self):
        self._assert_refused_g32("10000.01", "10000.00")
        self._assert_refused_g32("99999999", "10000.00")

    def test_the_maximum_itself_is_accepted(self):
        self._assert_accepted_g32("10000.00")

    def test_a_recurring_donation_is_limited_per_payment(self):
        RecordingMolliePaymentService.reset()
        with patch(MOLLIE_PAYMENT_SERVICE_PATH, RecordingMolliePaymentService):
            self._assert_refused_g32(
                "10000.01", "10000.00", donation_status="Recurring", payment_method="Mollie"
            )
            self.assertEqual(RecordingMolliePaymentService.reached, [], "a refused amount reached Mollie")
            self._assert_accepted_g32("10000.00", donation_status="Recurring", payment_method="Mollie")
        self.assertEqual(len(RecordingMolliePaymentService.reached), 1)

    def test_the_campaign_page_endpoint_is_limited_too(self):
        from verenigingen.api.donation_api import process_campaign_donation

        form = make_donation_form_data(label="Limit Donor", payment_key="payment_method", amount="10000.01")
        frappe.set_user("Guest")
        try:
            result = process_campaign_donation(**form)
        finally:
            frappe.set_user(self._original_user)
        self.assertFalse(result.get("success"), result)
        self.assertIn("10000.00", result.get("message", ""))
        self.assertEqual(frappe.db.count("Donor", {"donor_email": form["donor_email"]}), 0)

    # ---- decimals -----------------------------------------------------

    def test_an_amount_with_more_than_two_decimals_is_refused_not_rounded(self):
        self._assert_refused_g32("25.007", "two decimals")
        self._assert_accepted_g32("25.5")

    # ---- not a number -------------------------------------------------

    def test_amounts_that_are_not_finite_numbers_are_refused(self):
        for text in ("nan", "inf", "-5", "abc"):
            donations_before = frappe.db.count("Donation")
            _form, result = self._submit_online_g32(text)
            self.assertFalse(result.get("success"), f"{text!r} was accepted: {result}")
            self.assertEqual(frappe.db.count("Donation"), donations_before)

    # ---- settings drive the limits -----------------------------------

    def test_an_empty_or_zero_maximum_means_no_maximum(self):
        for value in (0, None):
            frappe.db.set_single_value("Verenigingen Settings", MAX_FIELD, value)
            self._assert_accepted_g32("20000.00")

    def test_an_empty_minimum_means_more_than_zero(self):
        frappe.db.set_single_value("Verenigingen Settings", MIN_FIELD, 0)
        self._assert_accepted_g32("0.01")
        self._assert_refused_g32("0", "greater than zero")

    def test_changed_settings_move_both_limits(self):
        frappe.db.set_single_value("Verenigingen Settings", MIN_FIELD, 5)
        frappe.db.set_single_value("Verenigingen Settings", MAX_FIELD, 50)
        self._assert_refused_g32("4.99", "5.00")
        self._assert_refused_g32("50.01", "50.00")
        self._assert_accepted_g32("50.00")

    def test_a_site_that_never_stored_the_fields_gets_the_shipped_defaults(self):
        frappe.db.sql(
            "delete from `tabSingles` where doctype = 'Verenigingen Settings' and field in (%s, %s)",
            (MIN_FIELD, MAX_FIELD),
        )
        self._assert_refused_g32("0.50", "1.00")
        self._assert_refused_g32("10000.01", "10000.00")

    # ---- how the amount is written -------------------------------------

    def test_a_comma_decimal_is_refused_rather_than_read_as_thousands(self):
        self._assert_refused_g32("25,50", "valid donation amount")
        self._assert_refused_g32("1,00", "valid donation amount")

    def test_surrounding_spaces_and_exponent_notation_are_read_as_the_number_they_are(self):
        self.assertEqual(self._assert_accepted_g32(" 25 ").amount, 25)
        self.assertEqual(self._assert_accepted_g32("1e2").amount, 100)

    # ---- settings: never-saved defaults, validation --------------------------

    def _settings_row_g32(self, fieldname):
        rows = frappe.db.sql(
            "select value from `tabSingles` where doctype = 'Verenigingen Settings' and field = %s",
            (fieldname,),
        )
        return rows[0][0] if rows else "<no row>"

    def _save_settings_unrelated_g32(self):
        settings = frappe.get_doc("Verenigingen Settings")
        settings.save()

    def test_an_unrelated_save_gives_never_stored_limits_their_defaults(self):
        frappe.db.sql(
            "delete from `tabSingles` where doctype = 'Verenigingen Settings' and field in (%s, %s)",
            (MIN_FIELD, MAX_FIELD),
        )
        self._save_settings_unrelated_g32()
        self.assertEqual(
            (float(self._settings_row_g32(MIN_FIELD)), float(self._settings_row_g32(MAX_FIELD))),
            (1.0, 10000.0),
        )
        self._assert_refused_g32("10000.01", "10000.00")

    def test_an_explicit_zero_maximum_survives_later_saves(self):
        frappe.db.set_single_value("Verenigingen Settings", MAX_FIELD, 0)
        self._save_settings_unrelated_g32()
        self._save_settings_unrelated_g32()
        self.assertEqual(float(self._settings_row_g32(MAX_FIELD)), 0.0)
        self._assert_accepted_g32("20000.00")

    def test_a_freshly_created_settings_document_starts_with_the_defaults(self):
        fresh = frappe.new_doc("Verenigingen Settings")
        self.assertEqual((fresh.get(MIN_FIELD), fresh.get(MAX_FIELD)), (1, 10000))

    def test_the_limits_cannot_be_negative_or_inverted(self):
        for minimum, maximum in ((-1, 100), (1, -5), (50, 10)):
            settings = frappe.get_doc("Verenigingen Settings")
            settings.set(MIN_FIELD, minimum)
            settings.set(MAX_FIELD, maximum)
            with self.assertRaises(frappe.ValidationError, msg=f"{minimum}/{maximum} was accepted"):
                settings.save()
        settings = frappe.get_doc("Verenigingen Settings")
        settings.set(MIN_FIELD, 5)
        settings.set(MAX_FIELD, 0)
        settings.save()  # control: no maximum is allowed

    # ---- the form shows the same limits -------------------------------

    def test_the_form_context_carries_the_limits_the_server_enforces(self):
        from verenigingen.templates.pages.donate import get_context

        frappe.db.set_single_value("Verenigingen Settings", MIN_FIELD, 7)
        frappe.db.set_single_value("Verenigingen Settings", MAX_FIELD, 700)
        original_form_dict = frappe.form_dict
        frappe.form_dict = frappe._dict()
        try:
            context = get_context(frappe._dict())
        finally:
            frappe.form_dict = original_form_dict
        self.assertEqual(context.settings["online_donation_minimum_amount"], 7)
        self.assertEqual(context.settings["online_donation_maximum_amount"], 700)

    # ---- not limited ---------------------------------------------------

    def test_staff_entered_and_bank_transfer_donations_are_not_limited(self):
        from verenigingen.services.donation.financial_service import DonationFinancialService

        donor = self.create_test_donor(donor_email=f"limit-{frappe.generate_hash()[:8]}@example.com")
        donation = DonationFinancialService().create_donation_from_bank_transfer(
            donor=donor.name, amount=50000, date=frappe.utils.today(), bank_reference="LIMIT-NOT-APPLIED"
        )
        self.assertEqual(donation.amount, 50000)

    def test_retrying_an_existing_large_donation_is_not_limited(self):
        from verenigingen.services.donation.public_donation_service import get_public_donation_service

        donor = self.create_test_donor(donor_email=f"limit-{frappe.generate_hash()[:8]}@example.com")
        donation = frappe.get_doc(
            {
                "doctype": "Donation",
                "donor": donor.name,
                "donation_date": frappe.utils.today(),
                "amount": 20000,
                "mode_of_payment": "Mollie",
                "status": "One-time",
                "donation_purpose_type": "General",
                "paid": 0,
            }
        ).insert()
        RecordingMolliePaymentService.reset()
        with patch(MOLLIE_PAYMENT_SERVICE_PATH, RecordingMolliePaymentService):
            url = get_public_donation_service().retry_payment_impl(donation.name, donor.donor_email)
        self.assertEqual(url, REDIRECT_URL)
        self.assertEqual([name for name, _form in RecordingMolliePaymentService.reached], [donation.name])
