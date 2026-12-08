"""
Shared CSV utilities for Mollie admin tools.

Extracted from the duplicated `sanitize_csv_field` implementations in
`mollie_bulk_payment_creation.py` and `mollie_subscription_recreation.py`
so both CSV-handling pages share a single, verbatim-preserved
implementation.
"""

from verenigingen.utils.csv_safety import neutralise_csv_cell


def sanitize_csv_field(value: str) -> str:
    """
    Sanitize CSV field to prevent CSV injection attacks.

    Args:
        value: Field value to sanitize

    Returns:
        str: Sanitized value safe for CSV output
    """
    # One prefix rule shared with every other CSV export; non-strings (a negative
    # amount) are returned unchanged rather than stringified (#3831).
    return neutralise_csv_cell(value)
