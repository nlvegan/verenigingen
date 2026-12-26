"""#3900 (server half): one spacing rule, one NL bank table, and the SEPA-country rule.

Pure-function tests (no database rows). Valid IBANs are built with the app's own mod-97
routine so no value is copied from a source; the non-SEPA ones are real-shape IBANs of countries
the validator accepts through its 15-34 character fallback.
"""

import frappe
from frappe.tests import IntegrationTestCase

from verenigingen.services.member.application.short_application_validation import _clean_iban
from verenigingen.utils.validation.iban_validator import (
    NL_BANKS,
    SEPA_IBAN_COUNTRIES,
    calculate_iban_checksum,
    derive_bic_from_iban,
    format_iban,
    get_bank_from_iban,
    sepa_country_refusal,
    validate_iban,
    validate_sepa_iban,
)


def _valid_iban_3900(country, bban):
    return f"{country}{calculate_iban_checksum(country, '', bban)}{bban}"


NL_ING = _valid_iban_3900("NL", "INGB0123456789")
EE_IBAN = _valid_iban_3900("EE", "2200221020145685")  # Estonia: SEPA, outside the 19 listed countries
LV_IBAN = _valid_iban_3900("LV", "BANK0000435195001")
US_IBAN = _valid_iban_3900("US", "0123456789012345678")  # not SEPA, passes the length fallback + mod-97
BR_IBAN = _valid_iban_3900("BR", "00360305000010009795493C1")
PINNED_SEPA_COUNTRIES_3900 = (
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE "
    "IS LI NO CH GB MC SM VA AD AL ME MD MK RS GI"
)
NBSP = "\u00a0"


def _spaced_iban_3900(iban, sep):
    return sep.join(iban[i : i + 4] for i in range(0, len(iban), 4))


class TestWhitespaceRule(IntegrationTestCase):
    def test_spaces_and_non_breaking_spaces_are_accepted_by_every_function(self):
        for sep in (" ", NBSP, " " + NBSP):
            pasted = _spaced_iban_3900(NL_ING, sep)
            with self.subTest(sep=repr(sep)):
                self.assertTrue(validate_iban(pasted)["valid"])
                self.assertEqual(derive_bic_from_iban(pasted), "INGBNL2A")
                self.assertEqual(get_bank_from_iban(pasted)["bank_code"], "INGB")
                self.assertEqual(format_iban(pasted), _spaced_iban_3900(NL_ING, " "))

    def test_tabs_and_line_breaks_are_refused(self):
        for sep in ("\t", "\n", "\r\n", "\v", "\f"):
            with self.subTest(sep=repr(sep)):
                damaged = NL_ING[:4] + sep + NL_ING[4:]
                self.assertEqual(
                    validate_iban(damaged), {"valid": False, "message": "IBAN contains invalid characters"}
                )
                self.assertIsNone(derive_bic_from_iban(damaged))
                self.assertIsNone(get_bank_from_iban(damaged))

    def test_control_hyphens_are_still_refused(self):
        """A hyphen is not whitespace (#3941); a rule that stripped everything non-alphanumeric
        would accept this."""
        self.assertFalse(validate_iban(NL_ING[:4] + "-" + NL_ING[4:])["valid"])


class TestOneNlBankTable(IntegrationTestCase):
    def test_display_and_bic_come_from_the_same_row(self):
        self.assertGreaterEqual(len(NL_BANKS), 20)  # control: the loop below must have rows
        self.assertIn("INGB", NL_BANKS)
        for code, (name, bic) in NL_BANKS.items():
            iban = _valid_iban_3900("NL", f"{code}0123456789")
            with self.subTest(code=code):
                self.assertEqual(derive_bic_from_iban(iban), bic)
                bank = get_bank_from_iban(iban)
                if name is None:
                    self.assertIsNone(bank)
                else:
                    self.assertEqual(bank, {"bank_code": code, "bank_name": name, "bic": bic})

    def test_names_are_the_spelling_the_bank_rows_get(self):
        """Ponto and the e-Boekhouden import write these spellings into Bank records."""
        from verenigingen.e_boekhouden.utils.eboekhouden_coa_import import identify_bank_name_enhanced
        from verenigingen.verenigingen_payments.ponto.utils.bank_account_creator import DUTCH_BANK_CODES

        for _key, (ponto_name, code, swift) in DUTCH_BANK_CODES.items():
            self.assertEqual(NL_BANKS[code], (ponto_name, swift), code)
            self.assertEqual(identify_bank_name_enhanced(ponto_name), ponto_name)

    def test_bank_with_a_bic_but_no_vetted_name_still_derives_the_bic(self):
        iban = _valid_iban_3900("NL", "ZWLB0123456789")
        self.assertEqual(derive_bic_from_iban(iban), "ZWLBNL21")
        self.assertIsNone(get_bank_from_iban(iban))

    def test_a_bad_checksum_gets_no_bank_name(self):
        bad = NL_ING[:2] + ("00" if NL_ING[2:4] != "00" else "01") + NL_ING[4:]
        self.assertFalse(validate_iban(bad)["valid"])
        self.assertIsNone(get_bank_from_iban(bad))
        self.assertIsNone(derive_bic_from_iban(bad))

    def test_control_a_valid_ing_iban_does_get_its_bank(self):
        self.assertEqual(get_bank_from_iban(NL_ING)["bank_name"], "ING Bank")

    def test_a_valid_non_dutch_iban_gets_no_bank(self):
        self.assertIsNone(get_bank_from_iban(EE_IBAN))


