"""The stored SEPA file of a Direct Debit Batch, for tests that do not make one with the generator (#4939)."""

from xml.sax.saxutils import escape

import frappe

from verenigingen.verenigingen_payments.utils.sepa_constants import row_left_out_of_file
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


def store_sepa_file(batch_name):
    """Store a file that asks for the rows of this batch, as the generator does: without it nothing is booked
    from a deposit. Only the elements that are read back are in it. Call it when the rows are final."""
    batch = frappe.get_doc("Direct Debit Batch", batch_name)
    message_id = batch.sepa_message_id or f"BATCH-{batch_name}-{frappe.generate_hash(length=8)}"
    transactions = "".join(
        f"<DrctDbtTxInf><EndToEndId>{escape(build_end_to_end_id(row.invoice))}</EndToEndId>"
        f'<InstdAmt Ccy="EUR">{row.amount:.2f}</InstdAmt>'
        f"<MndtId>{escape(row.mandate_reference or '')}</MndtId></DrctDbtTxInf>"
        for row in batch.invoices
        if not row_left_out_of_file(row.status, row.result_code)
    )
    file = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": f"{message_id}.xml",
            "attached_to_doctype": "Direct Debit Batch",
            "attached_to_name": batch_name,
            "is_private": 1,
            "content": f"<Document><MsgId>{message_id}</MsgId>{transactions}</Document>",
        }
    ).insert()
    frappe.db.set_value(
        "Direct Debit Batch",
        batch_name,
        {"sepa_file": file.file_url, "sepa_message_id": message_id, "sepa_file_generated": 1},
        update_modified=False,
    )
