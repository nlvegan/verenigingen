"""
Real (no-mock) tests for the MT940 bank-statement import parser.

These feed genuine MT940 statement strings (modelled on Dutch bank output)
through the real WoLpH/mt940 library and assert that the verenigingen MT940
helpers extract the right SEPA data, transaction types, hashes and cleaned
descriptions. No business logic or Frappe internals are mocked - the only
"input" is realistic bank text, exactly the data these functions parse in
production.

Covers verenigingen/verenigingen_payments/utils/mt940_import.py:
    - extract_sepa_data_enhanced
    - get_enhanced_transaction_type
    - get_enhanced_duplicate_hash
    - extract_sepa_purpose_code
    - clean_description_redundancy
    - is_internal_account_reference
    - validate_mt940_file / convert_mt940_to_csv (whitelisted, base64 in)
"""

from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.verenigingen_payments.utils import mt940_import as M


class TestMT940SepaExtraction(FrappeTestCase):
    """extract_sepa_data_enhanced against real parsed statements."""

    def test_incoming_credit_extraction(self):
        sd = M.extract_sepa_data_enhanced(S.parse_first(S.SEPA_INCOMING_CREDIT))
        self.assertEqual(sd["eref"], "INV-2024-0001")
        self.assertEqual(sd["svwz"], "Contributie 2024")
        self.assertEqual(sd["counterparty"], "Jan de Vries")
        self.assertEqual(sd["counterparty_iban"], "NL44RABO0123456789")
        self.assertEqual(sd["counterparty_account_ref"], "")
        self.assertEqual(sd["mref"], "")

    def test_outgoing_debit_extraction_with_mandate(self):
        sd = M.extract_sepa_data_enhanced(S.parse_first(S.SEPA_OUTGOING_DEBIT))
        self.assertEqual(sd["eref"], "E2E-9988")
        self.assertEqual(sd["mref"], "MNDT-555")
        self.assertEqual(sd["svwz"], "Maandnota energie")
        self.assertEqual(sd["counterparty"], "Energie Leverancier BV")
        self.assertEqual(sd["counterparty_iban"], "NL20INGB0001234567")

    def test_internal_reference_classified_as_account_ref_not_iban(self):
        """A non-IBAN account number (L96981341) must land in account_ref, not iban."""
        sd = M.extract_sepa_data_enhanced(S.parse_first(S.ING_INTERNAL_TRANSFER))
        self.assertEqual(sd["counterparty_iban"], "")
        self.assertEqual(sd["counterparty_account_ref"], "L96981341")

    def test_iban_shape_check_is_format_only_not_mod97(self):
        """R3 characterization: the IBAN/account-ref split is a SHAPE check, not a
        mod-97 validation. A valid IBAN is kept in counterparty_iban; a non-IBAN
        (ING internal ref) is moved to counterparty_account_ref. This is asserted
        via IBAN_SHAPE_RE directly so the behavior is pinned: a typo'd-but-IBAN-
        shaped string (bad mod-97 checksum) would still be treated as an IBAN,
        which is intentional so party matching is not silently broken.
        """
        self.assertTrue(M.IBAN_SHAPE_RE.match("NL44RABO0123456789"))
        # IBAN-shaped but fails mod-97 -> still treated as IBAN (kept, not flipped).
        self.assertTrue(M.IBAN_SHAPE_RE.match("NL12RABO0123456789"))
        # Non-IBAN internal reference -> not IBAN-shaped.
        self.assertFalse(M.IBAN_SHAPE_RE.match("L96981341"))

    def test_salutation_stripped_from_counterparty(self):
        """'Hr M E J Eggermont' should have the Dutch salutation removed."""
        sd = M.extract_sepa_data_enhanced(S.parse_first(S.SEPA_REDUNDANT_PREFIX))
        self.assertEqual(sd["counterparty"], "M E J Eggermont")
        self.assertNotIn("Hr ", sd["counterparty"])


