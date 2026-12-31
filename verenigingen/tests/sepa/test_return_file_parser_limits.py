"""Bank status files and other XML from outside the app are read with the app's guarded XML reader.

The guarded reader (``verenigingen.utils.secure_xml.parse_xml_safely``) accepts plain XML only: a
document that declares its own entities is refused, and so is one above the size limit. These tests
drive the whitelisted ``process_sepa_return_file`` entry and the other readers of XML that the app did
not write itself. End-to-end ids carry no invoice prefix, so an accepted line touches no invoice: the
returned counts are what is observable.

Usage:
    bench --site test_site_1 run-tests --app verenigingen \
        --module verenigingen.tests.sepa.test_return_file_parser_limits
"""

import frappe

from verenigingen.e_boekhouden.utils.eboekhouden_api import EBoekhoudenXMLParser
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.secure_xml import MAX_SEPA_RETURN_SIZE_BYTES, MAX_XML_SIZE_BYTES
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr
from verenigingen.verenigingen_payments.utils.sepa_rulebook_validator import validate_sepa_xml_rulebook
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import validate_sepa_xml_compliance

HEADER = '<?xml version="1.0" encoding="UTF-8"?>'
OWN_ENTITY = '<!DOCTYPE Document [<!ENTITY own "PARSERLIMITS-1">]>'
NOT_A_STATUS_REPORT = "The return file is not a valid pain.002 XML document"


def status_report_parser_limits(first_id="PARSERLIMITS-1", doctype="", padding=""):
    """A pain.002 with one accepted, one pending and one rejected line; none names an invoice."""
    return (
        f"{HEADER}{doctype}"
        '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.002.001.03"><CstmrPmtStsRpt><OrgnlPmtInfAndSts>'
        f"<TxInfAndSts><OrgnlEndToEndId>{first_id}</OrgnlEndToEndId><TxSts>ACSP</TxSts></TxInfAndSts>"
        "<TxInfAndSts><OrgnlEndToEndId>PARSERLIMITS-2</OrgnlEndToEndId><TxSts>PDNG</TxSts></TxInfAndSts>"
        "<TxInfAndSts><OrgnlEndToEndId>PARSERLIMITS-3</OrgnlEndToEndId><TxSts>RJCT</TxSts>"
        "<StsRsnInf><Rsn><Cd>MD01</Cd></Rsn><AddtlInf>No mandate</AddtlInf></StsRsnInf>"
        "<OrgnlTxRef><PmtTpInf><SvcLvl><Cd>SEPA</Cd></SvcLvl></PmtTpInf></OrgnlTxRef></TxInfAndSts>"
        f"</OrgnlPmtInfAndSts></CstmrPmtStsRpt>{padding}</Document>"
    )


def accepted_only_parser_limits(doctype="", first_id="PARSERLIMITS-1", total_bytes=None):
    """One accepted line, optionally padded with a comment to exactly ``total_bytes``."""

    def build(padding=""):
        return (
            f"{HEADER}{doctype}"
            '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.002.001.03"><CstmrPmtStsRpt><OrgnlPmtInfAndSts>'
            f"<TxInfAndSts><OrgnlEndToEndId>{first_id}</OrgnlEndToEndId><TxSts>ACSP</TxSts></TxInfAndSts>"
            f"</OrgnlPmtInfAndSts></CstmrPmtStsRpt>{padding}</Document>"
        )

    if total_bytes is None:
        return build()
    filler = total_bytes - len(build("<!---->").encode("utf-8"))
    return build("<!--" + "x" * filler + "-->")


EXPECTED_LINES = [
    {
        "end_to_end_id": "PARSERLIMITS-1",
        "status": "Accepted",
        "raw_status": "ACSP",
        "reason_code": "",
        "reason_text": "",
    },
    {
        "end_to_end_id": "PARSERLIMITS-2",
        "status": "Pending",
        "raw_status": "PDNG",
        "reason_code": "",
        "reason_text": "",
    },
    {
        "end_to_end_id": "PARSERLIMITS-3",
        "status": "Rejected",
        "raw_status": "RJCT",
        "reason_code": "MD01",
        "reason_text": "No mandate",
    },
]


