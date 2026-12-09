"""Spreadsheet-formula neutralisation for CSV cells (#3831)."""

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def neutralise_csv_cell(value):
    """Neutralise a spreadsheet formula in one CSV cell.

    Excel and LibreOffice execute a cell whose text starts with = + - @ tab or CR.
    Prefixing an apostrophe makes the spreadsheet show it as text. Same rule as the
    JS csvCell added by #3829 (pending).

    Only ``str`` is touched: numbers, None, dates and bools are returned unchanged,
    because a negative amount is a legitimate numeric cell and must stay numeric.
    Call it per text cell, before ``csv.writer`` quotes it.
    """
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return "'" + value
    return value
