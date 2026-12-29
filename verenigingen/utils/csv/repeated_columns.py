"""Refuse a file in which a column that is read occurs twice (#4767, #4771).

csv.DictReader and dict(zip()) keep the last of two equal column names, and pandas gives the first
one the name, so a row could be booked on another customer or with another amount.
"""

from typing import List, Optional, Sequence

from frappe import _
from frappe.utils import escape_html


class RepeatedColumnError(ValueError):
    """The message is written for the user and names the column."""


def refuse_repeated_columns(
    header: Sequence[str],
    read: Sequence[str],
    consequence: str,
    rows: Optional[List[Sequence[str]]] = None,
) -> None:
    """Raise RepeatedColumnError when a column in `read` occurs twice in `header`.

    Names that differ only in case or in surrounding spaces, quotes or a BOM look the same to the
    user and count as a repeat. `read` holds the names as the importer looks them up: a name that is
    not in the header is not read, so its look-alikes are not checked.

    `consequence` is a translated sentence that says what was not done. With `rows` (the data rows as
    lists), a repeat is accepted when both columns hold the same value on every row.
    """
    names = [name.strip(" \t\u00a0\ufeff\"'").casefold() for name in header]
    for column in read:
        look = column.strip(" \t\u00a0\ufeff\"'").casefold()
        positions = [i for i, name in enumerate(names) if name == look]
        if column not in header or len(positions) < 2:
            continue
        if rows is not None and all(_cells_agree(row, positions) for row in rows):
            continue
        raise RepeatedColumnError(
            _(
                "The '{0}' column occurs more than once (columns {1}), so it is not certain which "
                "value is right. {2} Remove the extra column and upload the file again."
            ).format(escape_html(column), ", ".join(str(i + 1) for i in positions), consequence)
        )


def _cells_agree(row: Sequence[str], positions: List[int]) -> bool:
    # A row that is too short has no value in its last columns.
    return len({str(row[i]).strip() if i < len(row) else "" for i in positions}) == 1
