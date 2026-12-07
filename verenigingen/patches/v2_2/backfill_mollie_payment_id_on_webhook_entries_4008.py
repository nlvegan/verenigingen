"""Stamp `custom_mollie_payment_id` on the forward Mollie Payment Entries the webhook already booked (#4008).

Before #4008 only the settlement path wrote that field, so every payment the webhook booked
is invisible to `_is_mollie_payment_processed` and its settlement can never close. New entries
are stamped by `set_payment_entry_mollie_payment_id`; this covers the ones already on the ledger.

Submitted entries only (the lookup reads `docstatus = 1`), and only where the field is empty, so
a value the settlement path wrote is never touched. The predicate is the hook's
(`is_forward_mollie_payment_reference`), written as SQL; the test runs both on one corpus.
"""

import frappe

DOCTYPE = "Payment Entry"
FIELDNAME = "custom_mollie_payment_id"

FORWARD_MOLLIE_REFERENCE_SQL_CONDITION = (
    r"(reference_no LIKE 'tr\_%' AND reference_no NOT LIKE '%\_refund\_%' "
    r"AND reference_no NOT LIKE '%\_chargeback\_%')"
)


def execute():
    if not frappe.db.has_column(DOCTYPE, FIELDNAME):
        return

    frappe.db.sql(
        f"""
        UPDATE `tab{DOCTYPE}`
        SET `{FIELDNAME}` = reference_no
        WHERE docstatus = 1
            AND payment_type = 'Receive'
            AND (`{FIELDNAME}` IS NULL OR `{FIELDNAME}` = '')
            AND {FORWARD_MOLLIE_REFERENCE_SQL_CONDITION}
        """
    )
