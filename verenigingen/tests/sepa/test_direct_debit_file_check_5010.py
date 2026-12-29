"""A direct debit file follows the official ISO 20022 schema, or it is not saved (#5010, #5013, #5018).

No bank was asked: the schema and the sums are what can be checked here.
"""

import os
import unittest
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import flt
from lxml import etree

from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _SEPASeqBase
from verenigingen.tests.support.direct_debit_file import ADDRESS, PAYER_IBAN, debit, direct_debit_file
from verenigingen.verenigingen_payments.doctype.direct_debit_batch import sepa_processor
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import sepa_xml_service
from verenigingen.verenigingen_payments.utils.direct_debit_file_check import problems_in_direct_debit_file
from verenigingen.verenigingen_payments.utils.sepa_batch_file import NOT_SENT
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import SEPAMandate, SEPASequenceType

NS = {"p": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.08"}
FOREIGN_IBAN = "DE89370400440532013000"
FIRST = SEPASequenceType.FRST
ERROR_TITLE = "SEPA file refused"
OTHER_ERROR_TITLE = "SEPA Direct Debit Batch Error"
ROW_ERROR_TITLE = "SEPA XML Adapter - Transaction Build Error"
AUTO_SUBMIT_TITLE = "SEPA Auto-Submit Error"
PAYMENTS = "Verenigingen Payments Settings"
NOTIFY = (
    "verenigingen.verenigingen_payments.api.sepa_batch_notifications.send_system_error_notification"
)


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
                        "MND-2", date(2024, 1, 1), True, "MND-1", "NL79ZZZ999999990000", "RABONL2U"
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


class _SubmittedBatch5010(_SEPASeqBase):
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


class TestARefusedFile5010(_SubmittedBatch5010):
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


class TestEveryRefusal5010(_SubmittedBatch5010):
    """Whatever refuses the file: the batch is as it was, and staff read which invoice it is."""

    def _rows(self):
        return frappe.get_all(
            "Direct Debit Batch Invoice",
            {"parent": self.name},
            ["name", "invoice", "mandate_reference", "status", "result_message"],
            order_by="idx",
        )

    def _refer(self, row, reference):
        """Raw: stands for a reference that came with an import, or was typed on the mandate."""
        mandate = frappe.db.get_value("SEPA Mandate", {"mandate_id": row.mandate_reference})
        frappe.db.set_value("SEPA Mandate", mandate, "mandate_id", reference)
        frappe.db.set_value("Direct Debit Batch Invoice", row.name, "mandate_reference", reference)

    def _make(self):
        url = frappe.get_doc("Direct Debit Batch", self.name).generate_sepa_xml()
        content = frappe.get_doc("File", {"file_url": url}).get_content()
        return content.decode() if isinstance(content, bytes) else content

    def _refused_as_it_was(self):
        self.expectErrorLog(OTHER_ERROR_TITLE)
        before = self._stored()
        batch = frappe.get_doc("Direct Debit Batch", self.name)
        with self.assertRaises(frappe.ValidationError) as refusal:
            batch.generate_sepa_xml()
        self.assertEqual(self._stored(), before)
        self.assertEqual(self._files(), 0)
        self.assertFalse([field for field in NOT_SENT if batch.get(field)], "the document in memory")
        return str(refusal.exception)

    @contextmanager
    def _creditor_id(self, value):
        """Put back before tearDown, which commits."""
        old = frappe.db.get_single_value(PAYMENTS, "creditor_id")
        frappe.db.set_single_value(PAYMENTS, "creditor_id", value)
        try:
            yield
        finally:
            frappe.db.set_single_value(PAYMENTS, "creditor_id", old)

    def test_a_mandate_reference_that_a_bank_refuses(self):
        for reference in ("M" * 36, "MND é&_#1", "MND-1\n"):
            with self.subTest(reference):
                frappe.db.savepoint("mandate_reference_5010")
                self.expectErrorLog(ROW_ERROR_TITLE)
                wrong, right = self._rows()
                self._refer(wrong, reference)
                xml = self._make()
                self.assertNotIn(wrong.invoice, xml)
                self.assertIn(right.invoice, xml)
                self.assertEqual(problems_in_direct_debit_file(xml), [])
                row = self._rows()[0]
                self.assertEqual(row.status, "Failed")
                self.assertIn(reference.strip(), row.result_message)
                frappe.db.rollback(save_point="mandate_reference_5010")

    def test_a_file_with_only_such_mandates(self):
        self.expectErrorLog(ROW_ERROR_TITLE)
        rows = self._rows()
        for number, row in enumerate(rows):
            self._refer(row, f"MND_{number}")
        message = self._refused_as_it_was()
        for number, row in enumerate(rows):
            self.assertIn(row.invoice, message)
            self.assertIn(f"MND_{number}", message)

    def test_every_allowed_character(self):
        reference = "aZ09/-?:().,'+ x"
        self._refer(self._rows()[0], reference)
        self.assertIn(reference, _parsed_5010(self._make()).xpath("//p:MndtId/text()", namespaces=NS))

    def test_a_refusal_by_the_generator_names_the_invoice(self):
        row = self._rows()[1]
        frappe.db.set_value("Direct Debit Batch Invoice", row.name, "currency", "USD")
        self.assertIn(row.invoice, self._refused_as_it_was())

    def test_a_refusal_by_the_upload_check(self):
        with patch.dict(frappe.conf, {"sepa_sandbox_mode": True}):
            self._refused_as_it_was()

    def test_our_creditor_id_with_wrong_check_digits(self):
        for wrong in ("NL00ZZZ123456780000", "nl00zzz123456780000", "NL96ZZZ123456780000"):
            with self.subTest(wrong), self._creditor_id(wrong):
                self.assertIn("Creditor ID", self._refused_as_it_was())

    def test_our_creditor_id_is_written_in_capitals(self):
        with self._creditor_id("nl69 zzz 123456780000"):
            root = _parsed_5010(self._make())
        ids = root.xpath("//p:CdtrSchmeId//p:Othr/p:Id/text()", namespaces=NS)
        self.assertEqual(set(ids), {"NL69ZZZ123456780000"})


class TestTheMonthlyRunSubmitsItsBatch5010(_SEPASeqBase):
    def _run_monthly(self, batch):
        self._track("Direct Debit Batch", batch.name)
        self.addCleanup(frappe.db.delete, "SEPA Batch Upload Log", {"batch_name": batch.name})
        timing = {
            "auto_creation_enabled": True,
            "is_creation_day": True,
            "creation_days": [frappe.utils.getdate().day],
            "next_processing_date": frappe.utils.add_days(frappe.utils.today(), 7),
            "auto_submit_enabled": True,
        }
        # Mock justified: the settings that choose this branch, and the batch it made; the batch is real.
        config = SimpleNamespace(get_batch_timing_config=lambda: timing)
        maker = SimpleNamespace(create_dues_collection_batch=lambda **kwargs: batch)
        # Mock justified: the e-mail.
        with patch.object(sepa_processor, "get_sepa_config_manager", return_value=config), patch.object(
            sepa_processor, "get_sepa_batch_processor", return_value=maker
        ), patch(NOTIFY) as notify:
            self.assertEqual(sepa_processor._create_monthly_dues_collection_batch_impl(), batch.name)
        return notify

    def _new_logs(self, before):
        return frappe.get_all(
            "Error Log", {"name": ["not in", before], "method": AUTO_SUBMIT_TITLE}, pluck="error"
        )

    def test_a_refused_file_is_told_and_the_batch_stays_a_draft(self):
        for title in (OTHER_ERROR_TITLE, AUTO_SUBMIT_TITLE):
            self.expectErrorLog(title)
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=2)
        invoice = batch.invoices[0].invoice
        frappe.db.set_value("Direct Debit Batch Invoice", batch.invoices[0].name, "currency", "USD")
        batch.reload()
        logs = frappe.get_all("Error Log", pluck="name") or [""]

        notify = self._run_monthly(batch)

        notify.assert_called_once()
        told = notify.call_args.args[0]
        for text in (batch.name, invoice):
            self.assertIn(text, told[:200], "the e-mail shows the first 200 characters")
        self.assertEqual(len(self._new_logs(logs)), 1)
        stored = frappe.db.get_value(
            "Direct Debit Batch", batch.name, ["docstatus", "sepa_message_id", "sepa_file"], as_dict=True
        )
        self.assertEqual((stored.docstatus, stored.sepa_message_id, stored.sepa_file), (0, None, None))

    def test_a_good_batch_is_submitted_with_its_file_and_nobody_is_warned(self):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=2)
        logs = frappe.get_all("Error Log", pluck="name") or [""]
        notify = self._run_monthly(batch)
        notify.assert_not_called()
        self.assertEqual(self._new_logs(logs), [])
        stored = frappe.db.get_value("Direct Debit Batch", batch.name, ["docstatus", "sepa_file"], as_dict=True)
        self.assertEqual(stored.docstatus, 1)
        self.assertTrue(stored.sepa_file)
