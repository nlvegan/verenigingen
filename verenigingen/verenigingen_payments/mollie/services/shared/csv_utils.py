"""
Shared CSV utilities for Mollie admin tools.

Extracted from the duplicated `sanitize_csv_field` implementations in
`mollie_bulk_payment_creation.py` and `mollie_subscription_recreation.py`
so both CSV-handling pages share a single, verbatim-preserved
implementation.
"""


def sanitize_csv_field(value: str) -> str:
    """
    Sanitize CSV field to prevent CSV injection attacks.

    Args:
        value: Field value to sanitize

    Returns:
        str: Sanitized value safe for CSV output
    """
    if not value:
        return value

    value_str = str(value)

    # Prevent CSV injection by escaping formula indicators
    dangerous_chars = ("=", "+", "-", "@", "\t", "\r")
    if value_str.startswith(dangerous_chars):
        return "'" + value_str

    return value_str


CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def neutralise_csv_cell(value):
    """Neutralise a spreadsheet formula in one CSV cell (#3831).

    Excel and LibreOffice execute a cell whose text starts with = + - @ tab or CR.
    Prefixing an apostrophe makes the spreadsheet show it as text. Mirrors the JS
    ``verenigingen.utils.csvCell`` rule (#3829).

    Only ``str`` is touched: numbers, None, dates and bools are returned unchanged,
    because a negative amount is a legitimate numeric cell and must stay numeric.
    Unlike ``sanitize_csv_field`` (which stringifies everything) this is the one to
    use on a mixed row. Call it per text cell, before ``csv.writer`` quotes it.
    """
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return "'" + value
    return value