class TestMT940RemiShortForm(FrappeTestCase):
    """#3840: ING's /NAME/ layout carries /REMI/<text>/ with no USTD type segment.

    Every case goes through the real mt940 library and extract_sepa_data_enhanced."""

    def _svwz_eref(self, tail):
        sd = M.extract_sepa_data_enhanced(S.parse_first(S.ing_name_layout_statement(tail)))
        return sd["svwz"], sd["eref"], sd["counterparty"], sd["counterparty_iban"]

    def test_short_remi_text_is_the_description_not_the_next_tag(self):
        svwz, eref, name, iban = self._svwz_eref("REMI/Contributie/EREF/E1/")
        self.assertEqual(svwz, "Contributie")
        self.assertEqual(eref, "E1")
        self.assertEqual(name, "J Jansen")
        self.assertEqual(iban, "NL91ABNA0417164300")

    def test_short_remi_text_followed_by_other_tags(self):
        svwz, eref, _, _ = self._svwz_eref("REMI/Contributie/CSID/NL98ZZZ123/MARF/M1/EREF/E1/")
        self.assertEqual(svwz, "Contributie")
        self.assertEqual(eref, "E1")

    def test_short_remi_one_word_uppercase_text_is_not_a_type_code(self):
        """ING's structured spec defines only USTD and STRD; a 4-letter word is text."""
        for word in ("HUUR", "GIFT"):
            svwz, eref, _, _ = self._svwz_eref(f"REMI/{word}/EREF/E1/")
            self.assertEqual(svwz, word)
            self.assertEqual(eref, "E1")

    def test_short_remi_uppercase_word_then_more_text_keeps_both(self):
        svwz, eref, _, _ = self._svwz_eref("REMI/HUUR/januari 2024/EREF/E1/")
        self.assertEqual(svwz, "HUUR/januari 2024")
        self.assertEqual(eref, "E1")

    def test_short_remi_text_is_last_tag(self):
        svwz, eref, _, _ = self._svwz_eref("REMI/Contributie/")
        self.assertEqual(svwz, "Contributie")
        self.assertEqual(eref, "")

    def test_short_remi_free_text_with_slash_is_not_truncated(self):
        svwz, eref, _, _ = self._svwz_eref("REMI/Betaling e/o contributie/EREF/E1/")
        self.assertEqual(svwz, "Betaling e/o contributie")
        self.assertEqual(eref, "E1")

    def test_ustd_form_still_parses(self):
        """Control: the typed form that already worked."""
        svwz, eref, _, _ = self._svwz_eref("REMI/USTD//Contributie/EREF/E1/")
        self.assertEqual(svwz, "Contributie")
        self.assertEqual(eref, "E1")

    def test_ustd_with_no_text_does_not_report_the_type_as_text(self):
        """Control: a typed REMI with an empty text must not turn 'USTD' into the description."""
        svwz, _, _, _ = self._svwz_eref("REMI/USTD/")
        self.assertNotEqual(svwz, "USTD")

    def test_strd_cur_reference_drops_the_issuer(self):
        """#3855: /REMI/STRD/CUR/<ref>/ -> the reference, not 'CUR/<ref>'."""
        svwz, eref, _, _ = self._svwz_eref("REMI/STRD/CUR/RF18539007547034/EREF/E1/")
        self.assertEqual(svwz, "RF18539007547034")
        self.assertEqual(eref, "E1")

    def test_strd_iso_reference_drops_the_issuer(self):
        svwz, eref, _, _ = self._svwz_eref("REMI/STRD/ISO/RF18539007547034/EREF/E1/")
        self.assertEqual(svwz, "RF18539007547034")
        self.assertEqual(eref, "E1")

    def test_strd_reference_as_last_tag(self):
        svwz, _, _, _ = self._svwz_eref("REMI/STRD/CUR/0123456789012345/")
        self.assertEqual(svwz, "0123456789012345")

    def test_ustd_with_empty_text_then_next_tag_is_empty(self):
        """#3855: /REMI/USTD//EREF/E1/ has no text; the next tag must not become the description."""
        svwz, eref, _, _ = self._svwz_eref("REMI/USTD//EREF/E1/")
        self.assertEqual(svwz, "")
        self.assertEqual(eref, "E1")

    def test_strd_with_empty_reference_then_next_tag_is_empty(self):
        svwz, eref, _, _ = self._svwz_eref("REMI/STRD/CUR//EREF/E1/")
        self.assertEqual(svwz, "")
        self.assertEqual(eref, "E1")

    def test_ustd_text_that_starts_like_a_tag_name_is_still_text(self):
        """Control: only real SEPA tag names end an empty text; 'HUUR/januari' is text."""
        svwz, eref, _, _ = self._svwz_eref("REMI/USTD//HUUR/januari 2024/EREF/E1/")
        self.assertEqual(svwz, "HUUR/januari 2024")
        self.assertEqual(eref, "E1")

    def test_ustd_text_in_the_issuer_slot_is_not_an_issuer(self):
        """Control: the issuer is only dropped after STRD. USTD with the text directly after the
        code (no empty issuer) keeps 'CUR/x'; 'drop the issuer for every code' would give 'x'."""
        svwz, _, _, _ = self._svwz_eref("REMI/USTD/CUR/x/EREF/E1/")
        self.assertEqual(svwz, "CUR/x")

    def test_strd_text_that_merely_starts_with_cur_is_not_an_issuer(self):
        """#3855: the issuer must be a whole segment; 'CURRF1' is the reference."""
        svwz, _, _, _ = self._svwz_eref("REMI/STRD/CURRF1/EREF/E1/")
        self.assertEqual(svwz, "CURRF1")

    def test_ustd_empty_text_before_any_other_86_subfield_is_empty(self):
        for tail in (
            "TRTP/SEPA OVERBOEKING/",
            "ISDT/2024-01-01/",
            "ADDR/x/",
            "ID/123/",
            "OCMT/EUR1/",
        ):
            svwz, _, _, _ = self._svwz_eref(f"REMI/USTD//{tail}")
            self.assertEqual(svwz, "", tail)

    def test_ustd_text_before_a_two_letter_id_tag_stops_there(self):
        svwz, _, _, _ = self._svwz_eref("REMI/USTD//Contributie/ID/123/")
        self.assertEqual(svwz, "Contributie")

    def test_no_remi_tag_gives_no_remittance(self):
        """Control: an unstructured :86: has nothing to take a remittance from."""
        sd = M.extract_sepa_data_enhanced(S.parse_first(S.ing_name_layout_statement("EREF/E1/")))
        self.assertEqual(sd["parsed_sepa"]["remittance_info"], "")
        self.assertEqual(sd["eref"], "E1")


