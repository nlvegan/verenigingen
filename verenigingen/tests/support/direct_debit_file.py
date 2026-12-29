"""Direct debit files (pain.008) made by the app's own generator, without a batch in the database (#5010)."""

from datetime import date, datetime
from decimal import Decimal

from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter, _sanitize_sepa_name
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import (
    EnhancedSEPAXMLGenerator,
    SEPACreditor,
    SEPADebtor,
    SEPALocalInstrument,
    SEPAMandate,
    SEPASequenceType,
    SEPATransaction,
)

CREDITOR_IBAN = "NL02ABNA0123456789"
PAYER_IBAN = "NL44RABO0123456789"
ADDRESS = {
    "address_line_1": "Keizersgracht 1",
    "address_line_2": "3e verdieping",
    "postal_code": "1015 CW",
    "town": "Amsterdam",
}


def debit(
    invoice="SINV-1",
    amount="25.00",
    name="Jan Jansen",
    iban=PAYER_IBAN,
    bic=None,
    sequence_type=SEPASequenceType.RCUR,
    mandate=None,
    address=None,
    **fields,
):
    return SEPATransaction(
        end_to_end_id=f"INV-{invoice}"[:35],
        amount=Decimal(amount),
        currency="EUR",
        debtor=SEPADebtor(name=_sanitize_sepa_name(name, "debtorName"), iban=iban, bic=bic, **(address or {})),
        mandate=mandate or SEPAMandate("MND-1", date(2024, 1, 1)),
        remittance_info=f"Invoice {invoice}",
        sequence_type=sequence_type,
        **fields,
    )


def direct_debit_file(debits=None, creditor_name="Vereniging Test", message_id="BATCH-1", address=None) -> str:
    creditor = SEPACreditor(
        _sanitize_sepa_name(creditor_name, "creditorName"),
        CREDITOR_IBAN,
        "ABNANL2A",
        "NL98ZZZ999999990000",
        **(address or {}),
    )
    blocks = SEPAXMLAdapter()._build_payment_infos_by_sequence_type(
        transactions=debits or [debit()],
        payment_info_id="PMT-1",
        collection_date=date(2026, 12, 31),
        creditor=creditor,
        local_instrument=SEPALocalInstrument.CORE,
    )
    return EnhancedSEPAXMLGenerator().generate_sepa_xml(
        message_id, datetime(2026, 12, 29, 12, 0), blocks, _sanitize_sepa_name(creditor_name, "initiatingParty")
    )
