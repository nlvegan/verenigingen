"""The check of a direct debit file (pain.008.001.08) before it is saved (#5010).

First the official ISO 20022 schema, then what a schema cannot see: the sums and counts (#5013). A problem
never repeats a value from the file, because that can be somebody's account number.
"""

import os
from dataclasses import dataclass
from decimal import Decimal

import frappe
from frappe import _
from lxml import etree

from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import invoice_name_from_end_to_end_id

NS = {"p": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.08"}
CENT = Decimal("0.01")


class DirectDebitFileRefused(frappe.ValidationError):
    pass


@dataclass(frozen=True)
class FileProblem:
    text: str  # plain words, for staff
    detail: str  # the rule and the place in the file, for the Error Log


def problems_in_direct_debit_file(xml: str) -> list[FileProblem]:
    """Why this file cannot go to a bank; empty when nothing was found."""
    try:
        root = etree.fromstring(xml.encode("utf-8"), etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as e:
        return [FileProblem(_("The file is not readable as XML."), f"XMLSyntaxError, line {e.lineno}")]
    schema = etree.XMLSchema(
        file=os.path.join(frappe.get_app_path("verenigingen"), "schemas", "pain.008.001.08.xsd")
    )
    if schema.validate(root):
        return _wrong_sums(root)
    # One wrong value can break several rules of the schema.
    problems = {}
    for error in schema.error_log:
        problem = _schema_problem(root, error)
        problems.setdefault(problem.text, problem)
    return list(problems.values())


def _schema_problem(root, error) -> FileProblem:
    found = root.xpath(error.path) if error.path else []
    element = found[0] if found and isinstance(found[0], etree._Element) else root
    if error.type_name == "SCHEMAV_ELEMENT_CONTENT":
        text = _("{0}: '{1}' is incomplete or in the wrong place.")
    else:
        text = _("{0}: '{1}' is not written as the rules want.")
    return FileProblem(
        text.format(_whose(element), _label(element)),
        f"{error.type_name}, line {error.line}: {_path(element)}",
    )


def _wrong_sums(root) -> list[FileProblem]:
    problems = []
    for amount in root.iterfind(".//p:InstdAmt", NS):
        if Decimal(amount.text) != Decimal(amount.text).quantize(CENT):
            text = _("{0}: the amount has more than two decimals.").format(_whose(amount))
            problems.append(FileProblem(text, f"decimals: {_path(amount)}"))
    message = root.find("p:CstmrDrctDbtInitn", NS)
    totals = [(message.find("p:GrpHdr", NS), message)] + [
        (block, block) for block in message.iterfind("p:PmtInf", NS)
    ]
    for total, block in totals:
        amounts = [Decimal(e.text) for e in block.iterfind(".//p:InstdAmt", NS)]
        if int(total.findtext("p:NbOfTxs", len(amounts), NS)) != len(amounts):
            text = _("The number of debits in the file is not the number that the file gives.")
            problems.append(FileProblem(text, f"count: {_path(total)}/NbOfTxs"))
        if Decimal(total.findtext("p:CtrlSum", sum(amounts), NS)) != sum(amounts):
            text = _("The amounts in the file do not add up to the total that the file gives.")
            problems.append(FileProblem(text, f"sum: {_path(total)}/CtrlSum"))
    return problems


def _whose(element) -> str:
    debit = next((e for e in (element, *element.iterancestors()) if _tag(e) == "DrctDbtTxInf"), None)
    if debit is None:
        return _("The file as a whole")
    end_to_end_id = debit.findtext("p:PmtId/p:EndToEndId", None, NS)
    invoice = invoice_name_from_end_to_end_id(end_to_end_id)
    return _("Invoice {0}").format(invoice) if invoice else _("A debit without an invoice number")


def _label(element) -> str:
    tag = _tag(element)
    return {
        "BICFI": _("bank code (BIC)"),
        "CdtrAgt": _("our bank"),
        "CdtrSchmeId": _("our creditor ID"),
        "DbtrAgt": _("bank of the payer"),
        "DtOfSgntr": _("date of signature of the mandate"),
        "IBAN": _("account number (IBAN)"),
        "InstdAmt": _("amount"),
        "MndtId": _("mandate reference"),
        "Nm": _("name"),
        "PstlAdr": _("address"),
        "ReqdColltnDt": _("collection date"),
        "Ustrd": _("description"),
    }.get(tag, tag)


def _tag(element) -> str:
    return etree.QName(element).localname


def _path(element) -> str:
    """As in DrctDbtTxInf[2]/DbtrAcct/Id/IBAN: names and positions, no values."""
    steps = []
    for e in (element, *element.iterancestors()):
        number = 1 + sum(1 for _same in e.itersiblings(e.tag, preceding=True))
        steps.append(f"{_tag(e)}[{number}]" if _tag(e) in ("PmtInf", "DrctDbtTxInf") else _tag(e))
    return "/".join(reversed(steps))