class TestMT940TransactionType(FrappeTestCase):
    """get_enhanced_transaction_type classification."""

    def test_incoming_positive_amount(self):
        self.assertEqual(
            M.get_enhanced_transaction_type(S.parse_first(S.SEPA_INCOMING_CREDIT)),
            "Incoming Transfer",
        )

    def test_outgoing_negative_amount(self):
        self.assertEqual(
            M.get_enhanced_transaction_type(S.parse_first(S.SEPA_OUTGOING_DEBIT)),
            "Outgoing Transfer",
        )


class TestMT940DuplicateHash(FrappeTestCase):
    """get_enhanced_duplicate_hash collision / uniqueness behaviour."""

    def test_identical_transactions_hash_equal(self):
        a, b = S.parse_statements(S.DUPLICATE_ENTRIES)
        ha = M.get_enhanced_duplicate_hash(a, M.extract_sepa_data_enhanced(a))
        hb = M.get_enhanced_duplicate_hash(b, M.extract_sepa_data_enhanced(b))
        self.assertEqual(ha, hb)
        self.assertEqual(len(ha), 64)  # full sha256 hexdigest

    def test_different_transactions_hash_differ(self):
        t1 = S.parse_first(S.SEPA_INCOMING_CREDIT)
        t2 = S.parse_first(S.SEPA_OUTGOING_DEBIT)
        h1 = M.get_enhanced_duplicate_hash(t1, M.extract_sepa_data_enhanced(t1))
        h2 = M.get_enhanced_duplicate_hash(t2, M.extract_sepa_data_enhanced(t2))
        self.assertNotEqual(h1, h2)

    def test_changed_field_changes_hash(self):
        """The canonical get_enhanced_duplicate_hash is field-sensitive: mutating a
        single hashed field (here the amount) yields a different hash, while an
        unchanged transaction hashes identically. This replaces the deleted
        generate_mt940_transaction_hash, whose only call site already used the
        enhanced hash.
        """
        t = S.parse_first(S.SEPA_INCOMING_CREDIT)
        sd = M.extract_sepa_data_enhanced(t)
        h1 = M.get_enhanced_duplicate_hash(t, sd)
        # Same transaction -> stable hash.
        self.assertEqual(h1, M.get_enhanced_duplicate_hash(t, sd))

        # Change one hashed field (amount) -> different hash.
        amount_obj = t.data.get("amount")
        original = amount_obj.amount
        try:
            amount_obj.amount = original + 1
            h2 = M.get_enhanced_duplicate_hash(t, M.extract_sepa_data_enhanced(t))
        finally:
            amount_obj.amount = original
        self.assertNotEqual(h1, h2)


class TestMT940PurposeCode(FrappeTestCase):
    """extract_sepa_purpose_code SEPA purpose-code detection."""

    def test_detects_known_codes(self):
        self.assertEqual(M.extract_sepa_purpose_code("loon SALA betaling"), "SALA")
        self.assertEqual(M.extract_sepa_purpose_code("CHAR donation"), "CHAR")

    def test_empty_when_no_code(self):
        self.assertEqual(M.extract_sepa_purpose_code("just a normal description"), "")
        self.assertEqual(M.extract_sepa_purpose_code(""), "")
        self.assertEqual(M.extract_sepa_purpose_code(None), "")


