"""The pain.002 handlers must match what the pain.008 generator emits (#4002).

Every fixture here is DERIVED FROM THE REAL PRODUCER'S OUTPUT: a real Direct Debit Batch is
generated through ``sepa_xml_service`` (which also writes the SEPA Batch Upload Log), and the
status report is built by copying MsgId and every EndToEndId out of that XML. Nothing is typed
in the consumer's format, which is how the two sides drifted apart in the first place.

Probe shortcuts, stated once: none for the status flow (it runs ``process_sepa_return_file`` and
``process_and_archive`` as called in production). The pain.002 itself is built by the helper
below (a real bank is not available); only ids and statuses are written into it.
"""

import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET

import frappe

from verenigingen.services.payment.pain002_ingestion_service import Pain002IngestionService
from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import SEPAXMLGenerationService
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import (
    build_end_to_end_id,
    invoice_name_from_end_to_end_id,
)

PAIN002_NS = "urn:iso:std:iso:20022:tech:xsd:pain.002.001.03"


def real_batch_ids_4002(pain008_xml):
    """MsgId, PmtInfId and the EndToEndIds exactly as the generator wrote them."""
    root = ET.fromstring(pain008_xml)
    return {
        "msg_id": root.find(f".//{_q('GrpHdr')}/{_q('MsgId')}").text,
        "pmt_inf_id": root.find(f".//{_q('PmtInf')}/{_q('PmtInfId')}").text,
        "end_to_end_ids": [e.text for e in root.iter(_q("EndToEndId"))],
    }


def status_report_4002(ids, rejected=(), accepted=(), msg_id=None, reason="AM04"):
    """A pain.002 echoing ``ids`` (from the producer); RJCT for ``rejected`` ids, ACSP for ``accepted``."""
    rows = []
    for e2e in rejected:
        rows.append(
            f"<TxInfAndSts><OrgnlEndToEndId>{e2e}</OrgnlEndToEndId><TxSts>RJCT</TxSts>"
            f"<StsRsnInf><Rsn><Cd>{reason}</Cd></Rsn><AddtlInf>bank said no</AddtlInf></StsRsnInf>"
            "</TxInfAndSts>"
        )
    for e2e in accepted:
        rows.append(
            f"<TxInfAndSts><OrgnlEndToEndId>{e2e}</OrgnlEndToEndId><TxSts>ACSP</TxSts></TxInfAndSts>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Document xmlns="{PAIN002_NS}"><CstmrPmtStsRpt>'
        f"<OrgnlGrpInfAndSts><OrgnlMsgId>{msg_id or ids['msg_id']}</OrgnlMsgId>"
        "<OrgnlMsgNmId>pain.008.001.02</OrgnlMsgNmId><GrpSts>PART</GrpSts></OrgnlGrpInfAndSts>"
        f"<OrgnlPmtInfAndSts><OrgnlPmtInfId>{ids['pmt_inf_id']}</OrgnlPmtInfId>"
        f"{''.join(rows)}</OrgnlPmtInfAndSts></CstmrPmtStsRpt></Document>"
    )