class TestSepaCountryRule(IntegrationTestCase):
    def test_validate_iban_stays_country_agnostic(self):
        for iban in (US_IBAN, BR_IBAN, EE_IBAN):
            self.assertTrue(validate_iban(iban)["valid"], iban)

    def test_a_sepa_country_outside_the_nineteen_is_accepted(self):
        for iban in (EE_IBAN, LV_IBAN, NL_ING):
            self.assertTrue(validate_sepa_iban(iban)["valid"], iban)

    def test_a_non_sepa_country_with_a_valid_checksum_is_refused(self):
        for iban in (US_IBAN, BR_IBAN):
            result = validate_sepa_iban(iban)
            self.assertFalse(result["valid"], iban)
            self.assertIn(iban[:2], result["message"])

    def test_a_bad_checksum_keeps_the_validators_own_message(self):
        bad = EE_IBAN[:2] + "00" + EE_IBAN[4:]
        self.assertEqual(validate_sepa_iban(bad), validate_iban(bad))

    def test_list_holds_the_countries_the_validator_knows_by_length(self):
        from verenigingen.utils.validation.iban_validator import IBAN_SPECS

        self.assertLessEqual(set(IBAN_SPECS), SEPA_IBAN_COUNTRIES)
        self.assertEqual(len({"NL", "EE", "LV", "LT", "SI", "HR", "RS"} - SEPA_IBAN_COUNTRIES), 0)
        # the membership, so swapping one country goes red
        self.assertEqual(SEPA_IBAN_COUNTRIES, frozenset(PINNED_SEPA_COUNTRIES_3900.split()))
        self.assertFalse({"US", "BR", "SA", "AE", "TR"} & SEPA_IBAN_COUNTRIES)

    def test_application_form_server_check_follows_the_rule(self):
        self.assertEqual(_clean_iban({"iban": _spaced_iban_3900(EE_IBAN.lower(), NBSP)}, "Annual"), EE_IBAN)
        with self.assertRaises(frappe.ValidationError):
            _clean_iban({"iban": US_IBAN}, "Annual")

    def test_a_new_sepa_mandate_refuses_a_non_sepa_iban(self):
        from verenigingen.verenigingen_payments.services.sepa_mandate_validation_service import (
            sepa_mandate_validation_service,
        )

        refused = frappe.new_doc("SEPA Mandate")
        refused.iban = US_IBAN
        self.assertFalse(sepa_mandate_validation_service.validate_mandate_iban(refused)["is_valid"])

        accepted = frappe.new_doc("SEPA Mandate")
        accepted.iban = EE_IBAN
        self.assertTrue(sepa_mandate_validation_service.validate_mandate_iban(accepted)["is_valid"])

    def test_a_stored_non_sepa_mandate_with_an_unchanged_iban_can_still_be_saved(self):
        """Control for the guard: the rule is for a new or changed IBAN, not a stored one."""
        from verenigingen.verenigingen_payments.services.sepa_mandate_validation_service import (
            sepa_mandate_validation_service,
        )

        stored = frappe.new_doc("SEPA Mandate")
        stored.iban = US_IBAN
        stored.set("__islocal", 0)
        stored._doc_before_save = frappe._dict(iban=US_IBAN)
        self.assertTrue(sepa_mandate_validation_service.validate_mandate_iban(stored)["is_valid"])

        stored.iban = BR_IBAN  # changed to another non-SEPA IBAN: refused
        self.assertFalse(sepa_mandate_validation_service.validate_mandate_iban(stored)["is_valid"])

    def test_member_with_direct_debit_refuses_a_new_non_sepa_iban_but_not_other_methods(self):
        """Drives Member.validate_bank_details on an unsaved Member (a new IBAN)."""

        def unsaved_member(iban, payment_method):
            member = frappe.new_doc("Member")
            member.payment_method = payment_method
            member.iban = iban
            member.bank_account_name = "Test Holder"
            return member

        with self.assertRaises(frappe.ValidationError):
            unsaved_member(US_IBAN, "SEPA Direct Debit").validate_bank_details()
        unsaved_member(US_IBAN, "Bank Transfer").validate_bank_details()  # control: not a direct debit
        unsaved_member(EE_IBAN, "SEPA Direct Debit").validate_bank_details()  # control: SEPA country

    def test_the_country_is_read_from_the_normalised_iban(self):
        """Lower-case and leading whitespace must not change the country: a check on the raw
        string would read " ee" / "us" and get both wrong."""
        sepa = " " + EE_IBAN.lower()
        non_sepa = " " + US_IBAN.lower()
        self.assertTrue(validate_sepa_iban(sepa)["valid"])
        self.assertIsNone(sepa_country_refusal(sepa))
        self.assertFalse(validate_sepa_iban(non_sepa)["valid"])
        self.assertIsNotNone(sepa_country_refusal(non_sepa))