class TestReturnFileParserLimits(EnhancedTestCase):
    def _refusal_parser_limits(self, content):
        frappe.clear_messages()
        with self.assertRaises(frappe.ValidationError) as caught:
            btr.process_sepa_return_file(file_content=content, file_type="pain.002")
        shown = [frappe.parse_json(m).get("message") for m in frappe.get_message_log()]
        frappe.clear_messages()
        return type(caught.exception), str(caught.exception), shown

    # --- controls: plain status reports keep their answer -------------------------------------

    def test_a_plain_status_report_parses_to_the_same_lines(self):
        self.assertEqual(btr.parse_pain002_file(status_report_parser_limits()), EXPECTED_LINES)
        self.assertEqual(btr.parse_pain002_file(status_report_parser_limits().encode("utf-8")), EXPECTED_LINES)

    def test_a_plain_status_report_is_processed_through_the_endpoint(self):
        summary = btr.process_sepa_return_file(
            file_content=accepted_only_parser_limits(), file_type="pain.002"
        )
        self.assertEqual(summary, {"processed": 1, "total": 1})

    def test_a_status_report_of_exactly_the_size_limit_is_processed(self):
        content = accepted_only_parser_limits(total_bytes=MAX_SEPA_RETURN_SIZE_BYTES)
        self.assertEqual(len(content.encode("utf-8")), MAX_SEPA_RETURN_SIZE_BYTES)
        summary = btr.process_sepa_return_file(file_content=content, file_type="pain.002")
        self.assertEqual(summary, {"processed": 1, "total": 1})

    def test_a_document_type_line_without_entities_is_still_accepted(self):
        content = accepted_only_parser_limits(doctype="<!DOCTYPE Document>")
        summary = btr.process_sepa_return_file(file_content=content, file_type="pain.002")
        self.assertEqual(summary, {"processed": 1, "total": 1})

    def test_text_that_declares_another_encoding_is_still_parsed(self):
        content = status_report_parser_limits().replace("UTF-8", "ISO-8859-1").replace("No mandate", "Café Zoë")
        self.assertIn('encoding="ISO-8859-1"', content)
        expected = [dict(line) for line in EXPECTED_LINES]
        expected[2]["reason_text"] = "Café Zoë"
        self.assertEqual(btr.parse_pain002_file(content, strict=True), expected)

    # --- refusals ------------------------------------------------------------------------------

    def test_a_status_report_that_declares_its_own_entities_is_refused(self):
        content = accepted_only_parser_limits(doctype=OWN_ENTITY, first_id="&own;")
        refused = self._refusal_parser_limits(content)
        self.assertEqual(refused[1], NOT_A_STATUS_REPORT)
        # the same exception type, message and message log as a file that is not XML at all
        # (the Error Log is not compared: the guarded reader adds a row of its own)
        self.assertEqual(refused, self._refusal_parser_limits("not xml at all"))

    def test_a_declared_entity_is_refused_also_when_no_line_uses_it(self):
        content = accepted_only_parser_limits(doctype=OWN_ENTITY)
        self.assertEqual(self._refusal_parser_limits(content)[1], NOT_A_STATUS_REPORT)

    def test_a_status_report_one_byte_above_the_size_limit_is_refused(self):
        content = accepted_only_parser_limits(total_bytes=MAX_SEPA_RETURN_SIZE_BYTES + 1)
        self.assertEqual(len(content.encode("utf-8")), MAX_SEPA_RETURN_SIZE_BYTES + 1)
        exception_type, message, shown = self._refusal_parser_limits(content)
        self.assertIs(exception_type, frappe.ValidationError)
        self.assertEqual(message, "The return file is larger than the maximum of 5 MB")
        self.assertEqual(shown, [message])

    def test_the_lenient_parser_returns_no_lines_for_a_refused_file(self):
        content = status_report_parser_limits(doctype=OWN_ENTITY, first_id="&own;")
        self.assertEqual(btr.parse_pain002_file(content), [])
        # control: the same lines without the declaration parse
        self.assertEqual(len(btr.parse_pain002_file(status_report_parser_limits())), 3)