class TestPain002MatchesGenerator4002(_SEPASeqBase):
    def setUp(self):
        super().setUp()
        # PaymentReconciliationManager() logs the unconfigured Mollie accounts of a test site.
        self.expectErrorLog("Mollie Account Configuration")
        self.tmp = tempfile.mkdtemp(prefix="pain002-4002-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _generate_real_batch_4002(self, count=2):
        """A real batch through the real generation service. Returns (batch, ids, invoice names)."""
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=count)
        self._track("Direct Debit Batch", batch.name)
        file_url = SEPAXMLGenerationService().generate_sepa_xml_for_batch(batch)
        file_doc = frappe.get_doc("File", {"file_url": file_url})
        self._track("File", file_doc.name)
        content = file_doc.get_content()
        xml = content.decode("utf-8") if isinstance(content, bytes) else content
        return batch, real_batch_ids_4002(xml), [row.invoice for row in batch.invoices]

    def _retry_rows(self, invoice_name):
        return frappe.get_all(
            "SEPA Payment Retry", filters={"invoice": invoice_name}, fields=["name", "last_failure_reason"]
        )

    def _ingest(self, report_xml):
        path = os.path.join(self.tmp, "pain002.xml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(report_xml)
        service = Pain002IngestionService(
            inbox_dir=self.tmp,
            archive_dir=os.path.join(self.tmp, "archive"),
            error_dir=os.path.join(self.tmp, "error"),
        )
        return service.process_and_archive(path)

    # ---- EndToEndId: per-transaction status ---------------------------------------------

    def test_a_rejection_echoing_the_generated_endtoendid_schedules_a_retry(self):
        _, ids, invoices = self._generate_real_batch_4002(2)
        self.assertEqual(len(ids["end_to_end_ids"]), 2)
        rejected, accepted = ids["end_to_end_ids"]
        report = status_report_4002(ids, rejected=[rejected], accepted=[accepted])

        summary = btr.process_sepa_return_file(report, file_type="pain.002")

        self.assertEqual(summary["total"], 2, msg=summary)
        rows = self._retry_rows(invoices[0])
        self.assertEqual(len(rows), 1, msg=f"RJCT for {rejected} created no retry; {summary}")
        self.assertEqual(rows[0].last_failure_reason, "AM04")

    def test_control_the_accepted_transaction_gets_no_retry_but_a_comment(self):
        _, ids, invoices = self._generate_real_batch_4002(2)
        rejected, accepted = ids["end_to_end_ids"]
        btr.process_sepa_return_file(
            status_report_4002(ids, rejected=[rejected], accepted=[accepted]), file_type="pain.002"
        )
        self.assertEqual(self._retry_rows(invoices[1]), [])
        comments = frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Sales Invoice",
                "reference_name": invoices[1],
                "content": ["like", "%SEPA payment accepted by bank%"],
            },
        )
        self.assertEqual(len(comments), 1)

    def test_control_an_endtoendid_the_generator_never_wrote_is_ignored(self):
        _, ids, invoices = self._generate_real_batch_4002(1)
        report = status_report_4002(ids, rejected=["NOT-FROM-THIS-BATCH-4002"])
        btr.process_sepa_return_file(report, file_type="pain.002")
        self.assertEqual(self._retry_rows(invoices[0]), [])

    # ---- OrgnlMsgId: batch status ---------------------------------------------------------

    def test_ingestion_finds_the_batch_by_the_generated_msgid(self):
        batch, ids, _ = self._generate_real_batch_4002(1)
        result = self._ingest(status_report_4002(ids, accepted=ids["end_to_end_ids"]))
        self.assertTrue(result.success, msg=f"{result.error_code}: {result.error_message}")
        log = frappe.get_all(
            "SEPA Batch Upload Log",
            filters={"batch_name": batch.name},
            fields=["batch_status", "bank_status"],
        )
        self.assertEqual(len(log), 1)
        self.assertNotEqual(log[0].batch_status, "Pending Upload")

    def test_the_status_lands_on_the_reported_batch_and_not_another(self):
        batch_a, ids_a, _ = self._generate_real_batch_4002(1)
        batch_b, _, _ = self._generate_real_batch_4002(1)
        self.assertTrue(self._ingest(status_report_4002(ids_a)).success)
        status = {
            name: frappe.db.get_value("SEPA Batch Upload Log", {"batch_name": name}, "bank_acknowledgement_time")
            for name in (batch_a.name, batch_b.name)
        }
        self.assertIsNotNone(status[batch_a.name])
        self.assertIsNone(status[batch_b.name])

    def test_control_a_msgid_the_generator_never_wrote_is_not_found(self):
        _, ids, _ = self._generate_real_batch_4002(1)
        result = self._ingest(status_report_4002(ids, msg_id="BATCH-NOT-A-REAL-BATCH-4002"))
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "PAIN002_LOG_NOT_FOUND")


class TestEndToEndIdBuilderParser4002(unittest.TestCase):
    def test_every_built_id_reads_back_as_its_invoice(self):
        for name in ("ACC-SINV-2026-00001", "INV-001", "INV-INV-1", "2024-001"):
            self.assertEqual(invoice_name_from_end_to_end_id(build_end_to_end_id(name)), name)

    def test_an_id_this_app_did_not_write_reads_as_none(self):
        for foreign in ("E2E-ACC-SINV-2026-00001", "ACC-SINV-2026-00001", "INV-", "", None):
            self.assertIsNone(invoice_name_from_end_to_end_id(foreign), msg=foreign)
