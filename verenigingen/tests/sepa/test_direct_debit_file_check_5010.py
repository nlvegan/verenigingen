"""A direct debit file follows the official ISO 20022 schema, or it is not saved (#5010, #5013, #5018).

No bank was asked: the schema and the sums are what can be checked here.
"""

import os
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import flt
from lxml import etree

from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _SEPASeqBase
from verenigingen.tests.support.direct_debit_file import ADDRESS, PAYER_IBAN, debit, direct_debit_file
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import sepa_xml_service
from verenigingen.verenigingen_payments.utils.direct_debit_file_check import problems_in_direct_debit_file
from verenigingen.verenigingen_payments.utils.sepa_batch_file import NOT_SENT
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import SEPAMandate, SEPASequenceType

NS = {"p": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.08"}
FOREIGN_IBAN = "DE89370400440532013000"
FIRST = SEPASequenceType.FRST
ERROR_TITLE = "SEPA file refused"


def _parsed_5010(xml):
    return etree.fromstring(xml.encode())


def _against_the_schema(xml):
    """lxml itself, not the app's check, so that this also proves the file when the check is wrong."""
    schema = etree.XMLSchema(
        file=os.path.join(frappe.get_app_path("verenigingen"), "schemas", "pain.008.001.08.xsd")
    )
    schema.validate(_parsed_5010(xml))
    return [error.message for error in schema.error_log]


class TestFilesFollowTheOfficialSchema5010(unittest.TestCase):
    VARIANTS = {
        "one recurring": lambda: direct_debit_file(),
        "one first": lambda: direct_debit_file([debit(sequence_type=FIRST)]),
        "first and recurring": lambda: direct_debit_file([debit(sequence_type=FIRST), debit("SINV-2")]),
        "200 rows": lambda: direct_debit_file([debit(f"SINV-{i}") for i in range(200)]),
        "accents": lambda: direct_debit_file(
            [debit(name="Zoë Müller-d'Été & Søn")], creditor_name="Vereniging Één & Co"
        ),
        "long texts": lambda: direct_debit_file(
            [debit("X" * 120, name="A" * 200, mandate=SEPAMandate("M" * 35, date(2024, 1, 1)))],
            creditor_name="V" * 200,
        ),
        "foreign IBAN without BIC": lambda: direct_debit_file([debit(iban=FOREIGN_IBAN)]),
        "foreign IBAN with BIC": lambda: direct_debit_file([debit(iban=FOREIGN_IBAN, bic="COBADEFFXXX")]),
        "another Dutch bank": lambda: direct_debit_file([debit(iban="NL20INGB0001234567")]),
        "three decimals": lambda: direct_debit_file([debit(f"SINV-{i}", "10.005") for i in range(3)]),
        "addresses": lambda: direct_debit_file([debit(address=ADDRESS)], address=ADDRESS),
        "changed mandate and purpose": lambda: direct_debit_file(
            [
                debit(
                    purpose_code="OTHR",
                    mandate=SEPAMandate(
                        "MND-2", date(2024, 1, 1), True, "MND-1", "NL98ZZZ999999990000", "RABONL2U"
                    ),
                )
            ]
        ),
    }

    def test_every_kind_of_file_passes(self):
        for name, build in self.VARIANTS.items():
            with self.subTest(name):
                xml = build()
                self.assertEqual(_against_the_schema(xml), [])
                self.assertEqual(problems_in_direct_debit_file(xml), [])

    def test_the_shipped_schema_is_the_official_one(self):
        """The home-made schema before #5010 accepted <BIC>, and refused two blocks in one file."""
        old_name = direct_debit_file().replace("BICFI>", "BIC>")
        self.assertIn("<BIC>", old_name)
        self.assertTrue(_against_the_schema(old_name))

    def test_a_payer_without_a_known_bic(self):
        agent = _parsed_5010(direct_debit_file([debit(iban=FOREIGN_IBAN)])).find(".//p:DbtrAgt/p:FinInstnId", NS)
        self.assertEqual(agent.findtext("p:Othr/p:Id", namespaces=NS), "NOTPROVIDED")
        self.assertIsNone(agent.find("p:BICFI", NS))

    def test_every_amount_is_rounded_once(self):
        """#5013: three rows of 10.005 were three lines of 10.00 with a control sum of 30.02."""
        root = _parsed_5010(direct_debit_file([debit(f"SINV-{i}", "10.005") for i in range(3)]))
        lines = [Decimal(e.text) for e in root.findall(".//p:InstdAmt", NS)]
        self.assertEqual(lines, [Decimal("10.00")] * 3)
        self.assertEqual([e.text for e in root.findall(".//p:CtrlSum", NS)], ["30.00", "30.00"])


class TestWhatTheCheckFinds5010(unittest.TestCase):
    def _problems(self, old, new, count=-1, **kwargs):
        xml = direct_debit_file(**kwargs)
        self.assertIn(old, xml)
        problems = problems_in_direct_debit_file(xml.replace(old, new, count))
        self.assertTrue(problems)
        return problems

    def test_a_wrong_account_number_is_named_without_the_number(self):
        wrong = PAYER_IBAN.replace("NL", "nl")
        problems = self._problems(PAYER_IBAN, wrong, debits=[debit("SINV-7")])
        self.assertEqual(len(problems), 1)
        self.assertIn("SINV-7", problems[0].text)
        self.assertIn("IBAN", problems[0].text)
        for text in (problems[0].text, problems[0].detail):
            self.assertNotIn(wrong[4:], text)
        self.assertIn("DrctDbtTxInf[1]/DbtrAcct/Id/IBAN", problems[0].detail)

    def test_a_missing_part(self):
        problems = self._problems("<EndToEndId>INV-SINV-1</EndToEndId>", "")
        self.assertIn("PmtId", problems[0].detail)

    def test_sums_and_counts_that_no_schema_checks(self):
        two = [debit(sequence_type=FIRST), debit("SINV-2", "10.00")]
        for old, new, count in (
            ("<CtrlSum>35.00<", "<CtrlSum>35.01<", 1),  # the whole file
            ("<CtrlSum>10.00<", "<CtrlSum>10.01<", 1),  # one block
            ("<NbOfTxs>2<", "<NbOfTxs>3<", 1),
            ("<NbOfTxs>1<", "<NbOfTxs>2<", 1),
        ):
            with self.subTest(new):
                xml = direct_debit_file(two).replace(old, new, count)
                self.assertIn(new, xml)
                self.assertEqual(_against_the_schema(xml), [], "premise: the schema accepts it")
                self.assertEqual(len(problems_in_direct_debit_file(xml)), 1)

    def test_an_amount_with_part_of_a_cent(self):
        xml = direct_debit_file().replace(">25.00<", ">25.005<")
        self.assertEqual(_against_the_schema(xml), [], "premise: the schema accepts it")
        problems = problems_in_direct_debit_file(xml)
        self.assertEqual(len(problems), 1)
        self.assertIn("SINV-1", problems[0].text)

    def test_something_that_is_not_a_direct_debit_file(self):
        self.assertTrue(problems_in_direct_debit_file("<Document>x</Document>"))
        self.assertTrue(problems_in_direct_debit_file("not xml"))


class TestARefusedFile5010(_SEPASeqBase):
    def setUp(self):
        super().setUp()
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=2)
        # Mock justified: no file yet, as when the submitter may not make it.
        with patch(XML_GENERATION_4741):
            batch.submit()
        self.name = batch.name
        self._track("Direct Debit Batch", self.name)
        self.addCleanup(frappe.db.delete, "SEPA Batch Upload Log", {"batch_name": self.name})

    def _stored(self):
        batch = frappe.get_doc("Direct Debit Batch", self.name).as_dict(no_default_fields=False)
        return frappe.as_json(batch)

    def _files(self):
        return frappe.db.count("File", {"attached_to_name": self.name}) + frappe.db.count(
            "SEPA Batch Upload Log", {"batch_name": self.name}
        )

    def _spoil(self, change):
        """The real file of the batch, changed just before the check."""
        build = SEPAXMLAdapter.generate_xml_for_batch

        def spoiled(adapter, *args, **kwargs):
            return change(build(adapter, *args, **kwargs))

        return patch.object(SEPAXMLAdapter, "generate_xml_for_batch", spoiled)

    def _refused(self, change):
        self.expectErrorLog(ERROR_TITLE)
        batch = frappe.get_doc("Direct Debit Batch", self.name)
        with self._spoil(change), self.assertRaises(frappe.ValidationError) as refusal:
            batch.generate_sepa_xml()
        return batch, str(refusal.exception)

    def _ibans(self):
        return frappe.get_all("Direct Debit Batch Invoice", {"parent": self.name}, pluck="iban")

    def test_no_file_and_the_batch_stays_as_it_was(self):
        before = self._stored()
        batch, message = self._refused(lambda xml: xml.replace("BICFI>", "BIC>"))
        self.assertEqual(self._stored(), before)
        self.assertEqual(self._files(), 0)
        self.assertIn(self.name, message)
        self.assertFalse([field for field in NOT_SENT if batch.get(field)], "the document in memory")

        # Tried again, with the same document: the file is there.
        url = batch.generate_sepa_xml()
        self.assertTrue(url)
        content = frappe.get_doc("File", {"file_url": url}).get_content()
        content = content.decode() if isinstance(content, bytes) else content
        self.assertEqual(_against_the_schema(content), [])
        self.assertEqual(problems_in_direct_debit_file(content), [])

    def test_no_whole_iban_in_the_message_or_the_log(self):
        logs = set(frappe.get_all("Error Log", pluck="name"))
        _batch, message = self._refused(lambda xml: xml.replace("<IBAN>NL", "<IBAN>nl"))
        self.assertIn("IBAN", message)
        new = frappe.get_all("Error Log", {"name": ["not in", list(logs)]}, ["method", "error"])
        self.assertIn(ERROR_TITLE, [log.method for log in new])
        for text in [message] + [f"{log.method} {log.error}" for log in new]:
            for iban in self._ibans():
                self.assertNotIn(iban[4:].replace(" ", ""), text.replace(" ", ""))

    def test_a_row_left_out_for_a_refused_file_is_not_marked(self):
        """The rows and the totals are written while the file is built, before the check."""
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        row = frappe.get_all("Direct Debit Batch Invoice", {"parent": self.name}, pluck="name")[0]
        # Raw: stands for whatever wrote a wrong value; not a flow that staff can reach.
        frappe.db.set_value("Direct Debit Batch Invoice", row, "sequence_type", "CORE")
        before = self._stored()
        self._refused(lambda xml: xml.replace("BICFI>", "BIC>"))
        self.assertEqual(self._stored(), before)

    def test_the_batch_total_is_the_control_sum(self):
        """#5013: the bank pays out the control sum, and the deposit is compared with the batch total."""
        for row in frappe.get_all("Direct Debit Batch Invoice", {"parent": self.name}, ["name", "invoice"]):
            frappe.db.set_value("Direct Debit Batch Invoice", row.name, "amount", 10.005)
        batch = frappe.get_doc("Direct Debit Batch", self.name)
        xml = sepa_xml_service.xml_adapter.generate_xml_for_batch(batch, "MSG-5013", "PMT-5013")
        self.assertEqual(_parsed_5010(xml).findtext(".//p:GrpHdr/p:CtrlSum", namespaces=NS), "20.00")
        self.assertEqual(
            flt(frappe.db.get_value("Direct Debit Batch", self.name, "total_amount"), 9), 20.0
        )
