"""pain.008 carries every IBAN and BIC in compact upper-case form (#4455).

The official pain.008.001.08 XSD types DbtrAcct/CdtrAcct IBAN as IBAN2007Identifier and
every BIC as BICFIDec2014Identifier; neither admits a space or a lower-case letter in the
BIC. The app's own minimal XSD types both as xs:string, so it cannot catch this. The two
official patterns are asserted here directly (the official XSD is NOT vendored).

Debtor side: real adapter + generator on a real Direct Debit Batch whose Active mandate is
STORED with a spaced, lower-case IBAN and BIC (written with ``db.set_value`` as a probe
shortcut: the doctype may compact on save, but legacy rows and imports need not have).
Creditor / amendment side: the generator is driven directly, because those values come from
settings the test must not rewrite.
"""

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal

import frappe

from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.utils.validation.iban_validator import normalize_bic, normalize_iban
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import (
    EnhancedSEPAXMLGenerator,
    SEPACreditor,
    SEPADebtor,
    SEPALocalInstrument,
    SEPAMandate,
    SEPAPaymentInfo,
    SEPASequenceType,
    SEPATransaction,
)

# Taken from the official ISO 20022 pain.008.001.08 XSD (IBAN2007Identifier / BICFIDec2014Identifier).
IBAN2007 = re.compile(r"[A-Z]{2,2}[0-9]{2,2}[a-zA-Z0-9]{1,30}")
BICFI = re.compile(r"[A-Z0-9]{4,4}[A-Z]{2,2}[A-Z0-9]{2,2}([A-Z0-9]{3,3}){0,1}")

CDTR_IBAN = "NL91ABNA0417164300"
CDTR_BIC = "ABNANL2A"
DBTR_IBAN = "NL58ABNA0000000001"  # also the issue's example
DBTR_BIC = "RABONL2U"
ORIG_BIC = "INGBNL2A"


def _spaced_lower(value, group=4):
    low = value.lower()
    return " ".join(low[i : i + group] for i in range(0, len(low), group))


def _all(root, tag):
    return [e.text for e in root.iter(_q(tag))]


class TestNormalisersAreTheOneKey4455(_SEPASeqBase):
    def test_normalize_bic_strips_all_whitespace_and_uppercases(self):
        self.assertEqual(normalize_bic(" rabo\u00a0nl2u\n"), "RABONL2U")
        self.assertEqual(normalize_bic(None), "")

    def test_normalize_iban_is_the_same_key_for_the_issue_example(self):
        self.assertEqual(normalize_iban("nl58 abna 0000 0000 01"), DBTR_IBAN)


class TestSepaXmlCompactIbanBic4455(_SEPASeqBase):
    def _assert_schema_compact(self, xml):
        root = ET.fromstring(xml)
        ibans, bics = _all(root, "IBAN"), _all(root, "BIC")
        self.assertTrue(ibans and bics, "premise: the XML carries IBANs and BICs")
        for iban in ibans:
            self.assertIsNotNone(IBAN2007.fullmatch(iban), f"IBAN {iban!r} fails IBAN2007Identifier")
        for bic in bics:
            self.assertIsNotNone(BICFI.fullmatch(bic), f"BIC {bic!r} fails BICFIDec2014Identifier")
        return ibans, bics

    def _generator_xml(self, *, amendment=False, debtor_bic=DBTR_BIC.lower(), spaced_bic=False):
        mandate = SEPAMandate(
            mandate_id="MND-4455",
            date_of_signature=date(2025, 1, 2),
            amendment_indicator=amendment,
            original_mandate_id="MND-4455-OLD" if amendment else None,
            original_debtor_agent=(_spaced_lower(ORIG_BIC) if spaced_bic else ORIG_BIC.lower()) if amendment else None,
        )
        tx = SEPATransaction(
            end_to_end_id="E2E-4455",
            amount=Decimal("10.00"),
            currency="EUR",
            debtor=SEPADebtor(
                name="Test Debtor", iban=_spaced_lower(DBTR_IBAN), bic=debtor_bic
            ),
            mandate=mandate,
            remittance_info="Dues",
            sequence_type=SEPASequenceType.RCUR,
        )
        info = SEPAPaymentInfo(
            payment_info_id="PMT-4455",
            payment_method="DD",
            batch_booking=True,
            requested_collection_date=date(2099, 1, 5),
            creditor=SEPACreditor(
                name="Test Creditor",
                iban=_spaced_lower(CDTR_IBAN),
                bic=_spaced_lower(CDTR_BIC) if spaced_bic else CDTR_BIC.lower(),
                creditor_id="NL12ZZZ123456789",
            ),
            local_instrument=SEPALocalInstrument.CORE,
            sequence_type=SEPASequenceType.RCUR,
            transactions=[tx],
        )
        return EnhancedSEPAXMLGenerator().generate_sepa_xml(
            "MSG-4455", datetime(2098, 12, 1, 10, 0, 0), [info], "Test Creditor"
        )

    def test_creditor_debtor_and_amendment_values_are_emitted_compact(self):
        ibans, bics = self._assert_schema_compact(self._generator_xml(amendment=True))
        self.assertEqual(sorted(ibans), sorted([CDTR_IBAN, DBTR_IBAN]))
        self.assertEqual(sorted(bics), sorted([CDTR_BIC, DBTR_BIC, ORIG_BIC]))

    def test_a_bic_with_inner_spaces_is_normalised_not_refused_or_emitted_spaced(self):
        ibans, bics = self._assert_schema_compact(
            self._generator_xml(amendment=True, debtor_bic=_spaced_lower(DBTR_BIC), spaced_bic=True)
        )
        self.assertEqual(sorted(bics), sorted([CDTR_BIC, DBTR_BIC, ORIG_BIC]))

    def test_a_derived_debtor_bic_is_compact_too(self):
        """Control: with no stored BIC the generator derives one from the (spaced) IBAN."""
        ibans, bics = self._assert_schema_compact(self._generator_xml(debtor_bic=None))
        self.assertEqual(sorted(bics), ["ABNANL2A", "ABNANL2A"])  # creditor + derived debtor
        self.assertEqual(sorted(ibans), sorted([CDTR_IBAN, DBTR_IBAN]))

    def test_the_batch_flow_emits_the_mandates_iban_and_bic_compact(self):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=1)
        self._track("Direct Debit Batch", batch.name)
        row = batch.invoices[0]
        mandate = frappe.get_doc("SEPA Mandate", {"mandate_id": row.mandate_reference, "status": "Active"})
        iban = self._sepa.generate_test_iban(bank_bic=DBTR_BIC)
        spaced_iban, spaced_bic = _spaced_lower(normalize_iban(iban)), DBTR_BIC.lower()
        frappe.db.set_value("SEPA Mandate", mandate.name, {"iban": spaced_iban, "bic": spaced_bic})
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "iban"), spaced_iban)
        xml = get_sepa_xml_adapter().generate_xml_for_batch(
            batch_doc=batch, message_id="MSG-4455", payment_info_id="PMT-4455B"
        )
        root = ET.fromstring(xml)
        (tx,) = root.findall(f".//{_q('DrctDbtTxInf')}")
        self.assertEqual(tx.findtext(f"./{_q('DbtrAcct')}//{_q('IBAN')}"), normalize_iban(iban))
        self.assertEqual(tx.findtext(f"./{_q('DbtrAgt')}//{_q('BIC')}"), DBTR_BIC)
        self._assert_schema_compact(xml)
