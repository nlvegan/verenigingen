"""Server-side validation of the short membership application form."""

import frappe
from frappe.utils import getdate, nowdate

from verenigingen.services.member.application import short_application_validation as sav
from verenigingen.tests.utils.application_door_fixture import ApplicationDoorMixin
from verenigingen.tests.utils.base import VereningingenUnitTestCase

SHAPE_PAYER_IBAN = "NL91ABNA0417164300"


class TestShortApplicationValidation(ApplicationDoorMixin, VereningingenUnitTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

    def setUp(self):
        super().setUp()
        self.membership_type = self.create_test_membership_type()
        self.set_home_country()
        template = frappe.db.get_value(
            "Membership Dues Schedule",
            {"is_template": 1, "membership_type": self.membership_type.name},
            "name",
        )
        self.template_minimum = 2.5
        self.postal_minimum = 5.0
        # The auto-made template is Annual; the door's monthly slot takes only a Monthly one.
        frappe.db.set_value(
            "Membership Dues Schedule",
            template,
            {"minimum_amount": self.template_minimum, "billing_frequency": "Monthly"},
        )
        self.template = template
        self.door = self._door(
            monthly_dues_template=template, postal_minimum_monthly=self.postal_minimum
        )
        self.housemate_door = self._door(form_shape="Housemate", monthly_dues_template=None)
        self.reason = self._master("Membership Join Reason", "reason")
        self.source = self._master("Membership Referral Source", "source")

    def _master(self, doctype, field, enabled=1):
        doc = frappe.get_doc(
            {"doctype": doctype, field: f"Test {frappe.generate_hash(length=8)}", "enabled": enabled}
        ).insert()
        self.track_doc(doctype, doc.name)
        return doc.name

    def _validation_data(self, **overrides):
        data = {
            "first_name": "  Anna ",
            "tussenvoegsel": "van",
            "last_name": "Berg",
            "email": " Anna@Example.ORG ",
            "mobile_no": "+31612345678",
            "address_line1": "Kerkstraat",
            "postal_code": "1234AB",
            "house_number": "12",
            "house_number_addition": "A",
            "city": "Utrecht",
            "country": "Netherlands",
            "frequency": "Monthly",
            "amount": "7.50",
            "magazine_delivery": "Digitaal",
            "starter_guide_delivery": "Geen",
            "iban": SHAPE_PAYER_IBAN,
            "bank_account_name": "A. van Berg",
            "consent": "1",
            "birth_year": "1990",
            "join_reasons": [self.reason],
            "referral_source": self.source,
            "website": "",
        }
        data.update(overrides)
        return data

    def _housemate_data(self, **overrides):
        data = self._validation_data(
            housemate_of_name="Piet Payer", housemate_confirmed="1", amount="", iban="", consent=""
        )
        data.update(overrides)
        return data

    def test_valid_regular_payload_is_cleaned(self):
        cleaned = sav.validate_short_application(self.door, self._validation_data())
        self.assertEqual(cleaned["selected_dues_schedule"], self.template)
        self.assertEqual(cleaned["email"], "anna@example.org")
        self.assertEqual(cleaned["first_name"], "Anna")
        self.assertEqual(cleaned["amount"], 7.5)
        self.assertEqual(cleaned["frequency"], "Monthly")
        self.assertEqual(cleaned["consent_text_version"], sav.CONSENT_TEXT_VERSION)
        self.assertTrue(cleaned["consent_given_at"])
        self.assertEqual(cleaned["join_reasons"], [self.reason])
        self.assertEqual(cleaned["referral_source"], self.source)
        self.assertEqual(cleaned["birth_year"], 1990)
        self.assertNotIn("website", cleaned)

    def test_monthly_without_iban_refused(self):
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(iban=""))

    def test_invalid_iban_refused(self):
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(iban="NL00BOGUS0000000000"))

    def test_amount_below_template_minimum_refused(self):
        amount = self.template_minimum - 0.01
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(amount=str(amount)))
        # Exactly the minimum is accepted.
        cleaned = sav.validate_short_application(self.door, self._validation_data(amount=str(self.template_minimum)))
        self.assertEqual(cleaned["amount"], self.template_minimum)

    def test_amount_below_postal_minimum_refused_when_papier(self):
        amount = (self.template_minimum + self.postal_minimum) / 2
        self.assertGreaterEqual(amount, self.template_minimum)
        self.assertLess(amount, self.postal_minimum)
        for kwargs in (
            {"magazine_delivery": "Papier"},
            {"starter_guide_delivery": "Beide"},
        ):
            with self.assertRaises(frappe.ValidationError):
                sav.validate_short_application(self.door, self._validation_data(amount=str(amount), **kwargs))
        cleaned = sav.validate_short_application(
            self.door, self._validation_data(amount=str(amount), magazine_delivery="Digitaal")
        )
        self.assertEqual(cleaned["amount"], amount)
        cleaned = sav.validate_short_application(
            self.door, self._validation_data(amount=str(self.postal_minimum), magazine_delivery="Papier")
        )
        self.assertEqual(cleaned["amount"], self.postal_minimum)

    def test_hidden_delivery_question_counts_as_not_postal(self):
        door = self._door(
            monthly_dues_template=self.template,
            postal_minimum_monthly=self.postal_minimum,
            hidden_questions=[{"question": "magazine_delivery"}, {"question": "starter_guide_delivery"}],
        )
        amount = (self.template_minimum + self.postal_minimum) / 2
        cleaned = sav.validate_short_application(
            door, self._validation_data(amount=str(amount), magazine_delivery="Papier", country="Belgium")
        )
        self.assertNotIn("magazine_delivery", cleaned)
        self.assertNotIn("starter_guide_delivery", cleaned)

    def test_papier_refused_for_non_nl_address(self):
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(
                self.door, self._validation_data(country="Belgium", starter_guide_delivery="Beide")
            )
        cleaned = sav.validate_short_application(self.door, self._validation_data(country="Belgium"))
        self.assertEqual(cleaned["country"], "Belgium")

    def test_paper_delivery_follows_the_home_country_setting_3438(self):
        self.set_home_country("Belgium")
        cleaned = sav.validate_short_application(
            self.door, self._validation_data(country="Belgium", magazine_delivery="Papier")
        )
        self.assertEqual(cleaned["magazine_delivery"], "Papier")
        # Control: the former hardcoded country is now abroad, and refused.
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(
                self.door, self._validation_data(country="Netherlands", magazine_delivery="Papier")
            )

    def test_paper_delivery_in_netherlands_unchanged_when_it_is_the_home_country_3438(self):
        self.set_home_country("Netherlands")
        cleaned = sav.validate_short_application(
            self.door, self._validation_data(country="Netherlands", starter_guide_delivery="Beide")
        )
        self.assertEqual(cleaned["starter_guide_delivery"], "Beide")
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(
                self.door, self._validation_data(country="Belgium", starter_guide_delivery="Beide")
            )

    def test_paper_delivery_refused_everywhere_without_a_home_country_3438(self):
        self.set_home_country("")
        for country in ("Netherlands", "Belgium"):
            with self.subTest(country=country):
                with self.assertRaises(frappe.ValidationError) as ctx:
                    sav.validate_short_application(
                        self.door, self._validation_data(country=country, magazine_delivery="Papier")
                    )
                self.assertIn("home country", str(ctx.exception))
        # Control: digital delivery needs no home country.
        cleaned = sav.validate_short_application(self.door, self._validation_data(country="Belgium"))
        self.assertEqual(cleaned["magazine_delivery"], "Digitaal")

    def test_unanswered_delivery_question_refused(self):
        # #1968: a missing answer used to become "Geen", and approval wrote it over a reapplying Member's
        # delivery. Delivery also sets the fee minimum, so an unanswered question is refused, never guessed.
        for question in ("magazine_delivery", "starter_guide_delivery"):
            for blank in (None, "", "  "):
                with self.subTest(question=question, blank=blank):
                    data = self._validation_data()
                    if blank is None:
                        data.pop(question)
                    else:
                        data[question] = blank
                    with self.assertRaisesRegex(frappe.ValidationError, "delivery option"):
                        sav.validate_short_application(self.door, data)

    def test_housemate_form_records_no_delivery(self):
        # The Housemate form never renders the delivery questions, so it has no answer to record: a posted
        # value is dropped like a hidden question's, and nothing defaults to "Geen" (#1968).
        cleaned = sav.validate_short_application(
            self.housemate_door, self._housemate_data(magazine_delivery="Papier", starter_guide_delivery="")
        )
        self.assertNotIn("magazine_delivery", cleaned)
        self.assertNotIn("starter_guide_delivery", cleaned)
        self.assertEqual(cleaned["housemate_of_name"], "Piet Payer")  # control: the payload was accepted

    def test_frequency_without_door_template_refused(self):
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(frequency="Annual", iban=""))

    def test_missing_required_field_refused(self):
        for field in ("first_name", "last_name", "email", "address_line1", "postal_code", "city", "country"):
            with self.subTest(field=field):
                for blank in ("", "   ", None):
                    with self.assertRaises(frappe.ValidationError):
                        sav.validate_short_application(self.door, self._validation_data(**{field: blank}))

    def test_invalid_email_refused(self):
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(email="not-an-email"))

    def test_regular_without_consent_refused(self):
        for value in ("", "0", 0, None, False):
            with self.assertRaises(frappe.ValidationError):
                sav.validate_short_application(self.door, self._validation_data(consent=value))

    def test_consent_accepts_form_truthy_values(self):
        for value in ("1", 1, True):
            sav.validate_short_application(self.door, self._validation_data(consent=value))

    def test_housemate_requires_payer_name_and_confirmation(self):
        cleaned = sav.validate_short_application(self.housemate_door, self._housemate_data())
        self.assertEqual(cleaned["housemate_of_name"], "Piet Payer")
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.housemate_door, self._housemate_data(housemate_of_name=" "))
        for value in ("", "0", None):
            with self.assertRaises(frappe.ValidationError):
                sav.validate_short_application(
                    self.housemate_door, self._housemate_data(housemate_confirmed=value)
                )

    def test_housemate_ignores_amount_and_iban(self):
        cleaned = sav.validate_short_application(
            self.housemate_door,
            self._housemate_data(amount="99", iban=SHAPE_PAYER_IBAN, frequency="Monthly", consent="1"),
        )
        for key in ("amount", "selected_dues_schedule", "iban", "frequency", "consent_given_at"):
            self.assertNotIn(key, cleaned)

    def test_regular_ignores_housemate_fields(self):
        cleaned = sav.validate_short_application(
            self.door, self._validation_data(housemate_of_name="X", housemate_confirmed="1")
        )
        self.assertNotIn("housemate_of_name", cleaned)

    def test_hidden_question_values_are_dropped(self):
        door = self._door(
            monthly_dues_template=self.template, hidden_questions=[{"question": "birth_year"}]
        )
        cleaned = sav.validate_short_application(door, self._validation_data(birth_year=1990))
        self.assertNotIn("birth_year", cleaned)
        # Control: a door that hides nothing keeps it.
        self.assertEqual(sav.validate_short_application(self.door, self._validation_data(birth_year=1990))["birth_year"], 1990)

    def test_preset_referral_source_is_stored_and_submitted_answers_dropped(self):
        """#3451: a door that presets the source stores it and drops what the form posted, as a hidden
        question drops its values."""
        preset = self._master("Membership Referral Source", "source")
        door = self._door(monthly_dues_template=self.template, preset_referral_source=preset)
        posted = self._validation_data(referral_source=self.source, referral_source_other="een vriend")

        cleaned = sav.validate_short_application(door, posted)

        self.assertEqual(cleaned["referral_source"], preset)
        self.assertNotIn("referral_source_other", cleaned)
        # Control: the same post on a door without a preset keeps both answers.
        control = sav.validate_short_application(self.door, posted)
        self.assertEqual(control["referral_source"], self.source)
        self.assertEqual(control["referral_source_other"], "een vriend")

    def test_preset_door_drops_an_unknown_or_disabled_posted_source(self):
        """#3465 (maintainer ruling 2026-12-04): a stale or forged posted source on a preset door is dropped
        silently and the application is accepted with the preset stored."""
        preset = self._master("Membership Referral Source", "source")
        disabled = self._master("Membership Referral Source", "source", enabled=0)
        door = self._door(monthly_dues_template=self.template, preset_referral_source=preset)
        for stale in ("Bestaat niet", disabled):
            cleaned = sav.validate_short_application(
                door, self._validation_data(referral_source=stale, referral_source_other="een vriend")
            )
            self.assertEqual(cleaned["referral_source"], preset)
            self.assertNotIn("referral_source_other", cleaned)
        # Control: a door without a preset still refuses the same unknown value (row exists: disabled).
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(referral_source=disabled))

    def test_preset_referral_source_wins_over_a_hidden_question(self):
        preset = self._master("Membership Referral Source", "source")
        door = self._door(
            monthly_dues_template=self.template,
            preset_referral_source=preset,
            hidden_questions=[{"question": "referral_source"}],
        )
        cleaned = sav.validate_short_application(door, self._validation_data(referral_source=self.source))
        self.assertEqual(cleaned["referral_source"], preset)

    def test_preset_referral_source_must_be_enabled_on_the_door(self):
        disabled = self._master("Membership Referral Source", "source", enabled=0)
        with self.assertRaises(frappe.ValidationError):
            self._door(monthly_dues_template=self.template, preset_referral_source=disabled)

    def test_require_iban_refuses_a_non_monthly_plan_without_iban(self):
        annual = self._plan_template(frequency="Annual")
        plans = [{"dues_template": annual, "is_default": 1}]
        strict = self._door(plans=plans, require_iban=1)
        lenient = self._door(plans=plans)
        data = self._validation_data(frequency="Annual", iban="")

        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(strict, data)
        # Controls: the same Annual post is accepted without the setting, and with an IBAN under it.
        self.assertEqual(sav.validate_short_application(lenient, data)["iban"], "")
        iban = self._validation_data(frequency="Annual")["iban"]
        self.assertEqual(sav.validate_short_application(strict, self._validation_data(frequency="Annual"))["iban"], iban)

    def test_hidden_question_is_not_validated(self):
        door = self._door(
            monthly_dues_template=self.template, hidden_questions=[{"question": "birth_year"}]
        )
        cleaned = sav.validate_short_application(door, self._validation_data(birth_year=1))
        self.assertNotIn("birth_year", cleaned)

    def test_dutch_decimal_comma_amount_accepted(self):
        self.assertEqual(sav.validate_short_application(self.door, self._validation_data(amount="7,50"))["amount"], 7.5)
        self.assertEqual(sav.validate_short_application(self.door, self._validation_data(amount="7.50"))["amount"], 7.5)

    def test_unparseable_amount_refused(self):
        for value in ("abc", "", None, "-3", "nan"):
            with self.assertRaises(frappe.ValidationError):
                sav.validate_short_application(self.door, self._validation_data(amount=value))

    def test_birth_year_out_of_range_refused(self):
        year = getdate(nowdate()).year
        for bad in (year + 1, year - 121, "abcd"):
            with self.assertRaises(frappe.ValidationError):
                sav.validate_short_application(self.door, self._validation_data(birth_year=bad))
        for good in (year, year - 120):
            self.assertEqual(
                sav.validate_short_application(self.door, self._validation_data(birth_year=good))["birth_year"], good
            )

    def test_more_than_five_reasons_refused(self):
        reasons = [self._master("Membership Join Reason", "reason") for _ in range(6)]
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(join_reasons=reasons))
        cleaned = sav.validate_short_application(self.door, self._validation_data(join_reasons=reasons[:5]))
        self.assertEqual(cleaned["join_reasons"], reasons[:5])

    def test_unknown_reason_or_source_refused(self):
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(join_reasons=["Bestaat niet"]))
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(referral_source="Bestaat niet"))
        disabled_reason = self._master("Membership Join Reason", "reason", enabled=0)
        disabled_source = self._master("Membership Referral Source", "source", enabled=0)
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(join_reasons=[disabled_reason]))
        with self.assertRaises(frappe.ValidationError):
            sav.validate_short_application(self.door, self._validation_data(referral_source=disabled_source))

    def test_optional_questions_may_be_empty(self):
        cleaned = sav.validate_short_application(
            self.door, self._validation_data(birth_year="", join_reasons=[], referral_source="", mobile_no="")
        )
        self.assertNotIn("birth_year", cleaned)
        self.assertEqual(cleaned["join_reasons"], [])