class TestMT940DescriptionRedundancy(FrappeTestCase):
    """clean_description_redundancy removes the 'Betaling van <name> <iban>' prefix."""

    def test_exact_counterparty_prefix_removed(self):
        t = S.parse_first(S.SEPA_REDUNDANT_PREFIX)
        sd = M.extract_sepa_data_enhanced(t)
        cleaned = M.clean_description_redundancy(sd["svwz"], sd["counterparty"], sd["counterparty_iban"])
        self.assertEqual(cleaned, "Contributie januari")

    def test_generic_prefix_removed_when_counterparty_differs(self):
        cleaned = M.clean_description_redundancy(
            "Betaling van Iemand Anders NL12RABO0123456789 Werkelijk bericht",
            "Niet Matchend",
            "NL00XXXX0000000000",
        )
        self.assertEqual(cleaned, "Werkelijk bericht")

    def test_non_prefixed_description_unchanged(self):
        msg = "Gewone omschrijving zonder prefix"
        self.assertEqual(M.clean_description_redundancy(msg, "Naam", "NL00BANK0000000000"), msg)

    def test_empty_description_returned_as_is(self):
        self.assertEqual(M.clean_description_redundancy("", "Naam", "NL00BANK0000000000"), "")


class TestMT940InternalAccountReference(FrappeTestCase):
    """is_internal_account_reference recognises ING internal 'L<digits>' refs."""

    def test_valid_internal_ref(self):
        self.assertTrue(M.is_internal_account_reference("L96981341"))

    def test_iban_is_not_internal_ref(self):
        self.assertFalse(M.is_internal_account_reference("NL12RABO0123456789"))

    def test_empty_is_not_internal_ref(self):
        self.assertFalse(M.is_internal_account_reference(""))
        self.assertFalse(M.is_internal_account_reference(None))


class TestMT940ValidateFile(FrappeTestCase):
    """validate_mt940_file (whitelisted) on real base64-encoded statements."""

    def test_valid_statement_reports_success(self):
        result = M.validate_mt940_file(S.as_base64(S.MULTI_TRANSACTION))
        self.assertTrue(result["success"])
        self.assertGreaterEqual(result["transaction_count"], 1)
        # NOTE: validate_mt940_file looks for "account_identification" in the
        # Transaction .data, which the mt940 library does not populate at the
        # transaction level, so the reported iban is "Unknown". This documents
        # the current behaviour (the real import path reads the IBAN from the
        # Bank Account record, not from this validator).
        self.assertIn(result["iban"], ("Unknown", "NL02ABNA0123456789"))

    def test_garbage_content_reports_no_transactions(self):
        """Non-MT940 text must not crash; it should report zero transactions."""
        result = M.validate_mt940_file(S.as_base64(S.GARBAGE_CONTENT))
        # The mt940 library yields no statements for garbage -> success True, count 0.
        self.assertEqual(result.get("transaction_count", 0), 0)

    def test_invalid_base64_handled_gracefully(self):
        result = M.validate_mt940_file("!!!not base64!!!")
        self.assertFalse(result["success"])


class TestMT940ConvertToCsv(FrappeTestCase):
    """convert_mt940_to_csv (whitelisted) behaviour on real statements.

    convert_mt940_to_csv now reads amount/date from transaction.data (the mt940
    Transaction object stores them there, not as attributes), so it converts real
    library output instead of failing. The supported import path is
    process_mt940_document (covered by the integration test); this is the CSV
    export helper.
    """

    def test_csv_conversion_succeeds_on_real_statement(self):
        import base64 as _b64

        result = M.convert_mt940_to_csv(S.as_base64(S.MULTI_TRANSACTION), "Dummy Bank Account")
        self.assertTrue(result["success"], result.get("message"))

        csv_text = _b64.b64decode(result["csv_content"]).decode()
        rows = [ln for ln in csv_text.splitlines() if ln.strip()]
        # Header + at least one real data row.
        self.assertGreaterEqual(len(rows), 2)
        self.assertIn("Date", rows[0])
        # Each data row carries the bank account, and a real ISO date was written
        # (proving the .data read works, not a literal template string).
        self.assertTrue(all("Dummy Bank Account" in r for r in rows[1:]))
        import re

        self.assertTrue(any(re.search(r"\d{4}-\d{2}-\d{2}", r) for r in rows[1:]))

    def test_invalid_base64_handled_gracefully(self):
        result = M.convert_mt940_to_csv("!!!not base64!!!", "Dummy Bank Account")
        self.assertFalse(result["success"])