class TestOtherOutsideXmlReaders(EnhancedTestCase):
    """The other readers of XML that this app did not write: two validation endpoints and the
    e-Boekhouden answer parsers."""

    SEPA_FILE = (
        '{doctype}<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.008.001.02">'
        "<CstmrDrctDbtInitn><GrpHdr><MsgId>{msg_id}</MsgId></GrpHdr></CstmrDrctDbtInitn></Document>"
    )

    def test_the_compliance_check_answers_a_parse_error_for_declared_entities(self):
        refused = validate_sepa_xml_compliance(self.SEPA_FILE.format(doctype=OWN_ENTITY, msg_id="&own;"))
        self.assertFalse(refused["is_valid"])
        self.assertIn("XML parsing error", refused["errors"][0])
        # control: the same file without the declaration is read, so it gets no parse error
        plain = validate_sepa_xml_compliance(self.SEPA_FILE.format(doctype="", msg_id="PARSERLIMITS-1"))
        self.assertFalse([e for e in plain["errors"] if "XML parsing error" in e], plain["errors"])

    def test_the_rulebook_check_answers_a_parse_error_for_declared_entities(self):
        refused = validate_sepa_xml_rulebook(self.SEPA_FILE.format(doctype=OWN_ENTITY, msg_id="&own;"))
        self.assertEqual([issue["rule_id"] for issue in refused["issues"]], ["XML001"])
        plain = validate_sepa_xml_rulebook(self.SEPA_FILE.format(doctype="", msg_id="PARSERLIMITS-1"))
        self.assertNotIn("XML001", [issue["rule_id"] for issue in plain["issues"]])

    TOO_LARGE = "The XML document is larger than the maximum of 10 MB"

    def _sepa_file_of_parser_limits(self, total_bytes):
        empty = self.SEPA_FILE.format(doctype="", msg_id="PARSERLIMITS-1") + "<!---->"
        return empty[:-3] + "x" * (total_bytes - len(empty)) + "-->"

    def test_the_compliance_check_names_the_size_limit_for_a_too_large_document(self):
        too_large = validate_sepa_xml_compliance(self._sepa_file_of_parser_limits(MAX_XML_SIZE_BYTES + 1))
        self.assertEqual((too_large["is_valid"], too_large["errors"]), (False, [self.TOO_LARGE]))
        # control: a document of exactly the limit is read
        at_limit = validate_sepa_xml_compliance(self._sepa_file_of_parser_limits(MAX_XML_SIZE_BYTES))
        self.assertNotIn(self.TOO_LARGE, at_limit["errors"])
        self.assertFalse([e for e in at_limit["errors"] if "XML parsing error" in e], at_limit["errors"])

    def test_the_rulebook_check_names_the_size_limit_for_a_too_large_document(self):
        too_large = validate_sepa_xml_rulebook(self._sepa_file_of_parser_limits(MAX_XML_SIZE_BYTES + 1))
        self.assertFalse(too_large["is_compliant"])
        self.assertEqual(
            [(i["rule_id"], i["message"], i["suggested_fix"]) for i in too_large["issues"]],
            [("XML002", self.TOO_LARGE, "Validate a smaller document")],
        )
        # control: a document of exactly the limit is read and judged by the rules
        at_limit = validate_sepa_xml_rulebook(self._sepa_file_of_parser_limits(MAX_XML_SIZE_BYTES))
        self.assertFalse({"XML001", "XML002"} & {i["rule_id"] for i in at_limit["issues"]})

    def test_the_eboekhouden_parsers_return_nothing_for_declared_entities(self):
        answers = {
            EBoekhoudenXMLParser.parse_grootboekrekeningen: (
                "<Rekeningen><Grootboekrekening><ID>1</ID><Code>{value}</Code>"
                "<Omschrijving>Kas</Omschrijving></Grootboekrekening></Rekeningen>"
            ),
            EBoekhoudenXMLParser.parse_relaties: (
                "<Relaties><Relatie><ID>1</ID><Code>{value}</Code><Bedrijf>B</Bedrijf></Relatie></Relaties>"
            ),
            EBoekhoudenXMLParser.parse_mutaties: (
                "<Mutaties><Mutatie><MutatieNr>1</MutatieNr><Omschrijving>{value}</Omschrijving>"
                "</Mutatie></Mutaties>"
            ),
        }
        declared = '<!DOCTYPE x [<!ENTITY own "PARSERLIMITS-1">]>'
        for parser, body in answers.items():
            with self.subTest(parser=parser.__name__):
                self.assertEqual(parser(HEADER + declared + body.format(value="&own;")), [])
                # control: the plain answer still gives its one record
                self.assertEqual(len(parser(HEADER + body.format(value="PARSERLIMITS-1"))), 1)
